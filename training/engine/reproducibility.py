"""Seeding, environment capture and reproducibility helpers."""

from __future__ import annotations

import json
import os
import platform
import random
import socket
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import torch

from ..config import REPO_ROOT


def seed_everything(seed: int, deterministic: bool = False) -> None:
    seed = int(seed)
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    if torch.cuda.is_available():
        torch.cuda.manual_seed_all(seed)
    if deterministic:
        torch.backends.cudnn.deterministic = True
        torch.backends.cudnn.benchmark = False
        torch.use_deterministic_algorithms(True, warn_only=True)
    else:
        torch.backends.cudnn.benchmark = True


def select_device(name: str = "auto") -> torch.device:
    name = str(name or "auto")
    if name == "auto":
        return torch.device("cuda" if torch.cuda.is_available() else "cpu")
    device = torch.device(name)
    if device.type == "cuda" and not torch.cuda.is_available():
        raise RuntimeError(
            "training.device requests CUDA but torch.cuda.is_available() is "
            "False; run on a GPU node or set training.device=cpu"
        )
    return device


def git_commit(repo_root: str | Path = REPO_ROOT) -> str:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=str(repo_root),
            capture_output=True, text=True, timeout=10, check=False)
        commit = out.stdout.strip()
        if commit:
            dirty = subprocess.run(
                ["git", "status", "--porcelain"], cwd=str(repo_root),
                capture_output=True, text=True, timeout=20, check=False)
            suffix = "-dirty" if dirty.stdout.strip() else ""
            return commit + suffix
    except (OSError, subprocess.SubprocessError):
        pass
    return "unknown"


def environment_info() -> dict:
    info = {
        "written_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "hostname": socket.gethostname(),
        "platform": platform.platform(),
        "python": platform.python_version(),
        "numpy": np.__version__,
        "torch": torch.__version__,
        "torch_cuda": torch.version.cuda,
        "cuda_available": bool(torch.cuda.is_available()),
        "cudnn": torch.backends.cudnn.version() if torch.backends.cudnn.is_available() else None,
        "gpu_devices": [],
        "slurm": {},
        "git_commit": git_commit(),
    }
    if torch.cuda.is_available():
        for i in range(torch.cuda.device_count()):
            props = torch.cuda.get_device_properties(i)
            info["gpu_devices"].append({
                "index": i, "name": props.name,
                "total_memory_gb": round(props.total_memory / 2**30, 2),
                "multi_processor_count": props.multi_processor_count,
            })
    for key in ("SLURM_JOB_ID", "SLURM_JOB_NAME", "SLURM_NODELIST",
                "SLURM_NTASKS", "SLURM_CPUS_PER_TASK", "SLURM_JOB_PARTITION",
                "SLURM_ARRAY_TASK_ID", "CUDA_VISIBLE_DEVICES"):
        value = os.environ.get(key)
        if value:
            info["slurm"][key] = value
    return info


def write_environment(path: str | Path) -> dict:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    info = environment_info()
    text = ["# environment captured by training.engine.reproducibility"]
    for key, value in info.items():
        if key == "slurm":
            text.append("slurm:")
            for sub, sub_value in value.items():
                text.append(f"  {sub}: {sub_value}")
        elif key == "gpu_devices":
            text.append("gpu_devices:")
            for gpu in value:
                text.append(f"  - {gpu}")
        else:
            text.append(f"{key}: {value}")
    path.write_text("\n".join(text) + "\n", encoding="utf-8")
    return info


def write_git_commit(path: str | Path) -> str:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    commit = git_commit()
    dirty = subprocess.run(
        ["git", "status", "--porcelain"], cwd=str(REPO_ROOT),
        capture_output=True, text=True, timeout=20, check=False).stdout
    path.write_text(
        f"commit: {commit}\n\n# git status --porcelain\n{dirty}", encoding="utf-8")
    return commit
