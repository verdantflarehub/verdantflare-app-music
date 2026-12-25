import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcp import types
from mcp.server.transport_security import TransportSecurityMiddleware
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.routing import Route
from starlette.testclient import TestClient

from verdantflare_music_mcp.artifacts import ArtifactStore
from verdantflare_music_mcp.results import artifact_result
from verdantflare_music_mcp import server
from verdantflare_music_mcp.server import (
    BearerAuthMiddleware,
    artifact_content,
    mcp,
    transport_security_from_environment,
)


class ServerTest(unittest.TestCase):
    def test_transport_security_defaults_to_loopback(self) -> None:
        with mock.patch.dict("os.environ", {}, clear=True):
            settings = transport_security_from_environment()

        self.assertTrue(settings.enable_dns_rebinding_protection)
        self.assertEqual(settings.allowed_hosts, ["127.0.0.1:*", "localhost:*", "[::1]:*"])
        self.assertEqual(
            settings.allowed_origins,
            ["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"],
        )

    def test_transport_security_uses_explicit_public_allowlist(self) -> None:
        with mock.patch.dict(
            "os.environ",
            {
                "MUSIC_MCP_ALLOWED_HOSTS": "mcp.example.com, 127.0.0.1:*",
                "MUSIC_MCP_ALLOWED_ORIGINS": "https://mcp.example.com",
            },
            clear=True,
        ):
            settings = transport_security_from_environment()

        self.assertEqual(settings.allowed_hosts, ["mcp.example.com", "127.0.0.1:*"])
        self.assertEqual(settings.allowed_origins, ["https://mcp.example.com"])

        middleware = TransportSecurityMiddleware(settings)

        async def validate(host: str):
            request = Request(
                {
                    "type": "http",
                    "method": "POST",
                    "path": "/mcp",
                    "headers": [
                        (b"host", host.encode()),
                        (b"content-type", b"application/json"),
                    ],
                }
            )
            return await middleware.validate_request(request, is_post=True)

        self.assertIsNone(asyncio.run(validate("mcp.example.com")))
        self.assertEqual(asyncio.run(validate("untrusted.example.com")).status_code, 421)

    def test_tools_expose_executable_contract(self) -> None:
        tools = asyncio.run(mcp.list_tools())
        self.assertEqual(
            {tool.name for tool in tools},
            {
                "music.budget",
                "music.audio.bind",
                "music.production_capabilities",
                "music.production_status",
                "music.production_cancel",
                "music.voice.tune",
                "music.voice.process",
                "music.instrument_render",
                "music.mix.render",
                "music.workflow.preflight",
                "music.generate",
                "music.duet.plan",
                "music.duet.instrumental",
                "music.duet.vocal",
                "music.duet.preview",
                "music.redraw",
                "music.conditioning_check",
                "music.extend_resume",
                "music.transcribe_score",
                "music.register_score",
                "music.cover_from_score",
                "music.stems.separate",
                "music.voice.prepare",
                "music.voice.train",
                "music.voice.convert",
                "music.lyrics.align",
                "music.mix.master",
                "music.rate_content",
                "music.status",
                "music.result",
                "music.list",
            },
        )
        properties = {tool.name: set(tool.input_schema["properties"]) for tool in tools}
        self.assertEqual(
            properties,
            {
                "music.budget": {"tool", "arguments"},
                "music.audio.bind": {"project_id", "filename", "expected_sha256", "source", "artifact_id"},
                "music.production_capabilities": set(),
                "music.production_status": {"project_id", "request_id"},
                "music.production_cancel": {"project_id", "request_id"},
                "music.voice.tune": {"project_id", "request_id", "audio_asset_id", "config"},
                "music.voice.process": {"project_id", "request_id", "audio_asset_id", "carrier_asset_id", "config"},
                "music.instrument_render": {"project_id", "request_id", "config"},
                "music.mix.render": {"project_id", "request_id", "audio_asset_ids", "config"},
                "music.workflow.preflight": {
                    "workflow",
                    "voice_source",
                    "voice_model_id",
                    "require_local_redraw",
                    "require_score_cover",
                },
                "music.generate": {
                    "request_id",
                    "project_id",
                    "lyrics",
                    "instructions",
                    "candidate_number",
                    "seed",
                    "max_duration_seconds",
                },
                "music.duet.plan": {"project_id", "lines", "bpm", "style", "candidate_number"},
                "music.duet.instrumental": {"project_id", "plan_asset_id", "seed", "resume_task_asset_id"},
                "music.duet.vocal": {
                    "project_id", "plan_asset_id", "instrumental_asset_id", "voice", "seed", "resume_task_asset_id"
                },
                "music.duet.preview": {
                    "project_id", "plan_asset_id", "instrumental_asset_id",
                    "female_asset_id", "male_asset_id",
                },
                "music.extend_resume": {"project_id", "request_id"},
                "music.conditioning_check": {"instructions", "lyrics", "vocal_language"},
                "music.redraw": {
                    "project_id",
                    "audio_asset_id",
                    "start_seconds",
                    "end_seconds",
                    "instructions",
                    "revision_number",
                    "lyrics",
                    "seed",
                    "crossfade_seconds",
                    "preservation_mode",
                    "edit_strength",
                    "vocal_language",
                },
                "music.transcribe_score": {
                    "project_id",
                    "request_id",
                    "audio_asset_id",
                    "vocal_asset_id",
                },
                "music.register_score": {
                    "project_id",
                    "request_id",
                    "raw_score_asset_id",
                    "reviewed_score_json",
                },
                "music.cover_from_score": {
                    "project_id",
                    "request_id",
                    "score_asset_id",
                    "lyrics",
                    "instructions",
                    "vocal_language",
                    "cot",
                    "voice_prefix_asset_id",
                    "max_duration_seconds",
                    "seed",
                },
                "music.stems.separate": {"project_id", "audio_asset_id"},
                "music.voice.prepare": {"project_id", "audio_asset_ids"},
                "music.voice.train": {"project_id", "audio_asset_id", "model_id", "epochs", "batch_size"},
                "music.voice.convert": {
                    "project_id",
                    "audio_asset_id",
                    "model_id",
                    "pitch_shift",
                    "f0_method",
                    "index_rate",
                    "filter_radius",
                    "rms_mix_rate",
                    "protect",
                },
                "music.lyrics.align": {"project_id", "vocal_asset_id", "lyrics", "language"},
                "music.mix.master": {
                    "project_id",
                    "instrumental_asset_id",
                    "vocal_asset_id",
                    "lyrics_lrc",
                    "bpm",
                    "backing_vocal_asset_id",
                    "backing_gain_db",
                    "additional_vocal_asset_ids",
                    "additional_vocal_gains_db",
                    "vocal_mode",
                },
                "music.rate_content": {
                    "version_id",
                    "rating",
                    "reason",
                    "reasons",
                    "rubric_version",
                    "evaluator_model",
                    "project_id",
                },
                "music.status": {"task_id", "project_id", "request_id", "creation_spec"},
                "music.result": {"task_id"},
                "music.list": {"project_id", "operation", "status", "limit", "offset"},
            },
        )

    def test_result_contains_artifacts_without_internal_service_urls(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = ArtifactStore(Path(directory), "https://music.example")
            record = store.create(
                project_id="mengsk-error",
                operation="music.generate",
                filename="candidate.wav",
                media_type="audio/wav",
                payload=b"audio",
            )
            result = artifact_result(store, "mengsk-error", "music.generate", [record])
            self.assertIsInstance(result.content[1], types.ResourceLink)
            serialized = json.dumps(result.structured_content)
            self.assertNotIn("music-minimax-music3", serialized)
            self.assertIn(record.artifact_id, serialized)

    def test_tool_call_returns_persisted_resource_links(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = ArtifactStore(Path(directory), "https://music.example")
            record = store.create(
                project_id="mengsk-error",
                operation="music.generate",
                filename="Demo_Candidate_1.wav",
                media_type="audio/wav",
                payload=b"audio",
            )
            with (
                mock.patch.object(server, "store", store),
                mock.patch.object(server.executor, "generate", return_value=[record]),
            ):
                result = asyncio.run(
                    mcp.call_tool(
                        "music.generate",
                        {
                            "project_id": "mengsk-error",
                            "lyrics": "lyrics",
                            "instructions": "instructions",
                            "candidate_number": 1,
                            "seed": 7,
                            "max_duration_seconds": 90,
                        },
                    )
                )
            self.assertEqual(result.structured_content["artifacts"][0]["artifact_id"], record.artifact_id)
            self.assertTrue(any(isinstance(item, types.ResourceLink) for item in result.content))

    def test_conditioning_tool_returns_budget_feedback_not_opaque_error(self) -> None:
        result = asyncio.run(mcp.call_tool("music.conditioning_check", {
            "instructions": "rhythm " * 300, "lyrics": "[Verse]\nあとひと駅", "vocal_language": "ja",
        }))
        self.assertFalse(result.structured_content["valid"])
        self.assertEqual(result.structured_content["code"], "conditioning_budget_exceeded")
        self.assertGreater(result.structured_content["caption_tokens"], 192)
        self.assertIn('"caption_tokens"', result.content[0].text)

    def test_bearer_auth_and_artifact_download(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = ArtifactStore(Path(directory))
            record = store.create(
                project_id="mengsk-error",
                operation="music.generate",
                filename="candidate.wav",
                media_type="audio/wav",
                payload=b"audio",
            )
            test_app = Starlette(routes=[Route("/artifacts/{artifact_id:str}/content", artifact_content)])
            test_app.add_middleware(BearerAuthMiddleware, token="secret-token")
            with mock.patch.object(server, "store", store), TestClient(test_app) as client:
                path = f"/artifacts/{record.artifact_id}/content"
                self.assertEqual(client.get(path).status_code, 401)
                auth = {"Authorization": "Bearer secret-token"}
                self.assertEqual(client.get(path, headers=auth).status_code, 404)
                with mock.patch.object(server.Access, "_verify", return_value=True):
                    response = client.get(path, headers={**auth, "X-User-Id": "alice", "X-Organization-Id": "org"})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.content, b"audio")
                self.assertEqual(response.headers["content-type"], "audio/wav")

            # Verify /health and /music/health probes remain unauthenticated while /api/* and /internal/dashboard* require Bearer auth
            probe_app = Starlette(
                routes=[
                    Route("/health", server.health),
                    Route("/music/health", server.health),
                    *server.dashboard.routes(),
                ]
            )
            probe_app.add_middleware(BearerAuthMiddleware, token="secret-token")
            with mock.patch.object(server, "store", store), TestClient(probe_app) as probe_client:
                self.assertEqual(probe_client.get("/health").status_code, 200)
                self.assertEqual(probe_client.get("/music/health").status_code, 200)
                self.assertEqual(probe_client.get("/api/tasks").status_code, 401)
                self.assertEqual(probe_client.get("/internal/dashboard-declaration").status_code, 401)


if __name__ == "__main__":
    unittest.main()
