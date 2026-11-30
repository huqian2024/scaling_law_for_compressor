"""Versioned, append-only dataset snapshots.

A snapshot freezes *which* complete cases are used for a given N (per split)
and records the parameter ranges, zone counts and schema.  It never modifies
the dataset and never overwrites an existing snapshot file with different
content:

* ``snapshot_id`` is a deterministic content hash, so re-running the same
  selection resolves to the identical snapshot;
* if a snapshot file with the same id exists it is reused read-only.

Selection rule (explicit, never "first CFD that finished"): complete cases
only, sorted by case id (natural order), then the first N are taken.  This is
the prefix-nesting convention of the scaling-law design.
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Mapping, Sequence

import numpy as np

from ..config import Config
from .manifest import Manifest

SNAPSHOT_VERSION = "snapshot_v1"
SELECTION_RULE = (
    "complete_cases_only; sorted_by_case_id_natural; take_first_N_per_split"
)


class SnapshotError(ValueError):
    """Raised for an inconsistent or missing snapshot."""


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _ids_hash(ids: Sequence[str]) -> str:
    return _sha256("\n".join(ids))[:32]


def _json_default(value):
    if isinstance(value, np.generic):
        return value.item()
    if isinstance(value, np.ndarray):
        return value.tolist()
    raise TypeError(f"not JSON serialisable: {type(value)!r}")


def _param_stats(manifest: Manifest, split: str, ids: Sequence[str]) -> dict:
    index = {record.case_id: record for record in manifest.records_for(split)}
    rows = np.stack([index[cid].params for cid in ids]).astype(np.float64) \
        if ids else np.zeros((0, len(manifest.params_columns)))
    if rows.shape[0] == 0:
        return {"min": [], "max": [], "mean": [], "std": []}
    return {
        "min": rows.min(axis=0).tolist(),
        "max": rows.max(axis=0).tolist(),
        "mean": rows.mean(axis=0).tolist(),
        "std": rows.std(axis=0).tolist(),
    }


def select_ids(manifest: Manifest, split: str,
               limit: int | None) -> tuple[list[str], int]:
    """Return ``(selected_complete_ids, excluded_incomplete_count)``."""

    rows = manifest.records_for(split)
    complete = [r.case_id for r in rows if r.status == "ok"]
    excluded = len(rows) - len(complete)
    if limit is not None:
        if int(limit) < 0:
            raise SnapshotError(f"n for split '{split}' must be >= 0")
        complete = complete[: int(limit)]
    return complete, excluded


def build_snapshot(manifest: Manifest, cfg: Config) -> dict:
    """Build (in memory) a snapshot description for the configured N."""

    limits = {
        "train": cfg.get("data.n_train"),
        "val": cfg.get("data.n_val"),
        "test": cfg.get("data.n_test"),
    }
    splits = {}
    total_available = sum(len(manifest.records_for(s)) for s in manifest.splits())
    for split in manifest.splits():
        selected, excluded = select_ids(manifest, split, limits.get(split))
        if not selected:
            raise SnapshotError(
                f"split '{split}' has no complete cases after applying "
                f"data.n_{split}={limits.get(split)}"
            )
        available = len(manifest.records_for(split))
        splits[split] = {
            "available": available,
            "available_ratio": (available / total_available
                                if total_available else 0.0),
            "selected": len(selected),
            "excluded_incomplete": excluded,
            "case_ids": list(selected),
            "case_ids_sha256": _ids_hash(selected),
            "first_case_id": selected[0],
            "last_case_id": selected[-1],
            "params": _param_stats(manifest, split, selected),
        }

    core = {
        "snapshot_version": SNAPSHOT_VERSION,
        "root": str(manifest.root),
        "layout": manifest.layout,
        "data_subdir": manifest.data_subdir,
        "filename_template": manifest.filename_template,
        "schema": manifest.schema.to_dict(),
        "gamma": manifest.gamma,
        "params_columns": list(manifest.params_columns),
        "zones": [zone.to_dict() for zone in manifest.zones],
        "selection_rule": SELECTION_RULE,
        "split_ratio": [float(v) for v in cfg.get("data.split_ratio")],
        "condition_columns": list(cfg.get("data.condition_columns") or []),
        "requested_n": {k: (None if v is None else int(v))
                        for k, v in limits.items()},
        "splits": splits,
        "manifest_provenance": manifest.provenance,
    }
    snapshot_id = "snap_" + _sha256(
        json.dumps(core, sort_keys=True, default=_json_default)
    )[:16]
    snapshot = {
        "snapshot_id": snapshot_id,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        **core,
    }
    return snapshot


def write_snapshot(snapshot: Mapping[str, object],
                   snapshot_dir: str | Path) -> Path:
    """Write a snapshot atomically; reuse an identical existing file."""

    snapshot_dir = Path(snapshot_dir)
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    path = snapshot_dir / f"{snapshot['snapshot_id']}.json"
    if path.is_file():
        existing = json.loads(path.read_text(encoding="utf-8"))
        if existing.get("snapshot_id") != snapshot["snapshot_id"]:
            raise SnapshotError(
                f"{path}: existing snapshot id does not match its file name"
            )
        # Never overwrite an existing snapshot (append-only history).
        return path
    text = json.dumps(snapshot, indent=2, sort_keys=True,
                      default=_json_default) + "\n"
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)
    latest = snapshot_dir / "latest.json"
    pointer = {"snapshot_id": snapshot["snapshot_id"], "path": str(path),
               "note": "pointer only; the snapshot itself is immutable"}
    tmp = latest.with_name(latest.name + ".tmp")
    tmp.write_text(json.dumps(pointer, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, latest)
    return path


def load_snapshot(reference: str | Path,
                  snapshot_dir: str | Path | None = None) -> dict:
    """Load a snapshot by path or by snapshot id (directory lookup)."""

    ref = Path(reference)
    if not ref.is_file():
        if snapshot_dir is None:
            raise SnapshotError(f"snapshot not found: {reference}")
        ref = Path(snapshot_dir) / f"{reference}.json"
    if not ref.is_file():
        raise SnapshotError(f"snapshot not found: {reference}")
    with open(ref, "r", encoding="utf-8") as handle:
        snapshot = json.load(handle)
    if snapshot.get("snapshot_version") != SNAPSHOT_VERSION:
        raise SnapshotError(
            f"{ref}: unsupported snapshot version "
            f"{snapshot.get('snapshot_version')!r}"
        )
    return snapshot


def resolve_snapshot(manifest: Manifest, cfg: Config) -> tuple[dict, Path]:
    """Reuse ``data.snapshot_id`` when given, otherwise build a new snapshot."""

    configured = cfg.get("data.snapshot_id")
    if configured:
        snapshot = load_snapshot(str(configured), cfg.snapshot_dir)
        if Path(snapshot["root"]).resolve() != manifest.root.resolve():
            raise SnapshotError(
                f"snapshot {snapshot['snapshot_id']} was built for root "
                f"{snapshot['root']} but data.root is {manifest.root}"
            )
        path = cfg.snapshot_dir / f"{snapshot['snapshot_id']}.json"
        return snapshot, path
    snapshot = build_snapshot(manifest, cfg)
    path = write_snapshot(snapshot, cfg.snapshot_dir)
    return snapshot, path


def snapshot_case_ids(snapshot: Mapping[str, object], split: str) -> List[str]:
    try:
        return list(snapshot["splits"][split]["case_ids"])
    except KeyError as exc:
        raise SnapshotError(f"snapshot has no split '{split}'") from exc


def snapshot_fingerprint(snapshot: Mapping[str, object]) -> str:
    """Stable short fingerprint used by cache directory names."""

    payload = {
        "snapshot_id": snapshot["snapshot_id"],
        "schema": snapshot["schema"],
        "zones": snapshot["zones"],
        "params_columns": snapshot["params_columns"],
        "requested_n": snapshot["requested_n"],
    }
    return _sha256(json.dumps(payload, sort_keys=True,
                              default=_json_default))[:12]
