#!/usr/bin/env bash
# InvoiceFlow · เปิด ปิด และสลับระบบ Serving บนเครื่องที่เช่า (1 โหนด 2 GPU · vLLM หลัง NGINX :8080)
#
#   cluster.sh start <c1|c2|c3> <baseline|trained>   เปิดหรือสลับแบบ · คืนเมื่อทุก replica และ NGINX พร้อม
#   cluster.sh stop-gpu1     SIGKILL ทุก process ของ GPU 1 (พอร์ต 8002) พร้อมกันโดยไม่บอก NGINX (ทดสอบ Failover)
#                            stdout = {"stop_utc":"...","stopped_upstreams":["127.0.0.1:8002"]}
#   cluster.sh start-gpu1    เปิด replica ของ GPU 1 กลับโดยไม่แตะ GPU 0 และ NGINX · stdout = {"restart_utc":"..."}
#   cluster.sh status        exit 0 = ครบ · 1 = มีตัวที่ไม่ตอบ · 3 = ไม่ได้เปิด
#   cluster.sh stop          ปิดทั้งหมด (ล็อกคงอยู่ เปิดใหม่แล้วเขียนต่อ) · รอจนไม่เหลือ VLLM::EngineCore และ GPU ว่าง
#
#   c1  GPU 0: 8001 · --max-num-seqs 1        c2  GPU 0: 8001 · --max-num-seqs 256
#   c3  GPU 0: 8001 · GPU 1: 8002 · --max-num-seqs 256 (1 replica ต่อ GPU · Data Parallelism)
#   ชื่อโมเดลใน vLLM = invoice · baseline = Qwen/Qwen3-VL-2B-Instruct ไม่ใส่ adapter · trained = ~/hw/merged (จาก train.py)
#
# เตรียมเครื่อง: apt-get install -y nginx && pip install -r ai/serve/requirements.txt
# API key: สร้างครั้งแรกที่ ~/hw/secret/api_key.env (AI_API_KEY=...) หรือใช้ค่าใน env AI_API_KEY ถ้าตั้งไว้ตอนนั้น
#          ผู้เรียกอ่านด้วย  set -a; . ~/hw/secret/api_key.env; set +a
# env: HW_RESULTS HW_WORK HW_MERGED (ตาม ai/common/hw.py) · HW_SECRET · BASE_MODEL · VLLM_BIN · MAX_MODEL_LEN=8192
#      GPU_MEM_UTIL=0.90 · READY_TIMEOUT=900 · GPU_FREE_MIB=1500 · PYTHON · NGINX_BIN
# ซ้อมโดยไม่มี GPU: ใส่ FAKE=1 หน้าทุกคำสั่ง · ใช้ fake_vllm.py แทน vLLM · ไฟล์อยู่ใน /tmp/invoiceflow-fake (HW_FAKE_ROOT)
#          ไม่ปนกับผลจริง · ถ้าเครื่องไม่มี nginx จะดาวน์โหลดไว้ในโฟลเดอร์ซ้อม ไม่ติดตั้งลงระบบ
set -uo pipefail

CODE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
FAKE=${FAKE:-0}
ROOT=$HOME/hw
[ "$FAKE" = 1 ] && ROOT=${HW_FAKE_ROOT:-/tmp/invoiceflow-fake}
export HW_RESULTS=${HW_RESULTS:-$ROOT/results} HW_WORK=${HW_WORK:-$ROOT/work} HW_MERGED=${HW_MERGED:-$ROOT/merged}
SECRET=${HW_SECRET:-$ROOT/secret}
RUN=$HW_WORK/serve                 # pid · ล็อกของ process · state · config ที่ใช้อยู่
STATE=$RUN/state
ACTIVE=$RUN/nginx-active.conf
NGINX_PID=$HW_WORK/nginx.pid
PYTHON=${PYTHON:-python3}
NGINX_BIN=${NGINX_BIN:-}
VLLM_BIN=${VLLM_BIN:-vllm}
BASE_MODEL=${BASE_MODEL:-Qwen/Qwen3-VL-2B-Instruct}
SERVED=invoice
unset NGINX                        # nginx ใช้ชื่อนี้ส่ง socket ระหว่าง process ถ้าตั้งไว้จะไม่เป็น daemon

