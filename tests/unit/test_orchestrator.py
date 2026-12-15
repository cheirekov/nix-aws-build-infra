"""Unit tests for the Step Functions build orchestrator.

boto3 is a Lambda-runtime dependency, so the tests inject mock boto3/botocore
modules and load the orchestrator against them. No AWS calls are made.
"""

import datetime as dt
import importlib.util
import json
import pathlib
import sys
import types
from unittest import mock

import pytest

ORCHESTRATOR_PATH = (
    pathlib.Path(__file__).resolve().parents[2] / "infra" / "lambda" / "orchestrator.py"
)


class FakeClientError(Exception):
    def __init__(self, response):
        self.response = response
        super().__init__(str(response))


@pytest.fixture
def orch(monkeypatch):
    env = {
        "PROJECT_NAME": "proj",
        "AWS_REGION": "eu-central-1",
        "CACHE_URL": "https://cache.example.test",
        "JOBS_TABLE": "proj-jobs",
        "KMS_KEY_ID": "key-1",
        "INSTANCE_PROFILE": "proj-local-runner",
        "SECURITY_GROUP_ID": "sg-1",
        "SUBNET_IDS": '["subnet-1"]',
        "MONTHLY_BUDGET_USD": "25",
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)

    clients = {
        "ec2": mock.MagicMock(), "ssm": mock.MagicMock(),
        "sns": mock.MagicMock(), "dynamodb": mock.MagicMock(),
    }
    boto3_mod = types.ModuleType("boto3")
    boto3_mod.client = mock.MagicMock(side_effect=lambda service, region_name=None: clients[service])
    ddb_resource = mock.MagicMock()
    ddb_client = clients["dynamodb"]
    ddb_resource.meta.client = ddb_client
    table = mock.MagicMock()
    ddb_resource.Table.return_value = table
    boto3_mod.resource = mock.MagicMock(return_value=ddb_resource)

    botocore_mod = types.ModuleType("botocore")
    exceptions_mod = types.ModuleType("botocore.exceptions")
    exceptions_mod.ClientError = FakeClientError
    exceptions_mod.BotoCoreError = type("FakeBotoCoreError", (Exception,), {})
    botocore_mod.exceptions = exceptions_mod
    monkeypatch.setitem(sys.modules, "boto3", boto3_mod)
    monkeypatch.setitem(sys.modules, "botocore", botocore_mod)
    monkeypatch.setitem(sys.modules, "botocore.exceptions", exceptions_mod)

    spec = importlib.util.spec_from_file_location("orchestrator_under_test", ORCHESTRATOR_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.ddb = ddb_client
    mod.table = table
    mod._now = lambda: 10_000
    return mod, clients, ddb_client, table


def _job(**overrides):
    base = {
        "job_id": "abc123",
        "installable": ".#x",
        "system": "x86_64-linux",
        "profile": "standard",
        "out_path": "/nix/store/out123-x",
        "drv_path": "/nix/store/abc123-x.drv",
        "source_kind": "flake",
        "source_ref": ".#x",
        "attempts": 0,
        "execution_id": "execution-1",
        "reserved": True,
        "build_deadline": 20_000,
    }
    base.update(overrides)
    return base



def _attempt(**overrides):
    fields = {
        "attempts": 1, "attempt_token": "attempt-1", "started_at": 9_970,
        "instance_id": "i-1", "fleet_id": "fleet-1", "launch_template_id": "lt-1",
    }
    return _job(**(fields | overrides))


def _ssm_value(value):
    return {"Parameter": {"Value": json.dumps(value)}}


def _mock_provision(orch):
    _mod, clients, _ddb, _table = orch
    clients["ssm"].get_parameter.side_effect = lambda *, Name: (
        _ssm_value({"build_job_cache_policy": {"substituters": ["https://cache.example.test"]}})
        if Name.endswith("/config/provisioner")
        else {"Parameter": {"Value": "ami-123"}}
    )
    clients["ec2"].create_launch_template.return_value = {
        "LaunchTemplate": {"LaunchTemplateId": "lt-1"}
    }
    clients["ec2"].describe_images.return_value = {"Images": [{"ImageId": "ami-123"}]}
    clients["ec2"].create_fleet.return_value = {
        "FleetId": "fleet-1", "Instances": [{"InstanceIds": ["i-1"]}],
    }


def _missing_parameter():
    return FakeClientError({"Error": {"Code": "ParameterNotFound"}})


def _worker_config(ssm):
    return next(
        json.loads(call.kwargs["Value"]) for call in reversed(ssm.put_parameter.call_args_list)
        if call.kwargs["Type"] == "SecureString"
    )


def _empty_fleet(*error_codes):
    return {
        "FleetId": "fleet-empty", "Instances": [],
        "Errors": [{"ErrorCode": code} for code in error_codes],
    }


def _response(status):
    resp = mock.MagicMock()
    resp.status = status
    resp.__enter__ = lambda self: self
    resp.__exit__ = lambda *args: False
    return resp


def test_check_cache_hit(orch, monkeypatch):
    mod = orch[0]
    monkeypatch.setattr(mod.urllib.request, "urlopen", lambda *a, **k: _response(200))
    result = mod.check_cache(_job())
    assert result["cached"] is True
    assert result["state"] == "completed"
    assert result["result_path"] == "/nix/store/out123-x"


def test_check_cache_miss(orch, monkeypatch):
    mod = orch[0]

    def raise_404(*_a, **_k):
        raise mod.urllib.error.HTTPError("url", 404, "Not Found", {}, None)

    monkeypatch.setattr(mod.urllib.request, "urlopen", raise_404)
    result = mod.check_cache(_job())
    assert result["cached"] is False


def test_reserve_new_job(orch, monkeypatch):
    mod, _clients, ddb, _table = orch
    monkeypatch.setattr(mod, "_monthly_cost", lambda: 0.0)
    ddb.put_item.return_value = {}
    result = mod.reserve(_job())
    assert result["reserved"] is True
    assert result["deduplicated"] is False
    assert result["attempts"] == 0
    assert ddb.put_item.call_args.kwargs["ConditionExpression"]


def test_reserve_dedup_active(orch, monkeypatch):
    mod, _clients, ddb, table = orch
    monkeypatch.setattr(mod, "_monthly_cost", lambda: 0.0)
    ddb.put_item.side_effect = FakeClientError({"Error": {"Code": "ConditionalCheckFailedException"}})
    table.get_item.return_value = {"Item": {"state": "building", "result_path": ""}}
    result = mod.reserve(_job())
    assert result["reserved"] is False
    assert result["deduplicated"] is True
    assert result["state"] == "building"


def test_reserve_budget_ceiling(orch, monkeypatch):
    mod = orch[0]
    monkeypatch.setattr(mod, "_monthly_cost", lambda: 1000.0)
    result = mod.reserve(_job())
    assert result["reserved"] is False
    assert result["state"] == "failed"
    assert result["error"]["kind"] == "infra"


def test_reserve_replay_does_not_double_count_budget(orch, monkeypatch):
    mod, _clients, ddb, table = orch
    table.get_item.return_value = {"Item": {"execution_id": "execution-1", "build_deadline": 14_000}}
    monkeypatch.setattr(mod, "_monthly_cost", lambda: pytest.fail("reservation already exists"))
    assert mod.reserve(_job())["build_deadline"] == 14_000
    ddb.put_item.assert_not_called()


def test_provision_launches_worker(orch):
    mod, clients, ddb, _table = orch
    _mock_provision(orch)
    clients["ec2"].create_fleet.return_value = {
        "FleetId": "fleet-1", "Instances": [{"InstanceIds": ["i-1"]}],
    }
    result = mod.provision(mod.prepare_attempt(_job()))
    assert result["instance_id"] == "i-1"
    assert result["fleet_id"] == "fleet-1"
    assert result["attempts"] == 1
    assert result["state"] == "building"
    fleet = clients["ec2"].create_fleet.call_args.kwargs
    assert fleet["Type"] == "instant"
    assert fleet["SpotOptions"]["MaxTotalPrice"] == "0.35"
    config = _worker_config(clients["ssm"])
    assert (config["max_jobs"], config["cores"]) == (2, 4)
    assert config["cache_policy"]["substituters"] == ["https://cache.example.test"]
    assert config["attempt_token"] == result["attempt_token"]
    ddb.update_item.assert_called_once()


def test_provision_retries_capacity(orch):
    mod, clients, _ddb, _table = orch
    _mock_provision(orch)
    clients["ec2"].create_fleet.side_effect = [
        {"FleetId": "fleet-0", "Instances": [], "Errors": [
            {"LaunchTemplateAndOverrides": {"Overrides": {"InstanceType": "c7i.4xlarge"}}},
        ]},
        {"FleetId": "fleet-1", "Instances": [{"InstanceIds": ["i-1"]}]},
    ]
    result = mod.provision(mod.prepare_attempt(_job()))
    assert result["instance_id"] == "i-1"
    assert clients["ec2"].create_fleet.call_count == 2


@pytest.mark.parametrize("error_as_exception", [False, True])
def test_spot_capacity_retry_cleans_up_and_keeps_build_profile(orch, error_as_exception):
    mod, clients, _ddb, _table = orch
    _mock_provision(orch)
    ec2, ssm = clients["ec2"], clients["ssm"]
    capacity_error = (FakeClientError({"Error": {"Code": "UnfulfillableCapacity"}})
                      if error_as_exception else _empty_fleet("UnfulfillableCapacity"))
    ec2.create_fleet.side_effect = [capacity_error, ec2.create_fleet.return_value]
    job = mod.provision(mod.prepare_attempt(_job(profile="large", workload="memory-heavy")))
    first_token = job["attempt_token"]
    assert job["capacity_unavailable"]
    assert job["error"]["kind"] == "spot_capacity"
    assert job["attempts"] == 1
    mod._now = lambda: 10_012
    assert mod.cleanup(job).get("worker_seconds", 0) == 0
    if not error_as_exception:
        ec2.delete_fleets.assert_called_once_with(FleetIds=["fleet-empty"], TerminateInstances=True)
    ec2.delete_launch_template.assert_called_once_with(LaunchTemplateId="lt-1")
    assert {call.kwargs["Name"].rsplit("/", 1)[-1] for call in ssm.delete_parameter.call_args_list} == {
        "config", "heartbeat", "status",
    }
    ec2.terminate_instances.assert_not_called()

    waiting = mod.capacity_retry_decision(job)
    marker = json.loads(ssm.put_parameter.call_args.kwargs["Value"])
    assert marker["state"] == "waiting_for_capacity"
    assert marker["next_retry_at"] == 10_012 + waiting["capacity_wait_seconds"]
    retry_at = marker["next_retry_at"]
    mod._now = lambda: retry_at
    retry = mod.provision(mod.prepare_attempt(waiting))
    assert retry["state"] == "building"
    assert retry["attempts"] == 1
    assert retry["capacity_retries"] == 1
    assert retry["attempt_token"] != first_token
    assert "capacity_unavailable" not in retry
    configs = [call.kwargs for call in ec2.create_fleet.call_args_list]
    assert configs[0]["ClientToken"] != configs[1]["ClientToken"]
    assert all(request["SpotOptions"]["MaxTotalPrice"] == "0.7" for request in configs)
    config = _worker_config(ssm)
    assert config["expires_at"] == 20_000
    assert (config["max_jobs"], config["cores"]) == (1, 8)
    mod._failed(retry, "oom", "kernel OOM")
    assert mod.retry_decision(retry)["retry_build"]


def test_spot_capacity_retries_stop_after_three(orch):
    mod, clients, _ddb, _table = orch
    _mock_provision(orch)
    clients["ec2"].create_fleet.return_value = _empty_fleet("InsufficientInstanceCapacity")
    job = mod.prepare_attempt(_job())
    for base_delay in (60, 120, 240):
        job = mod.capacity_retry_decision(mod.cleanup(mod.provision(job)))
        assert base_delay <= job["capacity_wait_seconds"] <= base_delay + 15
        job = mod.prepare_attempt(job)
    job = mod.capacity_retry_decision(mod.cleanup(mod.provision(job)))
    assert "capacity_wait_seconds" not in job
    assert job["attempts"] == 1
    assert job["capacity_retries"] == 3
    assert job["retry_skipped"] == "Spot capacity retries exhausted"
    result = mod.finalize(job)
    assert result["state"] == "failed"
    assert result["cost_usd"] == 0
    assert clients["ec2"].create_fleet.call_count == 4
    assert clients["ec2"].delete_launch_template.call_count == 4


@pytest.mark.parametrize("after_wait", [False, True])
def test_capacity_retry_respects_remaining_window(orch, after_wait):
    mod, clients, _ddb, _table = orch
    _mock_provision(orch)
    clients["ec2"].create_fleet.return_value = _empty_fleet("UnfulfillableCapacity")
    job = mod.cleanup(mod.provision(mod.prepare_attempt(_job())))
    if after_wait:
        job = mod.capacity_retry_decision(job)
    mod._now = lambda: job["build_deadline"] - mod.MIN_RETRY_SECONDS + 1
    if after_wait:
        assert mod.prepare_attempt(job)["skip_provision"]
    else:
        assert "capacity_wait_seconds" not in mod.capacity_retry_decision(job)
    assert job["attempts"] == 1
    assert job.get("capacity_retries", 0) == 0
    assert "insufficient time" in job["retry_skipped"]
    clients["ec2"].create_fleet.assert_called_once()


def test_mixed_fleet_errors_are_not_classified_as_retryable_capacity(orch):
    mod, clients, _ddb, _table = orch
    _mock_provision(orch)
    clients["ec2"].create_fleet.return_value = _empty_fleet(
        "UnfulfillableCapacity", "UnauthorizedOperation"
    )
    with pytest.raises(RuntimeError, match="EC2 Fleet returned no worker"):
        mod.provision(mod.prepare_attempt(_job()))
    clients["ec2"].delete_fleets.assert_called_once()


def test_failed_capacity_cleanup_is_marked_pending(orch):
    mod, clients, ddb, _table = orch
    _mock_provision(orch)
    clients["ec2"].create_fleet.return_value = _empty_fleet("UnfulfillableCapacity")
    clients["ec2"].delete_launch_template.side_effect = FakeClientError({
        "Error": {"Code": "UnauthorizedOperation"},
    })
    job = mod.provision(mod.prepare_attempt(_job()))
    with pytest.raises(FakeClientError) as error:
        mod.cleanup(job)
    # Cleanup's Catch in the state machine sends the job to Finalize.
    result = mod.finalize({**job, "cleanup_error": {"Cause": str(error.value)}})
    assert result["state"] == "failed"
    assert ":cleanup_pending" in ddb.update_item.call_args.kwargs["ExpressionAttributeValues"]
    clients["ec2"].create_fleet.assert_called_once()


def test_check_status_completed(orch):
    mod, clients, _ddb, _table = orch
    clients["ssm"].get_parameter.return_value = {
        "Parameter": {"Value": '{"state": "completed", "result_path": "/nix/store/out123-x"}'}
    }
    clients["ec2"].describe_instances.return_value = {
        "Reservations": [{"Instances": [{"State": {"Name": "running"}}]}]
    }
    result = mod.check_status(_attempt())
    assert result["build_state"] == "completed"
    assert result["result_path"] == "/nix/store/out123-x"


def test_check_status_interrupted(orch):
    mod, clients, _ddb, _table = orch
    clients["ssm"].get_parameter.side_effect = FakeClientError({"Error": {"Code": "ParameterNotFound"}})
    clients["ec2"].describe_instances.return_value = {
        "Reservations": [{"Instances": [{"State": {"Name": "terminated"}}]}]
    }
    result = mod.check_status(_attempt())
    assert result["build_state"] == "failed"
    assert result["error"]["kind"] == "heartbeat_lost"
    assert "terminated" in result["error"]["message"]


@pytest.mark.parametrize("signal", ["instance", "request", "denied", "network"])
def test_worker_exit_preserves_aws_evidence(orch, signal):
    mod, clients, ddb, _ = orch
    clients["ssm"].get_parameter.side_effect = _missing_parameter()
    instance = {
        "State": {"Name": "shutting-down"}, "InstanceType": "r7i.4xlarge",
        "Placement": {"AvailabilityZone": "eu-central-1c"}, "SpotInstanceRequestId": "sir-1",
        "LaunchTime": dt.datetime.fromtimestamp(9970, dt.UTC),
    }
    clients["ec2"].describe_instances.return_value = {"Reservations": [{"Instances": [instance]}]}
    describe_spot = clients["ec2"].describe_spot_instance_requests
    if signal == "instance":
        instance["StateReason"] = {"Code": "Server.SpotInstanceTermination"}
    elif signal == "request":
        describe_spot.return_value = {"SpotInstanceRequests": [{
            "InstanceId": "i-1", "Status": {"Code": "instance-terminated-no-capacity"},
        }]}
    elif signal == "denied":
        describe_spot.side_effect = FakeClientError({"Error": {"Code": "UnauthorizedOperation"}})
    else:
        describe_spot.side_effect = mod.BotoCoreError()

    job = mod.check_status(_attempt())
    kind = "spot_interruption" if signal in {"instance", "request"} else "heartbeat_lost"
    assert job["error"]["kind"] == kind
    evidence = job["attempt_diagnostics"]["1"]
    assert evidence["availability_zone"] == "eu-central-1c"
    assert evidence["instance_type"] == "r7i.4xlarge"
    assert evidence["observed_at"] == 10_000
    assert evidence["launch_time"] == "1970-01-01 02:46:10+00:00"
    if signal == "instance":
        describe_spot.assert_not_called()
        assert evidence["ec2_state_reason"] == "Server.SpotInstanceTermination"
    if signal in {"denied", "network"}:
        assert evidence["spot_lookup_error"]
        assert job["error"]["message"] == "worker vanished (shutting-down)"
    assert mod.retry_decision(job)["retry_build"]
    assert ":attempt_diagnostics" in ddb.update_item.call_args.kwargs["ExpressionAttributeValues"]
    job = mod.check_status(mod.prepare_attempt(job) | {"instance_id": "i-1"})
    assert not mod.retry_decision(job)["retry_build"]
    mod.finalize(job)
    marker = json.loads(clients["ssm"].put_parameter.call_args.kwargs["Value"])
    assert marker["attempt_diagnostics"]["1"] == evidence
    assert marker["attempt_diagnostics"]["2"]["kind"] == kind


@pytest.mark.parametrize(("state", "error"), [
    ("completed", None), ("failed", {"kind": "oom"}), ("failed", {"kind": "build"}),
])
def test_late_worker_marker_takes_priority_over_spot_signal(orch, state, error):
    mod, clients, _, _ = orch
    clients["ssm"].get_parameter.side_effect = [
        _missing_parameter(), _ssm_value({"state": state, "error": error}),
    ]
    clients["ec2"].describe_instances.return_value = {"Reservations": [{"Instances": [{
        "State": {"Name": "shutting-down"},
        "StateReason": {"Code": "Server.SpotInstanceTermination"},
    }]}]}
    result = mod.check_status(_attempt())
    assert result["build_state"] == state
    assert result["error"] == error
    clients["ec2"].describe_spot_instance_requests.assert_not_called()


def test_check_status_timeout(orch):
    mod, clients, _ddb, _table = orch
    clients["ssm"].get_parameter.side_effect = _missing_parameter()
    clients["ec2"].describe_instances.return_value = {
        "Reservations": [{"Instances": [{"State": {"Name": "running"}}]}]
    }
    result = mod.check_status(_attempt(build_deadline=1))
    assert result["build_state"] == "failed"
    assert result["error"]["kind"] == "timeout"


def test_finalize_completed_notifies(orch, monkeypatch):
    mod, clients, ddb, _table = orch
    monkeypatch.setattr(mod, "NOTIFY_TOPIC_ARN", "arn:topic")
    result = mod.finalize(_job(build_state="completed", started_at=1, result_path="/nix/store/out123-x"))
    assert result["state"] == "completed"
    clients["sns"].publish.assert_called_once()
    ddb.update_item.assert_called_once()


def test_cleanup_terminates_and_deletes(orch):
    mod, clients, _ddb, _table = orch
    clients["ec2"].describe_instances.return_value = {
        "Reservations": [{"Instances": [{"State": {"Name": "terminated"}}]}]
    }
    result = mod.cleanup(_attempt())
    assert result["worker_seconds"] == 30
    clients["ec2"].delete_fleets.assert_called_once()
    clients["ec2"].delete_launch_template.assert_called_once()
    assert clients["ssm"].delete_parameter.call_count == 3
    assert all("/attempt-1/" in call.kwargs["Name"]
               for call in clients["ssm"].delete_parameter.call_args_list)


def test_handler_dispatches_action(orch, monkeypatch):
    mod = orch[0]
    monkeypatch.setattr(mod.urllib.request, "urlopen", lambda *a, **k: _response(200))
    result = mod.handler({"action": "check_cache", "job": _job()}, None)
    assert result["cached"] is True


def test_provision_fleet_failure_retains_template(orch):
    mod, clients, _ddb, _table = orch
    _mock_provision(orch)
    clients["ec2"].create_fleet.return_value = {"FleetId": "fleet-0", "Instances": [], "Errors": []}
    job = mod.prepare_attempt(_job())
    with pytest.raises(RuntimeError):
        mod.provision(job)
    assert job["launch_template_id"] == "lt-1"


def test_incompatible_ami_is_rejected_before_launch(orch):
    mod, clients, _ddb, _table = orch
    _mock_provision(orch)
    clients["ec2"].describe_images.return_value = {"Images": []}
    with pytest.raises(RuntimeError, match="build-job protocol"):
        mod.provision(mod.prepare_attempt(_job()))
    clients["ec2"].create_launch_template.assert_not_called()
    clients["ec2"].create_fleet.assert_not_called()


def test_check_status_transient_describe_waits(orch):
    mod, clients, _ddb, _table = orch
    clients["ssm"].get_parameter.side_effect = _missing_parameter()
    clients["ec2"].describe_instances.side_effect = FakeClientError({"Error": {"Code": "Throttling"}})
    result = mod.check_status(_attempt())
    assert result["build_state"] == "building"
    assert "error" not in result


def test_finalize_writes_status_marker(orch, monkeypatch):
    mod, clients, ddb, _table = orch
    monkeypatch.setattr(mod, "NOTIFY_TOPIC_ARN", "")
    result = mod.finalize(_job(build_state="failed", started_at=1, error={"kind": "infra", "message": "interrupted"}))
    assert result["state"] == "failed"
    clients["ssm"].put_parameter.assert_called()
    ddb.update_item.assert_called_once()


def test_finalize_stores_cost_as_number(orch, monkeypatch):
    mod, _clients, ddb, _table = orch
    monkeypatch.setattr(mod, "NOTIFY_TOPIC_ARN", "")
    mod.finalize(_job(build_state="completed", started_at=1, result_path="/nix/store/out123-x"))
    cost_cell = ddb.update_item.call_args.kwargs["ExpressionAttributeValues"][":cost_usd"]
    assert "N" in cost_cell
    assert "S" not in cost_cell


def test_provision_sets_build_deadline_not_ttl(orch):
    mod, clients, ddb, _table = orch
    _mock_provision(orch)
    clients["ec2"].create_fleet.return_value = {
        "FleetId": "fleet-1", "Instances": [{"InstanceIds": ["i-1"]}],
    }
    result = mod.provision(mod.prepare_attempt(_job()))
    values = ddb.update_item.call_args.kwargs["ExpressionAttributeValues"]
    assert result["build_deadline"] > 0
    assert result["build_deadline"] == 20_000
    assert ":build_deadline" not in values
    assert ":expires_at" not in values


@pytest.mark.parametrize("kind", ["oom", "heartbeat_lost"])
@pytest.mark.parametrize("system", ["x86_64-linux", "aarch64-linux"])
def test_retry_keeps_deadline_price_and_reduces_parallelism(orch, system, kind):
    mod, clients, ddb, _table = orch
    _mock_provision(orch)
    first = _attempt(system=system, build_state="failed", error={"kind": kind, "message": "first"})
    assert mod.retry_decision(first)["retry_build"]
    assert ddb.update_item.call_args.kwargs["ExpressionAttributeValues"][":first_failure"]
    clients["ec2"].describe_instances.return_value = {"Reservations": []}
    retry = mod.provision(mod.prepare_attempt(mod.cleanup(first)))
    config = _worker_config(clients["ssm"])
    assert retry["attempts"] == 2
    assert config["attempt_token"] != "attempt-1"
    assert config["expires_at"] == 20_000
    assert (config["max_jobs"], config["cores"]) == (1, 2)
    assert clients["ec2"].create_fleet.call_args.kwargs["SpotOptions"]["MaxTotalPrice"] == "0.35"

    retry.update(build_state="failed", error={"kind": kind, "message": "second"})
    assert not mod.retry_decision(retry)["retry_build"]
    final = mod.finalize(mod.cleanup(retry))
    assert final["state"] == "failed"
    assert clients["ec2"].terminate_instances.call_count == 2
    marker = json.loads(clients["ssm"].put_parameter.call_args.kwargs["Value"])
    assert marker["attempt_failure"]["message"] == "first"
    assert marker["error"]["message"] == "second"


def test_spot_retry_keeps_parallelism_and_avoids_only_interrupted_pool(orch):
    mod, clients, _, _ = orch
    _mock_provision(orch)
    mod.SUBNET_IDS = ["a", "b"]
    mod.SUBNET_ZONES = {"a": "zone-a", "b": "zone-b"}
    job = _attempt(profile="large", workload="memory-heavy", build_state="failed",
                   error={"kind": "spot_interruption", "message": "reclaimed"},
                   attempt_diagnostics={"1": {"instance_type": "r7i.4xlarge",
                                             "availability_zone": "zone-a"}})
    assert mod.retry_decision(job)["retry_build"]
    clients["ec2"].describe_instances.return_value = {"Reservations": []}
    retry = mod.provision(mod.prepare_attempt(mod.cleanup(job)))
    fleet = clients["ec2"].create_fleet.call_args.kwargs
    overrides = fleet["LaunchTemplateConfigs"][0]["Overrides"]
    assert {"SubnetId": "a", "InstanceType": "r7i.4xlarge"} not in overrides
    assert {"SubnetId": "b", "InstanceType": "r7i.4xlarge"} in overrides
    assert len(overrides) == 7
    assert fleet["SpotOptions"]["MaxTotalPrice"] == "0.7"
    config = _worker_config(clients["ssm"])
    assert (config["max_jobs"], config["cores"], config["expires_at"]) == (1, 8, 20_000)
    assert retry["attempts"] == 2


def test_spot_retry_without_another_pool_stops_before_provisioning(orch):
    mod, clients, _, _ = orch
    mod.SUBNET_ZONES = {"subnet-1": "zone-a"}
    mod.MEMORY_HEAVY_INSTANCE_TYPES = {"x86_64-linux": ("r7i.4xlarge",)}
    job = _attempt(attempts=2, profile="large", workload="memory-heavy",
                   attempt_failure={"kind": "spot_interruption"},
                   attempt_diagnostics={"1": {"instance_type": "r7i.4xlarge",
                                             "availability_zone": "zone-a"}})
    assert mod.provision(job)["error"]["kind"] == "spot_retry_unavailable"
    clients["ec2"].create_launch_template.assert_not_called()
    clients["ec2"].create_fleet.assert_not_called()


def test_first_failure_without_enough_time_is_terminal(orch):
    mod = orch[0]
    job = _attempt(build_state="failed", build_deadline=10_030, error={"kind": "oom", "message": "oom"})
    assert not mod.retry_decision(job)["retry_build"]
    assert job["retry_skipped"]


def test_cleanup_time_can_use_up_remaining_retry_budget(orch):
    mod = orch[0]
    job = _attempt(build_state="failed", build_deadline=10_030, retry_build=True)
    assert mod.prepare_attempt(job)["skip_provision"]
    assert job["attempts"] == 1


def test_derivation_failure_is_not_retried(orch):
    mod = orch[0]
    job = _attempt(build_state="failed", error={"kind": "build", "message": "compile error"})
    assert not mod.retry_decision(job)["retry_build"]


@pytest.mark.parametrize("heartbeat_age,expected", [(30, "building"), (181, "failed")])
def test_heartbeat_freshness_uses_ssm_timestamp(orch, heartbeat_age, expected):
    mod, clients, _ddb, _table = orch

    def get_parameter(*, Name):
        assert "/attempt-1/" in Name
        if Name.endswith("/status"):
            raise _missing_parameter()
        return {"Parameter": {"LastModifiedDate": dt.datetime.fromtimestamp(10_000 - heartbeat_age, dt.UTC)}}

    clients["ssm"].get_parameter.side_effect = get_parameter
    result = mod.check_status(_attempt())
    assert result["build_state"] == expected
    if expected == "failed":
        assert result["error"]["kind"] == "heartbeat_lost"


def test_stale_initial_heartbeat(orch):
    mod, clients, _ddb, _table = orch
    clients["ssm"].get_parameter.side_effect = _missing_parameter()
    clients["ec2"].describe_instances.return_value = {
        "Reservations": [{"Instances": [{"State": {"Name": "running"}}]}]
    }
    result = mod.check_status(_attempt(started_at=9_500))
    assert result["error"]["message"] == "worker did not send its initial heartbeat"


def test_ssm_access_error_is_not_treated_as_heartbeat_loss(orch):
    mod, clients, _ddb, _table = orch
    clients["ssm"].get_parameter.side_effect = FakeClientError({"Error": {"Code": "AccessDenied"}})
    with pytest.raises(FakeClientError):
        mod.check_status(_attempt(started_at=1))


def test_cleanup_waits_before_permitting_retry(orch, monkeypatch):
    mod, clients, _ddb, _table = orch
    monkeypatch.setattr(mod.time, "sleep", mock.Mock())
    monkeypatch.setattr(mod, "_instance_state", mock.Mock(side_effect=["shutting-down", "terminated"]))
    mod.cleanup(_attempt())
    mod.time.sleep.assert_called_once_with(5)
    clients["ec2"].terminate_instances.assert_called_once_with(InstanceIds=["i-1"])


def test_cleanup_refuses_to_confirm_resource_release_on_access_error(orch):
    mod, clients, _ddb, _table = orch
    clients["ec2"].terminate_instances.side_effect = FakeClientError({"Error": {"Code": "UnauthorizedOperation"}})
    with pytest.raises(FakeClientError):
        mod.cleanup(_attempt())


def test_cleanup_recovers_lost_provision_response_by_attempt_tag(orch):
    mod, clients, _ddb, _table = orch
    ec2 = clients["ec2"]
    ec2.describe_launch_templates.return_value = {"LaunchTemplates": [{"LaunchTemplateId": "lt-1"}]}
    ec2.get_paginator.return_value.paginate.return_value = [{"Fleets": [
        {"FleetId": "fleet-to-keep", "Tags": [{"Key": "ManagedBy", "Value": "proj"}]},
        {"FleetId": "fleet-1", "Tags": [
            {"Key": "ManagedBy", "Value": "proj"},
            {"Key": "BuildAttempt", "Value": "attempt-1"},
        ]},
    ]}]
    ec2.describe_instances.side_effect = [
        {"Reservations": [{"Instances": [{"InstanceId": "i-1"}]}]},
        {"Reservations": []},
    ]
    mod.cleanup(_attempt(instance_id="", fleet_id="", launch_template_id=""))
    ec2.delete_fleets.assert_called_once_with(FleetIds=["fleet-1"], TerminateInstances=True)
    ec2.terminate_instances.assert_called_once_with(InstanceIds=["i-1"])


def test_watchdog_uses_deadline_only_for_orchestrated_resources(orch, monkeypatch):
    monkeypatch.setenv("LOCK_TABLE", "locks")
    spec = importlib.util.spec_from_file_location("watchdog", ORCHESTRATOR_PATH.with_name("watchdog.py"))
    watchdog = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(watchdog)
    now = dt.datetime.fromtimestamp(10_000, dt.UTC)
    resource = {
        "LaunchTime": now - dt.timedelta(minutes=1),
        "Tags": [{"Key": "ExpiresAt", "Value": "10000"}],
    }
    assert not watchdog.resource_expired(resource, "LaunchTime", now)
    resource["Tags"].append({"Key": "BuildAttempt", "Value": "attempt-1"})
    assert watchdog.resource_expired(resource, "LaunchTime", now)


@pytest.mark.parametrize(("system", "expected_types"), [
    ("x86_64-linux", {"m7i.8xlarge", "m6i.8xlarge", "r6i.4xlarge", "r7i.4xlarge"}),
    ("aarch64-linux", {"m7g.8xlarge", "m6g.8xlarge"}),
])
def test_memory_heavy_has_explicit_retry_and_more_ram(orch, system, expected_types):
    from nix_aws.cli import MEMORY_HEAVY_INSTANCE_TYPES

    mod, clients, _ddb, _table = orch
    _mock_provision(orch)
    mod.SUBNET_IDS = ["subnet-1", "subnet-2", "subnet-3"]
    job = _job(system=system, profile="large", workload="memory-heavy")
    for attempt, expected in [(1, (1, 8)), (2, (1, 4))]:
        mod.provision(mod.prepare_attempt(job))
        config = _worker_config(clients["ssm"])
        assert (config["max_jobs"], config["cores"]) == expected
        assert config["expires_at"] == job["build_deadline"]
        assert job["attempts"] == attempt
        fleet = clients["ec2"].create_fleet.call_args.kwargs
        assert fleet["SpotOptions"]["MaxTotalPrice"] == "0.7"
        assert {
            (item["SubnetId"], item["InstanceType"])
            for item in fleet["LaunchTemplateConfigs"][0]["Overrides"]
        } == {(subnet, kind) for subnet in mod.SUBNET_IDS for kind in expected_types}
        assert set(MEMORY_HEAVY_INSTANCE_TYPES[system]) == expected_types


def test_large_throughput_keeps_original_x86_pool(orch):
    mod, clients, _ddb, _table = orch
    _mock_provision(orch)
    mod.provision(mod.prepare_attempt(_job(profile="large", workload="throughput")))
    fleet = clients["ec2"].create_fleet.call_args.kwargs
    assert {
        item["InstanceType"] for item in fleet["LaunchTemplateConfigs"][0]["Overrides"]
    } == {"c7i.8xlarge", "m7i.8xlarge", "c6i.8xlarge", "m6i.8xlarge"}


def test_github_build_requires_verification_capable_ami(orch):
    mod, clients, _ddb, _table = orch
    _mock_provision(orch)
    job = _job(
        github={}, source_kind="github", commit="a" * 40, verification="scripts/verify.sh",
    )
    mod.provision(mod.prepare_attempt(job))
    args = clients["ec2"].describe_images.call_args.kwargs
    assert args["Filters"] == [{"Name": "tag:BuildJobProtocol", "Values": ["3"]}]
    config = _worker_config(clients["ssm"])
    assert config["commit"] == "a" * 40
    assert config["verification"] == "scripts/verify.sh"
