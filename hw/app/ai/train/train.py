"""M2 · LoRA ของ Qwen3-VL-2B-Instruct (เฉพาะส่วนภาษา) ให้อ่านใบแจ้งหนี้เป็น JSON 7 ช่อง · 1 หรือ 2 GPU (DDP)

    nohup torchrun --standalone --nproc_per_node 2 ai/train/train.py > ~/hw/work/train.out 2>&1 &   # 2 GPU
    nohup python ai/train/train.py > ~/hw/work/train.out 2>&1 &                                      # 1 GPU
    (หลัง prepare_data.py เสร็จ)

เวลา
  TRAIN_MAX_MINUTES (40)  ครบแล้วหยุดที่ optimizer step ถัดไป แล้ววัด validation ของ epoch ที่ค้าง
                          หลัง epoch แรกจะลดจำนวน epoch ให้พอดีเวลา (ตาราง lr ลดจนสุดทัน)
  55 นาที                 เพดานของทั้งช่วง train นับจากครั้งแรกที่เริ่ม รวมรอบที่ล้ม · เผื่อ RESERVE ไว้รวม adapter
  HEARTBEAT_WAIT (65)     วินาทีที่เว้นก่อน step แรกและหลังบรรทัดล็อกสุดท้าย เพราะ recorder เขียน heartbeat ทุก 60 วินาที
                          ทุก ts_utc ในล็อกจึงอยู่ระหว่าง heartbeat ของช่วง train (K5)
สคริปต์ตั้ง PHASE เป็น train เอง และเปลี่ยนเป็น --next-phase เมื่อจบ เพื่อไม่ให้ช่วง train ยาวต่อโดยไม่มีคนดู

ข้อมูล: อ่านเฉพาะ DATA/train.jsonl และ DATA/val.jsonl ที่ prepare_data.py สร้าง (ไม่มี split test)
เลือก checkpoint: acc_all บน validation สูงสุด (เสมอกันเลือก val_loss ต่ำกว่า แล้ว epoch ก่อน)

ผลใน RESULTS/train: train-log.csv · val-log.csv · train-config.json · curves.png · model-card.json · weights/adapter.tar.gz
ผลนอก RESULTS: MERGED (~/hw/merged) = โมเดลที่รวม adapter แล้ว สำหรับ vLLM · WORK/adapters · WORK/val_epoch_N.jsonl
"""
from __future__ import annotations

import argparse
import contextlib
import csv
import gc
import json
import math
import os
import random
import shutil
import sys
import tarfile
import time
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common import hw, prompt  # noqa: E402

PHASE_LIMIT_S = 55 * 60  # ทั้งช่วง train
RESERVE_S = 8 * 60  # เผื่อวัด validation ของ epoch ที่ค้าง รวม adapter เขียนไฟล์ และรอ heartbeat
TRAIN_HEAD = ("tag", "ts_utc", "step", "epoch", "train_loss", "lr", "gpu_mem_mb")
VAL_HEAD = ("tag", "ts_utc", "epoch", "step", "val_loss", "val_metric")
OUT = hw.RESULTS / "train"
STATE = hw.WORK / "train_phase.json"
CACHE = hw.WORK / "images"  # ภาพที่ย่อด้วย prompt.jpeg_bytes แล้ว (ไบต์เดียวกับที่ eval และ Serving ส่ง)
ADAPTERS = hw.WORK / "adapters"
# Linear ของส่วนภาษาเท่านั้น · model.visual และ lm_head ไม่ถูกเทรน
LORA_TARGET = r"model\.language_model\.layers\.\d+\.(self_attn\.(q|k|v|o)_proj|mlp\.(gate|up|down)_proj)"
LORA_DROPOUT = 0.05
OUTPUTS = ("train-log.csv", "val-log.csv", "train-config.json", "curves.png", "model-card.json", "weights")


class CsvLog:
    """CSV ที่ flush ทุกบรรทัด ให้ dashboard และ recorder อ่านได้ทันที"""

    def __init__(self, path: Path, head):
        self.f = path.open("w", newline="", encoding="utf-8")
        self.w = csv.writer(self.f, lineterminator="\n")
        self.row(*head)

    def row(self, *values) -> None:
        self.w.writerow(values)
        self.f.flush()


