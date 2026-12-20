import asyncio
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import uuid
import zipfile

import httpx

from verdantflare_music_mcp import server
from verdantflare_music_mcp.artifacts import ArtifactStore, ArtifactNotFound
from verdantflare_music_mcp.executor import MusicExecutor, ServiceURLs
from verdantflare_music_mcp.master_requests import master_once
from verdantflare_music_mcp.production import register
from verdantflare_music_mcp.tool_names import MusicServer


def archive(files):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as out:
        out.writestr("manifest.json", "{}")
        for name, data in files.items():
            out.writestr(name, data)
    return httpx.Response(200, content=stream.getvalue())


class MusicMixTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = ArtifactStore(Path(directory.name))
        self.tasks = server.TaskStore(self.store)
        self.calls = []
        client = httpx.Client(transport=httpx.MockTransport(self.handle))
        self.addCleanup(client.close)
        self.engine = MusicExecutor(self.store, ServiceURLs(*(["http://fixture"] * 5)), client)
        self.caller = {"organization_id": "org", "user_id": "owner", "request_id": "take-1"}
        token = server.MUSIC_CALLER.set(self.caller)
        self.addCleanup(server.MUSIC_CALLER.reset, token)
        self.enterContext(patch.dict("os.environ", {"UVR5_OPERATOR_MCP_URL": ""}))
        self.enterContext(patch.multiple(server, executor=self.engine, store=self.store,
                                         tasks=self.tasks, ratings=self.tasks.ratings))
        self.source = self.store.create(project_id="song", operation="music.generate",
                                        filename="Demo.wav", media_type="audio/wav", payload=b"source")

    def handle(self, request):
        path = request.url.path
        self.calls.append(path)
        if path == "/v1/audio/stem-separations":
            return archive({"instrumental.wav": b"music", "vocal_dry_original.wav": b"voice"})
        if path == "/v1/lyrics/alignments":
            return httpx.Response(200, content=b"[00:01.000]line\n")
        if path == "/v1/audio/masters":
            self.assertIn(b"music", request.content)
            self.assertIn(b"voice", request.content)
            return archive({"Final_Song_Master.wav": b"master", "Final_Song.mp3": b"mp3",
                            "Final_Song.lrc": b"[00:01.000]line"})
        raise AssertionError(path)

    def call(self, name, **kwargs):
        result = asyncio.run(server.mcp.call_tool(name, dict(project_id="song", **kwargs)))
        return result.structured_content["artifacts"]

    def test_align_and_stems(self):
        for prefix in ("", "music."):
            stems = self.call(prefix + "stems.separate", audio_asset_id=self.source.artifact_id)
            self.assertEqual([s["filename"] for s in stems], ["instrumental.wav", "vocal_dry_original.wav"])
            vocal = stems[1]["artifact_id"]
            with self.assertRaises(ArtifactNotFound):
                self.store.read(vocal, "other")
            aligned, = self.call(prefix + "lyrics.align", vocal_asset_id=vocal, lyrics="line")
            record, body = self.store.read(aligned["artifact_id"], "song")
            self.assertEqual(record.filename, "Aligned_Lyrics.lrc")
            self.assertEqual(body.strip(), b"[00:01.000]line")

    def test_master_replay_across_aliases(self):
        stems = self.call("music.stems.separate", audio_asset_id=self.source.artifact_id)
        args = dict(instrumental_asset_id=stems[0]["artifact_id"], vocal_asset_id=stems[1]["artifact_id"],
                    lyrics_lrc="[00:01.000]line", bpm=120.0)
        result = self.call("mix.master", **args)
        self.assertEqual(len(result), 3)
        self.assertEqual(result, self.call("music.mix.master", **args))
        with self.assertRaisesRegex(ValueError, "conflict"):
            master_once(self.engine, self.tasks, self.caller, project_id="song", **{**args, "bpm": 125})
        with patch.object(self.tasks, "is_artifact_nsfw", return_value=True):
            with self.assertRaises(ArtifactNotFound):
                self.call_blocked_master(args)
        self.assertEqual(self.calls.count("/v1/audio/masters"), 1)

    def call_blocked_master(self, args):
        master_once(self.engine, self.tasks, self.caller, project_id="song", **dict(
            backing_vocal_asset_id=None, backing_gain_db=-6.0, additional_vocal_asset_ids=None,
            additional_vocal_gains_db=None, vocal_mode="solo", **args))

    def test_concurrent_master_rejects_second_dispatch(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        started, release = Event(), Event()

        def hold(**inputs):
            started.set()
            release.wait(5)
            raise TimeoutError

        with patch.object(self.engine, "master", side_effect=hold) as send, ThreadPoolExecutor(1) as pool:
            first = pool.submit(master_once, self.engine, self.tasks, self.caller, project_id="song")
            try:
                self.assertTrue(started.wait(5))
                with self.assertRaisesRegex(ValueError, "reconcile"):
                    master_once(self.engine, self.tasks, self.caller, project_id="song")
            finally:
                release.set()
            with self.assertRaises(TimeoutError):
                first.result()
            send.assert_called_once()

    def test_unknown_master_is_not_reissued(self):
        with patch.object(self.engine, "master", side_effect=TimeoutError) as send:
            with self.assertRaises(TimeoutError):
                master_once(self.engine, self.tasks, self.caller, project_id="song")
            with self.assertRaisesRegex(ValueError, "reconcile"):
                master_once(self.engine, self.tasks, self.caller, project_id="song")
            send.assert_called_once()

    def test_premix_reuses_request_without_mastering(self):
        mcp = MusicServer("Music")
        jobs = register(mcp, self.engine, lambda *args: None)
        self.addCleanup(jobs.pool.shutdown)
        stems = self.call("music.stems.separate", audio_asset_id=self.source.artifact_id)
        ids = [s["artifact_id"] for s in reversed(stems)]
        config = {"tracks": [{"gain_db": -1}, {"gain_db": -3}]}
        args = dict(project_id="song", request_id=str(uuid.uuid4()), audio_asset_ids=ids, config=config)
        with patch.object(jobs.pool, "submit") as queue:
            for name in ("mix.render", "music.mix.render"):
                result = asyncio.run(mcp.call_tool(name, args)).structured_content
                self.assertEqual(result["operation"], "mix.render")
                self.assertEqual(result["asset_ids"], ids)
            queue.assert_called_once()
            saved = json.loads(jobs._path("song", args["request_id"]).read_text())
            self.assertEqual(saved["config"], config)
            self.assertNotIn("/v1/audio/masters", self.calls)
