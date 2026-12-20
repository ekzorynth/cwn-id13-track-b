// กติกา R1–R4 และ G1–G10 ทั้งหมดอยู่ในไฟล์นี้ไฟล์เดียว · ไม่มี I/O และไม่พึ่งฐานข้อมูล
// ใช้ฝั่งเซิร์ฟเวอร์เท่านั้น: client component ให้ import ได้เฉพาะ type

export type Status = 'OK' | 'WARN' | 'ALERT' | 'INVALID'
export type FinalStatus = Status | 'ERROR'
export type Answer = {
  invoice_no: string | null
  invoice_date: string | null
  seller: string | null
  client: string | null
  net_c: number | null
  vat_c: number | null
  gross_c: number | null
  conf_pct: number
}

/** G7: เรียงจากรุนแรงที่สุดไปน้อยที่สุด */
export const STATUS_PRIORITY: readonly Status[] = ['INVALID', 'ALERT', 'WARN', 'OK']

/** G1 */
export const MAX_BATCH_ITEMS = 30
/** G2: 5 MB พอดียังรับ */
export const MAX_FILE_BYTES = 5_242_880
/** G3 */
export const MAX_URGENT_ITEMS = 5
/** G4: เมื่อมีงานปกติรอ ด่วนติดกันได้ไม่เกินค่านี้ */
export const URGENT_STREAK_LIMIT = 4
/** G5: จำนวนครั้งที่ส่งรวมทั้งหมด */
export const MAX_ATTEMPTS = 3
/** G6 */
export const PENDING_LIMIT = 200
/** G8 */
export const MIN_REASON_CHARS = 10
/** G10: 80.0 ในหน่วย 0.1 */
export const RED_BELOW_TENTHS = 800
/** R1: ส่วนต่างที่ยังรับได้ (เซนต์) */
export const MAX_DIFF_CENTS = 1
/** R2: 10,000.00 ดอลลาร์ */
export const HIGH_GROSS_CENTS = 1_000_000

// อ่าน env ทุกครั้งที่เรียก ไม่เก็บค่าไว้ตอนโหลดโมดูล
const bugMode = (): boolean => process.env.BUG_MODE === '1'

/** G7: สถานะที่รุนแรงที่สุดในรายการ (รายการว่าง = OK) */
export function worst(list: Status[]): Status {
  return STATUS_PRIORITY.find((s) => list.includes(s)) ?? 'OK'
}

/** R1–R4 แล้วรวมด้วย G7 · ทุกค่าเป็นจำนวนเต็มหน่วยเซนต์ · ข้อนี้ไม่มีกติกาที่ใช้ขนาดภาพ */
export function evaluateStatus(
  answer: Answer,
  _image: { width: number; height: number },
): Status {
  const bug = bugMode()
  const { net_c, vat_c, gross_c } = answer
  const found: Status[] = []

  // R1 ยอดไม่ลงตัว
  if (net_c !== null && vat_c !== null && gross_c !== null) {
    const diff = Math.abs(net_c + vat_c - gross_c)
    if (diff > (bug ? MAX_DIFF_CENTS + 1 : MAX_DIFF_CENTS)) found.push('ALERT')
  }

  // R2 ยอดสูง
  if (gross_c !== null && (bug ? gross_c > HIGH_GROSS_CENTS : gross_c >= HIGH_GROSS_CENTS)) {
    found.push('WARN')
  }

  // R3 ข้อมูลหัวใบไม่ครบ
  const missing = [answer.invoice_no, answer.invoice_date, answer.seller, answer.client].filter(
    (v) => v === null,
  ).length
  if (missing >= (bug ? 3 : 2)) found.push('ALERT')
  else if (missing >= 1) found.push('WARN')

  // R4 อ่านยอดรวมไม่ได้
  if (gross_c === null || gross_c <= 0) found.push('INVALID')

  return worst(found)
}

/** G1 และ G3: คืนข้อความไทยเมื่อผิด หรือ null เมื่อผ่าน */
export function checkBatch(count: number, urgent: boolean): string | null {
  if (count < 1) return 'กรุณาเลือกภาพอย่างน้อย 1 ภาพ'
  if (count > MAX_BATCH_ITEMS) {
    return `ส่งได้ไม่เกินชุดละ ${MAX_BATCH_ITEMS} ภาพ (ชุดนี้มี ${count} ภาพ)`
  }
  if (urgent && count > MAX_URGENT_ITEMS) {
    return `ชุดด่วนส่งได้ไม่เกิน ${MAX_URGENT_ITEMS} ภาพ (ชุดนี้มี ${count} ภาพ)`
  }
  return null
}

