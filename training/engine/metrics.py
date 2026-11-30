"""Error metrics.  All values are PROVISIONAL until ``E`` is frozen.

Every metric is masked: invalid grid cells (outside the fluid mask) never
contribute.  Values are computed in *physical* units after denormalisation,
never in the normalised training space.
"""

from __future__ import annotations

from typing import Mapping, Sequence

import numpy as np
import torch

PROVISIONAL_NOTE = (
    "PROVISIONAL: the global error E of the scaling law is not frozen yet; "
    "these metrics are internal diagnostics, not the official E."
)


def masked_mse(pred: torch.Tensor, target: torch.Tensor,
               mask: torch.Tensor) -> torch.Tensor:
    diff = (pred - target) ** 2
    if diff.shape[1] > 1 and mask.shape[1] == 1:
        mask = mask.expand(-1, diff.shape[1], -1, -1)
    return (diff * mask).sum() / mask.sum().clamp_min(1.0)


def masked_mae(pred: torch.Tensor, target: torch.Tensor,
               mask: torch.Tensor) -> torch.Tensor:
    diff = torch.abs(pred - target)
    if diff.shape[1] > 1 and mask.shape[1] == 1:
        mask = mask.expand(-1, diff.shape[1], -1, -1)
    return (diff * mask).sum() / mask.sum().clamp_min(1.0)


def _field_metrics(pred: np.ndarray, target: np.ndarray,
                   mask: np.ndarray) -> dict:
    """``pred/target`` are ``(N, C, H, W)``-flattened to ``(n, C)`` + mask."""

    out = {}
    eps = 1e-12
    for c in range(pred.shape[1]):
        weight = mask
        denom = float(weight.sum())
        if denom <= 0:
            out[c] = {"mae": float("nan"), "rmse": float("nan"),
                      "rel_l2": float("nan"), "count": 0}
            continue
        diff = (pred[:, c] - target[:, c]) * weight
        tgt = target[:, c] * weight
        mae = float(np.abs(diff).sum() / denom)
        rmse = float(np.sqrt((diff ** 2).sum() / denom))
        rel = float(np.sqrt((diff ** 2).sum() / max((tgt ** 2).sum(), eps)))
        out[c] = {"mae": mae, "rmse": rmse, "rel_l2": rel,
                  "count": int(denom)}
    return out


def tensor_field_metrics(pred: torch.Tensor, target: torch.Tensor,
                         mask: torch.Tensor,
                         fields: Sequence[str]) -> dict:
    """Per-field and pooled metrics for a whole split (physical units)."""

    mask_np = mask.detach().cpu().numpy()[:, 0]
    weight = (mask_np > 0.5).reshape(-1).astype(np.float64)
    pred_np = pred.detach().cpu().numpy().astype(np.float64)      # (N,C,H,W)
    target_np = target.detach().cpu().numpy().astype(np.float64)
    C = pred_np.shape[1]
    pred_flat = pred_np.transpose(0, 2, 3, 1).reshape(-1, C)
    tgt_flat = target_np.transpose(0, 2, 3, 1).reshape(-1, C)

    per = _field_metrics(pred_flat, tgt_flat, weight)
    result = {"per_field": {}}
    valid = [c for c in per if per[c]["count"] > 0]
    for c, name in enumerate(fields):
        result["per_field"][name] = per.get(c, {})
    if valid:
        result["mae"] = float(np.mean([per[c]["mae"] for c in valid]))
        result["rmse"] = float(np.mean([per[c]["rmse"] for c in valid]))
        result["rel_l2"] = float(np.mean([per[c]["rel_l2"] for c in valid]))
    else:
        result["mae"] = result["rmse"] = result["rel_l2"] = float("nan")
    result["provisional"] = True
    result["note"] = PROVISIONAL_NOTE
    return result


