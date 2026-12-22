import base64
import hashlib
import http.client
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, call

import pytest

from nix_aws.worker_bundle import git_plan_bytes
from nix_aws.worker_client import CoordinatorRefused, WorkerClient, run_contained_lease


def test_contained_worker_renews_until_vm_exit_and_uploads(tmp_path, monkeypatch):
    tick = [0.0]
    nar = tmp_path / "output.nar"
    client = Mock()
    job = "a" * 64
    client.request.side_effect = [
        {"state": "assigned", "job": job, "lease": "lease-1", "valid_for_seconds": 60},
        {"valid_for_seconds": 60},
        {"state": "staged"},
    ]
    client.upload_nar.return_value = "lease-1"

    def sleep(seconds):
        tick[0] += seconds
        if tick[0] == 35:
            nar.write_bytes(b"result")
            (tmp_path / "completed").write_text("success")

    clock = SimpleNamespace(monotonic=lambda: tick[0], sleep=sleep)
    monkeypatch.setattr("nix_aws.worker_client.time", clock)
    assert run_contained_lease(client, job, tmp_path, nar, wait_seconds=120) == {
        "job": job, "state": "staged",
    }
    assert client.request.call_args_list == [
        call("/claim", ready=True),
        call("/renew", lease="lease-1"),
        call("/release", lease="lease-1", stopped=True, result_ref="lease-1"),
    ]
    assert (tmp_path / "lease-deadline").read_text() == "0"
    client.upload_nar.assert_called_once_with("lease-1", nar)


def test_expired_lease_keeps_slot_fenced_without_cleanup_confirmation(tmp_path, monkeypatch):
    tick = [0.0]
    client = Mock()
    job = "a" * 64
    client.request.return_value = {
        "state": "assigned", "job": job, "lease": "lease-1", "valid_for_seconds": 60,
    }

    def sleep(seconds):
        tick[0] += seconds

    clock = SimpleNamespace(monotonic=lambda: tick[0], sleep=sleep)
    monkeypatch.setattr("nix_aws.worker_client.time", clock)
    assert run_contained_lease(client, job, tmp_path, tmp_path / "output.nar", wait_seconds=2) == {
        "job": job, "state": "cleanup_pending",
    }
    assert (tmp_path / "lease-deadline").read_text() == "0"
    client.request.assert_called_once_with("/claim", ready=True)
    client.upload_nar.assert_not_called()


def test_host_supervisor_recovers_expired_lease_then_claims_next_job(tmp_path):
    client = Mock()
    job = "a" * 64
    client.request.side_effect = [
        {"state": "cleanup_required", "recoverable": True, "lease": "old", "job": "b" * 64},
        {"state": "failed"},
        {"state": "resource_mismatch"},
    ]
    assert run_contained_lease(client, job, tmp_path, tmp_path / "closure.export",
                               wait_seconds=5, public_git=True, recover_expired=True) == {
        "state": "resource_mismatch",
    }
    assert client.request.call_args_list == [
        call("/claim", ready=True, protocol="public-git-v1", job=job),
        call("/release", lease="old", stopped=True, recover_expired=True),
        call("/claim", ready=True, protocol="public-git-v1", job=job),
    ]


def test_wrong_recipe_cannot_create_a_local_lease(tmp_path):
    client = Mock()
    job = "a" * 64
    client.request.side_effect = [
        {"state": "assigned", "job": job, "lease": "lease-1", "valid_for_seconds": 60,
         "worker_plan": {"commit": "a" * 40}},
        {"state": "queued"},
    ]
    with pytest.raises(CoordinatorRefused, match="different worker plan"):
        run_contained_lease(client, job, tmp_path, tmp_path / "output.nar", wait_seconds=5,
                            worker_plan={"commit": "b" * 40})
    assert not (tmp_path / "lease-deadline").exists()
    client.request.assert_called_with("/release", lease="lease-1", stopped=True)
    client.upload_nar.assert_not_called()


