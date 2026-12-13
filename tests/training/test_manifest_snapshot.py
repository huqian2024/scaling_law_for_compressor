"""Manifest + snapshot tests (identity, split isolation, prefix selection)."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from training.config import load_config  # noqa: E402
from training.data.manifest import (ManifestError, build_manifest,  # noqa: E402
                                    load_split_file)
from training.data.snapshot import (build_snapshot, load_snapshot,  # noqa: E402
                                    resolve_snapshot, select_ids,
                                    snapshot_case_ids, write_snapshot)
from training.data.validation import audit_dataset  # noqa: E402

import helpers  # noqa: E402


class ManifestSnapshotTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _config(self, fixture, **kwargs):
        return load_config(helpers.write_config(self.root, fixture, **kwargs))

    def test_flat_manifest_joins_parameters_by_row_order(self):
        fixture = helpers.make_flat_fixture(self.root / "flat", n_cases=6)
        manifest = build_manifest(self._config(fixture))
        self.assertEqual(manifest.schema.schema_id, "cfx8")
        self.assertEqual(manifest.identity_scope, "case_id")
        self.assertEqual(tuple(manifest.schema.output_fields), ("mach",))
        self.assertEqual(list(manifest.params_columns), list(helpers.PARAM_COLUMNS))
        train = manifest.records_for("train")
        self.assertTrue(all(record.status == "ok" for record in train))
        # row-order mapping: case id "1" -> CSV row 1
        np.testing.assert_allclose(train[0].params, fixture["params"][0])

    def test_cfx_manifest_and_identity(self):
        fixture = helpers.make_cfx_fixture(self.root / "cfx", counts=(3, 1, 1))
        manifest = build_manifest(self._config(fixture))
        self.assertEqual(manifest.case_ids("train"),
                         ["G0000001", "G0000002", "G0000003"])
        self.assertEqual(manifest.case_ids("test"), ["G0000005"])
        self.assertEqual(manifest.overlaps(), {})

    def test_cfx_same_case_id_across_groups_is_not_leakage(self):
        fixture = helpers.make_cfx_fixture(
            self.root / "cfx_same", counts=(2, 1, 1), same_ids=True)
        manifest = build_manifest(self._config(fixture))
        self.assertEqual(manifest.identity_scope, "split+case_id")
        self.assertEqual(manifest.overlaps(), {})
        self.assertEqual(manifest.case_ids("train"),
                         ["G0000001", "G0000002"])
        self.assertEqual(manifest.case_ids("val"), ["G0000001"])
        self.assertEqual(manifest.case_ids("test"), ["G0000001"])

    def test_cross_split_overlap_is_rejected(self):
        fixture = helpers.make_flat_fixture(self.root / "flat", n_cases=6)
        split = json.loads(Path(fixture["split_file"]).read_text())
        duplicate = split["splits"]["train"][0]
        split["splits"]["val"] = [duplicate] + split["splits"]["val"]
        bad = self.root / "bad_split.json"
        bad.write_text(json.dumps(split), encoding="utf-8")
        cfg = load_config(helpers.write_config(
            self.root, fixture,
            overrides={"data": {"split_file": str(bad)}}))
        with self.assertRaises(ManifestError):
            build_manifest(cfg)

    def test_missing_split_file_is_rejected(self):
        fixture = helpers.make_flat_fixture(self.root / "flat", n_cases=6)
        path = helpers.write_config(self.root, fixture)
        from training.config import ConfigError

        with self.assertRaises(ConfigError):
            load_config(path, {"data.split_file": None})

    def test_incomplete_case_is_excluded_from_selection(self):
        fixture = helpers.make_flat_fixture(self.root / "flat", n_cases=6)
        train_ids = fixture["splits"]["train"]
        victim = train_ids[0]
        (fixture["root"] / "domain3" /
         f"blade_sample_{victim}.dat").unlink()
        manifest = build_manifest(self._config(fixture))
        record = manifest.get("train", victim)
        self.assertEqual(record.status, "incomplete")
        self.assertTrue(any("missing:domain3" in i for i in record.issues))
        selected, excluded = select_ids(manifest, "train", None)
        self.assertNotIn(victim, selected)
        self.assertEqual(excluded, 1)

    def test_snapshot_prefix_selection_and_determinism(self):
        fixture = helpers.make_flat_fixture(self.root / "flat", n_cases=6)
        cfg = self._config(fixture, overrides={"data": {"n_train": 2}})
        manifest = build_manifest(cfg)
        snapshot = build_snapshot(manifest, cfg)
        self.assertEqual(snapshot["splits"]["train"]["selected"], 2)
        # prefix of the natural-sorted complete ids
        self.assertEqual(snapshot_case_ids(snapshot, "train"),
                         manifest.case_ids("train")[:2])
        again = build_snapshot(manifest, cfg)
        self.assertEqual(snapshot["snapshot_id"], again["snapshot_id"])
        self.assertEqual(load_split_file(fixture["split_file"])[1]["provenance"],
                         "DEVELOPMENT_ONLY")

    def test_snapshot_write_is_append_only(self):
        fixture = helpers.make_flat_fixture(self.root / "flat", n_cases=6)
        cfg = self._config(fixture)
        manifest = build_manifest(cfg)
        snapshot, path = resolve_snapshot(manifest, cfg)
        self.assertTrue(path.is_file())
        before = path.read_text()
        # a second write with identical content must not modify the file
        write_snapshot(snapshot, cfg.snapshot_dir)
        self.assertEqual(before, path.read_text())
        loaded = load_snapshot(snapshot["snapshot_id"], cfg.snapshot_dir)
        self.assertEqual(loaded["snapshot_id"], snapshot["snapshot_id"])
        self.assertEqual(
            snapshot_case_ids(loaded, "val"),
            fixture["splits"]["val"])

    def test_snapshot_records_train_only_parameters(self):
        fixture = helpers.make_flat_fixture(self.root / "flat", n_cases=6)
        cfg = self._config(fixture)
        manifest = build_manifest(cfg)
        snapshot = build_snapshot(manifest, cfg)
        train = manifest.param_matrix("train")
        self.assertAlmostEqual(snapshot["splits"]["train"]["params"]["mean"][0],
                               float(train[:, 0].mean()))
        self.assertEqual(snapshot["split_ratio"], [10.0, 1.0, 2.0])
        self.assertEqual(snapshot["condition_columns"], ["Incidence", "Mach"])

    def test_audit_reports_10_1_2_ratio_and_condition_inputs(self):
        fixture = helpers.make_flat_fixture(
            self.root / "flat13", n_cases=13, seed=1,
            split_ratios=(10 / 13, 1 / 13))
        cfg = self._config(fixture)
        report = audit_dataset(cfg, sample_size=1)
        self.assertEqual({split: len(fixture["splits"][split])
                          for split in fixture["splits"]},
                         {"train": 10, "val": 1, "test": 2})
        self.assertTrue(report["checks"]["split_ratio_matches_expected"])
        self.assertTrue(report["checks"]["condition_columns_used_as_inputs"])
        self.assertTrue(report["checks"]["all_training_cases_selected"])
        self.assertTrue(report["conditions"]["Incidence"]["used_as_inputs"])
        self.assertTrue(report["conditions"]["Mach"]["used_as_inputs"])
        self.assertAlmostEqual(
            sum(report["split_ratio"]["available_normalized"]), 1.0)


if __name__ == "__main__":
    unittest.main()
