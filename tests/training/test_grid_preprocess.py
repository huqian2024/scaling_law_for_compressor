"""Grid adapter, cache, normalisation and PCA tests (no torch required)."""

import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from training.config import load_config  # noqa: E402
from training.data.manifest import build_manifest  # noqa: E402
from training.data.snapshot import resolve_snapshot  # noqa: E402
from training.preprocess.cache import build_grid_cache  # noqa: E402
from training.preprocess.grid import sample_grid_bilinear  # noqa: E402
from training.preprocess.normalize import (Normalizer, compute_stats,  # noqa: E402
                                           load_stats, save_stats)
from training.preprocess.pca import (fit_pca, is_compatible, load_pca,  # noqa: E402
                                     save_pca)

import helpers  # noqa: E402


class GridCachePreprocessTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _pipeline(self, fixture=None, **kwargs):
        fixture = fixture or helpers.make_flat_fixture(
            self.root / "flat", n_cases=6)
        cfg = load_config(helpers.write_config(self.root, fixture, **kwargs))
        manifest = build_manifest(cfg)
        snapshot, _ = resolve_snapshot(manifest, cfg)
        cache = build_grid_cache(cfg, manifest, snapshot)
        return cfg, manifest, snapshot, cache

    def test_cache_shapes_masks_and_splits(self):
        _, _, snapshot, cache = self._pipeline()
        self.assertEqual(len(cache), 6)
        sample = cache.get(0)
        self.assertEqual(sample["fields"].shape, (1, 16, 32))
        self.assertEqual(sample["mask"].shape, (1, 16, 32))
        self.assertTrue(set(np.unique(sample["mask"])) <= {0.0, 1.0})
        self.assertGreater(sample["mask"].mean(), 0.05)
        self.assertEqual(sample["fields"].dtype, np.float32)
        self.assertEqual(cache.indices_for_split("train").size,
                         snapshot["splits"]["train"]["selected"])

    def test_bbox_uses_training_split_only(self):
        fixture = helpers.make_flat_fixture(self.root / "flat", n_cases=6)
        # push non-training coordinates far away
        for split in ("val", "test"):
            for case_id in fixture["splits"][split]:
                for zone in helpers.SMALL_ZONE_ROWS:
                    path = fixture["root"] / zone / f"blade_sample_{case_id}.dat"
                    arr = np.loadtxt(path)
                    arr[:, 0] += 100.0
                    arr[:, 1] += 100.0
                    np.savetxt(path, arr, fmt="%.10e")
        cfg, manifest, snapshot, cache = self._pipeline(fixture)
        bbox = cache.grid.bbox
        self.assertLess(bbox[1], 2.0)   # zmax from train only
        self.assertLess(bbox[3], 2.0)   # ymax from train only
        self.assertEqual(cache.index["bbox_info"]["source_split"], "train")

    def test_cache_reuse_and_force_rebuild(self):
        cfg, manifest, snapshot, cache = self._pipeline()
        index_path = cache.cache_dir / "index.json"
        before = index_path.stat().st_mtime_ns
        reused = build_grid_cache(cfg, manifest, snapshot, force=False)
        self.assertEqual(reused.cache_dir, cache.cache_dir)
        self.assertEqual(len(reused), len(cache))
        self.assertEqual(before, index_path.stat().st_mtime_ns)
        rebuilt = build_grid_cache(cfg, manifest, snapshot, force=True)
        self.assertEqual(len(rebuilt), len(cache))

    def test_bilinear_sampling_at_grid_nodes(self):
        _, _, _, cache = self._pipeline()
        sample = cache.get(0)
        grid = cache.grid
        z = grid.zvec[[3, 10]]
        y = grid.yvec[[2, 7]]
        zy = np.asarray([[z[0], y[0]], [z[1], y[1]]])
        values, valid = sample_grid_bilinear(sample["fields"], grid, zy)
        self.assertTrue(valid.all())
        np.testing.assert_allclose(values[0], sample["fields"][:, 2, 3],
                                   rtol=1e-5, atol=1e-5)
        np.testing.assert_allclose(values[1], sample["fields"][:, 7, 10],
                                   rtol=1e-5, atol=1e-5)
        _, valid_out = sample_grid_bilinear(
            sample["fields"], grid, np.asarray([[1e6, 1e6]]))
        self.assertFalse(valid_out[0])

    def test_normalisation_uses_training_cases_only(self):
        import hashlib

        _, _, snapshot, cache = self._pipeline()
        train_indices = cache.indices_for_split("train")
        stats = compute_stats(cache, train_indices)
        self.assertEqual(stats["fit_samples"], len(train_indices))
        expected = np.mean([cache.get(i)["params"] for i in train_indices],
                           axis=0)
        np.testing.assert_allclose(stats["params"]["mean"], expected, rtol=1e-5)
        train_ids = sorted((cache.case_meta(i)[0] for i in train_indices), key=int)
        expected_hash = hashlib.sha256(
            "\n".join(train_ids).encode()).hexdigest()[:32]
        self.assertEqual(stats["fit_case_ids_sha256"], expected_hash)
        normalizer = Normalizer(stats)
        params = normalizer.params(cache.get(train_indices[0])["params"])
        self.assertLess(float(np.abs(params).max()), 10.0)
        path = self.root / "stats.json"
        save_stats(stats, path)
        self.assertEqual(load_stats(path)["fit_samples"], stats["fit_samples"])

    def test_pca_fits_training_only_and_roundtrips(self):
        _, _, snapshot, cache = self._pipeline()
        train_indices = cache.indices_for_split("train")
        stats = compute_stats(cache, train_indices)
        normalizer = Normalizer(stats)
        artifacts = fit_pca(cache, train_indices, normalizer,
                            n_components=3, max_fit_samples=4, random_state=0)
        self.assertEqual(artifacts["components"].shape,
                         (3, cache.channels * 16 * 32))
        meta = artifacts["meta"]
        self.assertEqual(meta["snapshot_id"], snapshot["snapshot_id"])
        self.assertEqual(meta["fit_samples"], 4)
        path = self.root / "pca.npz"
        save_pca(artifacts, path)
        model = load_pca(path)
        self.assertEqual(model.n_components, 3)
        flat = normalizer.normalize_fields(
            cache.get(train_indices[0])["fields"]).ravel()
        recovered = model.inverse(model.transform(flat))
        self.assertEqual(recovered.shape, flat.shape)
        self.assertTrue(np.isfinite(recovered).all())
        self.assertTrue(is_compatible(model, cache, stats))
        broken = model.meta.copy()
        broken["snapshot_id"] = "different"
        model.meta = broken
        self.assertFalse(is_compatible(model, cache, stats))


if __name__ == "__main__":
    unittest.main()
