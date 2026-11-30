"""Checkpoint format and safe (atomic) save/restore."""

from __future__ import annotations

import os
import random
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping

import numpy as np
import torch

from .reproducibility import git_commit

CHECKPOINT_VERSION = "ckpt_v1"


def capture_rng_state() -> dict:
    state = {
        "python": random.getstate(),
        "numpy": np.random.get_state(),
        "torch": torch.get_rng_state(),
    }
    if torch.cuda.is_available():
        state["cuda"] = torch.cuda.get_rng_state_all()
    return state


def restore_rng_state(state: Mapping[str, object]) -> None:
    if not state:
        return
    if "python" in state:
        random.setstate(state["python"])
    if "numpy" in state:
        np.random.set_state(state["numpy"])
    if "torch" in state:
        torch.set_rng_state(state["torch"])
    if "cuda" in state and torch.cuda.is_available():
        torch.cuda.set_rng_state_all(state["cuda"])


def save_checkpoint(path: str | Path, *, model: torch.nn.Module,
                    optimizer: torch.optim.Optimizer | None = None,
                    scheduler=None, scaler=None, epoch: int,
                    global_step: int, best_val: float, best_epoch: int,
                    config: Mapping[str, object], snapshot_id: str,
                    preprocess_version: str, model_info: Mapping[str, object],
                    history: list | None = None,
                    initialization: str = "FROM_SCRATCH",
                    extra: Mapping[str, object] | None = None) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "checkpoint_version": CHECKPOINT_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "model_state": model.state_dict(),
        "optimizer_state": optimizer.state_dict() if optimizer else None,
        "scheduler_state": scheduler.state_dict() if scheduler else None,
        "scaler_state": scaler.state_dict() if scaler else None,
        "epoch": int(epoch),
        "global_step": int(global_step),
        "best_val": float(best_val),
        "best_epoch": int(best_epoch),
        "config": dict(config),
        "snapshot_id": str(snapshot_id),
        "preprocess_version": str(preprocess_version),
        "model_info": dict(model_info),
        "initialization": str(initialization),
        "git_commit": git_commit(),
        "rng": capture_rng_state(),
        "history": list(history or []),
        "extra": dict(extra or {}),
    }
    tmp = path.with_name(path.name + ".tmp")
    torch.save(payload, tmp)
    os.replace(tmp, path)
    return path


def load_checkpoint(path: str | Path, map_location="cpu") -> dict:
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"checkpoint not found: {path}")
    payload = torch.load(path, map_location=map_location, weights_only=False)
    if not isinstance(payload, dict):
        raise ValueError(f"{path}: checkpoint payload is not a mapping")
    version = payload.get("checkpoint_version")
    if version != CHECKPOINT_VERSION:
        raise ValueError(
            f"{path}: unsupported checkpoint version {version!r} "
            f"(expected {CHECKPOINT_VERSION})"
        )
    return payload


def checkpoint_files(run_dir: str | Path) -> dict:
    run_dir = Path(run_dir)
    return {
        "best": run_dir / "best.pt",
        "last": run_dir / "last.pt",
    }
