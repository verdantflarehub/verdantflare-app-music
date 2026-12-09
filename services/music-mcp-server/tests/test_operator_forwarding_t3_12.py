"""T3.12 unit tests for Music MCP D4 controlled operator forwarding across all 5 operators."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
import threading
import unittest
from unittest.mock import patch

from verdantflare_music_mcp.server import (
    MUSIC_CALLER,
    executor,
    music_cover_from_score,
    music_generate,
    music_redraw,
    stems_separate,
    voice_convert,
)


class _MockMusicOperatorHandler(BaseHTTPRequestHandler):
    calls: list[dict] = []
    stopped: bool = False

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
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({
            "jsonrpc": "2.0",
            "id": payload.get("id"),
            "result": {
                "task_id": f"op-{tool_name}-1",
                "status": "queued",
                "prefer_chengdu_bridge": bool(args.get("prefer_chengdu_bridge")),
            },
        }).encode("utf-8"))


class TestMusicOperatorForwardingT312(unittest.TestCase):
    def setUp(self) -> None:
        _MockMusicOperatorHandler.calls = []
        _MockMusicOperatorHandler.stopped = False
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
