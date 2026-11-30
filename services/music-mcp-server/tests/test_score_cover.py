from __future__ import annotations

import json
import unittest
from pathlib import Path
import tempfile
import uuid

import httpx

from verdantflare_music_mcp.artifacts import ArtifactStore
from verdantflare_music_mcp.executor import MusicExecutor, ServiceURLs
from verdantflare_music_mcp.score_cover import (
    IdempotencyConflictError,
    ScoreContractError,
    cover_from_score,
    register_score,
    transcribe_score,
)


def _sample_score(stage: str = "raw") -> dict:
    return {
        "schema_version": "1.0",
        "score_stage": stage,
        "duration_seconds": 60.0,
        "bpm": 64.0,
        "key": "Bb:major",
        "beats": [0.0, 0.9375, 1.875],
        "notes": [
            {"start": 0.0, "end": 0.9, "pitch": 65},
            {"start": 0.95, "end": 1.8, "pitch": 67},
        ],
        "chords": [
            {"start": 0.0, "end": 4.0, "symbol": "Bb"},
            {"start": 4.0, "end": 8.0, "symbol": "Gm"},
        ],
        "abc": "X:1\nK:Bb\n\"Bb\"F2 G2 |\n",
        "melody_abc": "X:1\nK:Bb\nF2 G2 |\n",
    }


