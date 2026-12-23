import uuid
from unittest.mock import Mock, patch

from verdantflare_music_mcp.access import Access, permitted
from verdantflare_music_mcp.project_audio import ProjectAudioImporter, ExecutionError


def test_project_receipt_is_checked_per_actor_and_permission():
    peer = Mock()
    peer.request_json.side_effect = [
        {"project_id": "mine", "can_write": False},
        {"project_id": "mine", "can_write": False},
        {"project_id": "different", "can_write": True},
        ExecutionError("Project permission denied"),
    ]
    with patch.object(ProjectAudioImporter, "_project", return_value=(peer, False)):
        actor = Access("org", "alice", "mine")
        assert actor.check("mine", False) and actor.check("mine", False)
        assert not actor.check("mine", True)
        assert not Access("org", "bob", "mine").check("mine", False)
        assert not Access("other", "alice", "mine").check("mine", False)
        assert not Access("org", "", "mine").check("mine", False)
    assert peer.request_json.call_count == 4
    assert peer.request_json.call_args_list[0].kwargs["json_body"] == {"project_id": "mine"}
    call = peer.request_json.call_args_list[1]
    assert call.args[0]["organization_id"] == "org"
    assert call.args[0]["user_id"] == "alice"
    assert uuid.UUID(call.args[0]["request_id"]).version == 7
    assert call.kwargs["json_body"] == {"project_id": "mine", "require_write": True}


def test_deployed_worker_without_request_denies(monkeypatch):
    monkeypatch.setenv("MUSIC_PROJECT_URL", "https://project.invalid")
    assert not permitted("private")
