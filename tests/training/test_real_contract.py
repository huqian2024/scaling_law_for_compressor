"""Regression coverage for the confirmed 195k real-data contract.

The demo pool (``cfx8`` / flat layout / 6 parameters) is covered by
``test_train_cli.py``.  The real data set uses a different, confirmed contract
(``docs/TRAINING_DATA_AUDIT.md`` §3, ``TRAINING GUAIDANCE.md``):

    layout       cfx   -> <root>/CFX_dat/<split>/<zone>/G0000001.dat
    file_schema  cfx7  -> 7 columns: y z p rho v w mach
    parameters   case_id + 13 inputs (11 geometry + Incidence + Mach)
    split        official train:val:test = 10:1:2

These tests pin that contract so ``audit`` / ``prepare`` / ``train`` cannot
regress silently before the real pre-flight run on the data machine.
"""

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import pytest  # noqa: E402

from training import cli  # noqa: E402

import helpers  # noqa: E402

CFX7_COLUMNS = ["y", "z", "p", "rho", "v", "w", "mach"]


def run(argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli.main(argv)
    return code, out.getvalue(), err.getvalue()


class RealContractTest(unittest.TestCase):
    """cfx layout + cfx7 file + 13 input parameters + 10:1:2 split."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.fixture = helpers.make_cfx_fixture(
            self.root / "real", counts=(10, 1, 2), schema="cfx7",
            param_columns=helpers.GEOMETRY_PARAM_COLUMNS)
        self.cfg_path = helpers.write_config(
            self.root, self.fixture, model="pca_mlp", name="real_contract")
        self.work = self.root / "work"

    def tearDown(self):
        self.tmp.cleanup()

    def test_audit_reports_the_confirmed_contract(self):
        json_path = self.root / "audit.json"
        md_path = self.root / "audit.md"
        code, _, err = run([
            "audit", "--config", str(self.cfg_path), "--sample-size", "3",
            "--write", "--json", str(json_path), "--markdown", str(md_path),
        ])
        self.assertEqual(code, 0, err)
        report = json.loads(json_path.read_text(encoding="utf-8"))

        self.assertEqual(report["layout"], "cfx")
        self.assertEqual(report["schema_id"], "cfx7")
        self.assertEqual(report["schema_columns"], CFX7_COLUMNS)
        self.assertEqual(report["params_columns"],
                         list(helpers.GEOMETRY_PARAM_COLUMNS))
        self.assertEqual(report["output_fields"], ["mach"])
        self.assertEqual(report["split_ratio"]["expected"], [10.0, 1.0, 2.0])
        self.assertTrue(report["split_ratio"]["matches_expected"])
        for split, expected in (("train", 10), ("val", 1), ("test", 2)):
            self.assertEqual(report["splits"][split]["ok"], expected, split)
            self.assertEqual(report["splits"][split]["available"], expected, split)
        for key in ("zone_row_counts_match_spec", "all_cases_complete",
                    "no_nonfinite_in_sample", "fluid_zones_present",
                    "skin_zone_present", "split_ratio_matches_expected",
                    "condition_columns_used_as_inputs",
                    "all_training_cases_selected"):
            self.assertTrue(report["checks"][key], key)
        self.assertEqual(report["checks"]["cross_split_overlap"], {})
        self.assertTrue(md_path.is_file())

    def test_prepare_fits_13_input_statistics_from_train_only(self):
        code, _, err = run(["prepare", "--config", str(self.cfg_path)])
        self.assertEqual(code, 0, err)
        stats = sorted(self.work.rglob("stats.json"))
        self.assertEqual(len(stats), 1, stats)
        payload = json.loads(stats[0].read_text(encoding="utf-8"))
        self.assertEqual(payload["fit_samples"], 10)  # train split only
        self.assertEqual(list(payload["params"]["columns"]),
                         list(helpers.GEOMETRY_PARAM_COLUMNS))
        self.assertEqual(len(payload["params"]["mean"]), 13)
        self.assertEqual(len(payload["params"]["std"]), 13)
        self.assertEqual(payload["fields"]["names"], ["mach"])

    def test_pca_mlp_trains_and_evaluates_on_13_inputs(self):
        pytest.importorskip("torch")
        code, _, err = run(["train", "--config", str(self.cfg_path)])
        self.assertEqual(code, 0, err)
        run_dir = self.work / "runs" / "real_contract"
        info = json.loads(
            (run_dir / "model_info.json").read_text(encoding="utf-8"))
        self.assertEqual(info["params_dim"], 13)
        self.assertEqual(info["fields"], ["mach"])
        self.assertGreater(info["trainable_parameters_P"], 0)

        metrics = json.loads(
            (run_dir / "metrics.json").read_text(encoding="utf-8"))
        self.assertEqual(metrics["N"], 10)
        self.assertIsNone(metrics["test"])
        self.assertIsInstance(metrics["val"]["rel_l2"], float)

        code, _, err = run([
            "evaluate", "--config", str(self.cfg_path),
            "--checkpoint", str(run_dir / "best.pt"), "--split", "val",
        ])
        self.assertEqual(code, 0, err)
        evaluated = json.loads(
            (run_dir / "metrics_val.json").read_text(encoding="utf-8"))
        self.assertEqual(evaluated["split"], "val")
        self.assertIn("rel_l2", evaluated["metrics"])


if __name__ == "__main__":
    unittest.main()
