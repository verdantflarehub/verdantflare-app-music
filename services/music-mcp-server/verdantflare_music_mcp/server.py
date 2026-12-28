from __future__ import annotations

from . import handoff
import contextlib
from contextvars import ContextVar
from functools import wraps
import hmac
import json
import os
import threading
import time
from typing import Annotated, Any
import uuid

from jsonschema import Draft202012Validator
from mcp import types
from pydantic import Field
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Mount, Route

from . import __version__
from .access import CURRENT, Access, budget_permitted, permitted, standalone
from .track_bindings import FIXED, TrackBindings, operator_arguments
from .track_delivery import TrackDelivery, approved_track
from .tool_names import AUDIO_IMPORT, PUBLIC, MusicServer, public_description
from .review_rules import MUSIC_REVIEW_RULES
from .artifacts import ArtifactError, ArtifactNotFound, ArtifactRecord, ArtifactStore, require_project_id
from .content_rating import ContentRatingError, ContentRatingStore, include_nsfw_from_headers
from .dashboard import MusicDashboard
from .duet import DuetLine
from .executor import ExecutionError, MusicExecutor, ServiceURLs, validate_pcm_wav
from .registry import EtcdRegistry
from .master_requests import master_once
from . import song_requests, budget
from . import score_cover as _score_cover
from .project_audio import ProjectAudioImporter
from .results import artifact_result, structured_result
from .tasks import TaskNotFound, TaskStore


store = ArtifactStore.from_environment()
artifacts = store
ratings = ContentRatingStore(store.root / "tasks.db", domain="music")
task_store = TaskStore(store, ratings=ratings)
tasks = task_store
_DEFAULT_STORE = store
_DEFAULT_TASKS = task_store
_DEFAULT_RATINGS = ratings
executor = MusicExecutor(store, ServiceURLs.from_environment())
project_audio_importer = ProjectAudioImporter()
mcp = MusicServer("VerdantFlare Music")


def _active_store() -> ArtifactStore:
    if artifacts is not _DEFAULT_STORE and store is _DEFAULT_STORE:
        return artifacts
    return store


def _active_ratings() -> ContentRatingStore:
    global ratings
    active_s = _active_store()
    active_t = task_store if tasks is _DEFAULT_TASKS else tasks
    expected_db = getattr(active_t, "db_path", active_s.root / "tasks.db")
    if ratings is not _DEFAULT_RATINGS:
        return ratings
    if ratings.db_path != expected_db:
        ratings = ContentRatingStore(expected_db, domain="music")
    return ratings


def _active_tasks() -> TaskStore:
    active_s = _active_store()
    active_r = _active_ratings()
    active_t = tasks if tasks is not _DEFAULT_TASKS else task_store
    if active_t.store is not active_s:
        active_t.store = active_s
        active_t.tasks_file = active_s.root / "tasks.json"
        active_t.db_path = active_s.root / "tasks.db"
    active_t.ratings = active_r
    return active_t


def _gpu_idle_loop() -> None:
    while True:
        time.sleep(30)
        try:
            executor.gpu.maybe_scale_down()
        except Exception:
            pass


if os.environ.get("MUSIC3_OPERATOR_MCP_URL", "").strip():
    executor.gpu.enabled = False
    if hasattr(executor, "scheduler") and hasattr(executor.scheduler, "enabled"):
        executor.scheduler.enabled = False

if executor.gpu.enabled:
    threading.Thread(target=_gpu_idle_loop, name="music-gpu-idle", daemon=True).start()

MUSIC_CALLER: ContextVar[dict[str, str] | None] = ContextVar("music_verified_caller", default=None)


def _forward_music_operator(
    operator_mcp_url: str,
    canonical_tool: str,
    operator_app_id: str,
    arguments: dict[str, Any],
    *,
    project_id: str,
    request_id: str | None = None,
    timeout_seconds: int = 900,
) -> types.CallToolResult:
    """D4 controlled forwarding alias helper: forwards to independent Music operator MCP without local queue or K8s/GPU lease."""
    import urllib.error
    import urllib.request

    eff_timeout = int(os.environ.get("MUSIC_OPERATOR_FORWARD_TIMEOUT_SECONDS", str(timeout_seconds)) or timeout_seconds)
    eff_req_id = (request_id or "").strip() or uuid.uuid4().hex
    rpc_payload = json.dumps({
        "jsonrpc": "2.0",
        "id": eff_req_id,
        "method": "tools/call",
        "params": {
            "name": canonical_tool,
            "arguments": {**operator_arguments(arguments), "request_id": eff_req_id},
        },
    }).encode("utf-8")

    headers: dict[str, str] = {"Content-Type": "application/json", "X-Project-Id": project_id}
    caller = MUSIC_CALLER.get()
    if isinstance(caller, dict):
        if caller.get("user_id"):
            headers["X-User-Id"] = caller["user_id"]
        if caller.get("organization_id"):
            headers["X-Organization-Id"] = caller["organization_id"]
        if caller.get("request_id"):
            headers["X-Request-Id"] = caller["request_id"]

    req = urllib.request.Request(operator_mcp_url, data=rpc_payload, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=eff_timeout) as resp:
            status_code = resp.status
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        status_code = exc.code
        raw_err = exc.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw_err)
        except Exception:
            body = {"error": {"message": raw_err or "APP_STOPPED"}}
    except Exception as exc:
        status_code = 502
        body = {"error": {"message": f"operator transport error: {exc}"}}

    if status_code >= 400 or "error" in body:
        err_obj = body.get("error")
        err_msg = (err_obj.get("message") if isinstance(err_obj, dict) else str(err_obj or "")) or f"operator error ({status_code})"
        payload = {
            "error": "APP_STOPPED" if "APP_STOPPED" in err_msg else "OPERATOR_ERROR",
            "error_code": "APP_STOPPED" if "APP_STOPPED" in err_msg else "OPERATOR_ERROR",
            "deprecated_alias": True,
            "canonical_tool": canonical_tool,
            "operator_app_id": operator_app_id,
        }
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))],
            structuredContent=payload,
            isError=True,
        )

    response = body.get("result") or {}
    fields = ("task_id", "request_id", "status", "execution_mode", "execution_route",
              "gpu_count", "created_at", "prefer_chengdu_bridge")
    res = {k: response[k] for k in fields if k in response and isinstance(response[k], (str, bool, int))}
    if canonical_tool == "music3.generate":
        for k in ("audio_sha256", "audio_bytes"):
            if k in response:
                res[k] = response[k]
    res["deprecated_alias"] = True
    res["canonical_tool"] = canonical_tool
    res["operator_app_id"] = operator_app_id
    return structured_result(res)


