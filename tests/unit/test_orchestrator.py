"""Unit tests for the Step Functions build orchestrator.

boto3 is a Lambda-runtime dependency, so the tests inject mock boto3/botocore
modules and load the orchestrator against them. No AWS calls are made.
"""

import datetime as dt
import importlib.util
import io
import json
import pathlib
import re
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


class TransactionCanceledException(FakeClientError):
    """Botocore raises a subclass for modeled errors, and Lambda reports that class name."""

    def __init__(self, *codes):
        super().__init__({
            "Error": {"Code": "TransactionCanceledException"},
            "CancellationReasons": [{"Code": code} for code in codes],
        })


ORCHESTRATOR_ENV = {
    "PROJECT_NAME": "proj",
    "AWS_REGION": "eu-central-1",
    "CACHE_URL": "https://cache.example.test",
    "CACHE_VERIFIER_ARN": "arn:aws:lambda:eu-central-1:123:function:publisher",
    "JOBS_TABLE": "proj-jobs",
    "BUDGET_TABLE": "proj-budget",
    "KMS_KEY_ID": "key-1",
    "INSTANCE_PROFILE": "proj-local-runner",
    "SECURITY_GROUP_ID": "sg-1",
    "SUBNET_IDS": '["subnet-1"]',
    "MONTHLY_BUDGET_USD": "25",
}


