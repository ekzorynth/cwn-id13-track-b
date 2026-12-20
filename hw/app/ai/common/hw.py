"""ค่ากลางของ InvoiceFlow บนเครื่องที่เช่า: nonce, พาธ, เวลา, กติกา R1-R4 + G7 และตัวชี้วัด

ใช้เฉพาะไลบรารีมาตรฐาน (Python 3.10+) เพื่อให้ทุกสคริปต์ใน ai/ และ dashboard/ import ได้

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from common import hw
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

# ---- ค่าที่ได้จาก nonce ----
NONCE = "ougysy083t6n"
TAG = "hw-13b-ougysy"
SEED = int(hashlib.sha256(NONCE.encode()).hexdigest()[:8], 16)
assert SEED == 3910826723 and TAG.endswith(NONCE[:6])


# ---- พาธ (อ่าน env ครั้งเดียวตอน import) ----
def _path(env: str, default: str) -> Path:
    return Path(os.environ.get(env) or default).expanduser()


RESULTS = _path("HW_RESULTS", "~/hw/results")
PHASE_FILE = _path("HW_PHASE", "~/hw/PHASE")
HIDDEN = _path("HW_HIDDEN", "~/hw/hidden_eval")
DATA = _path("HW_DATA", "~/hw/data")  # ภาพและเฉลยของ train/val · อยู่นอก RESULTS
WORK = _path("HW_WORK", "~/hw/work")  # ไฟล์ระหว่างเทรน · อยู่นอก RESULTS
MERGED = _path("HW_MERGED", "~/hw/merged")  # โมเดลที่รวม adapter แล้ว สำหรับ vLLM

PHASES = ("setup", "train", "eval", "serve", "load", "failover", "teardown")

# ---- ค่าที่การเทรน การเปิดบริการ และการวัดผลต้องใช้ตรงกัน ----
BASE_MODEL = "Qwen/Qwen3-VL-2B-Instruct"
SERVED_MODEL = "invoice"  # ชื่อโมเดลใน vLLM
IMAGE_SIZE = 1280  # ด้านยาวของภาพหลังย่อ (พิกเซล) · ใช้ผ่าน common/prompt.py เท่านั้น
MAX_TOKENS = 256
TEMPERATURE = 0
FIELDS = ("invoice_no", "invoice_date", "seller", "client", "net", "vat", "gross")  # ลำดับช่องในคำตอบของโมเดล
TEXT_FIELDS = FIELDS[:4]
MONEY_FIELDS = {"net": "net_c", "vat": "vat_c", "gross": "gross_c"}
MAIN_FIELD = "gross"  # ช่องคำตอบหลัก ใช้คิด conf_pct


def order(ids: Iterable[str]) -> list[str]:
    """ORDER ของชุดวัดผลลับ"""
    return sorted(ids, key=lambda i: hashlib.sha256(f"{NONCE}:{i}".encode()).hexdigest())


def utc_ms() -> str:
    """เวลา UTC แบบ ISO 8601 ละเอียดถึงมิลลิวินาที เช่น 2026-12-20T08:15:30.123Z"""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def set_phase(name: str) -> None:
    """เขียนชื่อช่วงแบบ atomic เพื่อไม่ให้ recorder อ่านเจอไฟล์ว่าง"""
    if name not in PHASES:
        raise ValueError(f"unknown phase: {name!r}")
    PHASE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = PHASE_FILE.with_name(PHASE_FILE.name + ".tmp")
    tmp.write_text(name + "\n", encoding="utf-8")
    (WORK / "hold").unlink(missing_ok=True)
    os.replace(tmp, PHASE_FILE)


def hold_capture() -> None:
    """บอกตัวจับภาพให้หยุดก่อนจบช่วง · รอให้ heartbeat บันทึกภาพสุดท้ายในช่วงเดิมก่อนจึงเปลี่ยน PHASE (K15)"""
    WORK.mkdir(parents=True, exist_ok=True)
    (WORK / "hold").touch()


def get_phase() -> str | None:
    try:
        return PHASE_FILE.read_text(encoding="utf-8").strip() or None
    except FileNotFoundError:
        return None


def append_jsonl(path: str | os.PathLike, row: Mapping) -> None:
    """ต่อท้าย 1 บรรทัดแล้วปิดไฟล์ทันที จึง flush ทุกบรรทัด"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def sha256_file(path: str | os.PathLike) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