def _delivery_caller():
    access = CURRENT.get()
    if access is None and standalone():
        return None
    if access is None or not access.user or not access.organization:
        raise ArtifactError("verified Music identity required")
    return {"organization_id": access.organization, "user_id": access.user}


def _delivery_task(task, *, recover=False, visible_output=False):
    caller = _delivery_caller()
    if caller is None:
        return task
    project, task_id = task["project_id"], task["task_id"]
    tracks = TrackDelivery(_active_store())
    visible = {a["artifact_id"] for a in task.get("artifacts", [])}
    status, receipts = tracks.snapshot(caller, project, task_id, visible, visible_output=visible_output)
    if recover and status == "archiving" and permitted(project, write=True):
        try:
            with project_audio_importer.delivery_client() as client:
                tracks.resume(caller, project, task_id, client)
        except (ArtifactError, ExecutionError, OSError):
            # Keep the original locator pollable even after a lost PUT/commit.
            pass
        status, receipts = tracks.snapshot(caller, project, task_id, visible)
    # Historical execution state survives even when no central receipt exists.
    execution = task.get("status", "completed") if status == "unavailable" else status
    return {**task, "artifacts": receipts, "status": execution, "delivery_status": status,
            "artifact_id": receipts[0]["artifact_id"] if receipts else None}


def _emit_artifact_result(
    project_id: str,
    operation: str,
    records: list[ArtifactRecord],
    params: dict[str, Any] | None = None,
) -> types.CallToolResult:
    active_s = _active_store()
    caller = _delivery_caller()
    task = _active_tasks().record_operation(
        project_id=project_id, operation=operation, records=records, params=params,
    )
    if caller and any(approved_track(r) for r in records):
        TrackDelivery(active_s).stage(caller, project_id, task["task_id"], records)
        issued = _delivery_task(task, recover=True)
        return structured_result({k: issued[k] for k in (
            "project_id", "operation", "task_id", "status", "artifact_id", "artifacts"
        )})
    if caller:
        # Non-deliverable training samples and intermediate vocals stay private.
        records = [r for r in records if not r.media_type.startswith("audio/")]
    return artifact_result(active_s, project_id, operation, records)


@mcp.tool(name="workflow.preflight", description='Check technical readiness, voice-model availability, redraw and score-cover capability. Readiness is not musical approval.' + "\n\n" + MUSIC_REVIEW_RULES)
def workflow_preflight(
    workflow: str,
    voice_source: str | None = None,
    voice_model_id: str | None = None,
    require_local_redraw: bool = False,
    require_score_cover: bool = False,
) -> types.CallToolResult:
    """Check technical readiness, exact voice-model availability, redraw, and YuE2 score-cover capability."""
    return structured_result(
        executor.preflight(
            workflow=workflow,
            voice_source=voice_source,
            voice_model_id=voice_model_id,
            require_local_redraw=require_local_redraw,
            require_score_cover=require_score_cover,
        )
    )


def _csv_environment(name: str, defaults: list[str]) -> list[str]:
    configured = [value.strip() for value in os.environ.get(name, "").split(",") if value.strip()]
    return configured or defaults


def transport_security_from_environment() -> TransportSecuritySettings:
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=_csv_environment(
            "MUSIC_MCP_ALLOWED_HOSTS",
            ["127.0.0.1:*", "localhost:*", "[::1]:*"],
        ),
        allowed_origins=_csv_environment(
            "MUSIC_MCP_ALLOWED_ORIGINS",
            ["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"],
        ),
    )


def _native_track(project_id, fixed):
    caller = MUSIC_CALLER.get()
    if not caller:
        raise ArtifactNotFound("verified caller required")
    return TrackBindings(_active_store()).resolve(
        caller, project_id, fixed, _active_tasks(), project_audio_importer,
    )


mcp.resolve_audio = _native_track


@mcp.tool(name="music.audio.bind")
def bind_audio(project_id: str, filename: str, expected_sha256: str,
               source: dict[str, Any], artifact_id: Annotated[str, Field(pattern=f"^{FIXED.pattern}$")]) -> types.CallToolResult:
    """Bind a fixed Station WAV from project_file (revision_id, optional file_id)
    or speech_output (task_id, output_name). Pass the same vfa1_ ID to audio tools.
    """
    caller = MUSIC_CALLER.get()
    active = _active_store()
    record, receipt, _ = project_audio_importer.import_audio(
        active, caller=caller, project_id=project_id, filename=filename,
        expected_sha256=expected_sha256, source=source, artifact_id=artifact_id,
    )
    if _active_tasks().is_artifact_nsfw(record.artifact_id) or _active_tasks().is_artifact_nsfw(artifact_id):
        raise ArtifactNotFound("track unavailable")
    TrackBindings(active).remember(caller, project_id, [(artifact_id, record, source)])
    item = {"artifact_id": artifact_id, "filename": record.filename, "media_type": record.media_type,
            "sha256": record.sha256, "size": record.size}
    return structured_result({"status": "completed", "operation": "music.audio.bind",
                              "project_id": project_id, "source": receipt,
                              "artifact_id": artifact_id, "artifacts": [item]})