def _load_orchestrator():
    spec = importlib.util.spec_from_file_location("orchestrator_under_test", ORCHESTRATOR_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def orch(monkeypatch):
    for key, value in ORCHESTRATOR_ENV.items():
        monkeypatch.setenv(key, value)

    clients = {
        "ec2": mock.MagicMock(), "ssm": mock.MagicMock(),
        "sns": mock.MagicMock(), "dynamodb": mock.MagicMock(),
        "lambda": mock.MagicMock(),
    }
    clients["ec2"].describe_volumes.return_value = {"Volumes": []}
    boto3_mod = types.ModuleType("boto3")
    boto3_mod.client = mock.MagicMock(
        side_effect=lambda service, region_name=None, **_kwargs: clients[service]
    )
    ddb_resource = mock.MagicMock()
    ddb_client = clients["dynamodb"]
    ddb_client.get_item.return_value = {}
    ddb_resource.meta.client = ddb_client
    table = mock.MagicMock()
    table.get_item.return_value = {}
    ddb_resource.Table.return_value = table
    boto3_mod.resource = mock.MagicMock(return_value=ddb_resource)

    botocore_mod = types.ModuleType("botocore")
    config_mod = types.ModuleType("botocore.config")
    config_mod.Config = lambda **kwargs: kwargs
    exceptions_mod = types.ModuleType("botocore.exceptions")
    exceptions_mod.ClientError = FakeClientError
    exceptions_mod.BotoCoreError = type("FakeBotoCoreError", (Exception,), {})
    botocore_mod.exceptions = exceptions_mod
    monkeypatch.setitem(sys.modules, "boto3", boto3_mod)
    monkeypatch.setitem(sys.modules, "botocore", botocore_mod)
    monkeypatch.setitem(sys.modules, "botocore.config", config_mod)
    monkeypatch.setitem(sys.modules, "botocore.exceptions", exceptions_mod)

    mod = _load_orchestrator()
    mod.ddb = ddb_client
    mod.table = table
    mod.lambda_client = clients["lambda"]
    mod.verify_result_closure_impl = mod.verify_result_closure
    mod.verify_result_closure = lambda _path: True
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
    clients["ec2"].describe_images.return_value = {"Images": [{"ImageId": "ami-123", "RootDeviceName": "/dev/xvda"}]}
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
    monkeypatch.setattr(mod, "verify_result_closure", lambda path: path == "/nix/store/out123-x")
    result = mod.check_cache(_job())
    assert result["cached"] is True
    assert result["cache_verified"] is True
    assert result["state"] == "completed"
    assert result["result_path"] == "/nix/store/out123-x"


def test_check_cache_miss(orch, monkeypatch):
    mod = orch[0]
    monkeypatch.setattr(mod, "verify_result_closure", lambda _path: False)
    result = mod.check_cache(_job())
    assert result["cached"] is False


def test_check_cache_requires_the_trusted_verifier(orch, monkeypatch):
    mod = orch[0]
    monkeypatch.setattr(mod, "verify_result_closure", lambda _path: False)
    result = mod.check_cache(_job())
    assert result["cached"] is False
    assert "cache_verified" not in result


def test_check_cache_does_not_treat_unknown_as_miss(orch, monkeypatch):
    mod = orch[0]
    monkeypatch.setattr(mod, "verify_result_closure", lambda _path: None)
    with pytest.raises(mod.CacheProbeUnavailable):
        mod.check_cache(_job())


def test_verifier_errors_and_function_errors_are_not_cache_hits(orch):
    mod, clients, _ddb, _table = orch
    clients["lambda"].invoke.side_effect = FakeClientError({"Error": {"Code": "AccessDenied"}})
    assert mod.verify_result_closure_impl("/nix/store/out123-x") is None

    clients["lambda"].invoke.side_effect = None
    clients["lambda"].invoke.return_value = {
        "FunctionError": "Unhandled",
        "Payload": io.BytesIO(b'{"errorMessage":"boom"}'),
    }
    assert mod.verify_result_closure_impl("/nix/store/out123-x") is None

    clients["lambda"].invoke.return_value = {
        "Payload": io.BytesIO(b'{"state":"published","store_path":"/nix/store/out123-x"}'),
    }
    assert mod.verify_result_closure_impl("/nix/store/out123-x") is True


def test_budget_opening_imports_legacy_spend_once(orch):
    mod, _clients, ddb, _table = orch
    ddb.get_item.return_value = {}
    ddb.get_paginator.return_value.paginate.return_value = [{
        "Items": [
            {"cost_usd": {"N": "20.25"}},
            {"cost_usd": {"S": "1.75"}},
            {"cost_usd": {"N": "not-a-number"}},
        ],
    }]
    assert mod._budget_snapshot("2026-12") == (22_000_000, 0, False)
    scan = ddb.get_paginator.return_value.paginate.call_args.kwargs
    assert scan["TableName"] == "proj-jobs"
    assert "attribute_not_exists(budget_month)" in scan["FilterExpression"]

    ddb.get_item.return_value = {"Item": {"month": {"S": "2026-12"}}}
    assert mod._budget_snapshot("2026-12") == (0, 0, True)


def test_first_reservation_includes_legacy_spend(orch, monkeypatch):
    mod, _clients, ddb, _table = orch
    monkeypatch.setattr(mod, "_budget_snapshot", lambda _month: (24_000_000, 0, False))
    result = mod.reserve(_job())
    assert result["reserved"] is False
    assert result["state"] == "failed"
    ddb.transact_write_items.assert_not_called()

    monkeypatch.setattr(mod, "_budget_snapshot", lambda _month: (20_000_000, 0, False))
    result = mod.reserve(_job())
    assert result["reserved"] is True
    update = ddb.transact_write_items.call_args.kwargs["TransactItems"][1]["Update"]
    assert update["ConditionExpression"] == "attribute_not_exists(#month)"
    assert update["ExpressionAttributeValues"][":opening"] == {"N": "20000000"}


def test_budget_ledger_iam_allows_transactions(orch):
    mod = orch[0]
    definition = (pathlib.Path(mod.__file__).parent.parent / "jobs.tf").read_text()
    policy = definition.split('sid = "CoordinateJobs"', 1)[1].split("dynamic", 1)[0]
    assert all(f'"dynamodb:{action}Item"' in policy for action in ("Put", "Update", "Get"))
    assert "aws_dynamodb_table.budget.arn" in policy


def test_reserve_new_job(orch, monkeypatch):
    mod, _clients, ddb, _table = orch
    ddb.transact_write_items.return_value = {}
    result = mod.reserve(_job())
    assert result["reserved"] is True
    assert result["deduplicated"] is False
    assert result["attempts"] == 0
    items = ddb.transact_write_items.call_args.kwargs["TransactItems"]
    assert len(items) == 2
    assert items[0]["Put"]["Item"]["job_id"] == {"S": "abc123"}
    assert items[1]["Update"]["TableName"] == "proj-budget"
    assert result["budget_reserved_micros"] > 0


def test_spot_disk_is_bounded_before_cost_reservation_and_provision(orch, monkeypatch):
    mod, clients, ddb, _table = orch
    disk = {"workspace_gib": 180, "result_gib": 24, "max_ebs_gib": 200}
    refused = mod.reserve(_job() | {"spot_disk": disk})
    assert refused["error"]["kind"] == "resource_mismatch"
    assert "244 GiB" in refused["error"]["message"]
    ddb.transact_write_items.assert_not_called()
    clients["ec2"].create_fleet.assert_not_called()

    job = mod.reserve(_job() | {"spot_disk": disk | {"max_ebs_gib": 250}})
    assert job["volume_gib"] == 244
    item = ddb.transact_write_items.call_args.kwargs["TransactItems"][0]["Put"]["Item"]
    assert float(item["cost_usd"]["N"]) > 4 * (0.45 + 0.10)
    _mock_provision(orch)
    clients["ec2"].create_fleet.return_value = {
        "FleetId": "fleet-1", "Instances": [{"InstanceIds": ["i-1"]}],
    }
    assert mod.provision(mod.prepare_attempt(job))["state"] == "building"
    launch = clients["ec2"].create_launch_template.call_args.kwargs["LaunchTemplateData"]
    assert launch["BlockDeviceMappings"][0]["Ebs"]["VolumeSize"] == 244
    assert _worker_config(clients["ssm"])["required_free_gib"] == 228


def test_reserve_dedup_active(orch, monkeypatch):
    mod, _clients, ddb, table = orch
    ddb.transact_write_items.side_effect = FakeClientError({"Error": {"Code": "TransactionCanceledException"}})
    table.get_item.return_value = {"Item": {"state": "building", "result_path": ""}}
    result = mod.reserve(_job())
    assert result["reserved"] is False
    assert result["deduplicated"] is True
    assert result["state"] == "building"


def test_reserve_budget_ceiling(orch, monkeypatch):
    mod, _clients, ddb, _table = orch
    monkeypatch.setattr(mod, "_budget_snapshot", lambda _month: (19_000_000, 5_000_000, True))
    result = mod.reserve(_job())
    assert result["reserved"] is False
    assert result["state"] == "failed"
    assert result["error"]["kind"] == "infra"
    ddb.transact_write_items.assert_not_called()


def test_reserve_retries_against_changed_budget_snapshot(orch, monkeypatch):
    mod, _clients, ddb, _table = orch
    snapshots = iter([(19_000_000, 3_000_000, True), (19_000_000, 5_000_000, True)])
    monkeypatch.setattr(mod, "_budget_snapshot", lambda _month: next(snapshots))
    ddb.transact_write_items.side_effect = TransactionCanceledException("None", "ConditionalCheckFailed")
    with pytest.raises(mod.BudgetContention):
        mod.reserve(_job())
    update = ddb.transact_write_items.call_args.kwargs["TransactItems"][1]["Update"]
    assert update["ConditionExpression"] == "spent_micros = :opening AND reserved_micros = :held"
    assert update["ExpressionAttributeValues"][":held"] == {"N": "3000000"}
    assert mod.reserve(_job())["reserved"] is False
    ddb.transact_write_items.assert_called_once()


def test_reserve_does_not_report_an_invalid_transaction_as_contention(orch, monkeypatch):
    mod, _clients, ddb, _table = orch
    monkeypatch.setattr(mod, "_budget_snapshot", lambda _month: (0, 0, True))
    ddb.transact_write_items.side_effect = TransactionCanceledException("None", "ValidationError")
    with pytest.raises(TransactionCanceledException):
        mod.reserve(_job())


@pytest.mark.parametrize(("codes", "expected"), [
    (("TransactionConflict", "None"), "BudgetContention"),
    (("ConditionalCheckFailed", "None"), "TransactionCanceledException"),
])
def test_settlement_reports_only_contention_as_retryable(orch, codes, expected):
    mod, clients, ddb, _table = orch
    ddb.transact_write_items.side_effect = TransactionCanceledException(*codes)
    with pytest.raises(Exception) as error:
        mod.finalize(_job(build_state="failed", error={"kind": "build", "message": "failed"},
                          budget_month="2026-12", budget_reserved_micros=1_000_000))
    assert type(error.value).__name__ == expected
    ddb.update_item.assert_not_called()
    clients["ssm"].put_parameter.assert_not_called()


def test_budget_contention_class_with_real_botocore(monkeypatch):
    # Step Functions matches the class name exactly, so exercise real botocore errors.
    pytest.importorskip("boto3")
    stub = pytest.importorskip("botocore.stub")
    for key, value in (ORCHESTRATOR_ENV | {
        "AWS_ACCESS_KEY_ID": "test", "AWS_SECRET_ACCESS_KEY": "test", "AWS_EC2_METADATA_DISABLED": "true",
    }).items():
        monkeypatch.setenv(key, value)
    mod = _load_orchestrator()
    mod.table = mock.Mock()
    mod.table.get_item.return_value = {}
    mod._budget_snapshot = lambda _month: (0, 0, True)
    row = {"Item": {"job_id": {"S": "abc123"}}}

    def conflict(client, *codes):
        client.add_client_error(
            "transact_write_items", service_error_code="TransactionCanceledException",
            modeled_fields={"CancellationReasons": [{"Code": code} for code in codes]},
        )

    with stub.Stubber(mod.ddb) as client:
        conflict(client, "None", "ConditionalCheckFailed")
        with pytest.raises(mod.BudgetContention) as reserve_error:
            mod.reserve(_job())
        client.add_response("get_item", row)
        conflict(client, "TransactionConflict", "None")
        client.add_response("get_item", row)
        with pytest.raises(mod.BudgetContention) as settle_error:
            mod.finalize(_job(build_state="failed", error={"kind": "build", "message": "failed"},
                              budget_month="2026-12", budget_reserved_micros=1_000_000))
    for error in (reserve_error, settle_error):
        assert type(error.value).__name__ == "BudgetContention"
        # The original class is why a ClientError retry rule never matched.
        assert type(error.value.__cause__).__name__ == "TransactionCanceledException"


def test_reserve_budget_transaction_refusal_creates_no_job(orch, monkeypatch):
    mod, _clients, ddb, _table = orch
    ddb.transact_write_items.side_effect = FakeClientError({"Error": {"Code": "TransactionCanceledException"}})
    monkeypatch.setattr(mod, "_budget_admission", lambda projected: (_ for _ in ()).throw(mod.BudgetExceeded()))
    result = mod.reserve(_job())
    assert result["reserved"] is False
    assert result["state"] == "failed"
    assert "budget_reserved_micros" not in result
    ddb.transact_write_items.assert_not_called()


def test_dedup_active_is_not_success(orch):
    mod, _clients, ddb, _table = orch
    ddb.transact_write_items.side_effect = FakeClientError({"Error": {"Code": "TransactionCanceledException"}})
    _table.get_item.return_value = {"Item": {"state": "building", "result_path": "", "execution_id": "other"}}
    result = mod.reserve(_job())
    assert result["deduplicated"] is True
    assert result["deduplicated_state"] == "building"
    assert result["state"] == "building"
    definition = (pathlib.Path(__file__).resolve().parents[2] / "infra" / "jobs.tf").read_text()
    assert 'Variable = "$.deduplicated_state", StringEquals = "completed", Next = "DuplicateSucceeded"' in definition
    assert 'Variable = "$.deduplicated_state", StringEquals = "failed", Next = "DuplicateFailed"' in definition
    assert "Default = \"DuplicateActive\"" in definition


def test_dedup_completed_rechecks_the_signed_closure(orch, monkeypatch):
    mod, _clients, ddb, _table = orch
    ddb.transact_write_items.side_effect = FakeClientError({"Error": {"Code": "TransactionCanceledException"}})
    _table.get_item.return_value = {"Item": {
        "state": "completed", "result_path": "/nix/store/out123-x",
        "cache_verified": True, "execution_id": "other", "cleanup_pending": "pending",
    }}
    monkeypatch.setattr(mod, "verify_result_closure", lambda _path: False)
    result = mod.reserve(_job())
    assert result["deduplicated_state"] == "failed"
    assert result["state"] == "failed"
    assert result["cache_verified"] is False

    monkeypatch.setattr(mod, "verify_result_closure", lambda path: path == "/nix/store/out123-x")
    result = mod.reserve(_job())
    assert result["deduplicated_state"] == "completed"
    assert result["state"] == "completed"
    assert result["cache_verified"] is True


@pytest.mark.parametrize("cached", [True, False, None])
def test_github_resubmission_checks_previously_verified_output_before_reserving(orch, monkeypatch, cached):
    mod, _, ddb, table = orch
    path = "/nix/store/" + "a" * 32 + "-previous-output"
    table.get_item.return_value = {"Item": {
        "execution_id": "earlier", "state": "completed", "result_path": path, "cache_verified": True,
    }}
    verify = mock.Mock(return_value=cached)
    monkeypatch.setattr(mod, "verify_result_closure", verify)
    job = _job(github={"commit": "f" * 40})
    del job["out_path"]
    if cached is None:
        with pytest.raises(mod.CacheProbeUnavailable):
            mod.reserve(job)
    else:
        result = mod.reserve(job)
        assert result["reserved"] is (not cached)
        if cached:
            assert result["result_path"] == path and result["cache_verified"] is True
    verify.assert_called_once_with(path)
    assert ddb.transact_write_items.call_count == (1 if cached is False else 0)


def test_reserve_replay_does_not_double_count_budget(orch, monkeypatch):
    mod, _clients, ddb, table = orch
    table.get_item.return_value = {"Item": {"execution_id": "execution-1", "build_deadline": 14_000}}
    assert mod.reserve(_job())["build_deadline"] == 14_000
    ddb.transact_write_items.assert_not_called()


def test_terminal_replay_does_not_start_another_build(orch, monkeypatch):
    mod, _clients, ddb, table = orch
    table.get_item.return_value = {"Item": {
        "execution_id": "execution-1", "state": "failed", "build_deadline": 14_000,
        "budget_month": "2026-12", "budget_reserved_micros": {"N": "1000000"},
    }}
    result = mod.reserve(_job())
    assert result["state"] == "failed"
    assert result["reserved"] is False
    assert result["deduplicated"] is True
    assert result["deduplicated_state"] == "failed"
    ddb.transact_write_items.assert_not_called()

    monkeypatch.setattr(mod, "CACHE_VERIFIER_ARN", "")
    table.get_item.return_value = {"Item": {
        "execution_id": "execution-1", "state": "completed", "build_deadline": 14_000,
        "result_path": "/nix/store/out123-x", "cache_verified": True,
        "budget_month": "2026-12", "budget_reserved_micros": {"N": "1000000"},
    }}
    result = mod.reserve(_job())
    assert result["state"] == "completed"
    assert result["deduplicated_state"] == "completed"
    assert result["cache_verified"] is True
    ddb.transact_write_items.assert_not_called()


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
    assert fleet["SpotOptions"]["MaxTotalPrice"] == "0.45"
    config = _worker_config(clients["ssm"])
    assert (config["max_jobs"], config["cores"]) == (2, 16)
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
    assert mod.cleanup(job).get("worker_seconds") is None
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
    assert (config["max_jobs"], config["cores"]) == (1, 16)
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
        _missing_parameter(), _missing_parameter(), _ssm_value({"state": state, "error": error}),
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
    result = mod.finalize(_job(build_state="completed", started_at=1, result_path="/nix/store/out123-x",
                               result_cache_verified=True))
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
    monkeypatch.setattr(mod, "verify_result_closure", lambda _path: True)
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
    ddb.get_item.return_value = {}
    mod.finalize(_job(build_state="completed", started_at=1, result_path="/nix/store/out123-x",
                      result_cache_verified=True, budget_month="2026-12",
                      budget_reserved_micros=1_000_000, execution_id="execution-1"))
    cost_cell = ddb.update_item.call_args.kwargs["ExpressionAttributeValues"][":cost_usd"]
    assert "N" in cost_cell
    assert "S" not in cost_cell
    items = ddb.transact_write_items.call_args.kwargs["TransactItems"]
    assert items[0]["Update"]["TableName"] == "proj-budget"
    assert items[1]["Update"]["TableName"] == "proj-jobs"
    assert set(items[0]["Update"]["ExpressionAttributeValues"]) == {":reserved", ":spent"}


def test_finalize_does_not_settle_budget_twice(orch, monkeypatch):
    mod, _clients, ddb, _table = orch
    monkeypatch.setattr(mod, "NOTIFY_TOPIC_ARN", "")
    ddb.get_item.return_value = {"Item": {
        "budget_released_micros": {"N": "1000000"},
        "budget_settled_cost_micros": {"N": "500000"},
    }}
    result = mod.finalize(_job(
        build_state="completed", result_path="/nix/store/out123-x", result_cache_verified=True,
        budget_month="2026-12", budget_reserved_micros=1_000_000, execution_id="execution-1",
    ))
    assert result["state"] == "completed"
    assert result["budget_released_micros"] == 1_000_000
    assert result["budget_settlement_pending"] is False
    ddb.transact_write_items.assert_not_called()


def test_finalize_concurrent_settlement_preserves_committed_cost(orch, monkeypatch):
    mod, _clients, ddb, _table = orch
    monkeypatch.setattr(mod, "NOTIFY_TOPIC_ARN", "")
    ddb.get_item.side_effect = [{}, {"Item": {
        "budget_released_micros": {"N": "1000000"},
        "budget_settled_cost_micros": {"N": "500000"},
    }}]
    ddb.transact_write_items.side_effect = FakeClientError({
        "Error": {"Code": "TransactionCanceledException"},
    })
    result = mod.finalize(_job(
        build_state="completed", result_path="/nix/store/out123-x",
        budget_month="2026-12", budget_reserved_micros=1_000_000,
    ))
    assert result["cost_usd"] == 0.5
    fields = ddb.update_item.call_args.kwargs["ExpressionAttributeValues"]
    assert ":budget_released_micros" not in fields
    assert fields[":cache_verified"] == {"BOOL": True}
    assert fields[":budget_settlement_pending"] == {"BOOL": False}


def test_finalize_cache_failure_still_releases_budget(orch, monkeypatch):
    mod, _clients, ddb, _table = orch
    monkeypatch.setattr(mod, "NOTIFY_TOPIC_ARN", "")
    monkeypatch.setattr(mod, "verify_result_closure", lambda _path: False)
    ddb.get_item.return_value = {}
    result = mod.finalize(_job(
        build_state="completed", result_path="/nix/store/out123-x",
        budget_month="2026-12", budget_reserved_micros=1_000_000, execution_id="execution-1",
    ))
    assert result["state"] == "failed"
    assert result["cache_verified"] is False
    assert result["error"]["kind"] == "cache"
    assert result["budget_settlement_pending"] is False
    ddb.transact_write_items.assert_called_once()


def test_verifier_call_ends_before_the_orchestrator_times_out(orch):
    mod = orch[0]
    config = next(call.kwargs["config"] for call in mod.boto3.client.call_args_list if call.args == ("lambda",))
    definition = (ORCHESTRATOR_PATH.parents[1] / "jobs.tf").read_text()
    function = definition.split('resource "aws_lambda_function" "orchestrator"')[1]
    limit = int(re.search(r"timeout\s+= (\d+)", function)[1])
    assert config["connect_timeout"] + config["read_timeout"] <= limit - 45
    assert config["retries"] == {"total_max_attempts": 1}


def test_finalize_settles_cost_before_an_inconclusive_verification(orch, monkeypatch):
    mod, _clients, ddb, _table = orch
    monkeypatch.setattr(mod, "NOTIFY_TOPIC_ARN", "")
    ddb.get_item.return_value = {}

    def verify(_path):
        ddb.transact_write_items.assert_called_once()

    monkeypatch.setattr(mod, "verify_result_closure", verify)
    job = _job(build_state="completed", result_path="/nix/store/out123-x",
               budget_month="2026-12", budget_reserved_micros=1_000_000)
    with pytest.raises(mod.CacheProbeUnavailable):
        mod.finalize(dict(job))
    ddb.update_item.assert_not_called()
    # The repeated step reads the committed settlement and records the result.
    ddb.get_item.return_value = {"Item": {"budget_released_micros": {"N": "1000000"},
                                          "budget_settled_cost_micros": {"N": "500000"}}}
    monkeypatch.setattr(mod, "verify_result_closure", lambda _path: True)
    result = mod.finalize(dict(job))
    assert result["state"] == "completed" and result["cost_usd"] == 0.5
    ddb.transact_write_items.assert_called_once()


def _row(**overrides):
    return {"Item": {"job_id": "abc123", "execution_id": "execution-1", "state": "building",
                     "budget_month": "2026-12", "budget_reserved_micros": 1_000_000} | overrides}


def test_failed_finalize_leaves_a_terminal_row_before_settling(orch):
    mod, clients, ddb, table = orch
    table.get_item.return_value = _row()
    clients["ssm"].put_parameter.side_effect = FakeClientError({"Error": {"Code": "TooManyUpdates"}})
    ddb.transact_write_items.side_effect = TransactionCanceledException("TransactionConflict", "None")
    job = _job(build_state="completed", result_path="/nix/store/out123-x", attempts=1,
               budget_month="2026-12", budget_reserved_micros=1_000_000,
               control_error={"Error": "CacheProbeUnavailable", "Cause": "timed out"})
    with pytest.raises(mod.BudgetContention):
        mod.record_failure(dict(job))
    fields = ddb.update_item.call_args.kwargs["ExpressionAttributeValues"]
    assert fields[":state"] == {"S": "failed"}
    assert fields[":budget_settlement_pending"] == {"BOOL": True}

    # The repeated step only has the settlement left to do.
    table.get_item.return_value = _row(state="failed", budget_settlement_pending=True)
    ddb.transact_write_items.side_effect = None
    ddb.update_item.reset_mock()
    result = mod.record_failure(dict(job))
    assert result["state"] == "failed" and result["error"]["kind"] == "cache_unknown"
    assert result["budget_settlement_pending"] is False
    ddb.update_item.assert_not_called()
    update = ddb.transact_write_items.call_args.kwargs["TransactItems"][1]["Update"]
    assert "budget_settlement_pending = :pending" in update["UpdateExpression"]
    assert update["ExpressionAttributeValues"][":pending"] == {"BOOL": False}


def test_failed_finalize_keeps_the_build_error_and_the_unconfirmed_cleanup(orch):
    mod, _clients, ddb, table = orch
    table.get_item.return_value = _row()
    result = mod.record_failure(_attempt(
        build_state="failed", error={"kind": "build", "message": "compile error"},
        cleanup_error={"Cause": "still running"}, control_error={"Error": "ClientError", "Cause": "x"},
    ))
    assert result["error"]["kind"] == "build"
    assert result["budget_settlement_pending"] is True
    fields = ddb.update_item.call_args.kwargs["ExpressionAttributeValues"]
    assert "still running" in fields[":cleanup_pending"]["S"]
    ddb.transact_write_items.assert_not_called()


def test_failed_reserve_releases_a_committed_reservation_only_for_its_owner(orch):
    mod, clients, ddb, table = orch
    submitted = {key: value for key, value in _job().items()
                 if key not in {"reserved", "attempts", "execution_id", "build_deadline"}}
    event = json.dumps({"action": "record_failure", "execution_id": "execution-1",
                        "job": submitted | {"error": {"Error": "Lambda.Unknown", "Cause": "lost response"}}})
    table.get_item.return_value = _row(execution_id="another-execution")
    assert mod.handler(json.loads(event), None)["state"] == "failed"
    ddb.update_item.assert_not_called()
    ddb.transact_write_items.assert_not_called()
    clients["ssm"].put_parameter.assert_not_called()

    table.get_item.return_value = _row(state="provisioning")
    assert mod.handler(json.loads(event), None)["error"]["kind"] == "infra"
    budget = ddb.transact_write_items.call_args.kwargs["TransactItems"][0]["Update"]
    assert budget["ExpressionAttributeValues"] == {":reserved": {"N": "1000000"}, ":spent": {"N": "0"}}


def test_failed_finalize_keeps_a_result_that_was_already_recorded(orch):
    mod, _clients, ddb, table = orch
    table.get_item.return_value = _row(state="completed", cache_verified=True, result_path="/nix/store/out123-x")
    result = mod.record_failure(_job(control_error={"Error": "Sandbox.Timedout"}))
    assert result["state"] == "completed" and result["cache_verified"] is True
    assert result["result_path"] == "/nix/store/out123-x" and "error" not in result
    ddb.update_item.assert_not_called()
    ddb.transact_write_items.assert_not_called()


@pytest.mark.parametrize("verification, expected", [(None, False), ("full-closure", True)])
def test_worker_cache_marker_distinguishes_legacy_metadata(orch, monkeypatch, verification, expected):
    mod = orch[0]
    marker = {"state": "completed", "result_path": "/nix/store/out123-x",
              "cache_verified": True, "cache_verification": verification}
    monkeypatch.setattr(mod, "_get_parameter", lambda *_: {"Value": json.dumps(marker)})
    job = _attempt()
    assert mod._read_attempt_result(job)
    assert job["result_cache_verified"] is expected


def test_worker_verified_closure_is_enough_without_a_separate_verifier(orch, monkeypatch):
    mod, _clients, _ddb, _table = orch
    monkeypatch.setattr(mod, "CACHE_VERIFIER_ARN", "")
    assert mod.verify_result_closure_impl("/nix/store/out123-x") is False
    result = mod.finalize(_job(
        build_state="completed", result_path="/nix/store/out123-x", result_cache_verified=True,
    ))
    assert result["state"] == "completed"
    assert result["cache_verified"] is True

    result = mod.finalize(_job(
        build_state="completed", result_path="/nix/store/out123-x", result_cache_verified=False,
    ))
    assert result["state"] == "failed"
    assert result["cache_verified"] is False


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
    assert (config["max_jobs"], config["cores"]) == (1, 8)
    assert clients["ec2"].create_fleet.call_args.kwargs["SpotOptions"]["MaxTotalPrice"] == "0.45"

    retry.update(build_state="failed", error={"kind": kind, "message": "second"})
    assert not mod.retry_decision(retry)["retry_build"]
    final = mod.finalize(mod.cleanup(retry))
    assert final["state"] == "failed"
    assert clients["ec2"].terminate_instances.call_count == 2
    marker = json.loads(clients["ssm"].put_parameter.call_args.kwargs["Value"])
    assert marker["attempt_failure"]["message"] == "first"
    assert marker["error"]["message"] == "second"


def test_spot_disk_failure_guides_operator_without_repeating_same_envelope(orch):
    mod, clients, _, _ = orch
    path = "/nix/store/" + "a" * 32 + "-result"
    failure = {"kind": "disk_space", "message": "publication scratch required",
               "disk": {"phase": "cache_publish", "available_bytes": 100, "required_bytes": 200}}
    job = _attempt(build_state="failed", error=failure, result_path=path)
    assert not mod.retry_decision(job)["retry_build"]
    mod.finalize(job)
    marker = json.loads(clients["ssm"].put_parameter.call_args.kwargs["Value"])
    assert marker["error"] == failure
    assert marker["operator_action"] == {
        "reason": "disk_capacity", "next": "review_disk_envelope", "result_path": path,
        "verify_cache_before_rebuild": True,
    }


def test_operator_cancel_prevents_provision_and_cleans_an_active_attempt(orch):
    mod, clients, _, _ = orch
    job = _attempt()
    parameter = mod._parameter(job, mod._cancel_name(job))

    def get_parameter(*, Name):
        if Name == parameter:
            return {"Parameter": {"Value": "requested"}}
        raise _missing_parameter()

    clients["ssm"].get_parameter.side_effect = get_parameter
    assert mod.prepare_attempt(_job())["skip_provision"]
    assert mod.provision(_job())["error"]["kind"] == "cancelled"
    clients["ec2"].create_fleet.assert_not_called()
    assert mod.check_status(job)["error"]["kind"] == "cancelled"
    assert not mod.retry_decision(job)["retry_build"]
    clients["ec2"].describe_instances.return_value = {"Reservations": []}
    mod.finalize(mod.cleanup(job))
    clients["ec2"].terminate_instances.assert_called_once_with(InstanceIds=["i-1"])
    clients["ssm"].delete_parameter.assert_any_call(Name=parameter)
    marker = json.loads(clients["ssm"].put_parameter.call_args.kwargs["Value"])
    assert marker["error"]["kind"] == "cancelled"


@pytest.mark.parametrize("maximum,expected_state", [(160, "outside_approved_disk"), (190, "approval_required")])
def test_spot_disk_recovery_quotes_measured_closure_before_resubmission(orch, maximum, expected_state):
    mod, _, _, _ = orch
    gib = 2**30
    envelope = {"workspace_gib": 96, "result_gib": 20, "max_ebs_gib": maximum}
    failure = {"kind": "disk_space", "message": "low space", "disk": {
        "phase": "cache_publish", "available_bytes": gib, "required_bytes": 3 * gib,
        "closure_bytes": 25 * gib,
    }}
    job = _attempt(spot_disk=envelope, build_state="failed", error=failure)
    mod.retry_decision(job)
    assert not job["retry_build"] and job["spot_disk"] == envelope
    proposal = job["operator_action"]["proposal"]
    assert proposal["state"] == expected_state
    if expected_state == "approval_required":
        assert proposal["spot_disk"] == envelope | {"result_gib": 25}
        assert proposal["ebs_gib"] == 162 and proposal["upper_bound_usd_estimate"] > 0
    else:
        assert proposal["minimum_ebs_gib"] == 162 and proposal["approved_max_ebs_gib"] == maximum


@pytest.mark.parametrize("cached,budget,deadline,retry", [
    (True, 5_000_000, 20_000, False),
    (None, 5_000_000, 20_000, False),
    (False, 0, 20_000, False),
    (False, 5_000_000, 10_010, False),
    (False, 5_000_000, 20_000, True),
])
def test_build_to_end_checks_cache_cost_and_deadline_before_growing_disk(
    orch, monkeypatch, cached, budget, deadline, retry,
):
    mod, _, _, _ = orch
    monkeypatch.setattr(mod, "CACHE_VERIFIER_ARN", "fixture")
    verifier = mock.Mock(return_value=cached)
    monkeypatch.setattr(mod, "verify_result_closure", verifier)
    gib = 2**30
    path = "/nix/store/" + "a" * 32 + "-result"
    job = _attempt(build_to_end=True, build_deadline=deadline, budget_reserved_micros=budget,
                   out_path=path, spot_disk={"workspace_gib": 96, "result_gib": 20, "max_ebs_gib": 190},
                   volume_gib=152, build_state="failed", error={
                       "kind": "disk_space", "message": "low space", "disk": {
                           "phase": "cache_publish", "available_bytes": gib,
                           "required_bytes": 3 * gib, "closure_bytes": 25 * gib,
                       },
                   })
    mod.retry_decision(job)
    verifier.assert_called_once_with(path)
    assert job["retry_build"] is retry
    if cached is True:
        assert job["build_state"] == "completed" and job["result_path"] == path
    elif retry:
        assert job["volume_gib"] == 152
        mod.prepare_attempt(job)
        assert job["volume_gib"] == 162 and job["build_deadline"] == deadline
        assert job["attempts"] == 2
    else:
        assert job["operator_action"]["proposal"]["state"] == "approval_required"


@pytest.mark.parametrize("cached", [True, False, None])
def test_spot_heartbeat_loss_checks_exact_cache_before_retry(orch, monkeypatch, cached):
    mod, clients, _, _ = orch
    path = "/nix/store/" + "a" * 32 + "-known-result"
    lookup = mock.Mock(return_value=cached)
    monkeypatch.setattr(mod, "verify_result_closure", lookup)
    job = _attempt(out_path=path, build_state="failed",
                   error={"kind": "heartbeat_lost", "message": "worker heartbeat expired"})
    mod.retry_decision(job)
    lookup.assert_called_once_with(path)
    assert job["retry_build"] is (cached is False)
    clients["ec2"].create_fleet.assert_not_called()
    if cached is True:
        assert job["build_state"] == "completed" and job["result_path"] == path
    if cached is None:
        assert job["retry_skipped"] == "project cache verification is unavailable"


@pytest.mark.parametrize("kind", ["cache", "timeout"])
@pytest.mark.parametrize("cached", [True, False, None])
def test_spot_reconciles_publication_without_reprovisioning(orch, monkeypatch, kind, cached):
    mod, clients, _, _ = orch
    path = "/nix/store/" + "a" * 32 + "-known-result"
    lookup = mock.Mock(return_value=cached)
    monkeypatch.setattr(mod, "verify_result_closure", lookup)
    job = _attempt(out_path=path, result_path=path, build_state="failed",
                   error={"kind": kind, "message": "worker failed before confirming publication"})
    mod.retry_decision(job)
    lookup.assert_called_once_with(path)
    assert job["build_state"] == ("completed" if cached is True else "failed")
    assert not job["retry_build"]
    clients["ec2"].create_fleet.assert_not_called()


def test_spot_reconciliation_does_not_accept_a_different_realized_output(orch, monkeypatch):
    mod, _, _, _ = orch
    lookup = mock.Mock(return_value=True)
    monkeypatch.setattr(mod, "verify_result_closure", lookup)
    job = _attempt(out_path="/nix/store/" + "a" * 32 + "-expected",
                   result_path="/nix/store/" + "b" * 32 + "-different", build_state="failed",
                   error={"kind": "cache", "message": "worker failed before confirmation"})
    mod.retry_decision(job)
    lookup.assert_not_called()
    assert job["build_state"] == "failed" and not job["retry_build"]




def _resume_orch(orch):
    mod, clients, _ddb, _table = orch
    _mock_provision(orch)
    clients["ec2"].describe_images.return_value = {"Images": [{
        "ImageId": "ami-123", "RootDeviceName": "/dev/xvda",
        "Tags": [{"Key": "BuildJobProtocol", "Value": "7"}],
    }]}
    clients["ec2"].create_volume.return_value = {"VolumeId": "vol-state"}
    mod.SUBNET_IDS = ["a", "b"]
    mod.SUBNET_ZONES = {"a": "zone-a", "b": "zone-b"}
    return mod, clients


def _running(zone="zone-b"):
    return {"Reservations": [{"Instances": [{
        "State": {"Name": "running"}, "Placement": {"AvailabilityZone": zone},
    }]}]}


def test_resume_launches_nested_virtualization_and_a_guest_that_fits_every_pool(orch):
    mod, clients = _resume_orch(orch)
    job = mod.provision(mod.prepare_attempt(_job(resume=True)))

    template = clients["ec2"].create_launch_template.call_args.kwargs["LaunchTemplateData"]
    assert template["CpuOptions"] == {"NestedVirtualization": "enabled"}
    overrides = clients["ec2"].create_fleet.call_args.kwargs["LaunchTemplateConfigs"][0]["Overrides"]
    assert {o["InstanceType"] for o in overrides} == {"c8i.4xlarge", "m8i.4xlarge"}
    config = _worker_config(clients["ssm"])
    assert config["resume"] == {"memory_mib": 27648, "cpus": 16, "disk_gib": 150}
    assert job["state_gib"] == 150 + 27 + 32 + 8
    images = clients["ec2"].describe_images.call_args.kwargs["Filters"]
    assert images == [{"Name": "tag:BuildJobProtocol", "Values": ["7"]}]


def test_resume_state_volume_follows_the_first_machine_and_is_attached_once(orch):
    mod, clients = _resume_orch(orch)
    job = mod.provision(mod.prepare_attempt(_job(resume=True)))
    clients["ec2"].describe_instances.return_value = _running()
    clients["ssm"].get_parameter.side_effect = _missing_parameter()
    clients["ec2"].attach_volume.side_effect = [
        FakeClientError({"Error": {"Code": "IncorrectState"}}), {},
    ]

    for _ in range(4):
        job = mod.check_status(job)

    created = clients["ec2"].create_volume.call_args
    assert clients["ec2"].create_volume.call_count == 1
    assert created.kwargs["AvailabilityZone"] == "zone-b" and created.kwargs["Size"] == 217
    tags = {t["Key"]: t["Value"] for t in created.kwargs["TagSpecifications"][0]["Tags"]}
    assert tags["ResumeJob"] == "abc123" and "BuildAttempt" not in tags
    assert clients["ec2"].attach_volume.call_count == 2
    assert job["state_attached"] == job["attempt_token"]


def test_resume_replacement_stays_in_the_zone_of_the_saved_state(orch):
    mod, clients = _resume_orch(orch)
    job = _attempt(resume=True, state_volume_id="vol-state", state_zone="zone-a", build_state="failed",
                   error={"kind": "spot_interruption", "message": "saved"})
    assert mod.retry_decision(job)["retry_build"]
    clients["ec2"].describe_instances.return_value = {"Reservations": []}
    mod.provision(mod.prepare_attempt(mod.cleanup(job)))
    overrides = clients["ec2"].create_fleet.call_args.kwargs["LaunchTemplateConfigs"][0]["Overrides"]
    assert {o["SubnetId"] for o in overrides} == {"a"}
    assert {o["InstanceType"] for o in overrides} == {"c8i.4xlarge", "m8i.4xlarge"}
    clients["ec2"].delete_volume.assert_not_called()


@pytest.mark.parametrize("kind", ["resume_infra", "heartbeat_lost", "spot_interruption"])
def test_resume_retry_keeps_parallelism(orch, kind):
    mod, clients = _resume_orch(orch)
    job = _attempt(resume=True, state_volume_id="vol-state", state_zone="zone-a", build_state="failed",
                   error={"kind": kind, "message": "x"})
    assert mod.retry_decision(job)["retry_build"]
    clients["ec2"].describe_instances.return_value = {"Reservations": []}
    mod.provision(mod.prepare_attempt(mod.cleanup(job)))
    config = _worker_config(clients["ssm"])
    assert (config["max_jobs"], config["cores"]) == (2, 16)


@pytest.mark.parametrize("kind,attempts,retry", [
    ("spot_interruption", 2, True),
    ("spot_interruption", 3, False),
    ("resume_infra", 1, True),
    ("oom", 1, False),
])
def test_resume_retries_only_what_continuing_can_fix(orch, kind, attempts, retry):
    mod, _clients = _resume_orch(orch)
    job = _attempt(resume=True, attempts=attempts, build_state="failed", error={"kind": kind, "message": "x"})
    assert mod.retry_decision(job)["retry_build"] is retry


@pytest.mark.parametrize("overrides,message", [
    ({"system": "aarch64-linux"}, "only for x86_64-linux"),
    ({"workload": "memory-heavy", "profile": "large"}, "memory-heavy"),
    ({"build_to_end": True}, "build_to_end"),
    ({"spot_disk": {"workspace_gib": 20, "result_gib": 5, "max_ebs_gib": 160}}, "two volumes"),
    ({"spot_disk": {"workspace_gib": 20, "result_gib": 40, "max_ebs_gib": 370}}, "two volumes"),
])
def test_resume_rejects_what_it_cannot_carry_before_reserving(orch, overrides, message):
    mod, _clients = _resume_orch(orch)
    job = mod.reserve(_job(resume=True, **overrides))
    assert job["reserved"] is False and message in job["error"]["message"]


def test_resume_cost_includes_the_state_volume(orch):
    mod = _resume_orch(orch)[0]
    profile = mod.PROFILES[("x86_64-linux", "standard")]
    plain, resumable = _job(), _job(resume=True)
    extra = mod._job_cost(resumable, 3600, 150, profile) - mod._job_cost(plain, 3600, 150, profile)
    assert 0.15 < extra < 0.17


@pytest.mark.parametrize("failure,left", [
    (None, False), ("InvalidVolume.NotFound", False), ("VolumeInUse", True), ("UnauthorizedOperation", True),
])
def test_a_leftover_state_volume_never_fails_the_finished_build(orch, monkeypatch, failure, left):
    mod, clients = _resume_orch(orch)
    monkeypatch.setattr(mod.time, "sleep", lambda _s: None)
    monkeypatch.setattr(mod, "verify_result_closure", lambda _path: True)
    if failure:
        clients["ec2"].delete_volume.side_effect = FakeClientError({"Error": {"Code": failure}})
    job = _job(resume=True, state_volume_id="vol-state", build_state="completed",
               result_path="/nix/store/out123-x", budget_month="2026-12", budget_reserved_micros=1,
               attempt_cleanup_confirmed=True, state="building")
    result = mod.finalize(job)
    assert result["state"] == "completed" and "cleanup_error" not in result
    assert ("state_volume_pending" in result) is left
    assert result["state_volume_until"] == (job["build_deadline"] if left else 10_000)


def test_a_network_error_leaves_the_state_volume_for_the_watchdog(orch):
    mod, clients = _resume_orch(orch)
    failure = mod.BotoCoreError()
    clients["ec2"].describe_volumes.side_effect = failure
    clients["ec2"].delete_volume.side_effect = failure
    job = _job(resume=True, state_volume_id="vol-state")
    mod._delete_state_volume(job)
    assert job["state_volume_pending"] == ["vol-state"]


def test_state_volume_is_found_by_tag_when_the_step_lost_its_id(orch):
    mod, clients = _resume_orch(orch)
    created = dt.datetime.fromtimestamp(9_000, dt.UTC)
    clients["ec2"].describe_volumes.return_value = {"Volumes": [{"VolumeId": "vol-lost", "CreateTime": created}]}
    job = _job(resume=True)
    mod._delete_state_volume(job)
    assert (job["state_volume_created_at"], job["state_volume_until"]) == (9_000, 10_000)
    clients["ec2"].delete_volume.assert_called_once_with(VolumeId="vol-lost")
    filters = clients["ec2"].describe_volumes.call_args.kwargs["Filters"]
    assert {"Name": "tag:ResumeToken", "Values": [mod._state_token(job)]} in filters


def test_state_volume_is_charged_from_creation_until_deletion_once(orch):
    mod = _resume_orch(orch)[0]
    profile = mod.PROFILES[("x86_64-linux", "standard")]
    billing = {"a": {"seconds": 100, "volume_gib": 150}, "b": {"seconds": 100, "volume_gib": 150}}
    job = _job(resume=True, state_gib=217, attempt_billing=billing, attempt_cleanup_confirmed=True,
               state_volume_created_at=1_000, state_volume_until=4_600)
    plain = _job(attempt_billing=billing, attempt_cleanup_confirmed=True)
    extra = mod._attempt_cost(job, profile, 10_000) - mod._attempt_cost(plain, profile, 10_000)
    assert extra == pytest.approx(mod._state_cost(job, 3_600, 150))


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
    assert (config["max_jobs"], config["cores"], config["expires_at"]) == (1, 16, 20_000)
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


def test_long_failed_attempt_needs_time_to_repeat_observed_work(orch):
    mod = orch[0]
    job = _attempt(build_state="failed", build_deadline=10_600, started_at=2_000,
                   error={"kind": "spot_interruption", "message": "reclaimed"})
    assert not mod.retry_decision(job)["retry_build"]
    assert job["retry_required_seconds"] == 8_480
    assert mod.prepare_attempt(job)["skip_provision"]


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
        if Name.endswith("/cancel"):
            raise _missing_parameter()
        assert "/attempt-1/" in Name
        if Name.endswith("/status"):
            raise _missing_parameter()
        return {"Parameter": {"LastModifiedDate": dt.datetime.fromtimestamp(10_000 - heartbeat_age, dt.UTC)}}

    clients["ssm"].get_parameter.side_effect = get_parameter
    result = mod.check_status(_attempt())
    assert result["build_state"] == expected
    if expected == "failed":
        assert result["error"]["kind"] == "heartbeat_lost"


def test_worker_activity_distinguishes_quiet_build_from_dead_worker(orch):
    mod, clients, _, _ = orch
    job = _attempt()
    heartbeat = {
        "Value": '{"phase":"nix_build","log_bytes":100}',
        "LastModifiedDate": dt.datetime.fromtimestamp(10_000, dt.UTC),
    }
    mod._observe_worker_activity(job, heartbeat, 10_000)
    assert not job["worker_activity"]["progress_unverified"]
    heartbeat["LastModifiedDate"] = dt.datetime.fromtimestamp(10_901, dt.UTC)
    mod._observe_worker_activity(job, heartbeat, 10_901)
    assert job["worker_activity"]["progress_unverified"]
    assert job["worker_activity"]["last_activity_at"] == 10_000
    heartbeat["Value"] = '{"phase":"cache_publish","log_bytes":0}'
    mod._observe_worker_activity(job, heartbeat, 10_901)
    assert not job["worker_activity"]["progress_unverified"]
    assert clients["ssm"].put_parameter.call_count == 3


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


def test_watchdog_keeps_the_image_that_builds_use(orch, monkeypatch):
    monkeypatch.setenv("LOCK_TABLE", "locks")
    spec = importlib.util.spec_from_file_location("watchdog", ORCHESTRATOR_PATH.with_name("watchdog.py"))
    watchdog = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(watchdog)
    ec2, ssm, dynamodb = mock.Mock(), mock.Mock(), mock.Mock()
    monkeypatch.setattr(watchdog.boto3, "client", lambda name: {"ec2": ec2, "ssm": ssm, "dynamodb": dynamodb}[name])
    dynamodb.get_item.return_value = {}
    ec2.describe_fleets.return_value = {}
    ec2.get_paginator.return_value.paginate.return_value = []
    ec2.describe_images.return_value = {"Images": [
        {"ImageId": f"ami-{day}", "Architecture": "x86_64", "CreationDate": f"2026-12-0{day}"} for day in range(1, 5)
    ]}
    ssm.get_paginator.side_effect = lambda name: mock.Mock(paginate=mock.Mock(return_value=[
        {"Parameters": [{"Value": "ami-1"}] if name == "get_parameters_by_path" else []}
    ]))
    assert watchdog.handler({}, None)["amis"] == ["ami-2"]


@pytest.mark.parametrize(("system", "expected_types"), [
    ("x86_64-linux", {"r8a.4xlarge", "m7i.8xlarge", "r7i.4xlarge", "m8i.8xlarge"}),
    ("aarch64-linux", {"r8g.4xlarge", "m8g.8xlarge", "m7g.8xlarge"}),
])
def test_memory_heavy_has_explicit_retry_and_more_ram(orch, system, expected_types):
    from nix_aws.cli import MEMORY_HEAVY_INSTANCE_TYPES

    mod, clients, _ddb, _table = orch
    _mock_provision(orch)
    mod.SUBNET_IDS = ["subnet-1", "subnet-2", "subnet-3"]
    job = _job(system=system, profile="large", workload="memory-heavy")
    for attempt, expected in [(1, (1, 16)), (2, (1, 8))]:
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
    } == {"c8i.8xlarge", "c6a.8xlarge", "c7i.8xlarge", "m7i.8xlarge"}


