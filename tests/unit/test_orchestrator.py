"""Unit tests for the Step Functions build orchestrator.

boto3 is a Lambda-runtime dependency, so the tests inject mock boto3/botocore
modules and load the orchestrator against them. No AWS calls are made.
"""

import importlib.util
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
    botocore_mod.exceptions = exceptions_mod
    monkeypatch.setitem(sys.modules, "boto3", boto3_mod)
    monkeypatch.setitem(sys.modules, "botocore", botocore_mod)
    monkeypatch.setitem(sys.modules, "botocore.exceptions", exceptions_mod)

    spec = importlib.util.spec_from_file_location("orchestrator_under_test", ORCHESTRATOR_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.ddb = ddb_client
    mod.table = table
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
    }
    base.update(overrides)
    return base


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


def test_provision_launches_worker(orch):
    mod, clients, ddb, _table = orch
    clients["ssm"].get_parameter.return_value = {"Parameter": {"Value": "ami-123"}}
    clients["ec2"].create_launch_template.return_value = {
        "LaunchTemplate": {"LaunchTemplateId": "lt-1"}
    }
    clients["ec2"].create_fleet.return_value = {
        "FleetId": "fleet-1", "Instances": [{"InstanceIds": ["i-1"]}],
    }
    result = mod.provision(_job())
    assert result["instance_id"] == "i-1"
    assert result["fleet_id"] == "fleet-1"
    assert result["attempts"] == 1
    assert result["state"] == "building"
    assert clients["ec2"].create_fleet.call_args.kwargs["Type"] == "instant"
    ddb.update_item.assert_called_once()


def test_provision_retries_capacity(orch):
    mod, clients, _ddb, _table = orch
    clients["ssm"].get_parameter.return_value = {"Parameter": {"Value": "ami-123"}}
    clients["ec2"].create_launch_template.return_value = {
        "LaunchTemplate": {"LaunchTemplateId": "lt-1"}
    }
    clients["ec2"].create_fleet.side_effect = [
        {"FleetId": "fleet-0", "Instances": [], "Errors": [
            {"LaunchTemplateAndOverrides": {"Overrides": {"InstanceType": "c7i.4xlarge"}}},
        ]},
        {"FleetId": "fleet-1", "Instances": [{"InstanceIds": ["i-1"]}]},
    ]
    result = mod.provision(_job())
    assert result["instance_id"] == "i-1"
    assert clients["ec2"].create_fleet.call_count == 2


def test_check_status_completed(orch):
    mod, clients, _ddb, _table = orch
    clients["ssm"].get_parameter.return_value = {
        "Parameter": {"Value": '{"state": "completed", "result_path": "/nix/store/out123-x"}'}
    }
    clients["ec2"].describe_instances.return_value = {
        "Reservations": [{"Instances": [{"State": {"Name": "running"}}]}]
    }
    result = mod.check_status(_job(instance_id="i-1", build_deadline=9999999999))
    assert result["build_state"] == "completed"
    assert result["result_path"] == "/nix/store/out123-x"


def test_check_status_interrupted(orch):
    mod, clients, _ddb, _table = orch
    clients["ssm"].get_parameter.side_effect = FakeClientError({"Error": {"Code": "ParameterNotFound"}})
    clients["ec2"].describe_instances.return_value = {
        "Reservations": [{"Instances": [{"State": {"Name": "terminated"}}]}]
    }
    result = mod.check_status(_job(instance_id="i-1", build_deadline=9999999999))
    assert result["build_state"] == "interrupted"
    assert result["error"]["kind"] == "infra"


def test_check_status_timeout(orch):
    mod, clients, _ddb, _table = orch
    clients["ssm"].get_parameter.return_value = {"Parameter": {"Value": '{"state": "building"}'}}
    clients["ec2"].describe_instances.return_value = {
        "Reservations": [{"Instances": [{"State": {"Name": "running"}}]}]
    }
    result = mod.check_status(_job(instance_id="i-1", build_deadline=1))
    assert result["build_state"] == "timeout"


def test_finalize_completed_notifies(orch, monkeypatch):
    mod, clients, ddb, _table = orch
    monkeypatch.setattr(mod, "NOTIFY_TOPIC_ARN", "arn:topic")
    result = mod.finalize(_job(build_state="completed", started_at=1, result_path="/nix/store/out123-x"))
    assert result["state"] == "completed"
    clients["sns"].publish.assert_called_once()
    ddb.update_item.assert_called_once()


def test_cleanup_terminates_and_deletes(orch):
    mod, clients, _ddb, _table = orch
    result = mod.cleanup(_job(instance_id="i-1", fleet_id="fleet-1", launch_template_id="lt-1"))
    assert result["cleaned"] is True
    clients["ec2"].delete_fleets.assert_called_once()
    clients["ec2"].delete_launch_template.assert_called_once()
    clients["ssm"].delete_parameter.assert_called_once()


def test_handler_dispatches_action(orch, monkeypatch):
    mod = orch[0]
    monkeypatch.setattr(mod.urllib.request, "urlopen", lambda *a, **k: _response(200))
    result = mod.handler({"action": "check_cache", "job": _job()}, None)
    assert result["cached"] is True


def test_provision_fleet_failure_retains_template(orch):
    mod, clients, _ddb, _table = orch
    clients["ssm"].get_parameter.return_value = {"Parameter": {"Value": "ami-123"}}
    clients["ec2"].create_launch_template.return_value = {
        "LaunchTemplate": {"LaunchTemplateId": "lt-1"}
    }
    clients["ec2"].create_fleet.return_value = {"FleetId": "fleet-0", "Instances": [], "Errors": []}
    job = _job()
    with pytest.raises(RuntimeError):
        mod.provision(job)
    assert job["launch_template_id"] == "lt-1"


def test_check_status_transient_describe_waits(orch):
    mod, clients, _ddb, _table = orch
    clients["ssm"].get_parameter.return_value = {"Parameter": {"Value": '{"state": "building"}'}}
    clients["ec2"].describe_instances.side_effect = FakeClientError({"Error": {"Code": "Throttling"}})
    result = mod.check_status(_job(instance_id="i-1", build_deadline=9999999999))
    assert result["build_state"] == "building"
    assert result["instance_state"] == "unknown"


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
    clients["ssm"].get_parameter.return_value = {"Parameter": {"Value": "ami-123"}}
    clients["ec2"].create_launch_template.return_value = {
        "LaunchTemplate": {"LaunchTemplateId": "lt-1"}
    }
    clients["ec2"].create_fleet.return_value = {
        "FleetId": "fleet-1", "Instances": [{"InstanceIds": ["i-1"]}],
    }
    result = mod.provision(_job())
    values = ddb.update_item.call_args.kwargs["ExpressionAttributeValues"]
    assert result["build_deadline"] > 0
    assert ":build_deadline" in values
    assert ":expires_at" not in values
