from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from nix_aws.worker_client import CoordinatorRefused, run_contained_lease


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
