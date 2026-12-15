import hashlib
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from nix_aws import worker_bundle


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
