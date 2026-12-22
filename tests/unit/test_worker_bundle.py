import hashlib
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from nix_aws import worker_bundle


def test_result_sizing_reports_reference_headroom_and_unknown_metadata(monkeypatch):
    path = "/nix/store/" + "a" * 32 + "-reference"
    runner = Mock(side_effect=[
        SimpleNamespace(returncode=0, stdout=json.dumps({path: {"narSize": 1720195400}})),
        SimpleNamespace(returncode=1),
    ])
    monkeypatch.setattr(worker_bundle.subprocess, "run", runner)
    ref = worker_bundle.size_result(path, "local", reference=True)
    assert ref["source"] == "comparable_closure"
    assert 2 * 2**30 < ref["suggested_result_disk_bytes"] < 4 * 2**30
    assert ref["result_exchange_host_bytes"] == 2 * ref["suggested_result_disk_bytes"]
    largest_with_headroom = 1720195400 + (1720195400 + 3) // 4
    assert ref["publisher_workspace_bytes"] == (
        ref["suggested_result_disk_bytes"] - 16 + largest_with_headroom + largest_with_headroom // 100 + 2**30
    )
    assert worker_bundle.size_result(path, "local")["source"] == "unknown"
    assert all(call.args[0][3] == "path-info" for call in runner.call_args_list)


def test_result_sizing_reports_publisher_scratch_shortfall_even_when_exchange_fits(monkeypatch):
    root = "/nix/store/" + "a" * 32 + "-system"
    dependency = "/nix/store/" + "b" * 32 + "-large-dependency"
    paths = {root: {"narSize": 3 * 2**30}, dependency: {"narSize": 4 * 2**30}}
    monkeypatch.setattr(worker_bundle.subprocess, "run",
                        Mock(return_value=SimpleNamespace(returncode=0, stdout=json.dumps(paths))))

    report = worker_bundle.size_result(root, "local")
    assert report["suggested_result_disk_bytes"] < report["publisher_limit_bytes"]
    assert report["publisher_workspace_bytes"] > report["publisher_workspace_limit_bytes"]
    assert not report["fits_current_publisher"]


def test_reference_workspace_budgets_single_object_growth_separately(monkeypatch):
    root = "/nix/store/" + "a" * 32 + "-system"
    sizes = {root: {"narSize": 2**30}} | {
        f"/nix/store/{'b' * 32}-dep-{index}": {"narSize": 2**30} for index in range(5)
    }
    monkeypatch.setattr(worker_bundle.subprocess, "run",
                        Mock(return_value=SimpleNamespace(returncode=0, stdout=json.dumps(sizes))))

    report = worker_bundle.size_result(root, "local", reference=True)
    largest_with_headroom = 5 * 2**28
    assert report["publisher_workspace_bytes"] == worker_bundle.publisher_workspace_bytes(
        report["suggested_result_disk_bytes"] - 16, largest_with_headroom,
    )
    assert report["fits_current_publisher"]


def test_inspect_offline_reports_both_caps_without_writing_bundle(tmp_path, monkeypatch):
    drv = f"/nix/store/{'a' * 32}-target.drv"
    source = f"/nix/store/{'b' * 32}-source"
    output = drv.removesuffix(".drv")
    monkeypatch.setattr(worker_bundle, "evaluate_offline_target", Mock(return_value={
        "drv_path": drv, "store_path": output,
    }))
    monkeypatch.setattr(worker_bundle, "MAX_INPUT_PATHS", 1)
    monkeypatch.setattr(worker_bundle, "nix_lines", Mock(return_value=[drv, source, output]))
    query = Mock(return_value=SimpleNamespace(stdout=json.dumps({
        drv: {"narSize": 64}, source: {"narSize": worker_bundle.SHARED_INPUT_BYTES},
    })))
    monkeypatch.setattr(worker_bundle.subprocess, "run", query)
    report = worker_bundle.inspect_offline_inputs(tmp_path, "a" * 40, "target", "x86_64-linux")
    assert report["blockers"] == ["input_path_limit", "input_byte_limit"]
    assert report["input_paths"] == 2
    assert report["input_nar_bytes"] == worker_bundle.SHARED_INPUT_BYTES + 64
    assert set(query.call_args.kwargs["input"].splitlines()) == {drv, source}
    assert not list(tmp_path.iterdir())


def test_evaluator_approval_is_written_only_after_verified_inputs(tmp_path, monkeypatch):
    inputs = b"offline bytes"
    plan = {"protocol": "offline-closure-v1", "commit": "a" * 40, "attribute": "packages.x86_64-linux.report",
            "system": "x86_64-linux", "drv_path": f"/nix/store/{'a' * 32}-report.drv",
            "store_path": f"/nix/store/{'a' * 32}-report", "source_nar_hash": "sha256-" + "a" * 43 + "=",
            "input_bytes": len(inputs), "input_sha256": hashlib.sha256(inputs).hexdigest()}
    (tmp_path / "plan.json").write_text(json.dumps(plan))
    (tmp_path / "inputs.export").write_bytes(inputs)
    monkeypatch.setattr(worker_bundle, "nix_lines", Mock(return_value=['{"Account":"123456789012"}']))
    runner = Mock(side_effect=[SimpleNamespace(returncode=1, stderr="exists"),
                                SimpleNamespace(returncode=0, stdout='{"ContentLength":1,"ChecksumSHA256":"different"}')])
    monkeypatch.setattr(worker_bundle.subprocess, "run", runner)
    with pytest.raises(ValueError, match="conflicts"):
        worker_bundle.stage_approved_inputs(tmp_path, "42", "standard", "throughput", "stage", "123456789012", "eu-central-1")
    assert runner.call_count == 2
    assert not any("prepared/" in str(call.args) for call in runner.call_args_list)

    runner.reset_mock(side_effect=True)
    runner.return_value = SimpleNamespace(returncode=0)
    key = worker_bundle.stage_approved_inputs(tmp_path, "42", "standard", "throughput", "stage", "123456789012", "eu-central-1")
    assert key == f"prepared/42/{plan['commit']}/x86_64-linux/standard/throughput/{plan['attribute']}.json"
    put_keys = [args[args.index("--key") + 1] for args, *_ in [c.args for c in runner.call_args_list]]
    assert len(put_keys) == 3 and put_keys[0] == f"closure-inputs/{plan['input_sha256']}.export"
    assert put_keys[1].endswith(".json") and put_keys[2] == key
    assert all("--if-none-match" in call.args[0] and "--expected-bucket-owner" in call.args[0]
               for call in runner.call_args_list)
