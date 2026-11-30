#!/usr/bin/env python
"""assign_operating_conditions.py — 2-D inlet conditions for 195k GeomTurbo.

SAFETY CONTRACT
---------------
Nothing is written without an explicit ``--execute``.  ``--plan`` is read-only,
``--verify`` re-validates the three existing CSVs read-only.

READ ONLY  production_geomturbo/<split>/manifest.csv  (and the .geomTurbo files)
WRITE      dataset/operating_conditions/<split>_operating_conditions.csv

This module never regenerates geometry, never rewrites a manifest, never touches
``.gitignore`` and never deletes an existing file.  If a target CSV already
exists it is reported as a CONFLICT and the run aborts before writing anything;
``--overwrite`` replaces it deliberately (the replacement is printed first).

Provenance (no re-sampling of geometry, ever)
---------------------------------------------
Every output row is one existing row of ``production_geomturbo/<split>/
manifest.csv``: the ``case_id`` and the 11 geometry parameters are copied
verbatim, and only the two operating conditions are new.  Validation re-reads
the manifest, resolves ``case_id -> manifest.path`` and checks the
``.geomTurbo`` file again (it must exist and, with ``--hash-samples``, must
still match its recorded sha256).  Nothing here generates, perturbs or
re-samples a geometry; only the 2-D condition pair is sampled.

What it does
------------
::

    production_geomturbo/<split>/manifest.csv        (11-D geometry, unchanged)
      -> 20 % fixed conditions A1..A9   (balanced, random pairing)
      -> 80 % unique 2-D scrambled Sobol conditions
              Incidence in [-6, 6], Mach in [0.2, 0.8]
      -> dataset/operating_conditions/<split>_operating_conditions.csv
         minimal schema (14 columns):
             case_id,
             Xthick, Tmax, Metal2, Solidity, Metal1, T1, T2, Xmean, K_m,
             Ks1, Ks2,
             Incidence, Mach

  The .geomTurbo path, the condition type and the condition id are NOT stored:
  they are derived from ``case_id`` (-> manifest row) and from the frozen seeds,
  which is exactly how ``--verify`` re-checks the tables.

Why conditions live in a separate table
---------------------------------------
``Incidence`` / ``Mach`` are operating conditions and MUST NOT enter the frozen
geometry mathematics (``code/geometry_parametric_exploratory_v1.py``,
``code/geometry_legacy_v1.py``, ``config/geometry_ranges_frozen_a.yaml``).
The geometry is therefore reused as-is; one geometry can carry several
conditions.  The pairing is recorded here, not in the manifest.

Sampling policy (frozen)
------------------------
::

    fixed     = 20 % of each split, 9 canonical conditions A1..A9
                counts balanced with max-min <= 1
                pairing = uniform random permutation of the geometry rows
    sobol     = 80 % of each split, unique 2-D combinations
                method   = scipy.stats.qmc.Sobol(d=2, scramble=True)
                block    = random_base2(m), m = ceil(log2(n_sobol))
                used     = first n_sobol ACCEPTED points of that block
                           (a point is rejected if it is a duplicate or equal to
                            one of the nine fixed conditions)
                scaling  = Incidence in [-6.0, 6.0], Mach in [0.2, 0.8]
                pairing  = independent random permutation of rows and points

    seeds are DISJOINT from the geometry seeds (train 101 / val 202 / test 303)
    and each split has its own Sobol seed and its own pairing seed.

Identity
--------
``case_id`` (G0000001 ...) restarts inside every group, so the global sample
identity remains ``(split, case_id)`` - the same convention as
``production_geomturbo/<split>/group_info.json``.  The table stores ``case_id``
only; the ``.geomTurbo`` location is resolved as
``production_geomturbo/<split>/<manifest.path>`` through the case_id join, so
the file name already carries the ``split`` and no path column is needed.

Exit codes
----------
    0   OK (files written / verified, all checks passed)
    2   CLI / consistency / overwrite-conflict failure (nothing written)
    4   validation failure or unexpected operational failure
    130 interrupted by the user

Explicit non-goals
------------------
    no geometry generation or modification
    no change of the 11-D geometry parameters or of the split sizes
    no CFD case construction, no mesh, no NUMECA / CFX invocation
"""

from __future__ import annotations

import argparse
import csv
import io
import math
import os
import shutil
import sys
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
from scipy.stats import qmc

REPO_ROOT = Path(__file__).resolve().parent.parent
CODE_DIR = Path(__file__).resolve().parent
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

import generate_geomturbo_production as prod  # noqa: E402

# ---------------------------------------------------------------------------
# Frozen constants
# ---------------------------------------------------------------------------
GEOMTURBO_DIRNAME = "production_geomturbo"
DEFAULT_GEOMTURBO_ROOT = REPO_ROOT / GEOMTURBO_DIRNAME
DEFAULT_OUTPUT_DIR = REPO_ROOT / "dataset" / "operating_conditions"
MANIFEST_NAME = "manifest.csv"

INCIDENCE_COLUMN = "Incidence"
MACH_COLUMN = "Mach"

# Full manifest schema (read-only input, never rewritten).
BASE_COLUMNS: Tuple[str, ...] = tuple(prod.MANIFEST_COLUMNS)
# The 11 geometry parameters carried into the condition tables.
GEOMETRY_COLUMNS: Tuple[str, ...] = tuple(prod.EXPECTED_PARAMS)

