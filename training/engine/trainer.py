"""Shared training loop: AMP, early stopping, checkpoints and safe stop.

Design notes
------------
* Validation is used for model selection / early stopping only.
* Test data never enters this loop (it is not even passed to the Trainer).
* A checkpoint is written on the best validation metric and at the end of every
  epoch; SIGTERM/SIGUSR1 (Slurm preemption) triggers a graceful save-and-exit.
* ``initialization`` is recorded verbatim: FROM_SCRATCH or
  CONTINUED_FROM_CHECKPOINT, so development continuations can never be
  mistaken for official scaling-law points.
"""

from __future__ import annotations

import csv
import json
import os
import signal
import time
from contextlib import nullcontext
from pathlib import Path
from typing import Mapping, Sequence

import numpy as np
import torch

from ..models.common import build_condition_tensor
from .checkpoint import save_checkpoint
from .metrics import FieldMetricAccumulator


class EarlyStopper:
    def __init__(self, *, enabled: bool, patience: int, min_delta: float,
                 best: float = float("inf"), bad_epochs: int = 0):
        self.enabled = bool(enabled)
        self.patience = int(patience)
        self.min_delta = float(min_delta)
        self.best = float(best)
        self.bad_epochs = int(bad_epochs)

    def step(self, value: float) -> tuple[bool, bool]:
        if value is None or not np.isfinite(value):
            self.bad_epochs += 1
            return False, self.enabled and self.bad_epochs >= self.patience
        if value < self.best - self.min_delta:
            self.best = float(value)
            self.bad_epochs = 0
            return True, False
        self.bad_epochs += 1
        return False, self.enabled and self.bad_epochs >= self.patience


