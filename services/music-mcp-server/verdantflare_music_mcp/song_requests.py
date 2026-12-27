"""Actor/project-bound song receipts. A missing response never causes a second dispatch."""
from contextlib import closing
from contextvars import ContextVar, copy_context
import uuid
import hashlib
import json
import re
import sqlite3
import threading
import time

from .artifacts import require_project_id

DISPATCH = ContextVar("music3_dispatch", default=None)

LIMITS = {
    "candidate_number": (1, 99), "seed": (0, 2147483647),
    # The creation surface is narrower than the legacy 1..300 s transport.
    "max_duration_seconds": (15, 200),
}
TEXT_LIMITS = {"lyrics": 5000, "instructions": 1000}


def capabilities(configured):
    return {"engine": "music3", "channel": "local", "operation": "music.generate",
            "accepting": configured, "recovery": "request_id", "text_limits": TEXT_LIMITS,
            "bounds": {k: {"minimum": a, "maximum": b} for k, (a, b) in LIMITS.items()}}


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def valid_request_id(request):
    return isinstance(request, str) and bool(re.fullmatch(
        r"[a-f0-9]{8}-[a-f0-9]{4}-[47][a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}", request))


def receipt(store, caller, project, request, *, params=None, generate=None, allow_recovery=False):
    project = require_project_id(project)
    owner = [(caller or {}).get(k) for k in ("organization_id", "user_id")]
    if not all(owner) or not valid_request_id(request):
        raise ValueError("invalid song request")
    if params is not None:
        for name, limit in TEXT_LIMITS.items():
            if not params[name].strip() or len(params[name]) > limit:
                raise ValueError("invalid song text")
        for name, (low, high) in LIMITS.items():
            if not low <= params[name] <= high:
                raise ValueError("invalid song parameter")
    store.ensure_ready()
    path = store.root / "song-requests.sqlite3"
    key = _digest([*owner, project, request])
    reservation = _digest([project, params])
    start = False
    with closing(sqlite3.connect(path, timeout=10)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS songs "
                   "(id TEXT PRIMARY KEY, params TEXT, started REAL, status TEXT, task TEXT)")
        if params is not None:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS dispatches (id TEXT PRIMARY KEY, nonce TEXT NOT NULL)")
            if not db.execute("SELECT 1 FROM songs WHERE id=?", (key,)).fetchone():
                if db.execute("SELECT 1 FROM songs WHERE status='running' AND started>? LIMIT 1",
                              (time.time()-1800,)).fetchone():
                    return {"project_id": project, "request_id": request, "operation": "music.generate",
                            "status": "busy", "task_id": None}
                db.execute("INSERT INTO songs VALUES (?,?,?,'running',NULL)", (key, reservation, time.time()))
                db.execute("INSERT INTO dispatches VALUES (?,?)", (key, uuid.uuid4().hex))
                start = True
            dispatch = db.execute("SELECT nonce FROM dispatches WHERE id=?", (key,)).fetchone()
        row = db.execute("SELECT params,started,status,task FROM songs WHERE id=?", (key,)).fetchone()
    if not row:
        return {"project_id": project, "request_id": request, "status": "not_found"}
    saved, created, status, task = row
    if params is not None and saved != reservation:
        raise ValueError("song request conflict")

    # Only a matching resubmission can recover a lost reply. Never re-dispatch.
    recover = params is not None and not start and dispatch and (
        status == "unknown" or (status == "running" and time.time() - created > 1800)
    )

    def run():
        # The row is committed before starting the worker, even across process restarts.
        state, task_id = "unknown", None
        try:
            DISPATCH.set((dispatch[0], bool(recover)))
            reply = generate(project_id=project, **params)
            result = reply.structured_content or {}
            if reply.is_error and result.get("error_code") == "APP_STOPPED":
                state = "failed"
            elif not reply.is_error and result.get("project_id") == project and result.get("operation") == "music.generate":
                if result.get("task_id") and result.get("status") in {"archiving", "completed"}:
                    state, task_id = result["status"], result["task_id"]
                else:
                    state, task_id = _standalone_result(store, project, result)

        except Exception:
            # Transport failure / missing output is not proof that the operator did not run.
            state = "unknown"
        with closing(sqlite3.connect(path, timeout=10)) as db, db:
            db.execute("UPDATE songs SET status=?,task=? WHERE id=? AND status IN ('running','unknown')", (state, task_id, key))

    if recover and allow_recovery:
        copy_context().run(run)
        with closing(sqlite3.connect(path, timeout=10)) as db:
            status, task = db.execute("SELECT status,task FROM songs WHERE id=?", (key,)).fetchone()
    if start:
        context = copy_context()
        threading.Thread(target=context.run, args=(run,), daemon=True, name="music-song").start()
    if status == "running" and time.time() - created > 1800:
        status = "unknown"
    return {"project_id": project, "request_id": request, "operation": "music.generate",
            "status": status, "task_id": task}


def _standalone_result(store, project, result):
    [item] = result["artifacts"]
    version = item["artifact_id"]
    record, _ = store.read(version, project)
    if record.sha256 == item["sha256"] and record.operation == "music.generate":
        return "completed", "task_" + hashlib.sha256(version.encode()).hexdigest()[:12]
    return "unknown", None
