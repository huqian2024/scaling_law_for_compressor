"""Train-only normalisation statistics for parameters and fields.

Leakage rule: these statistics are fitted on the *training split only* and
stored next to the cache; validation and test data are only transformed with
them, never used to estimate them.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Mapping, Sequence

import numpy as np

from .cache import GridCache

NORMALIZE_VERSION = "norm_v1"


def compute_stats(cache: GridCache, indices: Sequence[int], *,
                  eps: float = 1e-8, progress=None) -> dict:
    """Stream the selected samples once and accumulate mean/std/min/max."""

    indices = [int(i) for i in indices]
    if not indices:
        raise ValueError("cannot compute normalisation statistics from 0 samples")
    C = cache.channels
    D = cache.params_dim
    p_sum = np.zeros(D, dtype=np.float64)
    p_sq = np.zeros(D, dtype=np.float64)
    f_sum = np.zeros(C, dtype=np.float64)
    f_sq = np.zeros(C, dtype=np.float64)
    f_count = np.zeros(C, dtype=np.int64)
    f_min = np.full(C, np.inf)
    f_max = np.full(C, -np.inf)

    for step, index in enumerate(indices, start=1):
        sample = cache.get(index)
        params = sample["params"].astype(np.float64)
        fields = sample["fields"].astype(np.float64)
        mask = sample["mask"][0] > 0.5
        p_sum += params
        p_sq += params ** 2
        if mask.any():
            values = fields[:, mask]  # (C, n_valid)
            f_sum += values.sum(axis=1)
            f_sq += (values ** 2).sum(axis=1)
            f_count += values.shape[1]
            f_min = np.minimum(f_min, values.min(axis=1))
            f_max = np.maximum(f_max, values.max(axis=1))
        if progress and step % 500 == 0:
            progress(f"[normalize] {step}/{len(indices)} cases")

    n = float(len(indices))
    p_mean = p_sum / n
    p_var = np.maximum(p_sq / n - p_mean ** 2, 0.0)
    p_std = np.sqrt(p_var)
    f_mean = f_sum / np.maximum(f_count, 1)
    f_var = np.maximum(f_sq / np.maximum(f_count, 1) - f_mean ** 2, 0.0)
    f_std = np.sqrt(f_var)

    def _guard(std: np.ndarray, mean: np.ndarray) -> np.ndarray:
        out = std.copy()
        bad = ~np.isfinite(out) | (out < eps)
        if bad.any():
            out[bad] = 1.0
        return out

    p_std = _guard(p_std, p_mean)
    f_std = _guard(f_std, f_mean)
    if not np.isfinite(f_min).all():
        f_min = np.where(np.isfinite(f_min), f_min, 0.0)
        f_max = np.where(np.isfinite(f_max), f_max, 0.0)

    return {
        "version": NORMALIZE_VERSION,
        "snapshot_id": cache.snapshot_id,
        "fit_samples": len(indices),
        "fit_case_ids_sha256": _sha256_ids([cache.case_meta(i)[0] for i in indices]),
        "epsilon": eps,
        "params": {
            "columns": cache.params_columns,
            "mean": p_mean.tolist(),
            "std": p_std.tolist(),
        },
        "fields": {
            "names": cache.fields,
            "mean": f_mean.tolist(),
            "std": f_std.tolist(),
            "min": f_min.tolist(),
            "max": f_max.tolist(),
            "count": int(f_count.min()) if C else 0,
        },
    }


def _sha256_ids(ids) -> str:
    import hashlib

    return hashlib.sha256("\n".join(ids).encode()).hexdigest()[:32]


def save_stats(stats: Mapping[str, object], path: str | Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(stats, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path


def load_stats(path: str | Path) -> dict:
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"normalisation statistics not found: {path}")
    with open(path, "r", encoding="utf-8") as handle:
        stats = json.load(handle)
    if stats.get("version") != NORMALIZE_VERSION:
        raise ValueError(f"{path}: unsupported normalisation version "
                         f"{stats.get('version')!r}")
    return stats


class Normalizer:
    """Vectorised parameter/field normalisation with stored train statistics."""

    def __init__(self, stats: Mapping[str, object]):
        self.stats = dict(stats)
        self.param_mean = np.asarray(stats["params"]["mean"], dtype=np.float32)
        self.param_std = np.asarray(stats["params"]["std"], dtype=np.float32)
        self.field_mean = np.asarray(stats["fields"]["mean"], dtype=np.float32)
        self.field_std = np.asarray(stats["fields"]["std"], dtype=np.float32)
        self.fields = list(stats["fields"]["names"])
        self.params_columns = list(stats["params"]["columns"])

    def params(self, array: np.ndarray) -> np.ndarray:
        return ((np.asarray(array, dtype=np.float32) - self.param_mean)
                / self.param_std)

    def normalize_fields(self, array: np.ndarray) -> np.ndarray:
        array = np.asarray(array, dtype=np.float32)
        shape = (1,) * (array.ndim - 3) + (array.shape[-3], 1, 1)
        return ((array - self.field_mean.reshape(shape))
                / self.field_std.reshape(shape))
    def denormalize_fields(self, array: np.ndarray) -> np.ndarray:
        array = np.asarray(array, dtype=np.float32)
        shape = (1,) * (array.ndim - 3) + (array.shape[-3], 1, 1)
        return (array * self.field_std.reshape(shape)
                + self.field_mean.reshape(shape))

    def to_dict(self) -> dict:
        return dict(self.stats)


def field_shape_channels(stats: Mapping[str, object]) -> int:
    return len(stats["fields"]["names"])
