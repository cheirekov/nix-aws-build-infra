"""Worker-side HTTPS enrollment, claims and lease renewal."""

import base64
import fcntl
import hashlib
import http.client
import json
import os
import re
import ssl
import tempfile
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from .worker_queue import LocalLease
from .worker_vm import OfflineBuild, _write_deadline, run_local_vm


class CoordinatorRefused(ValueError):
    pass


class WorkerClient:
    def __init__(self, host: str, token: str | None, port: int, ca: Path | None,
                 *, hostname: str = "127.0.0.1"):
        self.host = host
        self.token = token
        self.port = port
        self.hostname = hostname
        self.context = ssl.create_default_context(cafile=str(ca) if ca else None)
        self.context.minimum_version = ssl.TLSVersion.TLSv1_2
        self.session = uuid.uuid4().hex

    @classmethod
    def from_endpoint(cls, endpoint: str, host: str, token: str | None = None,
                      *, ca: Path | None = None):
        url = urlsplit(endpoint)
        if (url.scheme != "https" or not url.hostname or url.username is not None
                or url.path not in ("", "/") or url.query or url.fragment or url.port == 0):
            raise ValueError("Worker endpoint must be an HTTPS origin")
        return cls(host, token, url.port or 443, ca, hostname=url.hostname)

    def enroll(self, invitation: str) -> str:
        reply = self.request("/enroll", invitation=invitation)
        self.token = reply["token"]
        return self.token

    def request(self, route: str, **data) -> dict:
        if route not in ("/enroll", "/claim", "/renew", "/release", "/upload"):
            raise ValueError("Unknown worker route")
        headers = {"Content-Type": "application/json"}
        if route != "/enroll":
            if self.token is None:
                raise CoordinatorRefused("Worker enrollment required")
            headers["Authorization"] = f"Bearer {self.token}"
        # Enrollment can hit a cold Function and consumes a single-use invitation.
        # Keep the lease requests on the shorter timeout for bounded local shutdown.
        timeout = 12 if route == "/enroll" else 3
        connection = http.client.HTTPSConnection(
            self.hostname, self.port, context=self.context, timeout=timeout,
        )
        try:
            connection.request("POST", route, json.dumps(
                data | {"host": self.host, "session": self.session}
            ), headers)
            reply = connection.getresponse()
            if reply.status == 429 or reply.status >= 500:
                raise OSError("Temporary coordinator error")
            if reply.status != 200:
                raise CoordinatorRefused(f"Coordinator rejected {route} ({reply.status})")
            return json.loads(reply.read(8192))
        finally:
            connection.close()


    def upload_nar(self, lease: str, nar: Path) -> str:
        """Upload one raw fixture NAR via its short-lived S3 grant."""
        if not re.fullmatch(r"[0123456789abcdfghijklmnpqrsvwxyz]{32}\.nar", nar.name):
            raise ValueError("Staging NAR must be named after its Nix store hash")
        grant = self.request("/upload", lease=lease, store_hash=nar.stem)
        headers = grant["headers"]
        url = urlsplit(grant["url"])
        if (url.scheme != "https" or not url.hostname or url.username is not None
                or url.fragment or not url.hostname.endswith((".amazonaws.com", ".amazonaws.com.cn"))):
            raise CoordinatorRefused("Coordinator did not return an S3 HTTPS endpoint")
        target = url.path + (f"?{url.query}" if url.query else "")
        with nar.open("rb") as source:
            checksum = base64.b64encode(hashlib.file_digest(source, "sha256").digest()).decode()
            if (checksum != headers["x-amz-checksum-sha256"]
                    or os.fstat(source.fileno()).st_size != int(headers["Content-Length"])
                    or headers["If-None-Match"] != "*"):
                raise CoordinatorRefused("Local NAR does not match the upload grant")
            source.seek(0)
            connection = http.client.HTTPSConnection(url.hostname, url.port, context=self.context, timeout=10)
            try:
                connection.request("PUT", target, body=source, headers=headers)
                with connection.getresponse() as reply:
                    if reply.status not in (200, 412):
                        raise OSError(f"Staging upload returned HTTP {reply.status}")
            finally:
                connection.close()
        return grant["result_ref"]


