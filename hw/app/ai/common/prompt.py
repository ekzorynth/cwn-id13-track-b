"""system prompt ชุดเดียวและฟังก์ชันย่อภาพเดียวของ InvoiceFlow · ใช้ทั้งเทรน วัดผล และ Serving

    python ai/common/prompt.py            # เขียน RESULTS/train/prompt.md

ข้อความใน messages ที่ส่งให้โมเดล (ตาม DESIGN หัวข้อ 5):
    system = SYSTEM_PROMPT · user = ภาพ 1 ภาพ (ย่อด้วย resize_image ให้ด้านยาว = hw.IMAGE_SIZE) ไม่มีข้อความอื่น
"""
from __future__ import annotations

import base64
import io
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common import hw  # noqa: E402

SYSTEM_PROMPT = (
    "You read one invoice image and extract its header and totals. "
    "Reply with exactly one JSON object and nothing else, with these keys in this order: "
    '{"invoice_no": "...", "invoice_date": "...", "seller": "...", "client": "...", '
    '"net": "...", "vat": "...", "gross": "..."}\n'
    "- invoice_no: the invoice number as printed.\n"
    "- invoice_date: the date of issue exactly as printed (e.g. 10/15/2012).\n"
    "- seller: the full seller block (name and address) as printed, on one line.\n"
    "- client: the full client block (name and address) as printed, on one line.\n"
    "- net, vat, gross: the totals of the SUMMARY table (Total net worth, VAT, Gross worth), "
    "copied as text exactly as printed, including the $ sign, spaces and decimal comma (e.g. \"$ 8 825,67\").\n"
    "Use null for any value you cannot read. Do not add any other keys, text or a confidence value."
)


def resize_image(img):
    """PIL.Image -> RGB ที่ด้านยาว = hw.IMAGE_SIZE (ย่อเท่านั้น ไม่ขยาย) · ฟังก์ชันเดียวที่ทุกส่วนใช้"""
    from PIL import Image

    img = img.convert("RGB")
    w, h = img.size
    s = hw.IMAGE_SIZE / max(w, h)
    if s < 1:
        img = img.resize((max(1, round(w * s)), max(1, round(h * s))), Image.Resampling.BICUBIC)
    return img


def load_image(src):
    """path หรือ bytes -> ภาพที่ย่อแล้ว"""
    from PIL import Image

    if isinstance(src, (bytes, bytearray)):
        src = io.BytesIO(src)
    with Image.open(src) as im:
        return resize_image(im)


def jpeg_bytes(src, quality: int = 90) -> bytes:
    buf = io.BytesIO()
    load_image(src).save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


def image_data_url(src) -> str:
    return "data:image/jpeg;base64," + base64.b64encode(jpeg_bytes(src)).decode()


def chat_messages(data_url: str) -> list[dict]:
    """messages แบบ OpenAI สำหรับ vLLM (ใช้ใน eval loadgen และเว็บ)"""
    return [{"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": [{"type": "image_url", "image_url": {"url": data_url}}]}]


def hf_messages() -> list[dict]:
    """messages แบบ chat template ของ transformers (ใช้ตอนเทรน) · โครงเดียวกับ chat_messages"""
    return [{"role": "system", "content": [{"type": "text", "text": SYSTEM_PROMPT}]},
            {"role": "user", "content": [{"type": "image"}]}]


def request_body(data_url: str, stream: bool = False) -> dict:
    body = {"model": hw.SERVED_MODEL, "temperature": hw.TEMPERATURE, "max_tokens": hw.MAX_TOKENS,
            "logprobs": True, "top_logprobs": 1, "messages": chat_messages(data_url)}
    if stream:
        body.update(stream=True, stream_options={"include_usage": True})
    return body


def prompt_md() -> str:
    return (
        f"# prompt · InvoiceFlow · {hw.TAG}\n\n"
        "ชุดเดียวที่ใช้ทั้ง Baseline · โมเดลที่เทรน · Serving benchmark · สร้างจาก `ai/common/prompt.py`\n\n"
        "## system\n\n```text\n" + SYSTEM_PROMPT + "\n```\n\n"
        "## user\n\nภาพใบแจ้งหนี้ 1 ภาพ (`image_url` แบบ `data:image/jpeg;base64,...`) ไม่มีข้อความอื่น\n\n"
        "## ค่าที่ใช้ร่วมกัน\n\n"
        "| ค่า | ใช้ |\n|---|---|\n"
        f"| `image_size` | ด้านยาว {hw.IMAGE_SIZE} px (ย่อด้วย `resize_image` · bicubic · ไม่ขยาย) แล้วเข้ารหัส JPEG quality 90 |\n"
        f"| `temperature` | {hw.TEMPERATURE} |\n| `max_tokens` | {hw.MAX_TOKENS} |\n"
        "| `logprobs` · `top_logprobs` | `true` · 1 (ใช้คิด `conf_pct` จาก token ของค่าช่อง `gross`) |\n"
        f"| `model` | `{hw.SERVED_MODEL}` |\n\n"
        "## คำตอบที่คาดหวัง\n\n```json\n"
        '{"invoice_no": "40378170", "invoice_date": "10/15/2012", "seller": "...", "client": "...", '
        '"net": "$ 8 250,00", "vat": "$ 575,67", "gross": "$ 8 825,67"}\n```\n'
    )


def write_prompt_md(path: Path | None = None) -> Path:
    path = path or hw.RESULTS / "train" / "prompt.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(prompt_md(), encoding="utf-8")
    return path


if __name__ == "__main__":
    print(write_prompt_md())