@mcp.tool(name="music.generate", description='Generate an original song from lyrics and instructions; this is not performance-preserving rearrangement.' + "\n\n" + MUSIC_REVIEW_RULES)
def music_generate(
    project_id: str,
    lyrics: str,
    instructions: str,
    candidate_number: int,
    seed: int = 7,
    max_duration_seconds: float = 200.0,
    request_id: str | None = None,
) -> types.CallToolResult:
    """Generate one approved Music3 candidate and preserve its natural ending within the duration cap."""
    if not permitted(project_id, write=True):
        raise TaskNotFound("project unavailable")
    op_url = os.environ.get("MUSIC3_OPERATOR_MCP_URL", "").strip()
    if request_id is not None:
        if not op_url or not handoff.ready():
            raise ValueError("local Music3 operator unavailable")
        return structured_result(song_requests.receipt(
            _active_store(), MUSIC_CALLER.get(), project_id, request_id, generate=music_generate, allow_recovery=True,
            params={"lyrics": lyrics, "instructions": instructions, "candidate_number": candidate_number,
                    "seed": seed, "max_duration_seconds": max_duration_seconds},
        ))
    if op_url:
        project = require_project_id(project_id)
        if not lyrics.strip() or not instructions.strip():
            raise ValueError("lyrics and instructions are required")
        if not 1 <= candidate_number <= 99:
            raise ValueError("candidate_number must be between 1 and 99")
        if not 0 <= seed <= 2_147_483_647:
            raise ValueError("seed must be between 0 and 2147483647")
        if not 1.0 <= max_duration_seconds <= 300.0:
            raise ValueError("max_duration_seconds must be between 1 and 300")
        prefer_bridge = os.environ.get("MUSIC3_CHENGDU_BRIDGE_ENABLED", "").strip().lower() == "true"
        nonce, recovering = song_requests.DISPATCH.get() or (uuid.uuid4().hex, False)
        key = handoff.scope(MUSIC_CALLER.get(), project, nonce)
        handoff.directory()
        sc = {}
        if not recovering:
            forwarded = _forward_music_operator(
                op_url,
                "music3.generate",
                "music-minimax-music3",
                {
                    "project_id": project,
                    "lyrics": lyrics,
                    "instructions": instructions,
                    "candidate_number": candidate_number,
                    "seed": seed,
                    "max_duration_seconds": max_duration_seconds,
                    **({"prefer_chengdu_bridge": True} if prefer_bridge else {}),
                },
                project_id=project,
                request_id=nonce,
                timeout_seconds=900,
            )
            if forwarded.is_error:
                return forwarded
            sc = dict(forwarded.structured_content or {})
            if sc.get("status") in {"queued", "running"}:
                return structured_result(sc)
            if sc.get("status") != "succeeded":
                raise ExecutionError("invalid generation receipt")
        raw_wav, receipt = handoff.read_output(key, None if recovering else sc)
        sc["task_id"] = receipt["task_id"]
        validate_pcm_wav(raw_wav)
        rec = _active_store().create_or_get_deterministic(
            artifact_id="art_" + key[:32],
            expected_sha256=receipt["audio_sha256"],
            project_id=project,
            operation="music.generate",
            filename=f"Demo_Candidate_{candidate_number}.wav",
            media_type="audio/wav",
            payload=raw_wav,
        )
        emitted = _emit_artifact_result(
            project,
            "music.generate",
            [rec],
            {
                "lyrics": lyrics,
                "instructions": instructions,
                "candidate_number": candidate_number,
                "seed": seed,
                "max_duration_seconds": max_duration_seconds,
            },
        )
        enriched = dict(emitted.structured_content or {})
        enriched["deprecated_alias"] = True
        enriched["canonical_tool"] = "music3.generate"
        enriched["operator_app_id"] = "music-minimax-music3"
        if sc.get("task_id"):
            enriched["operator_task_id"] = sc["task_id"]
        if sc.get("execution_route"):
            enriched["execution_route"] = sc["execution_route"]
        if sc.get("gpu_count") is not None:
            enriched["gpu_count"] = sc["gpu_count"]
        if "prefer_chengdu_bridge" in sc:
            enriched["prefer_chengdu_bridge"] = sc["prefer_chengdu_bridge"]
        return structured_result(enriched)
    records = executor.generate(
        project_id=project_id,
        lyrics=lyrics,
        instructions=instructions,
        candidate_number=candidate_number,
        seed=seed,
        max_duration_seconds=max_duration_seconds,
    )
    return _emit_artifact_result(
        project_id,
        "music.generate",
        records,
        {
            "lyrics": lyrics,
            "instructions": instructions,
            "candidate_number": candidate_number,
            "seed": seed,
            "max_duration_seconds": max_duration_seconds,
        },
    )


@mcp.tool(name="duet.plan")
def duet_plan(
    project_id: str,
    lines: list[DuetLine],
    bpm: float,
    style: str,
    candidate_number: int,
) -> types.CallToolResult:
    """Save an immutable lyric-by-lyric female, male, and shared vocal timeline."""
    records = executor.duet_plan(
        project_id=project_id,
        lines=lines,
        bpm=bpm,
        style=style,
        candidate_number=candidate_number,
    )
    return _emit_artifact_result(
        project_id,
        "duet.plan",
        records,
        {"bpm": bpm, "style": style, "candidate_number": candidate_number},
    )


@mcp.tool(name="duet.instrumental")
def duet_instrumental(
    project_id: str,
    plan_asset_id: str,
    seed: int = 7,
    resume_task_asset_id: str | None = None,
) -> types.CallToolResult:
    """Generate an instrumental on the approved duet timeline with ACE-Step base."""
    op_url = os.environ.get("ACESTEP_OPERATOR_MCP_URL", "").strip()
    if op_url:
        return _forward_music_operator(
            op_url,
            "acestep.generate",
            "music-ace-step",
            {
                "project_id": project_id,
                "mode": "duet_instrumental",
                "plan_asset_id": plan_asset_id,
                "instructions": "duet_instrumental",
                "seed": seed,
            },
            project_id=project_id,
        )
    records = executor.duet_instrumental(
        project_id=project_id,
        plan_asset_id=plan_asset_id,
        seed=seed,
        resume_task_asset_id=resume_task_asset_id,
    )
    return _emit_artifact_result(
        project_id,
        "duet.instrumental",
        records,
        {"plan_asset_id": plan_asset_id, "seed": seed},
    )


@mcp.tool(name="duet.vocal")
def duet_vocal(
    project_id: str,
    plan_asset_id: str,
    instrumental_asset_id: str,
    voice: str,
    seed: int = 7,
    resume_task_asset_id: str | None = None,
) -> types.CallToolResult:
    """Generate one independent female or male vocal layer over the duet instrumental."""
    op_url = os.environ.get("ACESTEP_OPERATOR_MCP_URL", "").strip()
    if op_url:
        return _forward_music_operator(
            op_url,
            "acestep.generate",
            "music-ace-step",
            {
                "project_id": project_id,
                "mode": "duet_vocal",
                "plan_asset_id": plan_asset_id,
                "audio_asset_id": instrumental_asset_id,
                "instructions": f"duet_vocal:{voice}",
                "seed": seed,
            },
            project_id=project_id,
        )
    records = executor.duet_vocal(
        project_id=project_id,
        plan_asset_id=plan_asset_id,
        instrumental_asset_id=instrumental_asset_id,
        voice=voice,
        seed=seed,
        resume_task_asset_id=resume_task_asset_id,
    )
    return _emit_artifact_result(
        project_id,
        "duet.vocal",
        records,
        {"plan_asset_id": plan_asset_id, "instrumental_asset_id": instrumental_asset_id, "voice": voice},
    )