/** G6: pending = รายการปกติที่ QUEUED + PROCESSING ทั้งระบบ · ห้ามเรียกกับชุดด่วน */
export function admitNormal(
  pending: number,
  n: number,
): { ok: true } | { ok: false; retryAfter: number } {
  const over = pending + n - PENDING_LIMIT
  if (over <= 0) return { ok: true }
  return { ok: false, retryAfter: Math.max(60, Math.ceil(over / 8) * 60) }
}

/** G4: true = หยิบงานด่วน · false = หยิบงานปกติ (ผู้เรียกต้องแน่ใจว่ามีงานรอ) */
export function pickUrgent(state: {
  urgentStreak: number
  hasUrgent: boolean
  hasNormal: boolean
}): boolean {
  return state.hasUrgent && (state.urgentStreak < URGENT_STREAK_LIMIT || !state.hasNormal)
}

/** G8: นับ Unicode code point หลังตัดช่องว่างหัวท้าย */
export function checkReason(reason: string): string | null {
  const length = Array.from(reason.trim()).length
  if (length >= MIN_REASON_CHARS) return null
  return `กรุณาระบุเหตุผลอย่างน้อย ${MIN_REASON_CHARS} ตัวอักษร (ตอนนี้ ${length} ตัวอักษร)`
}

/** G9: อัตราปกติเป็นจำนวนเต็มหน่วย 0.1 ปัดครึ่งขึ้น · ตัวหาร 0 → null */
export function okRateTenths(ok: number, warn: number, alert: number): number | null {
  const total = ok + warn + alert
  if (total === 0) return null
  const numerator = 2000 * ok + total
  const denominator = 2 * total
  return (numerator - (numerator % denominator)) / denominator
}

/** G10: เทียบหลังปัดแล้ว · ไม่มีอัตรา (NA) ไม่แดง */
export function isRed(tenths: number | null): boolean {
  return tenths !== null && tenths < RED_BELOW_TENTHS
}

// ---------- แปลงคำตอบของโมเดล ----------

/**
 * ยอดเงินเป็นเซนต์: ตัด `$` และช่องว่างทุกตัว → `,` เป็นจุด → ×100 ปัดเป็นจำนวนเต็ม (ครึ่งขึ้นห่างจากศูนย์)
 * คิดจากสตริงด้วย BigInt ไม่ผ่าน float · แปลงไม่ได้ → null
 */
export function toCents(v: string | null): number | null {
  if (v === null) return null
  const s = v.replace(/[$\s]/g, '').replace(/,/g, '.')
  const m = /^([+-]?)(\d*)(?:\.(\d*))?$/.exec(s)
  if (!m) return null
  const [, sign, int = '', frac = ''] = m
  if (int === '' && frac === '') return null
  const padded = (frac + '000').slice(0, 3)
  let cents = BigInt(int || '0') * 100n + BigInt(padded.slice(0, 2))
  if (Number(padded[2]) >= 5) cents += 1n
  if (sign === '-') cents = -cents
  if (cents > BigInt(Number.MAX_SAFE_INTEGER) || cents < -BigInt(Number.MAX_SAFE_INTEGER)) return null
  const n = Number(cents)
  return Object.is(n, -0) ? 0 : n
}

/** conf_pct = ⌊exp(ผลรวม logprob ของ token ในค่า gross) × 100⌋ ตัดให้อยู่ใน 0–100 · ไม่มี token → 0 */
export function confPct(logprobs: number[]): number {
  if (logprobs.length === 0) return 0
  const sum = logprobs.reduce((a, b) => a + b, 0)
  if (!Number.isFinite(sum)) return 0
  const pct = Math.floor(Math.exp(sum) * 100)
  return Math.min(100, Math.max(0, pct))
}

function text(v: unknown): string | null {
  if (typeof v === 'number' && Number.isFinite(v)) v = String(v)
  if (typeof v !== 'string') return null
  const t = v.trim()
  return t === '' ? null : t
}

/** JSON 7 ช่องของโมเดล → answer (ไม่รวม conf_pct) · JSON แปลงไม่ได้หรือไม่ใช่ object → null (ล้มเหลวตาม G5) */
export function parseModelText(raw: string): Omit<Answer, 'conf_pct'> | null {
  let body = raw.trim()
  const fence = /^```(?:json)?\s*([\s\S]*?)\s*```$/i.exec(body)
  if (fence) body = fence[1]
  let obj: unknown
  try {
    obj = JSON.parse(body)
  } catch {
    return null
  }
  if (typeof obj !== 'object' || obj === null || Array.isArray(obj)) return null
  const o = obj as Record<string, unknown>
  return {
    invoice_no: text(o.invoice_no),
    invoice_date: text(o.invoice_date),
    seller: text(o.seller),
    client: text(o.client),
    net_c: toCents(text(o.net)),
    vat_c: toCents(text(o.vat)),
    gross_c: toCents(text(o.gross)),
  }
}
