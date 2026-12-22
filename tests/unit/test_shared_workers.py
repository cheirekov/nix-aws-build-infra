"""Exercise the coordinator against a local transactional DynamoDB double."""

import base64
import hashlib
import json
import shutil
import ssl
import subprocess
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import import_module
from io import BytesIO
from threading import Barrier, Lock, Thread
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from nix_aws.worker_client import WorkerClient, run_worker_fixture
from nix_aws.worker_vm import ProtectionSample, VmLimits

shared_workers = import_module("infra.lambda.shared_workers")
Coordinator = shared_workers.Coordinator
DynamoQueue = shared_workers.DynamoQueue
QueueConflict = shared_workers.QueueConflict
Rejected = shared_workers.Rejected
dispatch = shared_workers.dispatch


class TransactionCanceled(Exception):
    def __init__(self, code):
        self.response = {"CancellationReasons": [{"Code": code}]}


class FakeDynamo:
    exceptions = SimpleNamespace(TransactionCanceledException=TransactionCanceled)

    def __init__(self):
        self.items = {}
        self.lock = Lock()
        self.before_write = None

    def get_item(self, *, TableName, Key, ConsistentRead):
        assert TableName == "test" and ConsistentRead
        with self.lock:
            item = self.items.get(Key["id"]["S"])
            return {"Item": deepcopy(item)} if item else {}

    def query(self, *, TableName, IndexName, Limit, KeyConditionExpression,
              ExpressionAttributeValues, ExclusiveStartKey=None):
        assert TableName == "test" and IndexName == "pending"
        assert KeyConditionExpression == "queue_scope = :scope AND queue_order > :now"
        scope = ExpressionAttributeValues[":scope"]
        cutoff = ExpressionAttributeValues[":now"]["S"]
        if ExclusiveStartKey:
            cutoff = ExclusiveStartKey["queue_order"]["S"]
        with self.lock:
            rows = sorted(
                (i for i in self.items.values() if i.get("queue_scope") == scope
                 and i["queue_order"]["S"] > cutoff),
                key=lambda i: i["queue_order"]["S"],
            )
            page = [{field: i[field] for field in ("id", "queue_scope", "queue_order")} for i in rows[:Limit]]
            return {"Items": page} | ({"LastEvaluatedKey": page[-1]} if len(rows) > Limit else {})

    def transact_write_items(self, *, TransactItems):
        if self.before_write:
            self.before_write()
        with self.lock:
            for request in TransactItems:
                put = request["Put"]
                assert put["TableName"] == "test"
                existing = self.items.get(put["Item"]["id"]["S"])
                if put["ConditionExpression"] == "attribute_not_exists(#id)":
                    assert put["ExpressionAttributeNames"] == {"#id": "id"}
                    valid = existing is None
                else:
                    assert put["ConditionExpression"] == "#version = :previous"
                    assert put["ExpressionAttributeNames"] == {"#version": "version"}
                    valid = existing and existing["version"] == put["ExpressionAttributeValues"][":previous"]
                if not valid:
                    raise TransactionCanceled("ConditionalCheckFailed")
            for request in TransactItems:
                item = request["Put"]["Item"]
                self.items[item["id"]["S"]] = deepcopy(item)


@pytest.fixture
def queue():
    client = FakeDynamo()
    clock = [1_800_000_000.0]
    return client, clock, Coordinator(DynamoQueue(client, "test"), clock=lambda: clock[0])


def launch(coordinator, now, execution="execution-1", **overrides):
    return dispatch(coordinator, {
        "action": "enqueue", "execution_id": execution,
        "start": datetime.fromtimestamp(now, tz=UTC).isoformat(),
        "job": {"project": "demo", "system": "x86_64-linux", "target": ".#fixture",
                "ttl_seconds": 180, **overrides},
    })


def status(coordinator, execution="execution-1"):
    return dispatch(coordinator, {"action": "status", "execution_id": execution})


def enroll(coordinator, host="host-a", project="demo", system="x86_64-linux"):
    invite = coordinator.invite(host, project, system)["invitation"]
    token = coordinator.enroll(host, invite)["token"]
    coordinator.set_mode(host, "enabled", project)
    return token


@pytest.mark.parametrize("reason", ["cancel", "failed"])
def test_public_git_cancellation_keeps_slot_until_confirmed_stop(queue, reason):
    _, clock, coordinator = queue
    plan = {
        "protocol": "public-git-v1", "repository": "example/project",
        "commit": "a" * 40, "attribute": "packages.x86_64-linux.large", "system": "x86_64-linux",
        "source_nar_hash": "sha256-" + "A" * 43 + "=",
        "drv_path": f"/nix/store/{'a' * 32}-large.drv", "store_path": f"/nix/store/{'b' * 32}-large",
    }
    plan["expression_sha256"] = hashlib.sha256((json.dumps(plan, sort_keys=True) + "\n").encode()).hexdigest()
    plan["trusted_hosts"] = ["host-a"]
    job = shared_workers.digest("execution-1")
    with pytest.raises(Rejected, match="bounded fixture or closure jobs"):
        launch(coordinator, clock[0], execution_policy="shared-closure", worker_plan=plan, commit=plan["commit"],
               source_ref="https://github.com/example/project.git", target=f".#{plan['attribute']}",
               ttl_seconds=86401, max_attempts=1)
    launch(coordinator, clock[0], execution_policy="shared-closure", worker_plan=plan, commit=plan["commit"],
           source_ref="https://github.com/example/project.git", target=f".#{plan['attribute']}",
           ttl_seconds=86400, max_attempts=1)
    worker = enroll(coordinator)
    grant = coordinator.claim("host-a", worker, "session", True, plan["protocol"], job)
    lease = grant["lease"]
    stage = shared_workers.S3Staging(Mock(), "stage", clock=lambda: clock[0])
    receipt = {"size": 900 * 2**20, "sha256": "c" * 64}
    assert coordinator.closure_transfer("host-a", worker, lease, "session", stage, receipt)["result_ref"] == lease
    if reason == "failed":
        coordinator.set_mode("host-a", "draining")
        assert coordinator.release("host-a", worker, lease, "session", True) == {"state": "failed"}
        assert coordinator.store.get("host#host-a")[1]["mode"] == "disabled"
        assert coordinator.claim("host-a", worker, "next", True, plan["protocol"], job) == {"state": "idle"}
        return
    result = coordinator.request_cancel(f"job#{job}")
    assert result["state"] == "assigned"
    with pytest.raises(Rejected, match="cannot be renewed"):
        coordinator.renew("host-a", worker, lease, "session")
    with pytest.raises(Rejected, match="cannot transfer"):
        coordinator.closure_transfer("host-a", worker, lease, "session", stage, receipt)
    assert coordinator.release("host-a", worker, lease, "session", True) == {"state": "cancelled"}


