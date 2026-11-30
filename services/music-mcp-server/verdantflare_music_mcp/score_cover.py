"""Score-conditioned cover orchestration: SheetSage2 transcription, reviewed score lineage, YuE2 cover, and durable idempotency."""
from __future__ import annotations

from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
import time
from typing import Any
import uuid

from .artifacts import ArtifactNotFound, ArtifactRecord, ArtifactStore, require_artifact_id, require_project_id


class ScoreContractError(ValueError):
    """Raised on invalid score payloads, missing reviewed stage, or cross-project artifact access."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"{code}: {message}")


class IdempotencyConflictError(ValueError):
    """Raised when the same (project_id, operation, request_id) is reused with different parameters."""

    def __init__(self, message: str = "idempotency key reused with different parameters") -> None:
        self.status_code = 409
        super().__init__(f"409 Conflict: {message}")


def require_request_id(request_id: str) -> str:
    raw = str(request_id or "").strip()
    try:
        parsed = uuid.UUID(raw)
    except (ValueError, TypeError) as exc:
        raise ScoreContractError("INVALID_ARGUMENT", "request_id must be a valid UUID") from exc
    return str(parsed)


def canonical_input_sha256(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def validate_score_json(payload: Any, *, require_reviewed: bool = False) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ScoreContractError("INVALID_ARGUMENT", "score payload must be a JSON object")
    schema_version = str(payload.get("schema_version") or "").strip()
    if schema_version not in ("1.0", "score.v1"):
        raise ScoreContractError("INVALID_ARGUMENT", "score schema_version must be '1.0'")
    if require_reviewed and str(payload.get("score_stage") or "").strip().lower() != "reviewed":
        raise ScoreContractError("INVALID_ARGUMENT", "score_asset_id must have score_stage == 'reviewed'")

    duration = payload.get("duration_seconds")
    if isinstance(duration, bool) or not isinstance(duration, (int, float)) or float(duration) <= 0:
        raise ScoreContractError("INVALID_ARGUMENT", "duration_seconds must be positive")
    duration_f = float(duration)

    bpm = payload.get("bpm")
    if isinstance(bpm, bool) or not isinstance(bpm, (int, float)) or not (20.0 <= float(bpm) <= 300.0):
        raise ScoreContractError("INVALID_ARGUMENT", "bpm must be in [20, 300]")

    key = str(payload.get("key") or "").strip()
    if not key:
        raise ScoreContractError("INVALID_ARGUMENT", "key must be non-empty")

    beats = payload.get("beats")
    if not isinstance(beats, list) or not beats:
        raise ScoreContractError("INVALID_ARGUMENT", "beats must be a non-empty list")
    prev_b = -1.0
    for idx, b in enumerate(beats):
        v = b.get("time") if isinstance(b, dict) else b
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise ScoreContractError("INVALID_ARGUMENT", f"beats[{idx}] must be numeric")
        vf = float(v)
        if vf < 0.0 or vf > duration_f + 1e-3 or vf <= prev_b:
            raise ScoreContractError("INVALID_ARGUMENT", f"beats[{idx}] violates monotonic bounds")
        prev_b = vf

    notes = payload.get("notes")
    if not isinstance(notes, list) or not notes:
        raise ScoreContractError("INVALID_ARGUMENT", "notes must be a non-empty list")
    prev_n = -1.0
    for idx, n in enumerate(notes):
        if not isinstance(n, dict):
            raise ScoreContractError("INVALID_ARGUMENT", f"notes[{idx}] must be an object")
        s, e, p = n.get("start"), n.get("end"), n.get("pitch")
        if (
            isinstance(s, bool)
            or isinstance(e, bool)
            or isinstance(p, bool)
            or not isinstance(s, (int, float))
            or not isinstance(e, (int, float))
            or not isinstance(p, int)
        ):
            raise ScoreContractError("INVALID_ARGUMENT", f"notes[{idx}] has invalid field types")
        sf, ef = float(s), float(e)
        if sf < 0.0 or ef <= sf or ef > duration_f + 1e-3 or sf < prev_n or not (0 <= p <= 127):
            raise ScoreContractError("INVALID_ARGUMENT", f"notes[{idx}] out of bounds")
        prev_n = sf

    chords = payload.get("chords")
    if not isinstance(chords, list) or not chords:
        raise ScoreContractError("INVALID_ARGUMENT", "chords must be a non-empty list")
    prev_c = -1.0
    for idx, c in enumerate(chords):
        if not isinstance(c, dict):
            raise ScoreContractError("INVALID_ARGUMENT", f"chords[{idx}] must be an object")
        s, e, sym = c.get("start"), c.get("end"), str(c.get("symbol") or "").strip()
        if isinstance(s, bool) or isinstance(e, bool) or not isinstance(s, (int, float)) or not isinstance(e, (int, float)) or not sym:
            raise ScoreContractError("INVALID_ARGUMENT", f"chords[{idx}] has invalid fields")
        sf, ef = float(s), float(e)
        if sf < 0.0 or ef <= sf or ef > duration_f + 1e-3 or sf <= prev_c:
            raise ScoreContractError("INVALID_ARGUMENT", f"chords[{idx}] violates monotonic bounds")
        prev_c = sf

    return {
        "note_count": len(notes),
        "chord_count": len(chords),
        "beat_count": len(beats),
        "duration_seconds": round(duration_f, 3),
        "bpm": round(float(bpm), 2),
        "key": key,
    }


class ScoreIdempotencyLedger:
    """Durable (project_id, operation, request_id) idempotency store persisted inside ArtifactStore root."""

    def __init__(self, store: ArtifactStore) -> None:
        self.store = store
        self._lock = threading.RLock()

    @property
    def ledger_path(self) -> Path:
        return self.store.root / "score_idempotency.json"

    def _load_locked(self) -> dict[str, dict[str, Any]]:
        if not self.ledger_path.is_file():
            return {}
        try:
            doc = json.loads(self.ledger_path.read_text(encoding="utf-8"))
            entries = doc.get("entries") if isinstance(doc, dict) else None
            return entries if isinstance(entries, dict) else {}
        except Exception:
            return {}

    def _save_locked(self, entries: dict[str, dict[str, Any]]) -> None:
        self.store.ensure_ready()
        data = (
            json.dumps(
                {
                    "schema_version": 1,
                    "updated_at": datetime.now(UTC).isoformat(),
                    "entries": entries,
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n"
        ).encode("utf-8")
        fd, tmp = tempfile.mkstemp(prefix=".score-idem-", dir=self.store.root)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            os.replace(tmp, self.ledger_path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    @staticmethod
    def make_key(project_id: str, operation: str, request_id: str) -> str:
        return f"{project_id}\x1f{operation}\x1f{request_id}"

    def claim_or_replay(
        self,
        *,
        project_id: str,
        operation: str,
        request_id: str,
        input_sha256: str,
    ) -> tuple[bool, dict[str, Any]]:
        """Atomically reserve an idempotency slot or return an existing record.

        Returns (is_owner, record). Raises IdempotencyConflictError on same-key different-params.
        """
        key = self.make_key(project_id, operation, request_id)
        with self._lock:
            entries = self._load_locked()
            existing = entries.get(key)
            if existing is not None:
                if existing.get("input_sha256") != input_sha256:
                    raise IdempotencyConflictError(
                        f"key ({project_id}, {operation}, {request_id}) already bound to different parameters"
                    )
                return False, dict(existing)

            record = {
                "project_id": project_id,
                "operation": operation,
                "request_id": request_id,
                "input_sha256": input_sha256,
                "task_id": f"task_{uuid.uuid4().hex[:16]}",
                "status": "queued",
                "created_at": datetime.now(UTC).isoformat(),
                "result": None,
                "error": None,
            }
            entries[key] = record
            self._save_locked(entries)
            return True, dict(record)

    def complete(
        self,
        *,
        project_id: str,
        operation: str,
        request_id: str,
        result: dict[str, Any],
    ) -> dict[str, Any]:
        key = self.make_key(project_id, operation, request_id)
        with self._lock:
            entries = self._load_locked()
            rec = entries.get(key) or {}
            rec["status"] = "completed"
            rec["result"] = result
            rec["updated_at"] = datetime.now(UTC).isoformat()
            entries[key] = rec
            self._save_locked(entries)
            return dict(rec)

    def fail(
        self,
        *,
        project_id: str,
        operation: str,
        request_id: str,
        error: str,
        status: str = "failed",
    ) -> None:
        key = self.make_key(project_id, operation, request_id)
        with self._lock:
            entries = self._load_locked()
            rec = entries.get(key)
            if rec is not None:
                rec["status"] = status
                rec["error"] = error
                rec["updated_at"] = datetime.now(UTC).isoformat()
                entries[key] = rec
                self._save_locked(entries)


def _describe_artifact(store: ArtifactStore, rec: ArtifactRecord) -> dict[str, Any]:
    out = rec.model_dump()
    if store.public_base_url:
        out["download_url"] = f"{store.public_base_url}/artifacts/{rec.artifact_id}"
    return out


def _read_project_artifact(store: ArtifactStore, artifact_id: str, project_id: str, label: str) -> tuple[ArtifactRecord, bytes]:
    aid = require_artifact_id(artifact_id)
    try:
        rec = store.get(aid, project_id=None)
    except ArtifactNotFound as exc:
        raise ScoreContractError("NOT_FOUND", f"{label} ({aid}) does not exist") from exc
    if rec.project_id != project_id:
        raise ScoreContractError("PERMISSION_DENIED", f"{label} ({aid}) does not belong to project {project_id}")
    return store.read(aid, project_id)


def _poll_yue2_task(executor: Any, worker_task_id: str, *, timeout_seconds: float = 1200.0) -> dict[str, Any]:
    base_url = executor.service_urls.yue2
    if not base_url:
        raise ScoreContractError("FAILED_PRECONDITION", "music-yue2 service URL is not configured")
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        resp = executor.client.get(
            f"{base_url}/v1/tasks/{worker_task_id}",
            headers=executor._yue2_headers(),
            timeout=30.0,
        )
        if resp.status_code != 200:
            raise RuntimeError(f"music-yue2 task poll returned HTTP {resp.status_code}")
        doc = resp.json()
        status = str(doc.get("status") or "")
        if status == "completed":
            return doc
        if status in ("failed", "cancelled"):
            raise RuntimeError(f"music-yue2 task {worker_task_id} ended with {status}: {doc.get('error')}")
        time.sleep(0.25)
    raise TimeoutError(f"music-yue2 task {worker_task_id} timed out after {timeout_seconds}s")


def transcribe_score(
    executor: Any,
    *,
    project_id: str,
    request_id: str,
    audio_asset_id: str,
    vocal_asset_id: str | None = None,
) -> dict[str, Any]:
    proj = require_project_id(project_id)
    req_id = require_request_id(request_id)
    audio_rec, audio_bytes = _read_project_artifact(executor.store, audio_asset_id, proj, "audio_asset_id")
    vocal_rec: ArtifactRecord | None = None
    if vocal_asset_id:
        vocal_rec, _ = _read_project_artifact(executor.store, vocal_asset_id, proj, "vocal_asset_id")

    input_hash = canonical_input_sha256(
        {
            "project_id": proj,
            "audio_asset_id": audio_rec.artifact_id,
            "audio_sha256": audio_rec.sha256,
            "vocal_asset_id": vocal_rec.artifact_id if vocal_rec else None,
        }
    )
    ledger = ScoreIdempotencyLedger(executor.store)
    is_owner, entry = ledger.claim_or_replay(
        project_id=proj,
        operation="music.transcribe_score",
        request_id=req_id,
        input_sha256=input_hash,
    )
    if not is_owner:
        if entry.get("result"):
            out = dict(entry["result"])
            out["idempotent_replay"] = True
            return out
        return {
            "task_id": entry["task_id"],
            "status": entry["status"],
            "project_id": proj,
            "request_id": req_id,
            "idempotent_replay": True,
        }

    if not executor.service_urls.yue2:
        ledger.fail(project_id=proj, operation="music.transcribe_score", request_id=req_id, error="yue2_not_configured")
        raise ScoreContractError("FAILED_PRECONDITION", "music-yue2 service URL is not configured")

    try:
        with executor._hold_consumer_gpu(
            "yue2",
            executor.service_urls.yue2,
            parent_task_id=entry["task_id"],
            probe_headers=executor._yue2_headers(),
        ) as (grant_headers, record_proof):
            headers = {**executor._yue2_headers(), **(grant_headers or {})}
            submit = executor.client.post(
                f"{executor.service_urls.yue2}/v1/transcribe",
                headers=headers,
                files={"audio": (audio_rec.filename, audio_bytes, audio_rec.media_type)},
                data={"task_id": entry["task_id"]},
                timeout=60.0,
            )
            if submit.status_code not in (200, 202):
                raise RuntimeError(f"music-yue2 /v1/transcribe returned HTTP {submit.status_code}: {submit.text[:300]}")
            worker_tid = str(submit.json().get("task_id") or entry["task_id"])
            done = _poll_yue2_task(executor, worker_tid)
            if isinstance(done.get("reclaim_proof"), dict):
                record_proof(done["reclaim_proof"])
            dl = executor.client.get(
                f"{executor.service_urls.yue2}/v1/tasks/{worker_tid}/result/score.raw.json",
                headers=executor._yue2_headers(),
                timeout=60.0,
            )
            if dl.status_code != 200:
                raise RuntimeError(f"music-yue2 result download failed: HTTP {dl.status_code}")
            score_doc = dl.json()

        score_doc["score_stage"] = "raw"
        score_doc["project_id"] = proj
        score_doc["source_audio_asset_id"] = audio_rec.artifact_id
        score_doc["source_audio_sha256"] = audio_rec.sha256
        if vocal_rec is not None:
            score_doc["vocal_asset_id"] = vocal_rec.artifact_id
        diag = validate_score_json(score_doc, require_reviewed=False)
        raw_bytes = (json.dumps(score_doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        art = executor.store.create(
            project_id=proj,
            operation="music.transcribe_score",
            filename="score.raw.json",
            media_type="application/json",
            payload=raw_bytes,
        )
        result = {
            "task_id": entry["task_id"],
            "status": "completed",
            "project_id": proj,
            "request_id": req_id,
            "score_stage": "raw",
            "source_audio_asset_id": audio_rec.artifact_id,
            "score_asset": _describe_artifact(executor.store, art),
            "diagnostics": diag,
            "peak_vram_bytes": int(done.get("peak_vram_bytes") or 0),
        }
        ledger.complete(project_id=proj, operation="music.transcribe_score", request_id=req_id, result=result)
        return result
    except Exception as exc:
        ledger.fail(project_id=proj, operation="music.transcribe_score", request_id=req_id, error=str(exc))
        raise


def register_score(
    executor: Any,
    *,
    project_id: str,
    request_id: str,
    raw_score_asset_id: str,
    reviewed_score_json: dict[str, Any] | str,
) -> dict[str, Any]:
    proj = require_project_id(project_id)
    req_id = require_request_id(request_id)
    raw_rec, raw_bytes = _read_project_artifact(executor.store, raw_score_asset_id, proj, "raw_score_asset_id")
    try:
        raw_doc = json.loads(raw_bytes.decode("utf-8"))
    except Exception as exc:
        raise ScoreContractError("INVALID_ARGUMENT", "raw_score_asset_id is not valid JSON") from exc
    if str(raw_doc.get("score_stage") or "").strip().lower() != "raw":
        raise ScoreContractError("INVALID_ARGUMENT", "raw_score_asset_id must reference a raw score artifact")

    if isinstance(reviewed_score_json, str):
        try:
            reviewed_doc = json.loads(reviewed_score_json)
        except ValueError as exc:
            raise ScoreContractError("INVALID_ARGUMENT", "reviewed_score_json is not valid JSON") from exc
    elif isinstance(reviewed_score_json, dict):
        reviewed_doc = dict(reviewed_score_json)
    else:
        raise ScoreContractError("INVALID_ARGUMENT", "reviewed_score_json must be a JSON object or string")

    reviewed_doc["score_stage"] = "reviewed"
    reviewed_doc["project_id"] = proj
    reviewed_doc["raw_score_asset_id"] = raw_rec.artifact_id
    reviewed_doc["raw_score_sha256"] = raw_rec.sha256
    reviewed_doc["source_audio_asset_id"] = str(raw_doc.get("source_audio_asset_id") or "")
    diag = validate_score_json(reviewed_doc, require_reviewed=True)

    input_hash = canonical_input_sha256(
        {
            "project_id": proj,
            "raw_score_asset_id": raw_rec.artifact_id,
            "reviewed_score": reviewed_doc,
        }
    )
    ledger = ScoreIdempotencyLedger(executor.store)
    is_owner, entry = ledger.claim_or_replay(
        project_id=proj,
        operation="music.register_score",
        request_id=req_id,
        input_sha256=input_hash,
    )
    if not is_owner and entry.get("result"):
        out = dict(entry["result"])
        out["idempotent_replay"] = True
        return out

    payload_bytes = (json.dumps(reviewed_doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    art = executor.store.create(
        project_id=proj,
        operation="music.register_score",
        filename="score.reviewed.json",
        media_type="application/json",
        payload=payload_bytes,
    )
    result = {
        "task_id": entry["task_id"],
        "status": "completed",
        "project_id": proj,
        "request_id": req_id,
        "score_stage": "reviewed",
        "raw_score_asset_id": raw_rec.artifact_id,
        "source_audio_asset_id": reviewed_doc["source_audio_asset_id"],
        "score_asset": _describe_artifact(executor.store, art),
        "diagnostics": diag,
    }
    ledger.complete(project_id=proj, operation="music.register_score", request_id=req_id, result=result)
    return result


def cover_from_score(
    executor: Any,
    *,
    project_id: str,
    request_id: str,
    score_asset_id: str,
    lyrics: str,
    instructions: str,
    vocal_language: str = "zh",
    cot: str = "melody",
    voice_prefix_asset_id: str | None = None,
    max_duration_seconds: float = 60.0,
    seed: int = 831001,
) -> dict[str, Any]:
    proj = require_project_id(project_id)
    req_id = require_request_id(request_id)
    if not str(lyrics or "").strip():
        raise ScoreContractError("INVALID_ARGUMENT", "lyrics must be non-empty")
    if not str(instructions or "").strip():
        raise ScoreContractError("INVALID_ARGUMENT", "instructions must be non-empty")

    score_rec, score_bytes = _read_project_artifact(executor.store, score_asset_id, proj, "score_asset_id")
    try:
        score_doc = json.loads(score_bytes.decode("utf-8"))
    except Exception as exc:
        raise ScoreContractError("INVALID_ARGUMENT", "score_asset_id is not valid JSON") from exc

    # Strictly reject raw scores or malformed scores BEFORE touching GPU or ledger
    validate_score_json(score_doc, require_reviewed=True)

    prefix_rec: ArtifactRecord | None = None
    prefix_bytes: bytes | None = None
    if voice_prefix_asset_id:
        prefix_rec, prefix_bytes = _read_project_artifact(
            executor.store, voice_prefix_asset_id, proj, "voice_prefix_asset_id"
        )

    input_hash = canonical_input_sha256(
        {
            "project_id": proj,
            "score_asset_id": score_rec.artifact_id,
            "score_sha256": score_rec.sha256,
            "lyrics": lyrics,
            "instructions": instructions,
            "vocal_language": vocal_language,
            "cot": cot,
            "voice_prefix_asset_id": prefix_rec.artifact_id if prefix_rec else None,
            "max_duration_seconds": float(max_duration_seconds),
            "seed": int(seed),
        }
    )
    ledger = ScoreIdempotencyLedger(executor.store)
    is_owner, entry = ledger.claim_or_replay(
        project_id=proj,
        operation="music.cover_from_score",
        request_id=req_id,
        input_sha256=input_hash,
    )
    if not is_owner:
        if entry.get("result"):
            out = dict(entry["result"])
            out["idempotent_replay"] = True
            return out
        return {
            "task_id": entry["task_id"],
            "status": entry["status"],
            "project_id": proj,
            "request_id": req_id,
            "idempotent_replay": True,
        }

    if not executor.service_urls.yue2:
        ledger.fail(project_id=proj, operation="music.cover_from_score", request_id=req_id, error="yue2_not_configured")
        raise ScoreContractError("FAILED_PRECONDITION", "music-yue2 service URL is not configured")

    try:
        with executor._hold_consumer_gpu(
            "yue2",
            executor.service_urls.yue2,
            parent_task_id=entry["task_id"],
            probe_headers=executor._yue2_headers(),
        ) as (grant_headers, record_proof):
            headers = {**executor._yue2_headers(), **(grant_headers or {})}
            form_data = {
                "score_json": json.dumps(score_doc, ensure_ascii=False),
                "lyrics": lyrics,
                "instructions": instructions,
                "cot": cot,
                "seed": str(int(seed)),
                "max_duration_seconds": str(float(max_duration_seconds)),
                "task_id": entry["task_id"],
            }
            files = {}
            if prefix_rec is not None and prefix_bytes is not None:
                files["voice_prefix"] = (prefix_rec.filename, prefix_bytes, prefix_rec.media_type)
            submit = executor.client.post(
                f"{executor.service_urls.yue2}/v1/cover",
                headers=headers,
                data=form_data,
                files=files or None,
                timeout=60.0,
            )
            if submit.status_code not in (200, 202):
                raise RuntimeError(f"music-yue2 /v1/cover returned HTTP {submit.status_code}: {submit.text[:300]}")
            worker_tid = str(submit.json().get("task_id") or entry["task_id"])
            done = _poll_yue2_task(executor, worker_tid)
            if isinstance(done.get("reclaim_proof"), dict):
                record_proof(done["reclaim_proof"])
            dl = executor.client.get(
                f"{executor.service_urls.yue2}/v1/tasks/{worker_tid}/result/Demo_Cover_1.wav",
                headers=executor._yue2_headers(),
                timeout=120.0,
            )
            if dl.status_code != 200:
                raise RuntimeError(f"music-yue2 audio download failed: HTTP {dl.status_code}")
            wav_bytes = dl.content

        art = executor.store.create(
            project_id=proj,
            operation="music.cover_from_score",
            filename="Demo_Cover_1.wav",
            media_type="audio/wav",
            payload=wav_bytes,
        )
        result = {
            "task_id": entry["task_id"],
            "status": "completed",
            "project_id": proj,
            "request_id": req_id,
            "score_asset_id": score_rec.artifact_id,
            "vocal_language": vocal_language,
            "cot": cot,
            "seed": int(seed),
            "license": "CC-BY-NC-4.0",
            "candidate_asset": _describe_artifact(executor.store, art),
            "peak_vram_bytes": int(done.get("peak_vram_bytes") or 0),
        }
        ledger.complete(project_id=proj, operation="music.cover_from_score", request_id=req_id, result=result)
        return result
    except Exception as exc:
        ledger.fail(project_id=proj, operation="music.cover_from_score", request_id=req_id, error=str(exc))
        raise