# Minimal output schema (14 columns): case id + 11 geometry parameters + the two
# operating conditions.  Dropped on purpose:
#   status / error            constant ("OK" / empty) for the whole pool
#   SS1 / SS2                 constant geometry parameters (3.2 / 0.8)
#   sobol_index               fully implied by case_id (G0000001 -> index 1)
#   batch / path / geom_path  implied by case_id -> manifest.path
#   split                     implied by the file name
#   sha256 / size_bytes       file metadata, still available in the manifest
#   condition_type            implied by the value pair (A1..A9 vs Sobol)
#   condition_id              implied by the value pair / the frozen seeds
# The condition labels are therefore reproduced by recomputing the assignment
# from the frozen seeds when a table is validated (`--verify`), never by
# guessing from the row order.
OUTPUT_COLUMNS: Tuple[str, ...] = (
    ("case_id",)
    + GEOMETRY_COLUMNS
    + (INCIDENCE_COLUMN, MACH_COLUMN)
)

INCIDENCE_RANGE: Tuple[float, float] = (-6.0, 6.0)
MACH_RANGE: Tuple[float, float] = (0.2, 0.8)

CONDITION_TYPE_SOBOL = "sobol"
CONDITION_TYPE_FIXED = "fixed"

FIXED_CONDITIONS: Tuple[Tuple[str, float, float], ...] = (
    ("A1", -4.0, 0.3),
    ("A2", 0.0, 0.3),
    ("A3", 4.0, 0.3),
    ("A4", -4.0, 0.5),
    ("A5", 0.0, 0.5),
    ("A6", 4.0, 0.5),
    ("A7", -4.0, 0.7),
    ("A8", 0.0, 0.7),
    ("A9", 4.0, 0.7),
)
FIXED_PAIRS: Dict[str, Tuple[float, float]] = {
    cid: (inc, mach) for cid, inc, mach in FIXED_CONDITIONS
}

SOBOL_CONDITION_PREFIX = "S"
SOBOL_CONDITION_WIDTH = 7

# Anti-ordering diagnostic: a random pairing gives |r| ~ 1/sqrt(n) (~0.003 at
# n = 120000), so the accepted limit is max(MAX_INDEX_CORRELATION, 5/sqrt(n)).
MAX_INDEX_CORRELATION = 0.02
EXIT_OK = 0
EXIT_CLI = 2
EXIT_ERROR = 4
EXIT_INTERRUPTED = 130


class ConditionError(Exception):
    """CLI / manifest-consistency / overwrite-conflict failure -> exit code 2."""


class ValidationError(Exception):
    """Post-write (or --verify) validation failure -> exit code 4."""


# ---------------------------------------------------------------------------
# Plan
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class SplitPlan:
    """Frozen per-split condition budget.

    ``fixed`` is exactly 20 % of ``total``; the remaining 80 % receive unique
    Sobol conditions.  ``sobol_seed`` drives the 2-D Sobol engine and
    ``pair_seed`` drives the geometry<->condition permutation.  Both are
    disjoint from the geometry seeds recorded in group_info.json
    (train 101 / val 202 / test 303).
    """

    split: str
    total: int
    fixed: int
    sobol_seed: int
    pair_seed: int

    @property
    def sobol(self) -> int:
        return self.total - self.fixed

    @property
    def out_name(self) -> str:
        return f"{self.split}_operating_conditions.csv"

    def __post_init__(self) -> None:
        if self.total < 1:
            raise ConditionError(f"{self.split}: total must be >= 1")
        if self.total % 5 != 0 or self.fixed != self.total // 5:
            raise ConditionError(
                f"{self.split}: fixed must be exactly 20 % of total "
                f"(total={self.total}, fixed={self.fixed})")
        if self.fixed < len(FIXED_CONDITIONS):
            raise ConditionError(
                f"{self.split}: {self.fixed} fixed rows cannot cover "
                f"{len(FIXED_CONDITIONS)} fixed conditions")
        if self.sobol < 1:
            raise ConditionError(f"{self.split}: sobol count must be >= 1")


# Frozen production plan: 80 % independent Sobol / 20 % fixed per split.
SPLIT_PLANS: Tuple[SplitPlan, ...] = (
    SplitPlan("train", 150000, 30000, sobol_seed=7001, pair_seed=7101),
    SplitPlan("val", 15000, 3000, sobol_seed=7002, pair_seed=7102),
    SplitPlan("test", 30000, 6000, sobol_seed=7003, pair_seed=7103),
)


@dataclass(frozen=True)
class Assignment:
    """Operating condition assigned to one geometry row."""

    condition_type: str
    condition_id: str
    incidence_deg: float
    mach: float