@pytest.mark.parametrize("verifier,protocol,accepted", [
    (True, "3", False),
    (True, "4", True),
    (True, "5", True),
    (True, "6", True),
    (True, "7", True),
    (False, "4", False),
    (False, "5", True),
    (False, "6", True),
    (False, "7", True),
])
def test_github_build_requires_verification_capable_ami(orch, monkeypatch, verifier, protocol, accepted):
    mod, clients, _ddb, _table = orch
    _mock_provision(orch)
    monkeypatch.setattr(mod, "CACHE_VERIFIER_ARN", "verifier" if verifier else "")
    expected = ["4", "5", "6", "7"] if verifier else ["5", "6", "7"]

    def describe_images(*, ImageIds, Owners, Filters):
        assert ImageIds == ["ami-123"] and Owners == ["self"]
        assert Filters == [{"Name": "tag:BuildJobProtocol", "Values": expected}]
        images = [{"ImageId": "ami-123", "RootDeviceName": "/dev/xvda", "Tags": [{"Key": "BuildJobProtocol", "Value": protocol}]}]
        return {"Images": images if protocol in Filters[0]["Values"] else []}

    clients["ec2"].describe_images.side_effect = describe_images
    job = _job(
        github={}, source_kind="github", commit="a" * 40, verification="scripts/verify.sh",
        build_to_end=True, budget_reserved_micros=9_000_000, volume_gib=152,
        spot_disk={"workspace_gib": 96, "result_gib": 20, "max_ebs_gib": 220},
    )
    if not accepted:
        with pytest.raises(RuntimeError, match="required build-job protocol"):
            mod.provision(mod.prepare_attempt(job))
        clients["ec2"].create_fleet.assert_not_called()
        return
    mod.provision(mod.prepare_attempt(job))
    config = _worker_config(clients["ssm"])
    assert config["commit"] == "a" * 40
    assert config["verification"] == "scripts/verify.sh"
    assert config.get("adaptive_disk_max_gib") == (220 if protocol in ("6", "7") else None)


