"""Durable replay guard for authenticated mix.master requests."""
from contextlib import closing
import hashlib
import json
import sqlite3

from .artifacts import ArtifactNotFound, require_project_id


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def master_once(executor, tasks, caller, **inputs):
    # Direct clients without a verified request identity retain the original
    # synchronous behavior. Equal parameters alone do not imply a replay.
    scope = [(caller or {}).get(key) for key in ("organization_id", "user_id", "request_id")]
    if not all(scope):
        return executor.master(**inputs)
    project = require_project_id(inputs["project_id"])
    key = _digest([project, *scope])
    fingerprint = _digest(inputs)
    store = executor.store
    store.ensure_ready()
    with closing(sqlite3.connect(store.root / "master-requests.sqlite3", timeout=10)) as db:
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS masters "
                       "(key TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, outputs TEXT)")
            owner = db.execute("INSERT OR IGNORE INTO masters VALUES (?, ?, NULL)",
                               (key, fingerprint)).rowcount
            saved, outputs = db.execute("SELECT fingerprint, outputs FROM masters WHERE key=?", (key,)).fetchone()
        if not owner:
            if fingerprint != saved:
                raise ValueError("master request parameters conflict")
            if not outputs:
                raise ValueError("master request already started; reconcile original result")
            records = []
            for identity, digest in json.loads(outputs):
                if tasks.is_artifact_nsfw(identity):
                    raise ArtifactNotFound("artifact does not exist")
                record, _ = store.read(identity, project)
                if record.sha256 != digest or record.operation != "mix.master":
                    raise ArtifactNotFound("master version unavailable")
                records.append(record)
            return records
        # Commit the reservation before calling the mixer. A crash or uncertain
        # response must never cause either alias to issue a second request.
        records = executor.master(**inputs)
        with db:
            db.execute("UPDATE masters SET outputs=? WHERE key=?",
                       (json.dumps([(r.artifact_id, r.sha256) for r in records]), key))
        return records
