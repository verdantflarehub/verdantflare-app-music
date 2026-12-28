"""Read-only music estimates. No executor, device or artifact access."""
from datetime import datetime, timezone
import json
import math
import os

import httpx
from jsonschema import Draft202012Validator

from .access import CURRENT, standalone
from .artifacts import require_project_id
from .duet import DuetLine, build_duet_plan
from .track_bindings import check_media_arguments


LIMITS = frozenset(("budget_limit", "budget_unit", "price_ceiling", "budget_per_call",
                    "total_budget", "points", "platform_points",
                    "budget", "quote_id", "approval", "approved", "approval_id", "budget_approved"))
READS = {"music.workflow.preflight", "music.status", "music.result", "music.list",
         "music.production_capabilities", "music.production_status", "music.conditioning_check"}
FREE = READS | {"music.production_cancel", "music.rate_content", "music.register_score",
                "music.audio.bind", "music.extend_resume", "music.duet.plan"}
SOURCES = {
    "music.generate": "music3", "music.redraw": "ace-step",
    "music.transcribe_score": "sheetsage2", "music.stems.separate": "uvr5",
    "music.voice.train": "rvc", "music.voice.convert": "rvc", "music.voice.prepare": "rvc",
    "music.lyrics.align": "lyrics-aligner", "music.mix.master": "audio-mixer",
    "music.duet.preview": "music-mcp", "music.duet.instrumental": "ace-step",
    "music.duet.vocal": "ace-step", "music.cover_from_score": "yue2",
    "music.voice.tune": "audio-mixer", "music.voice.process": "audio-mixer",
    "music.instrument_render": "audio-mixer", "music.mix.render": "audio-mixer",
}


# The operator takes precedence over the worker configured on the executor.
# Transcription calls Yue2 directly even when covers use its MCP operator.
_ROUTES = {
    "music3": ("MUSIC3", "music-minimax-music3", "music3", 8000),
    "ace-step": ("ACESTEP", "music-ace-step", "music_editor", 8001),
    "yue2": ("YUE2", "music-yue2", "yue2", 8000),
    "sheetsage2": (None, "music-yue2", "yue2", 8000),
    "uvr5": ("UVR5", "music-uvr5", "uvr5", 8000),
    "rvc": ("RVC", "music-rvc", "rvc", 8000),
    "lyrics-aligner": (None, "music-lyrics-aligner", "lyrics_aligner", 8000),
    "audio-mixer": (None, "music-audio-mixer", "mixer", 8000),
}


