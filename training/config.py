"""YAML experiment configuration: loading, environment expansion, defaults.

The training entry point is configuration driven on purpose: changing the
dataset root, N, model size, seed, learning rate, budget or resume path must
never require editing Python code.

Supported environment expansion in any string value:

    ${VAR}            -> required, raises if unset
    ${VAR:-default}   -> falls back to ``default`` when unset or empty

Relative paths are resolved against the repository root (for output paths) or
against the configuration file's directory (for split files).
"""

from __future__ import annotations

import copy
import os
import re
from pathlib import Path
from typing import Any, Dict, Mapping

REPO_ROOT = Path(__file__).resolve().parent.parent

_ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")

# Defaults keep the interface of the task specification; every value here is
# an *interface default*, never a frozen experiment decision.
DEFAULTS: Dict[str, Any] = {
    "experiment": {
        "name": "baseline",
        "seed": 42,
        "initialization": "FROM_SCRATCH",
        "notes": "",
        "deterministic": False,
    },
    "data": {
        # HPC layout (PDF: ~/code ~/data ~/logs ~/images ~/cache)
        "root": "~/data/cfx_dataset",
        "layout": "cfx",              # cfx | flat
        "data_subdir": "CFX_dat",     # cfx layout only ("" allowed)
        "split_file": None,
        "cache_dir": "~/cache/compressor_ai4s",
        "snapshot_dir": "~/data/compressor_ai4s/snapshots",
        "snapshot_id": None,
        "n_train": None,
        "n_val": None,
        "n_test": None,
        "case_id": {
            "regex": r"^G\d{7}$",
            "filename_template": "{case_id}.dat",
            "sort": "natural",
        },
        "params": {
            "csv": None,              # flat layout: one CSV for all cases
            "csv_template": "{root}/{split}_operating_conditions.csv",
            "case_id_column": None,   # cfx layout: "case_id"
            "param_columns": None,    # None -> auto (all except case_id)
            "row_order": False,       # flat layout: CSV row i <-> sorted id i
            "encoding": "utf-8-sig",
        },
        "file_schema": "auto",        # auto | cfx8 | cfx7
        "gamma": 1.4,
        "zones": None,                # None -> built-in 7-zone spec
        # User decision (2026-11-30): the target quantity of the study is the
        # local Mach number field.  Override in YAML for multi-field runs.
        "output_fields": ["mach"],
        # User decision: official train:val:test = 10:1:2 (195k -> 150k/15k/30k).
        "split_ratio": [10, 1, 2],
        # Operating conditions are ordinary *inputs*; all of them are used for
        # training (no condition-level hold-out).
        "condition_columns": ["Incidence", "Mach"],
        "pin_memory": True,
    },
    "preprocess": {
        "grid": {
            "enabled": True,
            "height": 96,
            "width": 288,
            "pad": 1.0e-3,
            "fill_method": "none",     # none | nearest
            "solid_from_skin": True,
            "skin_polygon_stride": 1,
            "dtype": "float32",
            "bbox_max_cases": None,    # None -> all train cases
        },
        "cache": {
            "format": "h5",            # h5 (chunked) | npy (memmap)
            "shard_size": 2000,
            "compression": "lzf",
            "workers": 8,
            "overwrite": False,
        },
        "normalize": {"eps": 1.0e-8},
        "pca": {
            "n_components": 100,
            "variance_threshold": None,
            "max_fit_samples": 2000,
            "svd_solver": "randomized",
            "random_state": None,      # None -> experiment seed
            "whiten": False,
        },
    },
    "model": {
        "name": "pca_mlp",             # pca_mlp | unet | fno
        "include_coords": True,
        "pca_mlp": {
            "hidden_dim": 256,
            "num_layers": 4,
            "activation": "relu",
            "dropout": 0.0,
            "layer_norm": False,
        },
        "unet": {
            "base_channels": 32,
            "depth": 4,
            "max_channels": 512,
            "norm": "batch",
            "activation": "relu",
            "dropout": 0.0,
            "upsample": "bilinear",
        },
        "fno": {
            "hidden_channels": 32,
            "n_layers": 4,
            "modes": [12, 24],
            "activation": "gelu",
            "domain_padding": 0.0,
        },
    },
    "training": {
        "batch_size": 16,
        "learning_rate": 0.001,
        "weight_decay": 0.0,
        "max_epochs": 200,
        "max_steps": None,
        "grad_accum_steps": 1,
        "grad_clip": None,
        "num_workers": 4,
        "optimizer": "adam",
        "scheduler": "none",           # none | cosine | step | plateau
        "scheduler_kwargs": {},
        "amp": "off",                  # off | bf16 | fp16
        "device": "auto",              # auto | cpu | cuda | cuda:0
        "log_every_n_steps": 0,
        "max_wall_hours": None,
    },
    "loss": {
        "type": "masked_mse",
        "field_weights": None,         # None -> equal weights
        "coeff_weight": 1.0,           # pca_mlp only: PCA-coefficient MSE
        "field_weight": 1.0,           # pca_mlp only: reconstructed-field MSE
    },
    "early_stopping": {
        "enabled": True,
        "patience": 20,
        "min_delta": 0.0,
        "monitor": "val_loss",
    },
    "checkpoint": {
        "save_best": True,
        "save_last": True,
        "resume": None,
        "save_every_epochs": 1,
    },
    "evaluation": {
        "point_level": False,          # per-zone metrics from the raw .dat points
        "per_case_csv": True,
        "max_eval_cases": None,
    },
    "run": {
        "dir": "~/logs/compressor_ai4s/runs",
        "run_name": None,
        "save_plots": True,
    },
}
class ConfigError(ValueError):
    """Raised for an invalid training configuration."""