@pytest.mark.parametrize("opted_in,budget,ceiling", [
    (False, 9_000_000, 220), (True, 1, 220), (True, 9_000_000, 152),
])
def test_protocol_six_only_enables_growth_with_approved_headroom(orch, opted_in, budget, ceiling):
    mod, clients, _ddb, _table = orch
    _mock_provision(orch)
    clients["ec2"].describe_images.return_value = {
        "Images": [{"ImageId": "ami-123", "RootDeviceName": "/dev/xvda",
                    "Tags": [{"Key": "BuildJobProtocol", "Value": "6"}]}],
    }
    job = _job(build_to_end=opted_in, budget_reserved_micros=budget, volume_gib=152,
               spot_disk={"workspace_gib": 96, "result_gib": 20, "max_ebs_gib": ceiling})
    mod.provision(mod.prepare_attempt(job))
    assert "adaptive_disk_max_gib" not in _worker_config(clients["ssm"])
    assert "adaptive_disk_max_gib" not in job


@pytest.fixture
def resize_case(orch):
    _mod, clients, ddb, table = orch
    ec2 = clients["ec2"]
    gib = 2**30
    job = _attempt(
        spot_disk={"workspace_gib": 96, "result_gib": 20, "max_ebs_gib": 220},
        build_to_end=True, volume_gib=152, adaptive_disk_max_gib=220, budget_reserved_micros=9_000_000,
        worker_activity={"phase": "nix_build", "disk": {
            "status": "ready", "size_bytes": 148 * gib, "free_bytes": gib,
        }},
    )
    instance = {"RootDeviceName": "/dev/sda1", "BlockDeviceMappings": [{
        "DeviceName": "/dev/sda1", "Ebs": {"VolumeId": "vol-ab1", "DeleteOnTermination": True},
    }]}
    volume = {
        "VolumeId": "vol-ab1", "VolumeType": "gp3", "Size": 152,
        "Tags": [{"Key": name, "Value": value} for name, value in {
            "ManagedBy": "proj", "Project": "proj", "SessionId": "abc123", "BuildAttempt": "attempt-1",
        }.items()],
        "Attachments": [{"InstanceId": "i-1", "Device": "/dev/sda1", "State": "attached"}],
    }
    item = {"execution_id": job["execution_id"], "active_attempt": job["attempt_token"]}
    table.get_item.return_value = {"Item": item}
    ec2.describe_volumes.return_value = {"Volumes": [volume]}
    ec2.describe_volumes_modifications.return_value = {"VolumesModifications": []}

    def update_item(**kwargs):
        values = kwargs["ExpressionAttributeValues"]
        if ":intent" in values:
            token = values[":attempt"]["S"]
            if item.get("resize_attempt") == token or item.get("active_attempt") != token:
                raise FakeClientError({"Error": {"Code": "ConditionalCheckFailedException"}})
            item.update(resize_attempt=token, resize_intent=values[":intent"]["S"])
        elif kwargs["UpdateExpression"] == "REMOVE active_attempt":
            item.pop("active_attempt", None)

    ddb.update_item.side_effect = update_item
    return job, instance, volume, item


