"""Local durable coordinator for worker enrollment and pull leases."""

import hashlib
import re
import secrets
import time
from collections.abc import Callable
from contextlib import closing, contextmanager
from pathlib import Path

from .worker_onboarding import _invitation_db

_SCHEMA = """
CREATE TABLE IF NOT EXISTS workers (
    host TEXT PRIMARY KEY, system TEXT NOT NULL, project TEXT NOT NULL,
    token_digest TEXT NOT NULL UNIQUE,
    mode TEXT NOT NULL CHECK(mode IN ('observe', 'enabled', 'draining', 'disabled', 'revoked'))
);
CREATE TABLE IF NOT EXISTS jobs (
    job TEXT PRIMARY KEY, project TEXT NOT NULL, system TEXT NOT NULL, target TEXT NOT NULL,
    deadline INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'queued', result_ref TEXT
);
CREATE TABLE IF NOT EXISTS attempts (
    lease TEXT PRIMARY KEY, host TEXT NOT NULL REFERENCES workers(host),
    job TEXT NOT NULL REFERENCES jobs(job), session TEXT NOT NULL, expires_at INTEGER NOT NULL,
    released INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS active_host ON attempts(host) WHERE released = 0;
CREATE UNIQUE INDEX IF NOT EXISTS active_job ON attempts(job) WHERE released = 0;
"""
_SYSTEMS = {"x86_64-linux", "aarch64-linux"}


class WorkerQueueError(ValueError):
    """Request cannot be applied in the current coordinator state."""


