import hashlib
import json
import tempfile
import unittest
from collections import Counter
from pathlib import Path

import httpx

from verdantflare_music_mcp.access import Access, CURRENT
from verdantflare_music_mcp.artifacts import ArtifactError, ArtifactStore
from verdantflare_music_mcp.track_delivery import TrackDelivery, _new_id


class DeliveryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = ArtifactStore(Path(tmp.name))
        self.project = _new_id()
        self.caller = dict(organization_id=_new_id(), user_id=_new_id())
        self.key = self.caller, self.project, "task_abc"
        self.music = TrackDelivery(self.store)
        self.files = [self.file("duet.instrumental.rejected"), self.file("duet.vocal.raw"),
                      self.file("asset.import"), self.file("stems.separate", "backing_vocals_unreviewed.wav"),
                      self.file("stems.separate", "instrumental.wav"),
                      self.file("stems.separate", "vocal_dry_original.wav")]
        self.writes = {}
        self.puts = Counter()
        self.receipts = {}
        self.interrupt = "put"
        self.client = httpx.Client(base_url="https://station.test", transport=httpx.MockTransport(self.station))
        self.addCleanup(self.client.close)

    def file(self, operation, name="candidate.wav"):
        return self.store.create(project_id=self.project, operation=operation, filename=name,
                                 media_type="audio/wav", payload=name.encode())

    def station(self, request):
        self.assertEqual(request.headers["X-Project-Id"], self.project)
        path = request.url.path
        if path.endswith("/generation-originals"):
            body = json.loads(request.content)
            i = int(body["output_id"].split(":")[0])
            upload = body["upload"]
            self.assertEqual(upload["sha256"], self.files[4+i].sha256)
            self.assertEqual(self.writes.setdefault(i, upload["write_id"]), upload["write_id"])
            slot = self.receipts.setdefault(i, dict(artifact_id=_new_id(), version_id=_new_id(), upload_id=_new_id()))
            slot["content_path"] = "/v2/artifacts/uploads/" + slot["upload_id"] + "/content"
            slot["version"] = dict(upload, artifact_id=slot["artifact_id"], version_id=slot["version_id"],
                                   store_id=_new_id(), organization_id=self.caller["organization_id"],
                                   created_by=self.caller["user_id"])
            return httpx.Response(200, json=slot)
        i, slot = next((i, s) for i, s in self.receipts.items() if s["upload_id"] in path)
        if request.method == "PUT":
            self.assertEqual(hashlib.sha256(request.content).hexdigest(), slot["version"]["sha256"])
            if i == 1 and self.interrupt == "missing":
                raise httpx.ConnectError("no upload")
            self.puts[i] += 1
            if i == 1 and self.interrupt == "put":
                raise httpx.ReadError("lost PUT")
            return httpx.Response(200, json={})
        if not self.puts[i]:
            return httpx.Response(409, json={"code": "CONTENT_NOT_READY"})
        if i == 1 and self.interrupt == "commit":
            raise httpx.ReadError("lost commit")
        if i == 1 and self.interrupt == "version":
            return httpx.Response(200, json=dict(slot["version"], version_id=_new_id()))
        return httpx.Response(200, json=slot["version"])

    def test_resume(self):
        self.assertFalse(self.music.stage(*self.key, self.files[:4]))
        self.assertTrue(self.music.stage(*self.key, self.files))
        for failure in ("put", "commit", "version"):
            self.interrupt = failure
            with self.assertRaises(ArtifactError):
                TrackDelivery(self.store).resume(*self.key, self.client)
            self.assertEqual(self.puts, {0: 1, 1: 1})
        self.interrupt = None
        result = TrackDelivery(self.store).resume(*self.key, self.client)
        self.assertEqual([r["filename"] for r in result], [r.filename for r in self.files[4:]])
        self.assertTrue(all(r["artifact_id"].startswith("vfa1_") for r in result))
        self.client.close()
        self.assertEqual(result, self.music.resume(*self.key, self.client))
        self.assertEqual(self.puts, {0: 1, 1: 1})

    def test_changed_manifest_and_access(self):
        self.music.stage(*self.key, self.files)
        with self.assertRaises(ArtifactError):
            self.music.stage(*self.key, self.files[::-1])
        with self.assertRaises(ArtifactError):
            self.music.stage(self.caller, _new_id(), "other", self.files)
        with self.assertRaises(ArtifactError):
            self.music.resume(dict(self.caller, user_id=_new_id()), *self.key[1:], self.client)
        access = Access(self.caller["organization_id"], self.caller["user_id"], {(self.project, True): False})
        token = CURRENT.set(access)
        try:
            with self.assertRaises(ArtifactError):
                self.music.resume(*self.key, self.client)
        finally:
            CURRENT.reset(token)
        self.assertFalse(self.writes)

    def test_server_poll_recovers_without_another_execution(self):
        from contextlib import nullcontext
        from unittest.mock import patch
        from verdantflare_music_mcp import server

        access = Access(self.caller["organization_id"], self.caller["user_id"],
                        {(self.project, True): True, (self.project, False): True})
        self.addCleanup(CURRENT.reset, CURRENT.set(access))
        tasks = server.TaskStore(self.store)
        self.enterContext(patch.multiple(server, store=self.store, tasks=tasks, ratings=tasks.ratings))
        self.enterContext(patch.object(server.project_audio_importer, "delivery_client",
                                       side_effect=lambda: nullcontext(self.client)))
        pending = server._emit_artifact_result(self.project, "stems.separate", self.files[4:]).structured_content
        self.assertEqual(pending["status"], "archiving")
        self.assertEqual(pending["artifacts"], [])
        listing = server.music_list(project_id=self.project).structured_content
        self.assertNotIn("download_path", json.dumps(listing))
        self.assertNotIn("art_", json.dumps(listing))
        self.interrupt = None
        status = server.music_status(task_id=pending["task_id"]).structured_content
        self.assertEqual(status["status"], "completed")
        self.assertEqual(len(status["artifacts"]), 2)
        result = server.music_result(pending["task_id"]).structured_content
        self.assertEqual(status["artifacts"], result["artifacts"])
        server.music_rate_content(version_id=self.files[-1].artifact_id, rating="nsfw",
                                  reason="S1: test", rubric_version="rubric v1.0")
        filtered = server.music_result(pending["task_id"]).structured_content
        self.assertEqual(filtered["artifacts"], result["artifacts"][:1])
        self.assertEqual(self.puts, {0: 1, 1: 1})

    def test_only_missing_track_needs_local_bytes(self):
        self.interrupt = "missing"
        self.music.stage(*self.key, self.files)
        with self.assertRaises(ArtifactError):
            self.music.resume(*self.key, self.client)
        self.assertEqual(self.puts, {0: 1})
        self.interrupt = None
        from unittest.mock import patch
        with patch.object(self.store, "read", wraps=self.store.read) as read:
            result = TrackDelivery(self.store).resume(*self.key, self.client)
            read.assert_called_once_with(self.files[-1].artifact_id, self.project)
        self.assertEqual(len(result), 2)
        self.assertEqual(self.puts, {0: 1, 1: 1})
