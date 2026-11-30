"""End-to-end CLI tests: dry-run, CPU training, resume, evaluate, dev split."""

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

torch = pytest.importorskip("torch")

from training import cli  # noqa: E402
from training.config import load_config  # noqa: E402
from training.data.manifest import build_manifest  # noqa: E402
from training.data.snapshot import resolve_snapshot  # noqa: E402

import helpers  # noqa: E402


def run(argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli.main(argv)
    return code, out.getvalue(), err.getvalue()


class TrainCliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.fixture = helpers.make_flat_fixture(self.root / "flat", n_cases=6)

    def tearDown(self):
        self.tmp.cleanup()

    def _cfg(self, model, name):
        return helpers.write_config(self.root, self.fixture, model=model,
                                    name=name)

    def test_dry_run_resolves_P_without_writing(self):
        for model in ("pca_mlp", "unet", "fno"):
            cfg_path = self._cfg(model, f"dry_{model}")
            code, out, err = run(["train", "--config", str(cfg_path),
                                  "--dry-run"])
            self.assertEqual(code, 0, err)
            self.assertIn("trainable_parameters_P", out)
            self.assertFalse((self.root / "work" / "runs" /
                              f"dry_{model}").exists(), model)

    def test_full_pca_mlp_run_artifacts_and_split_isolation(self):
        cfg_path = self._cfg("pca_mlp", "full_run")
        code, out, err = run(["train", "--config", str(cfg_path)])
        self.assertEqual(code, 0, err)
        run_dir = self.root / "work" / "runs" / "full_run"
        for name in ("config.yaml", "dataset_snapshot.json",
                     "model_info.json", "training_history.csv",
                     "metrics.json", "best.pt", "last.pt",
                     "environment.txt", "git_commit.txt",
                     "trainer_summary.json"):
            self.assertTrue((run_dir / name).is_file(), name)
        self.assertTrue((run_dir / "preprocessing" / "stats.json").is_file())
        self.assertTrue((run_dir / "preprocessing" / "pca.npz").is_file())
        history = (run_dir / "training_history.csv").read_text().splitlines()
        self.assertEqual(len(history), 3)  # header + 2 epochs
        metrics = json.loads((run_dir / "metrics.json").read_text())
        self.assertTrue(metrics["provisional"])
        self.assertEqual(metrics["model_family"], "pca_mlp")
        self.assertEqual(metrics["initialization"], "FROM_SCRATCH")
        self.assertGreater(metrics["trainable_parameters_P"], 0)
        self.assertGreater(metrics["pca_dimension_K"], 0)
        self.assertIsInstance(metrics["val"]["rel_l2"], float)

        cfg = load_config(cfg_path)
        snapshot, _ = resolve_snapshot(build_manifest(cfg), cfg)
        train = set(snapshot["splits"]["train"]["case_ids"])
        val = set(snapshot["splits"]["val"]["case_ids"])
        test = set(snapshot["splits"]["test"]["case_ids"])
        self.assertFalse(train & val)
        self.assertFalse(train & test)
        self.assertFalse(val & test)
        self.assertEqual(metrics["N"], len(train))
        self.assertIsNone(metrics["test"])

    def test_resume_is_labelled_continuation(self):
        cfg_path = self._cfg("pca_mlp", "resume_run")
        code, _, err = run(["train", "--config", str(cfg_path)])
        self.assertEqual(code, 0, err)
        run_dir = self.root / "work" / "runs" / "resume_run"
        before = json.loads((run_dir / "metrics.json").read_text())
        code, _, err = run([
            "train", "--config", str(cfg_path), "--resume",
            str(run_dir / "best.pt"), "--set", "training.max_epochs=3",
        ])
        self.assertEqual(code, 0, err)
        metrics = json.loads((run_dir / "metrics.json").read_text())
        self.assertEqual(metrics["initialization"],
                         "CONTINUED_FROM_CHECKPOINT")
        self.assertEqual(metrics["dataset_snapshot"],
                         before["dataset_snapshot"])
        self.assertEqual(metrics["optimizer_steps"], 6)  # 3 epochs x 2 steps
        self.assertGreaterEqual(metrics["best_epoch"], 1)

    def test_unet_and_fno_run_one_epoch_on_cpu(self):
        for model in ("unet", "fno"):
            cfg_path = self._cfg(model, f"one_epoch_{model}")
            code, _, err = run([
                "train", "--config", str(cfg_path),
                "--set", "training.max_epochs=1",
                "--set", "early_stopping.enabled=false",
            ])
            self.assertEqual(code, 0, err)
            run_dir = self.root / "work" / "runs" / f"one_epoch_{model}"
            self.assertTrue((run_dir / "best.pt").is_file())
            metrics = json.loads((run_dir / "metrics.json").read_text())
            self.assertEqual(metrics["model_family"], model)
            self.assertGreater(metrics["trainable_parameters_P"], 0)

    def test_evaluate_command_writes_metrics(self):
        cfg_path = self._cfg("pca_mlp", "eval_run")
        code, _, err = run(["train", "--config", str(cfg_path)])
        self.assertEqual(code, 0, err)
        run_dir = self.root / "work" / "runs" / "eval_run"
        code, out, err = run([
            "evaluate", "--config", str(cfg_path),
            "--checkpoint", str(run_dir / "best.pt"), "--split", "val",
        ])
        self.assertEqual(code, 0, err)
        out_path = run_dir / "metrics_val.json"
        self.assertTrue(out_path.is_file())
        metrics = json.loads(out_path.read_text())
        self.assertEqual(metrics["split"], "val")
        self.assertTrue(metrics["provisional"])
        self.assertEqual(metrics["checkpoint_initialization"], "FROM_SCRATCH")
        self.assertIn("rel_l2", metrics["metrics"])

    def test_evaluate_never_uses_a_foreign_snapshot(self):
        cfg_a = self._cfg("pca_mlp", "snap_a")
        code, _, err = run(["train", "--config", str(cfg_a)])
        self.assertEqual(code, 0, err)
        # a second config with a different n_train -> different snapshot
        cfg_b_path = self._cfg("pca_mlp", "snap_b")
        cfg_b = load_config(cfg_b_path)
        cfg_b.set("data.n_train", 2)
        from training.config import dump_config

        dump_config(cfg_b, cfg_b_path)
        code, _, err = run([
            "evaluate", "--config", str(cfg_b_path), "--checkpoint",
            str(self.root / "work" / "runs" / "snap_a" / "best.pt"),
        ])
        self.assertEqual(code, cli.EXIT_CLI, err)
        self.assertIn("snapshot", err)

    def test_make_dev_split_writes_explicit_provenance(self):
        cfg_path = self._cfg("pca_mlp", "dev_split")
        out = self.root / "generated_split.json"
        code, _, err = run([
            "make-dev-split", "--config", str(cfg_path), "--out", str(out),
            "--train-ratio", "0.6", "--val-ratio", "0.2", "--force",
        ])
        self.assertEqual(code, 0, err)
        payload = json.loads(out.read_text())
        self.assertEqual(payload["provenance"], "DEVELOPMENT_ONLY")
        self.assertEqual(sum(payload["counts"].values()), 6)
        self.assertEqual(len(payload["splits"]["train"]), 4)

    def test_point_level_metrics_cover_zones(self):
        cfg_path = self._cfg("pca_mlp", "point_run")
        code, _, err = run([
            "train", "--config", str(cfg_path),
            "--set", "evaluation.point_level=true",
            "--set", "evaluation.max_eval_cases=2",
        ])
        self.assertEqual(code, 0, err)
        metrics = json.loads(
            (self.root / "work" / "runs" / "point_run" / "metrics.json").read_text())
        point = metrics["point_level_val"]
        self.assertIsNotNone(point)
        self.assertGreater(point["cases"], 0)
        self.assertIn("domain1", point["per_zone"])
        self.assertIn("main_blade_up", point["per_zone"])
        self.assertGreater(point["per_field"]["mach"]["count"], 0)
        self.assertTrue(point["provisional"])

    def test_make_dev_split_uses_official_10_1_2_ratio(self):
        fixture = helpers.make_flat_fixture(
            self.root / "flat13", n_cases=13, seed=3)
        cfg_path = helpers.write_config(self.root, fixture, name="split13")
        out = self.root / "split_10_1_2.json"
        code, _, err = run([
            "make-dev-split", "--config", str(cfg_path), "--out", str(out),
            "--seed", "3", "--force",
        ])
        self.assertEqual(code, 0, err)
        payload = json.loads(out.read_text())
        self.assertEqual(payload["counts"], {"train": 10, "val": 1, "test": 2})
        self.assertAlmostEqual(payload["ratios"]["train"], 10 / 13)
        self.assertAlmostEqual(payload["ratios"]["val"], 1 / 13)

    def test_second_run_gets_a_fresh_directory(self):
        cfg_path = self._cfg("pca_mlp", "no_overwrite")
        self.assertEqual(run(["train", "--config", str(cfg_path)])[0], 0)
        self.assertEqual(run(["train", "--config", str(cfg_path)])[0], 0)
        base = self.root / "work" / "runs"
        dirs = sorted(p.name for p in base.iterdir() if p.is_dir())
        self.assertIn("no_overwrite", dirs)
        self.assertTrue(any(name.startswith("no_overwrite_") for name in dirs))


if __name__ == "__main__":
    unittest.main()