@pytest.mark.parametrize("scenario", [
    "progress", "stalled", "log_activity", "cancel", "deadline", "publish", "capacity", "oversize",
    "broker_loss", "broker_loss_after_upload", "lost_upload_response", "expired_upload_receipt",
    "invalid_upload_receipt", "segmented_upload",
    "retry_lease", "retry_build_failure", "retry_delivery",
    "host_pressure",
])
def test_adaptive_hybrid_review_preserves_assignment_until_confirmed_stop(queue, scenario, monkeypatch):
    _, clock, coordinator = queue
    plan = {
        "protocol": "public-git-v1", "repository": "example/project",
        "commit": "a" * 40, "attribute": "packages.x86_64-linux.large", "system": "x86_64-linux",
        "source_nar_hash": "sha256-" + "A" * 43 + "=",
        "drv_path": f"/nix/store/{'a' * 32}-large.drv", "store_path": f"/nix/store/{'b' * 32}-large",
    }
    plan["expression_sha256"] = hashlib.sha256((json.dumps(plan, sort_keys=True) + "\n").encode()).hexdigest()
    plan["trusted_hosts"] = ["host-a"]
    job = shared_workers.digest("execution-1")
    key = f"job#{job}"
    sizing = {"guest_cpus": 8, "guest_memory_mib": 48 * 1024, "guest_disk_bytes": 240 * 2**30,
              "result_disk_bytes": 4 * 2**30}
    launch(coordinator, clock[0], execution_policy="shared-closure", worker_plan=plan, commit=plan["commit"],
           source_ref="https://github.com/example/project.git", target=f".#{plan['attribute']}",
           ttl_seconds=2400, review_seconds=300,
           max_attempts=2 if scenario.startswith("retry_") or scenario == "host_pressure" else 1, resources=sizing)
    worker = enroll(coordinator)
    assert coordinator.claim("host-a", worker, "session", True, plan["protocol"], job) == {"state": "idle"}
    if scenario == "capacity":
        mismatch = sizing | {"result_disk_bytes": 2 * 2**30}
        assert coordinator.claim("host-a", worker, "session", True, plan["protocol"], job, adaptive=True,
                                 capacity=mismatch) == {"state": "resource_mismatch"}
        assert status(coordinator)["state"] == "failed"
        assert status(coordinator)["attempt"] == 0
        assert "lease" not in coordinator.store.get("host#host-a")[1]
        return
    grant = coordinator.claim("host-a", worker, "session", True, plan["protocol"], job, adaptive=True, capacity=sizing)
    lease = grant["lease"]
    assert grant["adaptive"] is True
    stage = shared_workers.S3Staging(Mock(), "stage", clock=lambda: clock[0])

    def renew(number=None):
        clock[0] += 30
        return coordinator.renew("host-a", worker, lease, "session",
                                 observation={"ninja": number} if number else {})

    if scenario == "log_activity":
        for size in range(1, 11):
            clock[0] += 30
            coordinator.renew("host-a", worker, lease, "session", observation={"log_bytes": size})
        detail = status(coordinator)["detail"]
        assert detail["review_decision"] == "activity_observed"
        assert detail["log_bytes"] == 10 and detail["last_log_at"] == clock[0]
        assert "last_progress_at" not in detail and "drain_reason" not in detail
        return

    if scenario == "host_pressure":
        outcome = {"reason": "host_pressure", "cache_shutdown": "unconfirmed"}
        assert coordinator.release("host-a", worker, lease, "session", True, outcome=outcome) == {"state": "failed"}
        assert status(coordinator)["detail"]["operator_action"] == {
            "reason": "host_pressure", "next": "verify_host_reserve_or_choose_another_worker",
            "verify_cache_before_rebuild": True,
        }
        assert coordinator.claim("host-a", worker, "other", True, plan["protocol"], job,
                                 adaptive=True, capacity=sizing) == {"state": "idle"}
        return

    if scenario.startswith("retry_"):
        coordinator.set_mode("host-a", "draining")
        if scenario == "retry_delivery":
            receipt = {"size": 1024, "sha256": "c" * 64}
            coordinator.closure_transfer("host-a", worker, lease, "session", stage, receipt)
            stage.client.head_object.return_value = {"ContentLength": 0}
            clock[0] += 1750
            outcome = {"reason": "delivery_retry", "cache_shutdown": "unconfirmed"}
            assert coordinator.release("host-a", worker, lease, "session", True,
                                       outcome=outcome, staging=stage)["state"] == "queued"
            retry = coordinator.claim("host-a", worker, "second", True, plan["protocol"], None,
                                      adaptive=True, capacity=sizing)
            assert retry["delivery_only"] is True
            assert retry["lease"] != lease and status(coordinator)["attempt"] == 2
            assert coordinator.renew("host-a", worker, retry["lease"], "second").get("drain_reason") is None
            assert coordinator.release("host-a", worker, retry["lease"], "second", True,
                                       outcome=outcome, staging=stage)["state"] == "failed"
            assert coordinator.store.get("host#host-a")[1]["mode"] == "disabled"
            return
        if scenario == "retry_build_failure":
            outcome = {"reason": "build_failed", "cache_shutdown": "clean"}
            assert coordinator.release("host-a", worker, lease, "session", True,
                                       outcome=outcome)["state"] == "failed"
            return
        clock[0] += 61
        assert coordinator.release("host-a", worker, lease, "replacement", True,
                                   recover_expired=True)["state"] == "queued"
        assert coordinator.claim("host-a", worker, "other", True)["state"] == "idle"
        retry = coordinator.claim("host-a", worker, "replacement", True, plan["protocol"], job,
                                  adaptive=True, capacity=sizing)
        assert retry["state"] == "assigned"
        assert retry["lease"] != lease
        clock[0] += 61
        assert coordinator.release("host-a", worker, retry["lease"], "third", True,
                                   recover_expired=True)["state"] == "failed"
        assert status(coordinator)["attempt"] == 2
        assert coordinator.store.get("host#host-a")[1]["mode"] == "disabled"
        return

    if scenario == "broker_loss":
        with pytest.raises(Rejected, match="expired lease"):
            coordinator.release("host-a", worker, lease, "replacement", True, recover_expired=True)
        clock[0] += 61
        assert coordinator.claim("host-a", worker, "replacement", True)["recoverable"] is True
        with pytest.raises(Rejected, match="owning session"):
            coordinator.release("host-a", worker, lease, "replacement", True)
        with pytest.raises(Rejected, match="without a result"):
            coordinator.release("host-a", worker, lease, "replacement", True, result_ref=lease,
                                recover_expired=True)
        assert coordinator.release("host-a", worker, lease, "replacement", True,
                                   recover_expired=True) == {"state": "failed"}
        assert status(coordinator)["detail"]["outcome"]["reason"] == "lease_lost"
        assert "lease" not in coordinator.store.get("host#host-a")[1]
        assert coordinator.release("host-a", worker, lease, "replacement", True,
                                   recover_expired=True) == {"state": "failed"}
        return

    if scenario == "segmented_upload":
        monkeypatch.setattr(shared_workers, "_CLOSURE_PART_BYTES", 4)
        chunks = (b"abcd", b"ef")
        parts = [hashlib.sha256(chunk).hexdigest() for chunk in chunks]
        receipt = {"size": 6, "sha256": hashlib.sha256(b"".join(chunks)).hexdigest(), "parts": parts}
        objects = {}
        s3 = Mock()
        s3.head_object.side_effect = lambda **request: objects[request["Key"]]
        stage = shared_workers.S3Staging(s3, "stage", clock=lambda: clock[0])
        for index, chunk in enumerate(chunks):
            assert coordinator.closure_transfer("host-a", worker, lease, "session", stage, receipt, index)[
                "result_ref"
            ] == lease
            params = s3.generate_presigned_url.call_args.kwargs["Params"]
            assert params["ContentLength"] == len(chunk)
            assert params["Key"].endswith(f"/closure.parts/{index:04d}-{parts[index]}")
            objects[params["Key"]] = {"ContentLength": len(chunk), "ChecksumSHA256": params["ChecksumSHA256"]}
        with pytest.raises(Rejected, match="approved part manifest"):
            coordinator.release("host-a", worker, lease, "session", True, lease,
                                receipt | {"parts": list(reversed(parts))}, stage)
        clock[0] += 61
        assert coordinator.release("host-a", worker, lease, "replacement", True,
                                   staging=stage, recover_expired=True) == {"state": "staged"}
        assert coordinator.publication_candidate(key)["result_parts"] == parts
        return

    if scenario in ("broker_loss_after_upload", "lost_upload_response", "expired_upload_receipt",
                    "invalid_upload_receipt"):
        receipt = {"size": 1024, "sha256": "c" * 64}
        s3 = Mock()
        s3.head_object.return_value = {"ContentLength": receipt["size"],
                                       "ChecksumSHA256": base64.b64encode(bytes.fromhex(receipt["sha256"])).decode()}
        stage = shared_workers.S3Staging(s3, "stage", clock=lambda: clock[0])
        coordinator.closure_transfer("host-a", worker, lease, "session", stage, receipt)
        with pytest.raises(Rejected, match="cannot change"):
            coordinator.closure_transfer("host-a", worker, lease, "session", stage, receipt | {"sha256": "d" * 64})
        if scenario == "invalid_upload_receipt":
            s3.head_object.return_value["ContentLength"] += 1
            assert coordinator.release(
                "host-a", worker, lease, "session", True, staging=stage,
                outcome={"reason": "transfer_failed", "cache_shutdown": "unconfirmed"},
            ) == {"state": "failed"}
            assert "lease" not in coordinator.store.get("host#host-a")[1]
            with pytest.raises(Rejected, match="no eligible staged result"):
                coordinator.publication_candidate(key)
            return
        if scenario != "lost_upload_response":
            clock[0] += 61
        if scenario == "broker_loss_after_upload":
            assert coordinator.release("host-a", worker, lease, "replacement", True,
                                       staging=stage, recover_expired=True) == {"state": "staged"}
        else:
            assert coordinator.release(
                "host-a", worker, lease, "session", True, staging=stage,
                outcome={"reason": "transfer_failed", "cache_shutdown": "unconfirmed"},
            ) == {"state": "staged"}
        candidate = coordinator.publication_candidate(key)
        assert candidate["result_ref"] == lease
        assert candidate["result_sha256"] == receipt["sha256"]
        assert candidate["attempt"] == 1
        assert "lease" not in coordinator.store.get("host#host-a")[1]
        return

    if scenario == "publish":
        receipt = {"size": 3 * 2**30, "sha256": "c" * 64}
        s3 = Mock()
        s3.head_object.return_value = {"ContentLength": receipt["size"],
                                       "ChecksumSHA256": base64.b64encode(bytes.fromhex(receipt["sha256"])).decode()}
        stage = shared_workers.S3Staging(s3, "stage", clock=lambda: clock[0])
        assert coordinator.closure_transfer("host-a", worker, lease, "session", stage, receipt)["result_ref"] == lease
        with pytest.raises(Rejected, match="closure size"):
            coordinator.closure_transfer("host-a", worker, lease, "session", stage, receipt | {"size": 4 * 2**30})
        assert coordinator.release("host-a", worker, lease, "session", True, result_ref=lease,
                                   result=receipt, staging=stage)["state"] == "staged"
        assert coordinator.publication_candidate(key)["publication_window_open"] is True
        assert coordinator.publication_candidate(key)["result_disk_bytes"] == 4 * 2**30
        clock[0] += 2401
        assert coordinator.publication_candidate(key)["publication_window_open"] is True
        assert coordinator.release("host-a", worker, lease, "session", True)["state"] == "staged"
        clock[0] += 240
        assert coordinator.publication_candidate(key)["publication_window_open"] is False
        return
    if scenario == "oversize":
        outcome = {"reason": "result_too_large", "cache_shutdown": "clean",
                   "required_bytes": 5 * 2**30, "available_bytes": 4 * 2**30}
        assert coordinator.release("host-a", worker, lease, "session", True, outcome=outcome)["state"] == "failed"
        assert status(coordinator)["detail"]["outcome"] == outcome
        return
    if scenario == "cancel":
        coordinator.request_cancel(key)
        reason = "cancelled"
        assert renew(20)["drain_reason"] == reason
    else:
        for number in range(1, 11):
            renew(number if scenario != "stalled" else None)
        detail = status(coordinator)["detail"]
        if scenario != "stalled":
            assert detail["review_decision"] == "continue"
            assert detail["progress"] == 10
            assert coordinator.store.get("host#host-a")[1]["lease"] == lease
            assert status(coordinator)["attempt"] == 1
            if scenario == "progress":
                return
            reason = "build_deadline"
        else:
            assert detail["review_decision"] == "progress_unverified"
            reason = "build_deadline"
        for _ in range(9):
            assert "drain_reason" not in renew()
        assert renew()["drain_reason"] == reason
    with pytest.raises(Rejected, match="cannot transfer"):
        coordinator.closure_transfer("host-a", worker, lease, "session", stage)
    assert coordinator.store.get("host#host-a")[1]["lease"] == lease
    clock[0] += 61
    with pytest.raises(Rejected, match="owning session"):
        coordinator.release("host-a", worker, lease, "different-session", True)
    assert coordinator.store.get("host#host-a")[1]["lease"] == lease
    outcome = {"reason": reason, "cache_shutdown": "clean"}
    expected = "cancelled" if scenario == "cancel" else "failed"
    assert coordinator.release("host-a", worker, lease, "session", True, outcome=outcome)["state"] == expected
    assert status(coordinator)["detail"]["outcome"] == outcome
    assert "lease" not in coordinator.store.get("host#host-a")[1]
    assert coordinator.claim("host-a", worker, "next", True, plan["protocol"], job) == {"state": "idle"}


