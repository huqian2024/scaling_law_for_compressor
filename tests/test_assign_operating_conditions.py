"""Tests for ``code/assign_operating_conditions.py``.

Every test uses a SMALL synthetic geometry root in a temporary directory: no
real ``.geomTurbo`` file, manifest or dataset in the repository is read, written
or removed, and no full-scale (195k) assignment is executed.
"""

import csv
import io
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "code"))

import numpy as np  # noqa: E402

import assign_operating_conditions as ops  # noqa: E402
import generate_geomturbo_production as prod  # noqa: E402

# Small but structurally identical splits: fixed is exactly 20 % of total and
# every split can still cover all nine fixed conditions.
SMALL_PLANS = (
    ops.SplitPlan("train", 90, 18, sobol_seed=11, pair_seed=21),
    ops.SplitPlan("val", 50, 10, sobol_seed=12, pair_seed=22),
    ops.SplitPlan("test", 45, 9, sobol_seed=13, pair_seed=23),
)
BATCH_SIZE = 5


def write_split(root: Path, split: str, n_rows: int) -> None:
    """Create ``<root>/<split>/manifest.csv`` plus stub .geomTurbo files."""
    split_dir = Path(root) / split
    split_dir.mkdir(parents=True, exist_ok=True)
    rows = []
    for i in range(1, n_rows + 1):
        batch = (i - 1) // BATCH_SIZE + 1
        case = f"G{i:07d}"
        rel = f"batch_{batch:06d}/{case}.geomTurbo"
        path = split_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"STUB GEOMTURBO {split} {case}\n", encoding="utf-8")
        row = {
            "case_id": case,
            "sobol_index": str(i),
            "batch": str(batch),
            "path": rel,
            "status": "OK",
            "error": "",
            "sha256": prod._sha256_file(path),
            "size_bytes": str(path.stat().st_size),
        }
        for dim, name in enumerate(prod.EXPECTED_PARAMS):
            row[name] = repr(0.1 + 0.001 * i + 0.01 * dim)
        row["SS1"] = "3.2"
        row["SS2"] = "0.8"
        rows.append(row)

    buf = io.StringIO(newline="")
    writer = csv.DictWriter(buf, fieldnames=prod.MANIFEST_COLUMNS)
    writer.writeheader()
    for row in rows:
        writer.writerow(row)
    prod._atomic_write_text(split_dir / ops.MANIFEST_NAME, buf.getvalue())


def read_csv(path: Path):
    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        return tuple(reader.fieldnames or ()), list(reader)


