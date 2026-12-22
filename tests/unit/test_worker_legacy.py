import hashlib
import json
import os
import struct
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from nix_aws import worker_legacy
from nix_aws.cli import main
from nix_aws.worker_legacy import verify_v1_limits
from nix_aws.worker_vm import OfflineBuild, VmLimits


def test_adaptive_exchange_grows_only_when_guest_requests_and_host_has_reserve(tmp_path, monkeypatch):
    build = OfflineBuild(tmp_path / "plan", "digest", tmp_path / "export", 8 * 2**30, "/nix/store/output")
    disk = tmp_path / "result.raw"
    requested = 6 * 2**30 + 123
    with disk.open("wb") as stream:
        stream.write(struct.pack(">8sQ", b"NIXGROW1", requested))
        stream.truncate(64 * 2**20)
    limits = VmLimits(1, 512, 32 * 2**30, 2**20, 32, 60, 2**30)
    connection = MagicMock()
    request = Mock()
    connection.return_value.__enter__.return_value = (request, None, None)
    monkeypatch.setattr(worker_legacy, "_qmp", connection)
    free = Mock(return_value=SimpleNamespace(free=8 * 2**30))
    monkeypatch.setattr(worker_legacy.shutil, "disk_usage", free)
    with pytest.raises(ValueError, match="Host disk reserve"):
        worker_legacy._grow_result_exchange(build, tmp_path, tmp_path / "qmp", limits, Mock())
    connection.assert_not_called()
    free.return_value.free = 16 * 2**30
    worker_legacy._grow_result_exchange(build, tmp_path, tmp_path / "qmp", limits, Mock())
    request.assert_called_once_with("block_resize", {"device": "nix-result", "size": 6 * 2**30 + 2**20})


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


@pytest.mark.parametrize(("events", "exit_code", "confirmed"), [
    ([{"event": "SHUTDOWN", "data": {"guest": True, "reason": "guest-shutdown"}}], 0, True),
    ([{"event": "SHUTDOWN", "data": {"guest": True, "reason": "guest-shutdown"}}], 1, False),
    ([{"event": "SHUTDOWN", "data": {"guest": False, "reason": "host-signal"}}], 0, False),
    ([{"event": "SHUTDOWN", "data": {"guest": True, "reason": "guest-reset"}}], 0, False),
    ([{"event": "POWERDOWN"}], 0, False),
    ([], 0, False),
])
def test_qmp_powerdown_requires_guest_shutdown_event_and_normal_exit(
    monkeypatch, tmp_path, events, exit_code, confirmed,
):
    control = MagicMock()
    control.__enter__.return_value = control
    replies = [{"QMP": {}}, {"id": "qmp_capabilities", "return": {}},
               {"id": "system_powerdown", "return": {}}, *events]
    control.recv.side_effect = [(json.dumps(reply) + "\r\n").encode() for reply in replies] + [b""]
    monkeypatch.setattr(worker_legacy.socket, "socket", Mock(return_value=control))
    guest = Mock(returncode=exit_code)
    guest.poll.return_value = exit_code

    assert worker_legacy._poweroff_guest(tmp_path / "control.sock", guest, Mock()) is confirmed
    assert [json.loads(call.args[0])["execute"] for call in control.sendall.call_args_list] == [
        "qmp_capabilities", "system_powerdown",
    ]


def test_qmp_unresponsive_monitor_obeys_grace_period(monkeypatch, tmp_path):
    control = MagicMock()
    control.__enter__.return_value = control
    control.recv.side_effect = TimeoutError
    monkeypatch.setattr(worker_legacy.socket, "socket", Mock(return_value=control))
    clock = Mock(side_effect=[0, 0, 1, worker_legacy.SHUTDOWN_GRACE_SECONDS])
    monkeypatch.setattr(worker_legacy, "time", SimpleNamespace(monotonic=clock))

    assert not worker_legacy._poweroff_guest(tmp_path / "control.sock", Mock(), Mock())
    assert control.recv.call_count == 1


