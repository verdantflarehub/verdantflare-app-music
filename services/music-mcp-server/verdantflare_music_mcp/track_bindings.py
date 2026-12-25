"""Private mapping between fixed versions and reviewed, project-scoped tracks."""
from __future__ import annotations

from contextlib import closing
from contextvars import ContextVar
import json
import re
import sqlite3

from .access import CURRENT, permitted
from .artifacts import ArtifactError, ArtifactNotFound

FIXED_INPUTS = ContextVar("music_fixed_inputs", default=None)
FIXED = re.compile(r"vfa1_[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
_SINGLE = frozenset({
    "audio_asset_id", "instrumental_asset_id", "vocal_asset_id", "female_asset_id",
    "male_asset_id", "voice_prefix_asset_id", "backing_vocal_asset_id", "carrier_asset_id",
})
_MULTI = frozenset({"audio_asset_ids", "additional_vocal_asset_ids"})


class TrackBindings:
    def __init__(self, store):
        self.store = store
        self.path = store.root / "track-bindings.sqlite3"

    @staticmethod
    def _key(caller, project, fixed):
        if not isinstance(fixed, str) or not FIXED.fullmatch(fixed):
            raise ValueError("audio inputs require a fixed artifact_id")
        access = CURRENT.get()
        org, user = caller["organization_id"], caller["user_id"]
        if not org or not user or not project or (access and (org, user) != (access.organization, access.user)):
            raise ArtifactNotFound("track unavailable")
        return org, user, project, fixed

    def remember(self, caller, project, items):
        with closing(sqlite3.connect(self.path, timeout=15)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS tracks(
                org TEXT, actor TEXT, project TEXT, fixed TEXT, native TEXT NOT NULL,
                digest TEXT NOT NULL, filename TEXT NOT NULL, source TEXT NOT NULL,
                PRIMARY KEY(org,actor,project,fixed))""")
            for fixed, record, source in items:
                key = self._key(caller, project, fixed)
                if record.project_id != project:
                    raise ArtifactError("track belongs to another project")
                values = record.artifact_id, record.sha256, record.filename, json.dumps(source, sort_keys=True)
                db.execute("INSERT OR IGNORE INTO tracks VALUES(?,?,?,?,?,?,?,?)", (*key, *values))
                existing = self._lookup(db, key)
                if existing[:2] != values[:2]:
                    raise ArtifactError("track binding conflict")
                # A deliberate rebind can replace an obsolete revision locator.
                if existing[3] != values[3] and source["kind"] != "music_output":
                    db.execute("UPDATE tracks SET source=? WHERE org=? AND actor=? AND project=? AND fixed=?",
                               (values[3], *key))

    @staticmethod
    def _lookup(db, key):
        row = db.execute("SELECT native,digest,filename,source FROM tracks WHERE "
                         "org=? AND actor=? AND project=? AND fixed=?", key).fetchone()
        if not row:
            raise ArtifactNotFound("track unavailable")
        return row

    def resolve(self, caller, project, fixed, tasks, importer):
        key = self._key(caller, project, fixed)
        if not self.path.is_file() or not permitted(project, write=True):
            raise ArtifactNotFound("track unavailable")
        with closing(sqlite3.connect(self.path)) as db:
            native, digest, filename, encoded = self._lookup(db, key)
        source = json.loads(encoded)
        if tasks.is_artifact_nsfw(native) or tasks.is_artifact_nsfw(fixed):
            raise ArtifactNotFound("track unavailable")
        if source["kind"] == "music_output":
            task = tasks.get_task(source["task_id"], include_nsfw=False, include_ui_fields=False)
            if task["project_id"] != project or not any(
                a["artifact_id"] == native and a.get("sha256") == digest for a in task["artifacts"]
            ):
                raise ArtifactNotFound("track unavailable")
            try:
                record, _ = self.store.read(native, project)
            except ArtifactNotFound:
                record = importer.restore_output(self.store, caller, project, fixed, task, native, digest, filename)
        else:
            record, _, _ = importer.import_audio(
                self.store, caller=caller, project_id=project, filename=filename,
                expected_sha256=digest, source=source, artifact_id=fixed,
            )
        if record.artifact_id != native or record.sha256 != digest:
            raise ArtifactError("track identity mismatch")
        return native


def resolve_arguments(arguments, resolve, bindings):
    """Resolve only audio slots. Scores, lyric reports and plan IDs are not audio."""
    parsed = dict(arguments)
    seen = {}

    def one(fixed):
        if not isinstance(fixed, str) or not FIXED.fullmatch(fixed):
            raise ValueError("audio inputs require a fixed artifact_id")
        if fixed not in seen:
            seen[fixed] = resolve(arguments.get("project_id"), fixed)
            bindings[seen[fixed]] = fixed
        return seen[fixed]

    for name in _SINGLE.intersection(arguments):
        if arguments[name] is not None:
            parsed[name] = one(arguments[name])
    for name in _MULTI.intersection(arguments):
        values = arguments[name]
        if values is not None:
            if not isinstance(values, list) or len(values) > 20:
                raise ValueError("invalid audio input list")
            parsed[name] = [one(value) for value in values]
    return parsed


def operator_arguments(arguments):
    # Local DSP uses server-native IDs. Independent MCP operators receive
    # only the exact versions checked for this call.
    bindings = FIXED_INPUTS.get()
    if bindings is None:
        return arguments
    out = dict(arguments)
    for name in _SINGLE.intersection(arguments):
        if arguments[name] is not None:
            out[name] = bindings[arguments[name]]
    for name in _MULTI.intersection(arguments):
        if arguments[name] is not None:
            out[name] = [bindings[value] for value in arguments[name]]
    return out