@mcp.tool(name="duet.preview")
def duet_preview(
    project_id: str,
    plan_asset_id: str,
    instrumental_asset_id: str,
    female_asset_id: str,
    male_asset_id: str,
) -> types.CallToolResult:
    """Create a listening preview from the two distinct vocal tracks and instrumental."""
    records = executor.duet_preview(
        project_id=project_id,
        plan_asset_id=plan_asset_id,
        instrumental_asset_id=instrumental_asset_id,
        female_asset_id=female_asset_id,
        male_asset_id=male_asset_id,
    )
    return _emit_artifact_result(
        project_id,
        "duet.preview",
        records,
        {
            "plan_asset_id": plan_asset_id,
            "instrumental_asset_id": instrumental_asset_id,
            "female_asset_id": female_asset_id,
            "male_asset_id": male_asset_id,
        },
    )


@mcp.tool(name="music.redraw", description='ACE-Step edits an existing bounded region only; never use it to compose new verses or extend a song. Use music.conditioning_check first (caption 192 tokens, lyrics 1800), and set vocal_language explicitly (ja for Japanese). Crossfade_seconds governs the final local PCM splice; backend preservation_mode resolves its own latent blending. In-region harmony and rhythm are not guaranteed preserved.' + "\n\n" + MUSIC_REVIEW_RULES)
def music_redraw(
    project_id: str,
    audio_asset_id: str,
    start_seconds: float,
    end_seconds: float,
    instructions: str,
    revision_number: int,
    lyrics: str = "",
    seed: int = 7,
    crossfade_seconds: float = 1.0,
    preservation_mode: str = "balanced",
    edit_strength: float = 0.5,
    vocal_language: str = "unknown",
) -> types.CallToolResult:
    """Replace one bounded region through a configured conditioned-audio editor and return a full-song WAV."""
    op_url = os.environ.get("ACESTEP_OPERATOR_MCP_URL", "").strip()
    if op_url:
        return _forward_music_operator(
            op_url,
            "acestep.generate",
            "music-ace-step",
            {
                "project_id": project_id,
                "mode": "repaint",
                "audio_asset_id": audio_asset_id,
                "start_seconds": start_seconds,
                "end_seconds": end_seconds,
                "instructions": instructions,
                "lyrics": lyrics,
                "seed": seed,
                "crossfade_seconds": crossfade_seconds,
                "preservation_mode": preservation_mode,
                "edit_strength": edit_strength,
                "vocal_language": vocal_language,
            },
            project_id=project_id,
        )
    records = executor.redraw(
        project_id=project_id,
        audio_asset_id=audio_asset_id,
        start_seconds=start_seconds,
        end_seconds=end_seconds,
        instructions=instructions,
        lyrics=lyrics,
        revision_number=revision_number,
        seed=seed,
        crossfade_seconds=crossfade_seconds,
        preservation_mode=preservation_mode,
        edit_strength=edit_strength,
        vocal_language=vocal_language,
    )
    return _emit_artifact_result(
        project_id,
        "music.redraw",
        records,
        {
            "audio_asset_id": audio_asset_id,
            "start_seconds": start_seconds,
            "end_seconds": end_seconds,
            "instructions": instructions,
            "revision_number": revision_number,
        },
    )


@mcp.tool(name="music.transcribe_score", description="Extract an immutable raw lead-sheet score (score.raw.json) from a project audio artifact using SheetSage2 (CC-BY-NC-4.0). Always review and register via music.register_score before music.cover_from_score.")
def music_transcribe_score(
    project_id: str,
    request_id: str,
    audio_asset_id: str,
    vocal_asset_id: str | None = None,
) -> types.CallToolResult:
    """Transcribe a project audio artifact into an immutable score.raw.json lead sheet."""
    result = _score_cover.transcribe_score(
        executor,
        project_id=project_id,
        request_id=request_id,
        audio_asset_id=audio_asset_id,
        vocal_asset_id=vocal_asset_id,
    )
    return structured_result(result)


@mcp.tool(name="music.register_score", description="Validate and register an immutable reviewed lead-sheet score (score.reviewed.json) bound to its raw_score_asset_id and source_audio_asset_id.")
def music_register_score(
    project_id: str,
    request_id: str,
    raw_score_asset_id: str,
    reviewed_score_json: dict[str, object] | str,
) -> types.CallToolResult:
    """Register a human- or script-reviewed score.reviewed.json bound to raw_score_asset_id."""
    result = _score_cover.register_score(
        executor,
        project_id=project_id,
        request_id=request_id,
        raw_score_asset_id=raw_score_asset_id,
        reviewed_score_json=reviewed_score_json,
    )
    return structured_result(result)


@mcp.tool(name="music.cover_from_score", description="Generate a score-conditioned 48kHz/24-bit stereo cover rearrangement using YuE2-3B + YuE2-Vae (CC-BY-NC-4.0) from a reviewed score.reviewed.json artifact. Rejects raw scores." + "\n\n" + MUSIC_REVIEW_RULES)
def music_cover_from_score(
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
) -> types.CallToolResult:
    """Generate a score-conditioned cover candidate Demo_Cover_1.wav from score.reviewed.json."""
    op_url = os.environ.get("YUE2_OPERATOR_MCP_URL", "").strip()
    if op_url:
        return _forward_music_operator(
            op_url,
            "yue2.generate",
            "music-yue2",
            {
                "project_id": project_id,
                "score_asset_id": score_asset_id,
                "lyrics": lyrics,
                "instructions": instructions,
                "vocal_language": vocal_language,
                "cot": cot,
                "voice_prefix_asset_id": voice_prefix_asset_id,
                "max_duration_seconds": max_duration_seconds,
                "seed": seed,
            },
            project_id=project_id,
            request_id=request_id,
        )
    result = _score_cover.cover_from_score(
        executor,
        project_id=project_id,
        request_id=request_id,
        score_asset_id=score_asset_id,
        lyrics=lyrics,
        instructions=instructions,
        vocal_language=vocal_language,
        cot=cot,
        voice_prefix_asset_id=voice_prefix_asset_id,
        max_duration_seconds=max_duration_seconds,
        seed=seed,
    )
    if _delivery_caller() and result.get("candidate_asset"):
        candidate = result["candidate_asset"]
        record = _active_store().get(candidate["artifact_id"], project_id)
        if record.operation != "music.cover_from_score" or record.sha256 != candidate["sha256"]:
            raise ArtifactError("invalid cover output")
        delivered = _emit_artifact_result(project_id, record.operation, [record]).structured_content
        result = {**result, **delivered, "candidate_asset": next(iter(delivered["artifacts"]), None)}
    return structured_result(result)