class FieldMetricAccumulator:
    """Streaming per-field metrics (physical units) without storing predictions."""

    def __init__(self, fields: Sequence[str]):
        self.fields = list(fields)
        C = len(self.fields)
        self.abs_sum = np.zeros(C, dtype=np.float64)
        self.sq_sum = np.zeros(C, dtype=np.float64)
        self.tgt_sq_sum = np.zeros(C, dtype=np.float64)
        self.count = 0.0

    def update(self, pred, target, mask) -> None:
        if isinstance(pred, torch.Tensor):
            pred = pred.detach().cpu().numpy()
        if isinstance(target, torch.Tensor):
            target = target.detach().cpu().numpy()
        if isinstance(mask, torch.Tensor):
            mask = mask.detach().cpu().numpy()
        pred = np.asarray(pred, dtype=np.float64)
        target = np.asarray(target, dtype=np.float64)
        weight = (np.asarray(mask)[:, 0] > 0.5).reshape(-1).astype(np.float64)
        C = pred.shape[1]
        pred_flat = pred.transpose(0, 2, 3, 1).reshape(-1, C)
        tgt_flat = target.transpose(0, 2, 3, 1).reshape(-1, C)
        for c in range(C):
            diff = (pred_flat[:, c] - tgt_flat[:, c]) * weight
            self.abs_sum[c] += float(np.abs(diff).sum())
            self.sq_sum[c] += float((diff ** 2).sum())
            self.tgt_sq_sum[c] += float(((tgt_flat[:, c] * weight) ** 2).sum())
        self.count += float(weight.sum())

    def compute(self) -> dict:
        per = {}
        eps = 1e-12
        for c, name in enumerate(self.fields):
            if self.count <= 0:
                per[name] = {"mae": float("nan"), "rmse": float("nan"),
                             "rel_l2": float("nan"), "count": 0}
                continue
            per[name] = {
                "mae": float(self.abs_sum[c] / self.count),
                "rmse": float(np.sqrt(self.sq_sum[c] / self.count)),
                "rel_l2": float(np.sqrt(self.sq_sum[c]
                                        / max(self.tgt_sq_sum[c], eps))),
                "count": int(self.count),
            }
        valid = [v for v in per.values() if v["count"] > 0]
        return {
            "per_field": per,
            "mae": float(np.mean([v["mae"] for v in valid])) if valid else float("nan"),
            "rmse": float(np.mean([v["rmse"] for v in valid])) if valid else float("nan"),
            "rel_l2": float(np.mean([v["rel_l2"] for v in valid])) if valid else float("nan"),
            "provisional": True,
            "aggregation": "unweighted_mean_over_fields (diagnostic only; not E)",
            "note": PROVISIONAL_NOTE,
        }

def point_metrics(true_values: np.ndarray, pred_values: np.ndarray,
                  valid: np.ndarray, zone_ids: np.ndarray,
                  zones: Sequence[str], fields: Sequence[str]) -> dict:
    """Per-field / per-zone metrics from point samples (physical units)."""

    true_values = np.asarray(true_values, dtype=np.float64)
    pred_values = np.asarray(pred_values, dtype=np.float64)
    valid = np.asarray(valid, dtype=bool)
    zone_ids = np.asarray(zone_ids)
    result = {"per_field": {}, "per_zone": {}, "coverage": {}}
    overall = _field_metrics(pred_values[valid], true_values[valid],
                             np.ones(int(valid.sum())))
    for c, name in enumerate(fields):
        result["per_field"][name] = overall.get(c, {})
    for zone in zones:
        mask = valid & (zone_ids == zone)
        result["coverage"][zone] = float(mask.sum() / max(len(zone_ids), 1))
        per = _field_metrics(pred_values[mask], true_values[mask],
                             np.ones(int(mask.sum())))
        result["per_zone"][zone] = {
            fields[c]: per.get(c, {}) for c in range(len(fields))
        }
    result["provisional"] = True
    result["note"] = PROVISIONAL_NOTE
    return result