def test_drain_reason_only_accepts_bounded_operator_file(tmp_path):
    path = tmp_path / "drain-reason"
    assert worker_legacy._read_drain_reason(path) is None
    path.write_text("  cancelled\n")
    path.chmod(0o600)
    assert worker_legacy._read_drain_reason(path) == "cancelled"
    path.chmod(0o622)
    assert worker_legacy._read_drain_reason(path) is None
    path.chmod(0o600)
    path.write_text("lease_lost" + " " * 56)
    assert worker_legacy._read_drain_reason(path) is None
    path.write_text("startup_failed")
    assert worker_legacy._read_drain_reason(path) is None
    path.unlink()
    target = tmp_path / "other"
    target.write_text("cancelled")
    path.symlink_to(target)
    assert worker_legacy._read_drain_reason(path) is None
    path.unlink()
    os.mkfifo(path)
    assert worker_legacy._read_drain_reason(path) is None


@pytest.mark.parametrize(("state", "features", "unmounted"), [
    (1, 0, True), (1, 4, False), (3, 0, False), (0, 0, False),
])
def test_cache_requires_clean_ext4_without_journal_recovery(tmp_path, state, features, unmounted):
    disk = tmp_path / "cache.raw"
    data = bytearray(2048)
    struct.pack_into("<HH", data, 1024 + 56, 0xEF53, state)
    struct.pack_into("<I", data, 1024 + 96, features)
    disk.write_bytes(data)
    with disk.open("rb") as source:
        assert worker_legacy._cache_unmounted(source.fileno()) is unmounted


@pytest.fixture
def contained_run(monkeypatch, tmp_path):
    image = tmp_path / "image.raw"
    image.write_bytes(b"fixture")
    expression = tmp_path / "default.nix"
    expression.write_text("fixture")
    output = tmp_path / "output.nar"
    lease = tmp_path / "lease-deadline"
    lease.write_text("180")
    outcome = tmp_path / "outcome.json"
    build = OfflineBuild(
        expression, hashlib.sha256(expression.read_bytes()).hexdigest(), output, 4096,
        "/nix/store/" + "0" * 32 + "-fixture",
    )
    limits = VmLimits(1, 1024, 512 * 2**20, 2**20, 64, 120, 2**20)
    dev = tmp_path.stat().st_dev
    device = f"{os.major(dev)}:{os.minor(dev)}"
    guest = MagicMock(pid=42, returncode=None)
    guest.poll.side_effect = lambda: guest.returncode
    guest.kill.side_effect = lambda: setattr(guest, "returncode", -9)
    clock = SimpleNamespace(now=0)

    def sleep(seconds):
        clock.now += seconds

    monkeypatch.setattr(worker_legacy, "time", SimpleNamespace(monotonic=lambda: clock.now, sleep=sleep))
    health = SimpleNamespace(under_pressure=False, services_healthy=True, memory_critical=False)
    monkeypatch.setattr(worker_legacy, "ProcHostHealth", Mock(return_value=lambda: health))
    monkeypatch.setattr(worker_legacy, "_process_status", Mock(return_value={"CapEff": "0", "NoNewPrivs": "1"}))
    monkeypatch.setattr(worker_legacy, "verify_v1_limits", Mock(return_value={"memory_bytes": 1024 * 2**20}))
    monkeypatch.setattr(worker_legacy, "_guest_memory", Mock(return_value=(256 * 1024, 0)))
    list_dir = Path.iterdir
    monkeypatch.setattr(Path, "iterdir", lambda self: iter([self / "lo"]) if self == Path("/sys/class/net")
                        else list_dir(self))
    statvfs = os.statvfs
    monkeypatch.setattr(os, "statvfs", lambda path: SimpleNamespace(f_flag=os.ST_RDONLY)
                        if path == image else statvfs(path))
    monkeypatch.setattr(worker_legacy.resource, "setrlimit", Mock())
    monkeypatch.setattr(subprocess, "run", Mock())

    def popen(command, **_kwargs):
        socket_arg = command[command.index("-qmp") + 1]
        Path(socket_arg.removeprefix("unix:").split(",")[0]).touch()
        return guest

    monkeypatch.setattr(subprocess, "Popen", popen)
    resume = Mock()
    poweroff = Mock()
    monkeypatch.setattr(worker_legacy, "_resume_guest", resume)
    monkeypatch.setattr(worker_legacy, "_poweroff_guest", poweroff)

    def run():
        return worker_legacy.run_contained_offline(
            image, hashlib.sha256(image.read_bytes()).hexdigest(), tmp_path, limits, device,
            256, 128, build, lease_file=lease, outcome_file=outcome,
        )

    return SimpleNamespace(
        run=run, outcome=outcome, output=output, lease=lease, guest=guest, clock=clock,
        health=health, resume=resume, poweroff=poweroff,
    )


