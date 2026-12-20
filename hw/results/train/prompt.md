# prompt · InvoiceFlow · hw-13b-ougysy

ชุดเดียวที่ใช้ทั้ง Baseline · โมเดลที่เทรน · Serving benchmark · สร้างจาก `ai/common/prompt.py`

## system

```text
You read one invoice image and extract its header and totals. Reply with exactly one JSON object and nothing else, with these keys in this order: {"invoice_no": "...", "invoice_date": "...", "seller": "...", "client": "...", "net": "...", "vat": "...", "gross": "..."}
- invoice_no: the invoice number as printed.
- invoice_date: the date of issue exactly as printed (e.g. 10/15/2012).
- seller: the full seller block (name and address) as printed, on one line.
- client: the full client block (name and address) as printed, on one line.
- net, vat, gross: the totals of the SUMMARY table (Total net worth, VAT, Gross worth), copied as text exactly as printed, including the $ sign, spaces and decimal comma (e.g. "$ 8 825,67").
Use null for any value you cannot read. Do not add any other keys, text or a confidence value.
```

## user

ภาพใบแจ้งหนี้ 1 ภาพ (`image_url` แบบ `data:image/jpeg;base64,...`) ไม่มีข้อความอื่น

## ค่าที่ใช้ร่วมกัน

| ค่า | ใช้ |
|---|---|
| `image_size` | ด้านยาว 1280 px (ย่อด้วย `resize_image` · bicubic · ไม่ขยาย) แล้วเข้ารหัส JPEG quality 90 |
| `temperature` | 0 |
| `max_tokens` | 256 |
| `logprobs` · `top_logprobs` | `true` · 1 (ใช้คิด `conf_pct` จาก token ของค่าช่อง `gross`) |
| `model` | `invoice` |

## คำตอบที่คาดหวัง

```json
{"invoice_no": "40378170", "invoice_date": "10/15/2012", "seller": "...", "client": "...", "net": "$ 8 250,00", "vat": "$ 575,67", "gross": "$ 8 825,67"}
```