@pytest.mark.parametrize("reason", ["write_rate", "publication_scratch"])
def test_disk_pressure_triggers_resize_before_the_static_threshold(orch, resize_case, reason):
    mod, clients, _ddb, _table = orch
    job, instance, _volume, _item = resize_case
    gib = 2**30

    def observe(now, free, *, published=False, sampled_at=None):
        sample = {"phase": "cache_publish" if published else "nix_build", "log_bytes": 1,
                  "disk": {"status": "ready", "size_bytes": 148 * gib, "free_bytes": free * gib,
                           "sampled_at": now if sampled_at is None else sampled_at}}
        if published:
            sample["publication_scratch_bytes"] = 62 * gib
        mod._observe_worker_activity(job, {"Value": json.dumps(sample),
                                      "LastModifiedDate": dt.datetime.fromtimestamp(now, dt.UTC)}, now)
        mod._grow_spot_disk(job, instance, now)

    observe(10_000, 61)
    clients["ec2"].modify_volume.assert_not_called()
    observe(10_020, 51, sampled_at=9_900)
    clients["ec2"].modify_volume.assert_not_called()
    observe(10_040, 61)
    observe(10_060, 51 if reason == "write_rate" else 61, published=reason == "publication_scratch",
            sampled_at=10_060 if reason == "write_rate" else 10_040)
    clients["ec2"].modify_volume.assert_called_once_with(VolumeId="vol-ab1", Size=220)


