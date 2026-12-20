# คำตอบของ AI · ระยะ M และ C

| ขั้น | ไฟล์ | ผล |
|---|---|---|
| M1 | `train/DATA-CARD.md` · `train/split.json` | เทรน 425 ใบ · validation 50 ใบ · ไม่ใช้ split `test` · ไม่ซ้ำกับชุดลับ |
| M2 | `train/train-log.csv` · `train/model-card.json` | LoRA 8 epoch บน 2 GPU ในช่วง `train` 16.0 นาที · เลือก epoch 4 |
| M3 | `train/val_predictions.jsonl` | `acc_all` 96.0 → 96.0 |
| M4 | `train/COMPARE.md` | ช่องรองผิด 3 ใบ · Overfitting หลัง epoch 4 |
| C1 | `deploy/E2E.md` | สำเร็จ 10/10 · GPU ละ 5 รายการ |
| C2 | `quality/predictions.jsonl` | 26 ใบ 2 รอบ · error 0 |
| C3 | `serving/summary.json` | ความจุ 4 · 256 · 256 คน |
| C4 | `serving/failover_timeline.json` | error 0 ในวินาทีที่ 40–90 · ขาดกลางทาง 63 คำขอในวินาทีที่ 30–40 |
| C5 | `serving/SERVING.md` | คอขวดของ c3 คือ GPU |