def _key(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", value):
        raise WorkerQueueError("Invalid identifier")
    return value


def _digest(token: str) -> str:
    if not isinstance(token, str) or not 1 <= len(token) <= 128:
        raise WorkerQueueError("Invalid credential")
    return hashlib.sha256(token.encode()).hexdigest()


class WorkerQueue:
    def __init__(self, path: Path, *, lease_seconds: int = 60,
                 clock: Callable[[], float] = time.time):
        if not 1 <= lease_seconds <= 300:
            raise WorkerQueueError("Lease duration is outside bounds")
        self.path = path
        self.lease_seconds = lease_seconds
        self.clock = clock
        with closing(_invitation_db(path)) as db:
            db.executescript(_SCHEMA)

    @contextmanager
    def _transaction(self):
        with closing(_invitation_db(self.path)) as db, db:
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("BEGIN IMMEDIATE")
            yield db

    def enroll(self, host: str, invitation: str, system: str, project: str) -> str:
        _key(host)
        _key(project)
        if system not in _SYSTEMS:
            raise WorkerQueueError("Unsupported system")
        token = secrets.token_urlsafe(32)
        with self._transaction() as db:
            if db.execute("SELECT 1 FROM workers WHERE host = ?", (host,)).fetchone():
                raise WorkerQueueError("Host is already registered")
            if db.execute(
                "DELETE FROM invitations WHERE digest=? AND host=? AND expires_at>?",
                (_digest(invitation), host, int(self.clock())),
            ).rowcount != 1:
                raise WorkerQueueError("Invitation invalid or expired")
            db.execute("INSERT INTO workers VALUES (?, ?, ?, ?, 'observe')",
                       (host, system, project, _digest(token)))
        return token

    def set_mode(self, host: str, mode: str, *, project: str | None = None) -> None:
        if mode not in {"observe", "enabled", "draining", "disabled", "revoked"}:
            raise WorkerQueueError("Invalid worker mode")
        with self._transaction() as db:
            worker = db.execute("SELECT project, mode FROM workers WHERE host=?", (host,)).fetchone()
            if worker is None or worker[1] == "revoked":
                raise WorkerQueueError("Worker unavailable")
            if mode == "enabled" and project != worker[0]:
                raise WorkerQueueError("Enablement requires the approved project")
            active = db.execute("SELECT 1 FROM attempts WHERE host=? AND released=0", (host,)).fetchone()
            if mode in {"disabled", "draining"}:
                mode = "draining" if active else "disabled"
            db.execute("UPDATE workers SET mode=? WHERE host=?", (mode, host))

    def enqueue(self, job: str, project: str, system: str, target: str, deadline: int) -> None:
        _key(job)
        _key(project)
        if (system not in _SYSTEMS or not isinstance(target, str) or not target
                or len(target) > 160 or type(deadline) is not int):
            raise WorkerQueueError("Invalid job")
        with self._transaction() as db:
            data = (project, system, target, deadline)
            existing = db.execute("SELECT project,system,target,deadline FROM jobs WHERE job=?",
                                  (job,)).fetchone()
            if existing is not None:
                if existing != data:
                    raise WorkerQueueError("Job identity already has different inputs")
                return
            if deadline <= int(self.clock()):
                raise WorkerQueueError("Job deadline has passed")
            db.execute("INSERT INTO jobs(job,project,system,target,deadline) VALUES (?,?,?,?,?)",
                       (job, *data))

    @staticmethod
    def _worker(db, host, token):
        row = db.execute("SELECT project,system,mode FROM workers WHERE host=? AND token_digest=?",
                         (host, _digest(token))).fetchone()
        if row is None:
            raise WorkerQueueError("Worker authentication failed")
        return row

    def claim(self, host: str, token: str, session: str, *, ready: bool) -> dict:
        _key(session)
        if type(ready) is not bool:
            raise WorkerQueueError("Readiness must be boolean")
        with self._transaction() as db:
            project, system, mode = self._worker(db, host, token)
            now = int(self.clock())
            active = db.execute(
                "SELECT a.lease,a.session,a.expires_at,j.job,j.target FROM attempts a "
                "JOIN jobs j USING(job) WHERE a.host=? AND a.released=0", (host,),
            ).fetchone()
            if active is not None:
                lease, owner, expires, job, target = active
                if session != owner or expires <= now or mode not in {"enabled", "draining"} or not ready:
                    # The authenticated host can recover the handle for cleanup only.
                    return {"state": "cleanup_required", "lease": lease}
                return {"state": "assigned", "lease": lease, "job": job, "target": target,
                        "valid_for_seconds": expires - now}
            if mode != "enabled" or not ready:
                return {"state": "idle"}
            entry = db.execute(
                "SELECT job,target,deadline FROM jobs WHERE state='queued' AND project=? "
                "AND system=? AND deadline>? ORDER BY rowid LIMIT 1", (project, system, now),
            ).fetchone()
            if entry is None:
                return {"state": "idle"}
            job, target, deadline = entry
            lease = secrets.token_hex(24)
            expires = min(deadline, now + self.lease_seconds)
            db.execute("INSERT INTO attempts VALUES (?,?,?,?,?,0)",
                       (lease, host, job, session, expires))
            db.execute("UPDATE jobs SET state='assigned' WHERE job=?", (job,))
            return {"state": "assigned", "lease": lease, "job": job, "target": target,
                    "valid_for_seconds": expires - now}

    def renew(self, host: str, token: str, lease: str, session: str) -> int:
        with self._transaction() as db:
            _, _, mode = self._worker(db, host, token)
            now = int(self.clock())
            row = db.execute(
                "SELECT a.expires_at,j.deadline FROM attempts a JOIN jobs j USING(job) "
                "WHERE a.host=? AND a.lease=? AND a.session=? AND a.released=0",
                (host, lease, session),
            ).fetchone()
            if mode not in {"enabled", "draining"} or row is None or row[0] <= now:
                raise WorkerQueueError("Lease cannot be renewed")
            expires = min(row[1], now + self.lease_seconds)
            db.execute("UPDATE attempts SET expires_at=? WHERE lease=?", (expires, lease))
            return expires - now

    def release(self, host: str, token: str, lease: str, *, stopped: bool,
                session: str | None = None, result_ref: str | None = None) -> dict:
        if stopped is not True:
            raise WorkerQueueError("Worker stop must be confirmed")
        with self._transaction() as db:
            _, _, mode = self._worker(db, host, token)
            row = db.execute(
                "SELECT a.job,a.expires_at,a.released,j.deadline,a.session FROM attempts a "
                "JOIN jobs j USING(job) WHERE a.host=? AND a.lease=?", (host, lease),
            ).fetchone()
            if row is None:
                raise WorkerQueueError("Lease does not belong to worker")
            job, expires, released, deadline, owner = row
            if released:
                return {"state": "released"}
            now = int(self.clock())
            if owner != session and expires > now and mode in {"enabled", "draining"}:
                raise WorkerQueueError("An active lease must be released by its owning session")
            accepted = (result_ref is not None and owner == session and expires > now
                        and mode in {"enabled", "draining"})
            if accepted:
                _key(result_ref)
            state = "staged" if accepted else ("queued" if deadline > now else "expired")
            db.execute("UPDATE attempts SET released=1 WHERE lease=?", (lease,))
            db.execute("UPDATE jobs SET state=?,result_ref=? WHERE job=?",
                       (state, result_ref if accepted else None, job))
            if mode == "draining":
                db.execute("UPDATE workers SET mode='disabled' WHERE host=?", (host,))
            return {"state": state}


class LocalLease:
    """A parent VM controller can use this as its lease-valid callback."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._expires = 0.0

    def accept(self, valid_for_seconds: int, *, request_started: float) -> None:
        self._expires = request_started + max(0, valid_for_seconds)

    def __call__(self) -> bool:
        return self._clock() < self._expires

    @property
    def deadline(self) -> float:
        return self._expires
