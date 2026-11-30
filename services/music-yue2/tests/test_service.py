from __future__ import annotations

import json
import time
import wave
from pathlib import Path

from fastapi.testclient import TestClient

from verdantflare_yue2.api import create_yue2_app


def _reviewed_score() -> dict:
    return {
        "schema_version": "1.0",
        "score_stage": "reviewed",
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


def _wait_task(client: TestClient, task_id: str, timeout: float = 15.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = client.get(f"/v1/tasks/{task_id}")
        assert r.status_code == 200
        doc = r.json()
        if doc["status"] in ("completed", "failed", "cancelled"):
            return doc
        time.sleep(0.05)
    raise AssertionError(f"task {task_id} did not finish in time")


def test_health_and_ready_split(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("MUSIC_GPU_GRANT_POLICY", "disabled")
    app = create_yue2_app(
        model_root=tmp_path / "models",
        temp_root=tmp_path / "tmp",
        backend_mode="real",
    )
    client = TestClient(app)
    # /health is always 200 (pure event loop), /ready is 503 when model dirs are missing
    h = client.get("/health")
    assert h.status_code == 200
    assert h.json()["status"] == "ok"

    rd = client.get("/ready")
    assert rd.status_code == 503
    assert rd.json()["ready"] is False

    for sub in ("SheetSage2", "YuE2-3B", "YuE2-Vae"):
        d = tmp_path / "models" / sub
        d.mkdir(parents=True, exist_ok=True)
        (d / "config.json").write_text("{}", encoding="utf-8")

    rd2 = client.get("/ready")
    assert rd2.status_code == 200
    assert rd2.json()["ready"] is True


def test_transcribe_cover_and_temp_cleanup(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("MUSIC_GPU_GRANT_POLICY", "disabled")
    temp_root = tmp_path / "tmp"
    app = create_yue2_app(
        model_root=tmp_path / "models",
        temp_root=temp_root,
        backend_mode="mock",
    )
    client = TestClient(app)

    # 1) Transcribe
    resp = client.post(
        "/v1/transcribe",
        files={"audio": ("sample.wav", b"RIFF0000WAVEfmt ", "audio/wav")},
    )
    assert resp.status_code == 202
    tid = resp.json()["task_id"]
    done = _wait_task(client, tid)
    assert done["status"] == "completed", done
    assert "score.raw.json" in done["result_files"]
    # Temp work directory cleaned in finally
    assert not (temp_root / "work" / tid).exists()

    dl = client.get(f"/v1/tasks/{tid}/result/score.raw.json")
    assert dl.status_code == 200
    raw_score = dl.json()
    assert raw_score["score_stage"] == "raw"

    # 2) Cover rejects raw score before touching GPU
    bad_cover = client.post(
        "/v1/cover",
        data={
            "score_json": json.dumps(raw_score),
            "lyrics": "[Verse]\n测试歌词",
            "instructions": "solo acoustic grand piano",
        },
    )
    assert bad_cover.status_code == 400
    assert "INVALID_ARGUMENT" in bad_cover.text

    # 3) Cover succeeds with reviewed score and produces 48kHz / 24-bit stereo WAV
    ok_cover = client.post(
        "/v1/cover",
        data={
            "score_json": json.dumps(_reviewed_score()),
            "lyrics": "[Verse]\n测试歌词",
            "instructions": "solo acoustic grand piano",
            "max_duration_seconds": "2.0",
        },
    )
    assert ok_cover.status_code == 202
    cid = ok_cover.json()["task_id"]
    cdone = _wait_task(client, cid)
    assert cdone["status"] == "completed", cdone
    assert not (temp_root / "work" / cid).exists()

    wav_resp = client.get(f"/v1/tasks/{cid}/result/Demo_Cover_1.wav")
    assert wav_resp.status_code == 200
    wav_path = tmp_path / "out.wav"
    wav_path.write_bytes(wav_resp.content)
    with wave.open(str(wav_path), "rb") as wf:
        assert wf.getnchannels() == 2
        assert wf.getsampwidth() == 3  # 24-bit PCM
        assert wf.getframerate() == 48000


def test_gpu_grant_uuid_mismatch_rejected(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("MUSIC_GPU_GRANT_POLICY", "require")
    monkeypatch.setenv("POD_UID", "pod-uid-12345678")
    monkeypatch.setenv("CONTAINER_ID", "a" * 64)
    monkeypatch.setenv("NODE_BOOT_ID", "boot-12345678")
    monkeypatch.setenv("VF_VISIBLE_GPU_UUIDS", "GPU-11111111-1111-1111-1111-111111111111")

    app = create_yue2_app(
        model_root=tmp_path / "models",
        temp_root=tmp_path / "tmp",
        backend_mode="mock",
    )
    client = TestClient(app)

    # Missing grant -> 403
    r_missing = client.post(
        "/v1/transcribe",
        files={"audio": ("sample.wav", b"RIFF0000WAVEfmt ", "audio/wav")},
    )
    assert r_missing.status_code == 403

    # Wrong GPU UUID -> 403
    bad_headers = {
        "X-VF-GPU-Lease-Id": "lease-1",
        "X-VF-GPU-Fencing-Token": "10",
        "X-VF-GPU-Attempt-Id": "att-1",
        "X-VF-GPU-Stage-Id": "stage-1",
        "X-VF-GPU-Pod-Uid": "pod-uid-12345678",
        "X-VF-GPU-Container-Id": "a" * 64,
        "X-VF-GPU-Boot-Id": "boot-12345678",
        "X-VF-GPU-Uuid": "GPU-22222222-2222-2222-2222-222222222222",
        "X-VF-GPU-Expires-At": str(time.time() + 300),
    }
    r_bad_uuid = client.post(
        "/v1/transcribe",
        headers=bad_headers,
        files={"audio": ("sample.wav", b"RIFF0000WAVEfmt ", "audio/wav")},
    )
    assert r_bad_uuid.status_code == 403
    assert "gpu_uuid_mismatch" in r_bad_uuid.text

    # Matching GPU UUID -> 202
    good_headers = dict(bad_headers)
    good_headers["X-VF-GPU-Uuid"] = "GPU-11111111-1111-1111-1111-111111111111"
    r_ok = client.post(
        "/v1/transcribe",
        headers=good_headers,
        files={"audio": ("sample.wav", b"RIFF0000WAVEfmt ", "audio/wav")},
    )
    assert r_ok.status_code == 202
    done = _wait_task(client, r_ok.json()["task_id"])
    assert done["status"] == "completed"
