import base64
import hashlib
import http.client
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, call

import pytest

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
