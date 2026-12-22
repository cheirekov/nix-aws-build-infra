import base64
import hashlib
import importlib.util
import json
import sys
import types
from io import BytesIO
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
    monkeypatch.setenv("SUBMISSIONS_TABLE", "submission-table")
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
    assert (payload["execution_policy"], payload["trust_domain"]) == ("aws-spot", "github:123")
    assert result["execution_arn"].endswith(sent["name"])
    row = client.put_item.call_args.kwargs["Item"]
    assert row["execution_arn"]["S"] == result["execution_arn"]
    assert json.loads(row["job"]["S"])["github"] == payload["github"]


def test_submission_replay_returns_same_execution(submit):
    handler, client = submit
    first = handler(_request(), None)
    client.start_execution.side_effect = client.exceptions.ExecutionAlreadyExists()
    assert handler(_request(), None) == first
    assert handler(_request(run_attempt="2"), None)["execution_arn"] != first["execution_arn"]


def test_hybrid_submits_only_pinned_recipe_and_exact_manifest(submit, monkeypatch):
    handler, client = submit
    expected = _request(verification="", execution_policy="shared-worker")
    recipe = {key: expected[key] for key in ("commit", "attribute", "profile", "system", "workload")} | {
        "project": "trusted-project",
        "store_path": f"/nix/store/{'a' * 32}-hybrid-result",
        "expression_sha256": "b" * 64,
        "nar_hash": "sha256-" + "c" * 43 + "=",
        "nar_size": 168,
        "ttl_seconds": 360,
    }
    monkeypatch.setenv("HYBRID_RECIPE", json.dumps(recipe))
    monkeypatch.setenv("HYBRID_STAGING_BUCKET", "stage")
    monkeypatch.setenv("GITHUB_PROOF_ROLE_ARN", "arn:aws:iam::123456789012:role/repository-submit")
    claims = {
        "iss": "https://token.actions.githubusercontent.com", "aud": "sts.amazonaws.com",
        "repository_id": "123", "repository": "owner/allowed", "sha": expected["commit"],
        "run_id": expected["run_id"], "run_attempt": expected["run_attempt"],
        "event_name": "workflow_dispatch", "sub": "repo:owner/allowed:environment:aws-build",
    }
    encoded = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    expected["github_proof"] = f"header.{encoded}.signature"
    with pytest.raises(ValueError, match="does not match"):
        handler(expected | {"commit": "d" * 40}, None)
    with pytest.raises(ValueError, match="verifier"):
        handler(expected | {"verification": "scripts/verify.sh"}, None)
    with pytest.raises(ValueError, match="OIDC job identity"):
        handler(expected | {"run_id": "987"}, None)
    with pytest.raises(ValueError, match="signed GitHub job identity"):
        handler(expected | {"github_proof": ""}, None)
    client.assume_role_with_web_identity.return_value = {"SubjectFromWebIdentityToken": "another-subject"}
    with pytest.raises(ValueError, match="did not confirm the GitHub subject"):
        handler(expected, None)
    client.start_execution.assert_not_called()
    client.put_object.assert_not_called()

    client.assume_role_with_web_identity.return_value = {"SubjectFromWebIdentityToken": claims["sub"]}
    result = handler(expected, None)
    payload = json.loads(client.start_execution.call_args.kwargs["input"])
    job = hashlib.sha256(result["execution_arn"].encode()).hexdigest()
    upload = client.put_object.call_args.kwargs
    assert upload["IfNoneMatch"] == "*"
    assert upload["Key"] == f"manifests/{job}.json"
    assert hashlib.sha256(upload["Body"]).hexdigest() == payload["staging_manifest_sha256"]
    assert json.loads(upload["Body"])["root"] == recipe["store_path"]
    assert payload["execution_policy"] == "shared-worker"
    assert payload["worker_plan"]["commit"] == expected["commit"]
    assert payload["worker_plan"]["expression_sha256"] == recipe["expression_sha256"]
    assert "github_proof" not in payload
    assert client.assume_role_with_web_identity.call_args.kwargs["WebIdentityToken"] == expected["github_proof"]


def test_closure_submission_accepts_only_the_evaluators_plan_and_deployment_hosts(submit, monkeypatch):
    handler, client = submit
    identity = {"commit": "a" * 40, "system": "x86_64-linux", "profile": "standard",
                "attribute": "packages.x86_64-linux.report", "repository_id": "123", "workload": "throughput"}
    plan = {"protocol": "offline-closure-v1", "commit": identity["commit"], "attribute": identity["attribute"],
            "input_bytes": 503, "input_sha256": "b" * 64, "expression_sha256": "c" * 64,
            "store_path": f"/nix/store/{'a' * 32}-report", "trusted_hosts": ["outside-policy"]}
    approval = identity | {"worker_plan": plan}
    claims = {"iss": "https://token.actions.githubusercontent.com", "aud": "sts.amazonaws.com",
              "repository": "owner/allowed", "repository_id": "123", "sha": identity["commit"],
              "run_id": "456", "run_attempt": "1", "event_name": "workflow_dispatch", "sub": "protected"}
    proof = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    request = _request(**identity, verification="", execution_policy="shared-closure", github_proof=f"a.{proof}.b",
                       worker_plan={"store_path": "/tmp/forged"})
    monkeypatch.setenv("HYBRID_CLOSURE_POLICY", json.dumps({"project": "trusted", "trusted_hosts": ["worker-a"],
                                                        "ttl_seconds": 900}))
    monkeypatch.setenv("HYBRID_STAGING_BUCKET", "stage")
    monkeypatch.setenv("GITHUB_PROOF_ROLE_ARN", "test-role")
    client.assume_role_with_web_identity.return_value = {"SubjectFromWebIdentityToken": "protected"}
    client.get_object.side_effect = lambda **_: {"Body": BytesIO(json.dumps(approval).encode())}

    with pytest.raises(ValueError, match="does not match"):
        handler(request | {"attribute": "different"}, None)
    client.start_execution.assert_not_called()
    handler(request, None)
    client.get_object.assert_called_with(
        Bucket="stage", Key=f"prepared/123/{identity['commit']}/x86_64-linux/standard/throughput/{identity['attribute']}.json",
    )
    job = json.loads(client.start_execution.call_args.kwargs["input"])
    assert job["worker_plan"] == plan | {"trusted_hosts": ["worker-a"]}
    assert job["project"] == "trusted" and job["execution_policy"] == "shared-closure"
    assert "github_proof" not in job
    client.put_object.assert_not_called()


@pytest.mark.parametrize(
    "extra", [{"commit": "main"}, {"verification": "../evil.sh"}, {"profile": "standard"},
              {"attribute": ".#br"}, {"execution_policy": "shared-worker"}],
)
def test_invalid_requests_never_start_aws_execution(submit, extra):
    handler, client = submit
    with pytest.raises(ValueError):
        handler(_request(**extra), None)
    client.start_execution.assert_not_called()
