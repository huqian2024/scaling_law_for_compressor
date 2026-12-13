"""Sample manifest: case identity, parameters, split membership, paths.

The manifest is the only place that joins the parameter CSV with the on-disk
``.dat`` files.  It never modifies the dataset and never invents a split:

* ``cfx`` layout reads ``<root>/<split>_operating_conditions.csv`` (case ids
  from a column) and requires the per-split directories to exist.
* ``flat`` layout reads one CSV and an explicit split file.  Without a split
  file the build is refused (a random split must never masquerade as the
  official train/validation/test definition).
"""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Sequence, Tuple

import numpy as np

from ..config import Config, ConfigError
from . import parser
from .schema import FileSchema, ZoneSpec, zones_from_config

SPLIT_NAMES: Tuple[str, ...] = ("train", "val", "test")
SPLIT_ALIASES = {
    "train": ("train", "training"),
    "val": ("val", "valid", "validation"),
    "test": ("test", "testing"),
}


class ManifestError(ValueError):
    """Raised when the sample identity or split definition is inconsistent."""


@dataclass
class CaseRecord:
    case_id: str
    split: str
    params: np.ndarray
    status: str = "ok"
    issues: Tuple[str, ...] = ()
    paths: Dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "case_id": self.case_id,
            "split": self.split,
            "status": self.status,
            "issues": list(self.issues),
            "params": [float(v) for v in self.params],
            "paths": dict(self.paths),
        }


class Manifest:
    """Immutable-ish container of per-split :class:`CaseRecord` lists."""

    def __init__(self, *, root: Path, layout: str, data_subdir: str,
                 filename_template: str, zones: Sequence[ZoneSpec],
                 schema: FileSchema, params_columns: Sequence[str],
                 records: Mapping[str, Sequence[CaseRecord]],
                 provenance: Mapping[str, object] | None = None,
                 gamma: float = 1.4):
        self.root = Path(root)
        self.layout = layout
        self.data_subdir = data_subdir
        self.filename_template = filename_template
        self.zones = tuple(zones)
        self.schema = schema
        self.params_columns = tuple(params_columns)
        self.records: Dict[str, List[CaseRecord]] = {
            split: list(items) for split, items in records.items()
        }
        self.provenance = dict(provenance or {})
        self.gamma = float(gamma)

    # -- identity ----------------------------------------------------------
    @property
    def identity_scope(self) -> str:
        """Global sample identity used for leakage checks.

        ``cfx`` layout stores three independent Sobol groups; ``case_id``
        restarts at G0000001 inside every split, so identity is
        ``(split, case_id)``.  ``flat`` layout is one shared pool, so
        ``case_id`` is globally unique and the identity is ``case_id``.
        """

        return "split+case_id" if self.layout == "cfx" else "case_id"

    def identity_key(self, split: str, case_id: str) -> str:
        return f"{split}:{case_id}" if self.layout == "cfx" else case_id

    @property
    def zone_rows(self) -> Dict[str, int | None]:
        return {zone.name: zone.n_points for zone in self.zones}

    def splits(self) -> Tuple[str, ...]:
        return tuple(self.records)

    def records_for(self, split: str) -> List[CaseRecord]:
        if split not in self.records:
            raise KeyError(f"split '{split}' is not part of the manifest")
        return self.records[split]

    def case_ids(self, split: str) -> List[str]:
        return [record.case_id for record in self.records_for(split)]

    def get(self, split: str, case_id: str) -> CaseRecord:
        for record in self.records_for(split):
            if record.case_id == case_id:
                return record
        raise KeyError(f"case '{case_id}' not found in split '{split}'")

    def param_matrix(self, split: str) -> np.ndarray:
        rows = self.records_for(split)
        if not rows:
            return np.zeros((0, len(self.params_columns)), dtype=np.float64)
        return np.stack([record.params for record in rows]).astype(np.float64)

    # -- integrity ---------------------------------------------------------
    def overlaps(self) -> Dict[str, List[str]]:
        seen: Dict[str, list[str]] = {}
        for split, rows in self.records.items():
            for record in rows:
                key = self.identity_key(split, record.case_id)
                seen.setdefault(key, []).append(split)
        return {key: sorted(set(splits)) for key, splits in seen.items()
                if len(set(splits)) > 1}

    def assert_no_cross_split_overlap(self) -> None:
        overlaps = self.overlaps()
        if overlaps:
            sample = dict(list(overlaps.items())[:10])
            raise ManifestError(
                f"the same sample identity ({self.identity_scope}) appears in "
                f"more than one split (data leakage): {sample}"
            )

    def duplicate_ids(self, split: str) -> List[str]:
        ids = self.case_ids(split)
        seen, dup = set(), []
        for cid in ids:
            if cid in seen:
                dup.append(cid)
            seen.add(cid)
        return dup

    def summary(self) -> dict:
        out = {
            "root": str(self.root),
            "layout": self.layout,
            "data_subdir": self.data_subdir,
            "identity_scope": self.identity_scope,
            "filename_template": self.filename_template,
            "schema": self.schema.to_dict(),
            "params_columns": list(self.params_columns),
            "zones": [zone.to_dict() for zone in self.zones],
            "provenance": self.provenance,
            "splits": {},
        }
        for split, rows in self.records.items():
            ok = sum(1 for r in rows if r.status == "ok")
            data = {
                "available": len(rows),
                "status_ok": ok,
                "status_incomplete": len(rows) - ok,
                "case_ids": [r.case_id for r in rows],
            }
            if rows:
                first, last = rows[0].case_id, rows[-1].case_id
                data["first_case_id"] = first
                data["last_case_id"] = last
            out["splits"][split] = data
        return out


