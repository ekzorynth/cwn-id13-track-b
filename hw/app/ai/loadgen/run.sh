#!/usr/bin/env bash
# วัดผลทั้งหมดตามลำดับของโจทย์ · รันบนเครื่องที่เช่าหลังเทรนเสร็จ (PHASE = eval จาก train.py)
#   run.sh eval       c3 baseline แล้ว c3 trained: validation + ชุดวัดผลลับ -> PHASE = serve เมื่อจบ (ทำขั้น C1 ต่อ)
#   run.sh load       c1 -> c2 -> c3 ด้วยโมเดลที่เทรน
#   run.sh failover   ต่อจาก load โดย c3 ยังเปิดอยู่ แล้วเขียน summary.json
#   เติม --rehearsal เพื่อซ้อมโดยไม่มี GPU ใน HW_FAKE_ROOT (/tmp/invoiceflow-fake)
set -euo pipefail
AI=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd); PY=${PYTHON:-python3}; stage=${1:-}; mode=${2:-}
if [ -n "$mode" ]; then export FAKE=1 HW_FAKE_ROOT=${HW_FAKE_ROOT:-/tmp/invoiceflow-fake}; PHASE=$HW_FAKE_ROOT/PHASE; HOLD=$HW_FAKE_ROOT/work/hold; else PHASE=${HW_PHASE:-$HOME/hw/PHASE}; HOLD=${HW_WORK:-$HOME/hw/work}/hold; fi
cluster() { bash "$AI/serve/cluster.sh" "$@"; }
lg() { "$PY" "$AI/loadgen/loadgen.py" "$@" $mode; }
phase() { [ "$(cat "$PHASE" 2>/dev/null)" = "$1" ] && return; mkdir -p "$(dirname "$PHASE")"; rm -f "$HOLD"; echo "$1" > "$PHASE.tmp"; mv "$PHASE.tmp" "$PHASE"; sleep 6; }
case "$stage" in
  eval) phase eval
    for m in baseline trained; do cluster start c3 $m; lg eval --set val --model $m; lg eval --set hidden --model $m; done
    lg compare
    touch "$HOLD"; sleep 8    # หยุดจับภาพ แล้วรอ heartbeat บันทึกภาพสุดท้ายในช่วง eval
    phase serve;;
  load) phase load; for c in c1 c2 c3; do cluster start $c trained; lg --config $c; done;;
  failover) lg failover; lg summarize;;
  *) sed -n '2,6p' "$0" >&2; exit 2;;
esac
