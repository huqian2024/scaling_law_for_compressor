"""Model forward/backward, P counting, metrics, checkpoint tests."""

import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import pytest  # noqa: E402

torch = pytest.importorskip("torch")

from training.config import load_config  # noqa: E402
from training.engine.checkpoint import (capture_rng_state,  # noqa: E402
                                        load_checkpoint, restore_rng_state,
                                        save_checkpoint)
from training.engine.losses import MaskedMSELoss  # noqa: E402
from training.engine.metrics import (FieldMetricAccumulator,  # noqa: E402
                                     PointMetricAccumulator, masked_mse,
                                     tensor_field_metrics)
from training.engine.trainer import EarlyStopper  # noqa: E402
from training.models import build_model  # noqa: E402
from training.preprocess.pca import PCAModel  # noqa: E402

import helpers  # noqa: E402


def fake_pca(channels=5, height=16, width=32, k=3):
    rng = np.random.default_rng(0)
    components = rng.normal(size=(k, channels * height * width)).astype(np.float32)
    meta = {
        "version": "pca_v1",
        "snapshot_id": "snap_test",
        "fields": ["p", "rho", "vy", "vz", "mach"][:channels],
        "channels": channels,
        "height": height,
        "width": width,
        "dimension": channels * height * width,
        "n_components": k,
        "fit_samples": 4,
        "normalize_version": "norm_v1",
    }
    return PCAModel(components=components,
                    mean=np.zeros(channels * height * width, np.float32),
                    whiten_scale=np.ones(k, np.float32),
                    explained_variance=np.ones(k, np.float32),
                    explained_variance_ratio=np.ones(k, np.float32),
                    meta=meta)


class ModelMetricsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.fixture = helpers.make_flat_fixture(self.root / "flat", n_cases=6)

    def tearDown(self):
        self.tmp.cleanup()

    def _cfg(self, model):
        return load_config(helpers.write_config(
            self.root, self.fixture, model=model, name=f"cfg_{model}"))

    def test_three_models_forward_backward_and_P(self):
        params = torch.randn(2, 6)
        mask = torch.ones(2, 1, 16, 32)
        cond = torch.randn(2, 1 + 2 + 6, 16, 32)
        criterion = MaskedMSELoss()
        pca = fake_pca()
        for name in ("pca_mlp", "unet", "fno"):
            cfg = self._cfg(name)
            model, info = build_model(
                cfg, params_dim=6, field_channels=5, height=16, width=32,
                pca_model=pca if name == "pca_mlp" else None)
            out = model(params, cond)
            self.assertEqual(tuple(out.shape), (2, 5, 16, 32), name)
            target = torch.zeros_like(out)
            loss = criterion(out, target, mask)
            self.assertTrue(torch.isfinite(loss).item(), name)
            loss.backward()
            grads = [p.grad for p in model.parameters() if p.requires_grad]
            self.assertTrue(any(g is not None and torch.isfinite(g).all()
                                for g in grads), name)
            self.assertGreater(info["trainable_parameters_P"], 0)

    def test_pca_P_excludes_the_basis(self):
        cfg = self._cfg("pca_mlp")
        model, info = build_model(cfg, params_dim=6, field_channels=5,
                                  height=16, width=32, pca_model=fake_pca())
        mlp_only = sum(p.numel() for p in model.mlp.parameters())
        basis = sum(p.numel() for p in model.basis.parameters())
        self.assertEqual(info["trainable_parameters_P"], mlp_only)
        self.assertEqual(basis, 0)
        self.assertEqual(info["pca_dimension_K"], 3)

    def test_P_grows_with_width(self):
        cfg = self._cfg("pca_mlp")
        _, info_small = build_model(
            cfg, params_dim=6, field_channels=5, height=16, width=32,
            pca_model=fake_pca())
        cfg.set("model.pca_mlp.hidden_dim", 64)
        _, info_large = build_model(
            cfg, params_dim=6, field_channels=5, height=16, width=32,
            pca_model=fake_pca())
        self.assertGreater(info_large["trainable_parameters_P"],
                           info_small["trainable_parameters_P"])

    def test_masked_loss_and_metrics_are_exact(self):
        pred = torch.zeros(1, 2, 2, 2)
        target = torch.ones(1, 2, 2, 2)
        mask = torch.ones(1, 1, 2, 2)
        self.assertAlmostEqual(float(masked_mse(pred, target, mask)), 1.0)
        metrics = tensor_field_metrics(pred, target, mask, ["a", "b"])
        self.assertAlmostEqual(metrics["mae"], 1.0)
        self.assertAlmostEqual(metrics["rmse"], 1.0)
        self.assertAlmostEqual(metrics["rel_l2"], 1.0)
        self.assertTrue(metrics["provisional"])
        self.assertEqual(metrics["per_field"]["a"]["count"], 4)

        acc = FieldMetricAccumulator(["a", "b"])
        acc.update(pred.numpy(), target.numpy(), mask.numpy())
        self.assertAlmostEqual(acc.compute()["mae"], 1.0)

    def test_point_metrics_accumulator_is_per_zone(self):
        true = np.asarray([[1.0], [2.0], [3.0], [4.0]])
        pred = true + 1.0
        valid = np.asarray([True, True, True, False])
        zones = np.asarray(["z1", "z2", "z1", "z2"], dtype=object)
        acc = PointMetricAccumulator(["z1", "z2"], ["f"])
        acc.update(true, pred, valid, zones)
        result = acc.compute()
        self.assertAlmostEqual(result["per_zone"]["z1"]["f"]["mae"], 1.0)
        self.assertAlmostEqual(result["per_zone"]["z2"]["f"]["mae"], 1.0)
        self.assertAlmostEqual(result["per_zone"]["z2"]["f"]["rel_l2"], 0.5)
        self.assertAlmostEqual(result["coverage"]["z1"], 0.5)
        self.assertAlmostEqual(result["coverage"]["z2"], 0.25)
        self.assertEqual(result["total_points"], 4)

    def test_early_stopper_patience(self):
        stopper = EarlyStopper(enabled=True, patience=2, min_delta=0.0)
        self.assertTrue(stopper.step(1.0)[0])
        self.assertFalse(stopper.step(1.0)[1])
        self.assertTrue(stopper.step(1.0)[1])
        self.assertTrue(stopper.step(0.5)[0])

    def test_checkpoint_roundtrip_and_rng(self):
        cfg = self._cfg("pca_mlp")
        model, info = build_model(cfg, params_dim=6, field_channels=5,
                                  height=16, width=32, pca_model=fake_pca())
        optimizer = torch.optim.Adam(model.parameters(), lr=1e-3)
        torch.manual_seed(11)
        state = capture_rng_state()
        expected = torch.rand(3)
        path = self.root / "ckpt.pt"
        save_checkpoint(path, model=model, optimizer=optimizer, epoch=4,
                        global_step=9, best_val=0.5, best_epoch=3,
                        config=cfg.as_dict(), snapshot_id="snap_test",
                        preprocess_version="v", model_info=info,
                        history=[{"epoch": 1}],
                        initialization="FROM_SCRATCH")
        torch.manual_seed(999)
        restore_rng_state(state)
        np.testing.assert_allclose(torch.rand(3).numpy(), expected.numpy())
        payload = load_checkpoint(path)
        self.assertEqual(payload["epoch"], 4)
        self.assertEqual(payload["global_step"], 9)
        self.assertEqual(payload["snapshot_id"], "snap_test")
        self.assertEqual(payload["initialization"], "FROM_SCRATCH")
        self.assertEqual(payload["best_epoch"], 3)
        for key, value in model.state_dict().items():
            torch.testing.assert_close(payload["model_state"][key], value)


if __name__ == "__main__":
    unittest.main()
