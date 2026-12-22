import hashlib
import os
import struct
import subprocess
import sys
from pathlib import Path
from time import monotonic, sleep
from unittest.mock import Mock

import pytest

from nix_aws.worker_bundle import git_plan_bytes
from nix_aws.worker_vm import (
    OfflineBuild,
    Protection,
    ProtectionSample,
    VmLimits,
    _checked_disk,
    _watch_lease,
    _write_deadline,
    run_local_vm,
)

LIMITS = VmLimits(1, 256, 2**20, 2**20, 16, 20, 2**20)
HEALTHY = ProtectionSample(False, True)


def test_pressure_throttles_and_recovery_requires_three_samples():
    guard = Protection()
    pressure = ProtectionSample(True, True)
    assert guard.observe(pressure, lease_valid=True) == "wait"
    assert not guard.accepting
    assert guard.observe(pressure, lease_valid=True) == "throttle"
    assert [guard.observe(HEALTHY, lease_valid=True) for _ in range(3)] == ["wait", "wait", "restore"]
    assert guard.accepting
    assert guard.observe(ProtectionSample(False, True, True), lease_valid=True) == "stop"
    assert guard.observe(HEALTHY, lease_valid=False) == "stop"


def test_disk_limit_and_digest(tmp_path):
    source = tmp_path / "image"
    source.write_bytes(b"test")
    good = hashlib.sha256(b"test").hexdigest()
    with pytest.raises(ValueError, match="pinned digest"):
        _checked_disk(source, "bad", tmp_path / "wrong", LIMITS)
    _checked_disk(source, good, tmp_path / "good", LIMITS)
    assert (tmp_path / "good").read_bytes() == b"test"
    source.write_bytes(bytes(LIMITS.disk_bytes + 1))
    with pytest.raises(ValueError, match="workspace limit"):
        _checked_disk(source, good, tmp_path / "large", LIMITS)
    assert not (tmp_path / "large").exists()


def test_guest_stops_after_controller_stops_refreshing_deadline(tmp_path):
    deadline = tmp_path / "lease-deadline"
    marker = tmp_path / "booted"
    done = tmp_path / "done"
    _write_deadline(deadline, monotonic() + 0.4)
    command = [sys.executable, "-c", (
        "import pathlib, sys, time; pathlib.Path(sys.argv[1]).touch(); "
        "time.sleep(5); pathlib.Path(sys.argv[2]).touch()"
    ), str(marker), str(done)]
    assert _watch_lease(deadline, command) == 2
    assert marker.is_file() and not done.exists()
    deadline.write_text("nan")
    marker.unlink()
    assert _watch_lease(deadline, command) == 2
    assert not marker.exists()


def test_offline_exchange_checks_digest_bounds_and_preexisting_result(tmp_path):
    source = tmp_path / "request.input"
    source.write_bytes(b"derivation")
    disk = tmp_path / "disk.raw"
    disk.write_bytes(b"boot disk")
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    result = tmp_path / "result.nar"
    store_path = f"/nix/store/{'0' * 32}-result"
    limits = VmLimits(1, 256, 2**21, 2**20, 16, 20, 2**20)
    with pytest.raises(ValueError, match="digest"):
        OfflineBuild(source, "bad", result, 4096, store_path).prepare(tmp_path, disk, limits)
    with pytest.raises(ValueError, match="resolved store path"):
        OfflineBuild(source, digest, result, 4096, "/tmp/result").prepare(tmp_path, disk, limits)
    build = OfflineBuild(source, digest, result, 4096, store_path)
    build.prepare(tmp_path, disk, limits)
    raw = tmp_path / "result.raw"
    assert raw.stat().st_size == 4096
    with pytest.raises(ValueError, match="bounded"):
        build.collect(tmp_path, limits.reserve_disk_bytes)
    with raw.open("r+b") as output:
        output.write(struct.pack(">8sQ", b"NIXNAR01", 3) + b"nar")
    with pytest.raises(ValueError, match="disk reserve"):
        build.collect(tmp_path, 2**60)
    build.collect(tmp_path, limits.reserve_disk_bytes)
    assert result.read_bytes() == b"nar"
    with pytest.raises(FileExistsError):
        build.collect(tmp_path, limits.reserve_disk_bytes)


def test_public_git_exchange_allocates_storage_as_the_guest_writes(tmp_path):
    source = tmp_path / "plan.json"
    disk = tmp_path / "disk.raw"
    disk.write_bytes(b"boot disk")
    root = f"/nix/store/{'0' * 32}-result"
    data = git_plan_bytes({
        "protocol": "public-git-v1", "repository": "example/project", "commit": "a" * 40,
        "attribute": "packages.x86_64-linux.fixture", "system": "x86_64-linux",
        "source_nar_hash": "sha256-" + "a" * 43 + "=",
        "drv_path": f"/nix/store/{'1' * 32}-fixture.drv", "store_path": root,
    })
    source.write_bytes(data)
    size = 8 * 2**20
    limits = VmLimits(1, 512, 32 * 2**20, 2**20, 16, 20, 2**20)
    build = OfflineBuild(source, hashlib.sha256(data).hexdigest(), tmp_path / "result.export",
                         size, root, public_git=True)
    build.prepare(tmp_path, disk, limits)
    exchange = tmp_path / "result.raw"
    assert exchange.stat().st_size == size
    assert exchange.stat().st_blocks * 512 < size
    with exchange.open("r+b") as output:
        output.write(struct.pack(">8sQ", b"NIXCLS01", 3) + b"nar")
    build.collect(tmp_path, limits.reserve_disk_bytes)
    assert build.result.read_bytes() == b"nar"