def test_closure_only_authorizes_the_right_worker_attempt_and_immutable_result(queue):
    _, clock, coordinator = queue
    plan = {"protocol": "offline-closure-v1", "commit": "a" * 40, "attribute": "packages.x86_64-linux.report",
            "expression_sha256": "b" * 64, "input_sha256": "c" * 64, "input_bytes": 159,
            "store_path": f"/nix/store/{'a' * 32}-report", "trusted_hosts": ["host-a"]}
    job = shared_workers.digest("execution-1")
    launch(coordinator, clock[0], execution_policy="shared-closure", worker_plan=plan,
           target=f".#{plan['attribute']}", commit=plan["commit"])
    worker = enroll(coordinator)
    other = enroll(coordinator, "other-host")
    assert coordinator.claim("host-a", worker, "fixture-session", True) == {"state": "idle"}
    assert coordinator.claim("other-host", other, "outside", True, plan["protocol"], job) == {"state": "idle"}
    grant = coordinator.claim("host-a", worker, "session", True, plan["protocol"], job)
    lease = grant["lease"]
    s3 = Mock()
    s3.generate_presigned_url.return_value = "https://stage.s3.eu-central-1.amazonaws.com/token"
    staging = shared_workers.S3Staging(s3, "stage", clock=lambda: clock[0])
    with pytest.raises(Rejected, match="cannot transfer"):
        coordinator.closure_transfer("host-a", worker, lease, "another-session", staging)
    coordinator.closure_transfer("host-a", worker, lease, "session", staging)
    assert [call.kwargs["Params"]["Key"] for call in s3.generate_presigned_url.call_args_list] == [
        f"closure-inputs/{plan['input_sha256']}.export", f"closure-inputs/{plan['expression_sha256']}.json",
    ]
    result = {"size": 312, "sha256": "d" * 64}
    checksum = base64.b64encode(bytes.fromhex(result["sha256"])).decode()
    upload = coordinator.closure_transfer("host-a", worker, lease, "session", staging, result)
    key = f"attempts/{job}/1/{lease}/closure.export"
    assert upload["result_ref"] == lease
    assert s3.generate_presigned_url.call_args.kwargs["Params"] == {
        "Bucket": "stage", "Key": key, "ChecksumSHA256": checksum, "ContentLength": 312, "IfNoneMatch": "*",
    }
    s3.head_object.return_value = {"ContentLength": 311, "ChecksumSHA256": checksum}
    with pytest.raises(Rejected, match="disagrees"):
        coordinator.release("host-a", worker, lease, "session", True, lease, result, staging)
    assert status(coordinator)["state"] == "assigned"
    s3.head_object.return_value["ContentLength"] = 312
    assert coordinator.release("host-a", worker, lease, "session", True, lease, result, staging) == {"state": "staged"}
    assert coordinator.release("host-a", worker, lease, "session", True, lease, result, staging) == {"state": "staged"}
    candidate = coordinator.publication_candidate(f"job#{job}")
    assert candidate["worker_host"] == "host-a" and candidate["worker_plan"] == plan
    receipt = {"job": job, "attempt": 1, "result_ref": lease, "store_path": plan["store_path"],
               "result_sha256": result["sha256"]}
    with pytest.raises(Rejected, match="accepted attempt"):
        coordinator.mark_published(f"job#{job}", receipt | {"result_sha256": "e" * 64})
    assert coordinator.mark_published(f"job#{job}", receipt)["state"] == "published"
    assert coordinator.store.get("host#host-a")[1].get("lease") is None


