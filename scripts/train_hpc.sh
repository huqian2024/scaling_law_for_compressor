#!/usr/bin/env bash
# HPC job script for one training run (inside a Slurm allocation).
#
# Directory layout follows the group HPC guide (~/code ~/data ~/logs ~/images ~/cache):
#   ~/code/compressor_ai4s            this repository
#   ~/data/cfx_dataset                raw CFX data (CFX_dat/{train,val,test} + CSVs)
#   ~/data/compressor_ai4s/snapshots  immutable snapshot JSON
#   ~/cache/compressor_ai4s           rebuildable grid cache
#   ~/logs/compressor_ai4s            runs/ and Slurm output
#
# Submit from submit-gateway (do NOT run long jobs on the gateway):
#   cd ~/code/compressor_ai4s
#   hgpu-batch -g 1 -c 8 -m 32G -t 08:00:00 \
#       -o ~/logs/compressor_ai4s/%x-%j.out \
#       -e ~/logs/compressor_ai4s/%x-%j.err \
#       scripts/train_hpc.sh configs/training/pca_mlp.yaml
#
# Limits from the HPC guide: <=2 GPUs per job, <=48 h per job (jobs >12 h go to
# the low-priority long QOS), <=2 active jobs per user.
set -euo pipefail

if [[ $# -lt 1 ]]; then
    echo "usage: $0 CONFIG.yaml [extra args...]" >&2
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

RUN_NAME="${EXPERIMENT_NAME:-$(date +%Y%m%d_%H%M%S)}"
LOG_DIR="${LOG_DIR:-$HOME/logs/compressor_ai4s}"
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