class PointMetricAccumulator:
    """Streaming per-field / per-zone metrics for point-level evaluation."""

    def __init__(self, zones: Sequence[str], fields: Sequence[str]):
        self.zones = list(zones)
        self.fields = list(fields)
        n = len(self.zones) * len(self.fields)
        self.abs_sum = np.zeros(n, dtype=np.float64)
        self.sq_sum = np.zeros(n, dtype=np.float64)
        self.tgt_sq_sum = np.zeros(n, dtype=np.float64)
        self.count = np.zeros(n, dtype=np.float64)
        self.total_points = 0

    def update(self, true_values: np.ndarray, pred_values: np.ndarray,
               valid: np.ndarray, zone_ids: np.ndarray) -> None:
        true_values = np.asarray(true_values, dtype=np.float64)
        pred_values = np.asarray(pred_values, dtype=np.float64)
        valid = np.asarray(valid, dtype=bool)
        zone_ids = np.asarray(zone_ids, dtype=object)
        self.total_points += len(valid)
        F = len(self.fields)
        for zi, zone in enumerate(self.zones):
            in_zone = valid & (zone_ids == zone)
            if not in_zone.any():
                continue
            for c in range(F):
                idx = zi * F + c
                diff = pred_values[in_zone, c] - true_values[in_zone, c]
                self.abs_sum[idx] += float(np.abs(diff).sum())
                self.sq_sum[idx] += float((diff ** 2).sum())
                self.tgt_sq_sum[idx] += float((true_values[in_zone, c] ** 2).sum())
                self.count[idx] += float(in_zone.sum())

    def compute(self) -> dict:
        eps = 1e-12
        F = len(self.fields)
        per_field = {}
        for c, name in enumerate(self.fields):
            idx = np.arange(len(self.zones)) * F + c
            count = float(self.count[idx].sum())
            if count <= 0:
                per_field[name] = {"mae": float("nan"), "rmse": float("nan"),
                                   "rel_l2": float("nan"), "count": 0}
                continue
            per_field[name] = {
                "mae": float(self.abs_sum[idx].sum() / count),
                "rmse": float(np.sqrt(self.sq_sum[idx].sum() / count)),
                "rel_l2": float(np.sqrt(self.sq_sum[idx].sum()
                                        / max(self.tgt_sq_sum[idx].sum(), eps))),
                "count": int(count),
            }
        per_zone = {}
        coverage = {}
        for zi, zone in enumerate(self.zones):
            entries = {}
            for c, name in enumerate(self.fields):
                idx = zi * F + c
                count = float(self.count[idx])
                if count <= 0:
                    entries[name] = {"mae": float("nan"), "rmse": float("nan"),
                                     "rel_l2": float("nan"), "count": 0}
                else:
                    entries[name] = {
                        "mae": float(self.abs_sum[idx] / count),
                        "rmse": float(np.sqrt(self.sq_sum[idx] / count)),
                        "rel_l2": float(np.sqrt(self.sq_sum[idx]
                                                / max(self.tgt_sq_sum[idx], eps))),
                        "count": int(count),
                    }
            per_zone[zone] = entries
            coverage[zone] = float(
                self.count[zi * F:(zi + 1) * F].sum() / max(self.total_points, 1))
        valid = [v for v in per_field.values() if v["count"] > 0]
        return {
            "per_field": per_field,
            "per_zone": per_zone,
            "coverage": coverage,
            "mae": float(np.mean([v["mae"] for v in valid])) if valid else float("nan"),
            "rmse": float(np.mean([v["rmse"] for v in valid])) if valid else float("nan"),
            "rel_l2": float(np.mean([v["rel_l2"] for v in valid])) if valid else float("nan"),
            "total_points": int(self.total_points),
            "provisional": True,
            "aggregation": "unweighted_mean_over_fields (diagnostic only; not E)",
            "note": PROVISIONAL_NOTE,
        }