def test_closure_download_verification_precedes_guest_start_and_releases_on_failure(tmp_path):
    client = Mock()
    job = "a" * 64
    plan = {"protocol": "offline-closure-v1"}
    client.request.side_effect = [
        {"state": "assigned", "job": job, "lease": "lease-1", "valid_for_seconds": 60, "worker_plan": plan},
        {"state": "queued"},
    ]

    def reject_corrupt_input(*args):
        assert not (tmp_path / "lease-deadline").exists()
        raise CoordinatorRefused("Approved input digest differs")

    client.download_closure_inputs.side_effect = reject_corrupt_input
    with pytest.raises(CoordinatorRefused, match="digest differs"):
        run_contained_lease(client, job, tmp_path, tmp_path / "closure.export", wait_seconds=5, worker_plan=plan)
    assert client.request.call_args_list == [
        call("/claim", ready=True, protocol="offline-closure-v1", job=job),
        call("/release", lease="lease-1", stopped=True),
    ]
    assert not (tmp_path / "lease-deadline").exists()


def test_worker_download_checks_plan_and_archive_digests(tmp_path, monkeypatch):
    client = WorkerClient("test-worker", None, 443, None)
    plan = b"{}\n"
    inputs = b"packed inputs"
    approved = {"expression_sha256": hashlib.sha256(plan).hexdigest(), "input_bytes": len(inputs),
                "input_sha256": hashlib.sha256(inputs).hexdigest()}
    reply = Mock(status=200)
    reply.getheader.side_effect = [str(len(plan)), str(len(inputs))]
    reply.read.side_effect = [plan, b"other archive"]
    connection = MagicMock()
    connection.getresponse.return_value.__enter__.return_value = reply
    monkeypatch.setattr(client, "_s3_connection", Mock(return_value=(connection, "/file")))
    monkeypatch.setattr(client, "request", Mock(return_value={"plan": "plan-url", "inputs": "inputs-url"}))
    with pytest.raises(CoordinatorRefused, match="approved digest"):
        client.download_closure_inputs("lease", approved, tmp_path, Mock())
    assert (tmp_path / "plan.json").read_bytes() == plan
    assert not (tmp_path / "inputs.export").exists()
    assert not (tmp_path / "lease-deadline").exists()


def test_public_git_upload_recovers_lost_response_from_staging(tmp_path, monkeypatch):
    client = WorkerClient("test-worker", None, 443, None)
    archive = tmp_path / "closure.export"
    payload = b"closure bytes"
    archive.write_bytes(payload)
    digest = hashlib.sha256(payload)
    result = {"sha256": digest.hexdigest(), "size": len(payload)}
    headers = {"Content-Length": str(len(payload)), "If-None-Match": "*",
               "x-amz-checksum-sha256": base64.b64encode(digest.digest()).decode()}
    grant = {"headers": headers, "result_ref": "lease-1", "url": "https://bucket.amazonaws.com/result"}
    request = Mock(side_effect=[grant, grant | {"url": grant["url"] + "?refreshed"}])
    monkeypatch.setattr(client, "request", request)
    first, second = Mock(), MagicMock()
    first.getresponse.side_effect = http.client.RemoteDisconnected()
    second.getresponse.return_value.__enter__.return_value = Mock(status=412)

    def put(method, target, *, body, headers):
        assert method == "PUT" and target == "/result"
        assert headers["If-None-Match"] == "*" and list(body) == [payload]

    for connection in (first, second):
        connection.request.side_effect = put
    monkeypatch.setattr(client, "_s3_connection", Mock(side_effect=[(first, "/result"), (second, "/result")]))
    heartbeat = Mock()
    assert client.upload_closure("lease-1", archive, heartbeat=heartbeat) == {
        "result_ref": "lease-1", "result": result,
    }
    assert request.call_args_list == [call("/closure-result", lease="lease-1", result=result)] * 2
    for connection in (first, second):
        connection.request.assert_called_once()
        connection.close.assert_called_once()
    assert heartbeat.call_count >= 4


