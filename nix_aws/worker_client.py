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

from .worker_bundle import (
    GIT_PROTOCOL,
    PUBLIC_GIT_TTL_LIMIT,
    PUBLIC_RESULT_SEGMENT_THRESHOLD,
    git_plan_bytes,
    result_parts,
)
from .worker_queue import LocalLease
from .worker_vm import OfflineBuild, _write_deadline, run_local_vm


class CoordinatorRefused(ValueError):
    pass


class LeaseExpired(CoordinatorRefused):
    """The last confirmed lease ended before the coordinator renewed it."""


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
        if route not in ("/enroll", "/claim", "/renew", "/release", "/upload", "/closure-inputs", "/closure-result"):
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
        with nar.open("rb") as source:
            self._put_artifact(grant, source)
        return grant["result_ref"]

    def upload_closure(self, lease: str, archive: Path, heartbeat=None) -> dict:
        with archive.open("rb") as source:
            size = os.fstat(source.fileno()).st_size
            if heartbeat is not None and size > PUBLIC_RESULT_SEGMENT_THRESHOLD:
                return self._upload_closure_parts(lease, source, size, heartbeat)
            digest = hashlib.sha256()
            while chunk := source.read(2**20):
                if heartbeat is not None:
                    heartbeat()
                digest.update(chunk)
            source.seek(0)
            result = {"size": os.fstat(source.fileno()).st_size, "sha256": digest.hexdigest()}
            grant = self._closure_grant(lease, heartbeat, result=result)
            try:
                self._put_artifact(grant, source, result["sha256"], heartbeat=heartbeat)
            except (OSError, http.client.HTTPException):
                if heartbeat is None:
                    raise
                # The previous PUT may already have reached S3. Use a fresh
                # grant for the same immutable object and let release check it.
                heartbeat()
                renewed = self._closure_grant(lease, heartbeat, result=result)
                if renewed["result_ref"] != grant["result_ref"]:
                    raise CoordinatorRefused("Renewed upload grant changed the result reference")
                self._put_artifact(renewed, source, result["sha256"], heartbeat=heartbeat)
        return {"result_ref": grant["result_ref"], "result": result}

    def _closure_grant(self, lease, heartbeat, **fields):
        for attempt in range(10):
            try:
                return self.request("/closure-result", lease=lease, **fields)
            except (OSError, http.client.HTTPException):
                if heartbeat is None or attempt == 9:
                    raise
                time.sleep(1)
                heartbeat()  # Stops the retries when the lease has expired.

    def _upload_closure_parts(self, lease, source, size, heartbeat):
        whole = hashlib.sha256()
        parts = []
        for _, _, length in result_parts(size):
            segment = hashlib.sha256()
            while length:
                heartbeat()
                data = source.read(min(length, 2**20))
                if not data:
                    raise CoordinatorRefused("Closure archive was truncated")
                segment.update(data)
                whole.update(data)
                length -= len(data)
            parts.append(segment.hexdigest())
        receipt = {"size": size, "sha256": whole.hexdigest(), "parts": parts}
        for index, offset, length in result_parts(size):
            for attempt in range(3):
                heartbeat()
                grant = self._closure_grant(lease, heartbeat, result=receipt, part=index)
                if grant["result_ref"] != lease:
                    raise CoordinatorRefused("Upload grant does not belong to the current lease")
                try:
                    self._put_artifact(grant, source, parts[index], heartbeat=heartbeat, span=(offset, length))
                    break
                except (OSError, http.client.HTTPException):
                    if attempt == 2:
                        raise
                    time.sleep(attempt + 1)
        return {"result_ref": lease, "result": receipt}

    def _put_artifact(self, grant, source, sha256=None, *, heartbeat=None, span=None):
        headers = grant["headers"]
        connection, target = self._s3_connection(grant["url"])
        try:
            digest = bytes.fromhex(sha256) if sha256 else hashlib.file_digest(source, "sha256").digest()
            checksum = base64.b64encode(digest).decode()
            offset, size = span or (0, os.fstat(source.fileno()).st_size)
            if (checksum != headers["x-amz-checksum-sha256"]
                    or size != int(headers["Content-Length"])
                    or headers["If-None-Match"] != "*"):
                raise CoordinatorRefused("Local result does not match the upload grant")
            source.seek(offset)

            def stream():
                remaining = size
                while remaining:
                    heartbeat()
                    chunk = source.read(min(remaining, 2**20))
                    if not chunk:
                        raise CoordinatorRefused("Closure archive was truncated")
                    remaining -= len(chunk)
                    yield chunk

            connection.request("PUT", target, body=source if heartbeat is None else stream(), headers=headers)
            with connection.getresponse() as reply:
                if reply.status not in (200, 412):
                    raise OSError(f"Staging upload returned HTTP {reply.status}")
        finally:
            connection.close()

    def _s3_connection(self, grant_url):
        url = urlsplit(grant_url)
        if (url.scheme != "https" or not url.hostname or url.username is not None
                or url.port not in (None, 443) or url.fragment
                or not url.hostname.endswith((".amazonaws.com", ".amazonaws.com.cn"))):
            raise CoordinatorRefused("Coordinator did not return an S3 HTTPS endpoint")
        target = url.path + (f"?{url.query}" if url.query else "")
        return http.client.HTTPSConnection(url.hostname, context=self.context, timeout=10), target

    def download_closure_inputs(self, lease, plan, control, heartbeat):
        for field, filename, sha256, limit, exact in (
            ("plan", "plan.json", plan["expression_sha256"], 8192, False),
            ("inputs", "inputs.export", plan["input_sha256"], plan["input_bytes"], True),
        ):
            heartbeat()
            grant = self.request("/closure-inputs", lease=lease)
            connection, target = self._s3_connection(grant[field])
            try:
                connection.request("GET", target)
                with connection.getresponse() as reply, tempfile.NamedTemporaryFile(dir=control) as file:
                    length = int(reply.getheader("Content-Length", "0"))
                    if reply.status != 200 or not 1 <= length <= limit or (exact and length != limit):
                        raise CoordinatorRefused("Input transfer disagrees with the approved length")
                    digest = hashlib.sha256()
                    remaining = length
                    while remaining:
                        heartbeat()
                        chunk = reply.read(min(remaining, 2**20))
                        if not chunk:
                            raise OSError("Input transfer ended early")
                        digest.update(chunk)
                        file.write(chunk)
                        remaining -= len(chunk)
                    if digest.hexdigest() != sha256:
                        raise CoordinatorRefused("Input transfer disagrees with the approved digest")
                    file.flush()
                    os.link(file.name, control / filename)
            finally:
                connection.close()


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