@mcp.tool(name="stems.separate")
def stems_separate(project_id: str, audio_asset_id: str) -> types.CallToolResult:
    """Separate a persisted project audio artifact into instrumental and dry vocal artifacts."""
    op_url = os.environ.get("UVR5_OPERATOR_MCP_URL", "").strip()
    if op_url:
        return _forward_music_operator(
            op_url,
            "uvr5.separate",
            "music-uvr5",
            {"project_id": project_id, "audio_asset_id": audio_asset_id},
            project_id=project_id,
        )
    records = executor.separate_stems(project_id=project_id, audio_asset_id=audio_asset_id)
    return _emit_artifact_result(
        project_id,
        "stems.separate",
        records,
        {"audio_asset_id": audio_asset_id},
    )


@mcp.tool(name="voice.train")
def voice_train(
    project_id: str,
    audio_asset_id: str,
    model_id: str,
    epochs: int = 200,
    batch_size: int = 4,
) -> types.CallToolResult:
    """Train a new RVC model from an authorized recording artifact and persist its package outputs."""
    op_url = os.environ.get("RVC_OPERATOR_MCP_URL", "").strip()
    if op_url:
        return _forward_music_operator(
            op_url,
            "rvc.convert",
            "music-rvc",
            {
                "project_id": project_id,
                "action": "train",
                "audio_asset_id": audio_asset_id,
                "model_id": model_id,
                "epochs": epochs,
                "batch_size": batch_size,
            },
            project_id=project_id,
        )
    records = executor.train_voice(
        project_id=project_id,
        audio_asset_id=audio_asset_id,
        model_id=model_id,
        epochs=epochs,
        batch_size=batch_size,
    )
    return _emit_artifact_result(
        project_id,
        "voice.train",
        records,
        {"audio_asset_id": audio_asset_id, "model_id": model_id, "epochs": epochs},
    )


@mcp.tool(name="voice.prepare")
def voice_prepare(project_id: str, audio_asset_ids: list[str]) -> types.CallToolResult:
    """Prepare 1-20 authorized recordings as deterministic RVC training material for human review."""
    op_url = os.environ.get("RVC_OPERATOR_MCP_URL", "").strip()
    if op_url:
        return _forward_music_operator(
            op_url,
            "rvc.convert",
            "music-rvc",
            {"project_id": project_id, "action": "prepare", "audio_asset_ids": audio_asset_ids},
            project_id=project_id,
        )
    records = executor.prepare_voice(project_id=project_id, audio_asset_ids=audio_asset_ids)
    return _emit_artifact_result(
        project_id,
        "voice.prepare",
        records,
        {"audio_asset_ids": audio_asset_ids},
    )


@mcp.tool(name="voice.convert")
def voice_convert(
    project_id: str,
    audio_asset_id: str,
    model_id: str,
    pitch_shift: int = 0,
    f0_method: str = "rmvpe",
    index_rate: float = 0.66,
    filter_radius: int = 3,
    rms_mix_rate: float = 1.0,
    protect: float = 0.33,
) -> types.CallToolResult:
    """Convert a dry vocal artifact with an installed approved RVC model and explicit quality controls."""
    op_url = os.environ.get("RVC_OPERATOR_MCP_URL", "").strip()
    if op_url:
        return _forward_music_operator(
            op_url,
            "rvc.convert",
            "music-rvc",
            {
                "project_id": project_id,
                "action": "convert",
                "audio_asset_id": audio_asset_id,
                "model_id": model_id,
                "pitch_shift": pitch_shift,
                "f0_method": f0_method,
                "index_rate": index_rate,
                "filter_radius": filter_radius,
                "rms_mix_rate": rms_mix_rate,
                "protect": protect,
            },
            project_id=project_id,
        )
    records = executor.convert_voice(
        project_id=project_id,
        audio_asset_id=audio_asset_id,
        model_id=model_id,
        pitch_shift=pitch_shift,
        f0_method=f0_method,
        index_rate=index_rate,
        filter_radius=filter_radius,
        rms_mix_rate=rms_mix_rate,
        protect=protect,
    )
    return _emit_artifact_result(
        project_id,
        "voice.convert",
        records,
        {
            "audio_asset_id": audio_asset_id,
            "model_id": model_id,
            "pitch_shift": pitch_shift,
            "f0_method": f0_method,
            "index_rate": index_rate,
        },
    )


@mcp.tool(name="lyrics.align")
def lyrics_align(
    project_id: str,
    vocal_asset_id: str,
    lyrics: str,
    language: str = "zh",
) -> types.CallToolResult:
    """Force-align approved lyric lines to a persisted project vocal artifact."""
    records = executor.align_lyrics(
        project_id=project_id,
        vocal_asset_id=vocal_asset_id,
        lyrics=lyrics,
        language=language,
    )
    return _emit_artifact_result(
        project_id,
        "lyrics.align",
        records,
        {"vocal_asset_id": vocal_asset_id, "lyrics": lyrics, "language": language},
    )


@mcp.tool(name="mix.master", description='Mix and master approved project artifacts with aligned LRC text.' + "\n\n" + MUSIC_REVIEW_RULES)
def mix_master(
    project_id: str,
    instrumental_asset_id: str,
    vocal_asset_id: str,
    lyrics_lrc: str,
    bpm: float,
    backing_vocal_asset_id: str | None = None,
    backing_gain_db: float = -6.0,
    additional_vocal_asset_ids: list[str] | None = None,
    additional_vocal_gains_db: list[float] | None = None,
    vocal_mode: str = "solo",
) -> types.CallToolResult:
    """Mix and master approved project artifacts with aligned LRC text into final delivery artifacts."""
    records = master_once(
        executor, _active_tasks(), MUSIC_CALLER.get(),
        project_id=project_id,
        instrumental_asset_id=instrumental_asset_id,
        vocal_asset_id=vocal_asset_id,
        lyrics_lrc=lyrics_lrc,
        bpm=bpm,
        backing_vocal_asset_id=backing_vocal_asset_id,
        backing_gain_db=backing_gain_db,
        additional_vocal_asset_ids=additional_vocal_asset_ids,
        additional_vocal_gains_db=additional_vocal_gains_db,
        vocal_mode=vocal_mode,
    )
    return _emit_artifact_result(
        project_id,
        "mix.master",
        records,
        {
            "instrumental_asset_id": instrumental_asset_id,
            "vocal_asset_id": vocal_asset_id,
            "lyrics_lrc": lyrics_lrc,
            "bpm": bpm,
            "vocal_mode": vocal_mode,
        },
    )