class S3ClientError(Exception):
    def __init__(self, code):
        self.response = {"Error": {"Code": code}}


@pytest.mark.parametrize("recover", [False, True])
def test_missing_upload_frees_the_worker_and_denied_access_does_not(queue, recover):
    _, clock, coordinator = queue
    plan = {"protocol": "offline-closure-v1", "commit": "a" * 40, "attribute": "packages.x86_64-linux.report",
            "expression_sha256": "b" * 64, "input_sha256": "c" * 64, "input_bytes": 159,
            "store_path": f"/nix/store/{'a' * 32}-report", "trusted_hosts": ["host-a"]}
    launch(coordinator, clock[0], execution_policy="shared-closure", worker_plan=plan,
           target=f".#{plan['attribute']}", commit=plan["commit"])
    token = enroll(coordinator)
    lease = coordinator.claim("host-a", token, "session", True, plan["protocol"])["lease"]
    s3 = Mock(exceptions=SimpleNamespace(ClientError=S3ClientError))
    stage = shared_workers.S3Staging(s3, "stage", clock=lambda: clock[0])
    coordinator.closure_transfer("host-a", token, lease, "session", stage, {"size": 312, "sha256": "d" * 64})
    if recover:
        clock[0] += 61
    event = {
        "routeKey": "POST /release",
        "headers": {"content-type": "application/json", "authorization": f"Bearer {token}"},
        "body": json.dumps({"host": "host-a", "session": "session", "lease": lease, "stopped": True}
                           | ({"recover_expired": True} if recover else {})),
    }
    # S3 hides a missing key behind 403 without s3:ListBucket. The code must not guess.
    s3.head_object.side_effect = S3ClientError("403")
    with pytest.raises(S3ClientError):
        shared_workers.worker_http(coordinator, event, stage)
    assert coordinator.store.get("host#host-a")[1]["lease"] == lease

    s3.head_object.side_effect = S3ClientError("404")
    reply = shared_workers.worker_http(coordinator, event, stage)
    assert reply["statusCode"] == 200 and json.loads(reply["body"]) == {"state": "queued"}
    assert "lease" not in coordinator.store.get("host#host-a")[1]


