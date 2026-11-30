"""Training-side rasterisation adapter: point cloud -> fixed 2-D grid.

Why an adapter exists
---------------------
The CFX export is a *point cloud*: one fixed number of rows per zone, but the
``(y, z)`` coordinates change from case to case and the row order is not a
spatial index.  U-Net/FNO (and the demo PCA baseline) need a fixed grid, so the
training side defines one:

1. a bounding box fitted on the **training split only** (+ small padding);
2. per fluid zone, linear interpolation of every selected field onto the grid;
3. overlapping zones are averaged cell-wise (the convention of the 1891-case
   demo preprocessing);
4. cells with no fluid coverage are invalid; cells inside the blade polygon
   (built from the wall zone) are invalid as well.

This is a documented, validated adapter -- not an implicit physics assumption.
Its coverage statistics are written to the cache index and reported by
``training.cli prepare``.

Invalid cells (no fluid coverage, or inside the blade polygon) store ``0`` as a
storage placeholder only.  They are excluded by the mask from every loss and
metric, are never reported as physical predictions, and are never used to
"repair" missing data.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from typing import Dict, Iterable, Mapping, Sequence, Tuple

import numpy as np
from scipy.interpolate import LinearNDInterpolator
from scipy.spatial import cKDTree

from ..data.schema import (FLUID_ZONE_NAMES, SKIN_ZONE_NAME, FileSchema,
                           extract_fields)

GRID_VERSION = "grid_v1"


class GridError(ValueError):
    """Raised when the grid adapter cannot be applied safely."""


@dataclass(frozen=True)
class GridSpec:
    """A regular (z, y) grid plus the bounding box it covers."""

    bbox: Tuple[float, float, float, float]  # zmin, zmax, ymin, ymax
    height: int
    width: int
    dtype: str = "float32"

    def __post_init__(self) -> None:
        zmin, zmax, ymin, ymax = self.bbox
        if not (zmax > zmin and ymax > ymin):
            raise GridError(f"invalid bbox {self.bbox}")
        if self.height < 4 or self.width < 4:
            raise GridError("grid height/width must be >= 4")
        if self.dtype not in ("float32", "float16"):
            raise GridError(f"unsupported grid dtype {self.dtype}")

    @property
    def numpy_dtype(self):
        return np.float32 if self.dtype == "float32" else np.float16

    @property
    def shape(self) -> Tuple[int, int]:
        return (self.height, self.width)

    @property
    def zvec(self) -> np.ndarray:
        zmin, zmax, _, _ = self.bbox
        return np.linspace(zmin, zmax, self.width, dtype=np.float64)

    @property
    def yvec(self) -> np.ndarray:
        _, _, ymin, ymax = self.bbox
        return np.linspace(ymin, ymax, self.height, dtype=np.float64)

    def meshgrid(self) -> Tuple[np.ndarray, np.ndarray]:
        return np.meshgrid(self.zvec, self.yvec)  # (H, W), (H, W)

    def coord_channels(self) -> np.ndarray:
        """Normalised ``(z, y)`` channels, shape ``(2, H, W)`` float32."""

        zmin, zmax, ymin, ymax = self.bbox
        z = (self.zvec - zmin) / (zmax - zmin)
        y = (self.yvec - ymin) / (ymax - ymin)
        gz, gy = np.meshgrid(z, y)
        return np.stack([gz, gy]).astype(np.float32)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> "GridSpec":
        return cls(
            bbox=tuple(float(v) for v in payload["bbox"]),  # type: ignore[arg-type]
            height=int(payload["height"]),
            width=int(payload["width"]),
            dtype=str(payload.get("dtype", "float32")),
        )

    def fingerprint(self) -> str:
        text = json.dumps(self.to_dict(), sort_keys=True)
        return hashlib.sha256(text.encode()).hexdigest()[:12]


def bbox_from_points(points: Iterable[np.ndarray], pad: float = 0.0) -> Tuple[float, float, float, float]:
    """Bounding box over ``(n, 2)`` (z, y) arrays in the form (zmin,zmax,ymin,ymax)."""

    zmin = ymin = np.inf
    zmax = ymax = -np.inf
    seen = False
    for arr in points:
        if arr.size == 0:
            continue
        seen = True
        zmin = min(zmin, float(arr[:, 0].min()))
        zmax = max(zmax, float(arr[:, 0].max()))
        ymin = min(ymin, float(arr[:, 1].min()))
        ymax = max(ymax, float(arr[:, 1].max()))
    if not seen:
        raise GridError("cannot compute a bounding box from empty point sets")
    return (zmin - pad, zmax + pad, ymin - pad, ymax + pad)


def _points_in_polygon_numpy(vz: np.ndarray, vy: np.ndarray,
                             pz: np.ndarray, py: np.ndarray) -> np.ndarray:
    """Vectorised even-odd rule; used when matplotlib is unavailable."""

    inside = np.zeros(pz.shape, dtype=bool)
    count = len(vz)
    j = count - 1
    for i in range(count):
        zi, zj = float(vz[i]), float(vz[j])
        yi, yj = float(vy[i]), float(vy[j])
        crosses = (yi > py) != (yj > py)
        denom = (yj - yi) if yj != yi else 1e-300
        x_cross = (zj - zi) * (py - yi) / denom + zi
        inside ^= crosses & (pz < x_cross)
        j = i
    return inside


def points_in_polygon(vz: np.ndarray, vy: np.ndarray, Z: np.ndarray,
                      Y: np.ndarray) -> np.ndarray:
    """Return a boolean mask of ``(Z, Y)`` grid points inside the polygon."""

    try:  # matplotlib's C implementation is ~5x faster than the numpy loop
        from matplotlib.path import Path as MplPath

        path = MplPath(np.column_stack([vz, vy]))
        pts = np.column_stack([Z.ravel(), Y.ravel()])
        return path.contains_points(pts).reshape(Z.shape)
    except ImportError:  # pragma: no cover - exercised only without matplotlib
        return _points_in_polygon_numpy(vz, vy, Z, Y)


def blade_solid_mask(case_data: Mapping[str, np.ndarray], grid: GridSpec,
                     stride: int = 1) -> np.ndarray:
    """Blade-interior mask from the wall zone (polar-angle ordered polygon)."""

    if SKIN_ZONE_NAME not in case_data:
        raise GridError(
            f"solid mask requested but zone '{SKIN_ZONE_NAME}' is missing"
        )
    arr = case_data[SKIN_ZONE_NAME]
    z = arr[:, 1].astype(np.float64)
    y = arr[:, 0].astype(np.float64)
    if z.size < 3:
        raise GridError("skin zone has fewer than 3 points; cannot build polygon")
    # remove consecutive duplicates, which are common on the wall
    keep = np.ones(z.size, dtype=bool)
    keep[1:] = (np.abs(np.diff(z)) > 0) | (np.abs(np.diff(y)) > 0)
    z, y = z[keep], y[keep]
    if z.size < 3:
        raise GridError("skin zone degenerates after duplicate removal")
    cz, cy = float(z.mean()), float(y.mean())
    order = np.argsort(np.arctan2(y - cy, z - cz))
    z, y = z[order], y[order]
    if stride and stride > 1:
        z, y = z[::stride], y[::stride]
        if z.size < 3:
            raise GridError("skin polygon under-sampled; reduce skin_polygon_stride")
    Z, Y = grid.meshgrid()
    return points_in_polygon(z, y, Z, Y)


def _unique_points(points: np.ndarray, values: np.ndarray):
    """Drop exact duplicate coordinates (Delaunay requires distinct points)."""

    _, index = np.unique(points, axis=0, return_index=True)
    index = np.sort(index)
    return points[index], values[index]


def rasterize_zone(arr: np.ndarray, schema: FileSchema, grid: GridSpec,
                   gamma: float, fill_method: str = "none"):
    """Interpolate one zone's fields onto the grid.

    Returns ``(values (H,W,C) float64, covered (H,W) bool, warnings)``.
    """

    values = extract_fields(arr, schema, gamma)
    points = np.column_stack([arr[:, 1], arr[:, 0]]).astype(np.float64)  # (z, y)
    points, values = _unique_points(points, values)
    warnings = []
    Z, Y = grid.meshgrid()
    C = values.shape[1]
    if points.shape[0] < 3:
        return (np.zeros((*Z.shape, C), dtype=np.float64),
                np.zeros(Z.shape, dtype=bool), warnings)

    if fill_method == "nearest":
        tree = cKDTree(points)
        _, idx = tree.query(np.column_stack([Z.ravel(), Y.ravel()]), k=1)
        out = values[idx].reshape(*Z.shape, C)
        return out, np.ones(Z.shape, dtype=bool), warnings

    try:
        interp = LinearNDInterpolator(points, values)
        out = interp(Z, Y)
    except Exception as exc:  # QhullError and friends -> nearest fallback
        warnings.append(f"linear interpolation failed ({type(exc).__name__}); "
                        f"used nearest neighbour")
        tree = cKDTree(points)
        _, idx = tree.query(np.column_stack([Z.ravel(), Y.ravel()]), k=1)
        out = values[idx].reshape(*Z.shape, C)
        return out, np.ones(Z.shape, dtype=bool), warnings

    if out.ndim == 2:  # single field -> (H, W)
        out = out[..., None]
    covered = np.isfinite(out[..., 0])
    out = np.nan_to_num(out, nan=0.0, posinf=0.0, neginf=0.0)
    return out, covered, warnings


def rasterize_case(case_data: Mapping[str, np.ndarray], schema: FileSchema,
                   grid: GridSpec, *, gamma: float = 1.4,
                   solid_from_skin: bool = True,
                   fill_method: str = "none", skin_stride: int = 1):
    """Rasterise one case.

    Returns ``(fields (C,H,W) grid.dtype, mask (H,W) uint8, info dict)``.
    """

    channels = len(schema.output_fields)
    sums = np.zeros((channels, *grid.shape), dtype=np.float64)
    counts = np.zeros(grid.shape, dtype=np.float64)
    zone_coverage: Dict[str, float] = {}
    warnings = []

    for zone in FLUID_ZONE_NAMES:
        if zone not in case_data:
            warnings.append(f"missing fluid zone '{zone}'")
            continue
        values, covered, warn = rasterize_zone(
            case_data[zone], schema, grid, gamma, fill_method=fill_method)
        warnings.extend(f"{zone}: {w}" for w in warn)
        zone_coverage[zone] = float(covered.mean())
        if covered.any():
            sums += np.where(covered[None, ...], values.transpose(2, 0, 1), 0.0)
            counts += covered

    fields = sums / np.maximum(counts[None, ...], 1.0)
    mask = counts > 0

    if solid_from_skin:
        try:
            solid = blade_solid_mask(case_data, grid, stride=skin_stride)
            zone_coverage["solid_fraction"] = float(solid.mean())
            mask &= ~solid
        except GridError as exc:
            warnings.append(str(exc))

    fields = np.where(mask[None, ...], fields, 0.0).astype(grid.numpy_dtype)
    info = {
        "coverage": float(mask.mean()),
        "zone_coverage": zone_coverage,
        "warnings": warnings,
    }
    return fields, mask.astype(np.uint8), info


def sample_grid_bilinear(fields: np.ndarray, grid: GridSpec,
                         zy: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    """Bilinearly sample ``fields`` ``(C,H,W)`` (or ``(H,W)``) at ``(z,y)`` points.

    Returns ``(values (n,C), valid (n,))``; ``valid`` is False outside the bbox
    or beyond the last cell.
    """

    zy = np.asarray(zy, dtype=np.float64)
    if zy.ndim != 2 or zy.shape[1] != 2:
        raise GridError(f"points must be (n, 2) (z, y), got {zy.shape}")
    squeeze = fields.ndim == 2
    if squeeze:
        fields = fields[None, ...]
    C, H, W = fields.shape
    zmin, zmax, ymin, ymax = grid.bbox
    u = (zy[:, 0] - zmin) / (zmax - zmin) * (W - 1)
    v = (zy[:, 1] - ymin) / (ymax - ymin) * (H - 1)
    valid = (u >= 0) & (u <= W - 1) & (v >= 0) & (v <= H - 1)
    uc = np.clip(u, 0, W - 1)
    vc = np.clip(v, 0, H - 1)
    i0 = np.floor(uc).astype(np.int64)
    j0 = np.floor(vc).astype(np.int64)
    i1 = np.minimum(i0 + 1, W - 1)
    j1 = np.minimum(j0 + 1, H - 1)
    fu = (uc - i0)[:, None]
    fv = (vc - j0)[:, None]
    out = (
        fields[:, j0, i0].T * (1 - fu) * (1 - fv)
        + fields[:, j0, i1].T * fu * (1 - fv)
        + fields[:, j1, i0].T * (1 - fu) * fv
        + fields[:, j1, i1].T * fu * fv
    )
    return out, valid
