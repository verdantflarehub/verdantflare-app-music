from __future__ import annotations

from datetime import UTC, datetime
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import threading
from typing import Any
import wave

from .access import CURRENT, visible
from .artifacts import ArtifactRecord, ArtifactStore
from .content_rating import ContentRatingStore
from .tool_names import EXECUTOR

TASK_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")

OPERATION_WORKFLOW_MAP: dict[str, tuple[str, str, str, str, str, str]] = {
    "voice.tune": ("full_song", "独立修音", "WORLD", "TUNE", "人声修音", "48kHz"),
    "voice.process": ("full_song", "人声效果", "Production DSP", "FX", "电子人声", "48kHz"),
    "music.instrument_render": ("full_song", "合成器分轨", "VF Synth", "SYNTH", "乐器渲染", "48kHz"),
    "mix.render": ("full_song", "多轨预混", "Production DSP", "MIX", "预混", "48kHz"),
    "music.generate": ("generate", "单曲生成", "MiniMax Music 3", "T2M", "文生音乐", "32kHz"),
    "music.extend": ("extend", "音乐续写", "ACE-Step 1.5", "R2M", "末端续写", "源采样率"),
    "music.redraw": ("redraw", "局部重绘", "ACE-Step 1.5", "R2M", "局部重绘", "48kHz"),
    "duet.plan": ("duet_generate", "合唱企划", "ACE-Step 1.5", "DUET", "双人对唱", "JSON"),
    "duet.instrumental": ("duet_generate", "合唱伴奏", "ACE-Step 1.5", "DUET", "双人对唱", "48kHz"),
    "duet.vocal": ("duet_generate", "合唱人声", "ACE-Step 1.5", "DUET", "双人对唱", "48kHz"),
    "duet.preview": ("duet_generate", "合唱试听", "ACE-Step 1.5", "DUET", "双人对唱", "48kHz"),
    "stems.separate": ("stems_separate", "分轨分离", "UVR5 RoFormer", "STEM", "分轨分离", "48kHz"),
    "voice.prepare": ("voice_training", "声线预处理", "RVC v2", "RVC", "声线转换", "40kHz"),
    "voice.train": ("voice_training", "声线训练", "RVC v2", "RVC", "声线转换", "40kHz"),
    "voice.convert": ("cover", "声线转换", "RVC v2", "RVC", "声线转换", "40kHz"),
    "lyrics.align": ("full_song", "歌词对齐", "stable-whisper (Whisper Small)", "LRC", "歌词对齐", "LRC (zh)"),
    "mix.master": ("full_song", "母带混音", "Pedalboard Mixer", "MIX", "母带混音", "48kHz"),
    "asset.import": ("generate", "素材导入", "Artifact Store", "T2M", "素材导入", "WAV"),
}

PROJECT_DISPLAY_NAMES: dict[str, str] = {
    "mengsk-comfort": "孟斯克《算了吧》舒适声线版",
    "mengsk-error": "孟斯克《算了吧》演示工程",
    "mengsk-demo": "孟斯克声线样本工程",
}


class TaskNotFound(KeyError, ValueError):
    pass


class InvalidTaskTitle(ValueError):
    pass


def _parse_iso(ts: str) -> float:
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def _probe_wav_info(path: Path) -> tuple[float | None, str | None]:
    if not path.is_file() or path.suffix.lower() != ".wav":
        return None, None
    try:
        with wave.open(str(path), "rb") as w:
            rate = w.getframerate()
            frames = w.getnframes()
            dur = round(frames / rate, 2) if (rate > 0 and frames > 0) else None
            if rate > 0:
                khz = rate / 1000.0
                rate_str = f"{int(khz)}kHz" if khz.is_integer() else f"{khz:.1f}kHz"
            else:
                rate_str = None
            return dur, rate_str
    except Exception:
        return None, None


