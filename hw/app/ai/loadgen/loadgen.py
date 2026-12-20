#!/usr/bin/env python3
"""InvoiceFlow · วัดผ่าน NGINX 127.0.0.1:8080 บนเครื่องที่เช่า (Python 3.10+, aiohttp, Pillow)

เปิด bash ai/serve/cluster.sh start c3 baseline แล้วใช้คำสั่งต่อไปนี้
    python3 ai/loadgen/loadgen.py eval --set val --model baseline
    python3 ai/loadgen/loadgen.py eval --set hidden --model baseline
เปิด c3 trained แล้วทำซ้ำทั้งสองชุดด้วย --model trained
    python3 ai/loadgen/loadgen.py compare
เปิด c1, c2 และ c3 trained ทีละแบบ แล้ววัดแต่ละแบบด้วย
    python3 ai/loadgen/loadgen.py --config c1
หลังวัด c3 ให้คงระบบไว้ แล้วรัน
    python3 ai/loadgen/loadgen.py failover
    python3 ai/loadgen/loadgen.py summarize
    python3 ai/loadgen/loadgen.py test

ซ้อมด้วย FAKE=1 หน้า cluster.sh และเติม --rehearsal ทุกคำสั่ง
ใช้ HW_FAKE_ROOT หรือ /tmp/invoiceflow-fake ของ B10 · ย่อเวลาและวัด 3 ขั้นแรก
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import gzip
import json
import math
import os
import shutil
import signal
import subprocess
import sys
import time
import unittest
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Iterable, Sequence

AI = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AI))
from common import hw, prompt  # noqa: E402

CONFIGS = ("c1", "c2", "c3")
MODELS = ("baseline", "trained")
LEVELS = (1, 2, 4, 8, 16, 32, 64, 128, 256, 512)
SLO_TTFT_MS, SLO_SPEED_TPS, SLO_ERROR_PCT = 3000, 15, 1
EVAL_CONCURRENCY, TIMEOUT_S = 4, 60
BASE_URL = "http://127.0.0.1:8080"
CLUSTER = AI / "serve" / "cluster.sh"


class Protocol:
    def __init__(self, rehearsal: bool):
        self.rehearsal = rehearsal
        self.levels = LEVELS[:3] if rehearsal else LEVELS
        self.warmup, self.measure = (0.2, 1.2) if rehearsal else (10, 60)
        self.stop, self.recover, self.duration = (3, 4, 9) if rehearsal else (30, 40, 90)
        if rehearsal:
            root = Path(os.getenv("HW_FAKE_ROOT") or "/tmp/invoiceflow-fake").expanduser().resolve()
            if root == Path("~/hw").expanduser().resolve():
                raise SystemExit("แยก HW_FAKE_ROOT ออกจาก ~/hw ก่อนซ้อม")
            self.results, self.data, self.hidden = root / "results", root / "data", root / "hidden_eval"
            self.work, self.secret, self.phase = root / "work", root / "secret", root / "PHASE"
        else:
            self.results, self.data, self.hidden = hw.RESULTS, hw.DATA, hw.HIDDEN
            self.work, self.phase = hw.WORK, hw.PHASE_FILE
            self.secret = Path(os.getenv("HW_SECRET") or "~/hw/secret").expanduser()
        self.serving = self.results / "serving"
        self.raw = self.serving / "loadgen_raw.jsonl"
        self.timeline = self.serving / "failover_timeline.json"
        self.summary = self.serving / "summary.json"
        self.quality = self.results / "quality"
        self.val = self.results / "train" / "val_predictions.jsonl"

    async def enter_phase(self, name: str):
        if self.rehearsal:
            self.phase.parent.mkdir(parents=True, exist_ok=True)
            self.phase.write_text(name + "\n")
            return
        before = hw.get_phase()
        if before != name:
            hw.set_phase(name)
            # ให้ recorder เห็นช่วงใหม่ก่อนส่งคำขอแรก
            await asyncio.sleep(6 if before in ("eval", "load", "failover") else 65)

    def cluster(self, command: str) -> dict:
        env = dict(os.environ, FAKE=str(int(self.rehearsal)), HW_RESULTS=str(self.results),
                   HW_WORK=str(self.work), HW_SECRET=str(self.secret))
        p = subprocess.run(["bash", str(CLUSTER), command], stdout=subprocess.PIPE, text=True,
                           env=env, check=True, timeout=1000)
        return json.loads(p.stdout.strip().splitlines()[-1])

    def api_key(self) -> str:
        path = self.secret / "api_key.env"
        if path.is_file():
            for line in path.read_text().splitlines():
                if line.startswith("AI_API_KEY="):
                    return line.split("=", 1)[1].strip()
        if os.getenv("AI_API_KEY"):
            return os.environ["AI_API_KEY"]
        raise SystemExit(f"ไม่พบ AI_API_KEY ใน {path}")


def log(*a) -> None:
    print(*a, flush=True)


# ---- เวลา: ทุกไฟล์ผลละเอียดถึง ms · ตัวเลขทุกตัวคิดจาก ms ที่บันทึก จึงตรงกับที่ hw_checker คิดซ้ำ ----
def iso(ms: int) -> str:
    return f"{time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime(ms // 1000))}.{ms % 1000:03d}Z"


def ms_of(text: str) -> int:
    d = datetime.fromisoformat(text.replace("Z", "+00:00")) - datetime(1970, 1, 1, tzinfo=timezone.utc)
    return (d.days * 86400 + d.seconds) * 1000 + d.microseconds // 1000


class Clock:
    """แปลง time.monotonic() เป็น UTC ms โดยยึดเวลาจริงจุดเดียว latency จึงไม่เพี้ยนเมื่อ NTP ปรับนาฬิกา"""

    def __init__(self):
        self.offset = time.time() - time.monotonic()

    def ms(self, mono: float) -> int:
        return int((mono + self.offset) * 1000)

    def iso(self, mono: float) -> str:
        return iso(self.ms(mono))


# ---- ไฟล์ ----
def open_text(path: Path):
    """อ่านไฟล์ผล หรือ .gz ของไฟล์นั้นถ้าบีบอัดก่อน commit แล้ว"""
    gz = path.with_name(path.name + ".gz")
    if not path.exists() and gz.exists():
        return gzip.open(gz, "rt", encoding="utf-8")
    return open(path, encoding="utf-8")


def read_jsonl(path: Path) -> list[dict]:
    try:
        with open_text(path) as f:
            return [json.loads(line) for line in f if line.strip()]
    except FileNotFoundError:
        return []


def write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def make_rehearsal_data(p: Protocol, which: str):
    """สร้างชุดซ้อมเล็กเฉพาะเมื่อยังไม่มีข้อมูล ไม่อ่านชุดลับจริง"""
    from PIL import Image, ImageDraw

    hidden = which == "hidden"
    folder = p.hidden if hidden else p.data
    index = folder / ("manifest.csv" if hidden else "val.jsonl")
    if index.exists():
        return
    folder.mkdir(parents=True, exist_ok=True)
    rows = []
    for i in range(26 if hidden else 8):
        item = f"{which}_{i:04d}"
        path = folder / f"{item}.jpg"
        image = Image.new("RGB", (320, 448), "white")
        ImageDraw.Draw(image).multiline_text((20, 30), f"INVOICE {i}\n10/15/2012\nSeller\nClient\n$ 100,00\n$ 7,00\n$ 107,00", fill="black")
        image.save(path)
        row = {"id": item, "sha256": hw.sha256_file(path)}
        if not hidden:
            row.update(path=path.name, truth={"invoice_no": str(i), "invoice_date": "10/15/2012",
                       "seller": "Seller", "client": "Client", "net_c": 10000, "vat_c": 700, "gross_c": 10700})
        rows.append(row)
    if hidden:
        with index.open("w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=["id", "sha256"])
            writer.writeheader()
            writer.writerows(rows)
    else:
        index.write_text("".join(json.dumps(r) + "\n" for r in rows))


def load_items(p: Protocol, which: str, stream: bool) -> list[dict]:
    """ตรวจ id และ sha256 แล้วเตรียม payload ทั้งชุดก่อนเริ่มจับเวลา"""
    if p.rehearsal:
        make_rehearsal_data(p, which)
    if which == "val":
        rows = read_jsonl(p.data / "val.jsonl")
        for r in rows:
            r["path"] = p.data / r["path"]
        if not p.rehearsal:
            split = json.loads((p.results / "train/split.json").read_text())["val"]
            if {r["id"]: r["sha256"] for r in rows} != {r["id"]: r["sha256"] for r in split}:
                raise SystemExit("val.jsonl ไม่ตรงกับ split.json")
    else:
        with (p.hidden / "manifest.csv").open(newline="", encoding="utf-8-sig") as f:
            rows = [{k.strip(): v.strip() for k, v in r.items()} for r in csv.DictReader(f)]
        files = [f for f in p.hidden.rglob("*") if f.is_file() and f.name != "manifest.csv"]
        for r in rows:
            matches = [f for f in files if r["id"] in (f.name, f.stem)]
            if len(matches) != 1:
                raise SystemExit(f"ต้องพบภาพเดียวสำหรับ {r['id']}")
            r["path"] = matches[0]
    items = {r["id"]: r for r in rows}
    if not items or "" in items or len(items) != len(rows):
        raise SystemExit(f"id ของชุด {which} ว่างหรือซ้ำ")
    if not p.rehearsal and len(rows) != (26 if which == "hidden" else 50):
        raise SystemExit(f"จำนวนภาพของชุด {which} ไม่ครบ")
    for r in rows:
        if hw.sha256_file(r["path"]) != r["sha256"].lower():
            raise SystemExit(f"sha256 ไม่ตรงสำหรับ {r['id']}")
        body = prompt.request_body(prompt.image_data_url(r["path"]), stream)
        r["body"] = json.dumps(body, separators=(",", ":")).encode()
    return [items[i] for i in hw.order(items)]


def session(p: Protocol):
    import aiohttp

    headers = {"Authorization": "Bearer " + p.api_key(), "Content-Type": "application/json"}
    # total ครอบคลุมตั้งแต่เปิด socket ถึงจบสตรีม ปิดการปัด timeout ขึ้นเป็นวินาทีถัดไป
    return aiohttp.ClientSession(headers=headers, connector=aiohttp.TCPConnector(limit=0),
                                 timeout=aiohttp.ClientTimeout(total=TIMEOUT_S, ceil_threshold=TIMEOUT_S + 1))


async def verify_cluster(p: Protocol, client, config: str, model: str):
    # ตรวจรุ่นจาก state ของ cluster.sh โดยไม่ส่งคำขอวัดผลไป upstream โดยตรง
    state = p.work / "serve/state"
    hint = f"{'FAKE=1 ' if p.rehearsal else ''}bash {CLUSTER} start {config} {model}"
    if not state.exists():
        raise SystemExit(f"ไม่พบ state ของ cluster · {hint}")
    values = dict(line.split("=", 1) for line in state.read_text().splitlines())
    async with client.get(BASE_URL + "/health", allow_redirects=False) as r:
        health = await r.json()
    if (health.get("config"), values["CONFIG"], values["MODEL"]) != (config, config, model):
        raise SystemExit(f"ตรวจสอบแบบหรือโมเดล · {hint}")


async def read_stream(response, row: dict, clock: Clock):
    """SSE ของ vLLM · ไม่จับเวลาจาก role/ข้อความว่าง · ใช้จำนวน token จริงจาก usage"""
    async for raw in response.content:
        if not raw.startswith(b"data:"):
            continue
        data = raw[5:].strip()
        if data == b"[DONE]":
            row["stream_broken"] = False
            if not row["t_first"] or row["completion_tokens"] < 2:
                row["error"] = "empty_answer" if not row["t_first"] else "completion_tokens_lt_2"
            return
        # หลังได้ข้อความแรกแล้ว อ่านเฉพาะ chunk ที่มี usage หรือ error ให้ตัวยิงรับ 512 สตรีมพร้อมกันได้โดยไม่ถ่วงผลวัด
        if row["t_first"] and b'"usage":{' not in data and b'"usage": {' not in data and b'"error"' not in data:
            continue
        event = json.loads(data)
        if "error" in event:
            row["error"] = "stream_error"
            return
        choices = event.get("choices")
        if choices and not row["t_first"] and (choices[0].get("delta") or {}).get("content"):
            row["t_first"] = clock.iso(time.monotonic())
        usage = event.get("usage")
        if usage:
            row["completion_tokens"] = int(usage["completion_tokens"])
    row["error"] = "stream_broken"


def parse_answer(body: bytes, raw: dict) -> dict:
    doc = json.loads(body)
    choice = doc["choices"][0]
    text = raw["text"] = choice["message"]["content"]
    raw["completion_tokens"] = int(doc["usage"]["completion_tokens"])
    tokens = hw.main_value_logprobs(text, choice["logprobs"]["content"])
    raw["logprobs"] = tokens
    answer = hw.parse_model_text(text)
    if answer is None:
        raise ValueError("invalid invoice JSON")
    answer["conf_pct"] = hw.conf_pct([t["logprob"] for t in tokens])
    return answer


async def ask_once(client, clock: Clock, item: dict, stream: bool) -> dict:
    import aiohttp

    row = {"tag": hw.TAG, "request_id": None, "x_upstream": None, "status": 0, "error": None}
    if stream:
        row.update(t_first=None, stream_broken=False, completion_tokens=0)
    else:
        row.update(id=item["id"], answer=None, raw={"text": "", "logprobs": [], "completion_tokens": 0})
        if "truth" in item:
            row["truth"] = item["truth"]
    row["t_start" if stream else "t_send"] = clock.iso(time.monotonic())
    try:
        async with client.post(BASE_URL + "/v1/chat/completions", data=item["body"], allow_redirects=False) as response:
            row.update(status=response.status, request_id=response.headers.get("X-Request-Id"),
                       x_upstream=response.headers.get("X-Upstream"))
            if response.status != 200:
                row["error"] = f"http_{response.status}"
                await response.read()
            elif stream:
                row["stream_broken"] = True  # เปลี่ยนกลับเฉพาะเมื่ออ่านถึง [DONE]
                await read_stream(response, row, clock)
            else:
                body = await response.read()
                row["t_recv"] = clock.iso(time.monotonic())
                row["answer"] = parse_answer(body, row["raw"])
    except asyncio.TimeoutError:
        row.update(status=0, error="timeout")
    except (aiohttp.ClientError, OSError) as e:
        row["error"] = "stream_broken" if row.get("stream_broken") else type(e).__name__
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, OverflowError) as e:
        row["error"] = f"bad_answer: {type(e).__name__}"
    row.setdefault("t_end" if stream else "t_recv", clock.iso(time.monotonic()))
    return row


async def run_eval(p: Protocol, client, which: str, model: str, resume: bool, stop: asyncio.Event):
    out = p.val if which == "val" else p.quality / ("baseline_predictions.jsonl" if model == "baseline" else "predictions.jsonl")
    have = [r["id"] for r in read_jsonl(out) if r["model"] == model]
    if len(set(have)) != len(have) or (have and not resume):
        raise SystemExit(f"{out.name} มีผลของ {model} แล้ว ห้ามส่งซ้ำ (--resume ส่งเฉพาะที่ขาด)")
    await verify_cluster(p, client, "c3", model)
    items = load_items(p, which, False)
    if set(have) - {r["id"] for r in items}:
        raise SystemExit("id ในผลเดิมไม่ตรงกับชุดวัดผล")
    if which == "hidden":
        src, dst = p.hidden / "manifest.csv", p.quality / "manifest.csv"
        p.quality.mkdir(parents=True, exist_ok=True)
        if not dst.exists():
            shutil.copyfile(src, dst)
        elif dst.read_bytes() != src.read_bytes():
            raise SystemExit("manifest.csv ไม่ตรงกับรอบก่อน")
    await p.enter_phase("eval")
    queue = iter(r for r in items if r["id"] not in have)
    clock, seen = Clock(), Counter()

    async def lane():
        while not stop.is_set() and (item := next(queue, None)) is not None:
            row = await ask_once(client, clock, item, False)
            hw.append_jsonl(out, dict(row, model=model))
            seen["error" if row["error"] else row["x_upstream"]] += 1
            if row["status"] == 401:
                stop.set()

    await asyncio.gather(*(lane() for _ in range(EVAL_CONCURRENCY)))
    log(f"[eval] {which} {model} · {dict(seen)} -> {out}")
    if sum(seen.values()) + len(have) < len(items):
        raise SystemExit("หยุดก่อนครบ ทำต่อด้วย --resume")


def compare(rows: list[dict]) -> dict:
    by = {m: {r["id"]: r for r in rows if r["model"] == m} for m in MODELS}
    if not by["baseline"] or by["baseline"].keys() != by["trained"].keys() or len(rows) != 2 * len(by["trained"]):
        raise SystemExit("[compare] ต้องมีผลของทั้ง 2 โมเดล ครบ id เดียวกันและไม่ซ้ำ")
    out = {}
    for m in MODELS:
        truths, answers = [r["truth"] for r in by[m].values()], [r["answer"] for r in by[m].values()]
        out[m] = {**hw.metrics(truths, answers), "errors": sum(a is None for a in answers)}
    out["gain_pp"] = round(out["trained"]["acc_all"] - out["baseline"]["acc_all"], 1)
    return out


def percentile(values: Iterable[float], q: float):
    """nearest-rank: p(q) = xs[ceil(q * len(xs)) - 1] · ไม่มีค่า = None"""
    xs = sorted(values)
    return xs[math.ceil(q * len(xs)) - 1] if xs else None


def first_runs(levels: Sequence[dict]) -> list[dict]:
    """รอบแรกของแต่ละขั้น เรียงตาม N"""
    best: dict[int, dict] = {}
    for s in levels:
        if s["n"] not in best or s["run"] < best[s["n"]]["run"]:
            best[s["n"]] = s
    return [best[n] for n in sorted(best)]


def capacity(levels: Sequence[dict]) -> int:
    return max((s["n"] for s in first_runs(levels) if s["pass"]), default=0)


def stopped(levels: Sequence[dict], steps=LEVELS) -> bool:
    done = first_runs(levels)
    if [s["n"] for s in done] != list(steps[:len(done)]):
        return False
    return len(done) == len(steps) or (len(done) >= 2 and not done[-1]["pass"] and not done[-2]["pass"])


def is_error(row: dict) -> bool:
    return (row["status"] != 200 or row["error"] is not None or row["stream_broken"]
            or (row["completion_tokens"] or 0) < 2 or not row["t_first"] or not row["t_end"])


def read_levels(path: Path) -> dict[tuple[str, int, int], list[dict]]:
    levels = defaultdict(list)
    for r in read_jsonl(path):
        levels[r["config"], r["n"], r["run"]].append(r)
    return levels


def level_stats(n: int, run: int, rows: Sequence[dict], warmup_s=10, measure_s=60) -> dict:
    """ใช้ ms ตามที่บันทึกจริง รวมคำขอที่เริ่มก่อนปิดหน้าต่างและจบหลังหน้าต่าง"""
    lo, hi = round(warmup_s * 1000), round((warmup_s + measure_s) * 1000)
    ttft, speeds, tokens, counted = [], [], 0, 0
    for r in rows:
        start = ms_of(r["t_start"])
        if not lo <= start - ms_of(r["level_start"]) < hi:
            continue
        counted += 1
        if not is_error(r):
            first = ms_of(r["t_first"])
            ttft.append(first - start)
            speeds.append((r["completion_tokens"] - 1) * 1000 / max(1, ms_of(r["t_end"]) - first))
            tokens += r["completion_tokens"]
    errors = counted - len(ttft)
    p95, p5 = percentile(ttft, 0.95), percentile(speeds, 0.05)
    return {
        "n": n, "run": run, "requests": counted, "errors": errors,
        "error_rate_pct": errors * 100 / counted if counted else None,
        "throughput_rps": len(ttft) / measure_s, "tokens_per_s": tokens / measure_s,
        "ttft_p95_ms": p95, "speed_p5_tps": p5,
        "pass": (p95 is not None and p95 <= SLO_TTFT_MS and p5 >= SLO_SPEED_TPS
                 and errors * 100 < SLO_ERROR_PCT * counted),
    }


def failover_stats(n: int, rows: Sequence[dict], stop=30, recover=40, duration=90) -> dict:
    """ใช้เวลาหยุดจริงที่แนบใน raw หลัง cluster.sh ตอบ · ไม่ต้องอาศัยไฟล์อื่นในการคำนวณซ้ำ"""
    t0 = ms_of(rows[0]["level_start"])
    actual = next((ms_of(r["stop_utc"]) for r in rows if r.get("stop_utc")), t0 + stop * 1000)
    bins = ("0_30", "30_40", "40_90")
    counts = {f"{k}_{b}": 0 for b in bins for k in ("requests", "errors", "stream_broken")}
    for r in rows:
        start = ms_of(r["t_start"]) - t0
        if not 0 <= start < duration * 1000:
            continue
        part = 0 if start < stop * 1000 else 1 if start < recover * 1000 else 2
        if part == 0 and (not r["t_end"] or ms_of(r["t_end"]) > actual):
            part = 1
        b = bins[part]
        counts[f"requests_{b}"] += 1
        counts[f"errors_{b}"] += is_error(r)
        counts[f"stream_broken_{b}"] += int(r["stream_broken"])
    return {"n_users": n, **counts, "pass": counts["errors_40_90"] == 0}


def config_levels(p: Protocol, levels: dict, config: str) -> list[dict]:
    return [level_stats(n, run, rows, p.warmup, p.measure)
            for (c, n, run), rows in sorted(levels.items()) if c == config]


def summarize(p: Protocol) -> dict:
    levels = read_levels(p.raw)
    out = {"tag": hw.TAG, "slo": {"ttft_p95_ms": SLO_TTFT_MS, "speed_p5_tps": SLO_SPEED_TPS,
                                   "error_rate_pct": SLO_ERROR_PCT}}
    for c in CONFIGS:
        stats = config_levels(p, levels, c)
        if not stopped(stats, p.levels):
            raise SystemExit(f"[summarize] {c} ยังวัดไม่ครบตามกติกาหยุด")
        out[c] = {"capacity": capacity(stats), "levels": stats}
    n = max(1, out["c3"]["capacity"] // 2)
    rows = levels.get(("failover", n, 1))
    if not rows or not any(r.get("stop_utc") for r in rows):
        raise SystemExit(f"[summarize] ไม่มีผล failover N={n} หรือขาดเวลาหยุด GPU 1")
    out["failover"] = failover_stats(n, rows, p.stop, p.recover, p.duration)
    if not out["failover"]["requests_40_90"]:
        raise SystemExit("[summarize] ไม่มีคำขอในช่วงหลังฟื้นตัว")
    write_json(p.summary, out)
    return out


async def run_level(p: Protocol, client, config: str, n: int, run: int, items: list[dict], stop: asyncio.Event):
    """ใช้ 1 coroutine ต่อผู้ใช้ รอคำขอที่เริ่มแล้วทุกคำขอก่อนขึ้นขั้นใหม่"""
    failover = config == "failover"
    duration = p.duration if failover else p.warmup + p.measure
    clock, t0, cpu = Clock(), time.monotonic(), time.process_time()
    meta = {"config": config, "n": n, "run": run, "level_start": clock.iso(t0)}
    timeline, rows = {}, []

    async def user(u: int):
        j = 0
        while not stop.is_set() and time.monotonic() < t0 + duration:
            item = items[(u + j) % len(items)]
            j += 1
            row = await ask_once(client, clock, item, True)
            row.update(meta, user=u, item_id=item["id"])
            if timeline:
                row["stop_utc"] = timeline["stop_utc"]
            hw.append_jsonl(p.raw, row)
            rows.append(row)
            if row["status"] == 401:
                stop.set()

    async def stop_gpu1():
        await asyncio.sleep(max(0, t0 + p.stop - time.monotonic()))
        if stop.is_set():
            return
        try:
            got = await asyncio.to_thread(p.cluster, "stop-gpu1")
            timeline.update(tag=hw.TAG, t0_utc=meta["level_start"], n_users=n, restart_utc=None, **got)
            write_json(p.timeline, timeline)
            log(f"[failover] หยุด GPU 1 เวลา {got['stop_utc']}")
        except Exception:
            stop.set()
            raise

    tasks = [asyncio.create_task(user(u)) for u in range(n)]
    if failover:
        tasks.append(asyncio.create_task(stop_gpu1()))
    try:
        await asyncio.gather(*tasks)
        if failover and (stop.is_set() or not timeline):
            raise SystemExit("[failover] หยุดก่อนครบช่วงวัด")
    finally:
        if failover:
            stop.set()
            await asyncio.gather(*tasks, return_exceptions=True)
            if timeline:
                await asyncio.sleep(max(0, t0 + duration - time.monotonic()))
                timeline.update(await asyncio.to_thread(p.cluster, "start-gpu1"))
                write_json(p.timeline, timeline)
    if not rows or any(r["status"] == 401 for r in rows):
        raise SystemExit("ไม่มีผลหรือ API key ไม่ถูกต้อง")
    busy = (time.process_time() - cpu) / (time.monotonic() - t0)
    if busy > 0.85:
        log(f"[warn] ตัวยิงโหลดใช้ CPU {busy:.0%} ของ 1 core · ผลขั้นนี้อาจช้าเพราะตัวยิงเอง ไม่ใช่ระบบ")
    return rows


async def loadgen(p: Protocol, client, config: str, resume: bool, rerun: bool, stop: asyncio.Event):
    done = config_levels(p, read_levels(p.raw), config)
    if done and not (resume or rerun):
        raise SystemExit(f"[loadgen] มีผลของ {config} แล้ว · ใช้ --resume หรือ --rerun")
    stats = [] if rerun else first_runs(done)
    await verify_cluster(p, client, config, "trained")
    items = load_items(p, "hidden", True)
    await p.enter_phase("load")
    for n in p.levels:
        if stopped(stats, p.levels):
            break
        if any(s["n"] == n for s in stats):
            continue
        run = max((s["run"] for s in done if s["n"] == n), default=0) + 1
        rows = await run_level(p, client, config, n, run, items, stop)
        if stop.is_set():
            raise SystemExit(f"หยุดระหว่าง {config} N={n} · บันทึกทุกคำขอที่ส่งแล้ว")
        s = level_stats(n, run, rows, p.warmup, p.measure)
        stats.append(s)
        log(f"{config} N={n} run={run} · {s}")
    log(f"[loadgen] {config} ความจุ = {capacity(stats)} คน")


async def failover(p: Protocol, client, stop: asyncio.Event):
    levels = read_levels(p.raw)
    if p.timeline.exists() or any(c == "failover" for c, _, _ in levels):
        raise SystemExit("[failover] มีผลของ failover แล้ว ไม่รันซ้ำ")
    c3 = config_levels(p, levels, "c3")
    if not stopped(c3, p.levels):
        raise SystemExit("[failover] วัดความจุของ c3 ให้จบก่อน")
    n = max(1, capacity(c3) // 2)
    await verify_cluster(p, client, "c3", "trained")
    items = load_items(p, "hidden", True)
    await p.enter_phase("failover")
    rows = await run_level(p, client, "failover", n, 1, items, stop)
    log("[failover]", failover_stats(n, rows, p.stop, p.recover, p.duration))


class Percentile(unittest.TestCase):
    def test_example_from_problem(self):
        """มี 20 ค่า: p95 = ค่าลำดับที่ 19 · p5 = ค่าลำดับที่ 1"""
        xs = list(range(1, 21))
        self.assertEqual(percentile(reversed(xs), 0.95), 19)
        self.assertEqual(percentile(xs, 0.05), 1)

    def test_small_and_empty(self):
        self.assertEqual(percentile([7], 0.95), 7)
        self.assertEqual(percentile([1, 2], 0.95), 2)
        self.assertIsNone(percentile([], 0.95))

    def test_float_rank_is_exact(self):
        """ceil(0.95 * n) ต้องไม่เพี้ยนจากเลขทศนิยมเมื่อ 0.95n เป็นจำนวนเต็ม"""
        for n in range(20, 200_000, 20):
            self.assertEqual(math.ceil(0.95 * n), 19 * n // 20)


class Measurement(unittest.TestCase):
    @staticmethod
    def row(start, ttft=3000, speed_ms=1000, tokens=16, broken=False):
        return {"level_start": iso(0), "t_start": iso(start), "t_first": iso(start + ttft),
                "t_end": iso(start + ttft + speed_ms), "completion_tokens": tokens, "status": 200,
                "stream_broken": broken, "error": "stream_broken" if broken else None}

    def test_window_edges(self):
        rows = [self.row(ms) for ms in (9999, 10000, 69999, 70000)]
        s = level_stats(1, 1, rows)
        self.assertEqual((s["requests"], s["ttft_p95_ms"], s["speed_p5_tps"], s["pass"]), (2, 3000, 15, True))
        self.assertAlmostEqual(s["throughput_rps"], 2 / 60)
        self.assertAlmostEqual(s["tokens_per_s"], 32 / 60)

    def test_slo_edges(self):
        ok = self.row(10000)
        bad = self.row(10000, tokens=1)
        self.assertFalse(level_stats(1, 1, [ok] * 99 + [bad])["pass"])
        self.assertTrue(level_stats(1, 1, [ok] * 100 + [bad])["pass"])
        self.assertFalse(level_stats(1, 1, [self.row(10000, ttft=3001)])["pass"])
        self.assertFalse(level_stats(1, 1, [self.row(10000, speed_ms=1001)])["pass"])
        self.assertFalse(level_stats(1, 1, [bad])["pass"])
        self.assertEqual(level_stats(1, 1, [self.row(10000, speed_ms=0)])["speed_p5_tps"], 15000)

    def test_capacity_and_stop(self):
        def lv(*flags):
            return [{"n": n, "run": 1, "pass": f} for n, f in zip(LEVELS, flags)]
        self.assertEqual(capacity(lv(True, True, False, True, False, False)), 8)
        self.assertEqual(capacity(lv(False, False)), 0)
        self.assertTrue(stopped(lv(True, False, False)))
        self.assertFalse(stopped(lv(True, False, True, False)))
        self.assertTrue(stopped(lv(*[True] * len(LEVELS))))
        self.assertFalse(stopped([]))
        self.assertFalse(stopped([{"n": 4, "run": 1, "pass": False}, {"n": 8, "run": 1, "pass": False}]))
        self.assertEqual(capacity(lv(True, False) + [{"n": 2, "run": 2, "pass": True}]), 1)  # ใช้รอบแรก

    def test_failover_bins(self):
        rows = [self.row(t, ttft=10, speed_ms=40, broken=True) for t in (0, 29900, 29990, 30000, 39999, 90000)]
        rows.append(dict(self.row(40000), stop_utc=iso(30020)))
        stats = failover_stats(4, rows)
        self.assertEqual((stats["errors_0_30"], stats["errors_30_40"], stats["errors_40_90"]), (2, 3, 0))
        self.assertEqual(stats["stream_broken_30_40"], 3)
        self.assertTrue(stats["pass"])
        self.assertFalse(failover_stats(4, rows + [self.row(89999, broken=True)])["pass"])

    def test_sse(self):
        async def chunks():
            yield b'data: {"choices":[{"delta":{"content":""}}]}'
            self.assertIsNone(row["t_first"])
            yield b'data: {"choices":[{"delta":{"content":" "}}]}'
            yield b'data: {"choices":[],"usage":{"completion_tokens":2}}'
            if complete:
                yield b'data: [DONE]'

        for complete in (False, True):
            row = {"t_first": None, "stream_broken": True, "error": None, "completion_tokens": 0}
            asyncio.run(read_stream(SimpleNamespace(content=chunks()), row, Clock()))
            self.assertIsNotNone(row["t_first"])
            self.assertEqual(row["completion_tokens"], 2)
            self.assertEqual(row["stream_broken"], not complete)
            self.assertEqual(row["error"] is None, complete)


async def measure(p: Protocol, args):
    stop = asyncio.Event()
    for s in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(s, stop.set)
    async with session(p) as client:
        if args.command == "eval":
            await run_eval(p, client, args.which, args.model, args.resume, stop)
        elif args.command == "failover":
            await failover(p, client, stop)
        else:
            await loadgen(p, client, args.config, args.resume, args.rerun, stop)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", nargs="?", choices=("eval", "compare", "loadgen", "failover", "summarize", "test"))
    ap.add_argument("--set", dest="which", choices=("val", "hidden"))
    ap.add_argument("--model", choices=MODELS)
    ap.add_argument("--config", choices=CONFIGS)
    ap.add_argument("--rehearsal", action="store_true")
    again = ap.add_mutually_exclusive_group()
    again.add_argument("--resume", action="store_true")
    again.add_argument("--rerun", action="store_true")
    args = ap.parse_args()
    args.command = args.command or ("eval" if args.which else "loadgen")
    if args.command == "eval" and (not args.which or not args.model or args.rerun):
        ap.error("eval ต้องระบุ --set และ --model และห้าม --rerun")
    if args.command == "loadgen" and (not args.config or args.model == "baseline"):
        ap.error("loadgen ต้องระบุ --config และใช้โมเดล trained")
    if args.command == "test":
        unittest.main(argv=[sys.argv[0]], verbosity=2)
        return
    p = Protocol(args.rehearsal)
    if args.command == "compare":
        log(json.dumps(compare(read_jsonl(p.val)), indent=2))
    elif args.command == "summarize":
        log(json.dumps(summarize(p), indent=2))
    else:
        asyncio.run(measure(p, args))


if __name__ == "__main__":
    main()