def _health_object(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("ambiguous operator health")
    return fields


def internal_execution(tool, services):
    if tool == "music.duet.preview":
        return True  # In-process PCM preview, without a provider call.
    source = SOURCES.get(tool)
    if source not in _ROUTES:
        return False
    key, app, attr, port = _ROUTES[source]
    operator = key and os.environ.get(key + "_OPERATOR_MCP_URL", "").strip()
    if operator:
        if operator not in (f"http://{app}-control:8080/mcp",
                             f"http://{app}-control.verdantflare-app.svc.cluster.local:8080/mcp"):
            return False
        if source != "music3":
            return True
        # A configured fallback may route a local lease failure to the bridge.
        try:
            response = httpx.get(operator.removesuffix("/mcp") + "/healthz", timeout=2,
                                 trust_env=False, follow_redirects=False)
            if response.status_code != 200:
                return False
            health = response.json(object_pairs_hook=_health_object)
        except (httpx.HTTPError, ValueError, RecursionError):
            return False
        return (isinstance(health, dict) and health.get("status") == "ok"
                and health.get("appId") == app and health.get("localOnly") is True)
    origin = getattr(services, attr, None)
    return isinstance(origin, str) and origin in (f"http://{app}:{port}", f"http://{app}.verdantflare-app.svc.cluster.local:{port}")


def removed_field(args):
    if not args:
        return None
    for key in args:
        if key in LIMITS:
            return key
    config = args.get("config")
    if isinstance(config, dict):
        for key in config:
            if key in LIMITS:
                return "config." + key
    return None


def unsupported(field):
    return {"error": {"code": "unsupported_parameter", "field": field,
                      "message": "Update the client and use music.budget."}}


def invalid(field):
    return {"error": {"code": "invalid_argument", "field": "arguments." + field}}


def estimate(tool, args, schemas, permitted, *, task_project, services=None):
    if tool == "music.budget" or tool not in schemas:
        return {"error": {"code": "tool_not_found"}}
    field = removed_field(args)
    if field:
        return unsupported(field)
    schema = schemas[tool]
    required = list(schema.get("required", []))
    if tool not in {"music.production_status", "music.production_cancel", "music.extend_resume"}:
        required = [key for key in required if key != "request_id"]
    for key in required:
        if key not in args:
            return invalid(key)
    problem = next(Draft202012Validator(dict(schema, required=required, additionalProperties=False)).iter_errors(args), None)
    if problem:
        return invalid(str(next(iter(problem.path), "parameters")))
    if CURRENT.get() is not None or not standalone():
        try:
            check_media_arguments(tool, args)
        except ValueError:
            return invalid("parameters")
    project_id = args.get("project_id")
    task_id = args.get("task_id")
    if tool == "music.status":
        from .song_requests import valid_request_id
        request = args.get("request_id")
        if args.get("creation_spec"):
            if any(x is not None for x in (task_id, project_id, request)):
                return invalid("creation_spec")
        elif task_id is not None:
            if project_id is not None or request is not None:
                return invalid("task_id")
        elif not project_id:
            return invalid("project_id" if request is not None else "task_id")
        elif not valid_request_id(request):
            return invalid("request_id")
    task_lookup = tool in {"music.status", "music.result"} and task_id is not None
    if task_lookup:
        from .tasks import TASK_ID_PATTERN
        if not TASK_ID_PATTERN.fullmatch(task_id.strip()):
            return invalid("task_id")
        project_id = task_project(task_id.strip())
        if not project_id:
            return {"error": {"code": "project_access_denied"}}
    if project_id is not None:
        try:
            project = require_project_id(project_id)
        except ValueError:
            return invalid("project_id")
        from .executor import ExecutionError
        try:
            allowed = permitted(project, write=tool not in READS)
        except ExecutionError as exc:
            if str(exc) == "Project rejected request (HTTP 409)":
                return {"error": {"code": "project_not_ready"}}
            return {"error": {"code": "project_unavailable"}}
        if not allowed:
            return {"error": {"code": "project_access_denied"}}
    for key, value in args.items():
        if isinstance(value, float) and not math.isfinite(value):
            return invalid(key)
        if key in required and isinstance(value, str) and not value.strip():
            return invalid(key)
    basis = {"count": 1}
    for key, low, high in (("seed", 0, 2147483647), ("candidate_number", 1, 99),
                           ("revision_number", 1, 99), ("epochs", 10, 1000),
                           ("batch_size", 1, 16), ("edit_strength", 0, 1)):
        if key in args and not low <= args[key] <= high:
            return invalid(key)
    if tool == "music.workflow.preflight":
        from .executor import workflow_spec
        try:
            workflow_spec(args["workflow"], args.get("voice_source"), args.get("voice_model_id"))
        except ValueError:
            return invalid("workflow")
        basis["workflow"] = args["workflow"]
    if tool == "music.duet.plan":
        try:
            plan = build_duet_plan([DuetLine.model_validate(x) for x in args["lines"]],
                                   bpm=args["bpm"], style=args["style"], candidate_number=args["candidate_number"])
        except ValueError:
            return invalid("lines")
        basis.update(duration_seconds=plan["duration_seconds"], segment_count=len(args["lines"]))
    if tool in {"music.generate", "music.cover_from_score"}:
        duration = args.get("max_duration_seconds", schema["properties"]["max_duration_seconds"]["default"])
        if duration <= 0 or (tool == "music.generate" and not 1 <= duration <= 300):
            return invalid("max_duration_seconds")
        basis.update(max_duration_seconds=duration, version_count=1)
    if tool == "music.redraw":
        start, end = args["start_seconds"], args["end_seconds"]
        if not 0 <= start < end or end - start > 60:
            return invalid("end_seconds")
        fade = args.get("crossfade_seconds", 1)
        if not 0.05 <= fade <= 3 or 2 * fade > end - start:
            return invalid("crossfade_seconds")
        if args.get("preservation_mode", "balanced") not in {"conservative", "balanced", "aggressive"}:
            return invalid("preservation_mode")
        basis.update(duration_seconds=end - start, segment_count=1, version_count=1)
    if tool in {"music.voice.train", "music.voice.convert", "music.voice.prepare"}:
        basis["action"] = tool.rsplit(".", 1)[1]
    if tool in {"music.voice.train", "music.voice.convert"}:
        from .executor import require_model_id
        try:
            require_model_id(args["model_id"])
        except ValueError:
            return invalid("model_id")
    if tool == "music.voice.train":
        basis.update(epochs=args.get("epochs", 200), batch_size=args.get("batch_size", 4))
    if tool == "music.voice.convert":
        for key, low, high in (("pitch_shift", -24, 24), ("index_rate", 0, 1), ("filter_radius", 0, 7),
                               ("rms_mix_rate", 0, 1), ("protect", 0, 0.5)):
            if key in args and not low <= args[key] <= high:
                return invalid(key)
        if args.get("f0_method", "rmvpe") not in {"rmvpe", "harvest", "pm", "crepe"}:
            return invalid("f0_method")
    if tool == "music.voice.prepare":
        ids = args["audio_asset_ids"]
        if len(ids) > 20 or len(set(ids)) != len(ids):
            return invalid("audio_asset_ids")
    if tool == "music.mix.render" and len(args["audio_asset_ids"]) > 16:
        return invalid("audio_asset_ids")
    if "config" in args:
        try:
            if len(json.dumps(args["config"], allow_nan=False)) > 512000:
                return invalid("config")
        except (TypeError, ValueError, RecursionError):
            return invalid("config")
    if tool in {"music.voice.train", "music.voice.convert", "music.stems.separate", "music.duet.vocal",
                "music.voice.tune", "music.voice.process", "music.instrument_render"}:
        basis["input_count"] = sum(bool(args.get(key)) for key in
                                   ("audio_asset_id", "instrumental_asset_id", "carrier_asset_id"))
    if tool == "music.duet.preview":
        if args["female_asset_id"] == args["instrumental_asset_id"]:
            return invalid("female_asset_id")
        if args["male_asset_id"] in {args["instrumental_asset_id"], args["female_asset_id"]}:
            return invalid("male_asset_id")
        basis["input_count"] = 3
    if tool == "music.duet.vocal" and args["voice"] not in ("female", "male"):
        return invalid("voice")
    if "audio_asset_ids" in args:
        if not args["audio_asset_ids"] or not all(x.strip() for x in args["audio_asset_ids"]):
            return invalid("audio_asset_ids")
        basis["input_count"] = len(args["audio_asset_ids"])
    free = tool in FREE or internal_execution(tool, services)
    return dict(tool=tool, estimated_at=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                basis=basis, status="free" if free else "unknown", points=None,
                items=[] if free else [dict(source=SOURCES.get(tool), unit=None, amount=None)],
                reason=None if free else "metering_unavailable")
