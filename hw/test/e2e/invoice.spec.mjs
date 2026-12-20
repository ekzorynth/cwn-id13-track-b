import { execFileSync } from 'node:child_process'
import { T, expect, tc } from './helpers.mjs'

tc('TC-G5-5', async (a) => {
  await a.login('staff1'); await a.say('โมเดลตอบไม่เป็น JSON ต้องลองครบ 3 ครั้งแล้วเป็น ERROR'); await a.post([`${T.ok}_badjson`, T.ok]); const r = await a.results(2)
  expect(r.find((x) => x.item.includes('badjson'))).toMatchObject({ status: 'ERROR', attempts: '3' }); expect(r.find((x) => !x.item.includes('badjson')).status).toBe('OK')
})
tc('TC-R4-4', async (a) => {
  // mock สร้างยอด 0 จริง ยอดติดลบ และยอดย่อยที่เป็น null ไม่ได้ จึงเรียกฟังก์ชันกติกาตัวเดียวกับที่เว็บใช้โดยตรง
  const base = { invoice_no: '1', invoice_date: '01/01/2020', seller: 'S', client: 'C', net_c: 10000, vat_c: 700, gross_c: 10700, conf_pct: 90 }; const got = []
  const cases = [[{ gross_c: 0 }, 'INVALID'], [{ gross_c: -1 }, 'INVALID'], [{ gross_c: null }, 'INVALID'], [{ net_c: null }, 'OK'], [{ vat_c: null, gross_c: 99999 }, 'OK']]
  const js = `import { evaluateStatus } from './lib/rules.ts'; console.log(JSON.stringify(${JSON.stringify(cases.map(([x]) => ({ ...base, ...x })))}.map((x) => evaluateStatus(x, { width: 640, height: 640 }))))`
  const out = JSON.parse(execFileSync('node', ['--experimental-strip-types', '--no-warnings', '--input-type=module', '-e', js], { cwd: new URL('../../app/web', import.meta.url), encoding: 'utf8' }))
  cases.forEach(([x], i) => got.push(`${JSON.stringify(x)} ${out[i]}`)); expect(out).toEqual(cases.map((c) => c[1]))
  await a.open('/login'); await a.say(`ฟังก์ชันกติกา: ${got.join(' · ')}`)
})