def _resolve_rating_target(version_id: str, project_id: str | None = None) -> tuple[str, str | None]:
    """Resolve (project_id, task_id) for an artifact_id or task_id, or raise TaskNotFound."""
    vid = (version_id or "").strip()
    if not vid:
        raise TaskNotFound("NOT_FOUND: version_id is required")
    active_t = _active_tasks()
    active_s = _active_store()
    matched_task = active_t.find_by_artifact_or_task(vid)
    if matched_task is not None and not permitted(matched_task.get("project_id"), write=True):
        raise TaskNotFound("target unavailable")
    if matched_task is not None:
        if project_id and matched_task.get("project_id") != project_id:
            raise TaskNotFound(f"NOT_FOUND: {vid}")
        return str(matched_task["project_id"]), str(matched_task["task_id"])
    try:
        art = active_s.get(vid, project_id)
        if not permitted(art.project_id, write=True):
            raise TaskNotFound("target unavailable")
        matched_after = active_t.find_by_artifact_or_task(vid)
        return art.project_id, (str(matched_after["task_id"]) if matched_after else None)
    except (ValueError, ArtifactNotFound) as exc:
        raise TaskNotFound(f"NOT_FOUND: {vid}") from exc


@mcp.tool(name="music.rate_content")
def music_rate_content(
    version_id: str,
    rating: str,
    reason: str | None = None,
    reasons: list[str] | None = None,
    rubric_version: str = "rubric v1.0",
    evaluator_model: str | None = None,
    project_id: str | None = None,
) -> types.CallToolResult:
    """Record content rating (general or nsfw) for a music artifact or task version, including lyrics evaluation rationale. Add-only; cannot clear an existing nsfw rating."""
    fixed = version_id if version_id.startswith("vfa1_") else None
    if fixed:
        version_id = _native_track(project_id, fixed)
    resolved_project_id, resolved_task_id = _resolve_rating_target(version_id, project_id)
    ratings_store = _active_ratings()
    res = ratings_store.rate_content(
        version_id=version_id,
        project_id=resolved_project_id,
        rating=rating,
        reasons=reasons,
        reason=reason,
        rubric_version=rubric_version,
        evaluator_model=evaluator_model,
        rated_by="skill:k09",
        task_id=resolved_task_id,
    )
    if resolved_task_id:
        matched_task = _active_tasks().find_by_artifact_or_task(version_id)
        if matched_task:
            arts = matched_task.get("artifacts", [])
            if version_id == resolved_task_id:
                for art in arts:
                    aid = art.get("artifact_id")
                    if aid and aid != version_id:
                        ratings_store.rate_content(
                            version_id=aid,
                            project_id=resolved_project_id,
                            rating=rating,
                            reasons=reasons,
                            reason=reason,
                            rubric_version=rubric_version,
                            evaluator_model=evaluator_model,
                            rated_by="skill:k09",
                            task_id=resolved_task_id,
                        )
            elif len(arts) == 1 and arts[0].get("artifact_id") == version_id:
                ratings_store.rate_content(
                    version_id=resolved_task_id,
                    project_id=resolved_project_id,
                    rating=rating,
                    reasons=reasons,
                    reason=reason,
                    rubric_version=rubric_version,
                    evaluator_model=evaluator_model,
                    rated_by="skill:k09",
                    task_id=resolved_task_id,
                )
    if fixed:
        res = {**res, "version_id": fixed}
    return structured_result(res)


def _public_task_read(handler):
    # Keep the internal lookup contract. Only MCP clients need a structured
    # failure, identical for absent and inaccessible tasks.
    @wraps(handler)
    def read(*args, **kwargs):
        try:
            return handler(*args, **kwargs)
        except TaskNotFound:
            return structured_result({"error": {"code": "task_not_found"}}).model_copy(
                update={"is_error": True}
            )

    return read


def music_status(task_id: str | None = None, project_id: str | None = None,
                 request_id: str | None = None, creation_spec: bool = False) -> types.CallToolResult:
    """Read a task, look up one's song request in a project, or inspect the local creation contract."""
    if creation_spec and not (task_id or project_id or request_id):
        return structured_result(song_requests.capabilities(
            bool(os.getenv("MUSIC3_OPERATOR_MCP_URL", "").strip()) and handoff.ready()
        ))
    if creation_spec or (task_id and (project_id or request_id)):
        raise ValueError("choose one status locator")
    if not task_id:
        if not project_id or not request_id:
            raise ValueError("missing song locator")
        if not permitted(project_id):
            raise TaskNotFound("song unavailable")
        data = song_requests.receipt(_active_store(), MUSIC_CALLER.get(), project_id, request_id)
        if data.get("task_id"):
            item = _active_tasks().get_task(data["task_id"], include_nsfw=False)
            if item.get("project_id") != project_id or item.get("operation") != "music.generate":
                raise TaskNotFound("song unavailable")
            data["status"] = _delivery_task(item, recover=True)["status"]
        return structured_result(data)
    task = _active_tasks().get_task(task_id, include_nsfw=False)
    task = _delivery_task(task, recover=True)
    arts = task.get("artifacts", [])
    return structured_result(
        {
            "task_id": task["task_id"],
            "project_id": task.get("project_id"),
            "operation": task.get("operation"),
            "status": task.get("status", "completed"),
            "delivery_status": task.get("delivery_status"),
            "created_at": task.get("created_at"),
            "updated_at": task.get("updated_at"),
            "duration_seconds": task.get("duration_seconds"),
            "artifact_id": arts[0]["artifact_id"] if arts else None,
            "artifacts": arts,
        }
    )


