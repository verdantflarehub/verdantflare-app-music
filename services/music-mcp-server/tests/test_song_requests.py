import threading
import time
import uuid
from types import SimpleNamespace

import pytest

from verdantflare_music_mcp import song_requests
from verdantflare_music_mcp.artifacts import ArtifactStore


def test_one_dispatch_across_replay_and_project_lookup(tmp_path):
    store = ArtifactStore(tmp_path)
    owner = {"organization_id": "group", "user_id": "actor"}
    request = str(uuid.uuid4())
    params = dict(lyrics="Sunrise", instructions="Soft", seed=1, candidate_number=2, max_duration_seconds=30)
    calls = []
    gate = threading.Event()

    def worker(project_id, **kwargs):
        calls.append(kwargs)
        assert gate.wait(4)
        rec = store.create(project_id=project_id, operation="music.generate", payload=b"test",
                           filename="demo.wav", media_type="audio/wav")
        return SimpleNamespace(is_error=False, structured_content={
            "project_id": project_id, "operation": "music.generate",
            "artifacts": [{"artifact_id": rec.artifact_id, "sha256": rec.sha256}],
        })

    def read(actor=owner, project="personal", **more):
        return song_requests.receipt(store, actor, project, request, **more)

    try:
        assert read(params=params, generate=worker)["status"] == "running"
        assert read(params=params, generate=worker)["status"] == "running"
        assert read({**owner, "user_id":"other"})["status"] == "not_found"
        assert read(project="elsewhere")["status"] == "not_found"
        with pytest.raises(ValueError):
            read(params={**params, "lyrics":"changed"}, generate=worker)
        with pytest.raises(ValueError):
            read(params={**params, "max_duration_seconds":201}, generate=worker)
    finally:
        gate.set()
    deadline = time.monotonic() + 4
    while read()["status"] == "running" and time.monotonic() < deadline:
        time.sleep(.02)
    saved = read()
    assert saved["status"] == "completed"
    assert saved["task_id"].startswith("task_")
    assert read(params=params, generate=worker) == saved
    assert calls == [params]