@dataclass
class SplitReport:
    """Result of validating one condition CSV."""

    split: str
    path: Path
    rows: int = 0
    sobol: int = 0
    fixed: int = 0
    fixed_counts: Dict[str, int] = field(default_factory=dict)
    incidence_min: float = float("nan")
    incidence_max: float = float("nan")
    mach_min: float = float("nan")
    mach_max: float = float("nan")
    unique_sobol_conditions: int = 0
    case_ids: frozenset = frozenset()
    geom_paths: frozenset = frozenset()
    checks: List[Tuple[str, bool, str]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return bool(self.checks) and all(passed for _n, passed, _d in self.checks)

    @property
    def failures(self) -> List[Tuple[str, bool, str]]:
        return [c for c in self.checks if not c[1]]


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def _fmt(value: float) -> str:
    """Round-trip stable float text (same convention as the manifests)."""
    return prod._fmt(value)


def sobol_condition_id(number: int) -> str:
    """1-based Sobol-condition counter -> unique id (S0000001 ...)."""
    if number < 1 or number > 10 ** SOBOL_CONDITION_WIDTH - 1:
        raise ConditionError(f"sobol condition number out of range: {number!r}")
    return f"{SOBOL_CONDITION_PREFIX}{number:0{SOBOL_CONDITION_WIDTH}d}"


def geom_rel_path(split: str, manifest_path: str) -> str:
    """Split-relative manifest path -> repo-relative .geomTurbo path."""
    return f"{GEOMTURBO_DIRNAME}/{split}/{manifest_path}"


def sobol_m(total: int) -> int:
    """Smallest m with 2^m >= total (reuses the frozen production helper)."""
    return prod.sobol_m(total)


# ---------------------------------------------------------------------------
# Manifest IO (read-only)
# ---------------------------------------------------------------------------
def manifest_path(split: str, geomturbo_root: Path) -> Path:
    return Path(geomturbo_root) / split / MANIFEST_NAME


def load_manifest(split: str, geomturbo_root: Path) -> List[Dict[str, str]]:
    """Load one split manifest verbatim (all original columns preserved).

    The manifest is only READ.  Consistency checks here guarantee that the
    condition table can be joined back to exactly one geometry row.
    """
    path = manifest_path(split, geomturbo_root)
    if not path.is_file():
        raise ConditionError(f"missing geometry manifest: {path}")
    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        header = tuple(reader.fieldnames or ())
        missing = [c for c in BASE_COLUMNS if c not in header]
        if missing:
            raise ConditionError(
                f"{path}: manifest is missing expected column(s) {missing}; "
                f"found {list(header)}")
        rows: List[Dict[str, str]] = [
            {col: (raw.get(col) or "") for col in BASE_COLUMNS}
            for raw in reader
        ]
    if not rows:
        raise ConditionError(f"{path}: manifest contains no data rows")

    seen = set()
    for row in rows:
        cid = row["case_id"]
        if not cid:
            raise ConditionError(f"{path}: row with an empty case_id")
        if cid in seen:
            raise ConditionError(f"{path}: duplicate case_id {cid!r}")
        seen.add(cid)
        if row["status"] != "OK":
            raise ConditionError(
                f"{path}: case {cid} has status {row['status']!r}; only OK "
                f"geometry may receive operating conditions")
        if not row["path"]:
            raise ConditionError(f"{path}: case {cid} has an empty path")

    try:
        indices = [int(row["sobol_index"]) for row in rows]
    except ValueError as exc:
        raise ConditionError(f"{path}: non-integer sobol_index ({exc})") from exc
    if indices != list(range(1, len(rows) + 1)):
        raise ConditionError(
            f"{path}: sobol_index is not the contiguous 1..{len(rows)} sequence")
    return rows


# ---------------------------------------------------------------------------
# Condition sampling / assignment
# ---------------------------------------------------------------------------
def balanced_fixed_counts(n_fixed: int, rng: np.random.Generator) -> Dict[str, int]:
    """Distribute ``n_fixed`` rows over A1..A9 as evenly as possible.

    The remainder (+1) slots are handed to a random permutation of the nine
    conditions, so no condition is systematically favoured.
    """
    n_conditions = len(FIXED_CONDITIONS)
    if n_fixed < n_conditions:
        raise ConditionError(
            f"cannot cover {n_conditions} fixed conditions with {n_fixed} rows")
    base, rem = divmod(n_fixed, n_conditions)
    counts = {cid: base for cid, _inc, _mach in FIXED_CONDITIONS}
    extra = [FIXED_CONDITIONS[int(i)][0] for i in rng.permutation(n_conditions)]
    for cid in extra[:rem]:
        counts[cid] += 1
    return counts


def sobol_condition_points(n: int, seed: int) -> np.ndarray:
    """Return ``n`` unique (Incidence, Mach) points in the frozen ranges.

    A scrambled 2-D Sobol block of 2^m >= n points is generated
    (``random_base2``) and walked in native order; a point is accepted unless it
    was already accepted or equals one of the nine fixed conditions.  Only the
    accepted *combinations* must be unique - neither coordinate alone is forced
    to be unique, as required by the operating-condition design.
    """
    if n < 1:
        raise ConditionError(f"sobol point count must be >= 1, got {n}")
    m = sobol_m(n)
    engine = qmc.Sobol(d=2, scramble=True, seed=int(seed))
    block = engine.random_base2(m)
    if block.shape != (1 << m, 2):
        raise ConditionError(f"unexpected Sobol block shape {block.shape}")
    scaled = qmc.scale(block,
                       np.array([INCIDENCE_RANGE[0], MACH_RANGE[0]]),
                       np.array([INCIDENCE_RANGE[1], MACH_RANGE[1]]))
    # Guard the closed bounds against 1-ulp float rounding at u -> 1.
    np.clip(scaled[:, 0], INCIDENCE_RANGE[0], INCIDENCE_RANGE[1],
            out=scaled[:, 0])
    np.clip(scaled[:, 1], MACH_RANGE[0], MACH_RANGE[1], out=scaled[:, 1])

    forbidden = set(FIXED_PAIRS.values())
    seen = set()
    accepted: List[Tuple[float, float]] = []
    for inc, mach in scaled:
        pair = (float(inc), float(mach))
        if pair in seen or pair in forbidden:
            continue
        seen.add(pair)
        accepted.append(pair)
        if len(accepted) == n:
            break
    if len(accepted) != n:
        raise ConditionError(
            f"could only obtain {len(accepted)} of {n} unique Sobol conditions "
            f"from a 2^{m} block (seed {seed})")
    return np.asarray(accepted, dtype=float)


def assign_conditions(n_rows: int, plan: SplitPlan) -> List[Assignment]:
    """Assign one operating condition to every geometry row of a split.

    Row order never drives the assignment: the fixed rows are a random
    permutation of all rows, and both the Sobol points and the remaining rows
    are permuted independently before they are paired.
    """
    if n_rows != plan.total:
        raise ConditionError(
            f"{plan.split}: plan expects {plan.total} geometry rows, "
            f"manifest has {n_rows}")
    pair_rng = np.random.default_rng(plan.pair_seed)
    out: List[Optional[Assignment]] = [None] * n_rows

    # 1) fixed conditions (20 %): balanced A1..A9, random rows, random order
    counts = balanced_fixed_counts(plan.fixed, pair_rng)
    pool: List[str] = []
    for cid, _inc, _mach in FIXED_CONDITIONS:
        pool.extend([cid] * counts[cid])
    fixed_sequence = [str(cid) for cid in pair_rng.permutation(np.asarray(pool))]
    fixed_rows = [int(i) for i in pair_rng.permutation(n_rows)[:plan.fixed]]
    if len(set(fixed_rows)) != plan.fixed:
        raise ConditionError(f"{plan.split}: fixed row selection is not unique")
    for row_index, cid in zip(fixed_rows, fixed_sequence):
        incidence, mach = FIXED_PAIRS[cid]
        out[row_index] = Assignment(CONDITION_TYPE_FIXED, cid, incidence, mach)

    # 2) independent Sobol conditions (80 %): unique combinations
    points = sobol_condition_points(plan.sobol, plan.sobol_seed)
    sobol_rows = np.flatnonzero([a is None for a in out])
    if sobol_rows.size != plan.sobol:
        raise ConditionError(
            f"{plan.split}: {sobol_rows.size} Sobol rows selected, "
            f"expected {plan.sobol}")
    row_order = pair_rng.permutation(sobol_rows.size)
    point_order = pair_rng.permutation(plan.sobol)
    for counter in range(plan.sobol):
        row_index = int(sobol_rows[int(row_order[counter])])
        incidence, mach = points[int(point_order[counter])]
        out[row_index] = Assignment(CONDITION_TYPE_SOBOL,
                                    sobol_condition_id(counter + 1),
                                    float(incidence), float(mach))

    assignments = [a for a in out if a is not None]
    if len(assignments) != n_rows:
        raise ConditionError(
            f"{plan.split}: {len(assignments)} of {n_rows} rows were assigned")
    return assignments


def build_output_rows(split: str, manifest_rows: Sequence[Dict[str, str]],
                      assignments: Sequence[Assignment]) -> List[Dict[str, str]]:
    """Merge the geometry identity with the condition assignment.

    Every value except the two conditions is copied verbatim from an existing
    manifest row: no geometry is generated, re-sampled or modified here.  The
    ``split`` argument only documents which manifest was read.
    """
    if len(manifest_rows) != len(assignments):
        raise ConditionError(
            f"{split}: {len(manifest_rows)} manifest rows vs "
            f"{len(assignments)} assignments")
    out: List[Dict[str, str]] = []
    for src, cond in zip(manifest_rows, assignments):
        row = {"case_id": src["case_id"]}
        for column in GEOMETRY_COLUMNS:
            row[column] = src[column]
        row[INCIDENCE_COLUMN] = _fmt(cond.incidence_deg)
        row[MACH_COLUMN] = _fmt(cond.mach)
        out.append(row)
    return out


def write_output_csv(path: Path, rows: Sequence[Dict[str, str]]) -> None:
    """Write one condition table atomically (temp file + os.replace)."""
    buf = io.StringIO(newline="")
    writer = csv.DictWriter(buf, fieldnames=OUTPUT_COLUMNS)
    writer.writeheader()
    for row in rows:
        writer.writerow({col: row[col] for col in OUTPUT_COLUMNS})
    prod._atomic_write_text(Path(path), buf.getvalue())


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------
def _pearson(x: np.ndarray, y: np.ndarray) -> float:
    """Pearson correlation (0.0 when undefined)."""
    x = np.asarray(x, dtype=float)
    y = np.asarray(y, dtype=float)
    if x.size < 3 or x.std() == 0.0 or y.std() == 0.0:
        return 0.0
    return float(np.corrcoef(x, y)[0, 1])


def _parse_column(rows: Sequence[Dict[str, str]], column: str
                  ) -> Tuple[np.ndarray, List[str]]:
    """Parse one numeric CSV column -> (float64 array, error descriptions)."""
    values = np.empty(len(rows), dtype=float)
    errors: List[str] = []
    for i, row in enumerate(rows):
        text = (row.get(column) or "").strip()
        try:
            value = float(text)
        except (TypeError, ValueError):
            if len(errors) < 5:
                errors.append(f"row {i + 1}: {column}={text!r}")
            values[i] = float("nan")
            continue
        values[i] = value
    return values, errors


def validate_split(plan: SplitPlan, csv_path: Path,
                   manifest_rows: Sequence[Dict[str, str]],
                   geomturbo_root: Path, hash_samples: int = 0,
                   check_files: bool = True) -> SplitReport:
    """Validate one condition CSV against its original manifest.

    Every check listed in the assignment contract is recorded (pass + detail),
    so a single pass produces the acceptance report.  The CSV is only read.
    """
    report = SplitReport(split=plan.split, path=Path(csv_path))
    checks = report.checks

    def record(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, bool(ok), detail))

    with open(csv_path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        header = tuple(reader.fieldnames or ())
        rows = [{col: (raw.get(col) or "") for col in OUTPUT_COLUMNS}
                for raw in reader]

    report.rows = len(rows)
    record("output header == frozen schema", header == OUTPUT_COLUMNS,
           f"found {list(header)}" if header != OUTPUT_COLUMNS else "")
    if any(col not in header for col in OUTPUT_COLUMNS):
        record("all required columns present", False,
               f"missing {[c for c in OUTPUT_COLUMNS if c not in header]}")
        return report
    record(f"1/2/3 row count == {plan.total}", report.rows == plan.total,
           f"{report.rows} rows")
    record("manifest row count == plan.total",
           len(manifest_rows) == plan.total, f"{len(manifest_rows)} rows")

    manifest_by_id = {row["case_id"]: row for row in manifest_rows}
    case_ids = [row["case_id"] for row in rows]
    unique_ids = set(case_ids)
    missing_ids = unique_ids - set(manifest_by_id)
    absent_ids = set(manifest_by_id) - unique_ids
    record("4 every case_id appears exactly once (and only manifest ids)",
           len(unique_ids) == len(case_ids) and not missing_ids and not absent_ids,
           f"rows={len(case_ids)} unique={len(unique_ids)} "
           f"unknown={len(missing_ids)} missing={len(absent_ids)}")
    report.case_ids = frozenset(case_ids)
    report.geom_paths = frozenset(
        geom_rel_path(plan.split, manifest_by_id[cid]["path"])
        for cid in case_ids if cid in manifest_by_id)

    # --- condition labels come from the frozen-seed recomputation ---------
    # condition_type / condition_id are no longer stored in the table, so the
    # expected condition of every geometry is recomputed from the frozen seeds
    # and matched through the case_id -> manifest join (never by row position).
    expected_assignments = assign_conditions(len(manifest_rows), plan)
    expected_by_id = {src["case_id"]: assignment
                      for src, assignment in zip(manifest_rows,
                                                 expected_assignments)}
    report.sobol = sum(1 for a in expected_assignments
                       if a.condition_type == CONDITION_TYPE_SOBOL)
    report.fixed = len(expected_assignments) - report.sobol
    record("5 sobol / fixed counts match the plan (frozen-seed recomputation)",
           report.sobol == plan.sobol and report.fixed == plan.fixed,
           f"sobol={report.sobol} (expected {plan.sobol}), "
           f"fixed={report.fixed} (expected {plan.fixed})")

    # --- 6/7/8 numeric parameters ----------------------------------------
    incidence, inc_errors = _parse_column(rows, INCIDENCE_COLUMN)
    mach, mach_errors = _parse_column(rows, MACH_COLUMN)
    empty_cells = sum(1 for row in rows
                      if not (row[INCIDENCE_COLUMN] or "").strip()
                      or not (row[MACH_COLUMN] or "").strip())
    finite = (bool(np.isfinite(incidence).all())
              and bool(np.isfinite(mach).all()))
    record("8 Incidence / Mach parse as finite numbers (no NaN/inf/empty)",
           finite and empty_cells == 0 and not inc_errors and not mach_errors,
           f"empty={empty_cells} incidence_errors={inc_errors} "
           f"mach_errors={mach_errors} finite={finite}")
    if finite and len(rows):
        report.incidence_min = float(incidence.min())
        report.incidence_max = float(incidence.max())
        report.mach_min = float(mach.min())
        report.mach_max = float(mach.max())
    record("6 Incidence within [-6, 6]",
           finite and bool(np.all(incidence >= INCIDENCE_RANGE[0]))
           and bool(np.all(incidence <= INCIDENCE_RANGE[1])),
           f"[{report.incidence_min!r}, {report.incidence_max!r}]")
    record("7 Mach within [0.2, 0.8]",
           finite and bool(np.all(mach >= MACH_RANGE[0]))
           and bool(np.all(mach <= MACH_RANGE[1])),
           f"[{report.mach_min!r}, {report.mach_max!r}]")

    if not finite:
        record("condition checks skipped", False,
               "non-finite Incidence / Mach")
        return report

    # sobol_index is not stored in the table: it is resolved through the
    # case_id -> manifest join (never from the CSV row position).
    indices = np.array([int(manifest_by_id.get(row["case_id"], {})
                            .get("sobol_index") or 0) for row in rows],
                       dtype=float)
    is_fixed = np.array(
        [expected_by_id.get(row["case_id"]) is not None
         and expected_by_id[row["case_id"]].condition_type
         == CONDITION_TYPE_FIXED for row in rows], dtype=bool)
    pair_to_id = {pair: cid for cid, pair in FIXED_PAIRS.items()}
    fixed_set = set(FIXED_PAIRS.values())

    # --- 9 unique Sobol combinations from the table itself ---------------
    sobol_rows = [row for row, flag in zip(rows, is_fixed) if not flag]
    sobol_combos = [(float(row[INCIDENCE_COLUMN]), float(row[MACH_COLUMN]))
                    for row in sobol_rows]
    unique_combos = len(set(sobol_combos))
    report.unique_sobol_conditions = unique_combos
    record("9 Sobol (Incidence, Mach) combinations are unique",
           unique_combos == len(sobol_combos) == plan.sobol,
           f"{unique_combos} unique of {len(sobol_combos)} rows "
           f"(expected {plan.sobol})")
    collisions = [combo for combo in sobol_combos if combo in fixed_set]
    record("9 Sobol combinations disjoint from the nine fixed conditions",
           not collisions, f"{collisions[:3]}")

    # --- 10 fixed conditions (identified by their value pair) ------------
    fixed_rows = [row for row, flag in zip(rows, is_fixed) if flag]
    fixed_id_counts: Counter = Counter()
    fixed_value_errors = []
    for row in fixed_rows:
        pair = (float(row[INCIDENCE_COLUMN]), float(row[MACH_COLUMN]))
        cid = pair_to_id.get(pair)
        if cid is None:
            if len(fixed_value_errors) < 5:
                fixed_value_errors.append(f"{row['case_id']}={pair!r}")
            continue
        fixed_id_counts[cid] += 1
    record("10 every fixed row carries exactly one A1..A9 value pair",
           not fixed_value_errors, f"{fixed_value_errors[:5]}")
    report.fixed_counts = {cid: int(fixed_id_counts.get(cid, 0))
                           for cid, _inc, _mach in FIXED_CONDITIONS}
    record("10 all nine fixed conditions are used",
           len(fixed_id_counts) == len(FIXED_PAIRS),
           f"used {len(fixed_id_counts)} of {len(FIXED_PAIRS)}")
    counts = list(report.fixed_counts.values())
    record("10 fixed usage balanced (max - min <= 1)",
           (max(counts) - min(counts)) <= 1,
           f"min={min(counts)} max={max(counts)} counts={report.fixed_counts}")

    # --- the table must equal the frozen-seed assignment exactly ---------
    assignment_errors = []
    for row in rows:
        expected = expected_by_id.get(row["case_id"])
        if expected is None:
            continue
        actual = (float(row[INCIDENCE_COLUMN]), float(row[MACH_COLUMN]))
        if actual != (expected.incidence_deg, expected.mach):
            if len(assignment_errors) < 5:
                assignment_errors.append(
                    f"{row['case_id']}:{actual!r}!={expected.condition_id}")
    record("4/9/10 every case_id carries exactly its frozen-seed condition "
           "(unique Sobol pairs, balanced A1..A9, no re-sampling)",
           not assignment_errors, f"{assignment_errors[:5]}")

    # The fixed rows must not be handed out along the geometry-ID order: they
    # are neither a contiguous block nor a sorted run of A-ids.
    fixed_rows_by_index = sorted(
        fixed_rows,
        key=lambda row: int(manifest_by_id.get(row["case_id"], {})
                            .get("sobol_index") or 0))
    positions = [int(manifest_by_id.get(row["case_id"], {})
                     .get("sobol_index") or 0) for row in fixed_rows_by_index]
    n_positions = len(positions)
    range_error = ""
    if n_positions >= 2:
        expected_span = plan.total * (n_positions - 1) / (n_positions + 1)
        observed_span = positions[-1] - positions[0]
        if observed_span < 0.5 * expected_span:
            range_error = (f"span {observed_span} < half of the random "
                           f"expectation {expected_span:.1f}")
    record("3/10 fixed rows are not a contiguous geometry-ID block",
           not range_error, range_error)
    ids_in_order = [pair_to_id.get(
        (float(row[INCIDENCE_COLUMN]), float(row[MACH_COLUMN])), "?")
        for row in fixed_rows_by_index]
    changes = sum(1 for a, b in zip(ids_in_order, ids_in_order[1:]) if a != b)
    denominators = max(1, n_positions - 1)
    ratio = changes / denominators
    record("3/10 consecutive fixed rows use different A-ids "
           "(no ID-ordered assignment)", n_positions < 2 or ratio >= 0.5,
           f"{changes}/{denominators} changes ({ratio:.3f})")

    if sobol_rows:
        n_sobol_rows = len(sobol_rows)
        limit = max(MAX_INDEX_CORRELATION, 5.0 / math.sqrt(n_sobol_rows))
        rho_inc = _pearson(indices[~is_fixed], incidence[~is_fixed])
        rho_mach = _pearson(indices[~is_fixed], mach[~is_fixed])
        record("8/3 no ordering correlation between Sobol conditions and "
               "geometry index", abs(rho_inc) <= limit and abs(rho_mach) <= limit,
               f"r(Incidence, sobol_index)={rho_inc:+.6f}, "
               f"r(Mach, sobol_index)={rho_mach:+.6f}, limit=+/-{limit:.4f}")

    # --- 11/12 geometry unchanged and joinable by case_id ----------------
    geometry_errors = 0
    first_geometry_error = ""
    for row in rows:
        source = manifest_by_id.get(row["case_id"])
        if source is None:
            geometry_errors += 1
            continue
        for col in GEOMETRY_COLUMNS:
            if row[col] != source[col]:
                geometry_errors += 1
                if not first_geometry_error:
                    first_geometry_error = f"{row['case_id']}.{col}"
                break
    record("11 the 11 geometry parameters are the manifest values, verbatim "
           "(geometry not regenerated / not re-sampled)",
           geometry_errors == 0,
           f"{geometry_errors} differing rows, first={first_geometry_error}")

    # The .geomTurbo path is not stored any more: it is resolved from the
    # manifest through case_id, so the table cannot drift from the geometry.
    split_dir = Path(geomturbo_root) / plan.split
    missing_files = []
    if check_files:
        for row in rows:
            source = manifest_by_id.get(row["case_id"], {})
            rel = source.get("path", "")
            if not rel or not (split_dir / rel).is_file():
                if len(missing_files) < 5:
                    missing_files.append(f"{row['case_id']}:{rel or 'no path'}")
                else:
                    missing_files.append("...")
                    break
        record("12 every case_id maps to an existing .geomTurbo file "
               "(case_id -> manifest.path)", not missing_files,
               f"{missing_files[:5]}")

    if hash_samples and hash_samples > 0:
        step = max(1, len(rows) // hash_samples)
        sample = rows[::step][:hash_samples]
        bad_hashes = []
        for row in sample:
            source = manifest_by_id.get(row["case_id"], {})
            rel = source.get("path", "")
            path = split_dir / rel if rel else None
            expected = source.get("sha256", "")
            if (path is None or not path.is_file() or not expected
                    or prod._sha256_file(path) != expected):
                bad_hashes.append(row["case_id"])
        record(f"12 sha256 check on {len(sample)} .geomTurbo files against the "
               f"manifest (files unchanged)", not bad_hashes,
               f"{bad_hashes[:5]}")

    return report


def cross_split_checks(reports: Sequence[SplitReport],
                       plans: Sequence[SplitPlan]
                       ) -> List[Tuple[str, bool, str]]:
    """Checks that need all three splits at once."""
    checks: List[Tuple[str, bool, str]] = []
    expected_total = sum(plan.total for plan in plans)
    total = sum(report.rows for report in reports)
    all_paths = [path for report in reports for path in report.geom_paths]
    global_ids = [(report.split, cid) for report in reports
                  for cid in report.case_ids]
    checks.append((f"total rows across the three tables == {expected_total} "
                   f"(150000 + 15000 + 30000)", total == expected_total,
                   f"{total} rows"))
    checks.append(("geometry paths are disjoint across splits",
                   len(set(all_paths)) == len(all_paths),
                   f"{len(all_paths)} paths, {len(set(all_paths))} unique"))
    checks.append(("(split, case_id) identity unique across splits",
                   len(set(global_ids)) == len(global_ids),
                   f"{len(global_ids)} rows"))
    for report, plan in zip(reports, plans):
        checks.append((f"{report.split}: no geometry row lost",
                       len(report.case_ids) == report.rows == plan.total,
                       f"{len(report.case_ids)} ids / {report.rows} rows"))
    return checks


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------
def existing_targets(plans: Sequence[SplitPlan], out_dir: Path) -> List[Path]:
    return [Path(out_dir) / plan.out_name for plan in plans
            if (Path(out_dir) / plan.out_name).exists()]


def print_report(reports: Sequence[SplitReport],
                 cross: Sequence[Tuple[str, bool, str]],
                 plans: Sequence[SplitPlan], published: bool) -> bool:
    for report in reports:
        print(f"\n[{report.split}] {report.path}")
        for name, ok, detail in report.checks:
            status = "PASS" if ok else "FAIL"
            suffix = f"  ({detail})" if detail else ""
            print(f"  {status}  {name}{suffix}")
    print("\n[cross-split]")
    for name, ok, detail in cross:
        status = "PASS" if ok else "FAIL"
        suffix = f"  ({detail})" if detail else ""
        print(f"  {status}  {name}{suffix}")

    plan_by_split = {plan.split: plan for plan in plans}
    print("\n[summary]")
    for report in reports:
        plan = plan_by_split[report.split]
        print(f"  {report.split:5s} rows={report.rows} sobol={report.sobol} "
              f"fixed={report.fixed} (plan {plan.total}/{plan.sobol}/"
              f"{plan.fixed})")
        print(f"        Incidence     min/max = "
              f"{report.incidence_min!r} / {report.incidence_max!r}")
        print(f"        Mach          min/max = "
              f"{report.mach_min!r} / {report.mach_max!r}")
        print("        fixed usage: " + ", ".join(
            f"{cid}={count}" for cid, count in report.fixed_counts.items()))
    merged: Counter = Counter()
    for report in reports:
        merged.update(report.fixed_counts)
    print("  fixed usage, three tables merged: " + ", ".join(
        f"{cid}={merged[cid]}" for cid, _i, _m in FIXED_CONDITIONS))

    failed = [r for r in reports if not r.ok] + [c for c in cross if not c[1]]
    verdict = "ALL CHECKS PASSED" if not failed else "CHECKS FAILED"
    location = "published files" if published else "existing files"
    print(f"\n{verdict} ({location})")
    return not failed


# ---------------------------------------------------------------------------
# Modes
# ---------------------------------------------------------------------------
def run_plan(plans: Sequence[SplitPlan], out_dir: Path,
             geomturbo_root: Path) -> int:
    print("operating-condition assignment plan (read-only, nothing is written)")
    print(f"  geometry root : {Path(geomturbo_root)}")
    print(f"  output dir    : {Path(out_dir)}")
    print(f"  Incidence     : [{INCIDENCE_RANGE[0]}, {INCIDENCE_RANGE[1]}]")
    print(f"  Mach          : [{MACH_RANGE[0]}, {MACH_RANGE[1]}]")
    print("  fixed         : 20 % per split, conditions "
          + ", ".join(cid for cid, _i, _m in FIXED_CONDITIONS))
    print(f"\n  {'split':5s} {'total':>7s} {'sobol':>7s} {'fixed':>6s} "
          f"{'sobol_m':>7s} {'sobol_seed':>10s} {'pair_seed':>9s} "
          f"{'manifest':>9s}  target")
    conflicts: List[Path] = []
    for plan in plans:
        manifest = manifest_path(plan.split, geomturbo_root)
        n_manifest = 0
        if manifest.is_file():
            with open(manifest, newline="", encoding="utf-8") as f:
                n_manifest = sum(1 for _ in csv.DictReader(f))
        target = Path(out_dir) / plan.out_name
        state = "EXISTS (conflict)" if target.exists() else "absent"
        if target.exists():
            conflicts.append(target)
        print(f"  {plan.split:5s} {plan.total:7d} {plan.sobol:7d} "
              f"{plan.fixed:6d} {sobol_m(plan.sobol):7d} "
              f"{plan.sobol_seed:10d} {plan.pair_seed:9d} "
              f"{n_manifest:9d}  {target.name} [{state}]")
    if conflicts:
        print("\nCONFLICT: the following target file(s) already exist and will "
              "NOT be overwritten:")
        for path in conflicts:
            print(f"  {path}")
        print("resolve the conflict manually before running --execute")
    else:
        print("\nno target file exists yet")
    return EXIT_OK


def run_execute(plans: Sequence[SplitPlan], out_dir: Path, geomturbo_root: Path,
                hash_samples: int, check_files: bool,
                overwrite: bool = False) -> int:
    out_dir = Path(out_dir)
    conflicts = existing_targets(plans, out_dir)
    if conflicts and not overwrite:
        raise ConditionError(
            "refusing to overwrite existing file(s): "
            + ", ".join(str(path) for path in conflicts)
            + " (report the conflict first, or pass --overwrite explicitly; "
              "nothing was written)")
    for path in conflicts:
        print(f"explicit --overwrite: this existing file will be replaced -> "
              f"{path}")
    out_dir.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(dir=str(out_dir), prefix=".staging-"))
    staged: Dict[str, Path] = {}
    try:
        for plan in plans:
            manifest_rows = load_manifest(plan.split, geomturbo_root)
            assignments = assign_conditions(len(manifest_rows), plan)
            out_rows = build_output_rows(plan.split, manifest_rows, assignments)
            path = staging / plan.out_name
            write_output_csv(path, out_rows)
            print(f"staged {plan.split}: {len(out_rows)} rows "
                  f"({plan.sobol} sobol / {plan.fixed} fixed) -> {path.name}")
            staged[plan.split] = path
            del manifest_rows, assignments, out_rows

        reports: List[SplitReport] = []
        for plan in plans:
            manifest_rows = load_manifest(plan.split, geomturbo_root)
            reports.append(validate_split(
                plan, staged[plan.split], manifest_rows, geomturbo_root,
                hash_samples=hash_samples, check_files=check_files))
            del manifest_rows
        cross = cross_split_checks(reports, plans)
        failures = [f"{report.split}: {name} ({detail})"
                    for report in reports
                    for name, ok, detail in report.checks if not ok]
        failures += [f"cross-split: {name} ({detail})"
                     for name, ok, detail in cross if not ok]
        if failures:
            raise ValidationError(
                f"{len(failures)} check(s) failed: " + " | ".join(failures[:10]))

        for plan in plans:
            target = out_dir / plan.out_name
            os.replace(staged[plan.split], target)
            print(f"published {target}")
    finally:
        shutil.rmtree(staging, ignore_errors=True)

    for plan, report in zip(plans, reports):
        target = out_dir / plan.out_name
        with open(target, newline="", encoding="utf-8") as f:
            reader = csv.reader(f)
            header = tuple(next(reader))
            count = sum(1 for _ in reader)
        if header != OUTPUT_COLUMNS or count != plan.total:
            raise ValidationError(
                f"{target}: post-publish check failed "
                f"(header_ok={header == OUTPUT_COLUMNS}, rows={count})")
        report.path = target
    ok = print_report(reports, cross, plans, published=True)
    return EXIT_OK if ok else EXIT_ERROR


def run_verify(plans: Sequence[SplitPlan], out_dir: Path, geomturbo_root: Path,
               hash_samples: int, check_files: bool) -> int:
    out_dir = Path(out_dir)
    missing = [out_dir / plan.out_name for plan in plans
               if not (out_dir / plan.out_name).is_file()]
    if missing:
        raise ConditionError("cannot verify, missing file(s): "
                             + ", ".join(str(path) for path in missing))
    reports: List[SplitReport] = []
    for plan in plans:
        manifest_rows = load_manifest(plan.split, geomturbo_root)
        reports.append(validate_split(plan, out_dir / plan.out_name,
                                      manifest_rows, geomturbo_root,
                                      hash_samples=hash_samples,
                                      check_files=check_files))
        del manifest_rows
    cross = cross_split_checks(reports, plans)
    ok = print_report(reports, cross, plans, published=False)
    return EXIT_OK if ok else EXIT_ERROR


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="assign_operating_conditions.py",
        description="Assign 2-D inlet operating conditions (Incidence, "
                    "Mach) to the existing 195k GeomTurbo pool: 80 % unique "
                    "scrambled-Sobol conditions + 20 % fixed A1..A9.  "
                    "Nothing is written without --execute.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=("examples:\n"
                "  plan   : python code/assign_operating_conditions.py --plan\n"
                "  run    : python code/assign_operating_conditions.py "
                "--execute\n"
                "  verify : python code/assign_operating_conditions.py "
                "--verify\n"))
    parser.add_argument("--geomturbo-root", dest="geomturbo_root",
                        default=str(DEFAULT_GEOMTURBO_ROOT), metavar="PATH",
                        help="root holding <split>/manifest.csv (read-only, "
                             f"default {DEFAULT_GEOMTURBO_ROOT})")
    parser.add_argument("--output-dir", dest="output_dir",
                        default=str(DEFAULT_OUTPUT_DIR), metavar="PATH",
                        help="directory for the three condition tables "
                             f"(default {DEFAULT_OUTPUT_DIR})")
    parser.add_argument("--plan", action="store_true",
                        help="show the assignment plan and existing-target "
                             "conflicts; writes nothing")
    parser.add_argument("--execute", action="store_true",
                        help="explicit authorization to write the three CSVs")
    parser.add_argument("--verify", action="store_true",
                        help="re-validate the three existing CSVs; writes "
                             "nothing")
    parser.add_argument("--overwrite", action="store_true",
                        help="allow --execute to replace the three existing "
                             "CSVs (always reported explicitly, never silent)")
    parser.add_argument("--hash-samples", dest="hash_samples", type=int,
                        default=24, metavar="INT",
                        help="sha256 checks per split against the manifest; a "
                             "value >= the row count checks every file "
                             "(0 disables, default 24)")
    parser.add_argument("--no-file-check", dest="check_files",
                        action="store_false", default=True,
                        help="skip the per-row .geomTurbo existence check")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        modes = [bool(args.plan), bool(args.execute), bool(args.verify)]
        if sum(modes) != 1:
            raise ConditionError(
                "choose exactly one mode: --plan (read-only preview), "
                "--execute (write the three CSVs) or --verify "
                "(re-validate existing CSVs)")
        if args.hash_samples < 0:
            raise ConditionError(
                f"--hash-samples must be >= 0, got {args.hash_samples}")
        out_dir = Path(args.output_dir).expanduser().resolve()
        geomturbo_root = Path(args.geomturbo_root).expanduser().resolve()
        plans = SPLIT_PLANS
        if args.plan:
            return run_plan(plans, out_dir, geomturbo_root)
        if args.verify:
            return run_verify(plans, out_dir, geomturbo_root,
                              args.hash_samples, args.check_files)
        return run_execute(plans, out_dir, geomturbo_root,
                           args.hash_samples, args.check_files,
                           overwrite=args.overwrite)
    except ConditionError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_CLI
    except ValidationError as exc:
        print(f"error: validation failed: {exc}", file=sys.stderr)
        return EXIT_ERROR
    except KeyboardInterrupt:
        print("error: interrupted by user", file=sys.stderr)
        return EXIT_INTERRUPTED
    except Exception as exc:  # noqa: BLE001 - operational failure -> exit 4
        print(f"error: operational failure: {exc.__class__.__name__}: {exc}",
              file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
