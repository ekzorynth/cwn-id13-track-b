// ตัวเรียกโมเดลผ่าน NGINX ตาม docs/DESIGN.md หัวข้อ 5 · ใช้ฝั่งเซิร์ฟเวอร์เท่านั้น
import sharp from 'sharp'
import { confPct, parseModelText, type Answer } from './rules'

export const AI_TIMEOUT_MS = 60_000

/**
 * system prompt ชุดเดียวกับ ai/common/prompt.py (SYSTEM_PROMPT) · ต้องตรงกันทุกตัวอักษร
 * (image ของ web build จากโฟลเดอร์ web/ จึงอ่านไฟล์ Python ตอนรันไม่ได้)
 */
export const SYSTEM_PROMPT =
  'You read one invoice image and extract its header and totals. ' +
  'Reply with exactly one JSON object and nothing else, with these keys in this order: ' +
  '{"invoice_no": "...", "invoice_date": "...", "seller": "...", "client": "...", ' +
  '"net": "...", "vat": "...", "gross": "..."}\n' +
  '- invoice_no: the invoice number as printed.\n' +
  '- invoice_date: the date of issue exactly as printed (e.g. 10/15/2012).\n' +
  '- seller: the full seller block (name and address) as printed, on one line.\n' +
  '- client: the full client block (name and address) as printed, on one line.\n' +
  '- net, vat, gross: the totals of the SUMMARY table (Total net worth, VAT, Gross worth), ' +
  'copied as text exactly as printed, including the $ sign, spaces and decimal comma (e.g. "$ 8 825,67").\n' +
  'Use null for any value you cannot read. Do not add any other keys, text or a confidence value.'

export type ModelItem = { name: string; image: Buffer }

export type ModelResult =
  | { ok: true; raw: unknown; answer: Answer; upstream: string | null; requestId: string | null }
  | { ok: false; error: string; upstream: string | null; requestId: string | null }

function mimeOf(buf: Buffer): string {
  return buf.length >= 4 && buf[0] === 0x89 && buf[1] === 0x50 && buf[2] === 0x4e && buf[3] === 0x47
    ? 'image/png'
    : 'image/jpeg'
}

/** ด้านยาวของภาพที่โมเดลเห็น · ต้องเท่ากับ IMAGE_SIZE ใน ai/common/hw.py ที่ใช้ตอนเทรน วัดผล และยิงโหลด */
export const IMAGE_SIZE = 1280

/** ย่อภาพให้ตรงกับ ai/common/prompt.py (ย่อเท่านั้น · bicubic · JPEG 90) ก่อนส่งเข้าโมเดล */
export function toModelImage(image: Buffer): Promise<Buffer> {
  return sharp(image, { failOn: 'none' })
    .resize({ width: IMAGE_SIZE, height: IMAGE_SIZE, fit: 'inside', withoutEnlargement: true, kernel: 'cubic' })
    .flatten({ background: '#ffffff' })
    .jpeg({ quality: 90 })
    .toBuffer()
}

export function requestBody(image: Buffer): string {
  return JSON.stringify({
    model: process.env.AI_MODEL || 'invoice',
    temperature: 0,
    max_tokens: 256,
    logprobs: true,
    top_logprobs: 1,
    stream: false,
    messages: [
      { role: 'system', content: SYSTEM_PROMPT },
      {
        role: 'user',
        content: [
          { type: 'image_url', image_url: { url: `data:${mimeOf(image)};base64,${image.toString('base64')}` } },
        ],
      },
    ],
  })
}

/**
 * logprob ของ token ที่ทับช่วงค่าของช่อง `gross` (ไม่รวมเครื่องหมายคำพูด)
 * หาตำแหน่งจากข้อความที่ต่อ token ทั้งหมด · ไม่พบ → [] (conf_pct = 0)
 */
export function grossLogprobs(tokens: Array<{ token: string; logprob: number }>): number[] {
  const text = tokens.map((t) => t.token).join('')
  const re = /"gross"\s*:\s*("(?:[^"\\]|\\.)*"|null|-?[0-9][0-9.eE+-]*)/g
  let m: RegExpExecArray | null
  let last: RegExpExecArray | null = null
  while ((m = re.exec(text))) last = m
  if (!last) return []
  const v = last[1]
  let start = last.index + last[0].length - v.length
  let end = start + v.length
  if (v.startsWith('"')) {
    start += 1
    end -= 1
  }
  if (end <= start) return []
  const out: number[] = []
  let pos = 0
  for (const t of tokens) {
    const s = pos
    const e = pos + t.token.length
    pos = e
    if (e > start && s < end && Number.isFinite(t.logprob)) out.push(t.logprob)
  }
  return out
}