def test_online_resize_claim_survives_lost_response_and_duplicate_poll(orch, resize_case):
    mod, clients, ddb, table = orch
    job, instance, volume, item = resize_case
    ec2 = clients["ec2"]
    stale = job.copy()
    ec2.modify_volume.side_effect = mod.BotoCoreError()
    mod._grow_spot_disk(job, instance, 10_000)
    assert job["disk_growth"]["state"] == "request_unconfirmed"
    intent = json.loads(item["resize_intent"])
    assert intent["target_gib"] == 220
    assert "active_attempt = :attempt" in ddb.update_item.call_args.kwargs["ConditionExpression"]

    # Even a poll that read before the write cannot acquire a second claim.
    table.get_item.side_effect = [{"Item": {"execution_id": job["execution_id"]}}, {"Item": item}]
    mod._grow_spot_disk(stale, instance, 10_001)
    mod._grow_spot_disk(stale, instance, 10_181)
    assert stale["disk_growth"]["state"] == "resize_unconfirmed"
    assert stale["attempt_volume_upper_gib"] == 220
    assert stale["volume_gib"] == 152
    ec2.modify_volume.assert_called_once_with(VolumeId="vol-ab1", Size=220)

    volume["Size"] = 220
    change = {"VolumeId": "vol-ab1", "ModificationState": "optimizing", "TargetSize": 220}
    ec2.describe_volumes_modifications.return_value = {"VolumesModifications": [change]}
    table.get_item.side_effect = None
    stale["worker_activity"]["disk"].update(size_bytes=215 * 2**30)
    mod._grow_spot_disk(stale, instance, 10_182)
    assert stale["disk_growth"]["state"] == "applied"
    assert stale["attempt_volume_gib"] == 220
    ec2.modify_volume.assert_called_once()


