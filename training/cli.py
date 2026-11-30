"""Unified command line interface.

    python -m training.cli audit     --config configs/training/demo_primary_data.yaml
    python -m training.cli snapshot  --config ...
    python -m training.cli prepare   --config ...
    python -m training.cli train     --config ...
    python -m training.cli evaluate  --config ... --checkpoint runs/.../best.pt
    python -m training.cli make-dev-split --config ... --out configs/splits/...

Every command is configuration driven; changing N, model size, seed, batch
size, learning rate, budget or resume path never requires editing Python code.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Mapping

import numpy as np

from .config import (Config, ConfigError, REPO_ROOT, dump_config, load_config)
from .data import parser
from .data.manifest import ManifestError, build_manifest, _natural_sorted
from .data.schema import (FLUID_ZONE_NAMES, SchemaError, zones_from_config)
from .data.snapshot import SnapshotError, resolve_snapshot
from .data.validation import audit_dataset, write_audit
from .preprocess.cache import CacheError, GridCache, build_grid_cache
from .preprocess.grid import GridError
from .preprocess.normalize import (Normalizer, compute_stats, load_stats,
                                   save_stats)
from .preprocess.pca import (PCAError, ensure_compatible, fit_pca,
                             is_compatible, load_pca, save_pca)

# torch-dependent modules are imported lazily inside `cmd_train` / `cmd_evaluate`
# so that `audit`, `snapshot` and `prepare` work on a torch-less login node.

EXIT_OK = 0
EXIT_CLI = 2
EXIT_FAILURE = 4
EXIT_INTERRUPTED = 130


def _yaml_value(text: str):
    import yaml

    try:
        return yaml.safe_load(text)
    except Exception:  # noqa: BLE001 - fall back to the raw string
        return text


def _apply_overrides(items: Iterable[str]) -> dict:
    out = {}
    for item in items or []:
        if "=" not in item:
            raise ConfigError(f"--set expects key=value, got '{item}'")
        key, value = item.split("=", 1)
        out[key.strip()] = _yaml_value(value.strip())
    return out


def _print_kv(title: str, mapping: Mapping[str, object]) -> None:
    print(title)
    for key, value in mapping.items():
        print(f"  {key:<28} {value}")


def _preprocess_version(stats: Mapping[str, object], pca_model, cache: GridCache) -> str:
    parts = [
        f"cache:{cache.index.get('cache_version')}",
        f"grid:{cache.grid.fingerprint()}",
        f"norm:{stats.get('version')}:{stats.get('fit_samples')}",
    ]
    if pca_model is not None:
        parts.append(
            f"pca:{pca_model.meta.get('version')}:K{pca_model.n_components}:"
            f"fit{pca_model.meta.get('fit_samples')}")
    return "|".join(parts)


def _load_or_compute_stats(cache: GridCache, train_indices, cfg: Config,
                           *, force: bool, progress=print) -> dict:
    cfg_norm = cfg.section("preprocess.normalize")
    path = cache.cache_dir / "stats.json"
    if path.is_file() and not force:
        try:
            stats = load_stats(path)
        except Exception:  # noqa: BLE001 - stale/incompatible artifact
            stats = None
        if stats is not None:
            same = (
                stats.get("snapshot_id") == cache.snapshot_id
                and list(stats["fields"]["names"]) == cache.fields
                and list(stats["params"]["columns"]) == cache.params_columns
            )
            if same:
                if progress:
                    progress(f"[normalize] reuse {path}")
                return stats
            if progress:
                progress("[normalize] stored statistics do not match -> refit")
    stats = compute_stats(cache, train_indices,
                          eps=float(cfg_norm.get("eps", 1e-8)),
                          progress=progress)
    save_stats(stats, path)
    if progress:
        progress(f"[normalize] fitted on {stats['fit_samples']} training cases "
                 f"-> {path}")
    return stats


def _load_or_fit_pca(cache: GridCache, train_indices, normalizer: Normalizer,
                     cfg: Config, *, force: bool, progress=print):
    path = cache.cache_dir / "pca.npz"
    if path.is_file() and not force:
        try:
            model = load_pca(path)
        except Exception:  # noqa: BLE001
            model = None
        if model is not None and is_compatible(model, cache, normalizer.stats):
            if progress:
                progress(f"[pca] reuse {path} (K={model.n_components})")
            return model
        if progress:
            progress("[pca] stored basis is incompatible -> refit")
    pca_cfg = cfg.section("preprocess.pca")
    random_state = pca_cfg.get("random_state")
    artifacts = fit_pca(
        cache, train_indices, normalizer,
        n_components=int(pca_cfg.get("n_components", 100)),
        variance_threshold=pca_cfg.get("variance_threshold"),
        max_fit_samples=pca_cfg.get("max_fit_samples"),
        svd_solver=str(pca_cfg.get("svd_solver", "randomized")),
        random_state=(cfg.seed if random_state is None else int(random_state)),
        whiten=bool(pca_cfg.get("whiten", False)),
        progress=progress,
    )
    save_pca(artifacts, path)
    if progress:
        progress(f"[pca] fitted K={artifacts['meta']['n_components']} "
                 f"on {artifacts['meta']['fit_samples']} training cases "
                 f"(cumulative variance "
                 f"{artifacts['meta']['cumulative_variance']:.4f}) -> {path}")
    return load_pca(path)


def _prepare_pipeline(cfg: Config, *, force_cache: bool = False,
                      force_stats: bool = False, force_pca: bool = False,
                      progress=print) -> dict:
    manifest = build_manifest(cfg)
    snapshot, snapshot_path = resolve_snapshot(manifest, cfg)
    if progress:
        counts = {split: snapshot["splits"][split]["selected"]
                  for split in snapshot["splits"]}
        progress(f"[snapshot] {snapshot['snapshot_id']} "
                 f"(selected per split: {counts}) -> {snapshot_path}")
    cache = build_grid_cache(cfg, manifest, snapshot, force=force_cache,
                             progress=progress)
    train_indices = cache.indices_for_split("train")
    if len(train_indices) == 0:
        raise CacheError("the training split has no samples after the snapshot")
    stats = _load_or_compute_stats(cache, train_indices, cfg,
                                   force=force_stats, progress=progress)
    normalizer = Normalizer(stats)
    pca_model = None
    if cfg.model_name == "pca_mlp":
        pca_model = _load_or_fit_pca(cache, train_indices, normalizer, cfg,
                                     force=force_pca, progress=progress)
    return {
        "manifest": manifest,
        "snapshot": snapshot,
        "snapshot_path": Path(snapshot_path),
        "cache": cache,
        "train_indices": train_indices,
        "stats": stats,
        "normalizer": normalizer,
        "pca_model": pca_model,
    }


def _build_optimizer(cfg: Config, model):
    import torch

    name = str(cfg.get("training.optimizer", "adam")).lower()
    lr = float(cfg.get("training.learning_rate"))
    wd = float(cfg.get("training.weight_decay", 0.0))
    if name == "adam":
        return torch.optim.Adam(model.parameters(), lr=lr, weight_decay=wd)
    if name == "adamw":
        return torch.optim.AdamW(model.parameters(), lr=lr, weight_decay=wd)
    if name == "sgd":
        return torch.optim.SGD(model.parameters(), lr=lr, momentum=0.9,
                               weight_decay=wd)
    raise ConfigError(f"unknown training.optimizer '{name}'")


def _build_scheduler(cfg: Config, optimizer):
    import torch

    kind = str(cfg.get("training.scheduler", "none")).lower()
    kwargs = dict(cfg.section("training.scheduler_kwargs"))
    max_epochs = int(cfg.get("training.max_epochs"))
    if kind in ("none", ""):
        return None
    if kind == "cosine":
        kwargs.setdefault("T_max", max_epochs)
        return torch.optim.lr_scheduler.CosineAnnealingLR(optimizer, **kwargs)
    if kind == "step":
        kwargs.setdefault("step_size", max(1, max_epochs // 10))
        kwargs.setdefault("gamma", 0.5)
        return torch.optim.lr_scheduler.StepLR(optimizer, **kwargs)
    if kind == "plateau":
        return torch.optim.lr_scheduler.ReduceLROnPlateau(
            optimizer, mode="min", **kwargs)
    raise ConfigError(f"unknown training.scheduler '{kind}'")


def _resolve_run_dir(cfg: Config, run_dir: str | None, resume: bool) -> Path:
    base = (Path(run_dir) if run_dir
            else cfg.run_root / str(cfg.get("run.run_name") or cfg.experiment_name))
    base = cfg.resolve_repo_path(base)
    if base.exists() and any(base.iterdir()) and not resume:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        new_base = base.with_name(f"{base.name}_{stamp}")
        print(f"warning: {base} already exists and is not empty; writing to "
              f"{new_base} instead (use --run-dir/--resume to control this)")
        base = new_base
    base.mkdir(parents=True, exist_ok=True)
    return base


def _plot_history(run_dir: Path, history) -> None:
    if not history:
        return
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:  # pragma: no cover - optional dependency
        return
    epochs = [row["epoch"] for row in history]
    fig, ax = plt.subplots(1, 2, figsize=(11, 4))
    ax[0].plot(epochs, [row["train_loss"] for row in history], label="train")
    ax[0].plot(epochs, [row["val_loss"] for row in history], label="val")
    ax[0].set_xlabel("epoch")
    ax[0].set_ylabel("loss (normalised)")
    ax[0].set_yscale("log")
    ax[0].legend()
    ax[1].plot(epochs, [row.get("val_rel_l2") for row in history])
    ax[1].set_xlabel("epoch")
    ax[1].set_ylabel("val relative L2 (PROVISIONAL)")
    ax[1].set_yscale("log")
    fig.tight_layout()
    plots = run_dir / "plots"
    plots.mkdir(parents=True, exist_ok=True)
    fig.savefig(plots / "training_curves.png", dpi=140)
    plt.close(fig)


def _write_per_case_csv(path: Path, rows) -> None:
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = list(rows[0].keys())
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def _write_run_artifacts(run_dir: Path, cfg: Config, snapshot: Mapping,
                         snapshot_path: Path, model_info: Mapping, stats,
                         pca_model, cache: GridCache, preprocess_version: str,
                         extra: Mapping | None = None) -> None:
    from .engine.reproducibility import write_environment, write_git_commit

    dump_config(cfg, run_dir / "config.yaml")
    (run_dir / "dataset_snapshot.json").write_text(
        json.dumps(dict(snapshot), indent=2, default=str) + "\n", encoding="utf-8")
    model_payload = dict(model_info)
    model_payload["preprocess_version"] = preprocess_version
    model_payload["snapshot_id"] = snapshot["snapshot_id"]
    model_payload["snapshot_path"] = str(snapshot_path)
    model_payload["cache_dir"] = str(cache.cache_dir)
    model_payload["cache_coverage"] = cache.coverage
    if extra:
        model_payload.update(dict(extra))
    (run_dir / "model_info.json").write_text(
        json.dumps(model_payload, indent=2, default=str) + "\n", encoding="utf-8")
    write_environment(run_dir / "environment.txt")
    write_git_commit(run_dir / "git_commit.txt")
    preproc = run_dir / "preprocessing"
    preproc.mkdir(parents=True, exist_ok=True)
    save_stats(stats, preproc / "stats.json")
    (preproc / "grid.json").write_text(
        json.dumps(cache.grid.to_dict(), indent=2) + "\n", encoding="utf-8")
    (preproc / "cache_info.json").write_text(
        json.dumps({"cache_dir": str(cache.cache_dir),
                    "coverage": cache.coverage,
                    "bbox_info": cache.index.get("bbox_info")},
                   indent=2) + "\n", encoding="utf-8")
    if pca_model is not None:
        save_pca({"components": pca_model.components, "mean": pca_model.mean,
                  "whiten_scale": pca_model.whiten_scale,
                  "explained_variance": pca_model.explained_variance,
                  "explained_variance_ratio": pca_model.explained_variance_ratio,
                  "meta": pca_model.meta}, preproc / "pca.npz")


def cmd_audit(args, cfg: Config) -> int:
    report = audit_dataset(cfg, sample_size=args.sample_size)
    counts = {split: f"{data['ok']}/{data['available']} complete"
              for split, data in report["splits"].items()}
    _print_kv("dataset audit", {
        "root": report["root"],
        "layout": report["layout"],
        "schema": report["schema_id"],
        "n_columns": len(report["schema_columns"]),
        "params_dim": len(report["params_columns"]),
        "splits": counts,
        "sample_nonfinite": report["sample"]["nonfinite"],
        "point_cloud_ready": report["model_readiness"]["point_cloud_models"],
        "grid_models_ready": report["model_readiness"]["grid_models"],
    })
    if args.write:
        json_path = (Path(args.json) if args.json else
                     cfg.resolve_repo_path("dataset/audit/training_data_audit.json"))
        md_path = (Path(args.markdown) if args.markdown else
                   cfg.resolve_repo_path("docs/TRAINING_DATA_AUDIT.generated.md"))
        write_audit(report, json_path, md_path)
        print(f"wrote {json_path}")
        print(f"wrote {md_path}")
    else:
        print("(read-only audit; pass --write to save JSON + Markdown)")
    return EXIT_OK


def cmd_snapshot(args, cfg: Config) -> int:
    manifest = build_manifest(cfg)
    snapshot, path = resolve_snapshot(manifest, cfg)
    counts = {split: snapshot["splits"][split]["selected"]
              for split in snapshot["splits"]}
    _print_kv("dataset snapshot", {
        "snapshot_id": snapshot["snapshot_id"],
        "path": path,
        "selection_rule": snapshot["selection_rule"],
        "selected": counts,
    })
    return EXIT_OK


def cmd_prepare(args, cfg: Config) -> int:
    pipe = _prepare_pipeline(cfg, force_cache=args.force_cache,
                             force_stats=args.force_stats,
                             force_pca=args.force_pca)
    cache = pipe["cache"]
    _print_kv("prepared data", {
        "snapshot_id": pipe["snapshot"]["snapshot_id"],
        "cache_dir": cache.cache_dir,
        "cases": len(cache),
        "grid": f"{cache.grid.height}x{cache.grid.width}",
        "fields": cache.fields,
        "params_dim": cache.params_dim,
        "train_cases": len(pipe["train_indices"]),
        "coverage_mean": cache.coverage.get("mean"),
        "coverage_min": cache.coverage.get("min"),
        "stats": str(cache.cache_dir / "stats.json"),
        "pca": (str(cache.cache_dir / "pca.npz")
                if pipe["pca_model"] is not None else None),
        "pca_K": (pipe["pca_model"].n_components
                  if pipe["pca_model"] is not None else None),
    })
    return EXIT_OK


def cmd_make_dev_split(args, cfg: Config) -> int:
    root = cfg.data_root
    layout = str(cfg.get("data.layout")).lower()
    data_subdir = str(cfg.get("data.data_subdir") or "")
    template = str(cfg.get("data.case_id.filename_template"))
    regex = str(cfg.get("data.case_id.regex") or "") or None
    zones = zones_from_config(cfg.get("data.zones"))
    zone_names = [zone.name for zone in zones]
    reference = next((z for z in zone_names if z in FLUID_ZONE_NAMES),
                     zone_names[0])
    if layout == "cfx":
        ids_by_split = {}
        for split in ("train", "val", "test"):
            ids_by_split[split] = _natural_sorted(parser.discover_case_ids(
                root, split, layout=layout, data_subdir=data_subdir,
                reference_zone=reference, filename_template=template,
                case_regex=regex))
        if not ids_by_split["train"]:
            raise ManifestError(
                "could not discover any training case; check data.root/layout")
        provenance = "PER_SPLIT_DIRECTORIES_DEVELOPMENT_ONLY"
        seed, ratios = None, None
    else:
        ids_all = _natural_sorted(parser.discover_case_ids(
            root, "all", layout=layout, data_subdir=data_subdir,
            reference_zone=reference, filename_template=template,
            case_regex=regex))
        if not ids_all:
            raise ManifestError("no case files discovered for the flat dataset")
        seed = int(args.seed if args.seed is not None else cfg.seed)
        target = [float(v) for v in cfg.get("data.split_ratio")]
        target_total = sum(target)
        train_ratio = (float(args.train_ratio) if args.train_ratio is not None
                       else target[0] / target_total)
        val_ratio = (float(args.val_ratio) if args.val_ratio is not None
                     else target[1] / target_total)
        if train_ratio <= 0 or val_ratio < 0 or train_ratio + val_ratio >= 1:
            raise ConfigError(
                f"invalid split ratios: train={train_ratio}, val={val_ratio}"
            )
        rng = np.random.default_rng(seed)
        perm = rng.permutation(len(ids_all))
        n = len(ids_all)
        n_train = min(max(int(round(n * train_ratio)), 1), n)
        n_val = min(max(int(round(n * val_ratio)), 0), n - n_train)
        ids_by_split = {
            "train": _natural_sorted(ids_all[i] for i in perm[:n_train]),
            "val": _natural_sorted(ids_all[i] for i in perm[n_train:n_train + n_val]),
            "test": _natural_sorted(ids_all[i] for i in perm[n_train + n_val:]),
        }
        provenance = "DEVELOPMENT_ONLY"
        ratios = {"train": train_ratio, "val": val_ratio,
                  "test": 1.0 - train_ratio - val_ratio}
    payload = {
        "provenance": provenance,
        "description": (
            "Generated by `python -m training.cli make-dev-split`. "
            "DEVELOPMENT_ONLY: not an official train/validation/test split; "
            "must not be used for formal scaling-law conclusions."),
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "seed": seed,
        "ratios": ratios,
        "root": str(root),
        "counts": {split: len(ids) for split, ids in ids_by_split.items()},
        "splits": ids_by_split,
    }
    out = Path(args.out) if args.out else cfg.resolve_repo_path(
        "configs/splits/dev_split.json")
    out = out if out.is_absolute() else (REPO_ROOT / out)
    if out.exists() and not args.force:
        raise ConfigError(f"{out} already exists; pass --force to overwrite")
    (out.parent).mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {out} (counts: {payload['counts']})")
    return EXIT_OK


def cmd_train(args, cfg: Config) -> int:
    import torch

    from .data.dataset import make_dataloaders
    from .engine.checkpoint import load_checkpoint
    from .engine.reproducibility import seed_everything, select_device
    from .models import build_model

    seed_everything(cfg.seed, bool(cfg.get("experiment.deterministic")))
    device = select_device(str(cfg.get("training.device", "auto")))
    pipe = _prepare_pipeline(cfg, force_cache=args.force_cache,
                             force_stats=args.force_stats,
                             force_pca=args.force_pca)
    cache = pipe["cache"]
    snapshot = pipe["snapshot"]
    normalizer = pipe["normalizer"]
    pca_model = pipe["pca_model"]
    fields = cache.fields

    model, model_info = build_model(
        cfg, params_dim=cache.params_dim, field_channels=cache.channels,
        height=cache.grid.height, width=cache.grid.width, pca_model=pca_model)
    model_info["fields"] = fields
    model.to(device)

    initialization = str(cfg.get("experiment.initialization")).upper()
    resume_ref = args.resume or cfg.get("checkpoint.resume")
    resume_path = None
    if resume_ref:
        candidate = Path(str(resume_ref)).expanduser()
        if not candidate.is_file():
            candidate = cfg.resolve_repo_path(candidate)
        if not candidate.is_file():
            raise ConfigError(f"resume checkpoint not found: {resume_ref}")
        resume_path = candidate
    checkpoint = None
    if resume_path is not None:
        checkpoint = load_checkpoint(resume_path, map_location="cpu")
        if checkpoint["snapshot_id"] != snapshot["snapshot_id"]:
            raise ConfigError(
                f"checkpoint snapshot {checkpoint['snapshot_id']} != current "
                f"snapshot {snapshot['snapshot_id']}; refusing to resume across "
                f"data snapshots")
        if checkpoint["model_info"].get("model_family") != model_info["model_family"]:
            raise ConfigError(
                "checkpoint model family differs from model.name in the config")
        if int(checkpoint["model_info"].get("params_dim", -1)) != cache.params_dim:
            raise ConfigError("checkpoint parameter dimension differs from data")
        model.load_state_dict(checkpoint["model_state"])
        initialization = "CONTINUED_FROM_CHECKPOINT"
    elif initialization == "CONTINUED_FROM_CHECKPOINT":
        raise ConfigError(
            "experiment.initialization=CONTINUED_FROM_CHECKPOINT requires "
            "checkpoint.resume (or --resume)")

    optimizer = _build_optimizer(cfg, model)
    scheduler = _build_scheduler(cfg, optimizer)
    amp = str(cfg.get("training.amp", "off"))
    scaler = torch.amp.GradScaler("cuda", enabled=(
        amp == "fp16" and device.type == "cuda"))
    start_epoch = global_step = 0
    best_val = float("inf")
    best_epoch = 0
    history = []
    if checkpoint is not None:
        if checkpoint.get("optimizer_state"):
            optimizer.load_state_dict(checkpoint["optimizer_state"])
        if checkpoint.get("scheduler_state") and scheduler is not None:
            scheduler.load_state_dict(checkpoint["scheduler_state"])
        if checkpoint.get("scaler_state"):
            scaler.load_state_dict(checkpoint["scaler_state"])
        start_epoch = int(checkpoint["epoch"])
        global_step = int(checkpoint["global_step"])
        best_val = float(checkpoint["best_val"])
        best_epoch = int(checkpoint["best_epoch"])
        history = list(checkpoint.get("history") or [])
        from .engine.checkpoint import restore_rng_state

        restore_rng_state(checkpoint.get("rng") or {})

    batch_size = int(cfg.get("training.batch_size"))
    num_workers = int(cfg.get("training.num_workers", 0))
    loaders = make_dataloaders(
        cache, normalizer, train_indices=pipe["train_indices"],
        val_indices=cache.indices_for_split("val"),
        batch_size=batch_size, num_workers=num_workers,
        pin_memory=bool(cfg.get("data.pin_memory", False)) and device.type == "cuda",
        seed=cfg.seed)
    if "train" not in loaders or len(loaders["train"].dataset) == 0:
        raise ConfigError("training split is empty after the snapshot")
    if "val" not in loaders or len(loaders["val"].dataset) == 0:
        raise ConfigError(
            "validation split is empty; early stopping and model selection "
            "require a non-empty validation split")

    preprocess_version = _preprocess_version(pipe["stats"], pca_model, cache)
    plan = {
        "experiment": cfg.experiment_name,
        "model": cfg.model_name,
        "trainable_parameters_P": model_info["trainable_parameters_P"],
        "pca_dimension_K": model_info.get("pca_dimension_K"),
        "N_train": len(pipe["train_indices"]),
        "N_val": len(cache.indices_for_split("val")),
        "N_test": len(cache.indices_for_split("test")),
        "params_dim": cache.params_dim,
        "grid": f"{cache.grid.height}x{cache.grid.width}",
        "fields": fields,
        "device": str(device),
        "batch_size": batch_size,
        "max_epochs": int(cfg.get("training.max_epochs")),
        "initialization": initialization,
        "snapshot_id": snapshot["snapshot_id"],
        "preprocess_version": preprocess_version,
    }
    _print_kv("training plan", plan)
    if args.dry_run:
        print("(dry run: nothing was written and no training was started)")
        return EXIT_OK
    return _run_training(cfg, pipe, model, model_info, optimizer, scheduler,
                         scaler, device, loaders, amp, initialization,
                         start_epoch, global_step, best_val, best_epoch, history,
                         preprocess_version, args)


def _run_training(cfg: Config, pipe, model, model_info, optimizer, scheduler,
                  scaler, device, loaders, amp, initialization, start_epoch,
                  global_step, best_val, best_epoch, history,
                  preprocess_version, args) -> int:
    import torch

    from .data.dataset import make_loader
    from .engine.checkpoint import load_checkpoint
    from .engine.evaluator import evaluate_loader, evaluate_points, save_metrics
    from .engine.losses import build_loss
    from .engine.metrics import PROVISIONAL_NOTE
    from .engine.trainer import Trainer

    cache = pipe["cache"]
    snapshot = pipe["snapshot"]
    normalizer = pipe["normalizer"]
    fields = cache.fields
    resume = start_epoch > 0
    run_dir = _resolve_run_dir(cfg, args.run_dir, resume=resume)
    _write_run_artifacts(
        run_dir, cfg, snapshot, pipe["snapshot_path"], model_info,
        pipe["stats"], pipe["pca_model"], cache, preprocess_version,
        extra={"initialization": initialization,
               "N_train": len(pipe["train_indices"]),
               "N_val": len(cache.indices_for_split("val")),
               "N_test": len(cache.indices_for_split("test"))})
    criterion = build_loss(cfg).to(device)
    trainer = Trainer(
        cfg=cfg, model=model, model_info=model_info, criterion=criterion,
        optimizer=optimizer, scheduler=scheduler, device=device,
        run_dir=run_dir, train_loader=loaders["train"],
        val_loader=loaders.get("val"), normalizer=normalizer, fields=fields,
        snapshot_id=snapshot["snapshot_id"],
        preprocess_version=preprocess_version,
        grid_coords=cache.grid.coord_channels(), start_epoch=start_epoch,
        global_step=global_step, best_val=best_val, best_epoch=best_epoch,
        history=history, scaler=scaler, initialization=initialization,
    )
    summary = trainer.fit()

    best_path = run_dir / "best.pt"
    last_path = run_dir / "last.pt"
    eval_path = best_path if best_path.is_file() else last_path
    if eval_path.is_file():
        payload = load_checkpoint(eval_path, map_location="cpu")
        model.load_state_dict(payload["model_state"])
        model.to(device)

    batch_size = int(cfg.get("training.batch_size"))
    num_workers = int(cfg.get("training.num_workers", 0))
    pin_memory = bool(cfg.get("data.pin_memory", False)) and device.type == "cuda"
    eval_kwargs = dict(
        device=device, normalizer=normalizer, fields=fields,
        criterion=criterion, input_kind=model_info["input_kind"],
        include_coords=model_info["include_coords"],
        grid_coords=cache.grid.coord_channels(), amp=amp,
        coeff_weight=float(cfg.get("loss.coeff_weight", 1.0)),
        field_weight=float(cfg.get("loss.field_weight", 1.0)))

    val_result = evaluate_loader(
        model, loaders["val"], collect_per_case=bool(
            cfg.get("evaluation.per_case_csv", True)), **eval_kwargs)
    test_result = None
    if args.evaluate_test:
        test_indices = cache.indices_for_split("test")
        if len(test_indices) == 0:
            raise ConfigError("--evaluate-test requested but the test split is empty")
        test_loader = make_loader(
            cache, normalizer, test_indices, batch_size=batch_size,
            num_workers=num_workers, pin_memory=pin_memory, shuffle=False,
            seed=cfg.seed)
        test_result = evaluate_loader(
            model, test_loader, collect_per_case=bool(
                cfg.get("evaluation.per_case_csv", True)), **eval_kwargs)

    point_val = None
    point_test = None
    if bool(cfg.get("evaluation.point_level", False)):
        point_val = evaluate_points(
            model, manifest=pipe["manifest"], snapshot=snapshot, cache=cache,
            normalizer=normalizer, device=device, split="val", fields=fields,
            input_kind=model_info["input_kind"],
            include_coords=model_info["include_coords"],
            max_cases=cfg.get("evaluation.max_eval_cases"), amp=amp)
        if test_result is not None:
            point_test = evaluate_points(
                model, manifest=pipe["manifest"], snapshot=snapshot, cache=cache,
                normalizer=normalizer, device=device, split="test", fields=fields,
                input_kind=model_info["input_kind"],
                include_coords=model_info["include_coords"],
                max_cases=cfg.get("evaluation.max_eval_cases"), amp=amp)

    metrics = {
        "provisional": True,
        "note": PROVISIONAL_NOTE,
        "experiment": cfg.experiment_name,
        "model_family": model_info["model_family"],
        "trainable_parameters_P": model_info["trainable_parameters_P"],
        "pca_dimension_K": model_info.get("pca_dimension_K"),
        "N": len(pipe["train_indices"]),
        "dataset_snapshot": snapshot["snapshot_id"],
        "preprocess_version": preprocess_version,
        "seed": cfg.seed,
        "initialization": initialization,
        "best_epoch": summary["best_epoch"],
        "optimizer_steps": summary["global_step"],
        "training_time_s": summary["elapsed_s"],
        "gpu_time_s": summary["gpu_time_s"],
        "stop_reason": summary["stop_reason"],
        "val_loss": val_result["loss"],
        "val": val_result["metrics"],
        "test": (None if test_result is None else {
            "loss": test_result["loss"],
            "metrics": test_result["metrics"],
            "note": "test evaluated once after training; never used for "
                    "gradients, early stopping, hyper-parameters or checkpoint "
                    "selection",
        }),
        "point_level_val": point_val,
        "point_level_test": point_test,
        "cache_coverage": cache.coverage,
        "run_dir": str(run_dir),
    }
    save_metrics(metrics, run_dir / "metrics.json")
    if bool(cfg.get("evaluation.per_case_csv", True)):
        _write_per_case_csv(run_dir / "per_case_val.csv", val_result["per_case"])
        if test_result is not None:
            _write_per_case_csv(run_dir / "per_case_test.csv",
                                test_result["per_case"])
    if bool(cfg.get("run.save_plots", True)):
        _plot_history(run_dir, trainer.history)
    _print_kv("training finished", {
        "run_dir": run_dir,
        "best_epoch": summary["best_epoch"],
        "best_monitor": summary["best_val"],
        "val_rel_l2": val_result["metrics"].get("rel_l2"),
        "val_rmse": val_result["metrics"].get("rmse"),
        "test_rel_l2": (test_result["metrics"].get("rel_l2")
                        if test_result else "not evaluated"),
        "stop_reason": summary["stop_reason"],
        "metrics": run_dir / "metrics.json",
    })
    return EXIT_OK


def cmd_evaluate(args, cfg: Config) -> int:
    import torch

    from .data.dataset import make_loader
    from .engine.checkpoint import load_checkpoint
    from .engine.evaluator import evaluate_loader, evaluate_points, save_metrics
    from .engine.losses import build_loss
    from .engine.metrics import PROVISIONAL_NOTE
    from .engine.reproducibility import seed_everything, select_device
    from .models import build_model

    seed_everything(cfg.seed, False)
    device = select_device(str(cfg.get("training.device", "auto")))
    pipe = _prepare_pipeline(cfg, force_cache=False, force_stats=False,
                             force_pca=False)
    cache = pipe["cache"]
    snapshot = pipe["snapshot"]
    model, model_info = build_model(
        cfg, params_dim=cache.params_dim, field_channels=cache.channels,
        height=cache.grid.height, width=cache.grid.width,
        pca_model=pipe["pca_model"])
    model_info["fields"] = cache.fields
    checkpoint_path = Path(args.checkpoint)
    if not checkpoint_path.is_file():
        checkpoint_path = cfg.resolve_repo_path(checkpoint_path)
    payload = load_checkpoint(checkpoint_path, map_location="cpu")
    if payload["snapshot_id"] != snapshot["snapshot_id"]:
        raise ConfigError(
            f"checkpoint snapshot {payload['snapshot_id']} != current snapshot "
            f"{snapshot['snapshot_id']}")
    if payload["model_info"].get("model_family") != model_info["model_family"]:
        raise ConfigError("checkpoint model family differs from the config")
    model.load_state_dict(payload["model_state"])
    model.to(device)
    split = str(args.split)
    indices = cache.indices_for_split(split)
    if len(indices) == 0:
        raise ConfigError(f"split '{split}' has no samples in the cache")
    amp = str(cfg.get("training.amp", "off"))
    loader = make_loader(
        cache, pipe["normalizer"], indices,
        batch_size=int(cfg.get("training.batch_size")),
        num_workers=int(cfg.get("training.num_workers", 0)),
        pin_memory=bool(cfg.get("data.pin_memory", False)) and device.type == "cuda",
        shuffle=False, seed=cfg.seed)
    criterion = build_loss(cfg).to(device)
    result = evaluate_loader(
        model, loader, device=device, normalizer=pipe["normalizer"],
        fields=cache.fields, criterion=criterion,
        input_kind=model_info["input_kind"],
        include_coords=model_info["include_coords"],
        grid_coords=cache.grid.coord_channels(), amp=amp,
        collect_per_case=bool(cfg.get("evaluation.per_case_csv", True)),
        coeff_weight=float(cfg.get("loss.coeff_weight", 1.0)),
        field_weight=float(cfg.get("loss.field_weight", 1.0)))
    point_result = None
    if bool(cfg.get("evaluation.point_level", False)):
        point_result = evaluate_points(
            model, manifest=pipe["manifest"], snapshot=snapshot, cache=cache,
            normalizer=pipe["normalizer"], device=device, split=split,
            fields=cache.fields, input_kind=model_info["input_kind"],
            include_coords=model_info["include_coords"],
            max_cases=cfg.get("evaluation.max_eval_cases"), amp=amp)
    metrics = {
        "provisional": True,
        "note": PROVISIONAL_NOTE,
        "split": split,
        "model_family": model_info["model_family"],
        "trainable_parameters_P": model_info["trainable_parameters_P"],
        "pca_dimension_K": model_info.get("pca_dimension_K"),
        "dataset_snapshot": snapshot["snapshot_id"],
        "checkpoint": str(checkpoint_path),
        "checkpoint_initialization": payload.get("initialization"),
        "checkpoint_epoch": payload.get("epoch"),
        "loss": result["loss"],
        "metrics": result["metrics"],
        "point_level": point_result,
        "cache_coverage": cache.coverage,
    }
    out = (Path(args.out) if args.out else
           checkpoint_path.parent / f"metrics_{split}.json")
    save_metrics(metrics, out)
    if bool(cfg.get("evaluation.per_case_csv", True)):
        _write_per_case_csv(out.parent / f"per_case_{split}.csv",
                            result["per_case"])
    _print_kv("evaluation", {
        "split": split,
        "cases": result["cases"],
        "loss": result["loss"],
        "rel_l2": result["metrics"].get("rel_l2"),
        "rmse": result["metrics"].get("rmse"),
        "point_level": "yes" if point_result else "no",
        "out": out,
    })
    return EXIT_OK



def build_parser() -> argparse.ArgumentParser:
    arg_parser = argparse.ArgumentParser(
        prog="python -m training.cli",
        description="Configuration-driven training/evaluation for the 2-D "
                    "compressor cascade scaling-law study.")
    sub = arg_parser.add_subparsers(dest="command", required=True)

    def add_common(sp):
        sp.add_argument("--config", required=True,
                        help="YAML experiment configuration")
        sp.add_argument("--set", dest="overrides", action="append", default=[],
                        metavar="KEY=VALUE",
                        help="override any dotted configuration key (repeatable)")

    sp = sub.add_parser("audit", help="read-only dataset audit")
    add_common(sp)
    sp.add_argument("--sample-size", type=int, default=25,
                    help="cases sampled per split for value statistics")
    sp.add_argument("--write", action="store_true",
                    help="write JSON + Markdown reports")
    sp.add_argument("--json", default=None, help="output JSON path")
    sp.add_argument("--markdown", default=None, help="output Markdown path")

    sp = sub.add_parser("snapshot", help="build/reuse a versioned snapshot")
    add_common(sp)

    sp = sub.add_parser("prepare", help="build/reuse cache, statistics and PCA")
    add_common(sp)
    sp.add_argument("--force-cache", action="store_true")
    sp.add_argument("--force-stats", action="store_true")
    sp.add_argument("--force-pca", action="store_true")

    sp = sub.add_parser("train", help="train one model from a YAML config")
    add_common(sp)
    sp.add_argument("--run-dir", default=None,
                    help="override run.dir/<name>")
    sp.add_argument("--resume", default=None,
                    help="checkpoint path to continue from")
    sp.add_argument("--dry-run", action="store_true",
                    help="resolve data/model/P and exit without writing")
    sp.add_argument("--evaluate-test", action="store_true",
                    help="evaluate the test split once after training")
    sp.add_argument("--force-cache", action="store_true")
    sp.add_argument("--force-stats", action="store_true")
    sp.add_argument("--force-pca", action="store_true")

    sp = sub.add_parser("evaluate", help="evaluate a checkpoint on one split")
    add_common(sp)
    sp.add_argument("--checkpoint", required=True)
    sp.add_argument("--split", default="val",
                    choices=("train", "val", "test"))
    sp.add_argument("--out", default=None)

    sp = sub.add_parser("make-dev-split",
                        help="create an explicit DEVELOPMENT_ONLY split file")
    add_common(sp)
    sp.add_argument("--out", default=None)
    sp.add_argument("--seed", type=int, default=None)
    sp.add_argument("--train-ratio", type=float, default=None,
                    help="override the config's train fraction")
    sp.add_argument("--val-ratio", type=float, default=None,
                    help="override the config's validation fraction")
    sp.add_argument("--force", action="store_true")
    return arg_parser


_HANDLERS = {
    "audit": cmd_audit,
    "snapshot": cmd_snapshot,
    "prepare": cmd_prepare,
    "train": cmd_train,
    "evaluate": cmd_evaluate,
    "make-dev-split": cmd_make_dev_split,
}


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        cfg = load_config(args.config, _apply_overrides(
            getattr(args, "overrides", [])))
        return _HANDLERS[args.command](args, cfg)
    except (ConfigError, ManifestError, SchemaError, SnapshotError,
            CacheError, PCAError, GridError, parser.ParseError,
            FileNotFoundError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_CLI
    except KeyboardInterrupt:
        print("interrupted by user", file=sys.stderr)
        return EXIT_INTERRUPTED
    except Exception as exc:  # noqa: BLE001 - explicit failure code
        print(f"unexpected error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_FAILURE


if __name__ == "__main__":
    sys.exit(main())