say() { echo "[cluster] $*" >&2; }
die() { echo "[cluster] ERROR: $*" >&2; exit 1; }
utc_ms() { date -u +%FT%T.%3NZ; }
gpu_of() { echo $(( $1 - 8001 )); }          # 8001 -> 0 · 8002 -> 1
port_busy() { (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null; }
health() { curl -s -m 3 "http://127.0.0.1:$1/health" 2>/dev/null; }
models() { curl -s -m 3 "http://127.0.0.1:$1/v1/models" 2>/dev/null; }

# replica แต่ละตัวเปิดด้วย setsid จึงเป็นหัวของ process group ของตัวเอง (pgid = pid ใน server_<port>.pid)
# vLLM แตก VLLM::EngineCore เป็น process ลูกในกลุ่มเดียวกัน · ฆ่าทั้งกลุ่มจึงคืน GPU ได้ครบ
group_pids() {      # group_pids <pgid> -> pid ที่ยังมีชีวิต (ไม่นับ zombie ซึ่งใน container ยังตอบ kill -0)
  ps -eo pid=,pgid=,stat= 2>/dev/null | awk -v g="$1" '$2 == g && $3 !~ /^Z/ { print $1 }'
}
server_pgid() {     # server_pgid <port> -> pgid ถ้ากลุ่มนั้นยังมี process อยู่
  local g; g=$(cat "$RUN/server_$1.pid" 2>/dev/null) && [ -n "$g" ] || return 1
  [ -n "$(group_pids "$g")" ] && echo "$g"
}
nginx_pid() {
  local pid; pid=$(cat "$NGINX_PID" 2>/dev/null) && [ -n "$pid" ] || return 1
  tr '\0' ' ' 2>/dev/null < "/proc/$pid/cmdline" | grep -q "$ACTIVE" && echo "$pid"
}
engine_cores() { pgrep -f '^VLLM::' 2>/dev/null; }

# ---------------------------------------------------------------- เตรียม
find_tools() {
  if [ "$FAKE" = 1 ]; then
    "$PYTHON" -c 'import asyncio, json' || die "ไม่พบ $PYTHON"
  else
    command -v "$VLLM_BIN" >/dev/null || die "ไม่พบ vLLM ($VLLM_BIN): pip install -r $CODE/requirements.txt"
  fi
  local private=$HW_WORK/nginx-deb
  [ -n "$NGINX_BIN" ] || NGINX_BIN=$(PATH=$PATH:/usr/sbin command -v nginx)
  if [ -z "$NGINX_BIN" ] && [ "$FAKE" = 1 ]; then
    NGINX_BIN=$private/root/usr/sbin/nginx
    if [ ! -x "$NGINX_BIN" ]; then
      say "โหมดซ้อม: ดาวน์โหลด nginx ไว้ที่ $private (ครั้งแรกครั้งเดียว)"
      mkdir -p "$private/root"
      ( cd "$private" && { apt-get download nginx; apt-get download nginx-core; } >/dev/null 2>&1
        for d in ./*.deb; do dpkg -x "$d" root; done )
      [ -x "$NGINX_BIN" ] || die "ดาวน์โหลด nginx ไม่สำเร็จ · ติดตั้งเองแล้วระบุ NGINX_BIN=<path>"
    fi
  fi
  [ -n "$NGINX_BIN" ] || die "ไม่พบ nginx: apt-get install -y nginx"
}

ensure_key() {      # ไม่พิมพ์ค่า key ออกจอหรือล็อก
  local key
  if [ ! -s "$SECRET/api_key.env" ]; then
    key=${AI_API_KEY:-$("$PYTHON" -c 'import secrets; print(secrets.token_urlsafe(32))')}
    ( umask 077; mkdir -p "$SECRET"; echo "AI_API_KEY=$key" > "$SECRET/api_key.env" )
    say "สร้าง API key ที่ $SECRET/api_key.env"
  fi
  key=$(sed -n 's/^AI_API_KEY=//p' "$SECRET/api_key.env")
  [[ $key =~ ^[A-Za-z0-9_-]{16,128}$ ]] || die "key ใน $SECRET/api_key.env ต้องเป็น A-Z a-z 0-9 _ - ยาว 16-128 ตัว"
  ( umask 077; echo "set \$hw_api_key \"$key\";" > "$SECRET/api_key.conf" )
  chmod 600 "$SECRET/api_key.env" "$SECRET/api_key.conf"
}

render_conf() {     # พาธเริ่มต้นใน repository คือ /root/hw · บนเครื่องที่เช่าจึงได้ไฟล์เหมือนต้นฉบับทุกไบต์
  local extra=() t
  if [[ $NGINX_BIN == "$HW_WORK"/* ]]; then    # nginx ที่ไม่ได้ติดตั้งลงระบบไม่มี /var/lib/nginx
    mkdir -p "$RUN/tmp"
    extra=(-e "s#^user .*#user $(id -un);#")
    for t in client_body proxy fastcgi uwsgi scgi; do extra+=(-e "/^http {/a\\    ${t}_temp_path $RUN/tmp/$t;"); done
  fi
  sed -e "s#/root/hw/results/#$HW_RESULTS/#g" -e "s#/root/hw/work/#$HW_WORK/#g" -e "s#/root/hw/secret/#$SECRET/#g" \
      ${extra[@]+"${extra[@]}"} "$1"
}

# ---------------------------------------------------------------- GPU
gpu_used_mib() { nvidia-smi --query-gpu=memory.used --format=csv,noheader,nounits -i "$1" 2>/dev/null | tr -d ' '; }

wait_gpu_free() {   # wait_gpu_free <gpu...> · VLLM::EngineCore ค้างได้หลังปิด vLLM จึงตรวจทั้ง process และหน่วยความจำ
  [ "$FAKE" = 1 ] && return 0
  local i g used busy cores
  for i in $(seq 1 120); do
    busy=""; cores=""; [ $# -gt 1 ] && cores=$(engine_cores)   # ขอใบเดียว: EngineCore ที่เห็นเป็นของอีกใบซึ่งยังให้บริการ ห้ามแตะ
    for g in "$@"; do
      used=$(gpu_used_mib "$g"); [ -n "$used" ] && [ "$used" -lt "${GPU_FREE_MIB:-1500}" ] || busy+=" gpu$g=${used:-?}MiB"
    done
    [ -z "$busy" ] && [ -z "$cores" ] && return 0
    if [ "$i" = 40 ] && [ -n "$cores" ]; then
      say "ยังมี VLLM::EngineCore ค้าง ($(echo $cores)) · SIGKILL"; kill -9 $cores 2>/dev/null
    fi
    sleep 0.5
  done
  say "GPU ยังไม่ว่าง:$busy ${cores:+EngineCore=$(echo $cores)}"
  nvidia-smi --query-compute-apps=pid,process_name,used_memory --format=csv,noheader >&2
  return 1
}

# ---------------------------------------------------------------- replica ของโมเดล
start_servers() {   # start_servers <model_path> <max_num_seqs> <port...>
  local model=$1 seqs=$2 port; shift 2
  for port in "$@"; do port_busy "$port" && die "พอร์ต $port ถูกใช้โดย process อื่น"; done
  for port in "$@"; do
    local cmd
    if [ "$FAKE" = 1 ]; then
      cmd=("$PYTHON" "$CODE/fake_vllm.py" --port "$port" --model "$model" --served-model-name "$SERVED"
           --max-num-seqs "$seqs" --max-model-len "${MAX_MODEL_LEN:-8192}")
    else
      cmd=("$VLLM_BIN" serve "$model" --served-model-name "$SERVED" --host 127.0.0.1 --port "$port"
           --max-num-seqs "$seqs" --max-model-len "${MAX_MODEL_LEN:-8192}"
           --gpu-memory-utilization "${GPU_MEM_UTIL:-0.90}" --limit-mm-per-prompt '{"image":1,"video":0}'
           --max-logprobs 5 --generation-config vllm)
    fi
    env -u AI_API_KEY CUDA_VISIBLE_DEVICES="$(gpu_of "$port")" HW_SERVE_PORT="$port" \
        OMP_NUM_THREADS="${OMP_NUM_THREADS:-4}" VLLM_NO_USAGE_STATS=1 \
        nohup setsid "${cmd[@]}" > "$RUN/server_$port.log" 2>&1 < /dev/null 9>&- &
    echo $! > "$RUN/server_$port.pid"
  done
}

wait_servers() {    # wait_servers <model_path> <port...> · ตรวจด้วยว่าเป็นโมเดลที่เพิ่งสั่งเปิด (root ใน /v1/models)
  local model=$1 t0=$SECONDS port m left; shift
  left=("$@")
  while [ ${#left[@]} -gt 0 ]; do
    local still=()
    for port in "${left[@]}"; do
      if [[ $(curl -s -o /dev/null -w '%{http_code}' -m 3 "http://127.0.0.1:$port/health" 2>/dev/null) == 200 ]] \
         && m=$(models "$port") && [[ $m == *"\"id\":\"$SERVED\""* ]]; then
        [[ $m == *"\"root\":\"$model\""* ]] || { say "พอร์ต $port เปิดโมเดลไม่ตรงที่สั่ง: $m"; return 1; }
      elif [ $((SECONDS - t0)) -gt 3 ] && ! server_pgid "$port" >/dev/null; then
        say "replica พอร์ต $port ล้มตอนเปิด:"; tail -20 "$RUN/server_$port.log" >&2; return 1
      else still+=("$port"); fi
    done
    left=(${still[@]+"${still[@]}"})
    [ ${#left[@]} -eq 0 ] && break
    [ $((SECONDS - t0)) -gt "${READY_TIMEOUT:-900}" ] && { say "หมดเวลา ยังไม่พร้อม: ${left[*]}"; return 1; }
    sleep 1
  done
  say "พร้อม $# replica ใน $((SECONDS - t0)) วินาที"
}

kill_groups() {     # kill_groups <signal> <port...> · ส่งสัญญาณให้ทั้ง process group (รวม EngineCore)
  local sig=$1 port g; shift
  for port in "$@"; do g=$(server_pgid "$port") && kill "-$sig" -- "-$g" 2>/dev/null; done
}

stop_servers() {
  local f port ports=() i alive=0
  for f in "$RUN"/server_*.pid; do
    [ -e "$f" ] || continue
    port=${f##*server_}; ports+=("${port%.pid}")
  done
  if [ ${#ports[@]} -gt 0 ]; then
    kill_groups TERM "${ports[@]}"
    for i in $(seq 1 150); do
      alive=0; for port in "${ports[@]}"; do server_pgid "$port" >/dev/null && alive=1; done
      [ $alive = 0 ] && break
      [ "$i" = 100 ] && kill_groups KILL "${ports[@]}"
      sleep 0.2
    done
    [ "$alive" = 0 ] || die "ปิด replica ไม่สำเร็จ"
  fi
  rm -f "$RUN"/server_*.pid "$STATE"
  wait_gpu_free 0 1 || die "ปิดแล้วแต่ GPU ยังไม่ว่าง"
}

# ---------------------------------------------------------------- NGINX
activate_nginx() {  # activate_nginx <c1|c2|c3> · reload เปิดไฟล์ล็อกเดิมแบบต่อท้าย จึงไม่ตัดล็อก
  local config=$1 pid i ok=0
  mv "$ACTIVE.new" "$ACTIVE"
  if pid=$(nginx_pid); then
    kill -HUP "$pid"
  else
    port_busy 8080 && { say "พอร์ต 8080 ถูกใช้โดย process อื่น"; return 1; }
    "$NGINX_BIN" -c "$ACTIVE" 9>&- >&2 || return 1
  fi
  for i in $(seq 1 100); do        # worker เก่าอาจยังรับคำขอชั่วครู่หลัง HUP จึงรอให้ตอบแบบใหม่ติดกัน 10 ครั้ง
    if [[ $(health 8080) == *"\"config\":\"$config\""* ]]; then ok=$((ok + 1)); else ok=0; sleep 0.1; fi
    [ $ok = 10 ] && return 0
  done
  say "NGINX ไม่เปลี่ยนเป็นแบบ $config"; tail -5 "$HW_RESULTS/serving/nginx_error.log" >&2
  return 1
}

# ---------------------------------------------------------------- คำสั่ง
cmd_start() {
  local config=${1:-} which=${2:-} conf gpus=1 seqs=256 ports=(8001) model have
  case "$config" in
    c1) conf=nginx_c1.conf seqs=1;;
    c2) conf=nginx_c2.conf;;
    c3) conf=nginx.conf gpus=2 ports=(8001 8002);;
    *) die "ต้องระบุ c1 c2 หรือ c3";;
  esac
  case "$which" in
    baseline) model=$BASE_MODEL;;
    trained)  model=$HW_MERGED;;
    *) die "ต้องระบุ baseline หรือ trained";;
  esac
  # ตรวจทุกอย่างให้ผ่านก่อนปิดระบบเดิม
  if [ "$FAKE" = 1 ]; then
    [ "$HW_RESULTS" != "$HOME/hw/results" ] || die "FAKE=1 ห้ามเขียนลง $HOME/hw/results ซึ่งเป็นผลจริง"
  else
    [ "$which" = baseline ] || [ -f "$model/config.json" ] || die "ไม่พบโมเดลที่เทรน $model/config.json (รัน ai/train/train.py ก่อน)"
    have=$(nvidia-smi -L 2>/dev/null | grep -c '^GPU ')
    [ "$have" -ge "$gpus" ] || die "ต้องใช้ $gpus GPU แต่เครื่องมี $have (ซ้อมโดยไม่มี GPU ใช้ FAKE=1)"
  fi
  mkdir -p "$HW_RESULTS/serving"
  find_tools
  ensure_key
  render_conf "$CODE/$conf" > "$ACTIVE.new"
  "$NGINX_BIN" -t -q -c "$ACTIVE.new" >&2 || die "$conf ไม่ผ่าน nginx -t"

  say "start $config $which · ${#ports[@]} replica · --max-num-seqs $seqs · $model"
  trap 'stop_servers; exit 130' INT TERM
  stop_servers                     # ปิดแบบเดิมและรอจน GPU ว่างก่อนเปิดรอบใหม่
  start_servers "$model" "$seqs" "${ports[@]}"
  wait_servers "$model" "${ports[@]}" || { stop_servers; die "เปิด replica ไม่ครบ"; }
  activate_nginx "$config" || { stop_servers; die "เปิด NGINX ไม่สำเร็จ"; }
  trap - INT TERM
  # config ที่ใช้จริงเป็นไฟล์ผล ต้องอยู่ใน results/ ขณะรันเพื่อให้ heartbeat บันทึก sha256 (ไม่มีค่า key ในไฟล์)
  cmp -s "$ACTIVE" "$HW_RESULTS/serving/$conf" || cp "$ACTIVE" "$HW_RESULTS/serving/$conf"
  printf 'CONFIG=%s\nMODEL=%s\nMODEL_PATH="%s"\nSEQS=%s\nPORTS="%s"\nSTARTED_UTC=%s\n' \
    "$config" "$which" "$model" "$seqs" "${ports[*]}" "$(utc_ms)" > "$STATE"
  say "READY http://127.0.0.1:8080 -> ${ports[*]} (model $SERVED)"
}

load_state() {
  [ -f "$STATE" ] || die "ระบบยังไม่ได้เปิด"
  . "$STATE"
  [ "$CONFIG" = c3 ] || die "แบบ $CONFIG ไม่ใช้ GPU 1"
}

cmd_stop_gpu1() {
  local g t i alive pids
  load_state
  g=$(server_pgid 8002) || die "replica ของ GPU 1 หยุดอยู่แล้ว"
  pids=$(group_pids "$g")
  t=$(utc_ms)
  kill -9 -- "-$g" 2>/dev/null; kill -9 $pids 2>/dev/null   # ทั้งกลุ่ม รวม EngineCore ที่ถือหน่วยความจำ GPU 1
  for i in $(seq 1 100); do
    alive=0; server_pgid 8002 >/dev/null && alive=1
    [ $alive = 0 ] && break; sleep 0.05
  done
  [ $alive = 0 ] || die "process ของ GPU 1 ยังไม่ตาย"
  echo "{\"stop_utc\":\"$t\",\"stopped_upstreams\":[\"127.0.0.1:8002\"]}"
}

cmd_start_gpu1() {
  local t
  load_state; find_tools
  server_pgid 8002 >/dev/null && die "พอร์ต 8002 ยังทำงานอยู่"
  wait_gpu_free 1 || die "GPU 1 ยังไม่ว่าง"
  t=$(utc_ms)
  start_servers "$MODEL_PATH" "$SEQS" 8002
  wait_servers "$MODEL_PATH" 8002 || die "เปิด replica ของ GPU 1 กลับไม่สำเร็จ"
  echo "{\"restart_utc\":\"$t\"}"
}

cmd_status() {
  [ -f "$STATE" ] || { echo "DOWN"; return 3; }
  local port h bad=0
  . "$STATE"
  echo "config=$CONFIG model=$MODEL max_num_seqs=$SEQS started=$STARTED_UTC fake=$FAKE"
  for port in $PORTS; do
    h=$(models "$port"); [[ $h == *"\"id\":\"$SERVED\""* ]] || bad=$((bad + 1))
    echo "  127.0.0.1:$port gpu$(gpu_of "$port") pgid=$(server_pgid "$port" || echo -) $([ -n "$h" ] && echo up || echo ไม่ตอบ)"
  done
  h=$(health 8080); [[ $h == *"\"config\":\"$CONFIG\""* ]] || bad=$((bad + 1))
  echo "  nginx :8080 pid=$(nginx_pid || echo -) ${h:-ไม่ตอบ}"
  [ "$FAKE" = 1 ] || nvidia-smi --query-gpu=index,memory.used,utilization.gpu --format=csv,noheader | sed 's/^/  gpu /'
  [ $bad = 0 ] && echo "OK" || { echo "PROBLEM: $bad ตัวไม่ตอบ"; return 1; }
}

cmd_stop() {
  local pid i
  if pid=$(nginx_pid); then        # ปิดประตูก่อน โดยให้คำขอที่ค้างจบ
    kill -QUIT "$pid"
    for i in $(seq 1 50); do nginx_pid >/dev/null || break; sleep 0.2; done
    nginx_pid >/dev/null && kill -TERM "$pid"
  fi
  stop_servers
  say "ปิดแล้ว"
}

cmd=${1:-}; [ $# -gt 0 ] && shift
case "$cmd" in
  start|stop|stop-gpu1|start-gpu1)
    mkdir -p "$RUN" || exit 1
    exec 9> "$RUN/lock"; flock -n 9 || die "มี cluster.sh อีกคำสั่งกำลังทำงาน"
    "cmd_${cmd//-/_}" "$@";;
  status) cmd_status;;
  *) sed -n '2,24p' "$0" >&2; exit 2;;
esac
