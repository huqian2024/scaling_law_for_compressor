"""Read-only parsing of the CFX ``.dat`` text export.

Contract
--------
* Every file is plain ASCII, whitespace separated, no header, no comment,
  a constant number of columns and a constant number of rows per zone.
* The row order is the CFX export order.  It is **not** a spatial ordering and
  must never be used as a grid index; only the ``(y, z)`` columns locate a row.
* Incomplete files (``*.pending.dat``, ``*.dat.slimtmp``, 0 bytes) are
  interrupted-write leftovers and are ignored, never patched.
* Nothing in this module writes to the dataset directory.

Path layouts
------------
``cfx``   ``<root>/<data_subdir>/<split>/<zone>/<case_id>.dat``
``flat``  ``<root>/<zone>/<filename_template>``  (one split per root; the
          membership comes from an explicit split file)
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Mapping, Sequence, Tuple

import numpy as np


class ParseError(ValueError):
    """Raised when a ``.dat`` file violates the documented format."""


IGNORED_FILENAME_PATTERNS: Tuple[str, ...] = ("*.pending.dat", "*.dat.slimtmp")

LAYOUT_CFX = "cfx"
LAYOUT_FLAT = "flat"


def is_ignored_file(path: str | Path) -> bool:
    name = Path(path).name
    return (
        name.endswith(".pending.dat")
        or name.endswith(".dat.slimtmp")
        or name.endswith(".tmp")
    )


def _read_tokens(path: Path) -> np.ndarray:
    try:
        text = path.read_text(encoding="ascii")
    except UnicodeDecodeError as exc:
        raise ParseError(f"{path}: not ASCII text ({exc})") from exc
    except OSError as exc:
        raise ParseError(f"{path}: cannot read ({exc})") from exc
    tokens = text.split()
    if not tokens:
        raise ParseError(f"{path}: file is empty")
    try:
        values = np.asarray(tokens, dtype=np.float64)
    except ValueError as exc:
        raise ParseError(f"{path}: contains a non-numeric token ({exc})") from exc
    return values


def detect_ncolumns(path: str | Path) -> int:
    """Column count from the first non-empty line of ``path``."""

    path = Path(path)
    with open(path, "r", encoding="ascii") as handle:
        for line in handle:
            parts = line.split()
            if parts:
                return len(parts)
    raise ParseError(f"{path}: file is empty")


def read_dat(path: str | Path, *, expected_rows: int | None = None,
             n_columns: int | None = None, dtype=np.float64,
             allow_nonfinite: bool = False) -> np.ndarray:
    """Read one zone file into an ``(n_rows, n_columns)`` array."""

    path = Path(path)
    if is_ignored_file(path):
        raise ParseError(f"{path}: refused to read an incomplete/temporary file")
    if not path.is_file():
        raise ParseError(f"{path}: file not found")
    if path.stat().st_size == 0:
        raise ParseError(f"{path}: file is 0 bytes")
    if n_columns is None:
        n_columns = detect_ncolumns(path)
    values = _read_tokens(path)
    if values.size % n_columns != 0:
        raise ParseError(
            f"{path}: {values.size} values is not a multiple of {n_columns} "
            f"columns (truncated or mixed-width file?)"
        )
    arr = values.reshape(-1, n_columns)
    if expected_rows is not None and arr.shape[0] != expected_rows:
        raise ParseError(
            f"{path}: {arr.shape[0]} rows, expected {expected_rows} for this "
            f"zone (hard constraint; file may be old-format or truncated)"
        )
    if not allow_nonfinite and not np.all(np.isfinite(arr)):
        bad = int(arr.size - np.isfinite(arr).sum())
        raise ParseError(f"{path}: {bad} non-finite (NaN/Inf) values")
    return arr.astype(dtype, copy=False)


def zone_path(root: str | Path, split: str, zone: str, case_id: str, *,
              layout: str = LAYOUT_CFX, data_subdir: str = "CFX_dat",
              filename_template: str = "{case_id}.dat") -> Path:
    """Resolve the path of one zone file without touching the filesystem."""

    root = Path(root)
    filename = filename_template.format(case_id=case_id)
    if layout == LAYOUT_CFX:
        base = root / data_subdir if data_subdir else root
        return base / split / zone / filename
    if layout == LAYOUT_FLAT:
        return root / zone / filename
    raise ValueError(f"unknown layout '{layout}'")


def case_paths(root: str | Path, split: str, case_id: str,
               zones: Sequence[str], **kwargs) -> Dict[str, Path]:
    return {
        zone: zone_path(root, split, zone, case_id, **kwargs) for zone in zones
    }


def filename_regex(filename_template: str) -> "re.Pattern[str]":
    """Turn ``'blade_sample_{case_id}.dat'`` into a capturing regex."""

    pattern = re.escape(filename_template).replace(
        re.escape("{case_id}"), r"(?P<case_id>[^/]+)"
    )
    return re.compile(rf"^{pattern}$")


def discover_case_ids(root: str | Path, split: str, *,
                      layout: str = LAYOUT_CFX, data_subdir: str = "CFX_dat",
                      reference_zone: str = "domain1",
                      filename_template: str = "{case_id}.dat",
                      case_regex: str | None = None) -> list[str]:
    """List the case ids of one split/reference zone directory."""

    if layout == LAYOUT_CFX:
        base = Path(root) / data_subdir if data_subdir else Path(root)
        zone_dir = base / split / reference_zone
    else:
        zone_dir = Path(root) / reference_zone
    if not zone_dir.is_dir():
        raise ParseError(f"{zone_dir}: zone directory not found")
    name_re = filename_regex(filename_template)
    id_re = re.compile(case_regex) if case_regex else None
    ids: list[str] = []
    for entry in zone_dir.iterdir():
        if not entry.is_file() or is_ignored_file(entry):
            continue
        match = name_re.match(entry.name)
        if not match:
            continue
        case_id = match.group("case_id")
        if id_re is not None and not id_re.match(case_id):
            continue
        ids.append(case_id)
    return sorted(dict.fromkeys(ids), key=natural_key)


def natural_key(value: str):
    """Sort ``G0000012`` and ``12`` numerically, not lexicographically."""

    return [int(part) if part.isdigit() else part
            for part in re.split(r"(\d+)", str(value))]


@dataclass
class CaseCheck:
    case_id: str
    split: str
    ok: bool
    missing: Tuple[str, ...] = ()
    empty: Tuple[str, ...] = ()
    bad_rows: Dict[str, str] = field(default_factory=dict)
    paths: Dict[str, str] = field(default_factory=dict)

    @property
    def status(self) -> str:
        return "ok" if self.ok else "incomplete"

    def to_dict(self) -> dict:
        return {
            "case_id": self.case_id,
            "split": self.split,
            "status": self.status,
            "missing": list(self.missing),
            "empty": list(self.empty),
            "bad_rows": dict(self.bad_rows),
        }


def check_case(root: str | Path, split: str, case_id: str,
               zone_rows: Mapping[str, int | None], *,
               layout: str = LAYOUT_CFX, data_subdir: str = "CFX_dat",
               filename_template: str = "{case_id}.dat",
               verify_rows: bool = False) -> CaseCheck:
    """Check that every zone file exists, is non-empty and (optionally) sized."""

    paths = case_paths(root, split, case_id, list(zone_rows),
                       layout=layout, data_subdir=data_subdir,
                       filename_template=filename_template)
    missing, empty, bad_rows = [], [], {}
    for zone, path in paths.items():
        if not path.is_file():
            missing.append(zone)
            continue
        if path.stat().st_size == 0:
            empty.append(zone)
            continue
        expected = zone_rows.get(zone)
        if verify_rows and expected is not None:
            try:
                arr = read_dat(path, expected_rows=int(expected),
                               allow_nonfinite=True)
            except ParseError as exc:
                bad_rows[zone] = str(exc)
                continue
            if arr.shape[0] != int(expected):
                bad_rows[zone] = f"{arr.shape[0]} rows, expected {expected}"
    ok = not missing and not empty and not bad_rows
    return CaseCheck(
        case_id=case_id,
        split=split,
        ok=ok,
        missing=tuple(missing),
        empty=tuple(empty),
        bad_rows=bad_rows,
        paths={zone: str(path) for zone, path in paths.items()},
    )


def read_case(root: str | Path, split: str, case_id: str,
              zone_rows: Mapping[str, int | None], *,
              n_columns: int | None = None,
              layout: str = LAYOUT_CFX, data_subdir: str = "CFX_dat",
              filename_template: str = "{case_id}.dat",
              dtype=np.float64) -> Dict[str, np.ndarray]:
    """Read all zones of one case; raises ``ParseError`` on any problem."""

    out: Dict[str, np.ndarray] = {}
    for zone, expected in zone_rows.items():
        path = zone_path(root, split, zone, case_id, layout=layout,
                         data_subdir=data_subdir,
                         filename_template=filename_template)
        out[zone] = read_dat(path, expected_rows=expected, n_columns=n_columns,
                             dtype=dtype)
    return out


def scan_case_values(case_data: Mapping[str, np.ndarray]) -> dict:
    """Cheap per-case statistics used by the audit (no writes)."""

    total = 0
    nonfinite = 0
    per_zone = {}
    for zone, arr in case_data.items():
        finite = np.isfinite(arr)
        n_bad = int(arr.size - finite.sum())
        total += int(arr.size)
        nonfinite += n_bad
        per_zone[zone] = {
            "rows": int(arr.shape[0]),
            "columns": int(arr.shape[1]),
            "nonfinite": n_bad,
            "min": np.nanmin(arr, axis=0).tolist() if arr.size else [],
            "max": np.nanmax(arr, axis=0).tolist() if arr.size else [],
        }
    return {"values": total, "nonfinite": nonfinite, "per_zone": per_zone}
