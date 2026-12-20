"""M1 · เตรียมข้อมูล (ช่วง setup): โหลดเฉพาะ split train (425) และ validation (50) ของ invoices-donut-data-v1

    python ai/train/prepare_data.py                 # ข้อมูลจริง 425 + 50 ภาพ (~180 MB)
    HW_RESULTS=/tmp/r HW_DATA=/tmp/d HW_WORK=/tmp/w HW_PHASE=/tmp/PHASE \
        python ai/train/prepare_data.py --fake 12 4  # ซ้อมด้วยใบแจ้งหนี้สังเคราะห์ (ไม่ดาวน์โหลดอะไร)

ดาวน์โหลดไฟล์ parquet ทีละ split ด้วย hf_hub_download โดยเลือกชื่อไฟล์ที่ขึ้นต้นด้วย data/train- และ
data/validation- เท่านั้น ไม่ใช้ datasets.load_dataset เพราะคำสั่งนั้นดึงไฟล์ของทุก split ลงเครื่อง

ผลใน RESULTS/train: split.json · DATA-CARD.md · prompt.md
ผลใน DATA: images/train · images/val (ไบต์ต้นฉบับ) · train.jsonl · val.jsonl · meta.json
โมเดลตั้งต้น Qwen/Qwen3-VL-2B-Instruct ถูกดาวน์โหลดลง cache ของ Hugging Face ในช่วงนี้ด้วย (ยกเว้น --fake)
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import shutil
import statistics
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common import hw, prompt  # noqa: E402

REPO = "katanaml-org/invoices-donut-data-v1"
# split ต้นทาง -> (ชื่อใน split.json, prefix ของไฟล์ใน repo, จำนวนภาพตามโจทย์)
SOURCES = {
    "train": ("train", "data/train-", 425),
    "validation": ("val", "data/validation-", 50),
}


def pick_files(files: list[str], prefix: str) -> list[str]:
    """ไฟล์ parquet ของ split เดียว · ห้ามมีไฟล์ของ split อื่นติดมา"""
    out = sorted(f for f in files if f.startswith(prefix) and f.endswith(".parquet"))
    if not out:
        raise SystemExit(f"[data] ไม่พบไฟล์ {prefix}*.parquet ใน {REPO}")
    return out


def fetch_parquet(split: str) -> tuple[list[Path], str]:
    from huggingface_hub import HfApi, hf_hub_download

    api = HfApi()
    revision = api.dataset_info(REPO).sha
    files = pick_files(api.list_repo_files(REPO, repo_type="dataset", revision=revision), SOURCES[split][1])
    paths = [Path(hf_hub_download(REPO, f, repo_type="dataset", revision=revision)) for f in files]
    return paths, revision


def fake_ground_truth(rng, i: int) -> dict:
    """เฉลยสังเคราะห์ในโครงเดียวกับ Dataset จริง (ยอดเงินแบบ "$ 8 825,67")"""
    def money(c: int) -> str:
        whole = f"{c // 100:,}".replace(",", " ")
        return f"$ {whole},{c % 100:02d}"

    net = int(rng.integers(1_000, 2_000_000))
    vat = net // 10
    return {"gt_parse": {
        "header": {"invoice_no": str(int(rng.integers(10_000_000, 99_999_999))),
                   "invoice_date": f"{int(rng.integers(1, 13)):02d}/{int(rng.integers(1, 29)):02d}/20{int(rng.integers(10, 22))}",
                   "seller": f"Seller {i} and Sons 12 Main St Town, CA 9{i:04d}",
                   "client": f"Client {i} Ltd 7 Side Rd City, NY 1{i:04d}",
                   "seller_tax_id": "000-00-0000", "client_tax_id": "111-11-1111", "iban": "GB00TEST0000"},
        "items": [],
        "summary": {"total_net_worth": money(net), "total_vat": money(vat), "total_gross_worth": money(net + vat)},
    }}


def fake_parquet(split: str, n: int, out: Path) -> Path:
    """ใบแจ้งหนี้สังเคราะห์ขนาด 2481 × 3508 ใน schema เดียวกับ Dataset จริง (image, ground_truth)"""
    import numpy as np
    import pyarrow as pa
    import pyarrow.parquet as pq
    from PIL import Image, ImageDraw

    rng = np.random.default_rng([hw.SEED, n, len(split)])
    rows = []
    for i in range(n):
        gt = fake_ground_truth(rng, i)
        h, s = gt["gt_parse"]["header"], gt["gt_parse"]["summary"]
        img = Image.new("RGB", (2481, 3508), "white")
        d = ImageDraw.Draw(img)
        lines = [f"Invoice no: {h['invoice_no']}", f"Date of issue: {h['invoice_date']}", "", "Seller:", h["seller"],
                 "Client:", h["client"], "", "SUMMARY", f"Total net worth {s['total_net_worth']}",
                 f"VAT {s['total_vat']}", f"Gross worth {s['total_gross_worth']}"]
        for k, t in enumerate(lines):
            d.text((150, 200 + k * 160), t, fill="black", font_size=72)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=80)
        rows.append({"image": {"bytes": buf.getvalue(), "path": None}, "ground_truth": json.dumps(gt)})
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"{split}.parquet"
    pq.write_table(pa.Table.from_pylist(rows), path)
    return path


def convert(paths: list[Path], name: str, expected: int) -> list[dict]:
    """เขียนไบต์ภาพต้นฉบับลงดิสก์โดยไม่เข้ารหัสใหม่ sha256 จึงเป็นของไฟล์ต้นฉบับ"""
    import pyarrow.parquet as pq

    img_dir = hw.DATA / "images" / name
    img_dir.mkdir(parents=True)
    out, idx = [], 0
    for path in paths:
        for batch in pq.ParquetFile(path).iter_batches(batch_size=32, columns=["image", "ground_truth"]):
            for row in batch.to_pylist():
                data = row["image"]["bytes"]
                ext = {b"\xff\xd8\xff": "jpg", b"\x89PN": "png"}.get(data[:3])
                if ext is None:
                    raise SystemExit(f"[data] แถว {idx} ของ {name} ไม่ใช่ JPG หรือ PNG")
                item_id = f"{name}_{idx:04d}"
                (img_dir / f"{item_id}.{ext}").write_bytes(data)
                out.append({
                    "id": item_id, "sha256": hashlib.sha256(data).hexdigest(), "path": f"images/{name}/{item_id}.{ext}",
                    "target": hw.target_text(row["ground_truth"]), "truth": hw.truth_from_ground_truth(row["ground_truth"]),
                    "fields": hw.target_fields(row["ground_truth"]),
                })
                idx += 1
    if len(out) != expected:
        raise SystemExit(f"[data] {name} มี {len(out)} ภาพ ต้องเป็น {expected}")
    return out


def hidden_overlap(items: list[dict]) -> list[str] | None:
    """ภาพที่ sha256 ตรงกับชุดวัดผลลับ (K6) · None เมื่อยังไม่มี manifest.csv"""
    manifest = hw.HIDDEN / "manifest.csv"
    if not manifest.exists():
        return None
    with manifest.open(newline="", encoding="utf-8-sig") as f:
        hidden = {r["sha256"].strip().lower() for r in csv.DictReader(f)}
    return [r["id"] for r in items if r["sha256"] in hidden]


def data_card(splits: dict[str, list[dict]], overlap: list[str] | None, fake: bool, revision: str) -> str:
    names = ("train", "val")
    o = io.StringIO()

    def table(head, rows):
        o.write("| " + " | ".join(head) + " |\n|" + "---|" * len(head) + "\n")
        for r in rows:
            o.write("| " + " | ".join(f"{v:,}" if isinstance(v, int) else str(v) for v in r) + " |\n")
        o.write("\n")

    o.write("# DATA-CARD · InvoiceFlow\n\n")
    if fake:
        o.write("> **ข้อมูลสังเคราะห์สำหรับซ้อมเท่านั้น ห้ามใช้เป็นผลส่งงาน**\n\n")
    o.write(f"ป้ายเครื่อง `{hw.TAG}` · สร้างเมื่อ {hw.utc_ms()}\n\n## ที่มา\n\n")
    table(("เรื่อง", "ค่า"), [
        ("Dataset", f"`{REPO}` (Hugging Face · MIT)"), ("revision", f"`{revision}`"),
        ("split ที่ใช้", "`train` (425) และ `validation` (50) ทั้งหมด"),
        ("split ที่ไม่ได้ดาวน์โหลด", "`test` (โจทย์ห้ามใช้)"),
        ("การแก้ไขภาพ", f"ไม่มีในไฟล์ที่เก็บ · sha256 คิดจากไบต์ต้นฉบับ · ย่อด้านยาวเป็น {hw.IMAGE_SIZE} px ตอนส่งเข้าโมเดล"),
        ("เป้าหมายการเทรน", "JSON 7 ช่อง `" + "` `".join(hw.FIELDS) + "` · ยอดเงินเป็นข้อความตามใบ · seller/client ค่าเต็มตามเฉลย"),
    ])
    o.write("## จำนวนรายการและช่องที่มีค่าในเฉลย\n\n")
    table(("split", "ใบ", *(f"`{f}`" for f in hw.FIELDS)),
          [(n, len(splits[n]), *(sum(r["fields"][f] is not None for r in splits[n]) for f in hw.FIELDS)) for n in names])
    table(("split", "แปลง `net` ได้", "แปลง `vat` ได้", "แปลง `gross` ได้", "net + vat = gross (±1 เซนต์)"),
          [(n, *(sum(r["truth"][c] is not None for r in splits[n]) for c in ("net_c", "vat_c", "gross_c")),
            sum(None not in (r["truth"]["net_c"], r["truth"]["vat_c"], r["truth"]["gross_c"])
                and abs(r["truth"]["net_c"] + r["truth"]["vat_c"] - r["truth"]["gross_c"]) <= 1 for r in splits[n]))
           for n in names])
    o.write("## การกระจายของยอดรวม (`gross_c` หน่วยเซนต์)\n\n")
    g = {n: [r["truth"]["gross_c"] for r in splits[n] if r["truth"]["gross_c"] is not None] for n in names}
    table(("split", "ต่ำสุด", "มัธยฐาน", "สูงสุด", "≥ 1,000,000 (R2)"),
          [(n, min(g[n], default=0), int(statistics.median(g[n])) if g[n] else 0, max(g[n], default=0),
            sum(v >= 1_000_000 for v in g[n])) for n in names])
    o.write("## สถานะจากเฉลย (R1-R4 และ G7)\n\n")
    st = {n: Counter(hw.evaluate_status(r["truth"]) for r in splits[n]) for n in names}
    table(("split", *hw.SEVERITY), [(n, *(st[n][s] for s in hw.SEVERITY)) for n in names])
    o.write("## ความยาวเป้าหมาย (ตัวอักษร)\n\n")
    ln = {n: [len(r["target"]) for r in splits[n]] for n in names}
    table(("split", "ต่ำสุด", "มัธยฐาน", "สูงสุด"), [(n, min(ln[n]), int(statistics.median(ln[n])), max(ln[n])) for n in names])
    o.write("## การตรวจคุณภาพข้อมูล\n\n")
    sha = {n: [r["sha256"] for r in splits[n]] for n in names}
    table(("ตรวจ", "ผล"), [
        ("ภาพซ้ำภายใน train (sha256)", len(sha["train"]) - len(set(sha["train"]))),
        ("ภาพซ้ำภายใน val (sha256)", len(sha["val"]) - len(set(sha["val"]))),
        ("ภาพที่อยู่ทั้งใน train และ val (sha256)", len(set(sha["train"]) & set(sha["val"]))),
        ("ภาพที่ตรงกับชุดวัดผลลับ (sha256)", "ยังไม่ได้ตรวจ (ไม่พบ manifest.csv)" if overlap is None else len(overlap)),
    ])
    return o.getvalue()


def fetch_base_model() -> str:
    """ดาวน์โหลดโมเดลตั้งต้นในช่วง setup ไม่ให้กินเวลาช่วง train · คืน commit ของโมเดล"""
    from huggingface_hub import snapshot_download

    path = Path(snapshot_download(hw.BASE_MODEL))
    return path.name


def write_json(path: Path, obj) -> None:
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--fake", nargs=2, type=int, metavar=("TRAIN", "VAL"), help="สร้างใบแจ้งหนี้สังเคราะห์แทน Dataset จริง")
    args = ap.parse_args()
    need = ("HW_RESULTS", "HW_DATA", "HW_WORK", "HW_PHASE")
    if args.fake and not all(os.environ.get(k) for k in need):
        raise SystemExit(f"[data] --fake ต้องตั้ง {' '.join(need)} ให้ชี้โฟลเดอร์ซ้อม เพื่อไม่ปนกับผลจริง")

    hw.DATA.mkdir(parents=True, exist_ok=True)
    marker = hw.DATA / ".invoiceflow"
    sub = hw.DATA / "images"
    if sub.exists():  # สร้างใหม่ทั้งชุดทุกครั้ง ไม่ปนกับรอบก่อน
        if not marker.exists():
            raise SystemExit(f"[data] {sub} มีอยู่แล้วและไม่ได้สร้างโดยสคริปต์นี้ ให้ตั้ง HW_DATA เป็นโฟลเดอร์อื่น")
        shutil.rmtree(sub)
    marker.touch()
    splits, revision = {}, "fake"
    for i, (split, (name, _, expected)) in enumerate(SOURCES.items()):
        if args.fake:
            expected = args.fake[i]
            paths = [fake_parquet(split, expected, hw.DATA / "fake_parquet")]
        else:
            paths, revision = fetch_parquet(split)
        splits[name] = convert(paths, name, expected)
        print(f"[data] {name}: {len(splits[name])} ใบ", flush=True)
    overlap = hidden_overlap(splits["train"] + splits["val"])

    for name, rows in splits.items():
        with (hw.DATA / f"{name}.jsonl").open("w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps({k: r[k] for k in ("id", "path", "sha256", "target", "truth")}, ensure_ascii=False) + "\n")
    base_revision = None if args.fake else fetch_base_model()
    write_json(hw.DATA / "meta.json", {"fake": bool(args.fake), "repo": REPO, "revision": revision,
                                       "base_model": hw.BASE_MODEL, "base_model_revision": base_revision})

    out = hw.RESULTS / "train"
    out.mkdir(parents=True, exist_ok=True)
    write_json(out / "split.json", {n: [{"id": r["id"], "sha256": r["sha256"]} for r in splits[n]] for n in ("train", "val")})
    (out / "DATA-CARD.md").write_text(data_card(splits, overlap, bool(args.fake), revision), encoding="utf-8")
    prompt.write_prompt_md(out / "prompt.md")
    print(f"[data] เสร็จ · {out}", flush=True)
    if overlap:
        print(f"[data] หยุด: {len(overlap)} ภาพตรงกับชุดวัดผลลับ (K6) เช่น {overlap[:5]}", file=sys.stderr)
        raise SystemExit(3)


if __name__ == "__main__":
    main()