def _expand_env(value: str) -> str:
    def repl(match: "re.Match[str]") -> str:
        name, default = match.group(1), match.group(2)
        if name in os.environ and os.environ[name] != "":
            return os.environ[name]
        if default is not None:
            return default
        raise ConfigError(
            f"environment variable '{name}' is not set (referenced as "
            f"${{{name}}}); export it or provide a default like ${{{name}:-...}}"
        )

    return _ENV_PATTERN.sub(repl, value)


def _expand_tree(node: Any) -> Any:
    if isinstance(node, str):
        return _expand_env(node)
    if isinstance(node, list):
        return [_expand_tree(item) for item in node]
    if isinstance(node, dict):
        return {key: _expand_tree(val) for key, val in node.items()}
    return node


def _deep_merge(base: Dict[str, Any], override: Mapping[str, Any]) -> Dict[str, Any]:
    out = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, Mapping) and isinstance(out.get(key), Mapping):
            out[key] = _deep_merge(dict(out[key]), value)
        else:
            out[key] = copy.deepcopy(value)
    return out


class _Missing:
    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return "<missing>"


_MISSING = _Missing()


class Config:
    """A resolved configuration with dotted-key access."""

    def __init__(self, data: Dict[str, Any], path: Path | None = None):
        self._data = data
        self.path = Path(path).resolve() if path else None

    # -- mapping helpers ---------------------------------------------------
    def __getitem__(self, key: str) -> Any:
        return self.get(key)

    def __contains__(self, key: str) -> bool:
        try:
            self.get(key)
            return True
        except KeyError:
            return False

    def get(self, key: str, default: Any = _MISSING) -> Any:
        node: Any = self._data
        for part in key.split("."):
            if not isinstance(node, Mapping) or part not in node:
                if default is _MISSING:
                    raise KeyError(f"configuration key not found: {key}")
                return default
            node = node[part]
        return node

    def set(self, key: str, value: Any) -> None:
        parts = key.split(".")
        node = self._data
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = value

    def section(self, key: str) -> Dict[str, Any]:
        value = self.get(key)
        if not isinstance(value, Mapping):
            raise ConfigError(f"configuration section '{key}' must be a mapping")
        return dict(value)

    def as_dict(self) -> Dict[str, Any]:
        return copy.deepcopy(self._data)

    # -- path helpers ------------------------------------------------------
    def resolve_repo_path(self, value: str | os.PathLike[str]) -> Path:
        path = Path(value).expanduser()
        if path.is_absolute():
            return path
        return (REPO_ROOT / path).resolve()

    def resolve_config_path(self, value: str | os.PathLike[str]) -> Path:
        path = Path(value).expanduser()
        if path.is_absolute():
            return path
        base = self.path.parent if self.path else REPO_ROOT
        return (base / path).resolve()

    # -- typed accessors ---------------------------------------------------
    @property
    def experiment_name(self) -> str:
        return str(self.get("experiment.name"))

    @property
    def seed(self) -> int:
        return int(self.get("experiment.seed"))

    @property
    def model_name(self) -> str:
        name = str(self.get("model.name")).strip().lower()
        if name not in ("pca_mlp", "unet", "fno"):
            raise ConfigError(
                f"model.name must be one of pca_mlp/unet/fno, got '{name}'"
            )
        return name

    @property
    def data_root(self) -> Path:
        return self.resolve_repo_path(self.get("data.root"))

    @property
    def cache_dir(self) -> Path:
        return self.resolve_repo_path(self.get("data.cache_dir"))

    @property
    def snapshot_dir(self) -> Path:
        return self.resolve_repo_path(self.get("data.snapshot_dir"))

    @property
    def run_root(self) -> Path:
        return self.resolve_repo_path(self.get("run.dir"))