@dataclass
class ParamTable:
    columns: Tuple[str, ...]
    rows: np.ndarray
    ids: List[str] | None = None
    source: str = ""

    def __len__(self) -> int:
        return int(self.rows.shape[0])


def load_params_csv(path: str | Path, *, case_id_column: str | None = None,
                    param_columns: Sequence[str] | None = None,
                    encoding: str = "utf-8-sig") -> ParamTable:
    """Read the parameter CSV without pandas (BOM-safe, strict)."""

    path = Path(path)
    if not path.is_file():
        raise ManifestError(f"parameter CSV not found: {path}")
    with open(path, "r", encoding=encoding, newline="") as handle:
        reader = csv.reader(handle)
        try:
            header = next(reader)
        except StopIteration as exc:
            raise ManifestError(f"{path}: empty CSV") from exc
        header = [name.strip() for name in header]
        if not header or any(not name for name in header):
            raise ManifestError(f"{path}: malformed header {header}")
        if len(set(header)) != len(header):
            raise ManifestError(f"{path}: duplicate column names in {header}")

        if case_id_column:
            if case_id_column not in header:
                raise ManifestError(
                    f"{path}: case-id column '{case_id_column}' not found in "
                    f"{header}"
                )
            id_index = header.index(case_id_column)
            if param_columns:
                missing = [c for c in param_columns if c not in header]
                if missing:
                    raise ManifestError(
                        f"{path}: requested parameter columns {missing} not in "
                        f"{header}"
                    )
                columns = tuple(param_columns)
                indices = [header.index(c) for c in columns]
            else:
                columns = tuple(h for h in header if h != case_id_column)
                indices = [i for i, h in enumerate(header) if h != case_id_column]
            ids: List[str] = []
            rows: List[List[float]] = []
            for line_no, raw in enumerate(reader, start=2):
                if not raw or not any(cell.strip() for cell in raw):
                    continue
                if len(raw) != len(header):
                    raise ManifestError(
                        f"{path}:{line_no}: {len(raw)} fields, expected "
                        f"{len(header)}"
                    )
                case_id = raw[id_index].strip()
                if not case_id:
                    raise ManifestError(f"{path}:{line_no}: empty case id")
                try:
                    values = [float(raw[i]) for i in indices]
                except ValueError as exc:
                    raise ManifestError(
                        f"{path}:{line_no}: non-numeric parameter value ({exc})"
                    ) from exc
                ids.append(case_id)
                rows.append(values)
            if len(set(ids)) != len(ids):
                dup = sorted({cid for cid in ids if ids.count(cid) > 1})[:10]
                raise ManifestError(f"{path}: duplicate case ids (e.g. {dup})")
            return ParamTable(columns=columns,
                              rows=np.asarray(rows, dtype=np.float64),
                              ids=ids, source=str(path))

        # Row-order CSV: no case-id column.  Column names are used as parameters.
        if param_columns:
            missing = [c for c in param_columns if c not in header]
            if missing:
                raise ManifestError(
                    f"{path}: requested parameter columns {missing} not in "
                    f"{header}"
                )
            columns = tuple(param_columns)
            indices = [header.index(c) for c in columns]
        else:
            columns = tuple(header)
            indices = list(range(len(header)))
        rows = []
        for line_no, raw in enumerate(reader, start=2):
            if not raw or not any(cell.strip() for cell in raw):
                continue
            if len(raw) != len(header):
                raise ManifestError(
                    f"{path}:{line_no}: {len(raw)} fields, expected {len(header)}"
                )
            try:
                rows.append([float(raw[i]) for i in indices])
            except ValueError as exc:
                raise ManifestError(
                    f"{path}:{line_no}: non-numeric parameter value ({exc})"
                ) from exc
        return ParamTable(columns=columns,
                          rows=np.asarray(rows, dtype=np.float64),
                          ids=None, source=str(path))


