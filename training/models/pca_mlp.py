"""PCA + MLP: parameters -> PCA coefficients -> reconstructed field.

The MLP is the only trainable part.  The PCA basis is a frozen linear buffer
loaded from the train-only preprocessing artifact, so ``P`` (trainable
parameters) never includes ``K_PCA``.
"""

from __future__ import annotations

from typing import Mapping, Sequence

import torch
import torch.nn as nn

from .common import get_activation


class MLP(nn.Module):
    """Configurable fully connected regressor."""

    def __init__(self, in_dim: int, out_dim: int, hidden_dim: int = 256,
                 num_layers: int = 4, activation: str = "relu",
                 dropout: float = 0.0, layer_norm: bool = False):
        super().__init__()
        if num_layers < 1:
            raise ValueError("num_layers must be >= 1")
        act = get_activation(activation)
        layers: list[nn.Module] = []
        dims = [in_dim] + [hidden_dim] * (num_layers - 1) + [out_dim]
        for i in range(len(dims) - 1):
            layers.append(nn.Linear(dims[i], dims[i + 1]))
            if i < len(dims) - 2:
                if layer_norm:
                    layers.append(nn.LayerNorm(dims[i + 1]))
                layers.append(type(act)())
                if dropout > 0:
                    layers.append(nn.Dropout(dropout))
        self.net = nn.Sequential(*layers)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.net(x)


class PCABasis(nn.Module):
    """Frozen PCA basis: ``(B, K) -> (B, C, H, W)`` and the inverse transform."""

    def __init__(self, components: Sequence[Sequence[float]] | torch.Tensor,
                 mean, whiten_scale, *, channels: int, height: int, width: int,
                 fields: Sequence[str]):
        super().__init__()
        components = torch.as_tensor(components, dtype=torch.float32)
        if components.ndim != 2:
            raise ValueError("components must be (K, D)")
        if components.shape[1] != channels * height * width:
            raise ValueError(
                f"components dimension {components.shape[1]} != "
                f"C*H*W = {channels * height * width}"
            )
        self.register_buffer("components", components)
        self.register_buffer("mean", torch.as_tensor(mean, dtype=torch.float32))
        self.register_buffer("whiten_scale",
                             torch.as_tensor(whiten_scale, dtype=torch.float32))
        self.channels = int(channels)
        self.height = int(height)
        self.width = int(width)
        self.fields = list(fields)

    @property
    def n_components(self) -> int:
        return int(self.components.shape[0])

    def decode(self, coeff: torch.Tensor) -> torch.Tensor:
        flat = (coeff * self.whiten_scale) @ self.components + self.mean
        return flat.reshape(coeff.shape[0], self.channels, self.height,
                            self.width)

    def encode(self, fields: torch.Tensor) -> torch.Tensor:
        flat = fields.reshape(fields.shape[0], -1)
        coeff = (flat - self.mean) @ self.components.T
        return coeff / self.whiten_scale


class PCAMLPPredictor(nn.Module):
    """``forward(params, cond=None) -> fields``; ``cond`` is unused."""

    family = "pca_mlp"

    def __init__(self, mlp: MLP, basis: PCABasis):
        super().__init__()
        self.mlp = mlp
        self.basis = basis

    @property
    def in_dim(self) -> int:
        return int(self.mlp.net[0].in_features)

    @property
    def out_channels(self) -> int:
        return self.basis.channels

    def predict_coeffs(self, params: torch.Tensor) -> torch.Tensor:
        return self.mlp(params)

    def forward(self, params: torch.Tensor,
                cond: torch.Tensor | None = None) -> torch.Tensor:
        return self.basis.decode(self.mlp(params))

    def encode(self, fields: torch.Tensor) -> torch.Tensor:
        return self.basis.encode(fields)


def build_pca_mlp(config: Mapping[str, object], *, params_dim: int,
                  pca_model) -> tuple[PCAMLPPredictor, dict]:
    cfg = dict(config)
    mlp = MLP(
        in_dim=params_dim,
        out_dim=pca_model.n_components,
        hidden_dim=int(cfg.get("hidden_dim", 256)),
        num_layers=int(cfg.get("num_layers", 4)),
        activation=str(cfg.get("activation", "relu")),
        dropout=float(cfg.get("dropout", 0.0)),
        layer_norm=bool(cfg.get("layer_norm", False)),
    )
    basis = PCABasis(
        pca_model.components, pca_model.mean, pca_model.whiten_scale,
        channels=pca_model.channels, height=pca_model.height,
        width=pca_model.width, fields=pca_model.fields)
    model = PCAMLPPredictor(mlp, basis)
    info = {
        "structure": {
            "hidden_dim": int(cfg.get("hidden_dim", 256)),
            "num_layers": int(cfg.get("num_layers", 4)),
            "activation": str(cfg.get("activation", "relu")),
            "dropout": float(cfg.get("dropout", 0.0)),
            "layer_norm": bool(cfg.get("layer_norm", False)),
        },
        "pca_dimension_K": pca_model.n_components,
        "pca": dict(pca_model.meta),
    }
    return model, info