def run_main(argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = ops.main(argv)
    return code, out.getvalue(), err.getvalue()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.geom_root = self.root / "production_geomturbo"
        self.out_dir = self.root / "dataset" / "operating_conditions"
        for plan in SMALL_PLANS:
            write_split(self.geom_root, plan.split, plan.total)

    def argv(self, mode: str, *extra) -> list:
        return [mode, "--geomturbo-root", str(self.geom_root),
                "--output-dir", str(self.out_dir), *extra]

    def execute(self, *extra):
        code, out, err = run_main(self.argv("--execute", *extra))
        self.assertEqual(code, 0, f"--execute failed: {err}\n{out}")
        return code, out, err


class TestConstants(unittest.TestCase):
    def test_production_plan_sizes(self):
        totals = {plan.split: plan.total for plan in ops.SPLIT_PLANS}
        self.assertEqual(totals, {"train": 150000, "val": 15000,
                                  "test": 30000})
        for plan in ops.SPLIT_PLANS:
            self.assertEqual(plan.fixed, plan.total // 5)
            self.assertEqual(plan.fixed + plan.sobol, plan.total)
        self.assertEqual([plan.sobol for plan in ops.SPLIT_PLANS],
                         [120000, 12000, 24000])
        self.assertEqual([plan.fixed for plan in ops.SPLIT_PLANS],
                         [30000, 3000, 6000])
        self.assertEqual(sum(plan.total for plan in ops.SPLIT_PLANS), 195000)

    def test_ranges_and_fixed_conditions(self):
        self.assertEqual(ops.INCIDENCE_RANGE, (-6.0, 6.0))
        self.assertEqual(ops.MACH_RANGE, (0.2, 0.8))
        self.assertEqual(len(ops.FIXED_CONDITIONS), 9)
        self.assertEqual([cid for cid, _i, _m in ops.FIXED_CONDITIONS],
                         [f"A{i}" for i in range(1, 10)])
        self.assertEqual(ops.FIXED_PAIRS["A1"], (-4.0, 0.3))
        self.assertEqual(ops.FIXED_PAIRS["A5"], (0.0, 0.5))
        self.assertEqual(ops.FIXED_PAIRS["A9"], (4.0, 0.7))

    def test_output_columns_are_minimal(self):
        expected = (
            ("case_id",)
            + tuple(prod.EXPECTED_PARAMS)
            + ("Incidence", "Mach")
        )
        self.assertEqual(ops.OUTPUT_COLUMNS, expected)
        self.assertEqual(len(ops.OUTPUT_COLUMNS), 14)
        # Constant / redundant / metadata-only / renamed columns are dropped.
        for dropped in ("status", "error", "sha256", "size_bytes", "sobol_index",
                        "batch", "path", "split", "SS1", "SS2", "geom_path",
                        "condition_type", "condition_id", "Incidence_deg"):
            self.assertNotIn(dropped, ops.OUTPUT_COLUMNS)

    def test_split_plan_rejects_non_20_percent(self):
        with self.assertRaises(ops.ConditionError):
            ops.SplitPlan("train", 90, 20, sobol_seed=1, pair_seed=2)


class TestSampling(unittest.TestCase):
    def test_sobol_points_unique_and_in_range(self):
        points = ops.sobol_condition_points(512, seed=7)
        self.assertEqual(points.shape, (512, 2))
        self.assertTrue(((points[:, 0] >= -6.0) & (points[:, 0] <= 6.0)).all())
        self.assertTrue(((points[:, 1] >= 0.2) & (points[:, 1] <= 0.8)).all())
        combos = {(float(a), float(b)) for a, b in points}
        self.assertEqual(len(combos), 512)

    def test_sobol_points_avoid_fixed_conditions(self):
        points = ops.sobol_condition_points(1024, seed=8)
        fixed = set(ops.FIXED_PAIRS.values())
        self.assertFalse({(float(a), float(b)) for a, b in points} & fixed)

    def test_sobol_points_depend_on_seed(self):
        a = ops.sobol_condition_points(64, seed=1)
        b = ops.sobol_condition_points(64, seed=1)
        c = ops.sobol_condition_points(64, seed=2)
        self.assertTrue((a == b).all())
        self.assertFalse((a == c).all())

    def test_sobol_points_do_not_cover_only_a_corner(self):
        points = ops.sobol_condition_points(256, seed=3)
        self.assertLess(points[:, 0].mean(), 0.5)
        self.assertGreater(points[:, 0].mean(), -0.5)
        self.assertLess(abs(points[:, 1].mean() - 0.5), 0.05)

    def test_balanced_fixed_counts(self):
        for n_fixed in (18, 3000, 30000):
            rng = np.random.default_rng(0)
            counts = ops.balanced_fixed_counts(n_fixed, rng)
            self.assertEqual(sum(counts.values()), n_fixed)
            self.assertEqual(set(counts), set(ops.FIXED_PAIRS))
            values = list(counts.values())
            self.assertLessEqual(max(values) - min(values), 1)

    def test_balanced_fixed_counts_remainder_is_random(self):
        first = ops.balanced_fixed_counts(30000, np.random.default_rng(1))
        second = ops.balanced_fixed_counts(30000, np.random.default_rng(2))
        self.assertNotEqual(first, second)


class TestAssignment(unittest.TestCase):
    def assignment(self, plan_idx: int = 0):
        plan = SMALL_PLANS[plan_idx]
        return plan, ops.assign_conditions(plan.total, plan)

    def test_every_row_gets_exactly_one_condition(self):
        plan, assignments = self.assignment()
        self.assertEqual(len(assignments), plan.total)
        fixed = [a for a in assignments if a.condition_type == "fixed"]
        sobol = [a for a in assignments if a.condition_type == "sobol"]
        self.assertEqual(len(fixed), plan.fixed)
        self.assertEqual(len(sobol), plan.sobol)
        for a in assignments:
            self.assertGreaterEqual(a.incidence_deg, -6.0)
            self.assertLessEqual(a.incidence_deg, 6.0)
            self.assertGreaterEqual(a.mach, 0.2)
            self.assertLessEqual(a.mach, 0.8)

    def test_fixed_assignment_is_balanced_and_matches_ids(self):
        plan, assignments = self.assignment()
        fixed = [a for a in assignments if a.condition_type == "fixed"]
        counts = {cid: 0 for cid in ops.FIXED_PAIRS}
        for a in fixed:
            counts[a.condition_id] += 1
            self.assertEqual((a.incidence_deg, a.mach),
                             ops.FIXED_PAIRS[a.condition_id])
        self.assertLessEqual(max(counts.values()) - min(counts.values()), 1)

    def test_sobol_combinations_unique_and_disjoint_from_fixed(self):
        _plan, assignments = self.assignment()
        sobol = [a for a in assignments if a.condition_type == "sobol"]
        combos = {(a.incidence_deg, a.mach) for a in sobol}
        self.assertEqual(len(combos), len(sobol))
        self.assertFalse(combos & set(ops.FIXED_PAIRS.values()))
        self.assertEqual(len({a.condition_id for a in sobol}), len(sobol))

    def test_fixed_rows_are_not_taken_in_index_order(self):
        plan, assignments = self.assignment()
        positions = [i for i, a in enumerate(assignments)
                     if a.condition_type == "fixed"]
        self.assertNotEqual(positions, list(range(plan.fixed)))
        self.assertGreater(max(positions), 0.9 * plan.total)
        # The A-ids are not handed out in a sorted block either.
        ids = [assignments[i].condition_id for i in positions]
        self.assertNotEqual(ids, sorted(ids))
        self.assertGreater(len(set(ids[:5])), 1)

    def test_same_seeds_reproduce_the_assignment(self):
        _plan, first = self.assignment()
        _plan, second = self.assignment()
        self.assertEqual(first, second)

    def test_different_seeds_change_the_assignment(self):
        base = SMALL_PLANS[0]
        other = ops.SplitPlan(base.split, base.total, base.fixed,
                              sobol_seed=base.sobol_seed + 1,
                              pair_seed=base.pair_seed + 1)
        a = ops.assign_conditions(base.total, base)
        b = ops.assign_conditions(other.total, other)
        self.assertNotEqual(a, b)

    def test_splits_use_independent_points(self):
        _p0, a = self.assignment(0)
        _p1, b = self.assignment(1)
        combos_a = {(x.incidence_deg, x.mach) for x in a
                    if x.condition_type == "sobol"}
        combos_b = {(x.incidence_deg, x.mach) for x in b
                    if x.condition_type == "sobol"}
        self.assertFalse(combos_a & combos_b)

    def test_row_count_mismatch_is_rejected(self):
        plan = SMALL_PLANS[0]
        with self.assertRaises(ops.ConditionError):
            ops.assign_conditions(plan.total + 5, plan)


class TestEndToEnd(Base):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(ops, "SPLIT_PLANS", SMALL_PLANS)
        patcher.start()
        self.addCleanup(patcher.stop)

    def rewrite(self, path: Path, mutate) -> None:
        header, rows = read_csv(path)
        rows = mutate(rows)
        buf = io.StringIO(newline="")
        writer = csv.DictWriter(buf, fieldnames=list(header))
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
        path.write_text(buf.getvalue(), encoding="utf-8")

    def test_plan_writes_nothing(self):
        code, out, err = run_main(self.argv("--plan"))
        self.assertEqual(code, 0, err)
        self.assertFalse(self.out_dir.exists())
        self.assertIn("no target file exists yet", out)

    def test_execute_writes_valid_tables_then_verify_passes(self):
        self.execute()
        fixed_pairs = set(ops.FIXED_PAIRS.values())
        for plan in SMALL_PLANS:
            target = self.out_dir / plan.out_name
            self.assertTrue(target.is_file())
            header, rows = read_csv(target)
            self.assertEqual(header, ops.OUTPUT_COLUMNS)
            self.assertEqual(len(rows), plan.total)
            values = [(float(row["Incidence"]), float(row["Mach"]))
                      for row in rows]
            n_fixed = sum(1 for pair in values if pair in fixed_pairs)
            self.assertEqual(n_fixed, plan.fixed)
            n_sobol = len(values) - n_fixed
            self.assertEqual(n_sobol, plan.sobol)
            # Sobol combinations are unique, so the whole file has exactly
            # plan.sobol + 9 distinct value pairs.
            self.assertEqual(len(set(values)),
                             plan.sobol + len(ops.FIXED_CONDITIONS))

        code, out, err = run_main(self.argv("--verify"))
        self.assertEqual(code, 0, f"{err}\n{out}")
        self.assertIn("ALL CHECKS PASSED", out)

    def test_rows_keep_manifest_values_and_paths(self):
        self.execute()
        for plan in SMALL_PLANS:
            header, rows = read_csv(self.out_dir / plan.out_name)
            self.assertEqual(header, ops.OUTPUT_COLUMNS)
            _mh, manifest_rows = read_csv(
                self.geom_root / plan.split / ops.MANIFEST_NAME)
            by_id = {row["case_id"]: row for row in manifest_rows}
            self.assertEqual(set(by_id), {row["case_id"] for row in rows})
            for row in rows:
                source = by_id[row["case_id"]]
                for column in ops.GEOMETRY_COLUMNS:
                    self.assertEqual(row[column], source[column])
                # the geometry is never re-created: the referenced file exists
                geom = self.geom_root / plan.split / source["path"]
                self.assertTrue(geom.is_file())
                self.assertEqual(prod._sha256_file(geom), source["sha256"])

    def test_fixed_usage_balanced_in_written_tables(self):
        self.execute()
        for plan in SMALL_PLANS:
            _header, rows = read_csv(self.out_dir / plan.out_name)
            counts: dict = {}
            for row in rows:
                pair = (float(row["Incidence"]), float(row["Mach"]))
                cid = {v: k for k, v in ops.FIXED_PAIRS.items()}.get(pair)
                if cid is None:
                    continue
                counts[cid] = counts.get(cid, 0) + 1
            self.assertEqual(set(counts), set(ops.FIXED_PAIRS))
            self.assertEqual(sum(counts.values()), plan.fixed)
            self.assertLessEqual(max(counts.values()) - min(counts.values()), 1)

    def test_refuses_to_overwrite_existing_csv(self):
        self.out_dir.mkdir(parents=True, exist_ok=True)
        sentinel = self.out_dir / SMALL_PLANS[2].out_name
        sentinel.write_text("SENTINEL\n", encoding="utf-8")
        code, _out, err = run_main(self.argv("--execute"))
        self.assertEqual(code, 2)
        self.assertIn("refusing to overwrite", err)
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "SENTINEL\n")
        self.assertFalse((self.out_dir / SMALL_PLANS[0].out_name).exists())

    def test_overwrite_flag_replaces_deliberately(self):
        self.execute()
        target = self.out_dir / SMALL_PLANS[0].out_name
        before = target.read_bytes()
        code, _out, _err = run_main(self.argv("--execute"))
        self.assertEqual(code, 2)
        self.assertEqual(target.read_bytes(), before)
        code, out, err = run_main(self.argv("--execute", "--overwrite"))
        self.assertEqual(code, 0, f"{err}\n{out}")
        self.assertIn("explicit --overwrite", out)
        # the frozen seeds reproduce byte-identical content
        self.assertEqual(target.read_bytes(), before)

    def test_manifests_and_geometry_untouched(self):
        manifests = [self.geom_root / plan.split / ops.MANIFEST_NAME
                     for plan in SMALL_PLANS]
        before = {path: prod._sha256_file(path) for path in manifests}
        before_files = sorted(str(p) for p in self.geom_root.rglob("*"))
        self.execute()
        for path in manifests:
            self.assertEqual(prod._sha256_file(path), before[path])
        self.assertEqual(sorted(str(p) for p in self.geom_root.rglob("*")),
                         before_files)

    def test_verify_detects_out_of_range_value(self):
        self.execute()
        target = self.out_dir / SMALL_PLANS[0].out_name
        self.rewrite(target,
                     lambda rows: [dict(rows[0], Mach="3.0")] + rows[1:])
        code, out, _err = run_main(self.argv("--verify"))
        self.assertEqual(code, 4)
        self.assertIn("FAIL", out)
        self.assertIn("CHECKS FAILED", out)

    def test_verify_detects_changed_geometry_column(self):
        self.execute()
        target = self.out_dir / SMALL_PLANS[1].out_name
        self.rewrite(target,
                     lambda rows: [dict(rows[0], Xthick="0.999")] + rows[1:])
        code, out, _err = run_main(self.argv("--verify"))
        self.assertEqual(code, 4)
        self.assertIn("CHECKS FAILED", out)

    def test_verify_detects_duplicated_sobol_condition(self):
        self.execute()
        target = self.out_dir / SMALL_PLANS[2].out_name
        _header, rows = read_csv(target)
        fixed_pairs = set(ops.FIXED_PAIRS.values())
        sobol = [i for i, row in enumerate(rows)
                 if (float(row["Incidence"]), float(row["Mach"]))
                 not in fixed_pairs]
        first, second = sobol[0], sobol[1]

        def mutate(current):
            current[second] = dict(
                current[second],
                Incidence=current[first]["Incidence"],
                Mach=current[first]["Mach"])
            return current

        self.rewrite(target, mutate)
        code, out, _err = run_main(self.argv("--verify"))
        self.assertEqual(code, 4)
        self.assertIn("CHECKS FAILED", out)

    def test_verify_requires_existing_files(self):
        code, _out, err = run_main(self.argv("--verify"))
        self.assertEqual(code, 2)
        self.assertIn("missing file", err)

    def test_staging_directory_is_removed(self):
        self.execute()
        leftovers = [p for p in self.out_dir.iterdir()
                     if p.name.startswith(".staging-")]
        self.assertEqual(leftovers, [])
