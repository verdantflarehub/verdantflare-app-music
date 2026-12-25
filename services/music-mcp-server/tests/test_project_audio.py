from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import wave

import httpx

from verdantflare_music_mcp import server
from verdantflare_music_mcp.artifacts import ArtifactError, ArtifactStore
from verdantflare_music_mcp.executor import ExecutionError
from verdantflare_music_mcp.project_audio import (
    ProjectAudioImporter,
    _PeerHTTPClient,
)


def _make_pcm_wav(*, rate: int = 48000, channels: int = 2, sampwidth: int = 3, frames: int = 4800) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(sampwidth)
        wf.setframerate(rate)
        wf.writeframes(b"\x10" * (frames * channels * sampwidth))
    return buf.getvalue()


class ProjectAudioImportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = ArtifactStore(Path(self.tmp.name))
        self.org_id = "01a0fbf9-0a33-7c31-90d0-a51e3b0a9781"
        self.user_writer = "01a0fbf9-0a33-7c2f-a2d5-b9a1e01dacf5"
        self.user_readonly = "01a0fbf9-0a33-7c2f-a2d5-000000000099"
        self.project_id = "01a2106b-165f-773f-92a9-a502b22baa84"
        self.rev_id = "01a22c53-394a-7ae8-bb4c-0a52f586e554"
        self.old_rev_id = "01a225c0-a444-711b-94e5-4f045cd8c3fe"
        self.file_id = "01a22c53-0001-7000-8000-000000000001"
        self.speech_task_id = "01a225df-8316-7169-8282-332bd53c5439"
        self.wav_bytes = _make_pcm_wav()
        self.wav_sha = hashlib.sha256(self.wav_bytes).hexdigest()
        self.ref = {
            "store_id": "01a11150-d7de-781a-adcd-78ea342c70e6",
            "artifact_id": "01a225df-8316-7001-8000-111111111111",
            "version_id": "01a225df-8316-7002-8000-222222222222",
        }
        self.speech_review = {"candidate_state": "candidate", "listening_review": "pending"}
        self.artifact_reads = 0

        def project_handler(req: httpx.Request) -> httpx.Response:
            user = req.headers.get("X-User-Id")
            body = json.loads(req.content.decode("utf-8"))
            if body.get("project_id") != self.project_id:
                return httpx.Response(404, json={"error": "not_found"})
            if body.get("require_write") is True:
                if user == self.user_readonly:
                    return httpx.Response(403, json={"error": "read_only"})
                return httpx.Response(200, json={"project_id": self.project_id, "can_write": True})
            if body.get("revision_id") == self.rev_id:
                return httpx.Response(
                    200,
                    json={
                        "project_id": self.project_id,
                        "revision_id": self.rev_id,
                        "manifest": {
                            "files": [
                                {
                                    "file_id": self.file_id,
                                    "path": "sound/station/r2-broadcast.wav",
                                    "content_ref": self.ref,
                                }
                            ]
                        },
                    },
                )
            if body.get("revision_id") == self.old_rev_id:
                return httpx.Response(200, json={"project_id": self.project_id, "manifest": {"files": []}})
            return httpx.Response(404, json={"error": "revision_not_found"})

        def speech_handler(req: httpx.Request) -> httpx.Response:
            user = req.headers.get("X-User-Id")
            if user != self.user_writer:
                return httpx.Response(404, json={"error": "task_not_found"})
            if req.url.path != f"/api/tasks/{self.speech_task_id}":
                return httpx.Response(404, json={"error": "task_not_found"})
            return httpx.Response(
                200,
                json={
                    "task_id": self.speech_task_id,
                    "task": {
                        "task_id": self.speech_task_id,
                        "project_id": self.project_id,
                        "status": "succeeded",
                        "candidate_state": self.speech_review["candidate_state"],
                        "listening_review": self.speech_review["listening_review"],
                        "outputs": [
                            {
                                "name": "editing.wav",
                                "mime": "audio/wav",
                                "size": len(self.wav_bytes),
                                "sha256": self.wav_sha,
                                "content_ref": self.ref,
                            }
                        ],
                    },
                },
            )

        def artifact_handler(req: httpx.Request) -> httpx.Response:
            self.artifact_reads += 1
            base = f"/v2/artifacts/{self.ref['version_id']}"
            if req.url.path == base:
                return httpx.Response(
                    200,
                    json={
                        **self.ref,
                        "size": len(self.wav_bytes),
                        "sha256": self.wav_sha,
                    },
                )
            if req.url.path == f"{base}/content":
                return httpx.Response(200, content=self.wav_bytes)
            return httpx.Response(404, json={"error": "not_found"})

        tok = "t" * 40
        self.importer = ProjectAudioImporter(
            project_client=_PeerHTTPClient("http://project.internal", tok, transport=httpx.MockTransport(project_handler), service_label="Project"),
            artifact_client=_PeerHTTPClient("http://artifact.internal", tok, transport=httpx.MockTransport(artifact_handler), service_label="Artifact"),
            speech_client=_PeerHTTPClient("http://speech.internal", tok, transport=httpx.MockTransport(speech_handler), service_label="Speech"),
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _caller(self, user_id: str | None = None) -> dict[str, str]:
        return {
            "organization_id": self.org_id,
            "user_id": user_id or self.user_writer,
            "request_id": "non-uuid-gateway-req",
        }

    def _artifact_count(self) -> int:
        if not self.store.artifacts_root.exists():
            return 0
        return len([p for p in self.store.artifacts_root.iterdir() if p.is_dir() and not p.name.startswith(".pending-")])

    def test_project_file_replay_and_concurrency_return_same_artifact_id(self) -> None:
        def run_once() -> str:
            rec, src, ref = self.importer.import_audio(
                self.store,
                caller=self._caller(),
                project_id=self.project_id,
                filename="r2-broadcast.wav",
                expected_sha256=self.wav_sha,
                source={"kind": "project_file", "revision_id": self.rev_id, "file_id": self.file_id},
                content_ref=self.ref,
            )
            self.assertEqual(src["kind"], "project_file")
            self.assertEqual(ref, self.ref)
            return rec.artifact_id

        with ThreadPoolExecutor(max_workers=4) as pool:
            ids = list(pool.map(lambda _: run_once(), range(6)))
        self.assertEqual(len(set(ids)), 1)
        self.assertEqual(self._artifact_count(), 1)

    def test_speech_output_returns_review_status_and_updates_on_replay(self) -> None:
        rec1, src1, _ = self.importer.import_audio(
            self.store,
            caller=self._caller(),
            project_id=self.project_id,
            filename="dialogue.wav",
            expected_sha256=self.wav_sha,
            source={"kind": "speech_output", "task_id": self.speech_task_id, "output_name": "editing.wav"},
            content_ref=self.ref,
        )
        self.assertEqual(src1["speech_review_at_import"], {"candidate_state": "candidate", "listening_review": "pending"})

        self.speech_review["listening_review"] = "returned"
        rec2, src2, _ = self.importer.import_audio(
            self.store,
            caller=self._caller(),
            project_id=self.project_id,
            filename="dialogue.wav",
            expected_sha256=self.wav_sha,
            source={"kind": "speech_output", "task_id": self.speech_task_id, "output_name": "editing.wav"},
            content_ref=self.ref,
        )
        self.assertEqual(rec1.artifact_id, rec2.artifact_id)
        self.assertEqual(src2["speech_review_at_import"], {"candidate_state": "candidate", "listening_review": "returned"})

    def test_rejections_leave_zero_registered_artifacts_and_zero_unauthorized_reads(self) -> None:
        # Read-only project member rejected before any Artifact read
        with self.assertRaises(ExecutionError):
            self.importer.import_audio(
                self.store,
                caller=self._caller(self.user_readonly),
                project_id=self.project_id,
                filename="r2.wav",
                expected_sha256=self.wav_sha,
                source={"kind": "project_file", "revision_id": self.rev_id, "file_id": self.file_id},
                content_ref=self.ref,
            )
        self.assertEqual(self.artifact_reads, 0)
        self.assertEqual(self._artifact_count(), 0)

        # Older revision missing file_id rejected before Artifact read
        with self.assertRaises(ExecutionError):
            self.importer.import_audio(
                self.store,
                caller=self._caller(),
                project_id=self.project_id,
                filename="r2.wav",
                expected_sha256=self.wav_sha,
                source={"kind": "project_file", "revision_id": self.old_rev_id, "file_id": self.file_id},
                content_ref=self.ref,
            )
        self.assertEqual(self.artifact_reads, 0)
        self.assertEqual(self._artifact_count(), 0)

        # Wrong SHA-256 rejected with zero stored artifacts
        with self.assertRaises((ArtifactError, ExecutionError)):
            self.importer.import_audio(
                self.store,
                caller=self._caller(),
                project_id=self.project_id,
                filename="r2.wav",
                expected_sha256="0" * 64,
                source={"kind": "project_file", "revision_id": self.rev_id, "file_id": self.file_id},
                content_ref=self.ref,
            )
        self.assertEqual(self._artifact_count(), 0)

        # Unsupported sample rate (8000 Hz) rejected before store commit
        self.wav_bytes = _make_pcm_wav(rate=8000)
        self.wav_sha = hashlib.sha256(self.wav_bytes).hexdigest()
        with self.assertRaises(ExecutionError):
            self.importer.import_audio(
                self.store,
                caller=self._caller(),
                project_id=self.project_id,
                filename="r2.wav",
                expected_sha256=self.wav_sha,
                source={"kind": "project_file", "revision_id": self.rev_id, "file_id": self.file_id},
                content_ref=self.ref,
            )
        self.assertEqual(self._artifact_count(), 0)

    def test_missing_peer_configuration_reports_specific_source_service(self) -> None:
        env_Importer = ProjectAudioImporter()
        with patch.dict(os.environ, {"MUSIC_PROJECT_URL": "", "MUSIC_SPEECH_URL": ""}, clear=False):
            with self.assertRaisesRegex(ExecutionError, "Project peer source is not configured"):
                env_Importer.import_audio(
                    self.store,
                    caller=self._caller(),
                    project_id=self.project_id,
                    filename="r2.wav",
                    expected_sha256=self.wav_sha,
                    source={"kind": "project_file", "revision_id": self.rev_id, "file_id": self.file_id},
                    content_ref=self.ref,
                )
        with patch.dict(
            os.environ,
            {
                "MUSIC_PROJECT_URL": "https://project.internal:8096",
                "MUSIC_PROJECT_TOKEN": "p" * 40,
                "MUSIC_ARTIFACT_URL": "https://artifact.internal:8094",
                "MUSIC_ARTIFACT_TOKEN": "a" * 40,
                "MUSIC_SPEECH_URL": "",
            },
            clear=False,
        ):
            with self.assertRaisesRegex(ExecutionError, "Speech peer source is not configured"):
                env_Importer.import_audio(
                    self.store,
                    caller=self._caller(),
                    project_id=self.project_id,
                    filename="dialogue.wav",
                    expected_sha256=self.wav_sha,
                    source={"kind": "speech_output", "task_id": self.speech_task_id, "output_name": "editing.wav"},
                    content_ref=self.ref,
                )

    def test_current_speech_receipt_rechecks_permission_and_restores_cache(self):
        fixed = "vfa1_" + self.ref["version_id"]
        source = {"kind": "speech_output", "task_id": self.speech_task_id, "output_name": "editing.wav"}
        track = {"name": "editing.wav", "mime": "audio/wav", "size": len(self.wav_bytes),
                 "artifact_id": fixed, "sha256": self.wav_sha}
        task = {"task_id": self.speech_task_id, "status": "succeeded", "project_id": self.project_id,
                "outputs": [track]}
        origin = {"kind": "task_output", "project_id": self.project_id, "service_id": "speech",
                  "task_id": self.speech_task_id}
        meta = {**self.ref, "organization_id": self.org_id, "source": origin, "size": len(self.wav_bytes),
                "mime": "audio/wav", "sha256": self.wav_sha}
        reads = []

        def station(request):
            self.assertEqual(request.headers["X-Project-Id"], self.project_id)
            if request.url.path == "/v2/artifacts/media/resolve":
                self.assertEqual(json.loads(request.content)["artifact_id"], fixed)
                return httpx.Response(200, json=meta)
            self.assertEqual(request.url.path, f"/v2/artifacts/media/{fixed}/content")
            self.assertEqual(request.method, "GET")
            reads.append(request.url.path)
            return httpx.Response(200, content=self.wav_bytes)

        self.importer._artifact_client = _PeerHTTPClient(
            "http://artifact.test", "t" * 40, transport=httpx.MockTransport(station), service_label="Artifact")
        self.addCleanup(self.importer._artifact_client.close)
        self.enterContext(patch.object(self.importer._speech_client, "request_json", return_value={"task": task}))
        self.enterContext(patch.multiple(server, project_audio_importer=self.importer, store=self.store,
                                         tasks=server.TaskStore(self.store)))
        self.addCleanup(server.MUSIC_CALLER.reset, server.MUSIC_CALLER.set(self._caller()))
        receipt = server.bind_audio(self.project_id, "editing.wav", self.wav_sha, source, fixed).structured_content
        self.assertEqual(receipt["artifact_id"], fixed)
        self.assertNotIn("art_", json.dumps(receipt))
        native = server._native_track(self.project_id, fixed)
        self.assertEqual(len(reads), 1)
        record = self.store.get(native, self.project_id)
        self.store.content_path(record).rename(self.store.root / "evicted.wav")
        self.assertEqual(server._native_track(self.project_id, fixed), native)
        self.assertEqual(self.store.read(native, self.project_id)[1], self.wav_bytes)
        self.assertEqual(len(reads), 2)
        origin["task_id"] = self.rev_id
        with self.assertRaises(ExecutionError):
            server._native_track(self.project_id, fixed)
        task["outputs"] = []
        with self.assertRaises(ExecutionError):
            server._native_track(self.project_id, fixed)
        self.assertEqual(len(reads), 2)

    def test_station_id_reuses_verified_native_track(self) -> None:
        args = dict(project_id=self.project_id, filename="dialogue.wav", expected_sha256=self.wav_sha,
                    source={"kind": "speech_output", "task_id": self.speech_task_id, "output_name": "editing.wav"})
        aid = "vfa1_" + self.ref["version_id"]
        tok = server.MUSIC_CALLER.set(self._caller())
        try:
            with patch.object(server, "project_audio_importer", self.importer), patch.object(server, "store", self.store):
                with self.assertRaises(ExecutionError):
                    server.bind_audio(**args, artifact_id="vfa1_" + self.rev_id)
                self.assertEqual(self.artifact_reads, 0)
                new = server.bind_audio(**args, artifact_id=aid).structured_content
                args["source"] = {"kind": "project_file", "revision_id": self.rev_id, "file_id": self.file_id}
                project = server.bind_audio(**args, artifact_id=aid).structured_content
                for result in (new, project):
                    self.assertEqual(result["artifact_id"], aid)
                    self.assertEqual(result["artifacts"][0]["artifact_id"], aid)
                    self.assertNotIn("content_ref", result)
                    self.assertNotIn("content_ref", result["artifacts"][0])
                self.assertEqual(new["source"]["speech_review_at_import"]["listening_review"], "pending")
                self.assertEqual(self._artifact_count(), 1)
                native = server._native_track(self.project_id, aid)
                self.assertTrue(native.startswith("art_"))
                self.assertNotIn(native, json.dumps(new))
                with self.assertRaises(ValueError):
                    server._native_track(self.project_id, native)
                with self.assertRaises(ArtifactError):
                    server._native_track(self.old_rev_id, aid)
        finally:
            server.MUSIC_CALLER.reset(tok)


if __name__ == "__main__":
    unittest.main()