def test_large_closure_retries_only_the_interrupted_part(tmp_path, monkeypatch):
    from nix_aws import worker_bundle, worker_client

    monkeypatch.setattr(worker_bundle, "PUBLIC_RESULT_PART_BYTES", 4)
    monkeypatch.setattr(worker_client, "PUBLIC_RESULT_SEGMENT_THRESHOLD", 4)
    monkeypatch.setattr(worker_client.time, "sleep", Mock())
    archive = tmp_path / "closure.export"
    archive.write_bytes(b"abcdefghij")
    client = WorkerClient("test-worker", None, 443, None)
    request = Mock(return_value={"result_ref": "lease-1"})
    monkeypatch.setattr(client, "request", request)
    put = Mock(side_effect=[None, http.client.RemoteDisconnected(), None, None])
    monkeypatch.setattr(client, "_put_artifact", put)
    receipt = client.upload_closure("lease-1", archive, heartbeat=Mock())["result"]
    assert receipt == {
        "size": 10, "sha256": hashlib.sha256(b"abcdefghij").hexdigest(),
        "parts": [hashlib.sha256(chunk).hexdigest() for chunk in (b"abcd", b"efgh", b"ij")],
    }
    assert [entry.kwargs["part"] for entry in request.call_args_list] == [0, 1, 1, 2]
    assert [entry.kwargs["span"] for entry in put.call_args_list] == [(0, 4), (4, 4), (4, 4), (8, 2)]


def test_idle_worker_waits_for_host_readiness_and_keeps_the_full_job_window(tmp_path, monkeypatch):
    tick = [0.0]
    client = Mock()
    served = Mock(return_value={"state": "staged"})
    not_ready = tmp_path / "not-ready"
    not_ready.touch()
    client.request.side_effect = [
        {"state": "idle"}, {"state": "idle"},
        {"state": "assigned", "job": "a" * 64, "lease": "lease-1", "worker_plan": {"commit": "c"}},
    ]

    def sleep(seconds):
        tick[0] += seconds
        if tick[0] >= 30:
            not_ready.unlink(missing_ok=True)

    monkeypatch.setattr("nix_aws.worker_client.time", SimpleNamespace(monotonic=lambda: tick[0], sleep=sleep))
    monkeypatch.setattr("nix_aws.worker_client._serve_contained_lease", served)
    assert run_contained_lease(client, None, tmp_path, tmp_path / "closure.export", wait_seconds=1000,
                               public_git=True, idle_seconds=60) == {"state": "staged"}
    assert [entry.kwargs["ready"] for entry in client.request.call_args_list] == [False, False, True]
    assert all("job" not in entry.kwargs for entry in client.request.call_args_list)
    started, stop_at = served.call_args.args[6:8]
    assert (started, stop_at) == (30, 1030)


def test_idle_worker_ends_its_pass_without_an_assignment(tmp_path, monkeypatch):
    tick = [0.0]
    client = Mock()
    client.request.return_value = {"state": "idle"}
    clock = SimpleNamespace(monotonic=lambda: tick[0], sleep=lambda n: tick.__setitem__(0, tick[0] + n))
    monkeypatch.setattr("nix_aws.worker_client.time", clock)
    assert run_contained_lease(client, None, tmp_path, tmp_path / "closure.export", wait_seconds=1000,
                               public_git=True, idle_seconds=60) == {"state": "no_assignment"}
    assert client.request.call_count == 4
    with pytest.raises(ValueError, match="job identity"):
        run_contained_lease(client, "a" * 64, tmp_path, tmp_path / "closure.export", wait_seconds=10,
                            public_git=True, idle_seconds=60)


