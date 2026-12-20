# E2E · InvoiceFlow บน GPU ที่เช่า

เว็บเครื่องเรา (`AI_MODE=gpu`) → NGINX `least_conn` แบบที่ 3 บนเครื่องที่เช่า → โมเดลที่เทรนเอง · ส่ง 10 รายการแรกของ `ORDER` ผ่านหน้า `/submit`

- build-stamp: `hw-13b-ougysy · gpu · 2e9d6db · 2026-12-20T12:30:10.624Z · instance 66944932`
- ได้ผลครบ 10/10 · GPU 0 5 รายการ · GPU 1 5 รายการ
- หน้า `/telemetry`: `127.0.0.1:8001` up · `127.0.0.1:8002` up
- ภาพเคลื่อนไหว: [gpu-e2e.gif](../../evidence/gif/gpu-e2e.gif)

| # | id | request_id | x_upstream | กลุ่ม | สถานะ | answer |
|---|---|---|---|---|---|---|
| 1 | `d33b2bd5` | `5097f31acee44be8bc19c865628d6b70` | `127.0.0.1:8002` | GPU 1 | OK | `{"net_c":641135,"vat_c":64114,"client":"Shaw Group 58420 John Turnpike Suite 767 North Ricardo, NV 32611","seller":"Stone-Waller 53428 Peter Dale Apt. 293 Amberchester, IA 57427","gross_c":705249,"conf_pct":98,"invoice_no":"90508672","invoice_date":"04/16/2020"}` |
| 2 | `53d02110` | `4deeed51b77f878388af2742dd5928c1` | `127.0.0.1:8002` | GPU 1 | OK | `{"net_c":51681,"vat_c":5168,"client":"Turner-Green 7245 Stephens Orchard Lake Mitchellview, MI 50388","seller":"Hernandez, Coleman and Alvarado 6080 Justin Fort Suite 152 Brownburgh, NC 87582","gross_c":56849,"conf_pct":79,"invoice_no":"14878236","invoice_date":"04/26/2015"}` |
| 3 | `c34dc806` | `6e6aa628cd896dcf38bb2d4002ea698d` | `127.0.0.1:8001` | GPU 0 | OK | `{"net_c":868780,"vat_c":86878,"client":"Sheppard, Guerrero and Castillo 8846 Bryan Turnpike Wallaceborough, WI 93615","seller":"Hayes-Mcdonald 6220 Hughes Isle East Charlesmouth, NM 82727","gross_c":955658,"conf_pct":99,"invoice_no":"77404624","invoice_date":"10/20/2014"}` |
| 4 | `f979d814` | `fefa55f245d0315fa60c1063c3c0c5a0` | `127.0.0.1:8002` | GPU 1 | OK | `{"net_c":317299,"vat_c":31730,"client":"Herring-Floyd 8113 Hansen Cliff Apt. 826 Port Alice, ID 99663","seller":"Smith Ltd 290 Jodi Gardens Charlesview, TN 10958","gross_c":349029,"conf_pct":95,"invoice_no":"26343874","invoice_date":"07/17/2013"}` |
| 5 | `c82145a4` | `902e202e69c275c645171e38b34bb973` | `127.0.0.1:8001` | GPU 0 | OK | `{"net_c":195998,"vat_c":19600,"client":"Brady LLC 26039 Anita Stravenue North Peter, WA 22187","seller":"Potts, Reed and Miller USCGC Weeks FPO AA 06868","gross_c":215598,"conf_pct":94,"invoice_no":"72455228","invoice_date":"05/11/2021"}` |
| 6 | `17256e05` | `671a3340402043c172b8c59ca4916126` | `127.0.0.1:8001` | GPU 0 | WARN | `{"net_c":3765400,"vat_c":376540,"client":"English-Brown 56684 Tracey Ranch North Gabrielle, SC 15965","seller":"Wilkerson Ltd 49006 Saunders Villages Suite 098 North Jennifer, TN 83320","gross_c":4141940,"conf_pct":53,"invoice_no":"17619666","invoice_date":"03/09/2020"}` |
| 7 | `013d38d0` | `746c4d3f510913801ad72a5c25a51728` | `127.0.0.1:8002` | GPU 1 | ALERT | `{"net_c":1114725,"vat_c":11473,"client":"Wells-Avery 7065 Alejandro Forks Lake Jeffrey, ME 59849","seller":"Conley Ltd 262 Jeffrey Underpass Jamesview, WA 14945","gross_c":1226198,"conf_pct":62,"invoice_no":"58478169","invoice_date":"07/04/2016"}` |
| 8 | `7d661205` | `5b04c3255bdb8c459bae8bbfda30254f` | `127.0.0.1:8001` | GPU 0 | OK | `{"net_c":450256,"vat_c":45026,"client":"Cochran-Alvarez 488 Kenneth Mission Port Caroltown, NY 43776","seller":"Pierce PLC 3454 Mcbride Ramp Apt. 312 New Judy, WI 36022","gross_c":495282,"conf_pct":97,"invoice_no":"67856369","invoice_date":"05/27/2020"}` |
| 9 | `35cd32c9` | `683b2db1bdfc55bd64cdf0b567be18ad` | `127.0.0.1:8002` | GPU 1 | OK | `{"net_c":58193,"vat_c":5819,"client":"Sims PLC USS Kramer FPO AA 81651","seller":"Hopkins and Sons 62283 Flores Tunnel North Luis, IA 69983","gross_c":64012,"conf_pct":61,"invoice_no":"13194726","invoice_date":"05/29/2021"}` |
| 10 | `143225bb` | `2146bdf9c8a68028f9a659eb9bc5f5b1` | `127.0.0.1:8001` | GPU 0 | OK | `{"net_c":12375,"vat_c":1238,"client":"Wilson PLC 667 Wu Ports Marshallmouth, AK 03373","seller":"Gregory, Patterson and Fischer 439 Hunter Land South Jameschester, MT 09091","gross_c":13613,"conf_pct":95,"invoice_no":"12222347","invoice_date":"03/18/2017"}` |
