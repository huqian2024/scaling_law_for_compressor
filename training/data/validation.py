"""Dataset audit: measured facts, not assumptions.

The audit is read-only and sampling based for the expensive parts (value
statistics), while structural checks (file counts, split membership, row
counts on a sample, schema detection) are exhaustive on the manifest.

The produced report is the source of ``docs/TRAINING_DATA_AUDIT.md``.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Mapping

import numpy as np

from ..config import Config
from . import parser
from .manifest import Manifest, build_manifest
from .schema import FIELD_METADATA, FLUID_ZONE_NAMES, SKIN_ZONE_NAME


def _sample_records(manifest: Manifest, split: str, k: int, seed: int):
    rows = [r for r in manifest.records_for(split) if r.status == "ok"]
    if not rows or k < 1:
        return []
    if k >= len(rows):
        return rows
    rng = np.random.default_rng(seed)
    idx = np.sort(rng.choice(len(rows), size=k, replace=False))
    return [rows[i] for i in idx]


def audit_dataset(cfg: Config, *, sample_size: int = 25,
                  seed: int = 0) -> dict:
    """Run the audit and return a JSON-serialisable report."""

    manifest = build_manifest(cfg)
    zone_rows = manifest.zone_rows
    zone_names = [zone.name for zone in manifest.zones]

    splits: Dict[str, dict] = {}
    for split in manifest.splits():
        rows = manifest.records_for(split)
        missing_by_zone: Dict[str, int] = {z: 0 for z in zone_names}
        issue_counts: Dict[str, int] = {}
        for record in rows:
            for issue in record.issues:
                if issue.startswith("missing:"):
                    missing_by_zone[issue.split(":", 1)[1]] += 1
                issue_counts[issue] = issue_counts.get(issue, 0) + 1
        splits[split] = {
            "available": len(rows),
            "ok": sum(1 for r in rows if r.status == "ok"),
            "incomplete": sum(1 for r in rows if r.status != "ok"),
            "missing_by_zone": missing_by_zone,
            "issue_counts": dict(sorted(issue_counts.items())),
        }

    disk_files: Dict[str, int] = {}
    discovery_split = "train" if manifest.layout == "cfx" else "all"
    for zone in zone_names:
        try:
            disk_files[zone] = len(parser.discover_case_ids(
                manifest.root, discovery_split, layout=manifest.layout,
                data_subdir=manifest.data_subdir, reference_zone=zone,
                filename_template=manifest.filename_template))
        except parser.ParseError:
            disk_files[zone] = 0

    sample_cases: List[dict] = []
    values_scanned = 0
    nonfinite_total = 0
    col_min: Dict[str, float] = {}
    col_max: Dict[str, float] = {}
    coord_ranges: Dict[str, dict] = {
        zone: {"y": [np.inf, -np.inf], "z": [np.inf, -np.inf]}
        for zone in zone_names
    }
    row_counts_observed: Dict[str, set] = {zone: set() for zone in zone_names}
    zone_bytes = 0
    zone_points = 0

    for split in manifest.splits():
        for record in _sample_records(manifest, split, sample_size, seed):
            try:
                case_data = parser.read_case(
                    manifest.root, split, record.case_id, zone_rows,
                    n_columns=manifest.schema.n_columns,
                    layout=manifest.layout, data_subdir=manifest.data_subdir,
                    filename_template=manifest.filename_template)
            except parser.ParseError as exc:
                sample_cases.append({"case_id": record.case_id, "split": split,
                                     "error": str(exc)})
                continue
            stats = parser.scan_case_values(case_data)
            values_scanned += stats["values"]
            nonfinite_total += stats["nonfinite"]
            for zone, arr in case_data.items():
                row_counts_observed[zone].add(int(arr.shape[0]))
                coord_ranges[zone]["y"][0] = min(coord_ranges[zone]["y"][0],
                                                 float(arr[:, 0].min()))
                coord_ranges[zone]["y"][1] = max(coord_ranges[zone]["y"][1],
                                                 float(arr[:, 0].max()))
                coord_ranges[zone]["z"][0] = min(coord_ranges[zone]["z"][0],
                                                 float(arr[:, 1].min()))
                coord_ranges[zone]["z"][1] = max(coord_ranges[zone]["z"][1],
                                                 float(arr[:, 1].max()))
                for i, name in enumerate(manifest.schema.columns):
                    col_min[name] = min(col_min.get(name, np.inf),
                                        float(np.nanmin(arr[:, i])))
                    col_max[name] = max(col_max.get(name, -np.inf),
                                        float(np.nanmax(arr[:, i])))
                path = Path(record.paths[zone])
                if path.is_file():
                    zone_bytes += path.stat().st_size
                    zone_points += int(arr.shape[0])
            sample_cases.append({
                "case_id": record.case_id, "split": split,
                "values": stats["values"], "nonfinite": stats["nonfinite"],
            })

    for zone in zone_names:
        rng_ = coord_ranges[zone]
        if not np.isfinite(rng_["y"][0]):
            coord_ranges[zone] = {"y": [None, None], "z": [None, None]}

    params = {}
    for split in manifest.splits():
        matrix = manifest.param_matrix(split)
        if matrix.size == 0:
            params[split] = {"n": 0}
            continue
        params[split] = {
            "n": int(matrix.shape[0]),
            "min": matrix.min(axis=0).tolist(),
            "max": matrix.max(axis=0).tolist(),
            "mean": matrix.mean(axis=0).tolist(),
            "std": matrix.std(axis=0).tolist(),
        }

    # Official split ratio (user decision: 10:1:2) versus the measured counts.
    expected_ratio = [float(v) for v in cfg.get("data.split_ratio")]
    ratio_total = sum(expected_ratio)
    expected_norm = [v / ratio_total for v in expected_ratio]
    available_counts = [splits[s]["available"] for s in manifest.splits()]
    total_available = sum(available_counts) or 1
    available_norm = [count / total_available for count in available_counts]
    ratio_ok = all(
        abs(actual - expected) * total_available
        <= max(1.0, 0.01 * expected * total_available)
        for actual, expected in zip(available_norm, expected_norm)
    )

    # Operating conditions are ordinary model inputs; all cases are used unless
    # an explicit scaling-law N truncates the training prefix.
    condition_columns = list(cfg.get("data.condition_columns") or [])
    conditions = {}
    train_matrix = manifest.param_matrix("train")
    for name in condition_columns:
        if name in manifest.params_columns and train_matrix.size:
            index = list(manifest.params_columns).index(name)
            values = train_matrix[:, index]
            conditions[name] = {
                "present": True,
                "used_as_inputs": True,
                "train_min": float(values.min()),
                "train_max": float(values.max()),
                "train_unique": int(len(np.unique(values))),
            }
        else:
            conditions[name] = {"present": False, "used_as_inputs": False}
    conditions_ok = all(info.get("used_as_inputs") for info in conditions.values()) \
        if conditions else True
    n_train = cfg.get("data.n_train")
    all_train_cases_used = (n_train is None
                            or int(n_train) >= splits.get("train", {}).get(
                                "available", 0))

    # Coordinate variation across cases (the row index is not a spatial key).
    ordering_varies = None
    reference = next((z for z in zone_names if z != SKIN_ZONE_NAME), None)
    first_split = manifest.splits()[0]
    candidates = [r for r in manifest.records_for(first_split) if r.status == "ok"]
    if reference and len(candidates) >= 2:
        try:
            a = parser.read_dat(candidates[0].paths[reference])[:3, :2]
            b = parser.read_dat(candidates[-1].paths[reference])[:3, :2]
            ordering_varies = not np.array_equal(a, b)
        except parser.ParseError:
            ordering_varies = None

    mean_bytes = (zone_bytes / max(len(sample_cases), 1)) if sample_cases else 0.0
    total_cases = sum(splits[s]["ok"] for s in splits)
    row_counts_ok = all(
        len(counts) == 1 and zone_rows[zone] in counts
        for zone, counts in row_counts_observed.items() if counts
    )
    no_nonfinite = nonfinite_total == 0
    fluid_present = all(z in zone_names for z in FLUID_ZONE_NAMES)
    skin_present = SKIN_ZONE_NAME in zone_names
    complete_splits = all(splits[s]["incomplete"] == 0 for s in splits)
    point_ready = bool(row_counts_ok and no_nonfinite and complete_splits
                       and ordering_varies is not None)

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "root": str(manifest.root),
        "layout": manifest.layout,
        "schema_id": manifest.schema.schema_id,
        "schema_columns": list(manifest.schema.columns),
        "output_fields": list(manifest.schema.output_fields),
        "derived_fields": list(manifest.schema.derived_fields),
        "gamma": manifest.gamma,
        "params_columns": list(manifest.params_columns),
        "zones": [zone.to_dict() for zone in manifest.zones],
        "splits": splits,
        "split_ratio": {
            "expected": expected_ratio,
            "expected_normalized": expected_norm,
            "available_normalized": available_norm,
            "matches_expected": bool(ratio_ok),
        },
        "conditions": conditions,
        "disk_files": disk_files,
        "sample": {
            "requested_per_split": sample_size,
            "cases": sample_cases,
            "values_scanned": values_scanned,
            "nonfinite": nonfinite_total,
        },
        "column_ranges": {
            name: {"min": col_min.get(name), "max": col_max.get(name),
                   "unit": FIELD_METADATA.get(name, {}).get("unit"),
                   "note": FIELD_METADATA.get(name, {}).get("note")}
            for name in manifest.schema.columns
        },
        "coordinate_ranges": coord_ranges,
        "observed_row_counts": {z: sorted(c) for z, c in row_counts_observed.items()},
        "params": params,
        "checks": {
            "zone_row_counts_match_spec": row_counts_ok,
            "all_cases_complete": complete_splits,
            "no_nonfinite_in_sample": no_nonfinite,
            "coordinates_vary_across_cases": ordering_varies,
            "fluid_zones_present": fluid_present,
            "skin_zone_present": skin_present,
            "split_ratio_matches_expected": bool(ratio_ok),
            "condition_columns_used_as_inputs": bool(conditions_ok),
            "all_training_cases_selected": bool(all_train_cases_used),
            "cross_split_overlap": manifest.overlaps(),
        },
        "model_readiness": {
            "point_cloud_models": point_ready,
            "grid_models": bool(point_ready and skin_present),
            "note": (
                "Grid models need a training-side rasterisation adapter; the "
                "audit only checks that the inputs for it exist. Interpolation "
                "coverage is reported by `training.cli prepare`."
            ),
        },
        "memory": {
            "sample_file_bytes": zone_bytes,
            "sample_points": zone_points,
            "mean_bytes_per_case_sampled": mean_bytes,
            "estimated_total_bytes": mean_bytes * max(total_cases, 0),
            "estimated_total_gib": mean_bytes * max(total_cases, 0) / 2**30,
            "note": "estimate from the sampled cases only",
        },
        "manifest_provenance": manifest.provenance,
    }
    return report


def _md_table(headers, rows) -> str:
    lines = ["| " + " | ".join(headers) + " |",
             "|" + "|".join(["---"] * len(headers)) + "|"]
    for row in rows:
        lines.append("| " + " | ".join(str(cell) for cell in row) + " |")
    return "\n".join(lines)


def _fmt_coord(info) -> str:
    if not info or not info.get("y") or info["y"][0] is None:
        return "n/a"
    return (f"y[{info['y'][0]:.5g}, {info['y'][1]:.5g}] "
            f"z[{info['z'][0]:.5g}, {info['z'][1]:.5g}]")


def _yes_no(value) -> str:
    if value is None:
        return "UNKNOWN"
    return "PASS" if bool(value) else "FAIL"


def render_audit_markdown(report: Mapping[str, object]) -> str:
    """Render the audit report as Markdown (used verbatim in docs/)."""

    splits = report["splits"]
    split_rows = [[name, data["available"], data["ok"], data["incomplete"]]
                  for name, data in splits.items()]
    zone_rows = []
    for zone in report["zones"]:
        name = zone["name"]
        zone_rows.append([
            name, zone.get("n_points"),
            report["observed_row_counts"].get(name),
            report["disk_files"].get(name),
            _fmt_coord(report["coordinate_ranges"].get(name)),
        ])
    column_rows = []
    for name in report["schema_columns"]:
        info = report["column_ranges"].get(name, {})
        column_rows.append([name, info.get("unit") or "",
                            info.get("min"), info.get("max"),
                            info.get("note") or ""])
    param_rows = []
    train = report["params"].get("train", {})
    for i, name in enumerate(report["params_columns"]):
        lo = (train.get("min") or [None] * len(report["params_columns"]))
        hi = (train.get("max") or [None] * len(report["params_columns"]))
        param_rows.append([name, lo[i] if i < len(lo) else None,
                           hi[i] if i < len(hi) else None])
    checks = report["checks"]
    readiness = report["model_readiness"]
    memory = report["memory"]
    ratio = report.get("split_ratio", {})
    condition_rows = []
    for name, info in report.get("conditions", {}).items():
        condition_rows.append([
            name, _yes_no(info.get("present")),
            _yes_no(info.get("used_as_inputs")),
            info.get("train_min"), info.get("train_max"),
            info.get("train_unique"),
        ])

    parts = [
        "# 训练数据审计报告（自动生成）",
        "",
        f"- 生成时间（UTC）：`{report['generated_at']}`",
        f"- 数据根目录：`{report['root']}`",
        f"- 目录布局：`{report['layout']}`",
        f"- 文件 schema：`{report['schema_id']}` "
        f"（列：`{', '.join(report['schema_columns'])}`）",
        f"- 模型输出场：`{', '.join(report['output_fields'])}`",
        f"- 派生场：`{', '.join(report['derived_fields']) or '无'}`"
        f"（gamma={report['gamma']}）",
        f"- 输入参数列（{len(report['params_columns'])} 个）："
        f"`{', '.join(report['params_columns'])}`",
        "",
        "## 1. 样本数量（来自 manifest，不读取文件内容）",
        "",
        _md_table(["split", "可用", "完整", "不完整"], split_rows),
        "",
        f"实测可用占比：`{['%.4f' % v for v in ratio.get('available_normalized', [])]}`；"
        f"目标比例：`{ratio.get('expected')}` -> "
        f"`{['%.4f' % v for v in ratio.get('expected_normalized', [])]}`",
        "",
        "## 2. 区域与固定行数",
        "",
        _md_table(["zone", "规定行数", "实测行数", "参考目录文件数",
                   "坐标范围（y / z）"], zone_rows),
        "",
        "## 3. `.dat` 列与数值范围（抽样）",
        "",
        _md_table(["列", "单位", "最小值", "最大值", "说明"], column_rows),
        "",
        "## 4. 输入参数范围（训练集）",
        "",
        _md_table(["参数", "最小值", "最大值"], param_rows),
        "",
        "## 4-A. 工况输入（全部参与训练，不留出工况）",
        "",
        _md_table(["列", "存在", "作为输入", "训练集最小值", "训练集最大值",
                   "唯一值数"], condition_rows),
        "",
        "## 5. 检查结论",
        "",
        _md_table(["检查项", "结果"], [
            ["区域行数符合规格", _yes_no(checks["zone_row_counts_match_spec"])],
            ["所有算例完整", _yes_no(checks["all_cases_complete"])],
            ["抽样无 NaN/Inf", _yes_no(checks["no_nonfinite_in_sample"])],
            ["坐标逐算例变化", _yes_no(checks["coordinates_vary_across_cases"])],
            ["流体区域齐全", _yes_no(checks["fluid_zones_present"])],
            ["叶片壁面区域存在", _yes_no(checks["skin_zone_present"])],
            ["划分比例符合目标", _yes_no(checks["split_ratio_matches_expected"])],
            ["工况列全部作为输入", _yes_no(checks["condition_columns_used_as_inputs"])],
            ["训练集使用全部可用算例", _yes_no(checks["all_training_cases_selected"])],
            ["跨 split 重叠", str(checks["cross_split_overlap"] or "无")],
        ]),
        "",
        "## 6. 三种候选模型的可用性",
        "",
        _md_table(["模型路线", "判断"], [
            ["点云 / 参数化模型", _yes_no(readiness["point_cloud_models"])],
            ["U-Net / FNO（需栅格化适配器）", _yes_no(readiness["grid_models"])],
        ]),
        "",
        f"> {readiness['note']}",
        "",
        "## 7. 读取与内存（抽样估算）",
        "",
        f"- 抽样文件字节：`{memory['sample_file_bytes']}`",
        f"- 每算例平均字节：`{memory['mean_bytes_per_case_sampled']:.0f}`",
        f"- 全量估算：`{memory['estimated_total_bytes']:.3e}` bytes "
        f"≈ `{memory['estimated_total_gib']:.2f}` GiB",
        f"- 注意：{memory['note']}",
        "",
        "## 8. 数据来源与告警",
        "",
        "```json",
        json.dumps(report["manifest_provenance"], indent=2,
                   ensure_ascii=False, default=str),
        "```",
        "",
    ]
    return "\n".join(parts)


def write_audit(report: Mapping[str, object], json_path: str | Path,
                markdown_path: str | Path | None = None) -> None:
    json_path = Path(json_path)
    json_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(json.dumps(report, indent=2, ensure_ascii=False,
                                    default=str) + "\n", encoding="utf-8")
    if markdown_path:
        markdown_path = Path(markdown_path)
        markdown_path.parent.mkdir(parents=True, exist_ok=True)
        markdown_path.write_text(render_audit_markdown(report), encoding="utf-8")