@pytest.mark.parametrize(("blocked", "expected"), [(16, "assigned"), (63, "assigned"), (64, "idle")])
def test_claim_looks_past_ineligible_jobs_up_to_a_limit(queue, blocked, expected):
    _, clock, coordinator = queue
    plan = {"protocol": "offline-closure-v1", "commit": "a" * 40, "attribute": "packages.x86_64-linux.report",
            "expression_sha256": "b" * 64, "input_sha256": "c" * 64, "input_bytes": 159,
            "store_path": f"/nix/store/{'a' * 32}-report", "trusted_hosts": ["another-host"]}
    for index in range(blocked):
        launch(coordinator, clock[0], execution=f"blocked-{index}", execution_policy="shared-closure",
               worker_plan=plan, target=f".#{plan['attribute']}", commit=plan["commit"])
    launch(coordinator, clock[0], execution="eligible", ttl_seconds=600)
    token = enroll(coordinator)
    assert coordinator.claim("host-a", token, "session", True)["state"] == expected


def test_staging_and_execution_identity(queue):
    client, clock, coordinator = queue
    assert launch(coordinator, clock[0])["state"] == "queued"
    assert launch(coordinator, clock[0])["attempt"] == 0
    with pytest.raises(Rejected, match="different inputs"):
        launch(coordinator, clock[0], ttl_seconds=181)
    for overrides in ({"target": ".#arbitrary"}, {"ttl_seconds": True}, {"ttl_seconds": 901}):
        with pytest.raises(Rejected, match="bounded fixture"):
            launch(coordinator, clock[0], **overrides)
    token = enroll(coordinator)
    lease = coordinator.claim("host-a", token, "session", True)["lease"]
    result = coordinator.release("host-a", token, lease, "session", True, "fixture-output")
    assert result == {"state": "staged"}
    assert status(coordinator) == {"state": "staged", "attempt": 1, "result_ref": "fixture-output"}
    assert coordinator.release("host-a", token, lease, "session", True) == {"state": "staged"}
    assert token not in json.dumps(client.items)


@pytest.mark.parametrize("same_host", [True, False])
def test_two_claims_cannot_own_one_slot_or_job(queue, same_host):
    client, clock, coordinator = queue
    launch(coordinator, clock[0])
    token_a = enroll(coordinator)
    token_b = token_a if same_host else enroll(coordinator, "host-b")
    other = Coordinator(DynamoQueue(client, "test"), clock=lambda: clock[0])
    if same_host:
        launch(coordinator, clock[0], execution="other")
        candidates = other.store.candidates
        other.store.candidates = lambda scope, now: list(candidates(scope, now))[::-1]
    client.before_write = Barrier(2, timeout=5).wait

    def claim(service, host, token, session):
        try:
            return service.claim(host, token, session, True)["state"]
        except QueueConflict:
            return "contended"

    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(claim, coordinator, "host-a", token_a, "session-a")
        b = pool.submit(claim, other, "host-a" if same_host else "host-b", token_b, "session-b")
        assert sorted([a.result(), b.result()]) == ["assigned", "contended"]
    assert sum(json.loads(i["record"]["S"]).get("state") == "assigned"
               for i in client.items.values()) == 1


