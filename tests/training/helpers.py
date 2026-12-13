"""Synthetic, tiny dataset fixtures for the training tests.

Nothing here reads or writes the real repository dataset: every test builds a
self-contained temporary tree with the same structure as the documented CFX
export (7 zones, fixed per-zone row counts, ``(y, z)`` point clouds).
"""

from __future__ import annotations

import csv
import json
from pathlib import Path

import numpy as np
import yaml

# Small stand-ins for the production row counts (same zone names/roles).
SMALL_ZONE_ROWS = {
    "domain1": 12,
    "domain3": 12,
    "main_blade_down": 18,
    "main_blade_inlet": 6,
    "main_blade_outlet": 6,
    "main_blade_skin": 20,
    "main_blade_up": 18,
}
FLUID = ("domain1", "domain3", "main_blade_down", "main_blade_inlet",
         "main_blade_outlet", "main_blade_up")
PARAM_COLUMNS = ("Xthick", "Tmax", "Metal2", "Solidity", "Incidence", "Mach")

# Confirmed real-data contract (docs/TRAINING_DATA_AUDIT.md §3.2): the
# ``*_operating_conditions.csv`` tables carry ``case_id`` + 13 inputs =
# 11 geometry parameters + the two operating conditions.
GEOMETRY_PARAM_COLUMNS = (
    "Xthick", "Tmax", "Metal2", "Solidity", "Metal1", "T1", "T2",
    "Xmean", "K_m", "Ks1", "Ks2", "Incidence", "Mach",
)
# Frozen scheme-A geometry ranges + historical operating-condition ranges.
GEOMETRY_BOUNDS = {
    "Xthick": (0.10, 0.60), "Tmax": (0.025, 0.095), "Metal2": (6.0, 32.0),
    "Solidity": (0.7, 2.5), "Metal1": (48.0, 58.0), "T1": (0.010, 0.018),
    "T2": (0.008, 0.016), "Xmean": (0.06, 0.18), "K_m": (0.10, 0.35),
    "Ks1": (3.0, 7.0), "Ks2": (0.05, 0.20), "Incidence": (-4.0, 4.0),
    "Mach": (0.30, 0.70),
}

# (z0, z1, y0, y1, nz, ny) rectangles; products equal SMALL_ZONE_ROWS.
RECTANGLES = {
    "domain1": (0.60, 1.00, 0.00, 0.50, 4, 3),
    "domain3": (0.00, 0.40, 0.00, 0.50, 4, 3),
    "main_blade_down": (0.20, 0.80, 0.00, 0.25, 6, 3),
    "main_blade_up": (0.20, 0.80, 0.45, 0.70, 6, 3),
    "main_blade_inlet": (0.00, 0.20, 0.25, 0.45, 3, 2),
    "main_blade_outlet": (0.80, 1.00, 0.25, 0.45, 3, 2),
}
SKIN_RECT = (0.30, 0.70, 0.28, 0.42, 20)


def _rect_grid(z0, z1, y0, y1, nz, ny):
    z = np.linspace(z0, z1, nz)
    y = np.linspace(y0, y1, ny)
    zz, yy = np.meshgrid(z, y)
    return zz.ravel(), yy.ravel()


def _rect_perimeter(z0, z1, y0, y1, n):
    t = np.linspace(0.0, 1.0, n, endpoint=False)
    z = np.empty(n)
    y = np.empty(n)
    quarter = n // 4
    for i, ti in enumerate(t):
        side = i // quarter
        local = (i % quarter) / max(quarter, 1)
        if side == 0:
            z[i], y[i] = z0 + (z1 - z0) * local, y0
        elif side == 1:
            z[i], y[i] = z1, y0 + (y1 - y0) * local
        elif side == 2:
            z[i], y[i] = z1 - (z1 - z0) * local, y1
        else:
            z[i], y[i] = z0, y1 - (y1 - y0) * local
    return z, y


def _case_geometry(case_index: int, n_cases: int):
    """Return {zone: (y, z)} with case-dependent (but small) coordinate shifts."""

    scale = 1.0 + 0.01 * case_index
    geometry = {}
    for zone, (z0, z1, y0, y1, nz, ny) in RECTANGLES.items():
        z, y = _rect_grid(z0, z1, y0, y1, nz, ny)
        geometry[zone] = (y * scale, z * scale)
    z, y = _rect_perimeter(*SKIN_RECT)
    geometry["main_blade_skin"] = (y * scale, z * scale)
    return geometry