def _format_duration(seconds: float | None) -> str:
    if seconds is None or seconds <= 0:
        return "—"
    total = int(round(seconds))
    mins, secs = divmod(total, 60)
    return f"{mins:02d}:{secs:02d}"


def _default_title(project_id: str, operation: str, filenames: list[str], voice_model_id: str | None) -> str:
    proj_label = PROJECT_DISPLAY_NAMES.get(project_id, project_id)
    _, wf_label, _, _, _, _ = OPERATION_WORKFLOW_MAP.get(
        operation, ("generate", operation, "Music MCP", "T2M", operation, "WAV")
    )
    primary = filenames[0] if filenames else operation
    stem = Path(primary).stem.replace("_", " ")
    if voice_model_id:
        return f"{proj_label} · {wf_label} ({voice_model_id})"
    return f"{proj_label} · {wf_label} · {stem}"


class TaskStore:
    """Persistent task projection store backed by tasks.json and ArtifactStore discovery."""

    def __init__(self, store: ArtifactStore, ratings: ContentRatingStore | None = None) -> None:
        self.store = store
        self.tasks_file = self.store.root / "tasks.json"
        self.db_path = self.store.root / "tasks.db"
        self.ratings = ratings or ContentRatingStore(self.db_path, domain="music")
        self._lock = threading.RLock()

    def _active_ratings(self) -> ContentRatingStore:
        expected_db = self.store.root / "tasks.db"
        if self.db_path != expected_db:
            self.db_path = expected_db
        if self.ratings is None or self.ratings.db_path != self.db_path:
            self.ratings = ContentRatingStore(self.db_path, domain="music")
        return self.ratings

    def ensure_ready(self) -> None:
        self.store.ensure_ready()
        self._active_ratings().ensure_ready()

    def _load_bundle(self) -> tuple[dict[str, dict[str, Any]], set[str], set[str]]:
        self.tasks_file = self.store.root / "tasks.json"
        if not self.tasks_file.is_file():
            return {}, set(), set()
        try:
            payload = json.loads(self.tasks_file.read_text(encoding="utf-8"))
            if isinstance(payload, dict):
                tasks = payload.get("tasks") if isinstance(payload.get("tasks"), dict) else {}
                del_tasks = {
                    str(x) for x in (payload.get("deleted_task_ids") or []) if isinstance(x, str)
                }
                del_arts = {
                    str(x) for x in (payload.get("deleted_artifact_ids") or []) if isinstance(x, str)
                }
                return tasks, del_tasks, del_arts
        except Exception:
            pass
        return {}, set(), set()

    def _load_raw(self) -> dict[str, dict[str, Any]]:
        tasks, _, _ = self._load_bundle()
        return tasks

    def _save_raw(
        self,
        tasks: dict[str, dict[str, Any]],
        *,
        deleted_task_ids: set[str] | None = None,
        deleted_artifact_ids: set[str] | None = None,
    ) -> None:
        self.store.ensure_ready()
        self.tasks_file = self.store.root / "tasks.json"
        if deleted_task_ids is None or deleted_artifact_ids is None:
            _, prev_del_tasks, prev_del_arts = self._load_bundle()
            if deleted_task_ids is None:
                deleted_task_ids = prev_del_tasks
            if deleted_artifact_ids is None:
                deleted_artifact_ids = prev_del_arts
        payload = {
            "schema_version": 1,
            "updated_at": datetime.now(UTC).isoformat(),
            "tasks": tasks,
            "deleted_task_ids": sorted(deleted_task_ids),
            "deleted_artifact_ids": sorted(deleted_artifact_ids),
        }
        data = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        fd, tmp_name = tempfile.mkstemp(prefix=".tasks-", dir=self.store.root)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            os.replace(tmp_name, self.tasks_file)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def _scan_all_artifacts(self) -> list[ArtifactRecord]:
        if not self.store.artifacts_root.is_dir():
            return []
        records: list[ArtifactRecord] = []
        for entry in sorted(self.store.artifacts_root.iterdir()):
            if not entry.is_dir() or not entry.name.startswith("art_"):
                continue
            meta = entry / "metadata.json"
            if not meta.is_file() or meta.is_symlink():
                continue
            try:
                rec = ArtifactRecord.model_validate_json(meta.read_text(encoding="utf-8"))
                records.append(rec)
            except Exception:
                continue
        records.sort(key=lambda r: (r.created_at, r.artifact_id))
        return records

    def sync_from_artifacts(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            tasks, deleted_task_ids, deleted_artifact_ids = self._load_bundle()
            indexed_artifacts: set[str] = set(deleted_artifact_ids)
            for task in tasks.values():
                for art in task.get("artifacts", []):
                    if isinstance(art, dict) and isinstance(art.get("artifact_id"), str):
                        indexed_artifacts.add(art["artifact_id"])

            all_records = self._scan_all_artifacts()
            unindexed = [r for r in all_records if r.artifact_id not in indexed_artifacts]
            if not unindexed:
                return tasks

            # Group unindexed artifacts by (project_id, operation) within 90s windows
            groups: list[list[ArtifactRecord]] = []
            for rec in unindexed:
                if rec.operation == "duet.task":
                    continue
                if groups:
                    prev_group = groups[-1]
                    last = prev_group[-1]
                    if (
                        last.project_id == rec.project_id
                        and last.operation == rec.operation
                        and abs(_parse_iso(rec.created_at) - _parse_iso(last.created_at)) <= 90.0
                    ):
                        prev_group.append(rec)
                        continue
                groups.append([rec])

            changed = False
            for group in groups:
                first = group[0]
                digest_seed = "|".join(r.artifact_id for r in group)
                short_hash = hashlib.sha256(digest_seed.encode("utf-8")).hexdigest()[:12]
                task_id = f"task_{short_hash}"
                if task_id in tasks or task_id in deleted_task_ids:
                    continue
                tasks[task_id] = self._build_task_dict(
                    task_id=task_id,
                    project_id=first.project_id,
                    operation=first.operation,
                    records=group,
                    params={},
                )
                changed = True

            if changed:
                self._save_raw(
                    tasks,
                    deleted_task_ids=deleted_task_ids,
                    deleted_artifact_ids=deleted_artifact_ids,
                )
            return tasks

    def _build_task_dict(
        self,
        *,
        task_id: str,
        project_id: str,
        operation: str,
        records: list[ArtifactRecord],
        params: dict[str, Any],
    ) -> dict[str, Any]:
        workflow_key, workflow_label, default_model, type_code, type_label, default_spec = OPERATION_WORKFLOW_MAP.get(
            operation, ("generate", operation, "Music MCP", "T2M", operation, "WAV")
        )
        voice_model_id = params.get("model_id") or params.get("voice_model_id")
        if not voice_model_id and "mengsk" in project_id.lower() and operation in {"voice.convert", "mix.master"}:
            voice_model_id = "mengsk-comfort-v2-20260901"

        duration_seconds: float | None = None
        probed_spec: str | None = None
        lrc_text: str | None = params.get("lyrics_lrc") or None
        artifacts_list: list[dict[str, Any]] = []

        for r in records:
            cpath = self.store.artifacts_root / r.artifact_id / r.filename
            if duration_seconds is None and r.media_type.startswith("audio/"):
                duration_seconds, probed_spec = _probe_wav_info(cpath)
            if lrc_text is None and (r.filename.lower().endswith(".lrc") or r.operation == "lyrics.align"):
                if cpath.is_file():
                    try:
                        lrc_text = cpath.read_text(encoding="utf-8", errors="replace")
                    except Exception:
                        pass
            artifacts_list.append(
                {
                    "artifact_id": r.artifact_id,
                    "filename": r.filename,
                    "media_type": r.media_type,
                    "size": r.size,
                    "sha256": r.sha256,
                    "operation": r.operation,
                    "created_at": r.created_at,
                    "download_path": self.store.download_path(r.artifact_id),
                }
            )

        filenames = [r.filename for r in records]
        title = _default_title(project_id, operation, filenames, voice_model_id)
        created_at = records[0].created_at if records else datetime.now(UTC).isoformat()
        updated_at = records[-1].created_at if records else created_at
        spec_label = probed_spec or default_spec
        audio_length = f"{int(round(duration_seconds))}s" if duration_seconds and duration_seconds > 0 else "—"

        raw_prompt = (
            params.get("instructions")
            or params.get("style")
            or params.get("lyrics")
            or ""
        )
        if not raw_prompt:
            if voice_model_id:
                raw_prompt = f"[{operation}] Project {project_id} · voice_model_id={voice_model_id} · outputs: {', '.join(filenames)}"
            else:
                raw_prompt = f"[{operation}] Project {project_id} · outputs: {', '.join(filenames)}"

        return {
            "task_id": task_id,
            "title": title,
            "title_revision": 1,
            "project_id": project_id,
            "operation": operation,
            "workflow": workflow_key,
            "workflow_label": workflow_label,
            "type_code": type_code,
            "type_label": type_label,
            "spec_label": spec_label,
            "audio_length": audio_length,
            "channel_label": "本地",
            "status": "completed",
            "status_label": "已完成",
            "model": default_model,
            "voice_model_id": voice_model_id,
            "bpm": params.get("bpm"),
            "prompt": str(raw_prompt)[:280],
            "duration_seconds": duration_seconds,
            "duration_formatted": _format_duration(duration_seconds),
            "duration_Formatted": _format_duration(duration_seconds),
            "lyrics_lrc": lrc_text,
            "created_at": created_at,
            "updated_at": updated_at,
            "artifacts": artifacts_list,
        }

    def record_operation(
        self,
        *,
        project_id: str,
        operation: str,
        records: list[ArtifactRecord],
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not records:
            return {}
        with self._lock:
            tasks = self.sync_from_artifacts()
            digest_seed = "|".join(r.artifact_id for r in records)
            short_hash = hashlib.sha256(digest_seed.encode("utf-8")).hexdigest()[:12]
            task_id = f"task_{short_hash}"
            existing = tasks.get(task_id)
            built = self._build_task_dict(
                task_id=task_id,
                project_id=project_id,
                operation=operation,
                records=records,
                params=params or {},
            )
            if existing:
                built["title"] = existing.get("title", built["title"])
                built["title_revision"] = existing.get("title_revision", 1)
            access = CURRENT.get()
            if existing and "_author" in existing:
                built["_author"] = existing["_author"]
            elif access and access.user and access.organization:
                built["_author"] = access.author
            tasks[task_id] = built
            self._save_raw(tasks)
            return built

    def find_by_artifact_or_task(self, version_id: str) -> dict[str, Any] | None:
        vid = (version_id or "").strip()
        if not vid:
            return None
        with self._lock:
            tasks = self.sync_from_artifacts()
            if vid in tasks:
                return dict(tasks[vid]) if visible(tasks[vid]) else None
            items = sorted(
                tasks.values(),
                key=lambda t: (t.get("created_at", ""), t.get("task_id", "")),
                reverse=True,
            )
            for t in items:
                for a in t.get("artifacts", []):
                    if isinstance(a, dict) and a.get("artifact_id") == vid:
                        return dict(t) if visible(t) else None
        return None

    def is_artifact_nsfw(self, artifact_id: str | None, *, task_id: str | None = None) -> bool:
        ratings = self._active_ratings()
        if artifact_id and ratings.is_nsfw(artifact_id):
            return True
        if task_id and ratings.is_nsfw(task_id):
            return True
        if artifact_id and task_id is None:
            matched = self.find_by_artifact_or_task(artifact_id)
            if matched and matched.get("task_id") and ratings.is_nsfw(matched["task_id"]):
                return True
        return False

    def is_task_nsfw(self, task: dict[str, Any] | str) -> bool:
        ratings = self._active_ratings()
        if isinstance(task, str):
            with self._lock:
                raw_tasks = self.sync_from_artifacts()
                t = raw_tasks.get(task)
            if t is None:
                return ratings.is_nsfw(task)
        else:
            t = task
        tid = t.get("task_id")
        if tid and ratings.is_nsfw(tid):
            return True
        arts = [a for a in t.get("artifacts", []) if isinstance(a, dict) and a.get("artifact_id")]
        if arts and all(ratings.is_nsfw(a["artifact_id"]) for a in arts):
            return True
        return False

    def _task_ui_fields(self, task: dict[str, Any], *, can_write: bool = True) -> dict[str, Any]:
        ratings = self._active_ratings()
        tid = task.get("task_id")
        arts = [a for a in task.get("artifacts", []) if isinstance(a, dict) and a.get("artifact_id")]
        selected: dict[str, Any] | None = None
        if tid and ratings.get(tid).get("rating") != "unrated":
            selected = ratings.ui_fields(tid, task_id=tid, can_write=can_write)
        if selected is None:
            for a in arts:
                aid = a["artifact_id"]
                if ratings.get(aid).get("rating") == "nsfw":
                    selected = ratings.ui_fields(aid, task_id=tid, can_write=can_write)
                    break
        if selected is None:
            for a in arts:
                aid = a["artifact_id"]
                if ratings.get(aid).get("rating") != "unrated":
                    selected = ratings.ui_fields(aid, task_id=tid, can_write=can_write)
                    break
        if selected is None:
            primary_id = arts[0]["artifact_id"] if arts else tid
            selected = ratings.ui_fields(primary_id, task_id=tid, can_write=can_write)
        ui = dict(selected)
        rating_val = ui.get("content_rating", {}).get("rating", "unrated")
        ui["rating"] = rating_val
        return ui

    def _project_task(
        self,
        task: dict[str, Any],
        *,
        include_nsfw: bool = False,
        include_ui_fields: bool = True,
    ) -> dict[str, Any] | None:
        if not include_nsfw and self.is_task_nsfw(task):
            return None
        tid = task.get("task_id")
        ratings = self._active_ratings()
        raw_arts = task.get("artifacts", [])
        projected_arts: list[dict[str, Any]] = []
        for a in raw_arts:
            if not isinstance(a, dict):
                continue
            aid = a.get("artifact_id")
            art_nsfw = (bool(aid) and ratings.is_nsfw(aid)) or (bool(tid) and ratings.is_nsfw(tid))
            if not include_nsfw and art_nsfw:
                continue
            art_copy = dict(a)
            if include_ui_fields and aid:
                art_copy.update(ratings.ui_fields(aid, task_id=tid, can_write=True))
            projected_arts.append(art_copy)
        if raw_arts and not projected_arts and not include_nsfw:
            return None
        out = {**task, "artifacts": projected_arts}
        out.pop("_author", None)
        if projected_arts and out.get("artifact_id") is None:
            out["artifact_id"] = projected_arts[0].get("artifact_id")
        if include_ui_fields:
            out.update(self._task_ui_fields(task, can_write=True))
        return out

    def list_tasks(
        self,
        *,
        include_nsfw: bool = False,
        project_id: str | None = None,
        operation: str | None = None,
        status: str | None = None,
        include_ui_fields: bool = True,
    ) -> list[dict[str, Any]]:
        with self._lock:
            tasks = self.sync_from_artifacts()
            raw_items = list(tasks.values())
            raw_items.sort(key=lambda t: (t.get("created_at", ""), t.get("task_id", "")), reverse=True)
            out: list[dict[str, Any]] = []
            for t in raw_items:
                if project_id and t.get("project_id") != project_id:
                    continue
                if operation and t.get("operation") != operation and t.get("workflow") != operation:
                    continue
                if status and t.get("status") != status:
                    continue
                if not visible(t):
                    continue
                projected = self._project_task(
                    t,
                    include_nsfw=include_nsfw,
                    include_ui_fields=include_ui_fields,
                )
                if projected is not None:
                    out.append(projected)
            return out

    def query_tasks(
        self,
        *,
        project_id: str | None = None,
        operation: str | None = None,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
        include_nsfw: bool = False,
        include_ui_fields: bool = True,
    ) -> tuple[list[dict[str, Any]], int]:
        operation = EXECUTOR.get(operation, operation)
        items = self.list_tasks(
            include_nsfw=include_nsfw,
            project_id=project_id,
            operation=operation,
            status=status,
            include_ui_fields=include_ui_fields,
        )
        total = len(items)
        return items[offset : offset + limit], total

    def get_stats(
        self,
        *,
        include_nsfw: bool = False,
        project_id: str | None = None,
    ) -> dict[str, Any]:
        items = self.list_tasks(include_nsfw=include_nsfw, project_id=project_id)
        total = len(items)
        queued = sum(1 for t in items if t.get("status") == "queued")
        running = sum(1 for t in items if t.get("status") == "running")
        completed = sum(1 for t in items if t.get("status") == "completed")
        failed = sum(1 for t in items if t.get("status") == "failed")
        canceled = sum(1 for t in items if t.get("status") in {"canceled", "cancelled"})
        durations = [
            float(t["duration_seconds"])
            for t in items
            if t.get("status") == "completed" and isinstance(t.get("duration_seconds"), (int, float))
        ]
        avg_duration = round(sum(durations) / len(durations), 2) if durations else 0.0
        artifact_count = sum(len(t.get("artifacts", [])) for t in items)
        return {
            "total": total,
            "queued": queued,
            "running": running,
            "completed": completed,
            "failed": failed,
            "canceled": canceled,
            "avg_duration": avg_duration,
            "artifact_count": artifact_count,
        }

    def quote_project(self, task_id: str) -> str | None:
        """Consult existing indexes only. get_task can re-index artifacts and write files."""
        with self._lock:
            tasks, deleted, _ = self._load_bundle()
            task = tasks.get(task_id)
            if not isinstance(task, dict) or task_id in deleted or task.get("task_id") != task_id:
                return None
            project = task.get("project_id")
            if not isinstance(project, str) or not project:
                return None
            arts = task.get("artifacts", [])
            if not isinstance(arts, list):
                return None
            # Do not use the normal ratings cache, which may initialize the DB.
            uri = (self.store.root / "tasks.db").resolve().as_uri() + "?mode=ro"
            try:
                with closing(sqlite3.connect(uri, uri=True)) as db:
                    db.execute("BEGIN")

                    def hidden(key):
                        return db.execute("SELECT 1 FROM content_ratings WHERE version_id=? AND rating='nsfw'",
                                          (key,)).fetchone() is not None

                    if hidden(task_id) or (arts and not any(
                        isinstance(a, dict) and isinstance(a.get("artifact_id"), str)
                        and a["artifact_id"] and not hidden(a["artifact_id"]) for a in arts
                    )):
                        return None
            except sqlite3.Error:
                return None
            return project

    def get_task(
        self,
        task_id: str,
        *,
        include_nsfw: bool = False,
        include_ui_fields: bool = True,
    ) -> dict[str, Any]:
        value = task_id.strip()
        if not TASK_ID_PATTERN.fullmatch(value):
            raise TaskNotFound(value)
        with self._lock:
            tasks = self.sync_from_artifacts()
            task = tasks.get(value)
            if task is None or not visible(task):
                raise TaskNotFound(value)
            projected = self._project_task(
                task,
                include_nsfw=include_nsfw,
                include_ui_fields=include_ui_fields,
            )
            if projected is None:
                raise TaskNotFound(value)
            # A creation project holds independent songs. Project-level
            # alignment for legacy workflows cannot identify a generated song.
            if projected.get("operation") != "music.generate" and not projected.get("lyrics_lrc"):
                for other in tasks.values():
                    if (other.get("project_id") == projected.get("project_id")
                            and other.get("operation") != "music.generate" and other.get("lyrics_lrc")):
                        if not include_nsfw and self.is_task_nsfw(other):
                            continue
                        projected = {**projected, "lyrics_lrc": other["lyrics_lrc"]}
                        break
            return projected

    get = get_task

    def rename_task(self, task_id: str, title: str) -> dict[str, Any]:
        value = task_id.strip()
        if not TASK_ID_PATTERN.fullmatch(value):
            raise TaskNotFound(value)
        cleaned = title.strip()
        if not 1 <= len(cleaned) <= 80 or any(ord(ch) < 32 for ch in cleaned):
            raise InvalidTaskTitle("title must be 1-80 printable characters")
        with self._lock:
            tasks = self.sync_from_artifacts()
            task = tasks.get(value)
            if task is None or not visible(task, write=True):
                raise TaskNotFound(value)
            task["title"] = cleaned
            task["title_revision"] = int(task.get("title_revision", 1)) + 1
            task["updated_at"] = datetime.now(UTC).isoformat()
            tasks[value] = task
            self._save_raw(tasks)
            return {k: v for k, v in task.items() if k != "_author"}

    def delete_task(self, task_id: str) -> dict[str, Any]:
        value = task_id.strip()
        if not TASK_ID_PATTERN.fullmatch(value):
            raise TaskNotFound(value)
        with self._lock:
            self.sync_from_artifacts()
            tasks, deleted_task_ids, deleted_artifact_ids = self._load_bundle()
            task = tasks.get(value)
            if task is None or not visible(task, write=True):
                raise TaskNotFound(value)
            del tasks[value]
            deleted_task_ids.add(value)
            for art in task.get("artifacts", []):
                if isinstance(art, dict) and isinstance(art.get("artifact_id"), str):
                    deleted_artifact_ids.add(art["artifact_id"])
            self._save_raw(
                tasks,
                deleted_task_ids=deleted_task_ids,
                deleted_artifact_ids=deleted_artifact_ids,
            )
            return {"status": "deleted", "task_id": value}

    def set_task_content_rating(
        self,
        task_id: str,
        *,
        action: str,
        reason: str | None = None,
        actor_user_id: str = "studio-user",
    ) -> dict[str, Any]:
        value = task_id.strip()
        if not TASK_ID_PATTERN.fullmatch(value):
            raise TaskNotFound(value)
        clean_action = str(action or "").strip().lower()
        if clean_action not in ("mark", "clear"):
            raise ValueError("action must be 'mark' or 'clear'")
        with self._lock:
            tasks = self.sync_from_artifacts()
            task = tasks.get(value)
            if task is None or not visible(task, write=True):
                raise TaskNotFound(value)
            project_id = str(task.get("project_id") or "default")
            ratings = self._active_ratings()
            target_ids: list[str] = [value]
            for art in task.get("artifacts", []):
                if isinstance(art, dict) and isinstance(art.get("artifact_id"), str):
                    aid = art["artifact_id"]
                    if aid not in target_ids:
                        target_ids.append(aid)
            for vid in target_ids:
                if clean_action == "mark":
                    ratings.mark_rating(
                        version_id=vid,
                        project_id=project_id,
                        actor_user_id=actor_user_id,
                        reason=reason or "manual mark from card menu",
                        task_id=value,
                    )
                else:
                    ratings.clear_rating(
                        version_id=vid,
                        project_id=project_id,
                        actor_user_id=actor_user_id,
                        note=reason or "manual clear from card menu",
                        task_id=value,
                    )
            new_rating = "nsfw" if clean_action == "mark" else "general"
            return {
                "status": "ok",
                "task_id": value,
                "content_rating": new_rating,
                "rating": new_rating,
            }