@pytest.mark.parametrize(("reason", "clean"), [
    ("cancelled", True), ("progress_unverified", False), ("build_deadline", True), ("lease_lost", True),
])
def test_contained_stop_preserves_reason_and_kills_if_unconfirmed(contained_run, reason, clean):
    job = contained_run

    def trigger(*_):
        if reason == "build_deadline":
            job.clock.now = 121
        elif reason == "lease_lost":
            job.lease.write_text("0")
        else:
            drain = job.lease.with_name("drain-reason")
            drain.write_text(reason + "\n")
            drain.chmod(0o600)

    def poweroff(_, guest, _check_health):
        if clean:
            guest.returncode = 0
        return clean

    job.resume.side_effect = trigger
    job.poweroff.side_effect = poweroff
    # Confirm that atomic publication replaces, rather than follows, a link.
    job.output.write_text("prior result")
    job.outcome.symlink_to(job.output)
    with pytest.raises(ValueError):
        job.run()

    job.poweroff.assert_called_once()
    assert job.guest.kill.call_count == int(not clean)
    assert json.loads(job.outcome.read_text()) == {
        "reason": reason, "phase": "build", "cache_shutdown": "clean" if clean else "unconfirmed",
    }
    assert job.output.read_text() == "prior result"
    assert not job.outcome.is_symlink()


@pytest.mark.parametrize("during_grace", [False, True])
def test_host_health_preempts_grace(contained_run, during_grace):
    job = contained_run

    def trigger(*_):
        drain = job.lease.with_name("drain-reason")
        drain.write_text("cancelled")
        drain.chmod(0o600)
        if not during_grace:
            job.health.memory_critical = True

    def poweroff(_, _guest, check_health):
        job.health.memory_critical = True
        check_health()

    job.resume.side_effect = trigger
    job.poweroff.side_effect = poweroff
    with pytest.raises(ValueError, match="host reserve"):
        job.run()
    assert job.poweroff.call_count == int(during_grace)
    job.guest.kill.assert_called_once()
    assert json.loads(job.outcome.read_text()) == {
        "reason": "host_pressure", "phase": "build", "cache_shutdown": "unconfirmed",
    }


@pytest.mark.parametrize(("terminal", "reason", "phase"), [
    ("startup", "startup_failed", "startup"), ("build", "build_failed", "build"),
    ("export", "export_failed", "export"), ("success", "success", "export"),
])
def test_contained_natural_export_and_failure_phases(contained_run, terminal, reason, phase):
    job = contained_run
    result = b"fixture NAR"

    def resume(path, _):
        if terminal == "startup":
            raise ValueError("Monitor startup failed")
        job.guest.returncode = 1 if terminal == "build" else 0
        if terminal == "success":
            path.with_name("result.raw").write_bytes(struct.pack(">8sQ", b"NIXNAR01", len(result)) + result)

    job.resume.side_effect = resume
    if terminal == "success":
        assert job.run()["memory_lock"] == "verified_before_boot"
        assert job.output.read_bytes() == result
    else:
        with pytest.raises(ValueError):
            job.run()
        assert not job.output.exists()
    job.poweroff.assert_not_called()
    assert json.loads(job.outcome.read_text()) == {
        "reason": reason, "phase": phase, "cache_shutdown": "unconfirmed",
    }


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