def test_lost_resize_claim_response_fails_closed(orch, resize_case):
    mod, clients, ddb, _table = orch
    job, instance, _volume, item = resize_case
    update_item = ddb.update_item.side_effect

    def commit_then_lose_response(**kwargs):
        update_item(**kwargs)
        raise mod.BotoCoreError()

    ddb.update_item.side_effect = commit_then_lose_response
    mod._grow_spot_disk(job, instance, 10_000)
    assert job["disk_growth"]["state"] == "intent_unconfirmed"
    assert "resize_intent" in item
    mod._grow_spot_disk(job, instance, 10_200)
    assert job["disk_growth"]["state"] == "resize_unconfirmed"
    assert job["attempt_volume_upper_gib"] == 220
    clients["ec2"].modify_volume.assert_not_called()


def test_disk_recovery_starts_from_the_grown_filesystem_envelope(orch, resize_case):
    mod, _clients, _ddb, _table = orch
    job, _instance, _volume, _item = resize_case
    job.update(attempt_fs_grown=True, attempt_volume_gib=220, attempt_volume_upper_gib=220)
    failure = {
        "kind": "disk_space", "message": "scratch exhausted",
        "disk": {"phase": "cache_publish", "available_bytes": 1, "required_bytes": 2**30},
    }
    job.update(build_state="failed", error=failure)
    mod.verify_result_closure = lambda _: False
    job["out_path"] = "/nix/store/" + "a" * 32 + "-result"
    result = mod.retry_decision(job)
    assert not result["retry_build"]
    assert result["operator_action"]["proposal"] == {
        "state": "outside_approved_disk", "minimum_ebs_gib": 221, "approved_max_ebs_gib": 220,
    }


@pytest.mark.parametrize("reason", [
    "wrong_tag", "wrong_attachment", "retained_root", "optimizing", "failed", "budget", "deadline",
])
def test_resize_does_not_claim_unapproved_volume_or_window(orch, resize_case, reason):
    mod, clients, _ddb, _table = orch
    job, instance, volume, item = resize_case
    ec2 = clients["ec2"]
    if reason == "wrong_tag":
        volume["Tags"][-1]["Value"] = "other"
    elif reason == "wrong_attachment":
        volume["Attachments"][0]["InstanceId"] = "i-other"
    elif reason == "retained_root":
        instance["BlockDeviceMappings"][0]["Ebs"]["DeleteOnTermination"] = False
    elif reason in ("optimizing", "failed"):
        ec2.describe_volumes_modifications.return_value = {"VolumesModifications": [
            {"VolumeId": "vol-ab1", "ModificationState": reason},
        ]}
    elif reason == "budget":
        job["budget_reserved_micros"] = 1
    else:
        job["build_deadline"] = 10_100
    mod._grow_spot_disk(job, instance, 10_000)
    assert "resize_intent" not in item
    ec2.modify_volume.assert_not_called()


