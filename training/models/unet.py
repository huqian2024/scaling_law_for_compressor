"""U-Net on the fixed training grid, with mask/coordinate/parameter channels."""

from __future__ import annotations

from typing import Mapping, Sequence

import torch
import torch.nn as nn
import torch.nn.functional as F

from .common import get_activation


def _norm_layer(norm: str, channels: int) -> nn.Module:
    norm = str(norm).lower()
    if norm in ("none", ""):
        return nn.Identity()
    if norm == "batch":
        return nn.BatchNorm2d(channels)
    if norm == "group":
        groups = 8 if channels % 8 == 0 else 1
        return nn.GroupNorm(groups, channels)
    raise ValueError(f"unknown norm '{norm}'")


class DoubleConv(nn.Module):
    def __init__(self, in_ch: int, out_ch: int, norm: str,
                 activation: str, dropout: float = 0.0):
        super().__init__()
        layers: list[nn.Module] = [
            nn.Conv2d(in_ch, out_ch, 3, padding=1, bias=False),
            _norm_layer(norm, out_ch),
            get_activation(activation),
            nn.Conv2d(out_ch, out_ch, 3, padding=1, bias=False),
            _norm_layer(norm, out_ch),
            get_activation(activation),
        ]
        if dropout > 0:
            layers.append(nn.Dropout2d(dropout))
        self.block = nn.Sequential(*layers)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.block(x)


class UNet2d(nn.Module):
    family = "unet"

    def __init__(self, in_channels: int, out_channels: int,
                 base_channels: int = 32, depth: int = 4,
                 max_channels: int = 512, norm: str = "batch",
                 activation: str = "relu", dropout: float = 0.0,
                 upsample: str = "bilinear"):
        super().__init__()
        if depth < 1:
            raise ValueError("depth must be >= 1")
        if upsample not in ("bilinear", "transpose"):
            raise ValueError("upsample must be 'bilinear' or 'transpose'")
        self.in_channels = int(in_channels)
        self.out_channels = int(out_channels)
        self.depth = int(depth)
        self.upsample = upsample
        widths = [min(int(max_channels), int(base_channels) * 2 ** i)
                  for i in range(depth + 1)]
        self.widths = widths
        self.inc = DoubleConv(in_channels, widths[0], norm, activation, dropout)
        self.downs = nn.ModuleList()
        for i in range(depth):
            self.downs.append(nn.Sequential(
                nn.MaxPool2d(2),
                DoubleConv(widths[i], widths[i + 1], norm, activation, dropout),
            ))
        self.ups = nn.ModuleList()
        for i in range(depth, 0, -1):
            if upsample == "transpose":
                up: nn.Module = nn.ConvTranspose2d(widths[i], widths[i - 1],
                                                   kernel_size=2, stride=2)
            else:
                up = nn.Sequential(
                    nn.Upsample(scale_factor=2, mode="bilinear",
                                align_corners=False),
                    nn.Conv2d(widths[i], widths[i - 1], kernel_size=3,
                              padding=1, bias=False),
                    nn.Identity(),
                )
            self.ups.append(nn.ModuleList([up, DoubleConv(widths[i - 1] * 2,
                                                          widths[i - 1], norm,
                                                          activation, dropout)]))
        self.outc = nn.Conv2d(widths[0], out_channels, kernel_size=1)

    def forward(self, x: torch.Tensor,
                cond: torch.Tensor | None = None) -> torch.Tensor:
        if x.shape[1] != self.in_channels:
            raise ValueError(
                f"U-Net expects {self.in_channels} input channels, got "
                f"{x.shape[1]}"
            )
        height, width = x.shape[-2:]
        factor = 2 ** self.depth
        if height % factor != 0 or width % factor != 0:
            raise ValueError(
                f"U-Net depth {self.depth} requires H,W divisible by {factor}; "
                f"got {height}x{width}. Change preprocess.grid height/width."
            )
        features = [self.inc(x)]
        for down in self.downs:
            features.append(down(features[-1]))
        value = features[-1]
        for level, (up, conv) in enumerate(self.ups):
            skip = features[self.depth - 1 - level]
            if self.upsample == "transpose":
                value = up(value)
                if value.shape[-2:] != skip.shape[-2:]:
                    value = F.interpolate(value, size=skip.shape[-2:],
                                          mode="bilinear", align_corners=False)
            else:
                value = up(value)
                if value.shape[-2:] != skip.shape[-2:]:
                    value = F.interpolate(value, size=skip.shape[-2:],
                                          mode="bilinear", align_corners=False)
            value = conv(torch.cat([skip, value], dim=1))
        return self.outc(value)


class UNetPredictor(nn.Module):
    """Uniform ``forward(params, cond)`` interface for the shared trainer."""

    family = "unet"

    def __init__(self, net: UNet2d):
        super().__init__()
        self.net = net
        self.in_channels = net.in_channels
        self.out_channels = net.out_channels

    def forward(self, params: torch.Tensor,
                cond: torch.Tensor | None = None) -> torch.Tensor:
        if cond is None:
            raise ValueError("U-Net requires the conditioned image input")
        return self.net(cond)


def build_unet(config: Mapping[str, object], *, in_channels: int,
               out_channels: int) -> tuple[UNetPredictor, dict]:
    cfg = dict(config)
    net = UNet2d(
        in_channels=in_channels,
        out_channels=out_channels,
        base_channels=int(cfg.get("base_channels", 32)),
        depth=int(cfg.get("depth", 4)),
        max_channels=int(cfg.get("max_channels", 512)),
        norm=str(cfg.get("norm", "batch")),
        activation=str(cfg.get("activation", "relu")),
        dropout=float(cfg.get("dropout", 0.0)),
        upsample=str(cfg.get("upsample", "bilinear")),
    )
    info = {
        "structure": {
            "base_channels": net.widths[0],
            "depth": net.depth,
            "widths": net.widths,
            "norm": str(cfg.get("norm", "batch")),
            "activation": str(cfg.get("activation", "relu")),
            "dropout": float(cfg.get("dropout", 0.0)),
            "upsample": net.upsample,
        }
    }
    return UNetPredictor(net), info