IDLE_POLL_SECONDS = 15


def _console_progress(console: Path) -> dict[str, int]:
    try:
        with console.open("rb") as stream:
            length = stream.seek(0, os.SEEK_END)
            stream.seek(max(0, length - 65536))
            tail = stream.read(65536)
    except FileNotFoundError:
        return {}
    counts = (
        int(done) for done, total in re.findall(rb"> \[(\d{1,8})/(\d{1,8})\] [A-Z][A-Z0-9_+]* ", tail)
        if 1 <= int(done) <= int(total) <= 10_000_000
    )
    progress = {"log_bytes": min(length, 64 * 1024**2)}
    if (ninja := max(counts, default=None)) is not None:
        progress["ninja"] = ninja
    return progress


def run_contained_lease(client: WorkerClient, job: str | None, control: Path, nar: Path,
                        *, wait_seconds: float, worker_plan: dict | None = None, public_git: bool = False,
                        console: Path | None = None, capacity: dict | None = None,
                        recover_expired: bool = False, idle_seconds: float | None = None) -> dict:
    """Keep the coordinator connection outside the network-isolated build container.

    A persistent worker passes idle_seconds. It then waits for any approved job,
    and the wait does not shorten the window of the job it receives.
    """
    if public_git and worker_plan is not None:
        raise ValueError("Select public Git pickup or a locally pinned worker plan")
    protocol = GIT_PROTOCOL if public_git else (worker_plan or {}).get("protocol")
    is_closure = protocol in ("offline-closure-v1", GIT_PROTOCOL)
    wait_limit = PUBLIC_GIT_TTL_LIMIT if protocol == GIT_PROTOCOL else 1800 if is_closure else 900
    if ((job is None and not public_git) or (job is not None and not re.fullmatch(r"[a-f0-9]{64}", job))
            or not 1 <= wait_seconds <= wait_limit
            or (idle_seconds is not None and (job is not None or not 1 <= idle_seconds <= 86400))):
        raise ValueError("Invalid job identity or wait time")
    expiry = control / "lease-deadline"
    completed = control / "completed"
    not_ready = control / "not-ready"
    poll_seconds = 2 if idle_seconds is None else IDLE_POLL_SECONDS
    stop_at = time.monotonic() + (wait_seconds if idle_seconds is None else idle_seconds)
    with (control / ".worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if any(os.path.lexists(path) for path in (expiry, completed, nar, control / "plan.json", control / "inputs.export")):
            raise ValueError("The contained worker needs a fresh attempt workspace")
        while time.monotonic() < stop_at:
            started = time.monotonic()
            try:
                request = {"protocol": protocol} if is_closure else {}
                if public_git and console is not None:
                    request["adaptive"] = True
                    if capacity is not None:
                        request["capacity"] = capacity
                if is_closure and job is not None:
                    request["job"] = job
                # The host supervisor withholds readiness while other services
                # need the memory or disk that a guest would take.
                grant = client.request("/claim", ready=not not_ready.exists(), **request)
            except (OSError, http.client.HTTPException):
                time.sleep(poll_seconds)
                continue
            if grant["state"] == "assigned":
                if public_git:
                    worker_plan = grant.get("worker_plan")
                if idle_seconds is not None:
                    stop_at = started + wait_seconds
                return _serve_contained_lease(client, grant, job, expiry, completed, nar, started,
                                              stop_at, worker_plan, protocol, console)
            if grant["state"] == "cleanup_required" and recover_expired:
                if grant.get("recoverable") is True:
                    released = _confirm_stop(client, {
                        "lease": grant["lease"], "stopped": True, "recover_expired": True,
                    })
                    if released["state"] != "queued" and grant.get("job") == job:
                        return {"state": "recovered_cleanup", "previous_state": released["state"]}
                    continue
            elif grant["state"] != "idle":
                return grant
            time.sleep(poll_seconds)
    return {"state": "no_assignment"}


def _serve_contained_lease(client, grant, job, expiry, completed, nar, started, stop_at, worker_plan, protocol,
                           console=None):
    lease = grant["lease"]
    release = {"lease": lease, "stopped": True}
    assigned = grant.get("job")
    if (not isinstance(assigned, str) or not re.fullmatch(r"[a-f0-9]{64}", assigned)
            or (job is not None and assigned != job)):
        _confirm_stop(client, release)
        raise CoordinatorRefused("The coordinator assigned a different job")
    if grant.get("worker_plan") != worker_plan:
        _confirm_stop(client, release)
        raise CoordinatorRefused("The coordinator assigned a different worker plan")

    is_closure = protocol in ("offline-closure-v1", GIT_PROTOCOL)
    ready = False
    adaptive = grant.get("adaptive") is True
    drain_reason = None

    def renew_request():
        nonlocal drain_reason
        fields = {}
        if adaptive:
            result_ready = completed.exists() and completed.read_text().strip() == "success"
            observation = {"result_ready": result_ready}
            if console is not None:
                observation.update(_console_progress(console))
            fields["observation"] = observation
        reply = client.request("/renew", lease=lease, **fields)
        if (adaptive and drain_reason is None
                and (reason := reply.get("drain_reason")) in ("build_deadline", "progress_unverified", "cancelled")):
            pending = expiry.with_name(".drain-reason")
            pending.write_text(reason)
            pending.replace(expiry.with_name("drain-reason"))
            drain_reason = reason
        return reply

    def renew_time(reply, request_started):
        ttl = reply["valid_for_seconds"]
        if type(ttl) is not int or not 1 < ttl <= 60:
            raise CoordinatorRefused("Invalid contained worker lease window")
        until = min(stop_at, request_started + ttl - 1)
        if ready:
            _write_deadline(expiry, until)
        return until, request_started + (ttl - 1) / 2

    def heartbeat():
        nonlocal until, renew_at, drain_reason
        if adaptive and expiry.with_name("host-pressure").exists():
            drain_reason = "host_pressure"
            raise CoordinatorRefused("Host services require the worker to stop transferring")
        began = time.monotonic()
        if renew_at <= began < until:
            try:
                until, renew_at = renew_time(renew_request(), began)
            except (OSError, http.client.HTTPException):
                renew_at = began + 1  # The confirmed lease still applies.
        if time.monotonic() >= until:
            raise LeaseExpired("Contained worker lease expired")
        if drain_reason:
            raise CoordinatorRefused("Coordinator requested drain before publication")

    try:
        until, renew_at = renew_time(grant, started)
        if protocol == GIT_PROTOCOL:
            if not isinstance(worker_plan, dict) or "expression_sha256" not in worker_plan:
                raise CoordinatorRefused("The coordinator omitted the approved public Git plan digest")
            plan = git_plan_bytes(worker_plan)
            with (expiry.parent / "plan.json").open("xb") as file:
                file.write(plan)
            if "resources" in grant:
                with (expiry.parent / "resources.json").open("x") as file:
                    json.dump(grant["resources"], file)
            expiry.with_name("job").write_text(assigned + "\n")
            if grant.get("delivery_only") is True:
                expiry.with_name("delivery-only").touch()
        elif is_closure:
            client.download_closure_inputs(lease, worker_plan, expiry.parent, heartbeat)
            heartbeat()
        _write_deadline(expiry, until)
        ready = True
    except (OSError, ValueError, KeyError, http.client.HTTPException):
        # The supervisor starts only after this broker writes lease-deadline.
        _confirm_stop(client, release)
        raise
    # Keep the lease current until the supervisor has stopped the build
    # container. If this process disappears, its last deadline still applies.
    while not completed.exists() and time.monotonic() < until:
        began = time.monotonic()
        if began >= renew_at:
            try:
                until, renew_at = renew_time(renew_request(), began)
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
        cleanup_by = time.monotonic() + 55
        while not completed.exists() and time.monotonic() < cleanup_by:
            time.sleep(0.25)
        if not completed.exists():
            return {"job": assigned, "state": "cleanup_pending"}
        until = 0
    try:
        if completed.read_text().strip() == "success" and time.monotonic() < until and not drain_reason:
            if is_closure:
                if protocol == GIT_PROTOCOL:
                    try:
                        heartbeat()
                        release.update(client.upload_closure(lease, nar, heartbeat=heartbeat))
                    except (OSError, http.client.HTTPException, LeaseExpired):
                        if not adaptive:
                            raise
                        reason = "delivery_retry" if expiry.with_name("retention-enabled").is_file() else "transfer_failed"
                        release["outcome"] = {"reason": drain_reason or reason,
                                              "cache_shutdown": "unconfirmed"}
                    except ValueError:
                        if adaptive:
                            release["outcome"] = {"reason": drain_reason or "worker_failed",
                                                  "cache_shutdown": "unconfirmed"}
                        raise
                else:
                    heartbeat()
                    release.update(client.upload_closure(lease, nar))
            else:
                release["result_ref"] = client.upload_nar(lease, nar)
        elif adaptive:
            fallback = drain_reason or ("lease_lost" if time.monotonic() >= until else "worker_failed")
            try:
                outcome = json.loads(nar.with_name("outcome.json").read_text())
                release["outcome"] = {"reason": drain_reason or (fallback if outcome["reason"] == "success"
                                                                  else outcome["reason"]),
                                      "cache_shutdown": outcome["cache_shutdown"]}
                if release["outcome"]["reason"] == "result_too_large":
                    release["outcome"].update({field: outcome[field] for field in ("required_bytes", "available_bytes")})
            except (OSError, ValueError, KeyError, TypeError):
                release["outcome"] = {"reason": fallback, "cache_shutdown": "unconfirmed"}
    finally:
        _write_deadline(expiry, 0)
        try:
            released = _confirm_stop(client, release)
        except CoordinatorRefused:
            if is_closure and "result" in release:
                # Cleanup is already confirmed. A rejected upload may not pin the worker slot.
                _confirm_stop(client, {"lease": lease, "stopped": True})
            raise
    return {"job": assigned, "state": released["state"]}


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
