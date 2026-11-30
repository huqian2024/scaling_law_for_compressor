"""PCA basis fitted on the training split only (PCA + MLP route).

The trainable parameter count ``P`` of the scaling law excludes this basis:
``P`` counts the MLP only.  The PCA dimension ``K`` is recorded separately.

``whiten`` follows scikit-learn semantics: ``transform`` divides the principal
coordinates by ``sqrt(explained_variance_)``; the stored ``whiten_scale`` makes
the Torch projector agree with scikit-learn exactly.

Non-fluid cells are set to ``0`` in normalised space (i.e. the training mean of
the field) *only* to build the linear basis.  They are excluded from every loss
and metric; nothing here imputes or fabricates missing physics.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Sequence

import numpy as np

from .cache import GridCache
from .normalize import Normalizer

PCA_VERSION = "pca_v1"
DEFAULT_MAX_FIT_BYTES = 16 * 2**30  # refuse an accidental 100 GB allocation


class PCAError(ValueError):
    """Raised when PCA cannot be fitted safely."""


def _ids_hash(ids) -> str:
    return hashlib.sha256("\n".join(ids).encode()).hexdigest()[:32]


def _fit_indices(n_total: int, max_fit_samples: int | None) -> np.ndarray:
    if max_fit_samples is None or int(max_fit_samples) >= n_total:
        return np.arange(n_total)
    if int(max_fit_samples) < 2:
        raise PCAError("preprocess.pca.max_fit_samples must be >= 2")
    idx = np.linspace(0, n_total - 1, int(max_fit_samples)).round().astype(np.int64)
    return np.unique(idx)


def _flatten(normalizer: Normalizer, sample: Mapping[str, np.ndarray]) -> np.ndarray:
    fields = normalizer.normalize_fields(sample["fields"])
    mask = sample["mask"][0] > 0.5
    fields = np.where(mask[None, ...], fields, 0.0)
    return fields.ravel().astype(np.float32)


def fit_pca(cache: GridCache, train_indices: Sequence[int],
            normalizer: Normalizer, *, n_components: int,
            variance_threshold: float | None = None,
            max_fit_samples: int | None = None,
            svd_solver: str = "randomized", random_state: int | None = 0,
            whiten: bool = False,
            max_fit_bytes: int = DEFAULT_MAX_FIT_BYTES,
            progress=None) -> dict:
    """Fit the basis on a deterministic subset of the training split."""

    from sklearn.decomposition import PCA  # local: keeps import cost low

    train_indices = [int(i) for i in train_indices]
    if not train_indices:
        raise PCAError("cannot fit PCA on 0 training samples")
    picks = _fit_indices(len(train_indices), max_fit_samples)
    chosen = [train_indices[i] for i in picks]
    channels = cache.channels
    height, width = cache.grid.shape
    dimension = channels * height * width
    n_fit = len(chosen)
    estimated = n_fit * dimension * 4
    if estimated > max_fit_bytes:
        raise PCAError(
            f"PCA fit matrix would be {estimated / 2**30:.1f} GiB "
            f"({n_fit} samples x {dimension} values, float32). Reduce "
            f"preprocess.pca.max_fit_samples or the grid resolution."
        )
    matrix = np.empty((n_fit, dimension), dtype=np.float32)
    for row, index in enumerate(chosen):
        matrix[row] = _flatten(normalizer, cache.get(index))
        if progress and (row + 1) % 200 == 0:
            progress(f"[pca] loaded {row + 1}/{n_fit} fit samples")

    n_components = min(int(n_components), n_fit, dimension)
    if n_components < 1:
        raise PCAError("n_components must be >= 1")
    pca = PCA(n_components=n_components, svd_solver=svd_solver,
              random_state=random_state, whiten=False)
    pca.fit(matrix)
    if variance_threshold is not None:
        cumulative = np.cumsum(pca.explained_variance_ratio_)
        needed = int(np.searchsorted(cumulative, float(variance_threshold)) + 1)
        if 1 <= needed < n_components:
            n_components = needed
            pca = PCA(n_components=n_components, svd_solver=svd_solver,
                      random_state=random_state, whiten=False)
            pca.fit(matrix)

    if n_components <= 0 or pca.components_ is None:
        raise PCAError("PCA produced no components")

    whiten_scale = (np.sqrt(pca.explained_variance_).astype(np.float32)
                    if whiten else np.ones(n_components, dtype=np.float32))
    meta = {
        "version": PCA_VERSION,
        "snapshot_id": cache.snapshot_id,
        "fields": cache.fields,
        "channels": channels,
        "height": height,
        "width": width,
        "dimension": dimension,
        "n_components": int(n_components),
        "fit_samples": n_fit,
        "train_cases": len(train_indices),
        "fit_case_ids_sha256": _ids_hash([cache.case_meta(i)[0] for i in chosen]),
        "variance_threshold": variance_threshold,
        "svd_solver": svd_solver,
        "whiten": bool(whiten),
        "cumulative_variance": float(np.cumsum(
            pca.explained_variance_ratio_)[-1]),
        "normalize_version": normalizer.stats.get("version"),
    }
    return {
        "components": pca.components_.astype(np.float32),
        "mean": pca.mean_.astype(np.float32),
        "explained_variance": pca.explained_variance_.astype(np.float32),
        "whiten_scale": whiten_scale,
        "explained_variance_ratio": pca.explained_variance_ratio_.astype(np.float32),
        "meta": meta,
    }


def save_pca(model: Mapping[str, object], path: str | Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as handle:
        np.savez_compressed(
            handle,
            components=np.asarray(model["components"], dtype=np.float32),
            mean=np.asarray(model["mean"], dtype=np.float32),
            whiten_scale=np.asarray(model["whiten_scale"], dtype=np.float32),
            explained_variance=np.asarray(model["explained_variance"],
                                          dtype=np.float32),
            explained_variance_ratio=np.asarray(
                model["explained_variance_ratio"], dtype=np.float32),
            meta=np.asarray(json.dumps(model["meta"], sort_keys=True)),
        )
    os.replace(tmp, path)
    return path


@dataclass
class PCAModel:
    components: np.ndarray
    mean: np.ndarray
    whiten_scale: np.ndarray
    explained_variance: np.ndarray
    explained_variance_ratio: np.ndarray
    meta: dict

    @property
    def n_components(self) -> int:
        return int(self.components.shape[0])

    @property
    def dimension(self) -> int:
        return int(self.components.shape[1])

    @property
    def channels(self) -> int:
        return int(self.meta["channels"])

    @property
    def height(self) -> int:
        return int(self.meta["height"])

    @property
    def width(self) -> int:
        return int(self.meta["width"])

    @property
    def fields(self):
        return list(self.meta["fields"])

    def transform(self, flat: np.ndarray) -> np.ndarray:
        flat = np.asarray(flat, dtype=np.float32)
        coeff = (flat - self.mean) @ self.components.T
        return coeff / self.whiten_scale

    def inverse(self, coeff: np.ndarray) -> np.ndarray:
        coeff = np.asarray(coeff, dtype=np.float32)
        return (coeff * self.whiten_scale) @ self.components + self.mean


def load_pca(path: str | Path) -> PCAModel:
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"PCA artifact not found: {path}")
    with np.load(path, allow_pickle=False) as data:
        meta = json.loads(str(data["meta"]))
        model = PCAModel(
            components=data["components"],
            mean=data["mean"],
            whiten_scale=data["whiten_scale"],
            explained_variance=data["explained_variance"],
            explained_variance_ratio=data["explained_variance_ratio"],
            meta=meta,
        )
    if model.meta.get("version") != PCA_VERSION:
        raise PCAError(f"{path}: unsupported PCA version "
                       f"{model.meta.get('version')!r}")
    return model


def is_compatible(model: PCAModel, cache: GridCache,
                  stats: Mapping[str, object]) -> bool:
    meta = model.meta
    return (
        meta.get("snapshot_id") == cache.snapshot_id
        and list(meta.get("fields", [])) == cache.fields
        and int(meta.get("channels", -1)) == cache.channels
        and int(meta.get("height", -1)) == cache.grid.height
        and int(meta.get("width", -1)) == cache.grid.width
        and meta.get("normalize_version") == stats.get("version")
        and list(meta.get("fields", [])) == list(stats["fields"]["names"])
    )


def ensure_compatible(model: PCAModel, cache: GridCache,
                      stats: Mapping[str, object]) -> None:
    if not is_compatible(model, cache, stats):
        raise PCAError(
            "PCA artifact does not match the current cache/normalisation "
            "(snapshot, fields, grid or normalisation version changed); "
            "refit it with `python -m training.cli prepare --force-pca`."
        )
