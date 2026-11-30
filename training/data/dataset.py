"""Torch-compatible dataset over a rasterised :class:`GridCache`.

The dataset returns plain NumPy arrays; the collate function converts them to
tensors, so the data layer stays importable without PyTorch (which keeps the
audit/CLI usable on machines without a GPU stack).
"""

from __future__ import annotations

import functools
from typing import Dict, Iterable, List, Sequence

import numpy as np

from ..preprocess.cache import GridCache
from ..preprocess.normalize import Normalizer


class GridDataset:
    """A view of ``indices`` inside ``cache`` with train-fitted normalisation."""

    def __init__(self, cache: GridCache, indices: Sequence[int],
                 normalizer: Normalizer):
        self.cache = cache
        self.indices = [int(i) for i in indices]
        self.normalizer = normalizer

    def __len__(self) -> int:
        return len(self.indices)

    def __getitem__(self, position: int) -> Dict[str, np.ndarray]:
        index = self.indices[position]
        sample = self.cache.get(index)
        params = self.normalizer.params(sample["params"])
        fields = self.normalizer.normalize_fields(sample["fields"])
        mask = sample["mask"]
        fluid = mask[0] > 0.5  # (H, W); avoid introducing an extra axis
        fields = np.where(fluid[None, ...], fields, 0.0)
        return {
            "params": params.astype(np.float32),
            "fields": fields.astype(np.float32),
            "mask": mask.astype(np.float32),
            "index": np.int64(index),
            "case_id": sample["case_id"],
            "split": sample["split"],
        }

    def meta(self, position: int) -> dict:
        sample = self.cache.get(self.indices[position])
        return {k: sample[k] for k in ("index", "case_id", "split")}


def _collate(batch: List[dict], torch) -> dict:
    out = {
        "params": torch.from_numpy(np.stack([item["params"] for item in batch])),
        "fields": torch.from_numpy(np.stack([item["fields"] for item in batch])),
        "mask": torch.from_numpy(np.stack([item["mask"] for item in batch])),
        "index": torch.from_numpy(np.asarray([item["index"] for item in batch])),
        "case_ids": [item["case_id"] for item in batch],
        "splits": [item["split"] for item in batch],
    }
    return out


def _worker_init(worker_id: int, seed: int) -> None:  # pragma: no cover - torch
    import random

    import numpy as _np

    _seed = seed + worker_id
    _np.random.seed(_seed)
    random.seed(_seed)
    try:
        import torch

        torch.manual_seed(_seed)
    except ImportError:
        pass
    # Never reuse HDF5/memmap handles inherited from the parent process.
    from ..preprocess.cache import reset_open_handles

    reset_open_handles(close=False)


def make_loader(cache: GridCache, normalizer: Normalizer,
                indices: Sequence[int], *, batch_size: int,
                num_workers: int = 0, pin_memory: bool = False,
                shuffle: bool = False, seed: int = 0,
                drop_last: bool = False):
    """A DataLoader over an explicit index list (single split evaluation)."""

    import torch
    from torch.utils.data import DataLoader

    dataset = GridDataset(cache, indices, normalizer)
    generator = torch.Generator()
    generator.manual_seed(int(seed))
    return DataLoader(
        dataset,
        batch_size=int(batch_size),
        shuffle=bool(shuffle),
        num_workers=int(num_workers),
        pin_memory=bool(pin_memory),
        drop_last=bool(drop_last),
        collate_fn=functools.partial(_collate, torch=torch),
        worker_init_fn=functools.partial(_worker_init, seed=int(seed)),
        generator=generator,
        persistent_workers=False,
    )


def make_dataloaders(cache: GridCache, normalizer: Normalizer, *,
                     train_indices: Sequence[int],
                     val_indices: Sequence[int] | None = None,
                     test_indices: Sequence[int] | None = None,
                     batch_size: int, num_workers: int = 0,
                     pin_memory: bool = False, seed: int = 0,
                     drop_last: bool = False) -> Dict[str, object]:
    """Create torch DataLoaders for the requested splits.

    Import is local so the rest of the package works on CPU-only, torch-less
    installations (e.g. a quick data audit on the login node).
    """

    loaders: Dict[str, object] = {}
    splits = {
        "train": train_indices,
        "val": val_indices,
        "test": test_indices,
    }
    for split, indices in splits.items():
        if indices is None:
            continue
        loaders[split] = make_loader(
            cache, normalizer, indices, batch_size=batch_size,
            num_workers=num_workers, pin_memory=pin_memory,
            shuffle=(split == "train"), seed=seed,
            drop_last=bool(drop_last and split == "train"))
    return loaders