def _condition_index(columns) -> tuple[int, int]:
    """(Incidence, Mach) column positions for a parameter column tuple."""

    columns = tuple(columns)
    return (columns.index("Incidence"), columns.index("Mach"))


def _fields(y, z, params, schema_id, condition_index: tuple[int, int] = (4, 5)):
    inc_idx, mach_idx = condition_index
    mach_param = float(params[mach_idx])
    inc = float(params[inc_idx])
    wave = np.sin(2.0 * np.pi * z + 0.3 * inc)
    p = 1.0e5 * (1.0 + 0.05 * wave) + 1.0e4 * mach_param
    rho = 1.2 * (1.0 + 0.02 * np.cos(2.0 * np.pi * y))
    vy = 40.0 + 15.0 * wave + 10.0 * mach_param
    vz = 120.0 + 20.0 * np.cos(2.0 * np.pi * z)
    tke = 5.0 + 2.0 * wave ** 2
    mut = 1.0e-4 * (1.0 + wave ** 2)
    mach = np.hypot(vy, vz) / np.sqrt(1.4 * p / rho)
    if schema_id == "cfx8":
        return np.column_stack([y, z, rho, p, tke, vy, vz, mut])
    return np.column_stack([y, z, p, rho, vy, vz, mach])


def _write_dat(path: Path, array: np.ndarray) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    np.savetxt(path, array, fmt="%.10e")


def _params_for(index: int, columns=PARAM_COLUMNS) -> np.ndarray:
    """Deterministic, physically plausible parameter row for fixture case i."""

    if tuple(columns) == GEOMETRY_PARAM_COLUMNS:
        frac = (index % 11) / 10.0
        return np.asarray([lo + (hi - lo) * frac
                           for lo, hi in GEOMETRY_BOUNDS.values()],
                          dtype=np.float64)
    frac = (index % 7) / 6.0
    return np.asarray([
        0.20 + 0.20 * frac,
        0.045 + 0.013 * frac,
        8.0 + 12.0 * frac,
        1.2 + 0.5 * frac,
        -3.0 + 6.0 * frac,
        0.35 + 0.30 * frac,
    ], dtype=np.float64)


