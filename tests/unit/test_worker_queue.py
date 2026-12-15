import base64
import hashlib
import http.client
import json
import shutil
import ssl
import subprocess
from concurrent.futures import ThreadPoolExecutor
from threading import Thread
from unittest.mock import Mock

import pytest

from nix_aws.worker_api import local_server
from nix_aws.worker_client import (
    CoordinatorRefused,
    WorkerClient,
    enroll_worker,
    run_worker_fixture,
)
from nix_aws.worker_onboarding import create_invitation
from nix_aws.worker_queue import LocalLease, WorkerQueue, WorkerQueueError
from nix_aws.worker_vm import ProtectionSample


@pytest.fixture
def coordinator(tmp_path, monkeypatch):
    wall = [1000]
    monkeypatch.setattr("nix_aws.worker_onboarding.time.time", lambda: wall[0])
    path = tmp_path / "queue.sqlite"
    queue = WorkerQueue(path, lease_seconds=20, clock=lambda: wall[0])
    return queue, path, wall


def register(queue, path, host="a", project="office", enable=True):
    invitation = create_invitation(path, host)
    credential = queue.enroll(host, invitation, "x86_64-linux", project)
    if enable:
        queue.set_mode(host, "enabled", project=project)
    return credential


def test_one_job_one_slot_under_concurrent_claims(coordinator):
    queue, path, _ = coordinator
    tokens = {host: register(queue, path, host) for host in ("a", "b")}
    queue.enqueue("job1", "office", "x86_64-linux", ".#fixture", 1100)

    def claim(host):
        return host, queue.claim(host, tokens[host], "session", ready=True)

    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = dict(pool.map(claim, tokens))
    owner, = [host for host, result in replies.items() if result["state"] == "assigned"]
    original = replies[owner]
    queue.enqueue("job2", "office", "x86_64-linux", ".#another", 1100)
    assert claim(owner)[1] == original
    assert queue.claim(owner, tokens[owner], "second-controller", ready=True) == {
        "state": "cleanup_required", "lease": original["lease"],
    }
    with pytest.raises(WorkerQueueError, match="owning session"):
        queue.release(owner, tokens[owner], original["lease"], stopped=True, session="second-controller")


def test_network_loss_and_coordinator_restart_wait_for_cleanup(coordinator):
    queue, path, wall = coordinator
    a = register(queue, path, "a")
    b = register(queue, path, "b")
    queue.enqueue("job", "office", "x86_64-linux", ".#fixture", 1100)
    first = queue.claim("a", a, "session", ready=True)
    wall[0] += 5
    assert queue.renew("a", a, first["lease"], "session") == 20
    restarted = WorkerQueue(path, clock=lambda: wall[0])
    wall[0] += 30
    assert restarted.claim("b", b, "session", ready=True) == {"state": "idle"}
    with pytest.raises(WorkerQueueError, match="cannot be renewed"):
        restarted.renew("a", a, first["lease"], "session")
    with pytest.raises(WorkerQueueError, match="must be confirmed"):
        restarted.release("a", a, first["lease"], stopped=False)
    assert restarted.release("a", a, first["lease"], stopped=True, session="session",
                             result_ref="late") == {"state": "queued"}
    second = restarted.claim("b", b, "session", ready=True)
    assert second["lease"] != first["lease"]
    assert restarted.release("a", a, first["lease"], stopped=True) == {"state": "released"}
    assert restarted.release("b", b, second["lease"], stopped=True, session="session",
                             result_ref="valid") == {"state": "staged"}
    assert restarted.claim("a", a, "next", ready=True) == {"state": "idle"}


def test_scope_drain_and_revoke(coordinator):
    queue, path, _ = coordinator
    token = register(queue, path, enable=False)
    assert queue.claim("a", token, "s", ready=True) == {"state": "idle"}
    with pytest.raises(WorkerQueueError, match="approved project"):
        queue.set_mode("a", "enabled", project="other")
    queue.set_mode("a", "enabled", project="office")
    queue.enqueue("other", "other", "x86_64-linux", "x", 1100)
    queue.enqueue("wrong-arch", "office", "aarch64-linux", "x", 1100)
    queue.enqueue("right", "office", "x86_64-linux", "x", 1100)
    assert queue.claim("a", token, "s", ready=False) == {"state": "idle"}
    job = queue.claim("a", token, "s", ready=True)
    assert job["job"] == "right"
    queue.set_mode("a", "draining")
    assert queue.renew("a", token, job["lease"], "s") == 20
    queue.set_mode("a", "revoked")
    assert queue.claim("a", token, "s", ready=True)["state"] == "cleanup_required"
    with pytest.raises(WorkerQueueError):
        queue.renew("a", token, job["lease"], "s")
    assert queue.release("a", token, job["lease"], stopped=True, result_ref="blocked",
                         session="s") == {"state": "queued"}
    assert queue.claim("a", token, "s", ready=True) == {"state": "idle"}


