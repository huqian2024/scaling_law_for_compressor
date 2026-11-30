"""Shared model utilities: activations, conditioning channels, P counting."""

from __future__ import annotations

from typing import Mapping

import torch
import torch.nn as nn


def get_activation(name: str) -> nn.Module:
    name = str(name).lower()
    if name == "relu":
        return nn.ReLU(inplace=True)
    if name == "gelu":
        return nn.GELU()
    if name == "silu" or name == "swish":
        return nn.SiLU(inplace=True)
    if name == "tanh":
        return nn.Tanh()
    if name == "leaky_relu":
        return nn.LeakyReLU(0.1, inplace=True)
    raise ValueError(f"unknown activation '{name}'")


def count_trainable_parameters(model: nn.Module) -> int:
    return int(sum(p.numel() for p in model.parameters() if p.requires_grad))


def build_condition_tensor(params: torch.Tensor, mask: torch.Tensor,
                           coords: torch.Tensor | None,
                           include_coords: bool = True) -> torch.Tensor:
    """Build the conditioned image input ``[mask, (coords), params...]``.

    ``params`` is ``(B, D)``, ``mask`` is ``(B, 1, H, W)`` and ``coords`` is the
    shared ``(2, H, W)`` grid in [0, 1].
    """

    if params.ndim != 2:
        raise ValueError(f"params must be (B, D), got {tuple(params.shape)}")
    if mask.ndim != 4 or mask.shape[1] != 1:
        raise ValueError(f"mask must be (B, 1, H, W), got {tuple(mask.shape)}")
    batch, _, height, width = mask.shape
    channels = [mask]
    if include_coords:
        if coords is None:
            raise ValueError("include_coords=True requires coordinate channels")
        if coords.shape != (2, height, width):
            raise ValueError(
                f"coords must be (2, {height}, {width}), got {tuple(coords.shape)}"
            )
        channels.append(coords.unsqueeze(0).expand(batch, -1, -1, -1))
    channels.append(params.reshape(batch, params.shape[1], 1, 1).expand(
        -1, -1, height, width))
    return torch.cat(channels, dim=1)


def describe_architecture(model: nn.Module, extra: Mapping | None = None) -> dict:
    info = {
        "class": type(model).__name__,
        "trainable_parameters_P": count_trainable_parameters(model),
        "total_parameters": int(sum(p.numel() for p in model.parameters())),
    }
    if extra:
        info.update(dict(extra))
    return info
