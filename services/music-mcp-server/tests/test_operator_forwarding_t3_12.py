"""T3.12 unit tests for Music MCP D4 controlled operator forwarding across all 5 operators."""
from __future__ import annotations

import hashlib
import time
import uuid
from verdantflare_music_mcp import handoff, song_requests
from verdantflare_music_mcp.artifacts import ArtifactError
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
import wave

from verdantflare_music_mcp.artifacts import ArtifactStore, reset_ready_cache
from verdantflare_music_mcp.content_rating import ContentRatingStore
import verdantflare_music_mcp.server as server_mod
from verdantflare_music_mcp.server import (
    MUSIC_CALLER,
    executor,
    music_cover_from_score,
    music_generate,
    music_list,
    music_rate_content,
    music_redraw,
    stems_separate,
    voice_convert,
)
from verdantflare_music_mcp.tasks import TaskStore


class _MockMusicOperatorHandler(BaseHTTPRequestHandler):
    calls: list[dict] = []
    stopped: bool = False
    wav_bytes: bytes | None = None

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return

    def do_POST(self) -> None:
        raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        payload = json.loads(raw.decode("utf-8"))
        type(self).calls.append({
            "headers": {k.lower(): v for k, v in self.headers.items()},
            "payload": payload,
        })
        if type(self).stopped:
            self.send_response(409)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({
                "jsonrpc": "2.0",
                "id": payload.get("id"),
                "error": {"code": -32002, "message": "APP_STOPPED"},
            }).encode("utf-8"))
            return
        tool_name = (payload.get("params") or {}).get("name", "")
        args = (payload.get("params") or {}).get("arguments") or {}
        result_doc: dict[str, object] = {
            "task_id": f"op-{tool_name}-1",
            "status": "succeeded" if type(self).wav_bytes else "queued",
            "prefer_chengdu_bridge": bool(args.get("prefer_chengdu_bridge")),
            "execution_route": "local_5090_2gpu",
            "gpu_count": 2,
        }
        if tool_name == "music3.generate" and type(self).wav_bytes:
            key = handoff.scope({"user_id": self.headers["X-User-Id"],
                                 "organization_id": self.headers["X-Organization-Id"]},
                                args["project_id"], args["request_id"])
            folder = handoff.directory() / key
            folder.mkdir()
            wav = type(self).wav_bytes
            result_doc.update(audio_sha256=hashlib.sha256(wav).hexdigest(), audio_bytes=len(wav))
            (folder / "audio.wav").write_bytes(wav)
            (folder / "receipt.json").write_text(json.dumps(dict(result_doc, scope=key)))
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({
            "jsonrpc": "2.0",
            "id": payload.get("id"),
            "result": result_doc,
        }).encode("utf-8"))


