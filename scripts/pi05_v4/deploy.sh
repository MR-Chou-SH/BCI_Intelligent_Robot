#!/usr/bin/env bash
# In the GPU container: bash scripts/pi05_v4/deploy.sh [deploy|start|probe|status|stop] [21999|15000]
set -euo pipefail
umask 077
here=$(cd "$(dirname "$0")" && pwd)
app=$(cd "$here/../.." && pwd)
step=${2:-21999}
case "$step" in 21999|15000) ;; *) echo 'Expected 21999 or 15000' >&2; exit 2;; esac
root=${PI05_HOME:-/root/sj-tmp/kitchen-pi05-v4}
mkdir -p "$root"
cd "$root"
export PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
export OPENPI_DATA_HOME="$PWD/cache" UV_CACHE_DIR="$PWD/uv-cache" UV_HTTP_TIMEOUT=180
export XLA_PYTHON_CLIENT_PREALLOCATE=false OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1
py="$PWD/venv/bin/python"
uv="$PWD/tools/bin/uv"
pid=$(cat service.pid 2>/dev/null || true)
running() {
    [[ $pid =~ ^[0-9]+$ && -r /proc/$pid/cmdline ]] &&
        grep -aqF 'integration.kitchen.vla.server' "/proc/$pid/cmdline" &&
        [[ $(readlink "/proc/$pid/cwd") == "$PWD" ]]
}
probe() {
    PYTHONPATH="$app" "$py" "$here/probe.py" "$step"
}
case ${1:-deploy} in
    status) if running; then echo "PID $pid"; tail -6 service.log; else echo STOPPED; exit 1; fi; exit;;
    stop) if running; then kill -TERM "$pid"; echo "Stopping $pid"; fi; exit;;
    probe) probe; exit;;
    start|deploy) ;;
    *) echo "Usage: $0 [deploy|start|probe|status|stop] [21999|15000]"; exit 2;;
esac
exec 9>deploy.lock
flock -n 9 || { echo 'Another deployment is running'; exit 1; }
if running; then
    echo "Already running (PID $pid). Use status, or stop before changing checkpoint."
    grep -aqF "$PWD/weights/$step" "/proc/$pid/cmdline"
    exit
fi
nvidia-smi --query-gpu=name,memory.free,driver_version --format=csv
python3 -c 'import socket; s=socket.socket(); s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1); s.bind(("127.0.0.1", 8001))'
if [[ ${1:-deploy} == deploy ]]; then
    if [[ ! -x $uv ]]; then
        python3 -m pip install --disable-pip-version-check --target tools uv==0.9.3
    fi
    python3 "$here/fetch.py" sources
    mkdir -p openpi lerobot cache/big_vision
    tar xzf incoming/openpi.tar.gz --strip-components=1 -C openpi
    tar xzf incoming/lerobot.tar.gz --strip-components=1 -C lerobot
    cp incoming/tokenizer.model cache/big_vision/paligemma_tokenizer.model
    if [[ ! -x $py ]]; then "$uv" venv --python "${PI05_PYTHON:-3.12}" venv; fi
    # Use locked wheels, including headless OpenCV. MuJoCo runs in a separate sim-venv.
    "$uv" export --directory openpi --frozen --no-dev --no-header --no-annotate \
        --no-emit-workspace --no-emit-package lerobot --no-emit-package mujoco \
        --no-emit-package dm-control --no-emit-package gym-aloha --no-emit-package opencv-python >locked.txt
    "$uv" pip install --python "$py" --no-deps --require-hashes -r locked.txt \
        --index-url "${PI05_INDEX:-https://mirrors.aliyun.com/pypi/simple/}"
fi
export PYTHONPATH="$app:$PWD/openpi/src:$PWD/openpi/packages/openpi-client/src:$PWD/lerobot"
export PATH="$PWD/venv/lib/$( "$py" -c 'import sys; print("python%d.%d"%sys.version_info[:2])')/site-packages/nvidia/cuda_nvcc/bin:$PATH"
"$py" -c 'import jax; from openpi.policies import policy_config; print(jax.devices("gpu"))'
python3 "$here/fetch.py" "$step" --endpoint "${PI05_ENDPOINT:-https://hf-mirror.com}"
nohup "$py" -u -m integration.kitchen.vla.server --backend openpi --config-name pi05_kitchen_bci_v4_b300 \
    --host 127.0.0.1 --port 8001 --checkpoint "$PWD/weights/$step" --rtc --rtc-mode trained \
    --execution-horizon 15 >service.log 2>&1 </dev/null 9>&- &
pid=$!
echo "$pid" >service.pid
echo "Loading $step (PID $pid), see $PWD/service.log"
for i in {1..300}; do
    kill -0 "$pid" 2>/dev/null || { tail -40 service.log; exit 1; }
    if grep -q '"ready": true' service.log; then
        probe
        echo "READY 127.0.0.1:8001"
        exit
    fi
    sleep 2
done
echo "Startup timeout, check $PWD/service.log" >&2
exit 1
