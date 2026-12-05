#!/usr/bin/env bash
set -euo pipefail
TASK_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$TASK_ROOT"
export PYTHONPATH="$TASK_ROOT"
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 PYTHONUNBUFFERED=1
export MUJOCO_GL="${MUJOCO_GL:-egl}"
export LP_NUM_THREADS="${LP_NUM_THREADS:-8}"
export HF_DATASETS_CACHE="${HF_DATASETS_CACHE:-$TASK_ROOT/.cache/kitchen_vla/datasets}"
export HF_LEROBOT_HOME="${HF_LEROBOT_HOME:-$TASK_ROOT/.cache/kitchen_vla/lerobot}"
export TOKENIZERS_PARALLELISM=false
VLA_COMMAND="${1:?render, replay, export, train, serve, serve-openpi, rollout, evaluate, long-eval}"
shift
case "$VLA_COMMAND" in
  render) exec .venv/bin/python -B -m integration.kitchen.vla.dataset render "$@" ;;
  replay) exec .venv/bin/python -B -m integration.kitchen.vla.dataset replay "$@" ;;
  export) exec thirdparty/smolvla/.venv/bin/python -B -m integration.kitchen.vla.dataset export "$@" ;;
  train) exec thirdparty/smolvla/.venv/bin/python -B thirdparty/smolvla/train.py "$@" ;;
  serve) exec thirdparty/smolvla/.venv/bin/python -B -m integration.kitchen.vla.server "$@" ;;
  # openpi (π0.5) lives in its own environment: OPENPI_PYTHON must be a python that
  # imports openpi/jax, and OPENPI_SRC its src/ directory (that python's own openpi
  # install is often a different branch without the kitchen config).
  serve-openpi)
    : "${OPENPI_PYTHON:?set OPENPI_PYTHON to a venv python that imports openpi}"
    : "${OPENPI_SRC:?set OPENPI_SRC to the openpi src/ directory to import}"
    export PYTHONPATH="$TASK_ROOT:$OPENPI_SRC"
    exec "$OPENPI_PYTHON" -B -m integration.kitchen.vla.server --backend openpi "$@" ;;
  rollout) exec .venv/bin/python -B -m integration.kitchen.vla.rollout "$@" ;;
  evaluate) exec .venv/bin/python -B -m integration.kitchen.vla.evaluate "$@" ;;
  long-eval) exec .venv/bin/python -B -m integration.kitchen.vla.long_eval "$@" ;;
  *) echo 'Unknown SmolVLA command' >&2; exit 2 ;;
esac
