import asyncio
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import uuid
import wave
import zipfile

import httpx
from mcp.server.mcpserver.exceptions import ToolError

from verdantflare_music_mcp import server
from verdantflare_music_mcp.artifacts import ArtifactStore
from verdantflare_music_mcp.executor import MusicExecutor, ServiceURLs
from verdantflare_music_mcp.production import register
from verdantflare_music_mcp.tool_names import MusicServer


def packed(**files):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("manifest.json", "{}")
        for name, payload in files.items():
            archive.writestr(name, payload)
    return stream.getvalue()


class MusicVoiceNamesTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = ArtifactStore(Path(directory.name))
        tasks = server.TaskStore(self.store)
        self.calls = []
        client = httpx.Client(transport=httpx.MockTransport(self.handle))
        self.addCleanup(client.close)
        self.engine = MusicExecutor(self.store, ServiceURLs(*(["http://fixture"] * 5)), client)
        self.enterContext(patch.dict("os.environ", {"RVC_OPERATOR_MCP_URL": ""}))
        self.enterContext(patch.multiple(server, executor=self.engine, store=self.store,
                                        tasks=tasks, ratings=tasks.ratings))
        stream = io.BytesIO()
        with wave.open(stream, "wb") as audio:
            audio.setparams((1, 2, 40000, 0, "NONE", ""))
            audio.writeframes(bytes(8000))
        self.wav = stream.getvalue()
        self.source = self.store.create(project_id="song", operation="test", filename="source.wav",
                                        media_type="audio/wav", payload=self.wav).artifact_id

    def handle(self, request):
        path = request.url.path
        if request.method == "GET":
            if path == "/health":
                return httpx.Response(200, json={"status": "ok"})
            if path == "/v1/voice-models":
                return httpx.Response(200, json={"data": [{"id": "approved", "has_index": True}]})
            raise AssertionError(path)
        self.calls.append(path)
        if path == "/v1/voice-datasets/prepare":
            report = dict(schema_version=1, automatic_status="passed", review_required=True, sources=[{}])
            return httpx.Response(200, content=packed(**{
                "prepared-01.wav": self.wav, "voice-training.wav": self.wav,
                "voice-segments.zip": packed(**{"01-001.wav": self.wav}),
                "voice-preparation-report.json": json.dumps(report),
            }))
        if path == "/v1/voice-models/train":
            self.assertIn(b"new-model", request.content)
            return httpx.Response(200, content=packed(**{
                "new-model.pth": b"fixture", "new-model.index": b"index", "new-model_validation.wav": self.wav,
            }))
        if path == "/v1/audio/voice-conversions":
            if b"approved" not in request.content:
                return httpx.Response(403)
            return httpx.Response(200, content=self.wav)
        raise AssertionError(path)

    def call(self, name, **args):
        return asyncio.run(server.mcp.call_tool(name, args)).structured_content

    def test_preflight_does_not_submit(self):
        with patch.object(server, "_emit_artifact_result") as emit:
            for name in ("music.workflow.preflight", "workflow.preflight"):
                args = dict(workflow="full_song", voice_source="approved_model")
                self.assertEqual(self.call(name, voice_model_id="approved", **args)["status"], "ready")
                self.assertNotEqual(self.call(name, voice_model_id="missing", **args)["status"], "ready")
            emit.assert_not_called()
        self.assertFalse(self.calls)

    def test_prepare_and_train_use_different_actions(self):
        for prefix in ("music.", ""):
            self.calls.clear()
            with self.assertRaises(ToolError):
                self.call(prefix + "voice.prepare", project_id="song", audio_asset_ids=[self.source] * 2)
            prepared = self.call(prefix + "voice.prepare", project_id="song", audio_asset_ids=[self.source])
            self.assertEqual(self.calls, ["/v1/voice-datasets/prepare"])
            files = {a["filename"]: a["artifact_id"] for a in prepared["artifacts"]}
            report = self.store.read(files["voice-preparation-report.json"], "song")[1]
            self.assertTrue(json.loads(report)["review_required"])
            args = dict(audio_asset_id=files["voice-training.wav"], model_id="new-model")
            with self.assertRaises(ToolError):
                self.call(prefix + "voice.train", project_id="other", **args)
            trained = self.call(prefix + "voice.train", project_id="song", **args)
            self.assertEqual(trained["operation"], "voice.train")
            self.assertEqual(len(trained["artifacts"]), 3)
            self.assertEqual(self.calls[1:], ["/v1/voice-models/train"])

    def test_convert_respects_model_denial_and_project_boundary(self):
        for name in ("voice.convert", "music.voice.convert"):
            self.calls.clear()
            with self.assertRaises(ToolError):
                self.call(name, project_id="other", audio_asset_id=self.source, model_id="approved")
            self.assertFalse(self.calls)
            with self.assertRaises(ToolError):
                self.call(name, project_id="song", audio_asset_id=self.source, model_id="denied")
            self.assertEqual(len(self.calls), 1)
            result = self.call(name, project_id="song", audio_asset_id=self.source, model_id="approved")
            self.assertEqual(self.store.read(result["artifacts"][0]["artifact_id"], "song")[1], self.wav)

    def test_process_and_tune_preserve_request_and_order(self):
        mcp = MusicServer("Music")
        jobs = register(mcp, self.engine, lambda *args: None)
        self.addCleanup(jobs.pool.shutdown)
        carrier = self.store.create(project_id="song", operation="test", filename="carrier.wav",
                                    media_type="audio/wav", payload=self.wav).artifact_id
        for operation in ("voice.process", "voice.tune"):
            request = str(uuid.uuid4())
            args = dict(project_id="song", request_id=request, audio_asset_id=self.source,
                        config={"gain_db": -2} if operation == "voice.process" else {"strength": 0.7})
            ids = [self.source]
            if operation == "voice.process":
                args["carrier_asset_id"] = carrier
                ids.append(carrier)
            with patch.object(jobs.pool, "submit") as submit:
                for name in (operation, "music." + operation):
                    value = asyncio.run(mcp.call_tool(name, args)).structured_content
                    self.assertEqual(value["request_id"], request)
                    self.assertEqual(value["asset_ids"], ids)
                    self.assertEqual(value["operation"], operation)
                    with self.assertRaises(ToolError) as caught:
                        asyncio.run(mcp.call_tool(name, dict(args, config={})))
                    self.assertIn("different inputs", str(caught.exception.__cause__))
                submit.assert_called_once()
            saved = json.loads(jobs._path("song", request).read_text())
            self.assertEqual(saved["config"], args["config"])
