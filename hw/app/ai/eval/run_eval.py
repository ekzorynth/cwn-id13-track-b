#!/usr/bin/env python3
"""วัดคุณภาพบน validation และชุดวัดผลลับ · ใช้โค้ดใน ai/loadgen/loadgen.py ชุดเดียวกัน

    python3 ai/eval/run_eval.py --set val    --model baseline     -> results/train/val_predictions.jsonl
    python3 ai/eval/run_eval.py --set hidden --model trained      -> results/quality/predictions.jsonl
    python3 ai/eval/run_eval.py compare                           ตัวชี้วัดบน validation ของทั้ง 2 โมเดล
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "loadgen"))
import loadgen  # noqa: E402

if __name__ == "__main__":
    if "compare" not in sys.argv[1:]:
        sys.argv.insert(1, "eval")
    loadgen.main()
