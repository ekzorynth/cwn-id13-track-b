import assert from 'node:assert/strict'
import { existsSync, readFileSync } from 'node:fs'
import { test } from 'node:test'
import sharp from 'sharp'
import { IMAGE_SIZE, SYSTEM_PROMPT, toModelImage } from '../lib/ai'

const PY = new URL('../../ai/common/', import.meta.url)

test('ภาพที่ส่งเข้าโมเดลย่อด้านยาวเหลือ 1280 และไม่ขยายภาพเล็ก', async () => {
  const make = (width: number, height: number) =>
    sharp({ create: { width, height, channels: 3, background: '#fff' } }).jpeg().toBuffer()
  const big = await sharp(await toModelImage(await make(2481, 3508))).metadata()
  assert.deepEqual([big.width, big.height, big.format], [905, 1280, 'jpeg'])
  const small = await sharp(await toModelImage(await make(640, 480))).metadata()
  assert.deepEqual([small.width, small.height], [640, 480])
})

test('ขนาดภาพและ prompt ตรงกับฝั่ง Python', { skip: !existsSync(PY) }, () => {
  assert.match(readFileSync(new URL('hw.py', PY), 'utf8'), new RegExp(`^IMAGE_SIZE = ${IMAGE_SIZE}\\b`, 'm'))
  const block = /SYSTEM_PROMPT = \(\n([\s\S]*?)\n\)\n/.exec(readFileSync(new URL('prompt.py', PY), 'utf8'))![1]
  const text = [...block.matchAll(/^\s*(["'])(.*)\1\s*$/gm)]
    .map((m) => m[2].replace(/\\n/g, '\n').replace(/\\(["'])/g, '$1')).join('')
  assert.equal(text, SYSTEM_PROMPT)
})