def music_result(task_id: str) -> types.CallToolResult:
    """Retrieve generated music artifact IDs and LRC lyrics for a completed task (NSFW items are excluded)."""
    task = _active_tasks().get_task(task_id, include_nsfw=False)
    task = _delivery_task(task, recover=True, visible_output=True)
    arts = task.get("artifacts", [])
    return structured_result(
        {
            "task_id": task["task_id"],
            "project_id": task.get("project_id"),
            "operation": task.get("operation"),
            "status": task.get("status", "completed"),
            "delivery_status": task.get("delivery_status"),
            "duration_seconds": task.get("duration_seconds"),
            "lyrics_lrc": task.get("lyrics_lrc"),
            "artifact_id": arts[0]["artifact_id"] if arts else None,
            "artifacts": arts,
        }
    )


mcp.tool(name="music.status")(_public_task_read(music_status))
mcp.tool(name="music.result")(_public_task_read(music_result))


@mcp.tool(name="music.list")
def music_list(
    project_id: str | None = None,
    operation: str | None = None,
    status: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> types.CallToolResult:
    """List music tasks and artifacts with pagination (NSFW items are unconditionally excluded)."""
    records, total = _active_tasks().query_tasks(
        project_id=project_id,
        operation=operation,
        status=status,
        limit=limit,
        offset=offset,
        include_nsfw=False,
    )
    return structured_result(
        {
            "tasks": [_delivery_task(t) for t in records],
            "total": total,
            "limit": limit,
            "offset": offset,
        }
    )


def music_capabilities() -> types.CallToolResult:
    """Return Music MCP capabilities including content_rating support."""
    return structured_result(
        {
            "service_version": __version__,
            "content_rating": {
                "supported": True,
                "tool": "music.rate_content",
                "rubric_version": "rubric v1.0",
                "add_only": True,
            },
        }
    )


def _extract_tools_schema() -> list[dict[str, Any]]:
    raw_tools = getattr(getattr(mcp, "_tool_manager", None), "list_tools", lambda: [])()
    items: list[dict[str, Any]] = []
    for t in raw_tools:
        name = getattr(t, "name", "")
        desc = getattr(t, "description", "") or ""
        params = getattr(t, "parameters", None) or getattr(t, "input_schema", None) or {}
        if name and name != AUDIO_IMPORT:
            items.append({"name": PUBLIC.get(name, name), "description": public_description(desc), "inputSchema": params})
    return items


from .production import register as register_production

def _production_delivery(job):
    if not _delivery_caller():
        return None
    out = {k: job[k] for k in ("request_id", "project_id", "operation", "state", "task_id") if k in job}
    out["artifacts"] = []
    if job.get("task_id") and job["state"] in {"archiving", "completed"}:
        task = _active_tasks().get_task(job["task_id"], include_nsfw=False)
        if task["project_id"] != job["project_id"]:
            raise TaskNotFound(job["task_id"])
        result = _delivery_task(task, recover=True)
        out.update(state=result["delivery_status"], artifacts=result["artifacts"])
    elif job["state"] == "completed":
        out["state"] = "unavailable"
    return out


production_jobs = register_production(mcp, executor, _emit_artifact_result, _production_delivery)

@mcp.tool(name="music.budget")
def music_budget(tool: str, arguments: dict[str, Any]) -> types.CallToolResult:
    """Estimate a music operation without reading media, submitting jobs or loading models."""
    schemas = {item["name"]: item["inputSchema"] for item in TOOLS_SCHEMA}
    value = budget.estimate(PUBLIC.get(tool, tool), arguments, schemas, budget_permitted,
                            task_project=lambda task_id: _active_tasks().quote_project(task_id),
                            services=executor.service_urls)
    return structured_result(value).model_copy(update={"is_error": "error" in value})


TOOLS_SCHEMA = _extract_tools_schema()
mcp.public_validators = {
    item["name"]: Draft202012Validator(dict(item["inputSchema"], additionalProperties=False))
    for item in TOOLS_SCHEMA
}
MUSIC_TOOLS_SCHEMA = TOOLS_SCHEMA
registry = EtcdRegistry(domain="music", tools=TOOLS_SCHEMA, version=__version__)
dashboard = MusicDashboard(
    store=store,
    tasks=task_store,
    executor=executor,
    registry=registry,
    tools_schema=TOOLS_SCHEMA,
)


async def health(request: Request) -> JSONResponse:
    try:
        _active_store().ensure_ready()
    except ArtifactError:
        return JSONResponse({"status": "unavailable", "contract_version": "v1"}, status_code=503)
    return JSONResponse(
        {
            "status": "ok",
            "contract_version": "v1",
            "version": __version__,
            "execution": "direct",
        }
    )


async def artifact_content(request: Request) -> Response:
    try:
        artifact_id = request.path_params["artifact_id"]
        include_nsfw = include_nsfw_from_headers(request.headers)
        if not include_nsfw and _active_tasks().is_artifact_nsfw(artifact_id):
            return JSONResponse({"error": "artifact_not_found"}, status_code=404)
        record = _active_store().get(artifact_id)
        if record.media_type.startswith("audio/"):
            return JSONResponse({"error": "artifact_not_found"}, status_code=404)
        path = _active_store().content_path(record)
    except (ValueError, ArtifactNotFound):
        return JSONResponse({"error": "artifact_not_found"}, status_code=404)
    except ArtifactError:
        return JSONResponse({"error": "artifact_unavailable"}, status_code=503)
    return FileResponse(path, media_type=record.media_type, filename=record.filename)


async def internal_clear_rating(request: Request) -> JSONResponse:
    version_id = (request.path_params.get("version_id") or "").strip()
    try:
        body = await request.json() if await request.body() else {}
    except Exception:
        body = {}
    project_id = body.get("project_id") or request.headers.get("X-Project-Id") or None
    note = body.get("note") or body.get("reason")
    actor_id = (
        request.headers.get("X-User-Id", "").strip()
        or body.get("actor_user_id")
        or body.get("actor_id")
        or "human"
    )
    ratings_store = _active_ratings()
    try:
        resolved_project_id, resolved_task_id = _resolve_rating_target(version_id, project_id)
        rec = ratings_store.clear_rating(
            version_id=version_id,
            project_id=resolved_project_id,
            actor_user_id=actor_id,
            note=note,
            task_id=resolved_task_id,
        )
        matched_task = _active_tasks().find_by_artifact_or_task(version_id)
        if matched_task:
            arts = matched_task.get("artifacts", [])
            if version_id == matched_task.get("task_id"):
                for art in arts:
                    aid = art.get("artifact_id")
                    if aid and aid != version_id:
                        ratings_store.clear_rating(
                            version_id=aid,
                            project_id=resolved_project_id,
                            actor_user_id=actor_id,
                            note=note,
                            task_id=resolved_task_id,
                        )
            elif matched_task.get("task_id") and (
                len(arts) == 1 or ratings_store.get(matched_task["task_id"]).get("rating") != "unrated"
            ):
                ratings_store.clear_rating(
                    version_id=matched_task["task_id"],
                    project_id=resolved_project_id,
                    actor_user_id=actor_id,
                    note=note,
                    task_id=resolved_task_id,
                )
        return JSONResponse(rec)
    except TaskNotFound:
        return JSONResponse({"error": "not_found"}, status_code=404)
    except ContentRatingError as exc:
        return JSONResponse({"error": exc.error_code, "message": exc.message}, status_code=exc.status_code)


async def internal_mark_rating(request: Request) -> JSONResponse:
    version_id = (request.path_params.get("version_id") or "").strip()
    try:
        body = await request.json() if await request.body() else {}
    except Exception:
        body = {}
    project_id = body.get("project_id") or request.headers.get("X-Project-Id") or None
    reason = body.get("reason") or body.get("note")
    actor_id = (
        request.headers.get("X-User-Id", "").strip()
        or body.get("actor_user_id")
        or body.get("actor_id")
        or "human"
    )
    ratings_store = _active_ratings()
    try:
        resolved_project_id, resolved_task_id = _resolve_rating_target(version_id, project_id)
        rec = ratings_store.mark_rating(
            version_id=version_id,
            project_id=resolved_project_id,
            actor_user_id=actor_id,
            reason=reason,
            task_id=resolved_task_id,
        )
        matched_task = _active_tasks().find_by_artifact_or_task(version_id)
        if matched_task:
            arts = matched_task.get("artifacts", [])
            if version_id == matched_task.get("task_id"):
                for art in arts:
                    aid = art.get("artifact_id")
                    if aid and aid != version_id:
                        ratings_store.mark_rating(
                            version_id=aid,
                            project_id=resolved_project_id,
                            actor_user_id=actor_id,
                            reason=reason,
                            task_id=resolved_task_id,
                        )
            elif len(arts) == 1 and matched_task.get("task_id"):
                ratings_store.mark_rating(
                    version_id=matched_task["task_id"],
                    project_id=resolved_project_id,
                    actor_user_id=actor_id,
                    reason=reason,
                    task_id=resolved_task_id,
                )
        return JSONResponse(rec)
    except TaskNotFound:
        return JSONResponse({"error": "not_found"}, status_code=404)
    except ContentRatingError as exc:
        return JSONResponse({"error": exc.error_code, "message": exc.message}, status_code=exc.status_code)


class BearerAuthMiddleware(BaseHTTPMiddleware):
    PUBLIC_INTERNAL_PREFIXES = (
        "/dashboard",
        "/music/dashboard",
    )

    def __init__(self, app: Starlette, token: str | None = None) -> None:
        super().__init__(app)
        self.token = token

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        path = request.url.path
        effective_token = (
            self.token
            if self.token is not None
            else (os.environ.get("MUSIC_MCP_BEARER_TOKEN", "").strip() or None)
        )
        if path in ("/health", "/music/health") or path.startswith(self.PUBLIC_INTERNAL_PREFIXES):
            return await call_next(request)
        if effective_token is None:
            if os.getenv("MUSIC_PROJECT_URL") or os.getenv("MUSIC_PROJECT_TOKEN") or path.rstrip("/") in ("/mcp", "/music/mcp"):
                return JSONResponse({"code":"UNAUTHORIZED"}, status_code=401)
            return await call_next(request)
        authorization = request.headers.get("authorization", "")
        expected = f"Bearer {effective_token}"
        if not hmac.compare_digest(authorization, expected):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        if any(len(request.headers.getlist(key)) > 1 for key in ("x-user-id", "x-organization-id")):
            return JSONResponse({"code":"UNAUTHORIZED"}, status_code=401)
        tok = MUSIC_CALLER.set({
            "user_id": request.headers.get("x-user-id", "").strip(),
            "organization_id": request.headers.get("x-organization-id", "").strip(),
            "request_id": request.headers.get("x-request-id", "").strip(),
        })
        access = CURRENT.set(Access(
            request.headers.get("x-organization-id", "").strip(),
            request.headers.get("x-user-id", "").strip(),
        ))
        try:
            return await call_next(request)
        finally:
            CURRENT.reset(access)
            MUSIC_CALLER.reset(tok)


@contextlib.asynccontextmanager
async def lifespan(app: Starlette):
    _active_store().ensure_ready()
    _active_ratings().ensure_ready()
    _active_tasks().sync_from_artifacts()
    await registry.start()
    try:
        if getattr(mcp.session_manager, "_has_started", False):
            mcp.session_manager._has_started = False
        async with mcp.session_manager.run():
            yield
    finally:
        await registry.stop()


app = Starlette(
    routes=[
        Route("/health", health),
        Route("/music/health", health),
        Route("/artifacts/{artifact_id:str}/content", artifact_content),
        Route("/music/artifacts/{artifact_id:str}/content", artifact_content),
        Route("/internal/content-ratings/{version_id}/clear", internal_clear_rating, methods=["POST"]),
        Route("/music/internal/content-ratings/{version_id}/clear", internal_clear_rating, methods=["POST"]),
        Route("/internal/content-ratings/{version_id}/mark", internal_mark_rating, methods=["POST"]),
        Route("/music/internal/content-ratings/{version_id}/mark", internal_mark_rating, methods=["POST"]),
        *dashboard.routes(),
        Mount(
            "/",
            app=mcp.streamable_http_app(
                json_response=True,
                stateless_http=True,
                transport_security=transport_security_from_environment(),
            ),
        ),
    ],
    lifespan=lifespan,
)
app.state.store = store
app.state.artifacts = store
app.state.tasks = task_store
app.state.task_store = task_store
app.state.ratings = ratings
app.add_middleware(
    BearerAuthMiddleware,
    token=os.environ.get("MUSIC_MCP_BEARER_TOKEN", "").strip() or None,
)
