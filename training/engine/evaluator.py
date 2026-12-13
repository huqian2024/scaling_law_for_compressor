"""Evaluation entry points: grid-level metrics and point-level per-zone metrics.

Point-level evaluation samples the predicted grid at the *original* ``.dat``
nodes (bilinear), so the per-zone numbers are comparable with the raw data but
remain approximate (the grid adapter is a resampling).  Both levels are marked
PROVISIONAL until the global ``E`` is frozen.
"""

from __future__ import annotations

import json
import os
from contextlib import nullcontext
from pathlib import Path
from typing import Mapping, Sequence

import numpy as np
import torch

from ..data import parser
from ..data.schema import FLUID_ZONE_NAMES, extract_fields
from ..models.common import build_condition_tensor
from ..preprocess.grid import sample_grid_bilinear
from .metrics import FieldMetricAccumulator, PointMetricAccumulator


def _autocast(amp: str, device: torch.device):
    if amp == "off" or device.type != "cuda":
        return nullcontext()
    dtype = torch.float16 if amp == "fp16" else torch.bfloat16
    return torch.amp.autocast("cuda", dtype=dtype)


def forward_model(model, params: torch.Tensor, cond: torch.Tensor | None) -> torch.Tensor:
    if hasattr(model, "predict_coeffs"):
        return model.basis.decode(model.predict_coeffs(params))
    return model(params, cond)


@torch.no_grad()
def evaluate_loader(model, loader, *, device: torch.device, normalizer,
                    fields: Sequence[str], criterion, input_kind: str = "image",
                    include_coords: bool = True,
                    grid_coords: np.ndarray | None = None,
                    amp: str = "off",
                    collect_per_case: bool = False,
                    coeff_weight: float = 0.0,
                    field_weight: float = 1.0) -> dict:
    """Masked grid-level metrics over a DataLoader in physical units."""

    model.eval()
    acc = FieldMetricAccumulator(fields)
    coords = None
    if input_kind == "image" and include_coords:
        coords = torch.as_tensor(grid_coords, dtype=torch.float32, device=device)
    total, count = 0.0, 0
    per_case = []
    for batch in loader:
        params = batch["params"].to(device, non_blocking=True)
        target = batch["fields"].to(device, non_blocking=True)
        mask = batch["mask"].to(device, non_blocking=True)
        cond = None
        if input_kind == "image":
            cond = build_condition_tensor(params, mask, coords, include_coords)
        with _autocast(amp, device):
            if hasattr(model, "predict_coeffs"):
                coeff = model.predict_coeffs(params)
                pred = model.basis.decode(coeff)
                loss = field_weight * criterion(pred, target, mask)
                if coeff_weight > 0:
                    loss = loss + coeff_weight * torch.nn.functional.mse_loss(
                        coeff, model.encode(target))
            else:
                pred = model(params, cond)
                loss = criterion(pred, target, mask)
        batch_size = int(params.shape[0])
        total += float(loss.detach().item()) * batch_size
        count += batch_size
        pred_phys = normalizer.denormalize_fields(
            pred.detach().float().cpu().numpy())
        tgt_phys = normalizer.denormalize_fields(
            target.detach().float().cpu().numpy())
        mask_np = mask.detach().cpu().numpy()
        acc.update(pred_phys, tgt_phys, mask_np)
        if collect_per_case:
            for i in range(batch_size):
                case_acc = FieldMetricAccumulator(fields)
                case_acc.update(pred_phys[i:i + 1], tgt_phys[i:i + 1],
                                mask_np[i:i + 1])
                row = {"case_id": batch["case_ids"][i],
                       "split": batch["splits"][i],
                       "index": int(batch["index"][i])}
                result = case_acc.compute()
                row["rel_l2"] = result["rel_l2"]
                row["rmse"] = result["rmse"]
                for field_name, values in result["per_field"].items():
                    row[f"{field_name}_rmse"] = values["rmse"]
                    row[f"{field_name}_rel_l2"] = values["rel_l2"]
                per_case.append(row)
    metrics = acc.compute()
    return {
        "loss": total / max(count, 1),
        "cases": count,
        "metrics": metrics,
        "per_case": per_case,
    }


@torch.no_grad()
def evaluate_points(model, *, manifest, snapshot: Mapping[str, object],
                    cache, normalizer, device: torch.device, split: str,
                    fields: Sequence[str], input_kind: str = "image",
                    include_coords: bool = True,
                    max_cases: int | None = None,
                    amp: str = "off") -> dict:
    """Per-zone metrics on the original ``.dat`` nodes of one split."""

    grid = cache.grid
    model.eval()
    coords = None
    if input_kind == "image" and include_coords:
        coords = torch.as_tensor(grid.coord_channels(), dtype=torch.float32,
                                 device=device)
    index_of = {}
    for i in range(len(cache)):
        case_id, split_name = cache.case_meta(i)
        index_of[(split_name, case_id)] = i
    case_ids = list(snapshot["splits"][split]["case_ids"])
    if max_cases is not None:
        case_ids = case_ids[: int(max_cases)]
    zones = [zone for zone in FLUID_ZONE_NAMES if zone in manifest.zone_rows]
    acc = PointMetricAccumulator(zones, fields)
    processed = 0
    failures = []
    for case_id in case_ids:
        if (split, case_id) not in index_of:
            failures.append({"case_id": case_id, "reason": "not in cache"})
            continue
        sample = cache.get(index_of[(split, case_id)])
        params = torch.from_numpy(
            normalizer.params(sample["params"])[None, ...]).to(device)
        mask = torch.from_numpy(sample["mask"][None, ...]).to(device)
        cond = None
        if input_kind == "image":
            cond = build_condition_tensor(params, mask, coords, include_coords)
        with _autocast(amp, device):
            pred = forward_model(model, params, cond)
        pred_phys = normalizer.denormalize_fields(
            pred.detach().float().cpu().numpy())[0]  # (C,H,W)
        fluid = sample["mask"][0]
        try:
            case = parser.read_case(
                manifest.root, split, case_id, manifest.zone_rows,
                n_columns=manifest.schema.n_columns, layout=manifest.layout,
                data_subdir=manifest.data_subdir,
                filename_template=manifest.filename_template)
        except parser.ParseError as exc:
            failures.append({"case_id": case_id, "reason": str(exc)})
            continue
        for zone in zones:
            if zone not in case:
                continue
            arr = case[zone]
            zy = arr[:, [1, 0]]
            true_values = extract_fields(arr, manifest.schema, manifest.gamma)
            pred_values, inside = sample_grid_bilinear(pred_phys, grid, zy)
            fluid_values, _ = sample_grid_bilinear(fluid, grid, zy)
            valid = inside & (fluid_values.ravel() > 0.5)
            zone_ids = np.full(len(valid), zone, dtype=object)
            acc.update(true_values, pred_values, valid, zone_ids)
        processed += 1
    result = acc.compute()
    result.update({
        "split": split,
        "cases": processed,
        "requested_cases": len(case_ids),
        "failures": failures[:20],
        "note": (
            "Point-level metrics sample the predicted grid at the original "
            ".dat nodes; the grid adapter itself is a resampling. "
            + str(result.get("note", ""))
        ),
    })
    return result


def save_metrics(payload: Mapping[str, object], path: str | Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(dict(payload), indent=2, default=str) + "\n",
                   encoding="utf-8")
    os.replace(tmp, path)
    return path
