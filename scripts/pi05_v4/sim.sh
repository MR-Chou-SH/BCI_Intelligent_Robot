#!/usr/bin/env bash
# Run from the same data directory as pi05-v4.sh. Keep the policy environment intact.
set -euo pipefail
umask 077
export UV_CACHE_DIR="$PWD/uv-cache" UV_NO_PROGRESS=1
if [[ $1 == setup ]]; then
    [[ -x sim-venv/bin/python ]] || tools/bin/uv venv --python 3.12 sim-venv
    tools/bin/uv pip install --python sim-venv/bin/python --index-url "${PI05_INDEX:-https://mirrors.aliyun.com/pypi/simple/}" -r sim/robot_arm/requirements-kitchen-research.txt
    printf '%s\n' '{"file_format_version":"1.0.0","ICD":{"library_path":"libEGL_nvidia.so.0"}}' > sim-nvidia.json
    shift
fi
export __EGL_VENDOR_LIBRARY_FILENAMES="$PWD/sim-nvidia.json"
export MUJOCO_GL=egl OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
cd sim
exec ../sim-venv/bin/python -Bu -m integration.kitchen.vla.cloud_rollout "$@"
