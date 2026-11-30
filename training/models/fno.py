"""Fourier Neural Operator (2-D spectral convolution) on a fixed grid.

Self-contained implementation (no dependency on the external ``neuraloperator``
package) so the model, its parameter count and its checkpoint format are fully
controlled by this repository.
"""

from __future__ import annotations

from typing import Mapping, Sequence

import torch
import torch.nn as nn

from .common import get_activation


class SpectralConv2d(nn.Module):
    def __init__(self, in_channels: int, out_channels: int,
                 modes1: int, modes2: int):
        super().__init__()
        if modes1 < 1 or modes2 < 1:
            raise ValueError("Fourier modes must be >= 1")
        self.modes1 = int(modes1)
        self.modes2 = int(modes2)
        scale = 1.0 / max(in_channels * out_channels, 1)
        self.weights1 = nn.Parameter(
            scale * torch.rand(in_channels, out_channels, self.modes1,
                               self.modes2, dtype=torch.cfloat))

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        batch, _, height, width = x.shape
        x_ft = torch.fft.rfft2(x, norm="ortho")
        m1 = min(self.modes1, height // 2 + 1)
        m2 = min(self.modes2, width // 2 + 1)
        out_ft = torch.zeros(batch, self.weights1.shape[1], height,
                             width // 2 + 1, dtype=torch.cfloat,
                             device=x.device)
        out_ft[:, :, :m1, :m2] = torch.einsum(
            "bixy,ioxy->boxy", x_ft[:, :, :m1, :m2],
            self.weights1[:, :, :m1, :m2])
        return torch.fft.irfft2(out_ft, s=(height, width), norm="ortho")


class FNO2d(nn.Module):
    family = "fno"

    def __init__(self, in_channels: int, out_channels: int,
                 hidden_channels: int = 32, n_layers: int = 4,
                 modes: Sequence[int] = (12, 24), activation: str = "gelu"):
        super().__init__()
        if n_layers < 1:
            raise ValueError("n_layers must be >= 1")
        if len(tuple(modes)) != 2:
            raise ValueError("fno.modes must be [modes_height, modes_width]")
        self.in_channels = int(in_channels)
        self.out_channels = int(out_channels)
        self.hidden_channels = int(hidden_channels)
        self.requested_modes = (int(modes[0]), int(modes[1]))
        self.fc0 = nn.Conv2d(in_channels, hidden_channels, kernel_size=1)
        self.spectral = nn.ModuleList([
            SpectralConv2d(hidden_channels, hidden_channels,
                           self.requested_modes[0], self.requested_modes[1])
            for _ in range(n_layers)
        ])
        self.skips = nn.ModuleList([
            nn.Conv2d(hidden_channels, hidden_channels, kernel_size=1)
            for _ in range(n_layers)
        ])
        self.activation = get_activation(activation)
        self.fc1 = nn.Conv2d(hidden_channels, hidden_channels * 2, kernel_size=1)
        self.fc2 = nn.Conv2d(hidden_channels * 2, out_channels, kernel_size=1)
        self.activation_name = str(activation)

    def forward(self, x: torch.Tensor,
                cond: torch.Tensor | None = None) -> torch.Tensor:
        if x.shape[1] != self.in_channels:
            raise ValueError(
                f"FNO expects {self.in_channels} input channels, got "
                f"{x.shape[1]}"
            )
        value = self.fc0(x)
        for spectral, skip in zip(self.spectral, self.skips):
            value = self.activation(spectral(value) + skip(value))
        value = self.activation(self.fc1(value))
        return self.fc2(value)

    def actual_modes(self, height: int, width: int) -> tuple[int, int]:
        return (min(self.requested_modes[0], height // 2 + 1),
                min(self.requested_modes[1], width // 2 + 1))


def build_fno(config: Mapping[str, object], *, in_channels: int,
              out_channels: int, height: int, width: int
              ) -> tuple["FNOPredictor", dict]:
    cfg = dict(config)
    modes = cfg.get("modes", [12, 24])
    net = FNO2d(
        in_channels=in_channels,
        out_channels=out_channels,
        hidden_channels=int(cfg.get("hidden_channels", 32)),
        n_layers=int(cfg.get("n_layers", 4)),
        modes=(int(modes[0]), int(modes[1])),
        activation=str(cfg.get("activation", "gelu")),
    )
    actual = net.actual_modes(height, width)
    info = {
        "structure": {
            "hidden_channels": net.hidden_channels,
            "n_layers": int(cfg.get("n_layers", 4)),
            "modes_requested": list(net.requested_modes),
            "modes_used": list(actual),
            "activation": net.activation_name,
        }
    }
    return FNOPredictor(net), info


class FNOPredictor(nn.Module):
    """Uniform ``forward(params, cond)`` interface for the shared trainer."""

    family = "fno"

    def __init__(self, net: FNO2d):
        super().__init__()
        self.net = net
        self.in_channels = net.in_channels
        self.out_channels = net.out_channels

    def forward(self, params: torch.Tensor,
                cond: torch.Tensor | None = None) -> torch.Tensor:
        if cond is None:
            raise ValueError("FNO requires the conditioned image input")
        return self.net(cond)
