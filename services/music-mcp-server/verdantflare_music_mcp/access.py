"""Request-local Project authorization; never trust a project supplied by the UI."""
from contextvars import ContextVar
from dataclasses import dataclass, field
import hashlib
import json
import os
import secrets
import time
import uuid


@dataclass
class Access:
    organization: str
    user: str
    personal: str = ""
    decisions: dict = field(default_factory=dict)

    @property
    def author(self):
        return hashlib.sha256(json.dumps([self.organization, self.user]).encode()).hexdigest()

    def check(self, project, write):
        if not self.organization or not self.user or not project:
            return False
        key = (project, write)
        if key not in self.decisions:
            self.decisions[key] = self._verify(project, write)
        return self.decisions[key]

    def _verify(self, project, write):
        from .project_audio import ProjectAudioImporter, ExecutionError
        # Project validates request identifiers as UUIDv7.
        rid = ((time.time_ns() // 1_000_000) << 80) | (7 << 76) | (secrets.randbits(12) << 64)
        rid |= (2 << 62) | secrets.randbits(62)
        client, close = ProjectAudioImporter()._project()
        try:
            value = client.request_json(
                {"user_id": self.user, "organization_id": self.organization, "request_id": str(uuid.UUID(int=rid))},
                "POST", "/internal/v1/project/open",
                # Project's strict JSON rejects explicit zero-valued optional fields.
                json_body={"project_id": project, **({"require_write": True} if write else {})},
            )
            return value.get("project_id") == project and (not write or value.get("can_write") is True)
        except ExecutionError as exc:
            if str(exc) in {"Project permission denied", "Project target not found", "Project rejected request (HTTP 400)"}:
                return False
            raise
        finally:
            if close:
                client.close()


# None is reserved for local indexing and direct, non-HTTP execution.
CURRENT: ContextVar[Access | None] = ContextVar("music_access", default=None)


def standalone():
    # A dropped request context must not turn a deployed server into a local indexer.
    return not any(os.getenv(k, "").strip() for k in
                   ("MUSIC_MCP_BEARER_TOKEN", "MUSIC_PROJECT_URL", "MUSIC_PROJECT_TOKEN"))


def permitted(project, *, write=False):
    access = CURRENT.get()
    return standalone() if access is None else access.check(project, write)


def visible(task, *, mine=False, write=False):
    access = CURRENT.get()
    if access is None:
        return standalone()
    project = task.get("project_id")
    if mine and task.get("_author") != access.author and not (
        access.personal and access.personal != "none" and project == access.personal
    ):
        return False
    return access.check(project, write)