/** คำตอบ OpenAI ของ vLLM → Answer · รูปแบบผิดหรือ JSON 7 ช่องแปลงไม่ได้ → null */
export function readCompletion(raw: unknown): Answer | null {
  if (!raw || typeof raw !== 'object') return null
  const choice = (raw as { choices?: unknown }).choices
  if (!Array.isArray(choice) || !choice[0] || typeof choice[0] !== 'object') return null
  const c0 = choice[0] as { message?: { content?: unknown }; logprobs?: { content?: unknown } | null }
  const content = c0.message?.content
  if (typeof content !== 'string') return null
  const parsed = parseModelText(content)
  if (!parsed) return null
  const lp = c0.logprobs?.content
  const tokens = Array.isArray(lp)
    ? lp.filter(
        (t): t is { token: string; logprob: number } =>
          !!t && typeof t === 'object' && typeof t.token === 'string' && typeof t.logprob === 'number',
      )
    : []
  return { ...parsed, conf_pct: confPct(grossLogprobs(tokens)) }
}

/**
 * แยก X-Upstream (รูปแบบ $upstream_addr) เป็นรายการที่อยู่ตามลำดับที่ NGINX ลอง
 * คั่นด้วย ", " และ " : " (internal redirect) · ตัวสุดท้ายคือผู้ตอบ
 */
export function splitUpstream(header: string | null): string[] {
  if (!header) return []
  return header
    .split(/\s*,\s*|\s+:\s+/)
    .map((s) => s.trim())
    .filter((s) => s !== '' && s !== '-')
}

function headerOrNull(h: Headers, name: string): string | null {
  const v = h.get(name)
  return v === null || v.trim() === '' ? null : v.trim()
}

/**
 * เรียก POST /v1/chat/completions 1 ครั้ง · timeout 60 วินาที
 * signal (ไม่บังคับ) ใช้ยกเลิกจาก Dispatcher เช่นตอน reset
 */
export async function callModel(
  item: ModelItem,
  attempt: number,
  signal?: AbortSignal,
): Promise<ModelResult> {
  const base = (process.env.AI_BASE_URL || 'http://nginx:8080').replace(/\/+$/, '')
  const headers: Record<string, string> = {
    Authorization: `Bearer ${process.env.AI_API_KEY ?? ''}`,
    'Content-Type': 'application/json',
  }
  if ((process.env.AI_MODE || 'mock') === 'mock') {
    headers['X-Item-Name'] = encodeURIComponent(item.name)
    headers['X-Attempt'] = String(attempt)
  }
  let body: string
  try {
    body = requestBody(process.env.AI_MODE === 'gpu' ? await toModelImage(item.image) : item.image)
  } catch (e) {
    return { ok: false, error: `image: ${(e as Error)?.message ?? String(e)}`, upstream: null, requestId: null }
  }

  const timeout = AbortSignal.timeout(AI_TIMEOUT_MS)
  const sig = signal ? AbortSignal.any([signal, timeout]) : timeout

  let res: Response
  try {
    res = await fetch(`${base}/v1/chat/completions`, { method: 'POST', headers, body, signal: sig })
  } catch (e) {
    const error = timeout.aborted
      ? 'timeout 60s'
      : signal?.aborted
        ? 'aborted'
        : `connect: ${(e as Error)?.message ?? String(e)}`
    return { ok: false, error, upstream: null, requestId: null }
  }

  const upstream = headerOrNull(res.headers, 'x-upstream')
  const requestId = headerOrNull(res.headers, 'x-request-id')
  let text: string
  try {
    text = await res.text()
  } catch (e) {
    const error = timeout.aborted ? 'timeout 60s' : signal?.aborted ? 'aborted' : `read: ${(e as Error)?.message ?? String(e)}`
    return { ok: false, error, upstream, requestId }
  }
  if (res.status !== 200) {
    return { ok: false, error: `HTTP ${res.status}`, upstream, requestId }
  }
  let raw: unknown
  try {
    raw = JSON.parse(text)
  } catch {
    return { ok: false, error: 'bad json', upstream, requestId }
  }
  const answer = readCompletion(raw)
  if (!answer) return { ok: false, error: 'bad model output', upstream, requestId }
  return { ok: true, raw, answer, upstream, requestId }
}