def load_config(path: str | os.PathLike[str], overrides: Mapping[str, Any] | None = None) -> Config:
    """Load ``path`` + defaults, expand env vars, apply dotted overrides."""

    import yaml  # local import keeps module import cheap for tests

    path = Path(path).expanduser().resolve()
    if not path.is_file():
        raise ConfigError(f"configuration file not found: {path}")
    with open(path, "r", encoding="utf-8") as handle:
        raw = yaml.safe_load(handle) or {}
    if not isinstance(raw, Mapping):
        raise ConfigError(f"{path}: top-level YAML must be a mapping")
    merged = _deep_merge(DEFAULTS, _expand_tree(dict(raw)))
    if overrides:
        flat: Dict[str, Any] = {}
        for key, value in overrides.items():
            parts = key.split(".")
            node = flat
            for part in parts[:-1]:
                node = node.setdefault(part, {})
            node[parts[-1]] = value
        merged = _deep_merge(merged, flat)
    # YAML 1.1 parses an unquoted `amp: off` as boolean False.
    amp = merged.get("training", {}).get("amp")
    if amp is False:
        merged["training"]["amp"] = "off"
    elif amp is True:
        merged["training"]["amp"] = "fp16"
    cfg = Config(merged, path)
    validate_config(cfg)
    return cfg


def validate_config(cfg: Config) -> None:
    """Fail early with actionable messages instead of failing mid-training."""

    if cfg.model_name == "pca_mlp":
        if int(cfg.get("preprocess.pca.n_components")) < 1:
            raise ConfigError("preprocess.pca.n_components must be >= 1")
    if int(cfg.get("training.batch_size")) < 1:
        raise ConfigError("training.batch_size must be >= 1")
    if int(cfg.get("training.max_epochs")) < 1:
        raise ConfigError("training.max_epochs must be >= 1")
    amp = str(cfg.get("training.amp")).lower()
    if amp not in ("off", "bf16", "fp16"):
        raise ConfigError("training.amp must be one of off/bf16/fp16")
    init = str(cfg.get("experiment.initialization")).upper()
    if init not in ("FROM_SCRATCH", "CONTINUED_FROM_CHECKPOINT"):
        raise ConfigError(
            "experiment.initialization must be FROM_SCRATCH or "
            "CONTINUED_FROM_CHECKPOINT"
        )
    layout = str(cfg.get("data.layout")).lower()
    if layout not in ("cfx", "flat"):
        raise ConfigError("data.layout must be 'cfx' or 'flat'")
    if layout == "cfx" and not cfg.get("data.params.case_id_column"):
        raise ConfigError(
            "data.layout=cfx requires data.params.case_id_column (e.g. case_id)"
        )
    if layout == "flat":
        if not cfg.get("data.params.csv"):
            raise ConfigError("data.layout=flat requires data.params.csv")
        if not cfg.get("data.split_file"):
            raise ConfigError(
                "data.layout=flat has no per-split directory, so an explicit "
                "data.split_file is required (never auto-split silently). "
                "Generate a DEVELOPMENT_ONLY split with "
                "`python -m training.cli make-dev-split`."
            )
    if cfg.model_name in ("unet", "pca_mlp") and not bool(
        cfg.get("preprocess.grid.enabled")
    ):
        raise ConfigError(
            f"model.name={cfg.model_name} requires preprocess.grid.enabled=true"
        )
    if str(cfg.get("preprocess.grid.dtype")) not in ("float32", "float16"):
        raise ConfigError("preprocess.grid.dtype must be float32 or float16")
    ratio = cfg.get("data.split_ratio")
    if (not isinstance(ratio, (list, tuple)) or len(ratio) != 3
            or any(float(v) <= 0 for v in ratio)):
        raise ConfigError(
            "data.split_ratio must be a list of three positive numbers, "
            "e.g. [10, 1, 2] (train:val:test)"
        )
    conditions = cfg.get("data.condition_columns")
    if conditions is not None and not isinstance(conditions, (list, tuple)):
        raise ConfigError("data.condition_columns must be a list of column names")


def dump_config(cfg: Config, path: str | os.PathLike[str]) -> None:
    """Write the *resolved* configuration (used inside every run directory)."""

    import yaml

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as handle:
        yaml.safe_dump(cfg.as_dict(), handle, sort_keys=True, allow_unicode=True)
    os.replace(tmp, path)