# ---- แปลงคำตอบของโมเดล ----
_NUMBER = re.compile(r"^-?(\d+\.?\d*|\.\d+)$")


def to_cents(v: Any) -> int | None:
    """ยอดเงินเป็นเซนต์ (หัวข้อ 2 ของโจทย์): ตัด $ และช่องว่างทุกตัว → , เป็นจุด → × 100 ปัดครึ่งขึ้น · ไม่ใช้ float

    "$ 192,81" -> 19281 · "$ 8 825,67" -> 882567 · แปลงไม่ได้ -> None
    """
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, int):
        v = str(v)
    elif isinstance(v, float):
        v = repr(v) if math.isfinite(v) else ""
    if not isinstance(v, str):
        return None
    s = re.sub(r"[\s$]", "", v).replace(",", ".")
    if not _NUMBER.match(s):
        return None
    try:
        return int((Decimal(s) * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    except InvalidOperation:
        return None


def clean_text(v: Any) -> str | None:
    """ข้อความหลังตัดช่องว่างหัวท้าย · ว่างหรือ null -> None"""
    if v is None or isinstance(v, (dict, list, bool)):
        return None
    s = str(v).strip()
    return s or None


def _json_object(text: str) -> dict | None:
    s = text.strip()
    m = re.match(r"^```(?:json)?\s*(.*?)\s*```$", s, re.S)
    if m:
        s = m.group(1)
    try:
        d = json.loads(s)
    except (ValueError, TypeError):
        return None
    return d if isinstance(d, dict) else None


def parse_model_text(text: str | None) -> dict | None:
    """raw.text -> answer (ไม่รวม conf_pct) · JSON แปลงไม่ได้ -> None"""
    if not isinstance(text, str):
        return None
    d = _json_object(text)
    if d is None:
        return None
    out: dict[str, Any] = {k: clean_text(d.get(k)) for k in TEXT_FIELDS}
    out.update({c: to_cents(d.get(k)) for k, c in MONEY_FIELDS.items()})
    return out


def conf_pct(logprobs: Sequence[float]) -> int:
    """⌊exp(ผลรวม logprob ของ token ในค่าช่อง gross) × 100⌋ จำกัด 0-100 · ไม่มี token -> 0"""
    vals = [float(x) for x in logprobs]
    if not vals:
        return 0
    return max(0, min(100, math.floor(math.exp(sum(vals)) * 100)))


def main_value_span(text: str, field: str = MAIN_FIELD) -> tuple[int, int] | None:
    """ตำแหน่งตัวอักษร [start, end) ของค่าช่องคำตอบหลักใน raw.text (ไม่รวมเครื่องหมายคำพูด)"""
    m = re.search(r'"%s"\s*:\s*("((?:[^"\\]|\\.)*)"|null|-?[\d.]+)' % re.escape(field), text)
    if not m:
        return None
    return (m.start(2), m.end(2)) if m.group(2) is not None else (m.start(1), m.end(1))


def main_value_logprobs(text: str, tokens: Sequence[Mapping]) -> list[dict]:
    """เลือก token ของ logprobs.content ที่ทับกับค่าช่องคำตอบหลัก -> [{"token", "logprob"}] ตามลำดับ

    tokens ต้องเป็น token ทั้งหมดของคำตอบตามลำดับ (ต่อกันได้เป็น text)
    """
    span = main_value_span(text)
    if span is None:
        return []
    out, pos = [], 0
    for t in tokens:
        tok = t.get("token", "")
        start, pos = pos, pos + len(tok)
        if start < span[1] and pos > span[0]:
            out.append({"token": tok, "logprob": float(t["logprob"])})
    return out


def truth_from_ground_truth(ground_truth: str | Mapping) -> dict:
    """คอลัมน์ ground_truth ของ Dataset -> answer ของเฉลย (รูปแบบเดียวกับ answer ไม่รวม conf_pct)"""
    t = target_fields(ground_truth)
    out: dict[str, Any] = {k: clean_text(t[k]) for k in TEXT_FIELDS}
    out.update({c: to_cents(t[k]) for k, c in MONEY_FIELDS.items()})
    return out


def target_fields(ground_truth: str | Mapping) -> dict[str, str | None]:
    """ค่า 7 ช่องตามเฉลย ยอดเงินเป็นข้อความตามใบ · seller และ client ใช้ค่าเต็ม"""
    gt = json.loads(ground_truth) if isinstance(ground_truth, str) else ground_truth
    gt = gt.get("gt_parse", gt)
    head, summ = gt.get("header") or {}, gt.get("summary") or {}
    src = {**{k: head.get(k) for k in TEXT_FIELDS},
           "net": summ.get("total_net_worth"), "vat": summ.get("total_vat"), "gross": summ.get("total_gross_worth")}
    return {k: clean_text(src[k]) for k in FIELDS}


def target_text(ground_truth: str | Mapping) -> str:
    """ข้อความที่โมเดลถูกเทรนให้ตอบ: JSON 1 ก้อน ช่องเรียงตามโจทย์"""
    return json.dumps(target_fields(ground_truth), ensure_ascii=False)


# ---- กติกา R1-R4 และ G7 ----
SEVERITY = ("OK", "WARN", "ALERT", "INVALID")  # G7: ตัวหลังชนะตัวหน้า


def worst(statuses: Iterable[str]) -> str:
    return max(statuses, key=SEVERITY.index, default="OK")


def missing_count(answer: Mapping) -> int:
    """M = จำนวนช่องที่เป็น null ใน invoice_no invoice_date seller client"""
    return sum(answer.get(k) is None for k in TEXT_FIELDS)


def evaluate_status(answer: Mapping) -> str:
    """R1-R4 + G7 (ขนาดภาพไม่มีผลกับกติกาของข้อนี้)"""
    net, vat, gross = answer.get("net_c"), answer.get("vat_c"), answer.get("gross_c")
    found = ["OK"]
    if net is not None and vat is not None and gross is not None and abs(net + vat - gross) > 1:  # R1
        found.append("ALERT")
    if gross is not None and gross >= 1_000_000:  # R2
        found.append("WARN")
    m = missing_count(answer)  # R3
    if m == 1:
        found.append("WARN")
    elif m >= 2:
        found.append("ALERT")
    if gross is None or gross <= 0:  # R4
        found.append("INVALID")
    return worst(found)


# ---- ตัวชี้วัด (หัวข้อ 6 ของโจทย์) ----
METRIC_FIELDS = ("invoice_no", "invoice_date", "gross_c")


def pct1(num: int, den: int) -> float | None:
    """num / den x 100 ปัดครึ่งขึ้นเป็นทศนิยม 1 ตำแหน่งด้วยจำนวนเต็ม · ตัวหาร 0 ได้ None"""
    return None if den == 0 else (num * 2000 + den) // (2 * den) / 10


def _same(field: str, truth: Mapping, answer: Mapping | None) -> bool:
    if answer is None:
        return False
    if field == "gross_c":
        return answer.get(field) == truth.get(field)
    return clean_text(answer.get(field)) == clean_text(truth.get(field))


def correct_flags(truth: Mapping, answer: Mapping | None) -> dict[str, bool]:
    flags = {f: _same(f, truth, answer) for f in METRIC_FIELDS}
    flags["all"] = all(flags.values())
    return flags


def metrics(truths: Sequence[Mapping], answers: Sequence[Mapping | None]) -> dict[str, float | int | None]:
    """answer ที่เป็น None นับว่าผิดทุกช่อง · ความยาวต้องเท่ากัน"""
    flags = [correct_flags(t, a) for t, a in zip(truths, answers, strict=True)]
    n = len(flags)
    return {
        "n": n,
        "acc_invoice_no": pct1(sum(f["invoice_no"] for f in flags), n),
        "acc_invoice_date": pct1(sum(f["invoice_date"] for f in flags), n),
        "acc_gross": pct1(sum(f["gross_c"] for f in flags), n),
        "acc_all": pct1(sum(f["all"] for f in flags), n),
    }