def make_flat_fixture(root, n_cases: int = 6, schema: str = "cfx8",
                      seed: int = 7, split_ratios: tuple[float, float] = (0.6, 0.2)) -> dict:
    """One directory per zone + one row-order CSV + a dev split file."""

    root = Path(root)
    ids = [str(i) for i in range(1, n_cases + 1)]
    params = np.stack([_params_for(i) for i in range(1, n_cases + 1)])
    for index, case_id in enumerate(ids):
        geometry = _case_geometry(index, n_cases)
        for zone in SMALL_ZONE_ROWS:
            y, z = geometry[zone]
            arr = _fields(y, z, params[index], schema)
            _write_dat(root / zone / f"blade_sample_{case_id}.dat", arr)
    csv_path = root / "params.csv"
    with open(csv_path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(PARAM_COLUMNS)
        for row in params:
            writer.writerow([f"{value:.16g}" for value in row])
    rng = np.random.default_rng(seed)
    perm = rng.permutation(n_cases)
    n_train = max(1, int(round(n_cases * split_ratios[0])))
    n_val = max(1, int(round(n_cases * split_ratios[1])))
    n_val = min(n_val, n_cases - n_train)
    splits = {
        "train": sorted((ids[i] for i in perm[:n_train]), key=int),
        "val": sorted((ids[i] for i in perm[n_train:n_train + n_val]), key=int),
        "test": sorted((ids[i] for i in perm[n_train + n_val:]), key=int),
    }
    split_path = root / "dev_split.json"
    split_path.write_text(json.dumps({
        "provenance": "DEVELOPMENT_ONLY",
        "seed": seed,
        "splits": splits,
    }, indent=2), encoding="utf-8")
    return {
        "root": root,
        "csv": csv_path,
        "split_file": split_path,
        "ids": ids,
        "params": params,
        "splits": splits,
        "schema": schema,
        "layout": "flat",
    }


def make_cfx_fixture(root, counts: tuple[int, int, int] = (4, 1, 1),
                     schema: str = "cfx8",
                     param_columns=PARAM_COLUMNS,
                     same_ids: bool = False) -> dict:
    """CFX layout: CFX_dat/{split}/{zone}/{case_id}.dat + per-split CSVs.

    ``param_columns`` selects the CSV contract: ``PARAM_COLUMNS`` (6 columns,
    demo pool) or ``GEOMETRY_PARAM_COLUMNS`` (case_id + 13 inputs, real 195k
    data).  ``same_ids=True`` mimics the real three independent Sobol groups,
    where ``case_id`` restarts at G0000001 inside every split.
    """

    columns = tuple(param_columns)
    condition_index = _condition_index(columns)
    root = Path(root)
    csv_paths = {}
    ids_by_split = {}
    counter = 0
    for split, count in zip(("train", "val", "test"), counts):
        ids = []
        rows = []
        for local_index in range(count):
            counter += 1
            case_number = local_index + 1 if same_ids else counter
            case_id = f"G{case_number:07d}"
            ids.append(case_id)
            geometry = _case_geometry(counter % 5, 6)
            params = _params_for(counter, columns)
            for zone in SMALL_ZONE_ROWS:
                y, z = geometry[zone]
                arr = _fields(y, z, params, schema, condition_index)
                _write_dat(root / "CFX_dat" / split / zone / f"{case_id}.dat", arr)
            rows.append([case_id] + [f"{v:.16g}" for v in params])
        csv_path = root / f"{split}_operating_conditions.csv"
        with open(csv_path, "w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            writer.writerow(["case_id"] + list(columns))
            writer.writerows(rows)
        csv_paths[split] = csv_path
        ids_by_split[split] = ids
    return {
        "root": root,
        "csv_paths": csv_paths,
        "ids_by_split": ids_by_split,
        "schema": schema,
        "layout": "cfx",
        "param_columns": columns,
    }


def _deep_merge(base: dict, extra: dict | None) -> dict:
    if not extra:
        return base
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _deep_merge(base[key], value)
        else:
            base[key] = value
    return base


def write_config(tmp_path, fixture: dict, *, model: str = "pca_mlp",
                 name: str = "unit_test", overrides: dict | None = None,
                 training: dict | None = None,
                 evaluation: dict | None = None) -> Path:
    """Write a YAML config that points at ``fixture`` with a tiny grid/model."""

    tmp_path = Path(tmp_path)
    work = tmp_path / "work"
    data = {
        "layout": fixture["layout"],
        "root": str(fixture["root"]),
        "cache_dir": str(work / "cache"),
        "snapshot_dir": str(work / "snapshots"),
        "pin_memory": False,
        "zones": {name: int(count)
                  for name, count in SMALL_ZONE_ROWS.items()},
    }
    if fixture["layout"] == "flat":
        data.update({
            "split_file": str(fixture["split_file"]),
            "case_id": {"regex": r"^\d+$",
                        "filename_template": "blade_sample_{case_id}.dat"},
            "params": {"csv": str(fixture["csv"]), "row_order": True},
        })
    else:
        data.update({
            "data_subdir": "CFX_dat",
            "case_id": {"regex": r"^G\d{7}$",
                        "filename_template": "{case_id}.dat"},
            "params": {"csv_template": "{root}/{split}_operating_conditions.csv",
                       "case_id_column": "case_id"},
        })
    cfg = {
        "experiment": {"name": name, "seed": 3,
                       "initialization": "FROM_SCRATCH"},
        "data": data,
        "preprocess": {
            "grid": {"height": 16, "width": 32, "pad": 0.0},
            "cache": {"format": "h5", "shard_size": 3, "workers": 1,
                      "compression": "lzf"},
            "pca": {"n_components": 4, "max_fit_samples": 4,
                    "random_state": 0},
        },
        "model": {
            "name": model,
            "unet": {"base_channels": 8, "depth": 2, "max_channels": 32},
            "fno": {"hidden_channels": 8, "n_layers": 2, "modes": [4, 6]},
            "pca_mlp": {"hidden_dim": 16, "num_layers": 2},
        },
        "training": {"batch_size": 2, "learning_rate": 0.01,
                     "max_epochs": 2, "num_workers": 0, "amp": "off",
                     "device": "cpu", "optimizer": "adam",
                     "scheduler": "none"},
        "early_stopping": {"enabled": True, "patience": 2,
                           "min_delta": 0.0, "monitor": "val_loss"},
        "checkpoint": {"save_best": True, "save_last": True, "resume": None},
        "evaluation": {"point_level": False, "per_case_csv": True,
                       "max_eval_cases": 4},
        "run": {"dir": str(work / "runs"), "run_name": name,
                "save_plots": False},
    }
    _deep_merge(cfg["training"], training)
    _deep_merge(cfg["evaluation"], evaluation)
    _deep_merge(cfg, overrides)
    path = tmp_path / f"{name}.yaml"
    path.write_text(yaml.safe_dump(cfg, sort_keys=True), encoding="utf-8")
    return path