def test_expired_lease_requires_stop_and_has_one_replacement(queue):
    _, clock, coordinator = queue
    launch(coordinator, clock[0])
    token_a = enroll(coordinator)
    token_b = enroll(coordinator, "host-b")
    first = coordinator.claim("host-a", token_a, "initial", True)["lease"]
    with pytest.raises(Rejected, match="owning session"):
        coordinator.release("host-a", token_a, first, "replacement", True)
    clock[0] += 61
    assert coordinator.claim("host-a", token_a, "replacement", True) == {
        "state": "cleanup_required", "lease": first, "recoverable": True,
        "job": shared_workers.digest("execution-1"),
    }
    assert coordinator.claim("host-b", token_b, "other", True) == {"state": "idle"}
    with pytest.raises(Rejected, match="stop must be confirmed"):
        coordinator.release("host-a", token_a, first, "replacement", False)
    assert coordinator.release("host-a", token_a, first, "initial", True, "stale") == {"state": "queued"}
    second = coordinator.claim("host-b", token_b, "other", True)["lease"]
    assert coordinator.release("host-a", token_a, first, "initial", True, "stale") == {"state": "queued"}
    assert coordinator.release("host-b", token_b, second, "other", True) == {"state": "failed"}
    assert status(coordinator) == {"state": "failed", "attempt": 2, "result_ref": None}


def test_scope_deadline_and_revocation(queue):
    _, clock, coordinator = queue
    launch(coordinator, clock[0], ttl_seconds=30)
    for host, project, system in (("other", "other", "x86_64-linux"),
                                  ("arm", "demo", "aarch64-linux")):
        token = enroll(coordinator, host, project, system)
        assert coordinator.claim(host, token, "session", True) == {"state": "idle"}
    token = enroll(coordinator)
    active = coordinator.claim("host-a", token, "session", True)
    assert active["valid_for_seconds"] == 30
    assert coordinator.renew("host-a", token, active["lease"], "session") == {"valid_for_seconds": 30}
    coordinator.set_mode("host-a", "revoked")
    with pytest.raises(Rejected, match="renewed"):
        coordinator.renew("host-a", token, active["lease"], "session")
    clock[0] += 30
    assert status(coordinator)["state"] == "cleanup_pending"
    assert coordinator.release("host-a", token, active["lease"], "session", True, "late") == {
        "state": "expired",
    }
    assert status(coordinator)["state"] == "expired"


def test_registration_cannot_skip_observe_or_reuse_invite(queue):
    client, clock, coordinator = queue
    invitation = coordinator.invite("host-a", "demo", "x86_64-linux")["invitation"]
    with pytest.raises(Rejected, match="invalid or expired"):
        coordinator.enroll("other", invitation)
    token = coordinator.enroll("host-a", invitation)["token"]
    with pytest.raises(Rejected, match="invalid or expired"):
        coordinator.enroll("host-a", invitation)
    assert invitation not in json.dumps(client.items)
    launch(coordinator, clock[0])
    assert coordinator.claim("host-a", token, "session", True) == {"state": "idle"}
    with pytest.raises(Rejected, match="mode change"):
        coordinator.set_mode("host-a", "enabled", "wrong")


def test_expired_invitation_can_be_replaced_for_the_same_host(queue):
    _, clock, coordinator = queue
    old = coordinator.invite("host-a", "demo", "x86_64-linux")["invitation"]
    with pytest.raises(Rejected, match="active invitation"):
        coordinator.invite("host-a", "demo", "x86_64-linux")
    clock[0] += 601
    new = coordinator.invite("host-a", "demo", "x86_64-linux")["invitation"]
    with pytest.raises(Rejected, match="invalid or expired"):
        coordinator.enroll("host-a", old)
    coordinator.enroll("host-a", new)
    with pytest.raises(Rejected, match="already registered"):
        coordinator.invite("host-a", "demo", "x86_64-linux")


def api_event(route, request, token=None):
    headers = {"content-type": "application/json"}
    if token is not None:
        headers["authorization"] = f"Bearer {token}"
    return {"version": "2.0", "routeKey": f"POST {route}",
            "headers": headers, "body": json.dumps(request)}


def test_http_transport_only_accepts_worker_routes_and_header_credentials(queue):
    client, clock, coordinator = queue
    token = enroll(coordinator)
    launch(coordinator, clock[0])
    worker = {"host": "host-a", "session": "once", "ready": True,
              "action": "set_mode", "token": token}
    for path in ("/invite", "/status", "/enqueue", "/set_mode"):
        assert shared_workers.worker_http(coordinator, api_event(path, worker, token))["statusCode"] == 404
    assert shared_workers.worker_http(coordinator, api_event("/claim", worker))["statusCode"] == 401
    assert shared_workers.worker_http(coordinator, api_event("/claim", worker, "a" * 64))["statusCode"] == 403
    assert shared_workers.worker_http(coordinator, api_event("/claim", [], token))["statusCode"] == 400
    assert shared_workers.worker_http(coordinator, api_event("/claim", {"blob": "a" * 4097}, token))["statusCode"] == 413
    def collide():
        raise TransactionCanceled("TransactionConflict")

    client.before_write = collide
    assert shared_workers.worker_http(coordinator, api_event("/claim", worker, token))["statusCode"] == 503
    client.before_write = None
    response = shared_workers.worker_http(coordinator, api_event("/claim", worker, token))
    assert response["statusCode"] == 200 and token not in response["body"]
    assert json.loads(response["body"])["state"] == "assigned"