class TestMusicOperatorForwardingT312(unittest.TestCase):
    def setUp(self) -> None:
        _MockMusicOperatorHandler.calls = []
        _MockMusicOperatorHandler.stopped = False
        _MockMusicOperatorHandler.wav_bytes = None
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = patch.dict(os.environ, {"MUSIC3_HANDOFF_DIR": temp.name})
        env.start()
        self.addCleanup(env.stop)
        self.httpd = HTTPServer(("127.0.0.1", 0), _MockMusicOperatorHandler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.mcp_url = f"http://127.0.0.1:{self.port}/mcp"

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    def test_all_five_music_operators_forward_with_zero_local_lease_and_app_stopped(self) -> None:
        env = {
            "MUSIC3_OPERATOR_MCP_URL": self.mcp_url,
            "MUSIC3_CHENGDU_BRIDGE_ENABLED": "true",
            "ACESTEP_OPERATOR_MCP_URL": self.mcp_url,
            "UVR5_OPERATOR_MCP_URL": self.mcp_url,
            "RVC_OPERATOR_MCP_URL": self.mcp_url,
            "YUE2_OPERATOR_MCP_URL": self.mcp_url,
        }
        tok = MUSIC_CALLER.set({"user_id": "u-music-1", "organization_id": "org-music-1", "request_id": "req-m-1"})
        try:
            with (
                patch.dict(os.environ, env),
                patch.object(executor, "_hold_consumer_gpu", side_effect=AssertionError("must not hold local GPU lease")),
            ):
                r_m3 = music_generate(
                    project_id="prj-m1",
                    lyrics="[Verse]\n你好世界",
                    instructions="120 BPM pop",
                    candidate_number=1,
                )
                self.assertFalse(r_m3.is_error)
                self.assertEqual(r_m3.structured_content["canonical_tool"], "music3.generate")
                self.assertTrue(r_m3.structured_content["deprecated_alias"])
                self.assertTrue(r_m3.structured_content["prefer_chengdu_bridge"])

                r_ace = music_redraw(
                    project_id="prj-m1",
                    audio_asset_id="art-1",
                    start_seconds=5.0,
                    end_seconds=15.0,
                    instructions="acoustic guitar",
                    revision_number=1,
                )
                self.assertEqual(r_ace.structured_content["canonical_tool"], "acestep.generate")

                r_uvr = stems_separate(project_id="prj-m1", audio_asset_id="art-1")
                self.assertEqual(r_uvr.structured_content["canonical_tool"], "uvr5.separate")

                r_rvc = voice_convert(project_id="prj-m1", audio_asset_id="art-vocal", model_id="mengsk-v2")
                self.assertEqual(r_rvc.structured_content["canonical_tool"], "rvc.convert")

                r_yue = music_cover_from_score(
                    project_id="prj-m1",
                    request_id="req-yue-1",
                    score_asset_id="art-score",
                    lyrics="[Verse]\n夜空中",
                    instructions="orchestral ballad",
                )
                self.assertEqual(r_yue.structured_content["canonical_tool"], "yue2.generate")

                self.assertEqual(len(_MockMusicOperatorHandler.calls), 5)
                self.assertEqual(_MockMusicOperatorHandler.calls[0]["headers"]["x-user-id"], "u-music-1")
                self.assertEqual(_MockMusicOperatorHandler.calls[0]["headers"]["x-organization-id"], "org-music-1")

                # APP_STOPPED propagation
                _MockMusicOperatorHandler.stopped = True
                r_stop = stems_separate(project_id="prj-m1", audio_asset_id="art-1")
                self.assertTrue(r_stop.is_error)
                self.assertEqual(r_stop.structured_content["error_code"], "APP_STOPPED")
                self.assertTrue(r_stop.structured_content["deprecated_alias"])
        finally:
            MUSIC_CALLER.reset(tok)

    def test_music3_operator_private_wav_persists_artifact_and_task_record(self) -> None:
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(48000)
            wf.writeframes(b"\x10\x00\x10\x00" * 4800)
        _MockMusicOperatorHandler.wav_bytes = buf.getvalue()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            reset_ready_cache(root)
            temp_store = ArtifactStore(root)
            temp_ratings = ContentRatingStore(root / "tasks.db", domain="music")
            temp_tasks = TaskStore(temp_store, ratings=temp_ratings)
            tok = MUSIC_CALLER.set({"user_id": "u-mengsk", "organization_id": "org-vf", "request_id": "req-wav-1"})
            try:
                with (
                    patch.dict(os.environ, {"MUSIC3_OPERATOR_MCP_URL": self.mcp_url}),
                    patch.object(server_mod, "artifacts", temp_store),
                    patch.object(server_mod, "tasks", temp_tasks),
                    patch.object(server_mod, "ratings", temp_ratings),
                    patch.object(executor, "_hold_consumer_gpu", side_effect=AssertionError("must not hold local GPU lease")),
                ):
                    res = music_generate(
                        project_id="prj-mv-1",
                        lyrics="[Instrumental]",
                        instructions="172 BPM atmospheric liquid drum and bass piano",
                        candidate_number=1,
                        seed=172,
                        max_duration_seconds=65.0,
                    )
                    self.assertFalse(res.is_error)
                    sc = res.structured_content
                    self.assertEqual(sc["canonical_tool"], "music3.generate")
                    self.assertEqual(sc["operator_app_id"], "music-minimax-music3")
                    self.assertEqual(sc["operator_task_id"], "op-music3.generate-1")
                    self.assertNotIn("base64", json.dumps(_MockMusicOperatorHandler.calls))
                    self.assertEqual(len(sc["artifacts"]), 1)
                    art_id = sc["artifacts"][0]["artifact_id"]
                    self.assertEqual(sc["artifacts"][0]["filename"], "Demo_Candidate_1.wav")
                    _, stored_bytes = temp_store.read(art_id, "prj-mv-1")
                    self.assertEqual(stored_bytes, _MockMusicOperatorHandler.wav_bytes)

                    args = _MockMusicOperatorHandler.calls[0]["payload"]["params"]["arguments"]
                    key = handoff.scope(MUSIC_CALLER.get(), "prj-mv-1", args["request_id"])
                    with self.assertRaises(ArtifactError):
                        handoff.read_output(key, {"task_id": "different"})
                    with self.assertRaises(ArtifactError):
                        handoff.read_output(handoff.scope(MUSIC_CALLER.get(), "other", args["request_id"]))
                    (handoff.directory() / key / "audio.wav").write_bytes(b"corrupt")
                    with self.assertRaises(ArtifactError):
                        handoff.read_output(key)

                    listed = music_list(project_id="prj-mv-1")
                    self.assertEqual(listed.structured_content["total"], 1)

                    rated = music_rate_content(
                        project_id="prj-mv-1",
                        version_id=art_id,
                        rating="general",
                        reason="instrumental dreamcore piano dnb",
                    )
                    self.assertFalse(rated.is_error)
                    self.assertEqual(rated.structured_content["rating"], "general")
            finally:
                MUSIC_CALLER.reset(tok)

    def test_lost_reply_recovers_without_second_call(self):
        audio = io.BytesIO()
        with wave.open(audio, "wb") as stream:
            stream.setparams((1, 2, 48000, 0, "NONE", ""))
            stream.writeframes(bytes(9600))
        _MockMusicOperatorHandler.wav_bytes = audio.getvalue()
        owner = {"user_id": "user", "organization_id": "org"}
        token = MUSIC_CALLER.set(owner)
        self.addCleanup(MUSIC_CALLER.reset, token)
        request = str(uuid.uuid4())
        params = dict(project_id="personal", lyrics="[Instrumental]", instructions="test",
                      request_id=request, candidate_number=1, seed=3, max_duration_seconds=30)
        with tempfile.TemporaryDirectory() as tmp:
            store = ArtifactStore(Path(tmp))
            ratings = ContentRatingStore(Path(tmp) / "tasks.db", domain="music")
            with (
                patch.dict(os.environ, {"MUSIC3_OPERATOR_MCP_URL": self.mcp_url}),
                patch.object(server_mod, "artifacts", store),
                patch.object(server_mod, "tasks", TaskStore(store, ratings=ratings)),
            ):
                with patch.object(handoff, "read_output", side_effect=TimeoutError):
                    self.assertEqual(music_generate(**params).structured_content["status"], "running")
                    deadline = time.monotonic() + 4
                    while time.monotonic() < deadline:
                        state = song_requests.receipt(store, owner, "personal", request)["status"]
                        if state != "running":
                            break
                        time.sleep(.02)
                    self.assertEqual(state, "unknown")
                recovered = music_generate(**params).structured_content
                self.assertEqual(recovered["status"], "completed")
                self.assertEqual(recovered, music_generate(**params).structured_content)
                self.assertEqual(len(_MockMusicOperatorHandler.calls), 1)
