"""Model families and the configuration-driven factory.

All models share ``forward(params, cond)``: ``params`` is ``(B, D)`` and
``cond`` is the conditioned image ``(B, 1 + 2*include_coords + D, H, W)``.
The PCA+MLP model ignores ``cond``; U-Net/FNO ignore ``params`` (already
embedded in ``cond``) but keep the uniform signature so the trainer is shared.
"""

from __future__ import annotations

from typing import Mapping

import torch.nn as nn

from ..config import Config
from .common import count_trainable_parameters, describe_architecture
from .fno import FNO2d, build_fno
from .pca_mlp import PCAMLPPredictor, build_pca_mlp
from .unet import UNet2d, build_unet

MODEL_FAMILIES = ("pca_mlp", "unet", "fno")


def model_input_kind(name: str) -> str:
    return "params" if name == "pca_mlp" else "image"


def build_model(cfg: Config, *, params_dim: int, field_channels: int,
                height: int, width: int, pca_model=None
                ) -> tuple[nn.Module, dict]:
    """Instantiate the configured family and return ``(model, info)``."""

    name = cfg.model_name
    include_coords = bool(cfg.get("model.include_coords"))
    cond_channels = 1 + (2 if include_coords else 0) + int(params_dim)
    info: dict = {
        "model_family": name,
        "input_kind": model_input_kind(name),
        "params_dim": int(params_dim),
        "field_channels": int(field_channels),
        "grid_height": int(height),
        "grid_width": int(width),
        "include_coords": include_coords,
        "cond_channels": cond_channels,
        "fields": [],
    }

    if name == "pca_mlp":
        if pca_model is None:
            raise ValueError("pca_mlp requires a fitted PCA model")
        model, extra = build_pca_mlp(cfg.section("model.pca_mlp"),
                                     params_dim=params_dim,
                                     pca_model=pca_model)
        model: nn.Module = model
        info.update(extra)
        # Scaling-law P counts the MLP only (PCA is preprocessing).
        info["trainable_parameters_P"] = count_trainable_parameters(model.mlp)
        info["trainable_parameters_total"] = count_trainable_parameters(model)
        info["pca_dimension_K"] = int(pca_model.n_components)
    elif name == "unet":
        model, extra = build_unet(cfg.section("model.unet"),
                                  in_channels=cond_channels,
                                  out_channels=field_channels)
        info.update(extra)
        info.update(describe_architecture(model))
        info["pca_dimension_K"] = None
    elif name == "fno":
        model, extra = build_fno(cfg.section("model.fno"),
                                 in_channels=cond_channels,
                                 out_channels=field_channels,
                                 height=height, width=width)
        info.update(extra)
        info.update(describe_architecture(model))
        info["pca_dimension_K"] = None
    else:  # pragma: no cover - config validation already blocks this
        raise ValueError(f"unknown model family '{name}'")
    return model, info


__all__ = [
    "MODEL_FAMILIES",
    "FNO2d",
    "PCAMLPPredictor",
    "UNet2d",
    "build_model",
    "model_input_kind",
]