@pytest.mark.skipif(shutil.which("openssl") is None, reason="OpenSSL needed for loopback TLS")
def test_worker_client_through_tls_and_transactional_queue(queue, tmp_path, monkeypatch):
    _, clock, coordinator = queue
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
                    "-keyout", str(key), "-out", str(cert)], check=True, capture_output=True)
    observed = []
    commands = []
    lost_release = True

    class Gateway(BaseHTTPRequestHandler):
        def do_POST(self):
            nonlocal lost_release
            event = {"version": "2.0", "routeKey": f"POST {self.path}",
                     "headers": {key.lower(): value for key, value in self.headers.items()},
                     "body": self.rfile.read(int(self.headers["Content-Length"])).decode()}
            observed.append(self.path)
            response = shared_workers.worker_http(coordinator, event)
            # Simulate a committed release whose response did not reach the worker.
            if self.path == "/release" and lost_release:
                lost_release = False
                response = {"statusCode": 503, "headers": {}, "body": ""}
            self.send_response(response["statusCode"])
            for name, value in response["headers"].items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(response["body"].encode())

    image = tmp_path / "fixture.raw"
    image.write_bytes(b"fixture")
    limits = VmLimits(1, 256, 2**20, 2**20, 16, 20, 2**20)
    ticks = [100.0]
    observations = iter(["SubState=running\nExecMainStatus=0", "SubState=exited\nExecMainStatus=0"])

    def systemd_run(args, **kwargs):
        commands.append(args)

    def systemd_state(*args, **kwargs):
        ticks[0] += 32
        clock[0] += 32
        return next(observations)

    with ThreadingHTTPServer(("127.0.0.1", 0), Gateway) as server:
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, key)
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            client = WorkerClient.from_endpoint(
                f"https://localhost:{server.server_port}", "host-a", ca=cert,
            )
            client.enroll(coordinator.invite("host-a", "demo", "x86_64-linux")["invitation"])
            launch(coordinator, clock[0])
            assert client.request("/claim", ready=True) == {"state": "idle"}
            coordinator.set_mode("host-a", "enabled", "demo")
            assert client.request("/claim", ready=False) == {"state": "idle"}

            import time
            from types import SimpleNamespace
            worker_time = SimpleNamespace(monotonic=lambda: ticks[0], sleep=lambda _: None)
            monkeypatch.setattr("nix_aws.worker_client.time", worker_time)
            monkeypatch.setattr(
                "nix_aws.worker_vm.time", SimpleNamespace(sleep=lambda _: time.sleep(0)),
            )
            monkeypatch.setattr(
                "nix_aws.worker_vm.subprocess",
                SimpleNamespace(run=systemd_run, check_output=systemd_state),
            )

            def stage_result(grant):
                assert commands[-1][:3] == ["systemctl", "--user", "stop"]
                assert grant["target"] == ".#fixture"
                return "fixture-result"

            result = run_worker_fixture(
                client, image, hashlib.sha256(b"fixture").hexdigest(), tmp_path, limits,
                lambda: ProtectionSample(False, True), stage_result=stage_result,
            )
        finally:
            server.shutdown()
            thread.join(timeout=3)
    assert result["exit_code"] == 0
    assert result["release"] == {"state": "staged"}
    assert observed == [
        "/enroll", "/claim", "/claim", "/claim", "/renew", "/renew", "/release", "/release",
    ]
    assert status(coordinator) == {"state": "staged", "attempt": 1, "result_ref": "fixture-result"}
    assert not list(tmp_path.glob("nix-build-vm-*"))


def test_publication_candidate_is_bound_to_coordinators_staged_attempt(queue):
    _, clock, coordinator = queue
    launch(coordinator, clock[0])
    request = {"action": "publication_candidate", "execution_id": "execution-1"}
    with pytest.raises(Rejected, match="eligible staged result"):
        dispatch(coordinator, request)
    token = enroll(coordinator)
    first = coordinator.claim("host-a", token, "session", True)["lease"]
    clock[0] += 61
    coordinator.release("host-a", token, first, "session", True, "late")
    with pytest.raises(Rejected, match="eligible staged result"):
        dispatch(coordinator, request)
    second = coordinator.claim("host-a", token, "session", True)["lease"]
    coordinator.release("host-a", token, second, "session", True, "eligible")
    assert dispatch(coordinator, request) == {
        "state": "staged", "job": shared_workers.digest("execution-1"), "project": "demo",
        "system": "x86_64-linux", "target": ".#fixture", "attempt": 2, "result_ref": "eligible",
    }
    api = api_event("/publication_candidate", {"execution_id": "execution-1"}, token)
    assert shared_workers.worker_http(coordinator, api)["statusCode"] == 404


def test_staging_upload_grant_only_for_live_attempt_and_pinned_nar(queue):
    _, clock, coordinator = queue
    job = shared_workers.digest("execution-1")
    store_hash = "0" * 32
    nar_hash = "A" * 43 + "="
    payload = json.dumps({
        "job": job, "project": "demo", "system": "x86_64-linux",
        "paths": {f"/nix/store/{store_hash}-result": {"narSize": 128, "narHash": f"sha256-{nar_hash}"}},
    }).encode()
    calls = []

    class StagingBucket:
        def get_object(self, *, Bucket, Key):
            assert Bucket == "bucket" and Key == f"manifests/{job}.json"
            return {"Body": BytesIO(payload)}

        def generate_presigned_url(self, action, **kwargs):
            calls.append((action, kwargs))
            return "https://bucket.s3.eu-central-1.amazonaws.com/result?signature=mock"

    s3 = shared_workers.S3Staging(StagingBucket(), "bucket", clock=lambda: clock[0])
    launch(coordinator, clock[0], staging_manifest_sha256=hashlib.sha256(payload).hexdigest())
    token = enroll(coordinator)
    lease = coordinator.claim("host-a", token, "owner", True)["lease"]

    def upload(session="owner", selected_hash=store_hash, staging=s3):
        event = api_event("/upload", {"host": "host-a", "session": session, "lease": lease,
                                     "store_hash": selected_hash}, token)
        return shared_workers.worker_http(coordinator, event, staging)

    assert upload(staging=None)["statusCode"] == 404
    assert upload(session="other")["statusCode"] == 409
    assert upload(selected_hash="1" * 32)["statusCode"] == 409
    with pytest.raises(Rejected, match="staging prefix"):
        coordinator.release("host-a", token, lease, "owner", True, result_ref="other")
    response = upload()
    assert response["statusCode"] == 200 and token not in response["body"]
    grant = json.loads(response["body"])
    assert grant["result_ref"] == lease
    assert grant["headers"] == {
        "Content-Length": "128", "x-amz-checksum-sha256": nar_hash, "If-None-Match": "*",
    }
    assert calls == [("put_object", {
        "Params": {"Bucket": "bucket", "Key": f"attempts/{job}/1/{lease}/{store_hash}.nar",
                   "ContentLength": 128, "ChecksumSHA256": nar_hash, "IfNoneMatch": "*"},
        "ExpiresIn": 45, "HttpMethod": "PUT",
    })]
    payload += b" "
    assert upload()["statusCode"] == 409
    payload = payload[:-1]
    coordinator.release("host-a", token, lease, "owner", True, result_ref=lease)
    assert upload()["statusCode"] == 409
    assert coordinator.publication_candidate(f"job#{job}")["staging_manifest_sha256"] == (
        hashlib.sha256(payload).hexdigest()
    )


