// ข้อมูลแสดงผลของสถานะ ใช้ได้ทั้งฝั่งเซิร์ฟเวอร์และเบราว์เซอร์ (ไม่ import ค่าจาก lib/rules.ts)
export type ItemStatus = 'QUEUED' | 'PROCESSING' | 'OK' | 'WARN' | 'ALERT' | 'INVALID' | 'ERROR';

export const STATUS_ORDER: readonly ItemStatus[] = [
  'QUEUED',
  'PROCESSING',
  'OK',
  'WARN',
  'ALERT',
  'INVALID',
  'ERROR',
];

export const STATUS_LABEL: Record<ItemStatus, string> = {
  QUEUED: 'รอคิว',
  PROCESSING: 'กำลังประมวลผล',
  OK: 'ปกติ',
  WARN: 'เตือน',
  ALERT: 'ต้องจัดการทันที',
  INVALID: 'ใช้ไม่ได้',
  ERROR: 'อ่านไม่สำเร็จ',
};

export const STATUS_HINT: Record<ItemStatus, string> = {
  QUEUED: 'รับเข้าระบบแล้ว รอส่งให้โมเดล',
  PROCESSING: 'กำลังส่งให้โมเดลอ่านใบแจ้งหนี้',
  OK: 'ยอดลงตัวและข้อมูลหัวใบครบ',
  WARN: 'ยอดรวมตั้งแต่ 10,000.00 ดอลลาร์ หรือข้อมูลหัวใบขาด 1 ช่อง',
  ALERT: 'ยอดไม่ลงตัว (ต่างเกิน 0.01) หรือข้อมูลหัวใบขาดตั้งแต่ 2 ช่อง',
  INVALID: 'อ่านยอดรวมไม่ได้ หรือยอดรวมไม่มากกว่า 0',
  ERROR: 'ลองครบ 3 ครั้งแล้วไม่สำเร็จ ให้ส่งใหม่',
};

/** สถานะที่ผู้ตรวจทานแก้ได้ (G8) */
export const OVERRIDABLE: readonly ItemStatus[] = ['OK', 'WARN', 'ALERT', 'INVALID'];

export function isStatus(s: unknown): s is ItemStatus {
  return typeof s === 'string' && (STATUS_ORDER as readonly string[]).includes(s);
}

export function statusText(s: string | null | undefined): string {
  if (!s) return '-';
  return isStatus(s) ? `${s} · ${STATUS_LABEL[s]}` : s;
}
