"""FastAPI control plane for VerdantFlare Music YuE2 worker."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Annotated
import uuid

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse

from .engine import YuE2Engine
from .gpu_guard import (
    DuplicateInProgressError,
    FencePersistenceError,
    LeaseFenceGuard,
    StaleFenceError,
    read_runtime_identity,
    verify_internal_bearer,
)
from .score_schema import ScoreValidationError


MAX_UPLOAD_BYTES = 500 * 1024 * 1024


def _auth_required() -> bool:
    return any(
        os.environ.get(k, "").strip()
        for k in ("YUE2_API_KEY", "MUSIC_RUNTIME_TOKEN", "MUSIC_EDITOR_BEARER_TOKEN", "STATION_GPU_SCHEDULER_TOKEN")
    )


def _check_bearer_if_configured(request: Request) -> None:
    if _auth_required() and not verify_internal_bearer(request.headers.get("authorization", "")):
        raise HTTPException(status_code=401, detail="UNAUTHENTICATED")


def create_yue2_app(
    *,
    model_root: str | Path | None = None,
    temp_root: str | Path | None = None,
    state_path: str | Path | None = None,
    backend_mode: str | None = None,
    worker_python: str | None = None,
) -> FastAPI:
    resolved_model_root = Path(model_root or os.environ.get("YUE2_MODEL_ROOT", "/models/yue2"))
    resolved_temp_root = Path(temp_root or os.environ.get("YUE2_TEMP_ROOT", "/tmp/music-yue2"))
    resolved_state = state_path or os.environ.get("VF_GPU_GUARD_STATE_PATH", "").strip() or str(
        resolved_temp_root / "gpu_guard_state.json"
    )
    fence_guard = LeaseFenceGuard(state_path=resolved_state)
    engine = YuE2Engine(
        model_root=resolved_model_root,
        temp_root=resolved_temp_root,
        fence_guard=fence_guard,
        worker_python=worker_python,
        backend_mode=backend_mode,
    )

    app = FastAPI(title="VerdantFlare Music YuE2 API", version="0.1.0")
    app.state.fence_guard = fence_guard
    app.state.engine = engine

    @app.get("/health")
    async def health() -> JSONResponse:
        """Pure event-loop liveness probe (< 50 ms), never blocked by GPU inference."""
        active = max(engine.active_tasks, fence_guard.active_inflight_count)
        return JSONResponse(
            status_code=200,
            content={
                "status": "ok",
                "service": "music-yue2",
                "active_tasks": active,
                "residency_state": "S1" if active > 0 else "S2",
                "runtime_identity": read_runtime_identity(),
            },
        )

    @app.get("/ready")
    async def ready() -> JSONResponse:
        """Readiness probe: confirms local weight index readability and GPU guard health."""
        is_ready, details = engine.check_ready()
        active = max(engine.active_tasks, fence_guard.active_inflight_count)
        details["status"] = "ready" if is_ready else "not_ready"
        details["active_tasks"] = active
        details["residency_state"] = "S1" if active > 0 else ("S2" if is_ready else "S3")
        details["runtime_identity"] = read_runtime_identity()
        return JSONResponse(status_code=200 if is_ready else 503, content=details)

    @app.post("/internal/v1/gpu-residency/revoke-lease")
    async def revoke_gpu_lease(request: Request) -> JSONResponse:
        if not verify_internal_bearer(request.headers.get("authorization", "")):
            raise HTTPException(status_code=401, detail="UNAUTHENTICATED")
        try:
            body = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail="INVALID_JSON") from exc
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="INVALID_JSON")
        lease_id = str(body.get("lease_id") or "").strip()
        try:
            fencing_token = int(body.get("fencing_token") or 0)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail="INVALID_FENCING_TOKEN") from exc
        try:
            affected = fence_guard.revoke_lease(lease_id, fencing_token)
            ext_active = engine.active_tasks
            proof = fence_guard.reclaim_and_seal(
                lease_id=lease_id,
                fencing_token=fencing_token,
                active_tasks=ext_active,
                settled=ext_active == 0,
            )
        except FencePersistenceError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        settled = bool(isinstance(proof, dict) and proof.get("reclaimed") is True)
        return JSONResponse(
            status_code=200,
            content={
                "revoked": True,
                "settled": settled,
                "lease_id": lease_id,
                "fencing_token": fencing_token,
                "affected_tasks": affected,
                "reclaim_proof": proof,
            },
        )

    @app.post("/internal/v1/gpu-guard/reclaim")
    async def reclaim_gpu_guard(request: Request) -> JSONResponse:
        if not verify_internal_bearer(request.headers.get("authorization", "")):
            raise HTTPException(status_code=401, detail="UNAUTHENTICATED")
        try:
            body = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail="INVALID_JSON") from exc
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="INVALID_JSON")
        lease_id = str(body.get("lease_id") or "").strip()
        try:
            fencing_token = int(body.get("fencing_token") or 0)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail="INVALID_FENCING_TOKEN") from exc
        if not lease_id and fencing_token <= 0:
            raise HTTPException(status_code=400, detail="INVALID_REQUEST")
        ext_active = engine.active_tasks
        try:
            proof = fence_guard.reclaim_and_seal(
                lease_id=lease_id,
                fencing_token=fencing_token,
                active_tasks=ext_active,
                settled=ext_active == 0,
            )
        except FencePersistenceError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        active = int(proof["active_tasks"]) if isinstance(proof, dict) else ext_active
        settled = bool(isinstance(proof, dict) and proof.get("reclaimed") is True)
        return JSONResponse(
            status_code=200 if settled else 409,
            content={"ok": settled, "settled": settled, "active_tasks": active, "reclaim_proof": proof},
        )

    @app.post("/internal/v1/gpu-residency/evict-vram")
    async def evict_gpu_vram(request: Request) -> JSONResponse:
        if not verify_internal_bearer(request.headers.get("authorization", "")):
            raise HTTPException(status_code=401, detail="UNAUTHENTICATED")
        if engine.active_tasks > 0 or fence_guard.active_inflight_count > 0:
            raise HTTPException(status_code=409, detail="BUSY_S1_INFERENCE")
        # Subprocess workers exit immediately after each task, so resident VRAM is already 0.
        return JSONResponse(
            status_code=200,
            content={"evicted": True, "active_tasks": 0, "residency_state": "S2"},
        )

    @app.post("/v1/transcribe")
    async def transcribe(
        request: Request,
        audio: Annotated[UploadFile, File(...)],
        task_id: Annotated[str | None, Form()] = None,
    ) -> JSONResponse:
        _check_bearer_if_configured(request)
        raw_audio = await audio.read()
        if not raw_audio or len(raw_audio) > MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=400, detail="INVALID_AUDIO_UPLOAD")
        digest = hashlib.sha256(raw_audio).hexdigest()
        fence_req_id = str(uuid.uuid4())
        try:
            grant = fence_guard.extract_and_validate(request.headers, request_id=fence_req_id, request_digest=digest)
            fence_guard.verify_grant_live(grant)
        except DuplicateInProgressError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except FencePersistenceError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except (StaleFenceError, ValueError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

        task = engine.submit_transcribe(
            task_id=task_id,
            audio_bytes=raw_audio,
            audio_filename=audio.filename or "source.wav",
            fence_request_id=fence_req_id,
            grant=grant,
        )
        return JSONResponse(status_code=202, content=task.to_dict())

    @app.post("/v1/cover")
    async def cover(
        request: Request,
        score_json: Annotated[str, Form(...)],
        lyrics: Annotated[str, Form(...)],
        instructions: Annotated[str, Form(...)],
        cot: Annotated[str, Form()] = "melody",
        seed: Annotated[int, Form()] = 831001,
        max_duration_seconds: Annotated[float, Form()] = 60.0,
        task_id: Annotated[str | None, Form()] = None,
        voice_prefix: Annotated[UploadFile | None, File()] = None,
    ) -> JSONResponse:
        _check_bearer_if_configured(request)
        try:
            score_payload = json.loads(score_json)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="INVALID_SCORE_JSON") from exc

        prefix_bytes = await voice_prefix.read() if voice_prefix is not None else None
        if prefix_bytes is not None and len(prefix_bytes) > MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=400, detail="INVALID_VOICE_PREFIX_UPLOAD")

        # Validate score BEFORE acquiring GPU fence so raw/invalid scores never touch GPU
        try:
            from .score_schema import validate_score_payload

            validate_score_payload(score_payload, require_reviewed_stage=True)
        except ScoreValidationError as exc:
            raise HTTPException(status_code=400, detail=f"INVALID_ARGUMENT:{exc}") from exc

        digest_src = json.dumps(
            {
                "score": score_payload,
                "lyrics": lyrics,
                "instructions": instructions,
                "cot": cot,
                "seed": seed,
                "max_duration_seconds": max_duration_seconds,
            },
            sort_keys=True,
        ).encode("utf-8")
        digest = hashlib.sha256(digest_src + (prefix_bytes or b"")).hexdigest()
        fence_req_id = str(uuid.uuid4())
        try:
            grant = fence_guard.extract_and_validate(request.headers, request_id=fence_req_id, request_digest=digest)
            fence_guard.verify_grant_live(grant)
        except DuplicateInProgressError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except FencePersistenceError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except (StaleFenceError, ValueError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

        task = engine.submit_cover(
            task_id=task_id,
            score_payload=score_payload,
            lyrics=lyrics,
            instructions=instructions,
            cot=cot,
            seed=seed,
            max_duration_seconds=max_duration_seconds,
            voice_prefix_bytes=prefix_bytes,
            voice_prefix_filename=voice_prefix.filename if voice_prefix is not None else None,
            fence_request_id=fence_req_id,
            grant=grant,
        )
        return JSONResponse(status_code=202, content=task.to_dict())

    @app.get("/v1/tasks/{task_id}")
    async def get_task(task_id: str, request: Request) -> JSONResponse:
        _check_bearer_if_configured(request)
        task = engine.get_task(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="TASK_NOT_FOUND")
        return JSONResponse(status_code=200, content=task.to_dict())

    @app.post("/v1/tasks/{task_id}/cancel")
    async def cancel_task(task_id: str, request: Request) -> JSONResponse:
        _check_bearer_if_configured(request)
        task = engine.cancel_task(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="TASK_NOT_FOUND")
        return JSONResponse(status_code=200, content=task.to_dict())

    @app.get("/v1/tasks/{task_id}/result/{filename}")
    async def download_result(task_id: str, filename: str, request: Request) -> FileResponse:
        _check_bearer_if_configured(request)
        path = engine.get_result_file(task_id, filename)
        if path is None:
            raise HTTPException(status_code=404, detail="RESULT_NOT_FOUND")
        return FileResponse(path=path, filename=path.name)

    return app


app = create_yue2_app()
