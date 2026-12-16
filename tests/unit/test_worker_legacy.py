import hashlib
import json
import subprocess
from unittest.mock import Mock

import pytest

from nix_aws import worker_legacy
from nix_aws.cli import main
from nix_aws.worker_legacy import verify_v1_limits


def test_build_contained_takes_compiler_cache_policy_from_operator(tmp_path, monkeypatch):
    plan = tmp_path / "plan.json"
    store_path = "/nix/store/" + "0" * 32 + "-target"
    plan.write_text(json.dumps({"store_path": store_path}))
    digest = hashlib.sha256(plan.read_bytes()).hexdigest()
    request = tmp_path / "request.json"
    # A requester-supplied policy path cannot opt in or override the operator's path.
    request.write_text(json.dumps({
        "expression": str(plan), "expression_sha256": digest, "image": str(tmp_path / "image.raw"),
        "image_sha256": "a" * 64, "workspace": str(tmp_path), "guest_memory_mib": 1024,
        "minimum_available_mib": 2048, "device": "253:0", "compiler_cache_policy": "/job/chosen.json",
        "output": {"nar": str(tmp_path / "result"), "max_bytes": 4096, "store_path": store_path},
        "limits": {"cpus": 1, "memory_mib": 2048, "disk_bytes": 8 * 2**30, "io_bytes_per_second": 2**20,
                   "max_tasks": 64, "timeout_seconds": 180, "reserve_disk_bytes": 2**30},
    }))
    run = Mock(return_value={})
    monkeypatch.setattr(worker_legacy, "run_contained_offline", run)
    args = ["worker", "build-contained", "--request", str(request), "--worker-plan", str(plan),
            "--closure-inputs", str(tmp_path / "inputs.export"), "--lease-file", str(tmp_path / "deadline")]
    assert main(args) == 0
    assert run.call_args.kwargs["compiler_cache_policy"] is None
    operator_policy = tmp_path / "operator.json"
    assert main([*args, "--compiler-cache-policy", str(operator_policy)]) == 0
    assert run.call_args.kwargs["compiler_cache_policy"] == operator_policy
    policies = tmp_path / "policies"
    assert main([*args, "--compiler-cache-policy-dir", str(policies)]) == 0
    assert run.call_args.kwargs["compiler_cache_policy"] == policies / f"{digest}.json"
    plan.write_text(json.dumps({"store_path": store_path, "attribute": "different"}))
    assert main([*args, "--compiler-cache-policy-dir", str(policies)]) == 1
    assert run.call_count == 3


def test_memory_guard_distinguishes_qemu_exit_from_unlock(monkeypatch):
    guest = Mock(pid=42)
    guest.poll.return_value = None
    guest.wait.return_value = 0
    status = Mock(return_value={"State": "R (running)"})
    monkeypatch.setattr(worker_legacy, "_process_status", status)
    assert worker_legacy._check_guest_memory(guest, 1024) is None
    guest.wait.assert_called_once_with(timeout=0.25)

    guest.wait.side_effect = subprocess.TimeoutExpired("qemu", 0.25)
    with pytest.raises(ValueError, match="memory became unreadable before exit"):
        worker_legacy._check_guest_memory(guest, 1024)

    status.return_value = {"VmLck": "0 kB", "VmSwap": "0 kB"}
    with pytest.raises(ValueError, match="locked=0 KiB"):
        worker_legacy._check_guest_memory(guest, 1024)


def test_qmp_read_resumes_after_timeout_and_checks_startup_guard(monkeypatch, tmp_path):
    control = Mock()
    control.__enter__ = Mock(return_value=control)
    control.__exit__ = Mock(return_value=False)
    control.recv.side_effect = [
        TimeoutError, b'{"QM', b'P":{}}\r\n',
        b'{"event":"RESET"}\r\n{"id":"qmp_capabilities","return":{}}\r\n',
        TimeoutError, b'{"id":"cont","return":{}}\r\n',
    ]
    monkeypatch.setattr(worker_legacy.socket, "socket", Mock(return_value=control))
    guard = Mock()

    worker_legacy._resume_guest(tmp_path / "control.sock", guard)

    assert [json.loads(call.args[0])["execute"] for call in control.sendall.call_args_list] == [
        "qmp_capabilities", "cont",
    ]
    assert [call.args[0] for call in guard.call_args_list].count("greeting") >= 3
    assert [call.args[0] for call in guard.call_args_list].count("cont") >= 3


def test_legacy_readback_checks_membership_and_exact_backing_device(tmp_path):
    proc = tmp_path / "proc"
    (proc / "self").mkdir(parents=True)
    mountlines, memberships = [], []
    files = {
        "cpu": {"cpu.cfs_quota_us": "100000", "cpu.cfs_period_us": "100000"},
        "memory": {"memory.limit_in_bytes": str(1024 * 2**20)},
        "pids": {"pids.max": "64"},
        "blkio": {
            "blkio.throttle.read_bps_device": "253:0 8388608",
            "blkio.throttle.write_bps_device": "253:0 8388608",
        },
    }
    for i, (controller, content) in enumerate(files.items(), start=1):
        mount = tmp_path / controller
        mount.mkdir()
        mountlines.append(f"{i} 0 0:{i} /docker/task {mount} ro - cgroup cgroup rw,{controller}")
        memberships.append(f"{i}:{controller}:/docker/task")
        for file, value in (content | {"cgroup.procs": "42\n"}).items():
            (mount / file).write_text(value)
    (proc / "self/cgroup").write_text("\n".join(memberships))
    (proc / "self/mountinfo").write_text("\n".join(mountlines))
    options = {"cpus": 1, "memory_bytes": 1024 * 2**20, "tasks": 64,
               "io_bps": 8388608, "proc": proc, "pid": 42}
    report = verify_v1_limits(device="253:0", **options)
    assert report["io_bps"] == {"read": 8388608, "write": 8388608}
    assert report["memory_lock"] == "unverified"
    with pytest.raises(ValueError, match="bandwidth"):
        verify_v1_limits(device="253:1", **options)
    (tmp_path / "cpu/cpu.cfs_quota_us").write_text("-1")
    with pytest.raises(ValueError, match="quota"):
        verify_v1_limits(device="253:0", **options)
    (tmp_path / "pids/cgroup.procs").write_text("7\n")
    with pytest.raises(ValueError, match="pids cgroup"):
        verify_v1_limits(device="253:0", **options)