def test_vm_controller_throttles_and_cleans_up_its_unit_on_lease_loss(tmp_path, monkeypatch):
    image = tmp_path / "guest.raw"
    image.write_bytes(b"fixture")
    runner = Mock()
    monkeypatch.setattr("nix_aws.worker_vm.subprocess.run", runner)
    monkeypatch.setattr("nix_aws.worker_vm.subprocess.check_output",
                        Mock(return_value="SubState=running\nExecMainStatus=0\n"))
    monkeypatch.setattr("nix_aws.worker_vm.time.sleep", Mock())
    samples = iter([HEALTHY, HEALTHY, ProtectionSample(True, True), ProtectionSample(True, True), HEALTHY])
    lease = iter([True, True, True, True, False])
    result = run_local_vm(image, hashlib.sha256(b"fixture").hexdigest(), tmp_path, LIMITS,
                          lambda: next(samples), lambda: next(lease))
    assert result == 2
    start, throttle, stop = [call.args[0] for call in runner.call_args_list]
    target = start[start.index("--unit") + 1]
    assert "-nic" in start and start[start.index("-nic") + 1] == "none"
    assert throttle[4] == target and "CPUQuota=50%" in throttle
    assert stop == ["systemctl", "--user", "stop", target]
    assert not list(tmp_path.glob("nix-build-vm-*"))


@pytest.mark.parametrize("second_timeout", [False, True])
def test_vm_retries_one_status_timeout_and_cleans_up(tmp_path, monkeypatch, second_timeout):
    image = tmp_path / "guest.raw"
    image.write_bytes(b"fixture")
    timeout = subprocess.TimeoutExpired("systemctl", 5)
    second = timeout if second_timeout else "SubState=exited\nExecMainStatus=0\n"
    status = Mock(side_effect=[timeout, second])
    runner = Mock()
    monkeypatch.setattr("nix_aws.worker_vm.subprocess.run", runner)
    monkeypatch.setattr("nix_aws.worker_vm.subprocess.check_output", status)
    args = image, hashlib.sha256(b"fixture").hexdigest(), tmp_path, LIMITS, lambda: HEALTHY, lambda: True
    if second_timeout:
        with pytest.raises(subprocess.TimeoutExpired):
            run_local_vm(*args)
    else:
        assert run_local_vm(*args) == 0
    assert status.call_count == 2
    assert runner.call_args.args[0][:3] == ["systemctl", "--user", "stop"]
    assert not list(tmp_path.glob("nix-build-vm-*"))


@pytest.mark.skipif(os.environ.get("NIX_AWS_LOCAL_VM_TEST") != "1", reason="requires local QEMU and user systemd")
def test_local_vm_enforces_limits_and_stops_when_lease_expires(tmp_path):
    from multiprocessing import Process

    # BIOS boot sector with CLI; JMP $ to generate CPU work until terminated.
    image = b"\xfa\xeb\xfe" + bytes(507) + b"\x55\xaa"
    disk = tmp_path / "guest.raw"
    disk.write_bytes(image)
    measured = []
    start = monotonic()
    user_slice = Path(f"/sys/fs/cgroup/user.slice/user-{os.getuid()}.slice/user@{os.getuid()}.service")
    io_delegated = "io" in (user_slice / "cgroup.controllers").read_text().split()

    def sample():
        names = subprocess.check_output(
            ["systemctl", "--user", "list-units", "nix-build-vm-*.service",
             "--state=running", "--no-legend"], text=True,
        ).splitlines()
        if names and not measured:
            unit = names[0].split()[0]
            group = subprocess.check_output(
                ["systemctl", "--user", "show", unit, "-p", "ControlGroup", "--value"], text=True,
            ).strip()
            measured.append(Path("/sys/fs/cgroup" + group))
            cgroup = measured[0]
            assert (cgroup / "cpu.max").read_text().split() == ["100000", "100000"]
            assert int((cgroup / "memory.max").read_text()) == 256 * 2**20
            assert (cgroup / "memory.swap.max").read_text().strip() == "0"
            assert (cgroup / "pids.max").read_text().strip() == "16"
            assert "rbps=1048576 wbps=1048576" in (cgroup / "io.max").read_text()
        return HEALTHY

    unrelated = Process(target=sleep, args=(25,))
    unrelated.start()
    try:
        result = run_local_vm(disk, hashlib.sha256(image).hexdigest(), tmp_path, LIMITS,
                              sample if io_delegated else lambda: HEALTHY,
                              lambda: monotonic() - start < 3, use_kvm=False, poll_seconds=0.15)
        if io_delegated:
            assert result == 2
            assert measured and not measured[0].exists()
        else:
            assert result == 78  # The guest is denied before QEMU starts.
        assert unrelated.is_alive()
        assert not list(tmp_path.glob("nix-build-vm-*"))
    finally:
        unrelated.terminate()
        unrelated.join(timeout=3)