# ---------------------------------------------------------------- ส่วนที่ไม่ต้องใช้ GPU (มีเทสต์)
def shard(n_items: int, seed: int, epoch: int, rank: int, world: int) -> list[int]:
    """ลำดับของ epoch (สุ่มด้วย seed + epoch) แบ่งให้ rank · ทุก rank ได้จำนวนเท่ากัน (ทิ้งเศษ < world รายการ)"""
    order = list(range(n_items))
    random.Random(seed + epoch).shuffle(order)
    usable = n_items - n_items % world
    return order[:usable][rank::world]


def steps_per_epoch(n_items: int, world: int, grad_accum: int) -> int:
    return math.ceil((n_items // world) / grad_accum)


def lr_factor(step: int, warmup: int, total: int) -> float:
    """linear warmup แล้ว linear decay ถึง 0 ที่ total · step นับจาก 0 (ค่าก่อน optimizer step ที่ step + 1)"""
    if step < warmup:
        return (step + 1) / (warmup + 1)
    return max(0.0, (total - step) / max(1, total - warmup))


def epochs_that_fit(elapsed_s: float, epochs_done: int, budget_s: float, requested: int) -> int:
    """จำนวน epoch ที่ทันใน budget_s จากความเร็วของ epoch ที่ทำแล้ว (อย่างน้อย epochs_done ไม่เกิน requested)"""
    if epochs_done <= 0 or elapsed_s <= 0:
        return requested
    per_epoch = elapsed_s / epochs_done
    return max(epochs_done, min(requested, int(budget_s / per_epoch)))


def select_best(history: list[dict]) -> dict:
    """acc_all สูงสุด · เสมอกันเลือก val_loss ต่ำกว่า แล้ว epoch ก่อน (เลือกจาก validation เท่านั้น)"""
    return min(history, key=lambda r: (-(r["val_metric"] if r["val_metric"] is not None else -1), r["val_loss"], r["epoch"]))


def read_split(name: str) -> list[dict]:
    """อ่านเฉพาะ train หรือ val"""
    if name not in ("train", "val"):
        raise ValueError(f"split ที่อ่านได้มีเฉพาะ train และ val: {name!r}")
    with (hw.DATA / f"{name}.jsonl").open(encoding="utf-8") as f:
        return [json.loads(line) for line in f]


def check_inputs(force: bool) -> dict:
    """ตรวจทุกอย่างที่ตรวจได้ก่อนเข้าช่วง train เพื่อไม่ให้เสียเวลาในช่วงที่จำกัด"""
    for p in (hw.DATA / "train.jsonl", hw.DATA / "val.jsonl", hw.DATA / "meta.json", OUT / "split.json"):
        if not p.exists():
            raise SystemExit(f"[train] ไม่พบ {p} · รัน prepare_data.py ก่อน")
    meta = json.loads((hw.DATA / "meta.json").read_text())
    if meta["fake"] and not all(os.environ.get(k) for k in ("HW_RESULTS", "HW_WORK", "HW_PHASE")):
        raise SystemExit("[train] ข้อมูลเป็นชุดสังเคราะห์ ต้องตั้ง HW_RESULTS HW_WORK HW_PHASE เป็นโฟลเดอร์ซ้อม")
    split = json.loads((OUT / "split.json").read_text())
    if set(split) != {"train", "val"}:
        raise SystemExit("[train] split.json ต้องมีเฉพาะ train และ val")
    for name in ("train", "val"):
        want = {r["id"]: r["sha256"] for r in split[name]}
        rows = read_split(name)
        got = {r["id"]: hw.sha256_file(hw.DATA / r["path"]) for r in rows}
        if want != got:
            raise SystemExit(f"[train] ภาพของ {name} ไม่ตรงกับ split.json · รัน prepare_data.py ใหม่")
    if (OUT / "train-log.csv").exists():
        if not force:
            raise SystemExit("[train] มี train-log.csv อยู่แล้ว · ใช้ --force เพื่อย้ายของเดิมไป WORK แล้วเทรนใหม่")
        old = hw.WORK / f"aborted_{int(time.time())}"
        old.mkdir(parents=True)
        for n in OUTPUTS:
            if (OUT / n).exists():
                shutil.move(OUT / n, old / n)
    return meta


def cache_images() -> None:
    """ย่อภาพทุกใบด้วย prompt.jpeg_bytes ก่อนเข้าช่วง train (ไบต์เดียวกับที่ eval และ Serving ส่งให้โมเดล)"""
    for name in ("train", "val"):
        for r in read_split(name):
            dst = CACHE / f"{r['id']}.jpg"
            if not dst.exists():
                dst.parent.mkdir(parents=True, exist_ok=True)
                tmp = dst.with_suffix(".part")
                tmp.write_bytes(prompt.jpeg_bytes(hw.DATA / r["path"]))
                os.replace(tmp, dst)


def first_start(now: float) -> float:
    """เวลาที่ช่วง train เริ่มครั้งแรก เก็บไว้ให้รอบที่รันซ้ำหลังล้มนับเพดานเวลาต่อจากเดิม"""
    if STATE.exists():
        t = json.loads(STATE.read_text())["first_start"]
        if now - t > PHASE_LIMIT_S - 2 * RESERVE_S:
            raise SystemExit(f"[train] ช่วง train เริ่มมาแล้ว {(now - t) / 60:.0f} นาที เหลือเวลาไม่พอในเพดาน 55 นาที "
                             f"(ถ้า heartbeat ไม่เคยบันทึกช่วง train ให้ลบ {STATE})")
        return t
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps({"first_start": now, "utc": hw.utc_ms()}))
    return now


def write_json(path: Path, obj) -> None:
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


# ---------------------------------------------------------------- distributed
class Dist:
    def __init__(self):
        import torch
        import torch.distributed as dist

        self.world = int(os.environ.get("WORLD_SIZE", "1"))
        self.rank = int(os.environ.get("RANK", "0"))
        self.local = int(os.environ.get("LOCAL_RANK", "0"))
        self.on = self.world > 1
        self.dist = dist
        if self.on:
            torch.cuda.set_device(self.local)
            dist.init_process_group("nccl", timeout=timedelta(minutes=30))

    @property
    def main(self) -> bool:
        return self.rank == 0

    def barrier(self) -> None:
        if self.on:
            self.dist.barrier()

    def bcast(self, obj):
        """ค่าจาก rank 0 ให้ทุก rank (ใช้กับการตัดสินใจเรื่องเวลา ให้ทุก rank หยุดพร้อมกัน)"""
        if not self.on:
            return obj
        box = [obj]
        self.dist.broadcast_object_list(box, src=0)
        return box[0]

    def gather(self, items: list) -> list:
        if not self.on:
            return items
        out = [None] * self.world
        self.dist.all_gather_object(out, items)
        return [x for part in out for x in part]

    def mean(self, value: float) -> float:
        if not self.on:
            return value
        import torch

        t = torch.tensor([value], dtype=torch.float64, device=f"cuda:{self.local}")
        self.dist.all_reduce(t)
        return float(t.item()) / self.world

    def close(self) -> None:
        if self.on:
            self.dist.destroy_process_group()


# ---------------------------------------------------------------- data -> tensors
class Encoder:
    """1 ใบ -> tensor · labels = -100 ทุกตำแหน่งยกเว้นคำตอบ JSON และ <|im_end|> · ประมวลผลภาพครั้งเดียว"""

    def __init__(self, processor):
        self.processor = processor
        self.prompt_text = processor.apply_chat_template(prompt.hf_messages(), tokenize=False, add_generation_prompt=True)
        self.end = "<|im_end|>"

    def image(self, row):
        from PIL import Image

        return Image.open(CACHE / f"{row['id']}.jpg").convert("RGB")

    def __call__(self, row) -> dict:
        import torch

        p = self.processor(text=[self.prompt_text], images=[self.image(row)], return_tensors="pt")
        ans = self.processor.tokenizer(row["target"] + self.end, add_special_tokens=False, return_tensors="pt")["input_ids"]
        n_prompt, n_ans = p["input_ids"].shape[1], ans.shape[1]
        out = {}
        for k, v in p.items():
            if torch.is_tensor(v) and v.dim() == 2 and v.shape[1] == n_prompt and k != "input_ids":
                fill = 1 if k == "attention_mask" else 0
                out[k] = torch.cat([v, torch.full((1, n_ans), fill, dtype=v.dtype)], dim=1)
            else:
                out[k] = v
        out["input_ids"] = torch.cat([p["input_ids"], ans], dim=1)
        out["labels"] = torch.cat([torch.full((1, n_prompt), -100, dtype=torch.long), ans], dim=1)
        return out


def to_dev(batch: dict, dev) -> dict:
    import torch

    return {k: (v.to(dev) if torch.is_tensor(v) else v) for k, v in batch.items()}


def evaluate(model, processor, encoder, rows, dev, dist: Dist, gen_batch: int, epoch: int) -> tuple[float, dict]:
    """val_loss (teacher forcing) และตัวชี้วัดของโจทย์จากการตอบจริง (greedy · max_tokens 256) บน validation ทั้งชุด"""
    import torch

    model.eval()
    mine = rows[dist.rank::dist.world]
    losses = []
    with torch.no_grad():
        for r in mine:
            losses.append(float(model(**to_dev(encoder(r), dev)).loss))
        tok = processor.tokenizer
        side, tok.padding_side = tok.padding_side, "left"
        preds = []
        for s in range(0, len(mine), gen_batch):
            chunk = mine[s:s + gen_batch]
            inp = processor(text=[encoder.prompt_text] * len(chunk), images=[encoder.image(r) for r in chunk],
                            padding=True, return_tensors="pt")
            n_in = inp["input_ids"].shape[1]
            gen = model.generate(**to_dev(inp, dev), max_new_tokens=hw.MAX_TOKENS, do_sample=False, use_cache=True,
                                 pad_token_id=tok.pad_token_id)
            for r, ids in zip(chunk, gen[:, n_in:]):
                text = tok.decode(ids, skip_special_tokens=True)
                preds.append({"id": r["id"], "text": text, "answer": hw.parse_model_text(text), "truth": r["truth"]})
        tok.padding_side = side
    model.train()
    losses, preds = dist.gather(losses), dist.gather(preds)
    preds.sort(key=lambda p: p["id"])
    if dist.main:
        hw.WORK.mkdir(parents=True, exist_ok=True)
        with (hw.WORK / f"val_epoch_{epoch}.jsonl").open("w", encoding="utf-8") as f:
            for p in preds:
                f.write(json.dumps(p, ensure_ascii=False) + "\n")
    m = hw.metrics([p["truth"] for p in preds], [p["answer"] for p in preds])
    return sum(losses) / len(losses), m


# ---------------------------------------------------------------- เทรน
def fit(args, dist: Dist, t_first: float, t_phase: float, wait_s: float) -> dict:
    import numpy as np
    import torch
    from peft import LoraConfig, get_peft_model
    from torch.nn.parallel import DistributedDataParallel as DDP
    from transformers import AutoProcessor, Qwen3VLForConditionalGeneration, set_seed

    set_seed(hw.SEED)
    random.seed(hw.SEED)
    np.random.seed(hw.SEED % 2**32)
    dev = torch.device(f"cuda:{dist.local}") if args.device == "cuda" else torch.device("cpu")
    train_rows, val_rows = read_split("train"), read_split("val")
    spe = steps_per_epoch(len(train_rows), dist.world, args.grad_accum)
    plan = {"epochs": args.epochs, "total": spe * args.epochs}

    processor = AutoProcessor.from_pretrained(args.model)
    encoder = Encoder(processor)
    model = Qwen3VLForConditionalGeneration.from_pretrained(
        args.model, dtype=torch.bfloat16 if dev.type == "cuda" else torch.float32, attn_implementation="sdpa").to(dev)
    model.config.use_cache = False
    model.gradient_checkpointing_enable(gradient_checkpointing_kwargs={"use_reentrant": False})
    model.enable_input_require_grads()
    n_total = sum(p.numel() for p in model.parameters())
    model = get_peft_model(model, LoraConfig(r=args.rank, lora_alpha=args.alpha, lora_dropout=LORA_DROPOUT,
                                             target_modules=LORA_TARGET, task_type="CAUSAL_LM"))
    trainable = [p for p in model.parameters() if p.requires_grad]
    n_train = sum(p.numel() for p in trainable)
    bad = [n for n, p in model.named_parameters() if p.requires_grad and ("visual" in n or "lm_head" in n)]
    if bad or not n_train:
        raise RuntimeError(f"LoRA ต้องอยู่เฉพาะส่วนภาษา: {bad[:3]}")
    net = DDP(model, device_ids=[dist.local]) if dist.on else model
    opt = torch.optim.AdamW(trainable, lr=args.lr, weight_decay=0.0)
    sched = torch.optim.lr_scheduler.LambdaLR(opt, lambda s: lr_factor(s, args.warmup, plan["total"]))

    OUT.mkdir(parents=True, exist_ok=True)
    ADAPTERS.mkdir(parents=True, exist_ok=True)
    tlog = CsvLog(OUT / "train-log.csv", TRAIN_HEAD) if dist.main else None
    vlog = CsvLog(OUT / "val-log.csv", VAL_HEAD) if dist.main else None
    hard = t_first + PHASE_LIMIT_S - RESERVE_S
    run = {"step": 0, "epochs": 0, "stopped_by": "epochs", "history": [], "train": [], "last_log": 0.0,
           "n_total": n_total, "n_train": n_train, "steps_per_epoch": spe}
    if dist.main:
        print(f"[train] {dist.world} GPU · train {len(train_rows)} · val {len(val_rows)} · {spe} steps/epoch · "
              f"LoRA {n_train:,} / {n_total:,} ({100 * n_train / n_total:.3f}%)", flush=True)
        time.sleep(max(0.0, t_phase + wait_s - time.time()))
    dist.barrier()
    t0 = dist.bcast(time.time())
    soft = min(t0 + args.max_minutes * 60, hard)
    run["t0"] = t0

    def mem_mb() -> int:
        return round(torch.cuda.memory_reserved(dev) / 2**20) if dev.type == "cuda" else 0

    def validate(epoch: int) -> None:
        val_loss, m = evaluate(model, processor, encoder, val_rows, dev, dist, args.gen_batch, epoch)
        row = {"epoch": epoch, "step": run["step"], "val_loss": val_loss, "val_metric": m["acc_all"], "metrics": m}
        run["history"].append(row)
        run["epochs"] = epoch
        if dist.main:
            vlog.row(hw.TAG, hw.utc_ms(), epoch, run["step"], f"{val_loss:.5f}", f"{m['acc_all']:.1f}")
            run["last_log"] = time.time()
            model.save_pretrained(ADAPTERS / f"epoch_{epoch}")
            print(f"[train] epoch {epoch} val_loss={val_loss:.4f} {json.dumps(m)} elapsed={(time.time() - t0) / 60:.1f}m",
                  flush=True)
        dist.barrier()

    net.train()
    epoch = 0
    while epoch < plan["epochs"]:
        epoch += 1
        mine = shard(len(train_rows), hw.SEED, epoch, dist.rank, dist.world)
        stop = False
        for s in range(0, len(mine), args.grad_accum):
            chunk = mine[s:s + args.grad_accum]
            loss_sum = 0.0
            for k, i in enumerate(chunk):
                b = to_dev(encoder(train_rows[i]), dev)
                sync = k == len(chunk) - 1
                ctx = net.no_sync() if dist.on and not sync else contextlib.nullcontext()
                with ctx:
                    out = net(**b)
                    (out.loss / len(chunk)).backward()
                loss_sum += float(out.loss)
            torch.nn.utils.clip_grad_norm_(trainable, 1.0)
            lr = opt.param_groups[0]["lr"]
            opt.step()
            sched.step()
            opt.zero_grad(set_to_none=True)
            run["step"] += 1
            loss = dist.mean(loss_sum / len(chunk))
            if dist.main:
                tlog.row(hw.TAG, hw.utc_ms(), run["step"], epoch, f"{loss:.5f}", f"{lr:.8g}", mem_mb())
                run["train"].append({"step": run["step"], "epoch": epoch, "loss": loss})
                run["last_log"] = time.time()
                if run["step"] % 10 == 0:
                    print(f"[train] epoch {epoch}/{plan['epochs']} step {run['step']}/{plan['total']} loss {loss:.4f} "
                          f"lr {lr:.2e} mem {mem_mb()} MB elapsed {(time.time() - t0) / 60:.1f}m", flush=True)
            stop = dist.bcast(time.time() >= soft)
            if stop:
                break
        if stop and s + args.grad_accum < len(mine):
            run["stopped_by"] = "time" if soft < hard else "phase_limit"
            validate(epoch)  # epoch ที่ค้าง: วัดเพื่อให้เลือก checkpoint จาก validation ได้
            break
        validate(epoch)
        if epoch == 1 and plan["epochs"] > 1:
            fits = dist.bcast(epochs_that_fit(time.time() - t0, 1, soft - t0, plan["epochs"]))
            if fits < plan["epochs"]:
                plan["epochs"], plan["total"] = fits, spe * fits  # lr ลดจนถึง 0 ทันใน epoch สุดท้ายที่ทำได้
                run["stopped_by"] = "epochs_reduced_to_fit_time"
                if dist.main:
                    print(f"[train] ลดจำนวน epoch จาก {args.epochs} เป็น {fits} ให้จบในเวลา", flush=True)
        if dist.bcast(time.time() >= soft) and epoch < plan["epochs"]:
            run["stopped_by"] = "time"
            break
    run["train_seconds"] = round(time.time() - t0, 1)
    run["plan"] = plan
    return run  # model และ optimizer ถูกคืนหน่วยความจำเมื่อออกจากฟังก์ชัน (main เรียก gc ก่อนรวม adapter)


# ---------------------------------------------------------------- ผลลัพธ์ (rank 0)
def merge(args, adapter_dir: Path) -> None:
    """รวม adapter ที่เลือกเข้ากับโมเดลตั้งต้น ไว้ที่ MERGED ให้ vLLM เปิดเป็นโมเดล trained"""
    import torch
    from peft import PeftModel
    from transformers import AutoProcessor, Qwen3VLForConditionalGeneration

    dev = "cuda:0" if args.device == "cuda" else "cpu"
    base = Qwen3VLForConditionalGeneration.from_pretrained(
        args.model, dtype=torch.bfloat16 if args.device == "cuda" else torch.float32).to(dev)
    merged = PeftModel.from_pretrained(base, str(adapter_dir)).merge_and_unload()
    tmp = hw.MERGED.with_name(hw.MERGED.name + ".tmp")
    shutil.rmtree(tmp, ignore_errors=True)
    merged.save_pretrained(tmp, safe_serialization=True)
    AutoProcessor.from_pretrained(args.model).save_pretrained(tmp)
    shutil.rmtree(hw.MERGED, ignore_errors=True)
    os.replace(tmp, hw.MERGED)


def pack_adapter(adapter_dir: Path, dst: Path) -> None:
    """adapter.tar.gz มีโฟลเดอร์ adapter/ (adapter_config.json + adapter_model.safetensors)"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".part")
    with tarfile.open(tmp, "w:gz") as tar:
        for f in sorted(adapter_dir.iterdir()):
            info = tar.gettarinfo(str(f), arcname=f"adapter/{f.name}")
            info.mtime, info.uid, info.gid, info.uname, info.gname = 0, 0, 0, "", ""
            with f.open("rb") as fh:
                tar.addfile(info, fh)
    os.replace(tmp, dst)


def draw_curves(path: Path, run: dict, best: dict) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    blue, orange, ink, muted, grid = "#257de0", "#f47230", "#191919", "#666666", "#e6e6e6"
    plt.rcParams.update({"font.size": 10, "text.color": ink, "axes.labelcolor": muted, "xtick.color": muted,
                         "ytick.color": muted, "axes.edgecolor": grid, "axes.titlesize": 11, "axes.titlelocation": "left"})
    spe = run["steps_per_epoch"]
    tr, hist = run["train"], run["history"]
    xs, ys = [t["step"] / spe for t in tr], [t["loss"] for t in tr]
    w = 10
    smooth = [sum(ys[max(0, i - w + 1):i + 1]) / len(ys[max(0, i - w + 1):i + 1]) for i in range(len(ys))]
    vx = [h["step"] / spe for h in hist]

    fig, (a, b) = plt.subplots(1, 2, figsize=(13, 4.4), dpi=130, facecolor="white")
    a.plot(xs, ys, color="#b7d3f2", lw=0.8, label="train loss (per optimizer step)")
    a.plot(xs, smooth, color=blue, lw=2, label=f"train loss (moving avg {w})")
    a.plot(vx, [h["val_loss"] for h in hist], "o-", color=orange, lw=2, ms=6, label="val loss")
    a.set(title="Loss (answer JSON tokens)", xlabel="epoch")
    a.set_ylim(bottom=0)
    a.legend(frameon=False)
    b.plot(vx, [h["val_metric"] for h in hist], "o-", color=blue, lw=2, ms=6)
    b.plot([best["step"] / spe], [best["val_metric"]], "o", ms=11, color=blue, mec="white", mew=2)
    b.set(title=f"Validation acc_all, % (selected epoch {best['epoch']}: {best['val_metric']:.1f})",
          xlabel="epoch", ylim=(0, 100))
    for ax in (a, b):
        ax.grid(axis="y", color=grid, lw=0.8)
        ax.set_axisbelow(True)
        ax.spines[["top", "right"]].set_visible(False)
    fig.suptitle(f"InvoiceFlow · Qwen3-VL-2B-Instruct + LoRA · {hw.TAG}", x=0.01, ha="left", fontsize=12)
    fig.tight_layout()
    fig.savefig(path)
    plt.close(fig)


def finish(args, run: dict, meta: dict, world: int) -> None:
    import peft
    import torch
    import transformers

    best = select_best(run["history"])
    adapter_dir = ADAPTERS / f"epoch_{best['epoch']}"
    archive = OUT / "weights" / "adapter.tar.gz"
    pack_adapter(adapter_dir, archive)
    merge(args, adapter_dir)
    effective = args.micro_batch * args.grad_accum * world
    write_json(OUT / "train-config.json", {
        "tag": hw.TAG, "base_model": hw.BASE_MODEL, "method": "lora", "seed": hw.SEED,
        "epochs": run["epochs"], "batch_size": effective, "learning_rate": args.lr, "image_size": hw.IMAGE_SIZE,
        "lora_rank": args.rank, "gpus": world,
        "selected_checkpoint": f"weights/adapter.tar.gz (epoch {best['epoch']} · acc_all สูงสุดบน validation "
                               f"{best['val_metric']:.1f} · val_loss {best['val_loss']:.4f})",
        "lora_alpha": args.alpha, "lora_dropout": LORA_DROPOUT,
        "lora_target": "Linear ของส่วนภาษา (q/k/v/o_proj · gate/up/down_proj) · visual และ lm_head ไม่ถูกเทรน",
        "micro_batch_per_gpu": args.micro_batch, "grad_accum": args.grad_accum, "warmup_steps": args.warmup,
        "lr_schedule": "linear warmup แล้ว linear decay ถึง 0", "optimizer": "AdamW (weight_decay 0)",
        "max_grad_norm": 1.0, "epochs_requested": args.epochs, "stopped_by": run["stopped_by"],
        "optimizer_steps": run["step"], "steps_per_epoch": run["steps_per_epoch"],
        "train_max_minutes": args.max_minutes, "max_tokens": hw.MAX_TOKENS, "temperature": hw.TEMPERATURE,
        "prompt": "results/train/prompt.md (ai/common/prompt.py)", "val_metric": "acc_all",
        "validation": [{k: h[k] for k in ("epoch", "step", "val_loss", "val_metric")} for h in run["history"]],
        "trainable_params": run["n_train"], "total_params": run["n_total"],
        "merged_model_dir": str(hw.MERGED), "dataset": meta.get("repo"), "dataset_revision": meta.get("revision"),
        "fake_data": meta["fake"],
        "versions": {"torch": torch.__version__, "transformers": transformers.__version__, "peft": peft.__version__},
        "gpu": torch.cuda.get_device_name(0) if torch.cuda.is_available() else "cpu",
    })
    write_json(OUT / "model-card.json", {
        "tag": hw.TAG, "base_model": hw.BASE_MODEL, "train_seconds": run["train_seconds"], "best_epoch": best["epoch"],
        "files": [{"name": archive.name, "sha256": hw.sha256_file(archive), "bytes": archive.stat().st_size}],
    })
    draw_curves(OUT / "curves.png", run, best)
    print(f"[train] เลือก epoch {best['epoch']} acc_all={best['val_metric']} (validation) · merged -> {hw.MERGED}", flush=True)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--epochs", type=int, default=4)
    ap.add_argument("--micro-batch", type=int, default=1, choices=[1], help="ใบต่อ forward ต่อ GPU (ความยาวไม่เท่ากัน)")
    ap.add_argument("--grad-accum", type=int, default=4)
    ap.add_argument("--lr", type=float, default=2e-4)
    ap.add_argument("--rank", type=int, default=16)
    ap.add_argument("--alpha", type=int, default=32)
    ap.add_argument("--warmup", type=int, default=10, help="warmup_steps (optimizer step)")
    ap.add_argument("--gen-batch", type=int, default=8, help="ใบต่อ batch ตอนให้โมเดลตอบบน validation")
    ap.add_argument("--max-minutes", type=float, default=float(os.environ.get("TRAIN_MAX_MINUTES") or 40))
    ap.add_argument("--model", default=hw.BASE_MODEL, help="ชื่อหรือโฟลเดอร์ของโมเดลตั้งต้น")
    ap.add_argument("--device", default="cuda", choices=["cuda", "cpu"], help="cpu ใช้ได้เฉพาะข้อมูลสังเคราะห์")
    ap.add_argument("--next-phase", default="eval", choices=hw.PHASES, help="ช่วงที่ตั้งเมื่อเทรนจบ")
    ap.add_argument("--force", action="store_true", help="ย้ายผลเดิมไป WORK แล้วเทรนใหม่")
    args = ap.parse_args()

    import torch

    if args.device == "cuda" and not torch.cuda.is_available():
        raise SystemExit("[train] torch มองไม่เห็น GPU")
    dist = Dist()
    if dist.on and args.device != "cuda":
        raise SystemExit("[train] DDP ต้องใช้ GPU")
    meta, t_first, t_phase = None, 0.0, 0.0
    wait_s = float(os.environ.get("HEARTBEAT_WAIT") or 65)
    if dist.main:
        meta = check_inputs(args.force)
        if args.device == "cpu" and not meta["fake"]:
            raise SystemExit("[train] ข้อมูลจริงต้องเทรนบน GPU")
        cache_images()
        prompt.write_prompt_md(OUT / "prompt.md")
        t_phase = time.time()
        t_first = first_start(t_phase)
        hw.set_phase("train")
    dist.barrier()
    t_first, t_phase = dist.bcast((t_first, t_phase))
    try:
        run = fit(args, dist, t_first, t_phase, wait_s)
        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
        if dist.main:
            finish(args, run, meta, dist.world)
            time.sleep(max(0.0, run["last_log"] + wait_s - time.time()))
    except BaseException:
        if dist.main:
            hw.set_phase("setup")  # ไม่ให้ช่วง train เดินต่อโดยไม่มีการเทรน
        raise
    finally:
        dist.close()
    if dist.main:
        hw.set_phase(args.next_phase)
        print(f"[train] เสร็จ · ช่วง train {(time.time() - t_first) / 60:.1f} นาที · PHASE={args.next_phase} · {OUT}",
              flush=True)


if __name__ == "__main__":
    main()
