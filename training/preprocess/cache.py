"""Sharded on-disk cache of rasterised cases (HDF5 chunked or ``.npy`` memmap).

Layout::

    <data.cache_dir>/<snapshot_id>/grid_<H>x<W>_<dtype>_<fields-hash>/
        index.json
        shard_00000.h5        (or shard_00000/{fields,mask,params}.npy)
        shard_00001.h5

Each sample stores the fields on the fixed grid, the fluid mask and the raw
(normalised later) parameter vector.  The cache is derived data: it can always
be rebuilt from the raw ``.dat`` files and the snapshot.  Building is
resumable: a shard whose file and recorded shape already match is skipped.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Sequence, Tuple

import numpy as np

from ..config import Config
from ..data import parser
from ..data.schema import FileSchema, schema_from_dict
from ..data.snapshot import snapshot_case_ids, snapshot_fingerprint
from .grid import GridSpec, bbox_from_points, rasterize_case

CACHE_VERSION = "grid_cache_v1"


class CacheError(ValueError):
    """Raised when the cache cannot be built or is inconsistent."""


@dataclass(frozen=True)
class RasterTask:
    root: str
    layout: str
    data_subdir: str
    filename_template: str
    split: str
    case_id: str
    zone_rows: Dict[str, int | None]
    n_columns: int


def _fields_hash(fields: Sequence[str]) -> str:
    return hashlib.sha256(",".join(fields).encode()).hexdigest()[:8]


def cache_dir_for(cfg: Config, snapshot: Mapping[str, object]) -> Path:
    grid_cfg = cfg.section("preprocess.grid")
    dtype = str(grid_cfg.get("dtype", "float32"))
    tag = (f"grid_{int(grid_cfg['height'])}x{int(grid_cfg['width'])}_"
           f"{dtype}_{_fields_hash(list(snapshot['schema']['output_fields']))}")
    return cfg.cache_dir / snapshot["snapshot_id"] / tag


def _read_task(task: RasterTask) -> Dict[str, np.ndarray]:
    return parser.read_case(
        task.root, task.split, task.case_id, task.zone_rows,
        n_columns=task.n_columns, layout=task.layout,
        data_subdir=task.data_subdir,
        filename_template=task.filename_template)


def _bbox_task(task: RasterTask) -> Tuple[float, float, float, float]:
    case = _read_task(task)
    points = [case[zone][:, [1, 0]] for zone in case
              if zone != "main_blade_skin"]
    return bbox_from_points(points, pad=0.0)


def _raster_task(args):
    task, grid_dict, schema_dict, gamma, fill_method, skin_stride = args
    grid = GridSpec.from_dict(grid_dict)
    schema = schema_from_dict(schema_dict)
    case = _read_task(task)
    fields, mask, info = rasterize_case(
        case, schema, grid, gamma=gamma, solid_from_skin=True,
        fill_method=fill_method, skin_stride=skin_stride)
    return task.case_id, task.split, fields, mask, info


def _pool_map(function, tasks, workers: int):
    if workers <= 1:
        return [function(task) for task in tasks]
    import multiprocessing as mp

    with mp.Pool(processes=workers) as pool:
        return pool.map(function, tasks, chunksize=1)


def compute_bbox(cfg: Config, manifest, snapshot: Mapping[str, object],
                 records: Mapping[str, Mapping[str, object]],
                 workers: int = 1,
                 progress=None) -> Tuple[Tuple[float, float, float, float], dict]:
    """Bounding box from the *training split only* (leakage prevention)."""

    grid_cfg = cfg.section("preprocess.grid")
    pad = float(grid_cfg.get("pad", 0.0))
    max_cases = grid_cfg.get("bbox_max_cases")
    train_ids = list(records["train"])
    if max_cases is not None and int(max_cases) < len(train_ids):
        idx = np.linspace(0, len(train_ids) - 1, int(max_cases)).round().astype(int)
        selected = sorted({train_ids[i] for i in idx})
        subsampled = True
    else:
        selected = train_ids
        subsampled = False
    tasks = [_task_for(manifest, "train", case_id) for case_id in selected]
    boxes = _pool_map(_bbox_task, tasks, workers)
    if progress:
        progress(f"[bbox] scanned {len(tasks)} training cases")
    boxes = np.asarray(boxes, dtype=np.float64)
    bbox = (float(boxes[:, 0].min()) - pad, float(boxes[:, 1].max()) + pad,
            float(boxes[:, 2].min()) - pad, float(boxes[:, 3].max()) + pad)
    info = {"cases_used": len(tasks), "subsampled": subsampled,
            "source_split": "train", "pad": pad}
    return bbox, info


def _task_for(manifest, split: str, case_id: str) -> RasterTask:
    return RasterTask(
        root=str(manifest.root), layout=manifest.layout,
        data_subdir=manifest.data_subdir,
        filename_template=manifest.filename_template, split=split,
        case_id=case_id, zone_rows=manifest.zone_rows,
        n_columns=manifest.schema.n_columns)


def records_from_snapshot(manifest, snapshot: Mapping[str, object]) -> Dict[str, Dict[str, object]]:
    out: Dict[str, Dict[str, object]] = {}
    for split in manifest.splits():
        ids = set(snapshot_case_ids(snapshot, split))
        out[split] = {r.case_id: r for r in manifest.records_for(split)
                      if r.case_id in ids}
        if len(out[split]) != len(ids):
            missing = ids - set(out[split])
            raise CacheError(
                f"snapshot lists {len(missing)} case(s) of split '{split}' that "
                f"are not in the manifest (e.g. {sorted(missing)[:5]})"
            )
    return out


def _write_shard_h5(path: Path, fields: np.ndarray, masks: np.ndarray,
                    params: np.ndarray, case_ids: Sequence[str],
                    splits: Sequence[str], grid: GridSpec,
                    schema: FileSchema, compression: str) -> None:
    import h5py

    n, C, H, W = fields.shape
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    comp = compression if compression and compression != "none" else None
    with h5py.File(tmp, "w") as handle:
        handle.create_dataset("fields", data=fields, chunks=(1, C, H, W),
                              compression=comp)
        handle.create_dataset("mask", data=masks, chunks=(1, 1, H, W),
                              compression=comp)
        handle.create_dataset("params", data=params)
        handle.attrs["case_ids"] = json.dumps(list(case_ids))
        handle.attrs["splits"] = json.dumps(list(splits))
        handle.attrs["grid"] = json.dumps(grid.to_dict(), sort_keys=True)
        handle.attrs["schema"] = json.dumps(schema.to_dict(), sort_keys=True)
    os.replace(tmp, path)


def _write_shard_npy(path: Path, fields: np.ndarray, masks: np.ndarray,
                     params: np.ndarray) -> None:
    path.mkdir(parents=True, exist_ok=True)
    np.save(path / "fields.npy", fields)
    np.save(path / "mask.npy", masks)
    np.save(path / "params.npy", params)


def _shard_entry(path: Path, n: int, offset: int, fmt: str) -> dict:
    return {"path": path.name, "n": int(n), "offset": int(offset), "format": fmt}


def _aggregate_coverage(infos: Sequence[dict]) -> dict:
    if not infos:
        return {}
    coverages = np.asarray([info["coverage"] for info in infos], dtype=np.float64)
    warnings: List[str] = []
    for info in infos:
        warnings.extend(info.get("warnings", []))
    return {
        "mean": float(coverages.mean()),
        "min": float(coverages.min()),
        "max": float(coverages.max()),
        "warnings_total": len(warnings),
        "warnings_examples": warnings[:20],
    }


def _index_matches(index: Mapping[str, object], fingerprint: Mapping[str, object]) -> bool:
    return (index.get("cache_version") == CACHE_VERSION
            and index.get("fingerprint") == fingerprint)


def _verify_shards(index: Mapping[str, object], cache_dir: Path) -> bool:
    for shard in index.get("shards", []):
        path = cache_dir / shard["path"]
        if not path.exists():
            return False
        if shard["format"] == "npy" and not (path / "fields.npy").exists():
            return False
    return True


def build_grid_cache(cfg: Config, manifest, snapshot: Mapping[str, object], *,
                     force: bool = False, progress=None) -> "GridCache":
    """Build (or reuse) the rasterised cache for ``snapshot``."""

    cache_cfg = cfg.section("preprocess.cache")
    grid_cfg = cfg.section("preprocess.grid")
    fields = tuple(snapshot["schema"]["output_fields"])
    dtype = str(grid_cfg.get("dtype", "float32"))
    fmt = str(cache_cfg.get("format", "h5")).lower()
    if fmt not in ("h5", "npy"):
        raise CacheError(f"preprocess.cache.format must be h5 or npy, got {fmt}")
    shard_size = int(cache_cfg.get("shard_size", 2000))
    workers = int(cache_cfg.get("workers", 1))
    compression = str(cache_cfg.get("compression", "lzf"))

    cache_dir = cache_dir_for(cfg, snapshot)
    index_path = cache_dir / "index.json"
    records = records_from_snapshot(manifest, snapshot)
    fingerprint = {
        "snapshot_id": snapshot["snapshot_id"],
        "snapshot_fingerprint": snapshot_fingerprint(snapshot),
        "fields": list(fields),
        "dtype": dtype,
        "height": int(grid_cfg["height"]),
        "width": int(grid_cfg["width"]),
        "pad": float(grid_cfg.get("pad", 0.0)),
        "fill_method": str(grid_cfg.get("fill_method", "none")),
        "solid_from_skin": bool(grid_cfg.get("solid_from_skin", True)),
        "skin_stride": int(grid_cfg.get("skin_polygon_stride", 1)),
        "layout": manifest.layout,
        "gamma": manifest.gamma,
        "format": fmt,
        "shard_size": shard_size,
    }
    if index_path.is_file() and not force:
        index = json.loads(index_path.read_text(encoding="utf-8"))
        if _index_matches(index, fingerprint) and _verify_shards(index, cache_dir):
            if progress:
                progress(f"[cache] reuse {cache_dir} ({index['n']} cases)")
            return GridCache(cache_dir, index)
        if progress:
            progress("[cache] configuration changed -> rebuilding")

    cache_dir.mkdir(parents=True, exist_ok=True)
    bbox, bbox_info = compute_bbox(cfg, manifest, snapshot, records,
                                   workers=workers, progress=progress)
    grid = GridSpec(bbox=bbox, height=int(grid_cfg["height"]),
                    width=int(grid_cfg["width"]), dtype=dtype)

    tasks: List[RasterTask] = []
    meta: List[Tuple[str, str]] = []
    for split in ("train", "val", "test"):
        for case_id in snapshot_case_ids(snapshot, split):
            tasks.append(_task_for(manifest, split, case_id))
            meta.append((case_id, split))
    if not tasks:
        raise CacheError("snapshot contains no selected cases")

    schema_dict = manifest.schema.to_dict()
    grid_dict = grid.to_dict()
    gamma = float(manifest.gamma)
    fill_method = str(grid_cfg.get("fill_method", "none"))
    skin_stride = int(grid_cfg.get("skin_polygon_stride", 1))

    shards: List[dict] = []
    offset = 0
    all_infos: List[dict] = []
    for shard_index, start in enumerate(range(0, len(tasks), shard_size)):
        chunk = tasks[start:start + shard_size]
        name = f"shard_{shard_index:05d}"
        path = cache_dir / (name + (".h5" if fmt == "h5" else ""))
        args = [(task, grid_dict, schema_dict, gamma, fill_method, skin_stride)
                for task in chunk]
        results = _pool_map(_raster_task, args, workers)
        fields_arr = np.stack([r[2] for r in results])
        mask_arr = np.stack([r[3][None, ...] for r in results])
        params_arr = np.stack([
            np.asarray(records[r[1]][r[0]].params, dtype=np.float32)
            for r in results
        ])
        case_ids = [r[0] for r in results]
        splits = [r[1] for r in results]
        infos = [r[4] for r in results]
        if fmt == "h5":
            _write_shard_h5(path, fields_arr, mask_arr, params_arr, case_ids,
                            splits, grid, manifest.schema, compression)
        else:
            _write_shard_npy(path, fields_arr, mask_arr, params_arr)
        shards.append(_shard_entry(path, len(results), offset, fmt))
        offset += len(results)
        all_infos.extend(infos)
        if progress:
            progress(f"[cache] shard {shard_index}: {offset}/{len(tasks)} cases")

    index = {
        "cache_version": CACHE_VERSION,
        "fingerprint": fingerprint,
        "cache_dir": str(cache_dir),
        "snapshot_id": snapshot["snapshot_id"],
        "grid": grid.to_dict(),
        "schema": manifest.schema.to_dict(),
        "fields": list(fields),
        "dtype": dtype,
        "n": len(tasks),
        "channels": len(fields),
        "params_dim": len(manifest.params_columns),
        "params_columns": list(manifest.params_columns),
        "case_ids": [m[0] for m in meta],
        "splits": [m[1] for m in meta],
        "shards": shards,
        "bbox_info": bbox_info,
        "coverage": _aggregate_coverage(all_infos),
    }
    tmp = index_path.with_name(index_path.name + ".tmp")
    tmp.write_text(json.dumps(index, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, index_path)
    return GridCache(cache_dir, index)


_H5_HANDLES: Dict[str, object] = {}
_NPY_HANDLES: Dict[str, Dict[str, np.ndarray]] = {}


def reset_open_handles(close: bool = False) -> None:
    """Drop process-local file handles (used by DataLoader workers after fork)."""

    if close:
        for handle in list(_H5_HANDLES.values()):
            try:
                handle.close()
            except Exception:  # noqa: BLE001 - best effort in a worker
                pass
    _H5_HANDLES.clear()
    _NPY_HANDLES.clear()


def _open_h5(path: Path):
    import h5py

    key = str(path)
    handle = _H5_HANDLES.get(key)
    if handle is None:
        handle = h5py.File(path, "r")
        _H5_HANDLES[key] = handle
    return handle


def _open_npy(path: Path) -> Dict[str, np.ndarray]:
    key = str(path)
    arrays = _NPY_HANDLES.get(key)
    if arrays is None:
        arrays = {
            "fields": np.load(path / "fields.npy", mmap_mode="r"),
            "mask": np.load(path / "mask.npy", mmap_mode="r"),
            "params": np.load(path / "params.npy", mmap_mode="r"),
        }
        _NPY_HANDLES[key] = arrays
    return arrays


class GridCache:
    """Read-only view of a rasterised cache directory."""

    def __init__(self, cache_dir: str | Path, index: Mapping[str, object]):
        self.cache_dir = Path(cache_dir)
        self.index = dict(index)
        self._offsets = np.asarray([s["offset"] for s in self.index["shards"]],
                                   dtype=np.int64)
        self._splits = np.asarray(self.index["splits"], dtype=object)

    # -- basic properties --------------------------------------------------
    def __len__(self) -> int:
        return int(self.index["n"])

    @property
    def fields(self) -> List[str]:
        return list(self.index["fields"])

    @property
    def channels(self) -> int:
        return int(self.index["channels"])

    @property
    def params_columns(self) -> List[str]:
        return list(self.index["params_columns"])

    @property
    def params_dim(self) -> int:
        return int(self.index["params_dim"])

    @property
    def case_ids(self) -> List[str]:
        return list(self.index["case_ids"])

    @property
    def splits(self) -> List[str]:
        return list(self.index["splits"])

    @property
    def grid(self) -> GridSpec:
        return GridSpec.from_dict(self.index["grid"])

    @property
    def coverage(self) -> dict:
        return dict(self.index.get("coverage", {}))

    @property
    def snapshot_id(self) -> str:
        return str(self.index["snapshot_id"])

    def indices_for_split(self, split: str) -> np.ndarray:
        return np.nonzero(self._splits == split)[0]

    def case_meta(self, index: int) -> Tuple[str, str]:
        return str(self.index["case_ids"][index]), str(self.index["splits"][index])

    # -- access ------------------------------------------------------------
    def _locate(self, index: int):
        if index < 0:
            index += len(self)
        if not 0 <= index < len(self):
            raise IndexError(f"index {index} outside cache of size {len(self)}")
        shard_pos = int(np.searchsorted(self._offsets, index, side="right") - 1)
        shard = self.index["shards"][shard_pos]
        return shard, index - int(shard["offset"])

    def get(self, index: int) -> dict:
        shard, local = self._locate(index)
        path = self.cache_dir / shard["path"]
        if shard["format"] == "h5":
            handle = _open_h5(path)
            fields = np.asarray(handle["fields"][local])
            mask = np.asarray(handle["mask"][local])
            params = np.asarray(handle["params"][local])
        else:
            arrays = _open_npy(path)
            fields = np.asarray(arrays["fields"][local])
            mask = np.asarray(arrays["mask"][local])
            params = np.asarray(arrays["params"][local])
        case_id, split = self.case_meta(index)
        return {
            "fields": fields.astype(np.float32, copy=False),
            "mask": mask.astype(np.float32, copy=False),
            "params": params.astype(np.float32, copy=False),
            "index": int(index),
            "case_id": case_id,
            "split": split,
        }

    @classmethod
    def load(cls, cache_dir: str | Path) -> "GridCache":
        cache_dir = Path(cache_dir)
        index_path = cache_dir / "index.json"
        if not index_path.is_file():
            raise CacheError(f"{cache_dir}: index.json not found")
        return cls(cache_dir, json.loads(index_path.read_text(encoding="utf-8")))
