"""Persist the approved output list before the first Station write."""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
import time
import uuid
from contextlib import closing

import httpx

from .access import CURRENT, permitted
from .track_bindings import TrackBindings
from .artifacts import ArtifactError, ArtifactRecord, ArtifactStore

_AUDIO_OPERATIONS = frozenset({
    "duet.instrumental", "duet.vocal", "duet.preview", "music.generate", "music.redraw",
    "stems.separate", "voice.convert", "mix.master", "voice.tune", "voice.process",
    "music.instrument_render", "mix.render", "music.extend", "music.cover_from_score",
})
_STEMS = frozenset({
    "instrumental.wav", "vocal_dry_original.wav", "vocal_wet_original.wav",
    "vocal_reverb_original.wav", "vocal_lead_reference.wav",
})


def approved_track(record: ArtifactRecord) -> bool:
    if record.operation not in _AUDIO_OPERATIONS:
        return False
    if record.operation == "stems.separate" and record.filename not in _STEMS:
        return False
    return record.media_type in {"audio/wav", "audio/mpeg"}


def _new_id() -> str:
    bits = (time.time_ns() // 1_000_000) << 80 | secrets.randbits(80)
    return str(uuid.UUID(int=(bits & ~(15 << 76 | 3 << 62)) | 7 << 76 | 2 << 62))


def _id(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", value
    ):
        raise ArtifactError("invalid Station identifier")
    return value


class TrackDelivery:
    """The store owns native files. The journal holds identities and receipts only."""

    def __init__(self, store: ArtifactStore):
        self.store = store
        self.store.ensure_ready()
        self.root = store.root / "music-delivery"
        self.root.mkdir(mode=0o750, exist_ok=True)

    def _path(self, key):
        # Each task locks only its own journal during Station recovery.
        return self.root / (hashlib.sha256(json.dumps(key).encode()).hexdigest() + ".sqlite3")

    def _initialize(self, key):
        with closing(sqlite3.connect(self._path(key))) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS batches(
                organization TEXT, actor TEXT, project TEXT, task TEXT,
                manifest TEXT NOT NULL, slots TEXT NOT NULL,
                PRIMARY KEY(organization,actor,project,task))""")

    @staticmethod
    def _key(caller, project, task, *, write=True):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", task):
            raise ArtifactError("invalid music task")
        access = CURRENT.get()
        org, user = _id(caller["organization_id"]), _id(caller["user_id"])
        if access and (access.organization, access.user) != (org, user):
            raise ArtifactError("music identity mismatch")
        if not permitted(_id(project), write=write):
            raise ArtifactError("music project unavailable")
        return org, user, project, task

    def stage(self, caller, project, task, records):
        key = self._key(caller, project, task)
        outputs = [r for r in records if approved_track(r)]
        if any(r.project_id != project for r in outputs):
            raise ArtifactError("cross-project output")
        if len({r.artifact_id for r in outputs}) != len(outputs):
            raise ArtifactError("duplicate music output")
        if not outputs:
            return False
        manifest = json.dumps([r.model_dump() for r in outputs], sort_keys=True)
        slots = [{"write_id": _new_id()} for _ in outputs]
        self._initialize(key)
        with closing(sqlite3.connect(self._path(key))) as db, db:
            db.execute("INSERT OR IGNORE INTO batches VALUES(?,?,?,?,?,?)",
                       (*key, manifest, json.dumps(slots)))
            if self._batch(db, key)[0] != manifest:
                raise ArtifactError("music output manifest changed")
        return True

    @staticmethod
    def _batch(db, key):
        row = db.execute("SELECT manifest,slots FROM batches WHERE "
                         "organization=? AND actor=? AND project=? AND task=?", key).fetchone()
        if not row:
            raise ArtifactError("music delivery not found")
        return row[0], json.loads(row[1])

    def snapshot(self, caller, project, task, visible, *, visible_output=False):
        """A list/read never stages historical output or reveals a hidden track."""
        # A historical task has no journal and may predate UUIDv7 identifiers.
        key = caller["organization_id"], caller["user_id"], project, task
        path = self._path(key)
        if visible_output and not path.is_file() and CURRENT.get() and visible:
            # Project authorization belongs to the viewer. The issuer only
            # identifies the immutable journal, never an RPC or a write.
            if not permitted(project):
                return "unavailable", []
            owner = TrackBindings(self.store).output_owner(key[0], project, task)
            if not owner:
                return "unavailable", []
            key = key[0], owner, project, task
            path = self._path(key)
        if not path.is_file():
            return "unavailable", []
        self._key(caller, project, task, write=False)
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            manifest, slots = self._batch(db, key)
        ids = [item["artifact_id"] for item in json.loads(manifest)]
        if not all("receipt" in slot for slot in slots):
            return "archiving", []
        receipts = [slot["receipt"] for native, slot in zip(ids, slots, strict=True) if native in visible]
        return ("completed" if receipts else "unavailable"), receipts

    def resume(self, caller, project, task, client: httpx.Client):
        key = self._key(caller, project, task)
        source = {"kind": "task_output", "service_id": "music", "project_id": project, "run_id": task}
        if not self._path(key).is_file():
            raise ArtifactError("music delivery not found")
        with closing(sqlite3.connect(self._path(key), timeout=30)) as db:
            manifest, slots = self._batch(db, key)
            for index, data in enumerate(json.loads(manifest)):
                if "receipt" in slots[index]:
                    continue
                record = ArtifactRecord.model_validate(data)
                # Serialize overlapping retries. Station also coalesces a lost
                # reservation reply under the original run and output key.
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    _, slots = self._batch(db, key)
                    slot = slots[index]
                    if "receipt" in slot:
                        continue
                    slot["receipt"] = self._publish(client, key, source, index, record, slot["write_id"])
                    # A visible final receipt must already have a resolvable binding.
                    if all("receipt" in entry for entry in slots):
                        TrackBindings(self.store).remember(caller, project, [
                            (entry["receipt"]["artifact_id"], ArtifactRecord.model_validate(item),
                             {"kind": "music_output", "task_id": task})
                            for item, entry in zip(json.loads(manifest), slots, strict=True)
                        ])
                    db.execute("UPDATE batches SET slots=? WHERE organization=? AND actor=? "
                               "AND project=? AND task=?", (json.dumps(slots), *key))
            return [s["receipt"] for s in slots]

    def _publish(self, client, key, source, index, record, write_id):
        org, user, project, _ = key

        def send(method, path, **kwargs):
            headers = {"X-Organization-Id": org, "X-User-Id": user, "X-Project-Id": project,
                       "X-Request-Id": _new_id()}
            if method == "PUT":
                headers["Content-Type"] = record.media_type
            try:
                response = client.request(method, path, headers=headers, follow_redirects=False, **kwargs)
                body = response.json()
            except (httpx.HTTPError, ValueError):
                raise ArtifactError("music delivery interrupted") from None
            if not isinstance(body, dict):
                raise ArtifactError("invalid Station response")
            if response.status_code == 409 and path.endswith("/commit") and body.get("code") == "CONTENT_NOT_READY":
                return None
            if response.status_code != 200:
                raise ArtifactError("Station rejected music delivery")
            return body

        facts = dict(source=source, size=record.size, sha256=record.sha256, mime=record.media_type)
        name_hash = hashlib.sha256(record.filename.encode()).hexdigest()
        upload = send("POST", "/v2/artifacts/generation-originals",
                      json={"output_id": f"{index}:{name_hash}", "upload": dict(facts, write_id=write_id)})
        path = "/v2/artifacts/uploads/" + _id(upload.get("upload_id"))
        if upload.get("content_path") != path + "/content":
            raise ArtifactError("invalid Station upload path")
        artifact = _id(upload.get("artifact_id"))
        version_id = _id(upload.get("version_id"))
        version = send("POST", path + "/commit")
        if version is None:
            actual, payload = self.store.read(record.artifact_id, project)
            if actual != record:
                raise ArtifactError("music output changed")
            send("PUT", path + "/content", content=payload)
            version = send("POST", path + "/commit")
        expected = dict(facts, organization_id=org, created_by=user, artifact_id=artifact, version_id=version_id)
        if not version or any(version.get(k) != v for k, v in expected.items()):
            raise ArtifactError("music receipt mismatch")
        _id(version.get("store_id"))
        return {"artifact_id": "vfa1_" + version_id, "filename": record.filename,
                "media_type": record.media_type, "size": record.size, "sha256": record.sha256}
