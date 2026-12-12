import importlib.util
import json
import sys
import types
from pathlib import Path
from unittest.mock import Mock

import pytest


@pytest.fixture
def submit(monkeypatch):
    client = Mock()
    client.exceptions.ExecutionAlreadyExists = type("ExecutionAlreadyExists", (Exception,), {})
    boto3 = types.ModuleType("boto3")
    boto3.client = Mock(return_value=client)
    monkeypatch.setitem(sys.modules, "boto3", boto3)
    monkeypatch.setenv("REPOSITORY", "owner/allowed")
    monkeypatch.setenv("REPOSITORY_ID", "123")
    monkeypatch.setenv("BUILD_STATE_MACHINE_ARN", "arn:aws:states:region:account:stateMachine:build")
    path = Path(__file__).resolve().parents[2] / "infra/lambda/github_submit.py"
    spec = importlib.util.spec_from_file_location("github_submit_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.handler, client


def _request(**overrides):
    return {
        "commit": "a" * 40, "attribute": "br", "verification": "scripts/verify.sh",
        "system": "x86_64-linux", "profile": "large", "workload": "memory-heavy",
        "run_id": "456", "run_attempt": "1",
    } | overrides


def test_submission_binds_repository_and_commit_and_ignores_extra_fields(submit):
    handler, client = submit
    result = handler(_request(repository="outside/target", source_ref="https://example.test"), None)
    sent = client.start_execution.call_args.kwargs
    payload = json.loads(sent["input"])
    assert payload["source_ref"] == "https://github.com/owner/allowed.git"
    assert payload["commit"] == "a" * 40
    assert payload["github"]["repository_id"] == "123"
    assert payload["verification"] == "scripts/verify.sh"
    assert result["execution_arn"].endswith(sent["name"])


def test_submission_replay_returns_same_execution(submit):
    handler, client = submit
    first = handler(_request(), None)
    client.start_execution.side_effect = client.exceptions.ExecutionAlreadyExists()
    assert handler(_request(), None) == first
    assert handler(_request(run_attempt="2"), None)["execution_arn"] != first["execution_arn"]


@pytest.mark.parametrize(
    "extra", [{"commit": "main"}, {"verification": "../evil.sh"}, {"profile": "standard"},
              {"attribute": ".#br"}],
)
def test_invalid_requests_never_start_aws_execution(submit, extra):
    handler, client = submit
    with pytest.raises(ValueError):
        handler(_request(**extra), None)
    client.start_execution.assert_not_called()