def test_staging_signing_rechecks_expiry_after_manifest_fetch(queue):
    _, clock, coordinator = queue
    job = shared_workers.digest("execution-1")
    store_hash = "0" * 32
    payload = json.dumps({
        "job": job, "project": "demo", "system": "x86_64-linux",
        "paths": {f"/nix/store/{store_hash}-result": {"narSize": 1, "narHash": "sha256-" + "A" * 43 + "="}},
    }).encode()

    class SlowBucket:
        def get_object(self, **kwargs):
            clock[0] += 60
            return {"Body": BytesIO(payload)}

    stage = shared_workers.S3Staging(SlowBucket(), "bucket", clock=lambda: clock[0])
    launch(coordinator, clock[0], staging_manifest_sha256=hashlib.sha256(payload).hexdigest())
    token = enroll(coordinator)
    lease = coordinator.claim("host-a", token, "owner", True)["lease"]
    with pytest.raises(Rejected, match="expired while preparing"):
        coordinator.upload_grant("host-a", token, lease, "owner", store_hash, stage)


def test_publication_receipt_is_bound_to_attempt_and_idempotent(queue):
    _, clock, coordinator = queue
    launch(coordinator, clock[0], staging_manifest_sha256="b" * 64)
    key = f"job#{shared_workers.digest('execution-1')}"
    token = enroll(coordinator)
    lease = coordinator.claim("host-a", token, "owner", True)["lease"]
    root = f"/nix/store/{'a' * 32}-fixture"
    receipt = {"job": key.removeprefix("job#"), "attempt": 1, "result_ref": lease, "store_path": root}
    with pytest.raises(Rejected, match="accepted attempt"):
        coordinator.mark_published(key, receipt)
    coordinator.release("host-a", token, lease, "owner", True, result_ref=lease)
    with pytest.raises(Rejected, match="accepted attempt"):
        coordinator.mark_published(key, receipt | {"attempt": 2})
    with pytest.raises(Rejected, match="accepted attempt"):
        coordinator.mark_published(key, receipt | {"result_ref": "old-lease"})
    worker_event = api_event("/mark_published", receipt, token)
    assert shared_workers.worker_http(coordinator, worker_event)["statusCode"] == 404
    request = {"action": "mark_published", "execution_id": "execution-1", "receipt": receipt}
    expected = {"state": "published", "attempt": 1, "store_path": root}
    assert dispatch(coordinator, request) == expected
    assert dispatch(coordinator, request) == expected
    assert status(coordinator) == expected | {"result_ref": lease}
    assert coordinator.claim("host-a", token, "owner", True) == {"state": "idle"}


def test_worker_handler_pins_the_s3_presign_endpoint_to_its_region(monkeypatch):
    import sys
    from unittest.mock import Mock

    s3 = Mock()
    monkeypatch.setitem(sys.modules, "boto3", SimpleNamespace(client=s3))
    monkeypatch.setitem(sys.modules, "botocore.config", SimpleNamespace(Config=dict))
    monkeypatch.setenv("AWS_REGION", "eu-central-1")
    monkeypatch.setenv("STAGING_BUCKET", "fixture-stage")
    coordinator = object()
    monkeypatch.setattr(shared_workers, "_coordinator", lambda: coordinator)
    monkeypatch.setattr(shared_workers, "worker_http", lambda service, event, stage: stage.bucket)
    assert shared_workers.worker_http_handler({}, None) == "fixture-stage"
    s3.assert_called_once_with(
        "s3", region_name="eu-central-1", endpoint_url="https://s3.eu-central-1.amazonaws.com",
        config={"signature_version": "s3v4", "s3": {"addressing_style": "virtual"}},
    )


def test_operator_resumes_an_existing_attempt_without_a_worker(queue):
    _, clock, coordinator = queue
    prefix = "arn:aws:states:eu-central-1:123:execution:build:"
    original, recovery = prefix + "original", prefix + "delivery"
    key = f"job#{shared_workers.digest(original)}"
    coordinator.enqueue(key, {
        "project": "demo", "system": "x86_64-linux", "target": ".#fixture",
        "ttl_seconds": 900, "staging_manifest_sha256": "b" * 64,
    }, datetime.fromtimestamp(clock[0], UTC).isoformat())
    token = enroll(coordinator)
    lease = coordinator.claim("host-a", token, "owner", True)["lease"]
    request = {"action": "resume_publication", "execution_id": recovery, "original_execution_id": original}
    with pytest.raises(Rejected, match="eligible staged result"):
        dispatch(coordinator, request)
    coordinator.release("host-a", token, lease, "owner", True, result_ref=lease)
    clock[0] += 901
    candidate = dispatch(coordinator, request)
    assert (candidate["job"], candidate["attempt"], candidate["result_ref"]) == (key[4:], 1, lease)
    assert coordinator.claim("host-a", token, "owner", True) == {"state": "idle"}
    with pytest.raises(Rejected, match="this deployment"):
        dispatch(coordinator, request | {"original_execution_id": original.replace(":123:", ":321:")})
    root = f"/nix/store/{'a' * 32}-fixture"
    coordinator.mark_published(key, {k: candidate[k] for k in ("job", "attempt", "result_ref")}
                               | {"store_path": root})
    assert dispatch(coordinator, request) == {"state": "published", "store_path": root}
