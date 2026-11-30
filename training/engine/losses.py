"""Loss functions shared by the training loop (masked, normalised space)."""

from __future__ import annotations

from typing import Mapping, Sequence

import torch
import torch.nn as nn


class MaskedMSELoss(nn.Module):
    """Mean squared error over valid (fluid) grid cells only."""

    def __init__(self, field_weights: Sequence[float] | None = None):
        super().__init__()
        if field_weights is not None:
            weights = torch.as_tensor(field_weights, dtype=torch.float32)
            self.register_buffer("field_weights", weights)
        else:
            self.field_weights = None

    def forward(self, pred: torch.Tensor, target: torch.Tensor,
                mask: torch.Tensor) -> torch.Tensor:
        diff = (pred - target) ** 2
        weight = mask
        if diff.shape[1] > 1 and mask.shape[1] == 1:
            weight = mask.expand(-1, diff.shape[1], -1, -1)
        if self.field_weights is not None:
            if self.field_weights.numel() != diff.shape[1]:
                raise ValueError(
                    f"loss.field_weights has {self.field_weights.numel()} "
                    f"entries but the model outputs {diff.shape[1]} fields"
                )
            view = (1, -1) + (1,) * (diff.ndim - 2)
            diff = diff * self.field_weights.to(diff.device).view(view)
        return (diff * weight).sum() / weight.sum().clamp_min(1.0)


def build_loss(cfg) -> MaskedMSELoss:
    weights = cfg.get("loss.field_weights")
    if weights is not None and isinstance(weights, str):
        raise ValueError("loss.field_weights must be a list of numbers")
    return MaskedMSELoss(field_weights=weights)