def test_local_lease_accounts_for_connection_delay():
    ticks = [10.0]
    valid = LocalLease(clock=lambda: ticks[0])
    assert not valid()
    valid.accept(20, request_started=10.0)
    ticks[0] = 29.0
    assert valid()
    ticks[0] = 30.0
    assert not valid()


def test_central_enrollment_stores_private_credential_and_does_not_claim(tmp_path, monkeypatch):
    client = Mock()
    client.enroll.return_value = "b" * 64
    client.request.return_value = {"state": "idle"}
    monkeypatch.setattr(WorkerClient, "from_endpoint", Mock(return_value=client))
    path = tmp_path / "worker-auth.json"
    result = enroll_worker("https://coordinator.test", "worker-a", path, "a" * 64)
    assert result == {"host": "worker-a", "mode": "observe", "authenticated": True}
    assert path.stat().st_mode & 0o777 == 0o600
    assert json.loads(path.read_text())["token"] == "b" * 64
    client.request.assert_called_once_with("/claim", ready=False)
    with pytest.raises(ValueError, match="already exists"):
        enroll_worker("https://coordinator.test", "worker-a", path, "a" * 64)


def test_vm_fixture_stops_after_lost_renewal_and_confirms_cleanup(tmp_path, monkeypatch):
    client = Mock()
    client.request.side_effect = [
        {"state": "assigned", "lease": "lease1", "job": "fixture", "valid_for_seconds": 20},
        OSError("network down"),
        {"state": "queued"},
    ]
    ticks = [10.0]
    monkeypatch.setattr("nix_aws.worker_client.time.monotonic", lambda: ticks[0])

    def vm(_source, _digest, _workspace, _limits, _sample, lease_valid, **_kwargs):
        assert lease_valid()
        ticks[0] = 21.0
        assert lease_valid()  # Early failed renewal leaves the existing grant valid.
        ticks[0] = 29.0
        assert not lease_valid()
        return 2

    monkeypatch.setattr("nix_aws.worker_client.run_local_vm", vm)
    result = run_worker_fixture(client, tmp_path / "image", "sha256", tmp_path, None,
                                lambda: ProtectionSample(False, True))
    assert result["exit_code"] == 2
    client.request.assert_called_with("/release", lease="lease1", stopped=True)


def test_vm_upload_uses_result_from_current_attempt(tmp_path, monkeypatch):
    from nix_aws.worker_vm import OfflineBuild

    client = Mock()
    client.request.side_effect = [
        {"state": "assigned", "lease": "lease1", "job": "fixture",
         "valid_for_seconds": 60},
        {"state": "staged"},
    ]
    client.upload_nar.return_value = "lease1"
    store_hash = "0" * 32
    result = tmp_path / f"{store_hash}.nar"
    build = OfflineBuild(tmp_path / "request.nix", "pin", result, 4096,
                         f"/nix/store/{store_hash}-target")

    def vm(*_args, **kwargs):
        assert kwargs["build"] == build
        result.write_bytes(b"guest produced NAR")
        return 0

    monkeypatch.setattr("nix_aws.worker_client.run_local_vm", vm)
    outcome = run_worker_fixture(client, tmp_path / "image", "sha256", tmp_path, None,
                                 lambda: ProtectionSample(False, True),
                                 build_request=lambda grant: build if grant["job"] == "fixture" else None)
    assert outcome["release"] == {"state": "staged"}
    client.upload_nar.assert_called_once_with("lease1", result)
    client.request.assert_called_with("/release", lease="lease1", stopped=True, result_ref="lease1")