class ScoreCoverContractTest(unittest.TestCase):
    def _make_executor(self, root: Path, calls: list[str], yue2_ready: bool = True) -> MusicExecutor:
        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            calls.append(f"{request.method} {path}")
            if path == "/health" or path == "/ready":
                return httpx.Response(200 if yue2_ready else 503, json={"status": "ok" if yue2_ready else "not_ready"})
            if path == "/v1/transcribe":
                return httpx.Response(202, json={"task_id": "w-tr-1", "status": "queued"})
            if path == "/v1/cover":
                return httpx.Response(202, json={"task_id": "w-cv-1", "status": "queued"})
            if path == "/v1/tasks/w-tr-1":
                return httpx.Response(200, json={"task_id": "w-tr-1", "status": "completed", "peak_vram_bytes": 4096})
            if path == "/v1/tasks/w-cv-1":
                return httpx.Response(200, json={"task_id": "w-cv-1", "status": "completed", "peak_vram_bytes": 11800000000})
            if path == "/v1/tasks/w-tr-1/result/score.raw.json":
                return httpx.Response(200, json=_sample_score("raw"))
            if path == "/v1/tasks/w-cv-1/result/Demo_Cover_1.wav":
                return httpx.Response(200, content=b"RIFF0000WAVEfmt " + b"\x00" * 64)
            return httpx.Response(404)

        client = httpx.Client(transport=httpx.MockTransport(handler))
        urls = ServiceURLs(
            music3="http://music3:8000",
            uvr5="http://uvr5:8000",
            rvc="http://rvc:8000",
            lyrics_aligner="http://aligner:8000",
            mixer="http://mixer:8000",
            music_editor="http://acestep:8001",
            yue2="http://yue2:8002",
        )
        store = ArtifactStore(root)
        return MusicExecutor(
            store=store,
            service_urls=urls,
            client=client,
        )

    def test_end_to_end_lineage_isolation_and_idempotency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            calls: list[str] = []
            ex = self._make_executor(Path(tmp), calls)

            audio_a = ex.store.create(
                project_id="proj-a",
                operation="asset.import",
                filename="song.wav",
                media_type="audio/wav",
                payload=b"RIFF0000WAVEfmt " + b"\x01" * 32,
            )
            audio_b = ex.store.create(
                project_id="proj-b",
                operation="asset.import",
                filename="other.wav",
                media_type="audio/wav",
                payload=b"RIFF0000WAVEfmt " + b"\x02" * 32,
            )

            # 1) Cross-project audio rejected with zero worker calls
            with self.assertRaises(ScoreContractError) as ctx:
                transcribe_score(
                    ex,
                    project_id="proj-a",
                    request_id=str(uuid.uuid4()),
                    audio_asset_id=audio_b.artifact_id,
                )
            self.assertEqual(ctx.exception.code, "PERMISSION_DENIED")
            self.assertEqual(calls, [])

            # 2) Valid transcribe + idempotent replay + 409 conflict on different params
            req1 = str(uuid.uuid4())
            res1 = transcribe_score(ex, project_id="proj-a", request_id=req1, audio_asset_id=audio_a.artifact_id)
            self.assertEqual(res1["score_stage"], "raw")
            raw_id = res1["score_asset"]["artifact_id"]
            calls_after_first = len(calls)

            replay1 = transcribe_score(ex, project_id="proj-a", request_id=req1, audio_asset_id=audio_a.artifact_id)
            self.assertTrue(replay1.get("idempotent_replay"))
            self.assertEqual(replay1["task_id"], res1["task_id"])
            self.assertEqual(len(calls), calls_after_first)

            audio_a2 = ex.store.create(
                project_id="proj-a",
                operation="asset.import",
                filename="song2.wav",
                media_type="audio/wav",
                payload=b"RIFF0000WAVEfmt " + b"\x03" * 32,
            )
            with self.assertRaises(IdempotencyConflictError):
                transcribe_score(ex, project_id="proj-a", request_id=req1, audio_asset_id=audio_a2.artifact_id)

            # 3) Cover rejects raw score before touching GPU
            before_reject = len(calls)
            with self.assertRaises(ScoreContractError) as ctx_raw:
                cover_from_score(
                    ex,
                    project_id="proj-a",
                    request_id=str(uuid.uuid4()),
                    score_asset_id=raw_id,
                    lyrics="[Verse]\n测试",
                    instructions="solo acoustic grand piano",
                )
            self.assertEqual(ctx_raw.exception.code, "INVALID_ARGUMENT")
            self.assertEqual(len(calls), before_reject)

            # 4) Register reviewed score: cross-project raw rejected, valid creates immutable version
            with self.assertRaises(ScoreContractError) as ctx_reg:
                register_score(
                    ex,
                    project_id="proj-b",
                    request_id=str(uuid.uuid4()),
                    raw_score_asset_id=raw_id,
                    reviewed_score_json=_sample_score("reviewed"),
                )
            self.assertEqual(ctx_reg.exception.code, "PERMISSION_DENIED")

            reg1 = register_score(
                ex,
                project_id="proj-a",
                request_id=str(uuid.uuid4()),
                raw_score_asset_id=raw_id,
                reviewed_score_json=_sample_score("reviewed"),
            )
            rev_id_1 = reg1["score_asset"]["artifact_id"]
            rev_sha_1 = reg1["score_asset"]["sha256"]
            self.assertEqual(reg1["score_stage"], "reviewed")
            self.assertEqual(reg1["raw_score_asset_id"], raw_id)
            self.assertEqual(reg1["source_audio_asset_id"], audio_a.artifact_id)

            # Second registration produces new version without altering v1 hash
            mod_score = _sample_score("reviewed")
            mod_score["bpm"] = 66.0
            reg2 = register_score(
                ex,
                project_id="proj-a",
                request_id=str(uuid.uuid4()),
                raw_score_asset_id=raw_id,
                reviewed_score_json=mod_score,
            )
            self.assertNotEqual(reg2["score_asset"]["artifact_id"], rev_id_1)
            self.assertEqual(ex.store.get(rev_id_1, "proj-a").sha256, rev_sha_1)

            # 5) Cover succeeds with reviewed score and supports idempotent replay + 409 conflict
            req_cv = str(uuid.uuid4())
            cv1 = cover_from_score(
                ex,
                project_id="proj-a",
                request_id=req_cv,
                score_asset_id=rev_id_1,
                lyrics="[Verse]\n测试歌词",
                instructions="solo acoustic grand piano",
            )
            self.assertEqual(cv1["status"], "completed")
            self.assertEqual(cv1["license"], "CC-BY-NC-4.0")
            calls_after_cv = len(calls)

            cv_replay = cover_from_score(
                ex,
                project_id="proj-a",
                request_id=req_cv,
                score_asset_id=rev_id_1,
                lyrics="[Verse]\n测试歌词",
                instructions="solo acoustic grand piano",
            )
            self.assertTrue(cv_replay.get("idempotent_replay"))
            self.assertEqual(len(calls), calls_after_cv)

            with self.assertRaises(IdempotencyConflictError):
                cover_from_score(
                    ex,
                    project_id="proj-a",
                    request_id=req_cv,
                    score_asset_id=rev_id_1,
                    lyrics="[Verse]\n不同歌词",
                    instructions="solo acoustic grand piano",
                )

    def test_preflight_require_score_cover(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            calls: list[str] = []
            ex = self._make_executor(Path(tmp), calls, yue2_ready=True)
            pf = ex.preflight(workflow="cover", voice_source="approved_model", voice_model_id=None, require_score_cover=True) if False else None
            pf_ok = ex.preflight(workflow="redraw", require_score_cover=True)
            self.assertEqual(pf_ok["status"], "ready")
            self.assertTrue(pf_ok["score_cover"]["configured"])
            self.assertTrue(pf_ok["score_cover"]["ready"])
            self.assertEqual(pf_ok["score_cover"]["license"], "CC-BY-NC-4.0")


if __name__ == "__main__":
    unittest.main()