def enroll_worker(endpoint: str, host: str, credential: Path, invitation: str) -> dict:
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,62}", host):
        raise ValueError("Invalid host identifier")
    if not re.fullmatch(r"[a-f0-9]{64}", invitation):
        raise ValueError("Invalid enrollment invitation")
    if os.path.lexists(credential):
        raise ValueError("Worker credential destination already exists")
    client = WorkerClient.from_endpoint(endpoint, host)
    with tempfile.NamedTemporaryFile(mode="w", dir=credential.parent) as output:
        token = client.enroll(invitation)
        if not re.fullmatch(r"[a-f0-9]{64}", token):
            raise CoordinatorRefused("Coordinator returned an invalid worker credential")
        json.dump({"host": host, "endpoint": endpoint, "token": token}, output)
        output.flush()
        os.fsync(output.fileno())
        os.link(output.name, credential)
    reply = client.request("/claim", ready=False)
    if reply.get("state") != "idle":
        raise CoordinatorRefused("New worker did not remain idle in observe mode")
    return {"host": host, "mode": "observe", "authenticated": True}


def run_contained_lease(client: WorkerClient, job: str, control: Path, nar: Path,
                        *, wait_seconds: float, worker_plan: dict | None = None) -> dict:
    """Keep the coordinator connection outside the network-isolated build container."""
    if not re.fullmatch(r"[a-f0-9]{64}", job) or not 1 <= wait_seconds <= 900:
        raise ValueError("Invalid job identity or wait time")
    expiry = control / "lease-deadline"
    completed = control / "completed"
    stop_at = time.monotonic() + wait_seconds
    with (control / ".worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if any(os.path.lexists(path) for path in (expiry, completed, nar)):
            raise ValueError("The contained worker needs a fresh attempt workspace")
        while time.monotonic() < stop_at:
            started = time.monotonic()
            try:
                grant = client.request("/claim", ready=True)
            except (OSError, http.client.HTTPException):
                time.sleep(2)
                continue
            if grant["state"] == "assigned":
                return _serve_contained_lease(client, grant, job, expiry, completed, nar, started,
                                              stop_at, worker_plan)
            if grant["state"] != "idle":
                return grant
            time.sleep(2)
    return {"state": "no_assignment"}


def _serve_contained_lease(client, grant, job, expiry, completed, nar, started, stop_at, worker_plan):
    lease = grant["lease"]
    release = {"lease": lease, "stopped": True}
    if grant["job"] != job:
        _confirm_stop(client, release)
        raise CoordinatorRefused("The coordinator assigned a different job")
    if grant.get("worker_plan") != worker_plan:
        _confirm_stop(client, release)
        raise CoordinatorRefused("The coordinator assigned a different worker plan")

    def renew_time(reply, request_started):
        ttl = reply["valid_for_seconds"]
        if type(ttl) is not int or not 1 < ttl <= 60:
            raise CoordinatorRefused("Invalid contained worker lease window")
        until = min(stop_at, request_started + ttl - 1)
        _write_deadline(expiry, until)
        return until, request_started + (ttl - 1) / 2

    try:
        until, renew_at = renew_time(grant, started)
    except (OSError, CoordinatorRefused):
        _confirm_stop(client, release)
        raise
    # Keep the lease current until the supervisor has stopped the build
    # container. If this process disappears, its last deadline still applies.
    while not completed.exists() and time.monotonic() < until:
        began = time.monotonic()
        if began >= renew_at:
            try:
                until, renew_at = renew_time(client.request("/renew", lease=lease), began)
            except CoordinatorRefused:
                until = 0
                break
            except (OSError, http.client.HTTPException):
                renew_at = began + 1
        time.sleep(0.25)
    if not completed.exists():
        _write_deadline(expiry, 0)
        # A local expiry alone is not proof of process cleanup. Keep the
        # central slot fenced if the external supervisor cannot confirm it.
        cleanup_by = time.monotonic() + 15
        while not completed.exists() and time.monotonic() < cleanup_by:
            time.sleep(0.25)
        if not completed.exists():
            return {"job": job, "state": "cleanup_pending"}
        until = 0
    try:
        if completed.read_text().strip() == "success" and time.monotonic() < until:
            release["result_ref"] = client.upload_nar(lease, nar)
    finally:
        _write_deadline(expiry, 0)
        released = _confirm_stop(client, release)
    return {"job": job, "state": released["state"]}


def run_worker_fixture(client: WorkerClient, source: Path, digest: str, workspace: Path,
                       limits, sample, *, use_kvm: bool = True, stage_result=None,
                       build_request=None) -> dict:
    """Run the operator-supplied offline fixture under a renewable lease."""
    if build_request is not None and stage_result is not None:
        raise ValueError("Select either a VM build request or the fixture staging callback")
    with (workspace / ".worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return _run_fixture(client, source, digest, workspace, limits, sample, use_kvm,
                            stage_result, build_request)


def _run_fixture(client, source, digest, workspace, limits, sample, use_kvm, stage_result, build_request):
    started = time.monotonic()
    observed = sample()
    grant = client.request("/claim", ready=(observed.services_healthy
                           and not observed.under_pressure and not observed.memory_critical))
    if grant["state"] != "assigned":
        return grant
    valid = LocalLease(clock=time.monotonic)
    lease = grant["lease"]
    renew_at = started
    denied = False

    def accept(ttl: int, began: float) -> None:
        nonlocal renew_at
        # A rounded epoch TTL from the coordinator can overestimate by under a second.
        valid.accept(ttl - 1, request_started=began)
        renew_at = began + max(1, (ttl - 1) / 2)

    accept(grant["valid_for_seconds"], started)

    def lease_valid() -> bool:
        nonlocal denied, renew_at
        if denied or not valid():
            return False
        now = time.monotonic()
        if now >= renew_at:
            try:
                renewed = client.request("/renew", lease=lease)
            except CoordinatorRefused:
                denied = True
            except (OSError, http.client.HTTPException):
                renew_at = now + 1
            else:
                accept(renewed["valid_for_seconds"], now)
        return not denied and valid()

    if build_request is not None:
        build = build_request(grant)
        if not isinstance(build, OfflineBuild):
            raise ValueError("Worker requires an approved offline build request")
        store_hash = Path(build.expected_output).name.split("-", 1)[0]
        if (build.result.name != f"{store_hash}.nar"
                or not build.result.parent.resolve().is_relative_to(workspace.resolve())):
            raise ValueError("VM result must be staged inside the worker workspace under its store hash")
    else:
        build = None
    # run_local_vm returns only after its transient unit has been stopped.
    # An exception leaves the lease for explicit cleanup recovery.
    code = run_local_vm(source, digest, workspace, limits, sample, lease_valid, use_kvm=use_kvm,
                        lease_deadline=lambda: valid.deadline, build=build)
    release = {"lease": lease, "stopped": True}
    try:
        if code == 0 and (build is not None or stage_result is not None) and lease_valid():
            if build is not None:
                # The delegated upload grant independently pins its size and NAR hash.
                release["result_ref"] = client.upload_nar(lease, build.result)
            else:
                release["result_ref"] = stage_result(grant)
    finally:
        released = _confirm_stop(client, release)
    return {"job": grant["job"], "exit_code": code, "release": released}


def _confirm_stop(client, release):
    for delay in (0.25, 1):
        try:
            return client.request("/release", **release)
        except (OSError, http.client.HTTPException):
            time.sleep(delay)
    return client.request("/release", **release)
