"""Async job manager, subprocess isolation, cancellation, and temp cleanup for music-yue2."""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
import uuid
from typing import Any

from .gpu_guard import LeaseFenceGuard
from .score_schema import ScoreValidationError, validate_score_payload


MODEL_SUBDIRS = {
    "sheetsage2": "SheetSage2",
    "yue2_3b": "YuE2-3B",
    "yue2_vae": "YuE2-Vae",
}


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


@dataclass
class WorkerTask:
    task_id: str
    operation: str  # "transcribe_score" | "cover_from_score"
    status: str = "queued"  # queued | running | cancelling | completed | failed | cancelled
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    error: str | None = None
    peak_vram_bytes: int = 0
    result_files: dict[str, dict[str, Any]] = field(default_factory=dict)
    diagnostics: dict[str, Any] | None = None
    reclaim_proof: dict[str, Any] | None = None
    cancel_requested: bool = False
    _proc: subprocess.Popen[str] | None = field(default=None, repr=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "operation": self.operation,
            "status": self.status,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "error": self.error,
            "peak_vram_bytes": self.peak_vram_bytes,
            "result_files": self.result_files,
            "diagnostics": self.diagnostics,
            "reclaim_proof": self.reclaim_proof,
        }


class YuE2Engine:
    """Manages serial GPU subprocess execution for SheetSage2 and YuE2-3B/Vae."""

    def __init__(
        self,
        *,
        model_root: str | Path,
        temp_root: str | Path,
        fence_guard: LeaseFenceGuard,
        worker_python: str | None = None,
        backend_mode: str | None = None,
    ) -> None:
        self.model_root = Path(model_root)
        self.temp_root = Path(temp_root)
        self.work_root = self.temp_root / "work"
        self.results_root = self.temp_root / "results"
        self.work_root.mkdir(parents=True, exist_ok=True)
        self.results_root.mkdir(parents=True, exist_ok=True)
        self.fence_guard = fence_guard
        self.worker_python = (worker_python or os.environ.get("YUE2_WORKER_PYTHON") or sys.executable).strip()
        self.backend_mode = (backend_mode or os.environ.get("YUE2_BACKEND_MODE") or "real").strip().lower()
        self._gpu_lock = threading.Lock()
        self._tasks_lock = threading.RLock()
        self._tasks: dict[str, WorkerTask] = {}

    @property
    def active_tasks(self) -> int:
        with self._tasks_lock:
            return sum(1 for t in self._tasks.values() if t.status in ("queued", "running", "cancelling"))

    def model_dirs(self) -> dict[str, Path]:
        return {k: self.model_root / sub for k, sub in MODEL_SUBDIRS.items()}

    def check_ready(self) -> tuple[bool, dict[str, Any]]:
        dirs = self.model_dirs()
        models_status: dict[str, dict[str, Any]] = {}
        all_models_ok = True
        for key, path in dirs.items():
            if self.backend_mode == "mock":
                present = True
                index_file = "mock"
            else:
                cfg = path / "config.json"
                present = path.is_dir() and (cfg.is_file() or any(path.iterdir()))
                index_file = str(cfg) if cfg.is_file() else str(path)
            models_status[key] = {"path": str(path), "ready": present, "index": index_file}
            if not present:
                all_models_ok = False

        guard_ok = True
        guard_error = ""
        try:
            _ = self.fence_guard.active_inflight_count
        except Exception as exc:
            guard_ok = False
            guard_error = str(exc)

        ready = all_models_ok and guard_ok
        return ready, {
            "ready": ready,
            "backend_mode": self.backend_mode,
            "models": models_status,
            "gpu_guard_ready": guard_ok,
            "gpu_guard_error": guard_error or None,
            "license": "CC-BY-NC-4.0",
        }

    def get_task(self, task_id: str) -> WorkerTask | None:
        with self._tasks_lock:
            return self._tasks.get(task_id)

    def get_result_file(self, task_id: str, filename: str) -> Path | None:
        safe_name = Path(filename).name
        if safe_name != filename or ".." in filename:
            return None
        path = self.results_root / task_id / safe_name
        return path if path.is_file() else None

    def submit_transcribe(
        self,
        *,
        task_id: str | None = None,
        audio_bytes: bytes,
        audio_filename: str,
        fence_request_id: str,
        grant: dict[str, Any] | None = None,
    ) -> WorkerTask:
        tid = task_id or f"yue2-tr-{uuid.uuid4().hex[:12]}"
        work_dir = self.work_root / tid
        work_dir.mkdir(parents=True, exist_ok=True)
        suffix = Path(audio_filename or "input.wav").suffix or ".wav"
        audio_path = work_dir / f"source{suffix}"
        audio_path.write_bytes(audio_bytes)

        task = WorkerTask(task_id=tid, operation="transcribe_score", status="queued")
        with self._tasks_lock:
            self._tasks[tid] = task

        thread = threading.Thread(
            target=self._run_transcribe_job,
            args=(task, work_dir, audio_path, fence_request_id, grant),
            daemon=True,
        )
        thread.start()
        return task

    def submit_cover(
        self,
        *,
        task_id: str | None = None,
        score_payload: dict[str, Any],
        lyrics: str,
        instructions: str,
        cot: str = "melody",
        seed: int = 831001,
        max_duration_seconds: float = 60.0,
        voice_prefix_bytes: bytes | None = None,
        voice_prefix_filename: str | None = None,
        fence_request_id: str,
        grant: dict[str, Any] | None = None,
    ) -> WorkerTask:
        validate_score_payload(score_payload, require_reviewed_stage=True)
        tid = task_id or f"yue2-cv-{uuid.uuid4().hex[:12]}"
        work_dir = self.work_root / tid
        work_dir.mkdir(parents=True, exist_ok=True)
        score_path = work_dir / "score.reviewed.json"
        score_path.write_text(json.dumps(score_payload, ensure_ascii=False), encoding="utf-8")

        prefix_path: Path | None = None
        if voice_prefix_bytes:
            psuf = Path(voice_prefix_filename or "prefix.wav").suffix or ".wav"
            prefix_path = work_dir / f"voice_prefix{psuf}"
            prefix_path.write_bytes(voice_prefix_bytes)

        task = WorkerTask(task_id=tid, operation="cover_from_score", status="queued")
        with self._tasks_lock:
            self._tasks[tid] = task

        cfg = {
            "score_json_path": str(score_path),
            "lyrics": lyrics,
            "instructions": instructions,
            "model_dir": str(self.model_dirs()["yue2_3b"]),
            "vae_dir": str(self.model_dirs()["yue2_vae"]),
            "output_wav": str(work_dir / "Demo_Cover_1.wav"),
            "cot": cot,
            "seed": int(seed),
            "max_duration_seconds": float(max_duration_seconds),
            "voice_prefix_path": str(prefix_path) if prefix_path else None,
            "backend_mode": self.backend_mode,
        }
        cfg_path = work_dir / "cover_config.json"
        cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

        thread = threading.Thread(
            target=self._run_cover_job,
            args=(task, work_dir, cfg_path, fence_request_id, grant),
            daemon=True,
        )
        thread.start()
        return task

    def cancel_task(self, task_id: str) -> WorkerTask | None:
        with self._tasks_lock:
            task = self._tasks.get(task_id)
            if task is None:
                return None
            if task.status in ("completed", "failed", "cancelled"):
                return task
            task.cancel_requested = True
            task.status = "cancelling"
            proc = task._proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
            except OSError:
                pass
        return task

    def _exec_subprocess(self, task: WorkerTask, cmd: list[str], cwd: Path) -> tuple[int, str]:
        env = dict(os.environ)
        pkg_parent = str(Path(__file__).resolve().parent.parent)
        existing_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{pkg_parent}{os.pathsep}{existing_pp}" if existing_pp else pkg_parent
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        with self._tasks_lock:
            task._proc = proc
            if task.cancel_requested:
                try:
                    proc.terminate()
                except OSError:
                    pass
        stdout, stderr = proc.communicate()
        with self._tasks_lock:
            task._proc = None
        return proc.returncode, (stderr or stdout or "").strip()

    def _finalize_fence(self, task: WorkerTask, fence_request_id: str, grant: dict[str, Any] | None) -> None:
        try:
            proof = self.fence_guard.finish_grant(
                grant,
                request_id=fence_request_id,
                active_tasks=self.active_tasks,
                settled=task.status in ("completed", "failed", "cancelled"),
            )
            task.reclaim_proof = proof
        except Exception:
            pass

    def _run_transcribe_job(
        self,
        task: WorkerTask,
        work_dir: Path,
        audio_path: Path,
        fence_request_id: str,
        grant: dict[str, Any] | None,
    ) -> None:
        try:
            with self._gpu_lock:
                with self._tasks_lock:
                    if task.cancel_requested:
                        task.status = "cancelled"
                        task.finished_at = time.time()
                        return
                    task.status = "running"
                    task.started_at = time.time()

                out_json = work_dir / "score.raw.json"
                meta_json = work_dir / "meta.json"
                cmd = [
                    self.worker_python,
                    "-m",
                    "verdantflare_yue2.worker_sheetsage2",
                    "--audio",
                    str(audio_path),
                    "--model-dir",
                    str(self.model_dirs()["sheetsage2"]),
                    "--output-json",
                    str(out_json),
                    "--meta-json",
                    str(meta_json),
                    "--backend-mode",
                    self.backend_mode,
                ]
                rc, log_tail = self._exec_subprocess(task, cmd, work_dir)
                with self._tasks_lock:
                    if task.cancel_requested:
                        task.status = "cancelled"
                        task.finished_at = time.time()
                        return
                if rc != 0 or not out_json.is_file():
                    raise RuntimeError(f"sheetsage2_worker_failed(rc={rc}): {log_tail[-500:]}")

                meta = json.loads(meta_json.read_text(encoding="utf-8")) if meta_json.is_file() else {}
                res_dir = self.results_root / task.task_id
                res_dir.mkdir(parents=True, exist_ok=True)
                final_path = res_dir / "score.raw.json"
                shutil.copy2(out_json, final_path)
                with self._tasks_lock:
                    task.peak_vram_bytes = int(meta.get("peak_vram_bytes") or 0)
                    task.diagnostics = meta.get("diagnostics")
                    task.result_files = {
                        "score.raw.json": {
                            "filename": "score.raw.json",
                            "size_bytes": final_path.stat().st_size,
                            "sha256": _sha256_file(final_path),
                            "content_type": "application/json",
                        }
                    }
                    task.status = "completed"
                    task.finished_at = time.time()
        except Exception as exc:
            with self._tasks_lock:
                if task.cancel_requested:
                    task.status = "cancelled"
                else:
                    task.status = "failed"
                    task.error = str(exc)
                task.finished_at = time.time()
        finally:
            self._finalize_fence(task, fence_request_id, grant)
            shutil.rmtree(work_dir, ignore_errors=True)

    def _run_cover_job(
        self,
        task: WorkerTask,
        work_dir: Path,
        cfg_path: Path,
        fence_request_id: str,
        grant: dict[str, Any] | None,
    ) -> None:
        try:
            with self._gpu_lock:
                with self._tasks_lock:
                    if task.cancel_requested:
                        task.status = "cancelled"
                        task.finished_at = time.time()
                        return
                    task.status = "running"
                    task.started_at = time.time()

                meta_json = work_dir / "meta.json"
                cmd = [
                    self.worker_python,
                    "-m",
                    "verdantflare_yue2.worker_yue2",
                    "--config-json",
                    str(cfg_path),
                    "--meta-json",
                    str(meta_json),
                ]
                rc, log_tail = self._exec_subprocess(task, cmd, work_dir)
                with self._tasks_lock:
                    if task.cancel_requested:
                        task.status = "cancelled"
                        task.finished_at = time.time()
                        return
                out_wav = work_dir / "Demo_Cover_1.wav"
                if rc != 0 or not out_wav.is_file():
                    raise RuntimeError(f"yue2_worker_failed(rc={rc}): {log_tail[-500:]}")

                meta = json.loads(meta_json.read_text(encoding="utf-8")) if meta_json.is_file() else {}
                res_dir = self.results_root / task.task_id
                res_dir.mkdir(parents=True, exist_ok=True)
                final_wav = res_dir / "Demo_Cover_1.wav"
                shutil.copy2(out_wav, final_wav)
                with self._tasks_lock:
                    task.peak_vram_bytes = int(meta.get("peak_vram_bytes") or 0)
                    task.result_files = {
                        "Demo_Cover_1.wav": {
                            "filename": "Demo_Cover_1.wav",
                            "size_bytes": final_wav.stat().st_size,
                            "sha256": _sha256_file(final_wav),
                            "content_type": "audio/wav",
                            "sample_rate": 48000,
                            "bit_depth": 24,
                            "channels": 2,
                        }
                    }
                    task.status = "completed"
                    task.finished_at = time.time()
        except Exception as exc:
            with self._tasks_lock:
                if task.cancel_requested:
                    task.status = "cancelled"
                else:
                    task.status = "failed"
                    task.error = str(exc)
                task.finished_at = time.time()
        finally:
            self._finalize_fence(task, fence_request_id, grant)
            shutil.rmtree(work_dir, ignore_errors=True)