def load_split_file(path: str | Path) -> Tuple[Dict[str, List[str]], dict]:
    """Read an explicit split file and normalise split aliases."""

    path = Path(path)
    if not path.is_file():
        raise ManifestError(f"split file not found: {path}")
    with open(path, "r", encoding="utf-8") as handle:
        payload = json.load(handle)
    if not isinstance(payload, dict):
        raise ManifestError(f"{path}: split file must be a JSON object")
    raw_splits = payload.get("splits", payload)
    if not isinstance(raw_splits, dict):
        raise ManifestError(f"{path}: 'splits' must be an object")
    normalised: Dict[str, List[str]] = {}
    reserved = {"provenance", "description", "created_at", "seed", "source",
                "note", "notes", "root", "dataset"}
    for key, value in raw_splits.items():
        canonical = None
        for split, aliases in SPLIT_ALIASES.items():
            if str(key).lower() in aliases:
                canonical = split
                break
        if canonical is None:
            if str(key).lower() in reserved:
                continue
            raise ManifestError(
                f"{path}: unknown split key '{key}' (expected train/val/test)"
            )
        if not isinstance(value, (list, tuple)) or not all(
            isinstance(v, (str, int)) for v in value
        ):
            raise ManifestError(f"{path}: split '{key}' must be a list of case ids")
        normalised[canonical] = [str(v) for v in value]
    if not normalised:
        raise ManifestError(f"{path}: no train/val/test lists found")
    if "train" not in normalised:
        raise ManifestError(f"{path}: split file must define at least 'train'")
    provenance = {k: v for k, v in payload.items() if k != "splits"}
    return normalised, provenance


def _natural_sorted(ids: Iterable[str]) -> List[str]:
    return sorted((str(i) for i in ids), key=parser.natural_key)


def _resolve_param_columns(params_cfg: Mapping[str, object]) -> list[str] | None:
    columns = params_cfg.get("param_columns")
    if columns in (None, "auto", ""):
        return None
    if isinstance(columns, str):
        return [columns]
    return [str(c) for c in columns]