@pytest.mark.skipif(shutil.which("openssl") is None, reason="OpenSSL needed for the loopback TLS fixture")
def test_local_https_pull_api_verifies_tls_and_worker_identity(coordinator, tmp_path):
    queue, ledger, _ = coordinator
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1",
                    "-keyout", str(key), "-out", str(cert)], check=True, capture_output=True)
    with local_server(queue, 0, cert, key) as server:
        runner = Thread(target=server.serve_forever)
        runner.start()
        try:
            context = ssl.create_default_context(cafile=str(cert))

            def post(route, token=None, **data):
                conn = http.client.HTTPSConnection("127.0.0.1", server.server_port, context=context)
                try:
                    headers = {"Authorization": f"Bearer {token}"} if token else {}
                    conn.request("POST", route, json.dumps({"host": "a", **data}), headers)
                    reply = conn.getresponse()
                    return reply.status, json.loads(reply.read())
                finally:
                    conn.close()

            ticket = create_invitation(ledger, "a")
            status, worker = post("/enroll", invitation=ticket, system="x86_64-linux", project="office")
            assert status == 200 and worker["mode"] == "observe"
            queue.set_mode("a", "enabled", project="office")
            queue.enqueue("job", "office", "x86_64-linux", ".#fixture", 1100)
            assert post("/claim", session="s", ready=True)[0] == 401
            assert post("/claim", "wrong", session="s", ready=True)[0] == 409
            status, grant = post("/claim", worker["token"], session="s", ready=True)
            assert status == 200 and grant["job"] == "job"
            assert post("/release", worker["token"], lease=grant["lease"], session="s", stopped=True)[1] == {
                "state": "queued",
            }
        finally:
            server.shutdown()
            runner.join(timeout=3)


def test_fixture_confirms_stop_even_if_local_staging_fails(tmp_path, monkeypatch):
    client = Mock()
    client.request.side_effect = [
        {"state": "assigned", "lease": "lease1", "job": "fixture", "valid_for_seconds": 20},
        {"state": "queued"},
    ]
    monkeypatch.setattr("nix_aws.worker_client.run_local_vm", Mock(return_value=0))

    def fail(_grant):
        raise OSError("staging unavailable")

    with pytest.raises(OSError, match="staging unavailable"):
        run_worker_fixture(client, tmp_path / "image", "sha256", tmp_path, None,
                           lambda: ProtectionSample(False, True), stage_result=fail)
    client.request.assert_called_with("/release", lease="lease1", stopped=True)


def test_worker_upload_uses_signed_headers_and_checks_nar(tmp_path, monkeypatch):
    worker = WorkerClient.from_endpoint("https://coordinator.example", "x", "token")
    data = b"fixture"
    nar = tmp_path / ("0" * 32 + ".nar")
    nar.write_bytes(data)
    headers = {"Content-Length": str(len(data)), "If-None-Match": "*",
               "x-amz-checksum-sha256": base64.b64encode(hashlib.sha256(data).digest()).decode()}
    worker.request = Mock(return_value={
        "result_ref": "current-lease", "headers": headers,
        "url": "https://bucket.s3.eu-central-1.amazonaws.com/result?signature=test",
    })
    connection = Mock()

    def put(method, path, *, body, headers):
        assert method == "PUT" and path == "/result?signature=test"
        assert body.read() == data and headers["If-None-Match"] == "*"

    connection.request.side_effect = put
    connection.getresponse.return_value.__enter__ = Mock(return_value=Mock(status=412))
    connection.getresponse.return_value.__exit__ = Mock(return_value=False)
    monkeypatch.setattr("nix_aws.worker_client.http.client.HTTPSConnection", Mock(return_value=connection))
    assert worker.upload_nar("current-lease", nar) == "current-lease"
    worker.request.assert_called_once_with("/upload", lease="current-lease", store_hash="0" * 32)
    connection.request.reset_mock()
    nar.write_bytes(b"changed")
    with pytest.raises(CoordinatorRefused, match="does not match"):
        worker.upload_nar("current-lease", nar)
    connection.request.assert_not_called()


def test_enrollment_allows_for_cold_start_without_extending_lease_requests(monkeypatch):
    client = WorkerClient.from_endpoint("https://coordinator.example", "worker")
    connection = Mock()
    connection.getresponse.return_value.status = 200
    connection.getresponse.return_value.read.side_effect = [
        b'{"token":"fixture-token"}',
        b'{"valid_for_seconds":60}',
    ]
    https = Mock(return_value=connection)
    monkeypatch.setattr("nix_aws.worker_client.http.client.HTTPSConnection", https)
    client.enroll("fixture-invitation")
    client.request("/renew", lease="fixture-lease")
    assert [call.kwargs["timeout"] for call in https.call_args_list] == [12, 3]
