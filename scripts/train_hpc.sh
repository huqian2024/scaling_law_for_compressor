#!/usr/bin/env bash
# HPC launcher for one training run.
#
# Usage:
#   scripts/train_hpc.sh CONFIG.yaml [extra `training.cli train` arguments]
#
# This script only activates the environment, records provenance and calls the
# Python entry point.  It does NOT choose a Slurm partition, GPU count, account
# or time limit: set those with `sbatch` options that match your actual site
# policy (they are intentionally not invented here).
set -euo pipefail

if [[ $# -lt 1 ]]; then
    echo "usage: $0 CONFIG.yaml [extra args...]" >&2
    exit 2
fi
CONFIG="$1"
shift

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

CONDA_ENV="${CONDA_ENV:-ai4s}"
if command -v conda >/dev/null 2>&1; then
    # shellcheck disable=SC1091
    source "$(conda info --base)/etc/profile.d/conda.sh"
    conda activate "$CONDA_ENV"
else
    echo "warning: conda not found; using the current python environment" >&2
fi

RUN_NAME="${EXPERIMENT_NAME:-$(date +%Y%m%d_%H%M%S)}"
LOG_DIR="${LOG_DIR:-logs/hpc}"
mkdir -p "$LOG_DIR"
LOG_FILE="$LOG_DIR/train_${SLURM_JOB_ID:-local}_${RUN_NAME}.log"

{
    echo "# started: $(date -Is)"
    echo "# host: $(hostname)"
    echo "# config: $CONFIG"
    echo "# job: ${SLURM_JOB_ID:-local} array=${SLURM_ARRAY_TASK_ID:-none}"
    env | grep -E '^(SLURM_|CUDA_VISIBLE_DEVICES)' | sort || true
    echo "# python: $(command -v python)"
    python -c 'import torch; print("# torch", torch.__version__, "cuda", torch.cuda.is_available(), "devices", torch.cuda.device_count())' 2>/dev/null || true
} | tee "$LOG_FILE"

python -m training.cli train --config "$CONFIG" "$@" 2>&1 | tee -a "$LOG_FILE"
STATUS=${PIPESTATUS[0]}
echo "# exit: $STATUS at $(date -Is)" | tee -a "$LOG_FILE"
exit "$STATUS"