def finished_public_build(tmp_path, monkeypatch, answer):
    """Serve one finished export and record every request with its time."""
    tick = [0.0]
    archive = tmp_path / "closure.export"
    client = WorkerClient("test-worker", None, 443, None)
    calls = []
    plan = {"protocol": "public-git-v1", "repository": "example/project", "commit": "a" * 40,
            "attribute": "packages.x86_64-linux.large", "system": "x86_64-linux",
            "source_nar_hash": "sha256-" + "A" * 43 + "=", "drv_path": f"/nix/store/{'a' * 32}-large.drv",
            "store_path": f"/nix/store/{'b' * 32}-large"}
    plan["expression_sha256"] = hashlib.sha256(git_plan_bytes(plan)).hexdigest()

    def request(route, **data):
        calls.append((route, tick[0], data))
        if route == "/claim":
            return {"state": "assigned", "job": "a" * 64, "lease": "lease-1", "valid_for_seconds": 60,
                    "adaptive": True, "worker_plan": plan}
        if route == "/release":
            return {"state": "staged" if "result" in data else "queued"}
        return answer(route, tick, len([call for call in calls if call[0] == route]))

    def put(grant, source, sha256=None, *, heartbeat=None, span=None):
        calls.append(("PUT", tick[0], {}))
        heartbeat()

    def sleep(seconds):
        tick[0] += seconds
        if not (tmp_path / "completed").exists() and tick[0] >= 29:
            archive.write_bytes(b"closure bytes")
            (tmp_path / "retention-enabled").touch()
            (tmp_path / "completed").write_text("success")
            tick[0] = 30.0  # A renewal is due and 29 seconds of the lease remain.

    monkeypatch.setattr(client, "request", request)
    monkeypatch.setattr(client, "_put_artifact", put)
    monkeypatch.setattr("nix_aws.worker_client.time", SimpleNamespace(monotonic=lambda: tick[0], sleep=sleep))

    def serve():
        return run_contained_lease(client, "a" * 64, tmp_path, archive, wait_seconds=600, public_git=True,
                                   console=tmp_path / "guest.log")

    return serve, calls


@pytest.mark.parametrize("failing", ["/renew", "/closure-result"])
def test_one_temporary_coordinator_error_does_not_fail_a_finished_build(tmp_path, monkeypatch, failing):
    def answer(route, tick, count):
        if route == failing and count == 1:
            tick[0] += 3
            raise OSError("Temporary coordinator error")
        return {"valid_for_seconds": 60} if route == "/renew" else {"result_ref": "lease-1"}

    serve, calls = finished_public_build(tmp_path, monkeypatch, answer)
    assert serve()["state"] == "staged"
    assert calls[-1][0] == "/release" and "outcome" not in calls[-1][2]


def test_upload_stops_when_the_confirmed_lease_expires_during_an_outage(tmp_path, monkeypatch):
    def answer(route, tick, _count):
        tick[0] += 3
        raise OSError("Temporary coordinator error")

    serve, calls = finished_public_build(tmp_path, monkeypatch, answer)
    assert serve()["state"] == "queued"
    route, _, release = calls[-1]
    assert route == "/release" and release["outcome"]["reason"] == "delivery_retry"
    # The confirmed lease ends one second early, at 59 seconds.
    assert len(calls) > 4 and all(began < 59 for _, began, _ in calls[:-1])
    assert not any(route == "PUT" for route, _, _ in calls)


@pytest.mark.parametrize("rejecting", ["/renew", "/closure-result"])
def test_explicit_rejection_still_stops_the_upload_at_once(tmp_path, monkeypatch, rejecting):
    def answer(route, _tick, _count):
        if route == rejecting:
            raise CoordinatorRefused("Coordinator rejected the lease")
        return {"valid_for_seconds": 60}

    serve, calls = finished_public_build(tmp_path, monkeypatch, answer)
    with pytest.raises(CoordinatorRefused, match="rejected the lease"):
        serve()
    assert [call[0] for call in calls].count(rejecting) == 1
    assert calls[-1][2]["outcome"]["reason"] == "worker_failed"
    assert not any(call[0] == "PUT" for call in calls)