class Trainer:
    def __init__(self, *, cfg, model, model_info, criterion, optimizer,
                 scheduler, device: torch.device, run_dir: Path,
                 train_loader, val_loader, normalizer, fields: Sequence[str],
                 snapshot_id: str, preprocess_version: str,
                 grid_coords: np.ndarray | None = None,
                 start_epoch: int = 0, global_step: int = 0,
                 best_val: float = float("inf"), best_epoch: int = 0,
                 history: list | None = None, scaler=None,
                 initialization: str = "FROM_SCRATCH"):
        self.cfg = cfg
        self.model = model
        self.model_info = dict(model_info)
        self.criterion = criterion
        self.optimizer = optimizer
        self.scheduler = scheduler
        self.device = device
        self.run_dir = Path(run_dir)
        self.train_loader = train_loader
        self.val_loader = val_loader
        self.normalizer = normalizer
        self.fields = list(fields)
        self.snapshot_id = snapshot_id
        self.preprocess_version = preprocess_version
        self.start_epoch = int(start_epoch)
        self.global_step = int(global_step)
        self.best_val = float(best_val)
        self.best_epoch = int(best_epoch)
        self.history = list(history or [])
        self.initialization = str(initialization).upper()
        self.max_epochs = int(cfg.get("training.max_epochs"))
        self.max_steps = cfg.get("training.max_steps")
        self.amp = str(cfg.get("training.amp", "off")).lower()
        self.include_coords = bool(self.model_info.get("include_coords", True))
        self.input_kind = str(self.model_info.get("input_kind", "image"))
        self.is_pca = hasattr(self.model, "predict_coeffs")
        self.coeff_weight = float(cfg.get("loss.coeff_weight", 1.0))
        self.field_weight = float(cfg.get("loss.field_weight", 1.0))
        self.grad_accum = max(int(cfg.get("training.grad_accum_steps", 1)), 1)
        self.grad_clip = cfg.get("training.grad_clip")
        self.max_wall_seconds = (
            float(cfg.get("training.max_wall_hours")) * 3600.0
            if cfg.get("training.max_wall_hours") is not None else None)
        self.save_best = bool(cfg.get("checkpoint.save_best", True))
        self.save_last = bool(cfg.get("checkpoint.save_last", True))
        self.save_every = max(int(cfg.get("checkpoint.save_every_epochs", 1)), 1)
        self.monitor = str(cfg.get("early_stopping.monitor", "val_loss"))
        self.early = EarlyStopper(
            enabled=bool(cfg.get("early_stopping.enabled", True)),
            patience=int(cfg.get("early_stopping.patience", 20)),
            min_delta=float(cfg.get("early_stopping.min_delta", 0.0)),
            best=self.best_val)
        self.coords = None
        if self.input_kind == "image" and self.include_coords:
            if grid_coords is None:
                raise ValueError("image models with include_coords need grid coords")
            self.coords = torch.as_tensor(grid_coords, dtype=torch.float32,
                                          device=device)
        self.scaler = scaler
        if self.amp == "fp16" and self.device.type == "cuda" and self.scaler is None:
            self.scaler = torch.amp.GradScaler("cuda", enabled=True)
        self.stop_requested = False
        self.stop_signal = None
        self.started_at = time.perf_counter()
        self._old_handlers = {}

    # -- infrastructure ----------------------------------------------------
    def _install_signal_handlers(self) -> None:
        def handler(signum, frame):
            self.stop_requested = True
            self.stop_signal = signal.Signals(signum).name

        for name in ("SIGTERM", "SIGUSR1", "SIGINT"):
            sig = getattr(signal, name, None)
            if sig is None:
                continue
            try:
                self._old_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, handler)
            except (ValueError, OSError):  # non-main thread
                pass

    def _restore_signal_handlers(self) -> None:
        for sig, old in self._old_handlers.items():
            try:
                signal.signal(sig, old)
            except (ValueError, OSError):
                pass
        self._old_handlers = {}

    def _autocast(self):
        if self.amp == "off" or self.device.type != "cuda":
            return nullcontext()
        dtype = torch.float16 if self.amp == "fp16" else torch.bfloat16
        return torch.amp.autocast("cuda", dtype=dtype)

    def elapsed_seconds(self) -> float:
        return time.perf_counter() - self.started_at

    def time_budget_exceeded(self) -> bool:
        return (self.max_wall_seconds is not None
                and self.elapsed_seconds() >= self.max_wall_seconds)

    # -- forward / loss ----------------------------------------------------
    def _forward_batch(self, batch: Mapping[str, torch.Tensor]):
        params = batch["params"].to(self.device, non_blocking=True)
        target = batch["fields"].to(self.device, non_blocking=True)
        mask = batch["mask"].to(self.device, non_blocking=True)
        cond = None
        if self.input_kind == "image":
            cond = build_condition_tensor(params, mask, self.coords,
                                          self.include_coords)
        if self.is_pca:
            coeff = self.model.predict_coeffs(params)
            pred = self.model.basis.decode(coeff)
            return pred, target, mask, coeff
        pred = self.model(params, cond)
        return pred, target, mask, None

    def _compute_loss(self, batch: Mapping[str, torch.Tensor]):
        pred, target, mask, coeff = self._forward_batch(batch)
        loss = self.criterion(pred, target, mask)
        if self.is_pca and self.coeff_weight > 0:
            coeff_true = self.model.encode(target)
            loss = self.field_weight * loss + self.coeff_weight * torch.nn.functional.mse_loss(
                coeff, coeff_true)
        elif self.is_pca:
            loss = self.field_weight * loss
        return loss, pred, target, mask

    def _optimizer_step(self) -> None:
        if self.grad_clip:
            if self.scaler is not None and self.scaler.is_enabled():
                self.scaler.unscale_(self.optimizer)
            torch.nn.utils.clip_grad_norm_(self.model.parameters(),
                                           float(self.grad_clip))
        if self.scaler is not None and self.scaler.is_enabled():
            self.scaler.step(self.optimizer)
            self.scaler.update()
        else:
            self.optimizer.step()
        self.optimizer.zero_grad(set_to_none=True)
        self.global_step += 1

    def _train_epoch(self) -> tuple[float, str | None]:
        self.model.train()
        total, count = 0.0, 0
        stop_reason = None
        pending = 0
        self.optimizer.zero_grad(set_to_none=True)
        for batch in self.train_loader:
            if self.stop_requested:
                stop_reason = "signal"
                break
            if self.time_budget_exceeded():
                stop_reason = "time_budget"
                break
            with self._autocast():
                loss, _, _, _ = self._compute_loss(batch)
            batch_size = int(batch["params"].shape[0])
            total += float(loss.detach().item()) * batch_size
            count += batch_size
            scaled = loss / self.grad_accum
            if self.scaler is not None and self.scaler.is_enabled():
                self.scaler.scale(scaled).backward()
            else:
                scaled.backward()
            pending += 1
            if pending >= self.grad_accum:
                self._optimizer_step()
                pending = 0
                if (self.max_steps is not None
                        and self.global_step >= int(self.max_steps)):
                    stop_reason = "max_steps"
                    break
        if pending > 0 and stop_reason is None:
            # flush the final partial accumulation window instead of dropping it
            self._optimizer_step()
            if (self.max_steps is not None
                    and self.global_step >= int(self.max_steps)):
                stop_reason = "max_steps"
        return (total / max(count, 1)), stop_reason

    # -- validation --------------------------------------------------------
    @torch.no_grad()
    def _validate(self) -> tuple[float, dict]:
        if self.val_loader is None:
            return float("nan"), {}
        self.model.eval()
        acc = FieldMetricAccumulator(self.fields)
        total, count = 0.0, 0
        for batch in self.val_loader:
            with self._autocast():
                loss, pred, target, mask = self._compute_loss(batch)
            batch_size = int(batch["params"].shape[0])
            total += float(loss.detach().item()) * batch_size
            count += batch_size
            pred_phys = self.normalizer.denormalize_fields(
                pred.detach().float().cpu().numpy())
            tgt_phys = self.normalizer.denormalize_fields(
                target.detach().float().cpu().numpy())
            acc.update(pred_phys, tgt_phys, mask.detach().cpu().numpy())
        return total / max(count, 1), acc.compute()

    def _monitor_value(self, val_loss: float, metrics: Mapping[str, object]) -> float:
        if self.monitor == "val_loss":
            return float(val_loss)
        key = self.monitor[4:] if self.monitor.startswith("val_") else self.monitor
        if key not in metrics:
            raise ValueError(
                f"early_stopping.monitor='{self.monitor}' is not available; "
                f"choose val_loss or one of {sorted(metrics)}"
            )
        return float(metrics[key])

    # -- artifacts ---------------------------------------------------------
    HISTORY_COLUMNS = (
        "epoch", "global_step", "learning_rate", "train_loss", "val_loss",
        "val_mae", "val_rmse", "val_rel_l2", "monitor_value", "improved",
        "best_val", "best_epoch", "epoch_time_s", "elapsed_s", "gpu_time_s",
        "gpu_mem_mb", "stop_reason",
    )

    def _write_history(self) -> Path:
        path = self.run_dir / "training_history.csv"
        tmp = path.with_name(path.name + ".tmp")
        with open(tmp, "w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(self.HISTORY_COLUMNS),
                                    extrasaction="ignore")
            writer.writeheader()
            for row in self.history:
                writer.writerow(row)
        os.replace(tmp, path)
        return path

    def _save(self, path: Path, epoch: int) -> None:
        save_checkpoint(
            path, model=self.model, optimizer=self.optimizer,
            scheduler=self.scheduler, scaler=self.scaler, epoch=epoch,
            global_step=self.global_step, best_val=self.best_val,
            best_epoch=self.best_epoch, config=self.cfg.as_dict(),
            snapshot_id=self.snapshot_id,
            preprocess_version=self.preprocess_version,
            model_info=self.model_info, history=self.history,
            initialization=self.initialization,
            extra={"stop_signal": self.stop_signal, "monitor": self.monitor},
        )

    # -- main loop ---------------------------------------------------------
    def fit(self) -> dict:
        self._install_signal_handlers()
        stop_reason = None
        epoch = self.start_epoch
        gpu_total = 0.0
        scheduler_kind = str(self.cfg.get("training.scheduler", "none")).lower()
        try:
            for epoch in range(self.start_epoch + 1, self.max_epochs + 1):
                if self.stop_requested:
                    stop_reason = "signal"
                    break
                if self.time_budget_exceeded():
                    stop_reason = "time_budget"
                    break
                epoch_start = time.perf_counter()
                use_cuda_events = self.device.type == "cuda"
                if use_cuda_events:
                    start_event = torch.cuda.Event(enable_timing=True)
                    end_event = torch.cuda.Event(enable_timing=True)
                    start_event.record()
                train_loss, epoch_stop = self._train_epoch()
                val_loss, metrics = self._validate()
                if use_cuda_events:
                    end_event.record()
                    torch.cuda.synchronize()
                    gpu_seconds = start_event.elapsed_time(end_event) / 1000.0
                    gpu_total += gpu_seconds
                else:
                    gpu_seconds = 0.0
                monitor_value = self._monitor_value(val_loss, metrics)
                improved, should_stop = self.early.step(monitor_value)
                if improved:
                    self.best_val = monitor_value
                    self.best_epoch = epoch
                    if self.save_best:
                        self._save(self.run_dir / "best.pt", epoch)
                row = {
                    "epoch": epoch,
                    "global_step": self.global_step,
                    "learning_rate": float(self.optimizer.param_groups[0]["lr"]),
                    "train_loss": train_loss,
                    "val_loss": val_loss,
                    "val_mae": metrics.get("mae"),
                    "val_rmse": metrics.get("rmse"),
                    "val_rel_l2": metrics.get("rel_l2"),
                    "monitor_value": monitor_value,
                    "improved": bool(improved),
                    "best_val": self.best_val,
                    "best_epoch": self.best_epoch,
                    "epoch_time_s": time.perf_counter() - epoch_start,
                    "elapsed_s": self.elapsed_seconds(),
                    "gpu_time_s": gpu_seconds,
                    "gpu_mem_mb": (torch.cuda.max_memory_allocated() / 2**20
                                   if use_cuda_events else 0.0),
                    "stop_reason": epoch_stop or "",
                }
                self.history.append(row)
                self._write_history()
                if self.scheduler is not None:
                    if scheduler_kind == "plateau":
                        self.scheduler.step(monitor_value)
                    else:
                        self.scheduler.step()
                if epoch_stop:
                    stop_reason = epoch_stop
                    if self.save_last:
                        self._save(self.run_dir / "last.pt", epoch)
                    break
                if self.save_last and epoch % self.save_every == 0:
                    self._save(self.run_dir / "last.pt", epoch)
                if should_stop:
                    stop_reason = "early_stopping"
                    break
            else:
                stop_reason = "max_epochs"
        finally:
            self._restore_signal_handlers()
            if self.save_last and epoch > self.start_epoch:
                self._save(self.run_dir / "last.pt", epoch)
            self._write_history()
        summary = {
            "epochs_completed": int(epoch),
            "global_step": int(self.global_step),
            "best_val": float(self.best_val),
            "best_epoch": int(self.best_epoch),
            "monitor": self.monitor,
            "stop_reason": stop_reason,
            "stop_signal": self.stop_signal,
            "elapsed_s": self.elapsed_seconds(),
            "gpu_time_s": gpu_total,
            "initialization": self.initialization,
            "history_rows": len(self.history),
        }
        (self.run_dir / "trainer_summary.json").write_text(
            json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        return summary