def build_manifest(cfg: Config, *, verify_rows: bool = False) -> Manifest:
    """Build the manifest from the configured dataset without writing anything."""

    root = cfg.data_root
    if not root.is_dir():
        raise ManifestError(
            f"data.root does not exist or is not a directory: {root}. "
            f"Set data.root in the YAML config to the dataset root."
        )
    layout = str(cfg.get("data.layout")).lower()
    data_subdir = str(cfg.get("data.data_subdir") or "")
    filename_template = str(cfg.get("data.case_id.filename_template"))
    case_regex = str(cfg.get("data.case_id.regex") or "") or None
    zones = zones_from_config(cfg.get("data.zones"))
    zone_rows = {zone.name: zone.n_points for zone in zones}
    zone_names = [zone.name for zone in zones]
    params_cfg = cfg.section("data.params")
    param_columns = _resolve_param_columns(params_cfg)

    split_file = cfg.get("data.split_file")
    split_ids: Dict[str, List[str]] | None = None
    provenance: dict = {}
    if split_file:
        split_ids, provenance = load_split_file(cfg.resolve_config_path(split_file))

    params_by_id: Dict[str, np.ndarray] = {}
    params_columns: Tuple[str, ...] | None = None
    ids_by_split: Dict[str, List[str]] = {}
    warnings: List[str] = []

    if layout == "cfx":
        case_col = str(params_cfg.get("case_id_column") or "case_id")
        for split in SPLIT_NAMES:
            csv_path = str(params_cfg.get("csv_template")).format(
                root=str(root), split=split)
            csv_path = cfg.resolve_repo_path(csv_path)
            table = load_params_csv(csv_path, case_id_column=case_col,
                                    param_columns=param_columns,
                                    encoding=str(params_cfg.get("encoding")))
            if params_columns is None:
                params_columns = table.columns
            elif table.columns != params_columns:
                raise ManifestError(
                    f"{csv_path}: parameter columns {table.columns} differ from "
                    f"{params_columns} used for the other splits"
                )
            split_params = dict(zip(table.ids or [], table.rows))
            if split_ids is not None and split in split_ids:
                wanted = split_ids[split]
                missing = [cid for cid in wanted if cid not in split_params]
                if missing:
                    raise ManifestError(
                        f"split file lists {len(missing)} case(s) of split "
                        f"'{split}' that are absent from {csv_path} (e.g. "
                        f"{missing[:5]})"
                    )
                ids = list(wanted)
            else:
                ids = list(table.ids or [])
            ids_by_split[split] = _natural_sorted(ids)
            params_by_id.update(split_params)
            discovered = parser.discover_case_ids(
                root, split, layout=layout, data_subdir=data_subdir,
                reference_zone=zone_names[0], filename_template=filename_template,
                case_regex=case_regex)
            unlisted = sorted(set(discovered) - set(ids), key=parser.natural_key)
            if unlisted:
                warnings.append(
                    f"split '{split}': {len(unlisted)} file(s) on disk are not "
                    f"listed in the parameter CSV (e.g. {unlisted[:5]})"
                )
        split_source = "split_file" if split_ids is not None else "per_split_csv"
    else:  # flat layout: one CSV + an explicit split file
        csv_path = cfg.resolve_repo_path(str(params_cfg.get("csv")))
        table = load_params_csv(
            csv_path,
            case_id_column=str(params_cfg.get("case_id_column") or "") or None,
            param_columns=param_columns,
            encoding=str(params_cfg.get("encoding")))
        params_columns = table.columns
        reference_zone = next(
            (name for name in zone_names if name != "main_blade_skin"), zone_names[0])
        discovered = parser.discover_case_ids(
            root, "all", layout=layout, data_subdir=data_subdir,
            reference_zone=reference_zone, filename_template=filename_template,
            case_regex=case_regex)
        ids_all = _natural_sorted(discovered)
        if table.ids is not None:
            params_by_id = dict(zip(table.ids, table.rows))
        elif bool(params_cfg.get("row_order")):
            if len(table) != len(ids_all):
                raise ManifestError(
                    f"{csv_path}: {len(table)} parameter rows but {len(ids_all)} "
                    f"case files were discovered in '{reference_zone}' "
                    f"(row-order mapping requires exactly one row per case)"
                )
            params_by_id = {cid: row for cid, row in zip(ids_all, table.rows)}
        else:
            raise ManifestError(
                "flat layout without a case-id column requires "
                "data.params.row_order=true"
            )
        if split_ids is None:  # validated earlier, defensive
            raise ManifestError("flat layout requires an explicit split file")
        for split, wanted in split_ids.items():
            missing = [cid for cid in wanted if cid not in params_by_id]
            if missing:
                raise ManifestError(
                    f"split '{split}' lists {len(missing)} case(s) that do not "
                    f"exist in the flat dataset (e.g. {missing[:5]})"
                )
            ids_by_split[split] = _natural_sorted(wanted)
        split_source = "split_file"

    for split, ids in ids_by_split.items():
        dup = sorted({cid for cid in ids if ids.count(cid) > 1})[:10]
        if dup:
            raise ManifestError(f"split '{split}' contains duplicate ids {dup}")

    records: Dict[str, List[CaseRecord]] = {}
    for split, ids in ids_by_split.items():
        rows: List[CaseRecord] = []
        for case_id in ids:
            if case_id not in params_by_id:
                raise ManifestError(
                    f"no parameter row for case '{case_id}' in split '{split}'"
                )
            check = parser.check_case(
                root, split, case_id, zone_rows, layout=layout,
                data_subdir=data_subdir, filename_template=filename_template,
                verify_rows=verify_rows)
            issues = [f"missing:{z}" for z in check.missing]
            issues += [f"empty:{z}" for z in check.empty]
            issues += [f"bad_rows:{z}" for z in check.bad_rows]
            rows.append(CaseRecord(
                case_id=case_id, split=split, params=params_by_id[case_id],
                status=check.status, issues=tuple(issues), paths=check.paths))
        records[split] = rows

    # Schema detection from a real file (never guessed from the extension).
    sample_path = None
    for split_rows in records.values():
        for record in split_rows:
            for zone in zone_names:
                candidate = record.paths.get(zone)
                if candidate and Path(candidate).is_file():
                    sample_path = Path(candidate)
                    break
            if sample_path:
                break
        if sample_path:
            break
    if sample_path is None:
        raise ManifestError(
            "no readable .dat file was found for any configured case; cannot "
            "detect the file schema. Check data.root / layout / file names."
        )
    n_columns_detected = parser.detect_ncolumns(sample_path)
    from .schema import get_schema, with_output_fields  # local avoids cycle
    schema = get_schema(str(cfg.get("data.file_schema")), n_columns_detected)
    if schema.n_columns != n_columns_detected:
        raise ManifestError(
            f"data.file_schema={schema.schema_id} expects {schema.n_columns} "
            f"columns but {sample_path} has {n_columns_detected}"
        )
    schema = with_output_fields(schema, cfg.get("data.output_fields"))

    manifest = Manifest(
        root=root, layout=layout, data_subdir=data_subdir,
        filename_template=filename_template, zones=zones, schema=schema,
        params_columns=params_columns or (), records=records,
        provenance={
            "split_source": split_source,
            "split_file": str(cfg.resolve_config_path(split_file))
            if split_file else None,
            "split_file_metadata": provenance,
            "warnings": warnings,
            "schema_detected_from": str(sample_path),
            "schema_n_columns_detected": n_columns_detected,
        },
        gamma=float(cfg.get("data.gamma")),
    )
    manifest.assert_no_cross_split_overlap()
    return manifest
