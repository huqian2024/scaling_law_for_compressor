#!/usr/bin/env bash
# Build/reuse snapshot + grid cache + train-only statistics (+ PCA) on HPC.
#
# Layout: ~/code/compressor_ai4s, ~/data/cfx_dataset,
#         ~/data/compressor_ai4s/snapshots, ~/cache/compressor_ai4s,
#         ~/logs/compressor_ai4s
#
# Submit from submit-gateway, e.g.:
#   hgpu-batch -g 1 -c 8 -m 32G -t 04:00:00 \
#       -o ~/logs/compressor_ai4s/%x-%j.out \
#       -e ~/logs/compressor_ai4s/%x-%j.err \
#       scripts/prepare_hpc.sh configs/training/pca_mlp.yaml
set -euo pipefail

if [[ $# -lt 1 ]]; then
    echo "usage: $0 CONFIG.yaml [prepare options...]" >&2
    exit 2
fi
CONFIG="$1"
shift

if [[ -n "${REPO_ROOT:-}" ]]; then
    :
elif [[ -f "$PWD/training/cli.py" ]]; then
    REPO_ROOT="$PWD"                       # submitted from the repository
elif [[ -f "$HOME/code/compressor_ai4s/training/cli.py" ]]; then
    REPO_ROOT="$HOME/code/compressor_ai4s" # recommended HPC layout
else
    REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
fi
cd "$REPO_ROOT"

CONDA_ENV="${CONDA_ENV:-ai4s}"
if ! command -v conda >/dev/null 2>&1; then
    for prefix in "$HOME/miniconda3" "$HOME/conda" "$HOME/anaconda3"; do
        if [[ -f "$prefix/etc/profile.d/conda.sh" ]]; then
            # shellcheck disable=SC1090
            source "$prefix/etc/profile.d/conda.sh"
            break
        fi
    done
fi
if command -v conda >/dev/null 2>&1; then
    conda activate "$CONDA_ENV"
else
    echo "warning: conda not found; using the current python environment" >&2
fi

LOG_DIR="${LOG_DIR:-$HOME/logs/compressor_ai4s}"
mkdir -p "$LOG_DIR"
LOG_FILE="$LOG_DIR/prepare_${SLURM_JOB_ID:-local}_$(date +%Y%m%d_%H%M%S).log"
python -m training.cli prepare --config "$CONFIG" "$@" 2>&1 | tee "$LOG_FILE"
exit "${PIPESTATUS[0]}"
