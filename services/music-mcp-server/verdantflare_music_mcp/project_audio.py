"""Controlled same-project audio import from Studio Project revisions and Speech tasks."""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
import re
import ssl
from typing import Any
from urllib.parse import urlencode, urlsplit
import uuid
import wave

import httpx

from .artifacts import (
    ArtifactError,
    ArtifactNotFound,
    ArtifactRecord,
    ArtifactStore,
    require_filename,
    require_project_id,
)
from .executor import (
    ExecutionError,
    open_pcm_wav,
    require_audio_filename,
    require_sha256,
)

MAX_PROJECT_AUDIO_BYTES = 300 * 1024 * 1024
MAX_AUDIO_DURATION_SECONDS = 300.0
MIN_SAMPLE_RATE_HZ = 16000
MAX_SAMPLE_RATE_HZ = 192000
ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


def _require_id(value: Any, field: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a non-empty string")
    cleaned = value.strip()
    if not cleaned or not ID_PATTERN.fullmatch(cleaned):
        raise ValueError(f"{field} is invalid")
    return cleaned


def _require_token(env_key: str, service_label: str) -> str:
    raw = os.environ.get(env_key, "")
    if not raw.strip():
        raise ExecutionError(f"{service_label} peer source is not configured")
    if len(raw) < 32 or any(ch.isspace() for ch in raw):
        raise ExecutionError(f"{service_label} peer credential is invalid")
    return raw


def _require_base_url(env_key: str, service_label: str, *, allow_http: bool = False) -> str:
    raw = os.environ.get(env_key, "").strip()
    if not raw:
        raise ExecutionError(f"{service_label} peer source is not configured")
    parsed = urlsplit(raw)
    allowed_schemes = {"http", "https"} if allow_http else {"https"}
    if (
        parsed.scheme not in allowed_schemes
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
        or any(ch.isspace() for ch in raw)
    ):
        raise ExecutionError(f"{service_label} peer URL is invalid")
    return raw.rstrip("/")


def _normalize_caller(caller: dict[str, str] | None) -> dict[str, str]:
    if not isinstance(caller, dict):
        raise ExecutionError("missing verified Studio caller identity")
    org_id = (caller.get("organization_id") or "").strip()
    user_id = (caller.get("user_id") or "").strip()
    if not org_id or not user_id:
        raise ExecutionError("missing verified Studio caller identity")
    raw_req_id = (caller.get("request_id") or "").strip()
    try:
        req_id = str(uuid.UUID(raw_req_id))
    except Exception:
        req_id = str(uuid.uuid4())
    return {
        "organization_id": org_id,
        "user_id": user_id,
        "request_id": req_id,
    }


def validate_content_ref(content_ref: Any) -> dict[str, str]:
    if not isinstance(content_ref, dict):
        raise ValueError("content_ref must be an object")
    expected_keys = {"store_id", "artifact_id", "version_id"}
    if set(content_ref.keys()) != expected_keys:
        raise ValueError("content_ref must contain exactly store_id, artifact_id, and version_id")
    return {
        "store_id": _require_id(content_ref.get("store_id"), "content_ref.store_id"),
        "artifact_id": _require_id(content_ref.get("artifact_id"), "content_ref.artifact_id"),
        "version_id": _require_id(content_ref.get("version_id"), "content_ref.version_id"),
    }


def validate_source_spec(source: Any) -> dict[str, str]:
    if not isinstance(source, dict):
        raise ValueError("source must be an object")
    kind = source.get("kind")
    if kind == "project_file":
        if set(source) == {"kind", "revision_id"}:
            return {"kind": "project_file", "revision_id": _require_id(source["revision_id"], "source.revision_id")}
        if set(source.keys()) != {"kind", "revision_id", "file_id"}:
            raise ValueError("project_file source requires exactly kind, revision_id, and file_id")
        return {
            "kind": "project_file",
            "revision_id": _require_id(source.get("revision_id"), "source.revision_id"),
            "file_id": _require_id(source.get("file_id"), "source.file_id"),
        }
    if kind == "speech_output":
        if set(source.keys()) != {"kind", "task_id", "output_name"}:
            raise ValueError("speech_output source requires exactly kind, task_id, and output_name")
        output_name = require_filename(str(source.get("output_name") or ""))
        if not output_name.lower().endswith(".wav"):
            raise ValueError("speech_output output_name must be a .wav file")
        return {
            "kind": "speech_output",
            "task_id": _require_id(source.get("task_id"), "source.task_id"),
            "output_name": output_name,
        }
    raise ValueError("source.kind must be 'project_file' or 'speech_output'")


def validate_import_pcm_wav(payload: bytes) -> None:
    if not payload:
        raise ExecutionError("imported audio payload is empty")
    try:
        with open_pcm_wav(payload) as wav_file:
            params = wav_file.getparams()
            if params.comptype != "NONE":
                raise ExecutionError("imported audio must be uncompressed PCM WAV")
            if params.sampwidth not in {2, 3}:
                raise ExecutionError("imported audio must be 16-bit or 24-bit PCM WAV")
            if params.nchannels not in {1, 2}:
                raise ExecutionError("imported audio must be mono or stereo PCM WAV")
            if params.framerate < MIN_SAMPLE_RATE_HZ or params.framerate > MAX_SAMPLE_RATE_HZ:
                raise ExecutionError("imported audio sample rate must be between 16000 and 192000 Hz")
            if params.nframes <= 0:
                raise ExecutionError("imported audio has zero PCM frames")
            duration = params.nframes / float(params.framerate)
            if duration > MAX_AUDIO_DURATION_SECONDS:
                raise ExecutionError("imported audio exceeds 300 seconds")
            expected_pcm_bytes = params.nframes * params.nchannels * params.sampwidth
            frames = wav_file.readframes(params.nframes)
            if len(frames) != expected_pcm_bytes:
                raise ExecutionError("imported WAV frame data is truncated")
    except ExecutionError:
        raise
    except (EOFError, wave.Error) as exc:
        raise ExecutionError("imported audio is not a valid PCM WAV") from exc


def deterministic_project_audio_id(
    organization_id: str,
    project_id: str,
    content_ref: dict[str, str],
) -> str:
    canonical_key = (
        f"vf-music-project-audio-v1:{organization_id}:{project_id}:"
        f"{content_ref['store_id']}:{content_ref['artifact_id']}:{content_ref['version_id']}"
    )
    return "art_" + hashlib.sha256(canonical_key.encode("utf-8")).hexdigest()[:32]


def _unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


class _PeerHTTPClient:
    def __init__(
        self,
        base_url: str,
        bearer_token: str,
        *,
        ca_file: str | None = None,
        transport: httpx.BaseTransport | None = None,
        service_label: str,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.bearer_token = bearer_token
        self.service_label = service_label
        verify: ssl.SSLContext | bool = True
        if self.base_url.startswith("https://"):
            ctx = ssl.create_default_context()
            if ca_file:
                if not os.path.isfile(ca_file):
                    raise ExecutionError(f"{service_label} peer CA file is unavailable")
                ctx.load_verify_locations(cafile=ca_file)
            verify = ctx
        self._client = httpx.Client(
            verify=verify,
            trust_env=False,
            follow_redirects=False,
            timeout=30.0,
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def request_bytes(
        self,
        caller: dict[str, str],
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        project_id: str | None = None,
        max_bytes: int = 4 * 1024 * 1024,
    ) -> bytes:
        headers = {
            "Authorization": f"Bearer {self.bearer_token}",
            "X-Organization-Id": caller["organization_id"],
            "X-User-Id": caller["user_id"],
            "X-Request-Id": caller["request_id"],
        }
        budget_access = path == "/internal/v1/project/budget_access"
        if budget_access:
            headers["Accept-Encoding"] = "identity"
            max_bytes = min(max_bytes, 16 * 1024)
        if project_id:
            headers["X-Project-Id"] = project_id
        content: bytes | None = None
        if json_body is not None:
            headers["Content-Type"] = "application/json"
            content = json.dumps(json_body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        try:
            with self._client.stream(
                method,
                self.base_url + path,
                headers=headers,
                content=content,
            ) as resp:
                if resp.status_code in {401, 403}:
                    raise ExecutionError(f"{self.service_label} permission denied")
                if resp.status_code == 404:
                    raise ExecutionError(f"{self.service_label} target not found")
                if resp.status_code in {400, 409, 413, 415, 422}:
                    raise ExecutionError(f"{self.service_label} rejected request (HTTP {resp.status_code})")
                if resp.status_code < 200 or resp.status_code >= 300:
                    raise ExecutionError(f"{self.service_label} unavailable (HTTP {resp.status_code})")
                if budget_access and (resp.status_code != 200 or "Content-Encoding" in resp.headers
                                      or resp.headers.get("Content-Type") != "application/json"
                                      or resp.headers.get("X-Request-Id") != caller["request_id"]):
                    raise ExecutionError("Project returned invalid budget response")
                buf = bytearray()
                for chunk in resp.iter_bytes():
                    if not chunk:
                        continue
                    buf.extend(chunk)
                    if len(buf) > max_bytes:
                        raise ExecutionError(f"{self.service_label} response exceeded size limit")
                return bytes(buf)
        except httpx.HTTPError as exc:
            raise ExecutionError(f"{self.service_label} transport failed") from exc

    def request_json(
        self,
        caller: dict[str, str],
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        project_id: str | None = None,
    ) -> dict[str, Any]:
        raw = self.request_bytes(
            caller,
            method,
            path,
            json_body=json_body,
            project_id=project_id,
            max_bytes=4 * 1024 * 1024,
        )
        try:
            hook = _unique_fields if path == "/internal/v1/project/budget_access" else None
            parsed = json.loads(raw.decode("utf-8"), object_pairs_hook=hook)
        except Exception as exc:
            raise ExecutionError(f"{self.service_label} returned invalid JSON") from exc
        if not isinstance(parsed, dict):
            raise ExecutionError(f"{self.service_label} returned unexpected JSON shape")
        return parsed


class ProjectAudioImporter:
    """Fetches and verifies pinned project/Speech WAVs before atomic registration."""

    def __init__(
        self,
        *,
        project_client: _PeerHTTPClient | None = None,
        artifact_client: _PeerHTTPClient | None = None,
        speech_client: _PeerHTTPClient | None = None,
    ) -> None:
        self._project_client = project_client
        self._artifact_client = artifact_client
        self._speech_client = speech_client

    def _get_ca_file(self) -> str | None:
        ca = os.environ.get("MUSIC_PLATFORM_CA_FILE", "").strip()
        return ca or None

    def _project(self) -> tuple[_PeerHTTPClient, bool]:
        if self._project_client is not None:
            return self._project_client, False
        url = _require_base_url("MUSIC_PROJECT_URL", "Project")
        tok = _require_token("MUSIC_PROJECT_TOKEN", "Project")
        return _PeerHTTPClient(url, tok, ca_file=self._get_ca_file(), service_label="Project"), True

    def _artifact(self) -> tuple[_PeerHTTPClient, bool]:
        if self._artifact_client is not None:
            return self._artifact_client, False
        url = _require_base_url("MUSIC_ARTIFACT_URL", "Artifact")
        tok = _require_token("MUSIC_ARTIFACT_TOKEN", "Artifact")
        return _PeerHTTPClient(url, tok, ca_file=self._get_ca_file(), service_label="Artifact"), True

    @contextmanager
    def delivery_client(self):
        url = _require_base_url("MUSIC_ARTIFACT_URL", "Artifact")
        token = _require_token("MUSIC_ARTIFACT_TOKEN", "Artifact")
        with httpx.Client(base_url=url, headers={"Authorization": "Bearer " + token},
                          verify=ssl.create_default_context(cafile=self._get_ca_file()),
                          trust_env=False, follow_redirects=False, timeout=60) as client:
            yield client

    def _speech(self) -> tuple[_PeerHTTPClient, bool]:
        if self._speech_client is not None:
            return self._speech_client, False
        url = _require_base_url("MUSIC_SPEECH_URL", "Speech", allow_http=True)
        tok = _require_token("MUSIC_SPEECH_TOKEN", "Speech")
        ca = self._get_ca_file() if url.startswith("https://") else None
        return _PeerHTTPClient(url, tok, ca_file=ca, service_label="Speech"), True

    def import_audio(
        self,
        store: ArtifactStore,
        *,
        caller: dict[str, str] | None,
        project_id: str,
        filename: str,
        expected_sha256: str,
        source: Any,
        content_ref: Any = None,
        artifact_id: str | None = None,
    ) -> tuple[ArtifactRecord, dict[str, Any], dict[str, str]]:
        project = require_project_id(project_id)
        safe_filename, media_type = require_audio_filename(filename)
        if media_type != "audio/wav":
            raise ValueError("project audio import requires a .wav filename")
        digest = require_sha256(expected_sha256)
        if (content_ref is None) == (artifact_id is None):
            raise ValueError("supply exactly one fixed audio reference")
        legacy = validate_content_ref(content_ref) if content_ref is not None else None
        if artifact_id is not None and (not isinstance(artifact_id, str) or not re.fullmatch(
                r"vfa1_[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", artifact_id)):
            raise ValueError("invalid fixed artifact_id")

        def authorized_ref(entry, message):
            # Resolve only from the authorized revision or successful Speech output.
            if entry is None:
                raise ExecutionError(message)
            try:
                candidate = validate_content_ref(entry.get("content_ref"))
            except ValueError as exc:
                raise ExecutionError(message) from exc
            if (legacy is not None and entry["content_ref"] != legacy
                    or artifact_id is not None and "vfa1_" + candidate["version_id"] != artifact_id):
                raise ExecutionError(message)
            return candidate

        src = validate_source_spec(source)
        verified_caller = _normalize_caller(caller)

        def cached_audio(ref):
            native = deterministic_project_audio_id(verified_caller["organization_id"], project, ref)
            try:
                record, data = store.read(native, project)
            except ArtifactNotFound:
                return None
            if record.sha256 != digest or record.media_type != media_type:
                raise ArtifactError("cached audio mismatch")
            return data

        proj_cli, close_proj = self._project()
        art_cli, close_art = self._artifact()
        speech_cli: _PeerHTTPClient | None = None
        close_speech = False
        if src["kind"] == "speech_output":
            speech_cli, close_speech = self._speech()

        try:
            # 1. Always enforce caller write access on target project first.
            write_open = proj_cli.request_json(
                verified_caller,
                "POST",
                "/internal/v1/project/open",
                json_body={"project_id": project, "require_write": True},
            )
            if write_open.get("project_id") != project or write_open.get("can_write") is not True:
                raise ExecutionError("Project permission denied")

            source_receipt: dict[str, Any]
            if src["kind"] == "project_file":
                rev_id = src["revision_id"]
                file_id = src.get("file_id")
                rev_open = proj_cli.request_json(
                    verified_caller,
                    "POST",
                    "/internal/v1/project/open",
                    json_body={"project_id": project, "revision_id": rev_id},
                )
                manifest = rev_open.get("manifest") if isinstance(rev_open.get("manifest"), dict) else {}
                files = manifest.get("files") if isinstance(manifest.get("files"), list) else rev_open.get("files")
                if not isinstance(files, list):
                    raise ExecutionError("Project revision manifest files missing")
                if rev_open.get("project_id") != project or rev_open.get("revision_id") != rev_id:
                    raise ExecutionError("Project revision mismatch")
                matches = [entry for entry in files if isinstance(entry, dict) and (
                    entry.get("file_id") == file_id if file_id else
                    isinstance(entry.get("content_ref"), dict) and artifact_id is not None and
                    entry["content_ref"].get("version_id") == artifact_id[5:]
                )]
                if len(matches) != 1:
                    raise ExecutionError("Project audio source missing or ambiguous")
                matched_file = matches[0]
                ref = authorized_ref(matched_file, "Project revision does not contain matching file_id and content_ref")
                query = urlencode({
                    "store_id": ref["store_id"],
                    "artifact_id": ref["artifact_id"],
                    "project_id": project,
                    "project_revision_id": rev_id,
                })
                payload = self._fetch_verified_artifact(
                    art_cli,
                    verified_caller,
                    version_id=ref["version_id"],
                    query=query,
                    expected_ref=ref,
                    expected_sha256=digest,
                    project_header=None, cached=cached_audio(ref),
                )
                source_receipt = {
                    "kind": "project_file",
                    "revision_id": rev_id,
                    "file_id": file_id,
                }
                if not file_id:
                    source_receipt.pop("file_id")
            else:
                assert speech_cli is not None
                task_id = src["task_id"]
                output_name = src["output_name"]
                detail = speech_cli.request_json(
                    verified_caller,
                    "GET",
                    f"/api/tasks/{task_id}",
                    project_id=project,
                )
                task_obj = detail.get("task") if isinstance(detail.get("task"), dict) else detail
                if task_obj.get("task_id") != task_id:
                    raise ExecutionError("Speech task identifier mismatch")
                if task_obj.get("project_id") != project:
                    raise ExecutionError("Speech task belongs to a different project")
                if task_obj.get("status") != "succeeded":
                    raise ExecutionError("Speech task is not in succeeded state")
                outputs = task_obj.get("outputs") if isinstance(task_obj.get("outputs"), list) else []
                matches = [item for item in outputs if isinstance(item, dict) and item.get("name") == output_name]
                if len(matches) != 1 or task_obj.get("review") == "rejected":
                    raise ExecutionError("Speech output unavailable")
                matched_out = matches[0]
                if "artifact_id" in matched_out:
                    if (not artifact_id or matched_out["artifact_id"] != artifact_id
                            or matched_out.get("sha256") != digest or matched_out.get("mime") != "audio/wav"):
                        raise ExecutionError("Speech output mismatch")
                    resolved = art_cli.request_json(
                        verified_caller, "POST", "/v2/artifacts/media/resolve", project_id=project,
                        json_body={"project_id": project, "artifact_id": artifact_id},
                    )
                    origin = resolved.get("source") or {}
                    if (resolved.get("version_id") != artifact_id[5:] or resolved.get("sha256") != digest
                            or resolved.get("organization_id") != verified_caller["organization_id"]
                            or resolved.get("mime") != "audio/wav" or resolved.get("size") != matched_out.get("size")
                            or origin.get("project_id") != project or origin.get("task_id") != task_id
                            or origin.get("kind") != "task_output" or origin.get("service_id") != "speech"):
                        raise ExecutionError("Speech version provenance mismatch")
                    ref = validate_content_ref({k: resolved.get(k) for k in ("store_id", "artifact_id", "version_id")})
                else:
                    ref = authorized_ref(matched_out, "Speech task output does not match output_name and content_ref")
                if isinstance(matched_out.get("sha256"), str) and matched_out["sha256"].lower() != digest:
                    raise ExecutionError("Speech task output SHA-256 does not match expected_sha256")
                query = urlencode({
                    "store_id": ref["store_id"],
                    "artifact_id": ref["artifact_id"],
                })
                if "artifact_id" in matched_out:
                    payload = cached_audio(ref) or art_cli.request_bytes(
                        verified_caller, "GET", f"/v2/artifacts/media/{artifact_id}/content",
                        project_id=project, max_bytes=MAX_PROJECT_AUDIO_BYTES,
                    )
                    if len(payload) != resolved["size"] or hashlib.sha256(payload).hexdigest() != digest:
                        raise ArtifactError("Speech content mismatch")
                else:
                    payload = self._fetch_verified_artifact(
                        art_cli, verified_caller, version_id=ref["version_id"], query=query,
                        expected_ref=ref, expected_sha256=digest, project_header=project,
                    )
                cand_state = task_obj.get("candidate_state")
                if cand_state is None:
                    cand_state = detail.get("candidate_state")
                listen_rev = task_obj.get("listening_review")
                if listen_rev is None:
                    listen_rev = detail.get("listening_review")
                source_receipt = {
                    "kind": "speech_output",
                    "task_id": task_id,
                    "output_name": output_name,
                    "speech_review_at_import": {
                        "candidate_state": cand_state if isinstance(cand_state, str) else None,
                        "listening_review": listen_rev if isinstance(listen_rev, str) else None,
                    },
                }

            # 2. Validate uncompressed 16/24-bit PCM WAV and Mixer bounds before writing to store.
            validate_import_pcm_wav(payload)

            # 3. Deterministic idempotent / concurrent registration in ArtifactStore.
            target_id = deterministic_project_audio_id(
                verified_caller["organization_id"],
                project,
                ref,
            )
            record = store.create_or_get_deterministic(
                artifact_id=target_id,
                project_id=project,
                operation="asset.import",
                filename=safe_filename,
                media_type=media_type,
                payload=payload,
                expected_sha256=digest,
            )
            return record, source_receipt, ref
        finally:
            if close_proj:
                proj_cli.close()
            if close_art:
                art_cli.close()
            if close_speech and speech_cli is not None:
                speech_cli.close()

    def restore_output(self, store, caller, project, fixed, task, native, digest, filename):
        """Restore an evicted server cache entry without creating another version."""
        peer, close = self._artifact()
        actor = _normalize_caller(caller)
        try:
            meta = peer.request_json(actor, "POST", "/v2/artifacts/media/resolve", project_id=project,
                                     json_body={"project_id": project, "artifact_id": fixed})
            if (meta.get("organization_id") != actor["organization_id"] or meta.get("created_by") != actor["user_id"]
                    or meta.get("sha256") != digest or meta.get("mime") not in {"audio/wav", "audio/mpeg"}
                    or meta.get("version_id") != fixed[5:] or type(meta.get("size")) is not int
                    or not 0 < meta["size"] <= 1 << 30
                    or meta.get("source") != {"kind": "task_output", "service_id": "music",
                                               "project_id": project, "run_id": task["task_id"]}):
                raise ArtifactError("music source mismatch")
            data = peer.request_bytes(actor, "GET", f"/v2/artifacts/media/{fixed}/content",
                                      project_id=project, max_bytes=meta["size"])
            if len(data) != meta["size"] or hashlib.sha256(data).hexdigest() != digest:
                raise ArtifactError("music output mismatch")
            return store.create_or_get_deterministic(
                artifact_id=native, project_id=project, operation=task["operation"], filename=filename,
                media_type=meta["mime"], payload=data, expected_sha256=digest,
            )
        finally:
            if close:
                peer.close()

    @staticmethod
    def _fetch_verified_artifact(
        art_cli: _PeerHTTPClient,
        caller: dict[str, str],
        *,
        version_id: str,
        query: str,
        expected_ref: dict[str, str],
        expected_sha256: str,
        project_header: str | None,
        cached: bytes | None = None,
    ) -> bytes:
        base_path = f"/v2/artifacts/{version_id}"
        meta = art_cli.request_json(
            caller,
            "GET",
            f"{base_path}?{query}",
            project_id=project_header,
        )
        for key, expected_val in expected_ref.items():
            if meta.get(key) != expected_val:
                raise ExecutionError("Artifact metadata does not match content_ref")
        size = meta.get("size")
        if not isinstance(size, int) or size <= 0 or size > MAX_PROJECT_AUDIO_BYTES:
            raise ExecutionError("Artifact size is invalid or exceeds 300 MiB")
        meta_sha = str(meta.get("sha256") or "").lower()
        if meta_sha != expected_sha256:
            raise ArtifactError("artifact SHA-256 does not match expected_sha256")
        payload = cached or art_cli.request_bytes(
            caller,
            "GET",
            f"{base_path}/content?{query}",
            project_id=project_header,
            max_bytes=MAX_PROJECT_AUDIO_BYTES,
        )
        if len(payload) != size:
            raise ExecutionError("Artifact content size mismatch")
        if hashlib.sha256(payload).hexdigest() != expected_sha256:
            raise ArtifactError("artifact SHA-256 does not match expected_sha256")
        return payload
