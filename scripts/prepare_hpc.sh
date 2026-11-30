#!/usr/bin/env bash
# Build/reuse the snapshot + grid cache + train-only statistics (+ PCA) on HPC.
#
# Usage:
#   scripts/prepare_hpc.sh CONFIG.yaml [--force-cache] [--force-stats] [--force-pca]
set -euo pipefail

if [[ $# -lt 1 ]]; then
    echo "usage: $0 CONFIG.yaml [prepare options...]" >&2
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

LOG_DIR="${LOG_DIR:-logs/hpc}"
mkdir -p "$LOG_DIR"
LOG_FILE="$LOG_DIR/prepare_${SLURM_JOB_ID:-local}_$(date +%Y%m%d_%H%M%S).log"
python -m training.cli prepare --config "$CONFIG" "$@" 2>&1 | tee "$LOG_FILE"
exit "${PIPESTATUS[0]}"
