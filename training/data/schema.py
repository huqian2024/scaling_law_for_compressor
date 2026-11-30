"""File schema, zone layout and physical-field metadata.

Two text layouts are known so far and both are first-class:

``cfx8`` (the 1891-case demo pool that is available locally)
    ``y z rho p tke vy vz mut`` -- 8 columns; ``mach`` is not stored and is
    derived as ``|(vy, vz)| / sqrt(gamma * p / rho)`` (the convention used by
    the demo preprocessing scripts).  ``gamma`` is configurable.

``cfx7`` (the format described in ``TRAINING GUAIDANCE.md`` for the newly
computed 195k data set; USER-REPORTED, not yet verified against a real file)
    ``y z p rho v w mach`` -- 7 columns, all outputs stored natively.

Nothing outside this module assumes a column count or a parameter count.
The parser detects the schema from an actual file unless the configuration
pins ``data.file_schema``.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Dict, Sequence, Tuple

import numpy as np


class SchemaError(ValueError):
    """Raised when a ``.dat`` file does not match the expected schema."""


@dataclass(frozen=True)
class ZoneSpec:
    """One zone (CFX export group) with its hard row-count constraint."""

    name: str
    n_points: int | None = None

    def to_dict(self) -> Dict[str, object]:
        return {"name": self.name, "n_points": self.n_points}


# Row counts reported by both the training guidance and the 1891-case demo pool
# (verified on the demo pool: every file matches exactly).
DEFAULT_ZONE_COUNTS: Dict[str, int] = {
    "domain1": 833,
    "domain3": 833,
    "main_blade_down": 2193,
    "main_blade_inlet": 357,
    "main_blade_outlet": 357,
    "main_blade_skin": 2717,
    "main_blade_up": 2193,
}

DEFAULT_ZONES: Tuple[ZoneSpec, ...] = tuple(
    ZoneSpec(name, count) for name, count in DEFAULT_ZONE_COUNTS.items()
)

#: Zones that carry the fluid solution and are rasterised onto the target grid.
FLUID_ZONE_NAMES: Tuple[str, ...] = (
    "domain1",
    "domain3",
    "main_blade_down",
    "main_blade_inlet",
    "main_blade_outlet",
    "main_blade_up",
)
#: Wall-surface zone: only used to build the blade solid mask.
SKIN_ZONE_NAME = "main_blade_skin"

#: Approximate units / notes, as reported by the data provider.  Metadata only;
#: no physics conversion is performed by this package.
FIELD_METADATA: Dict[str, Dict[str, str]] = {
    "y": {"unit": "m", "note": "coordinate component (exported 'Y')"},
    "z": {"unit": "m", "note": "coordinate component (exported 'Z')"},
    "p": {"unit": "Pa", "note": "static pressure"},
    "rho": {"unit": "kg/m^3", "note": "density"},
    "tke": {"unit": "m^2/s^2", "note": "turbulent kinetic energy (8-column pool only)"},
    "vy": {"unit": "m/s", "note": "velocity component in y"},
    "vz": {"unit": "m/s", "note": "velocity component in z"},
    "v": {"unit": "m/s", "note": "velocity component in y (7-column layout)"},
    "w": {"unit": "m/s", "note": "velocity component in z (7-column layout)"},
    "mut": {"unit": "Pa*s", "note": "turbulent viscosity (8-column pool only)"},
    "mach": {"unit": "-", "note": "local Mach number"},
}


@dataclass(frozen=True)
class FileSchema:
    schema_id: str
    columns: Tuple[str, ...]
    output_fields: Tuple[str, ...] = ()
    coordinate_columns: Tuple[str, ...] = ("y", "z")
    derived_fields: Tuple[str, ...] = ()

    @property
    def n_columns(self) -> int:
        return len(self.columns)

    def column_index(self, name: str) -> int:
        try:
            return self.columns.index(name)
        except ValueError as exc:
            raise SchemaError(
                f"column '{name}' is not part of schema {self.schema_id} "
                f"({self.columns})"
            ) from exc

    def to_dict(self) -> Dict[str, object]:
        return asdict(self)


SCHEMA_CFX8 = FileSchema(
    schema_id="cfx8",
    columns=("y", "z", "rho", "p", "tke", "vy", "vz", "mut"),
    output_fields=("p", "rho", "vy", "vz", "mach"),
    derived_fields=("mach",),
)

SCHEMA_CFX7 = FileSchema(
    schema_id="cfx7",
    columns=("y", "z", "p", "rho", "v", "w", "mach"),
    output_fields=("p", "rho", "v", "w", "mach"),
)

SCHEMAS_BY_ID: Dict[str, FileSchema] = {
    "cfx8": SCHEMA_CFX8,
    "cfx7": SCHEMA_CFX7,
}
SCHEMAS_BY_NCOLUMNS: Dict[int, FileSchema] = {
    SCHEMA_CFX8.n_columns: SCHEMA_CFX8,
    SCHEMA_CFX7.n_columns: SCHEMA_CFX7,
}


def get_schema(name: str = "auto", n_columns: int | None = None) -> FileSchema:
    """Return a schema by explicit id or by detected column count."""

    name = str(name or "auto").strip().lower()
    if name != "auto":
        if name not in SCHEMAS_BY_ID:
            raise SchemaError(
                f"unknown file schema '{name}'; known: {sorted(SCHEMAS_BY_ID)}"
            )
        return SCHEMAS_BY_ID[name]
    if n_columns is None:
        raise SchemaError("get_schema('auto') requires the detected column count")
    if n_columns not in SCHEMAS_BY_NCOLUMNS:
        raise SchemaError(
            f"no known schema has {n_columns} columns; known column counts: "
            f"{sorted(SCHEMAS_BY_NCOLUMNS)}. Add a FileSchema before training on "
            f"this data set and record it in docs/TRAINING_DATA_AUDIT.md."
        )
    return SCHEMAS_BY_NCOLUMNS[n_columns]


def with_output_fields(schema: FileSchema, fields: Sequence[str] | None) -> FileSchema:
    """Return ``schema`` restricted/extended to the requested output fields."""

    if not fields:
        return schema
    if isinstance(fields, str):  # be forgiving for a single field in YAML
        fields = (fields,)
    fields = tuple(str(f).strip() for f in fields)
    available = set(schema.columns) | set(schema.derived_fields)
    missing = [f for f in fields if f not in available]
    if missing:
        raise SchemaError(
            f"requested output fields {missing} are not available in schema "
            f"{schema.schema_id} (available: {sorted(available)})"
        )
    if len(set(fields)) != len(fields):
        raise SchemaError(f"duplicate output fields in {fields}")
    derived = tuple(f for f in fields if f in schema.derived_fields)
    return FileSchema(
        schema_id=schema.schema_id,
        columns=schema.columns,
        output_fields=fields,
        coordinate_columns=schema.coordinate_columns,
        derived_fields=derived,
    )


def zones_from_config(zones: object) -> Tuple[ZoneSpec, ...]:
    """Normalise ``data.zones`` (``null`` / mapping / list) to ZoneSpec objects."""

    if zones is None:
        return DEFAULT_ZONES
    if isinstance(zones, dict):
        return tuple(ZoneSpec(str(name), int(count)) for name, count in zones.items())
    if isinstance(zones, (list, tuple)):
        specs = []
        for item in zones:
            if isinstance(item, ZoneSpec):
                specs.append(item)
            elif isinstance(item, dict):
                specs.append(ZoneSpec(str(item["name"]), item.get("n_points")))
            else:
                raise SchemaError(f"cannot interpret zone specification: {item!r}")
        return tuple(specs)
    raise SchemaError(f"data.zones must be null, a mapping or a list, got {zones!r}")


def _mach_from_primitive(p: np.ndarray, rho: np.ndarray,
                         vy: np.ndarray, vz: np.ndarray,
                         gamma: float) -> np.ndarray:
    if np.any(p <= 0.0) or np.any(rho <= 0.0):
        raise SchemaError(
            "cannot derive Mach: non-positive pressure or density encountered "
            f"(p_min={float(np.min(p)):.6g}, rho_min={float(np.min(rho)):.6g})"
        )
    sound_speed = np.sqrt(gamma * p / rho)
    return np.hypot(vy, vz) / sound_speed


def extract_fields(arr: np.ndarray, schema: FileSchema,
                   gamma: float = 1.4) -> np.ndarray:
    """Extract ``schema.output_fields`` from a raw ``(n, n_columns)`` array."""

    if arr.ndim != 2 or arr.shape[1] != schema.n_columns:
        raise SchemaError(
            f"expected (n, {schema.n_columns}) for schema {schema.schema_id}, "
            f"got {arr.shape}"
        )
    values = []
    for name in schema.output_fields:
        if name in schema.columns:
            values.append(arr[:, schema.column_index(name)])
            continue
        if name == "mach":
            p = arr[:, schema.column_index("p")]
            rho = arr[:, schema.column_index("rho")]
            vy_name = "vy" if "vy" in schema.columns else "v"
            vz_name = "vz" if "vz" in schema.columns else "w"
            vy = arr[:, schema.column_index(vy_name)]
            vz = arr[:, schema.column_index(vz_name)]
            values.append(_mach_from_primitive(p, rho, vy, vz, gamma))
            continue
        raise SchemaError(
            f"output field '{name}' cannot be produced by schema "
            f"{schema.schema_id}"
        )
    if not values:
        raise SchemaError("schema has no output fields selected")
    out = np.stack(values, axis=1)
    if not np.all(np.isfinite(out)):
        raise SchemaError(
            f"non-finite values in extracted fields {schema.output_fields}"
        )
    return out


def schema_from_dict(payload: dict) -> FileSchema:
    return FileSchema(
        schema_id=str(payload["schema_id"]),
        columns=tuple(payload["columns"]),
        output_fields=tuple(payload.get("output_fields", ())),
        coordinate_columns=tuple(payload.get("coordinate_columns", ("y", "z"))),
        derived_fields=tuple(payload.get("derived_fields", ())),
    )