def test_resize_iam_denial_and_failed_readback_never_resubmit(orch, resize_case):
    mod, clients, _ddb, _table = orch
    job, instance, _volume, _item = resize_case
    ec2 = clients["ec2"]
    ec2.modify_volume.side_effect = FakeClientError({"Error": {"Code": "UnauthorizedOperation"}})
    mod._grow_spot_disk(job, instance, 10_000)
    assert job["disk_growth"]["code"] == "UnauthorizedOperation"
    ec2.describe_volumes_modifications.return_value = {"VolumesModifications": [
        {"VolumeId": "vol-ab1", "ModificationState": "failed", "TargetSize": 220},
    ]}
    mod._grow_spot_disk(job, instance, 10_200)
    assert job["disk_growth"]["state"] == "request_failed"
    ec2.modify_volume.assert_called_once()


def test_resize_cleanup_holds_budget_until_exact_volume_is_gone(orch, resize_case, monkeypatch):
    mod, clients, ddb, _table = orch
    job, instance, volume, item = resize_case
    ec2 = clients["ec2"]
    monkeypatch.setattr(mod.time, "sleep", mock.Mock())
    monkeypatch.setattr(mod, "_instance_state", lambda _: "terminated")
    job.update(budget_month="2026-12", build_state="failed", error={"kind": "cancelled"})
    replay = job.copy()
    mod._grow_spot_disk(job, instance, 10_000)
    volume["Size"] = 220
    # The tag lookup can miss a volume whose tags changed during termination.
    ec2.describe_volumes.side_effect = lambda **kwargs: {"Volumes": [volume] if "VolumeIds" in kwargs else []}
    with pytest.raises(mod.CleanupIncomplete, match="EBS volume deletion"):
        mod.cleanup(replay.copy())
    pending = mod.finalize(replay | {"cleanup_error": "volume still present"})
    assert pending["budget_settlement_pending"]
    assert "active_attempt" not in item
    ddb.transact_write_items.assert_not_called()
    retry = mod.prepare_attempt(pending | {"error": {"kind": "oom"}})
    assert retry["skip_provision"] and retry["attempt_token"] == "attempt-1"

    def gone(**kwargs):
        if "VolumeIds" in kwargs:
            raise FakeClientError({"Error": {"Code": "InvalidVolume.NotFound"}})
        return {"Volumes": []}

    ec2.describe_volumes.side_effect = gone
    cleaned = mod.cleanup(pending)
    assert cleaned["attempt_billing"] == {"attempt-1": {"seconds": 30, "volume_gib": 220}}
    settled = mod.finalize(cleaned)
    assert settled["budget_settlement_pending"] is False
    assert "REMOVE #cleanup_pending" in ddb.update_item.call_args.kwargs["UpdateExpression"]
    ddb.transact_write_items.assert_called_once()


def test_cleanup_refuses_replacement_with_retained_root_even_without_resize(orch, monkeypatch):
    mod, clients, _ddb, _table = orch
    ec2 = clients["ec2"]
    monkeypatch.setattr(mod.time, "sleep", mock.Mock())
    job = _attempt(attempt_root_volume_id="vol-ab1")
    ec2.describe_instances.return_value = {"Reservations": []}
    ec2.describe_volumes.side_effect = lambda **kwargs: {
        "Volumes": [{"VolumeId": "vol-ab1", "Size": 152}] if "VolumeIds" in kwargs else [],
    }
    with pytest.raises(mod.CleanupIncomplete, match="EBS volume deletion"):
        mod.cleanup(job)


def test_replacement_uses_launch_size_and_bills_both_attempts(orch, resize_case):
    mod, clients, ddb, _table = orch
    job, instance, _volume, _item = resize_case
    ec2 = clients["ec2"]
    mod._grow_spot_disk(job, instance, 10_000)
    ec2.describe_volumes.return_value = {"Volumes": []}
    ec2.describe_instances.return_value = {"Reservations": []}
    recovered = mod.cleanup(job)
    _mock_provision(orch)
    replacement = mod.provision(mod.prepare_attempt(recovered))
    assert replacement["state"] == "building"
    assert replacement["volume_gib"] == 152
    assert "attempt_volume_upper_gib" not in replacement
    assert ec2.create_launch_template.call_args.kwargs["LaunchTemplateData"]["BlockDeviceMappings"][0][
        "Ebs"]["VolumeSize"] == 152
    replacement["adaptive_disk_max_gib"] = 0
    mod._now = lambda: 10_120
    cleaned = mod.cleanup(replacement)
    mod.cleanup(cleaned)
    assert cleaned["worker_seconds"] == 150
    assert {row["volume_gib"] for row in cleaned["attempt_billing"].values()} == {152, 220}
    cleaned["budget_month"] = "2026-12"
    profile = mod.PROFILES[("x86_64-linux", "standard")]
    expected = round(mod._spot_cost(30, 220, profile) + mod._spot_cost(120, 152, profile), 4)
    assert mod.finalize(cleaned)["cost_usd"] == expected
    transaction = ddb.transact_write_items.call_args.kwargs["TransactItems"]
    assert transaction[0]["Update"]["ExpressionAttributeValues"][":spent"] == {"N": str(mod._micros(expected))}


@pytest.mark.parametrize(("instance", "expected"), [
    ({"State": {"Name": "shutting-down"}, "StateReason": {"Code": "Server.SpotInstanceTermination"}},
     "spot_interruption"),
    ({"State": {"Name": "running"}, "SpotInstanceRequestId": "sir-1"}, "spot_interruption"),
    ({"State": {"Name": "running"}}, "infra"),
])
def test_generic_worker_exit_during_spot_reclaim_stays_retryable(orch, instance, expected):
    mod, clients, _ddb, _table = orch
    marker = {"state": "failed", "error": {"kind": "infra", "message": "worker exited during nix_build"}}
    clients["ssm"].get_parameter.side_effect = None
    clients["ssm"].get_parameter.return_value = {"Parameter": {"Value": json.dumps(marker)}}
    clients["ec2"].describe_instances.return_value = {
        "Reservations": [{"Instances": [instance | {"InstanceId": "i-1"}]}],
    }
    clients["ec2"].describe_spot_instance_requests.return_value = {"SpotInstanceRequests": [{
        "InstanceId": "i-1", "Status": {"Code": "instance-terminated-no-capacity"},
    }]}
    job = _job(attempts=1, attempt_token="token", instance_id="i-1", started_at=10_000)
    assert mod._read_attempt_result(job)
    assert job["build_state"] == "failed"
    assert job["error"]["kind"] == expected
    if expected == "infra":
        assert job["error"] == marker["error"]


@pytest.mark.parametrize(("reason", "expected"), [
    ("Server.SpotInstanceTermination", "spot_interruption"),
    ("Client.UserInitiatedShutdown", "infra"),
])
def test_generic_worker_exit_is_checked_again_after_cleanup(orch, reason, expected):
    mod, clients, _ddb, _table = orch
    marker = {"state": "failed", "error": {"kind": "infra", "message": "worker exited during nix_build"}}
    clients["ssm"].get_parameter.side_effect = lambda *, Name: {"Parameter": {"Value": json.dumps(marker)}}
    instance = {"InstanceId": "i-1", "State": {"Name": "running"}, "InstanceType": "c7i.4xlarge",
                "Placement": {"AvailabilityZone": "zone-a"}}
    clients["ec2"].describe_instances.return_value = {"Reservations": [{"Instances": [instance]}]}
    clients["ec2"].delete_fleets.return_value = {}
    job = mod.retry_decision(mod.check_status(_attempt()))
    assert not job["retry_build"] and job["recheck_worker_exit"] is True

    # EC2 can drop placement details from a terminated instance.
    clients["ec2"].describe_instances.return_value = {"Reservations": [{"Instances": [{
        "InstanceId": "i-1", "State": {"Name": "terminated"}, "StateReason": {"Code": reason},
    }]}]}
    job = mod.retry_decision(mod.cleanup(job))
    assert "recheck_worker_exit" not in job
    assert job["error"]["kind"] == expected
    assert job["retry_build"] is (expected == "spot_interruption")
    assert job["attempt_diagnostics"]["1"]["availability_zone"] == "zone-a"
    assert job["attempt_diagnostics"]["1"]["ec2_state_reason"] == reason


def test_first_resize_accepts_a_volume_without_modification_history(orch, resize_case):
    mod, clients, _ddb, _table = orch
    job, instance, _volume, _item = resize_case
    # EC2 raises instead of returning an empty list for an unmodified volume.
    clients["ec2"].describe_volumes_modifications.side_effect = FakeClientError(
        {"Error": {"Code": "InvalidVolumeModification.NotFound"}})
    mod._grow_spot_disk(job, instance, 10_000)
    assert job["disk_growth"]["state"] == "requested"
    clients["ec2"].modify_volume.assert_called_once_with(VolumeId="vol-ab1", Size=220)
