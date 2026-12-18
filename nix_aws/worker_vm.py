"""Local prototype for running an isolated build VM in a transient user unit."""

import errno
import hashlib
import json
import math
import os
import re
import shutil
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path


class ResultCapacityExceeded(ValueError):
    def __init__(self, required_bytes: int, available_bytes: int):
        super().__init__(f"Guest closure requires at least {required_bytes} bytes including the exchange header; "
                         f"result disk provides {available_bytes} bytes")
        self.required_bytes = required_bytes
        self.available_bytes = available_bytes


@dataclass(frozen=True)
class VmLimits:
    cpus: int
    memory_mib: int
    disk_bytes: int
    io_bytes_per_second: int
    max_tasks: int
    timeout_seconds: int
    reserve_disk_bytes: int

    def __post_init__(self):
        if min(self.cpus, self.memory_mib, self.disk_bytes, self.io_bytes_per_second,
               self.max_tasks, self.timeout_seconds, self.reserve_disk_bytes) <= 0:
            raise ValueError("VM limits and disk reserve must be positive")

    def properties(self, disk: Path) -> list[str]:
        return [
            f"CPUQuota={self.cpus * 100}%", f"MemoryMax={self.memory_mib}M",
            "MemorySwapMax=0", f"TasksMax={self.max_tasks}",
            f"IOReadBandwidthMax={disk} {self.io_bytes_per_second}",
            f"IOWriteBandwidthMax={disk} {self.io_bytes_per_second}",
            "RestrictAddressFamilies=AF_UNIX AF_NETLINK", "NoNewPrivileges=yes",
            "KillMode=control-group", "LimitCORE=0",
            "TimeoutStopSec=5s", f"RuntimeMaxSec={self.timeout_seconds}s",
        ]


@dataclass(frozen=True)
class OfflineBuild:
    """Pinned request and bounded result exchange for the offline executor."""

    expression: Path
    digest: str
    result: Path
    result_limit: int
    expected_output: str
    inputs: Path | None = None
    public_git: bool = False
    cache_policy: dict | None = None

    @property
    def is_closure(self) -> bool:
        return self.inputs is not None or self.public_git

    def prepare(self, directory: Path, disk: Path, limits: VmLimits, *, adaptive_exchange=False) -> list[str]:
        if not re.fullmatch(r"/nix/store/[0123456789abcdfghijklmnpqrsvwxyz]{32}-[A-Za-z0-9+._?=-]{1,211}",
                            self.expected_output):
            raise ValueError("Offline build requires an independently resolved store path")
        if self.result_limit < 4096 or self.result_limit % 512:
            raise ValueError("Result disk must be at least 4096 bytes and sector-aligned")
        request = directory / "request.nix"
        # A separate, small cap applies before reading the source into memory.
        request_fd = os.open(self.expression, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(request_fd, "rb") as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                raise ValueError("The offline build request must be a regular file")
            data = source.read(2**20 + 1)
        if not data or len(data) > 2**20 or hashlib.sha256(data).hexdigest() != self.digest:
            raise ValueError("Offline build request violates its size or digest")
        input_bytes = 0
        if self.public_git:
            from .worker_bundle import GIT_PROTOCOL, PUBLIC_RESULT_LIMIT, validate_git_plan

            plan = json.loads(data)
            validate_git_plan(plan)
            if self.inputs is not None or plan["store_path"] != self.expected_output:
                raise ValueError("Public Git build does not match the approved output")
            if self.result_limit > PUBLIC_RESULT_LIMIT:
                raise ValueError("Public Git result disk exceeds its maximum")
        elif self.inputs is not None:
            from .worker_bundle import prepare_input_disk, validate_plan

            plan = json.loads(data)
            validate_plan(plan)
            if plan["store_path"] != self.expected_output or plan["system"] != "x86_64-linux":
                raise ValueError("Input plan does not match the approved output or guest architecture")
            input_bytes = math.ceil(plan["input_bytes"] / 512) * 512
        # The exported result coexists with the virtual exchange disks during collection.
        if disk.stat().st_size + input_bytes + 2 * self.result_limit + 2**20 > limits.disk_bytes:
            raise ValueError("VM and exchange disks exceed the workspace limit")
        if shutil.disk_usage(directory).free < input_bytes + 2 * self.result_limit + 2**20 + limits.reserve_disk_bytes:
            raise ValueError("Insufficient space for result exchange and service reserve")
        request.write_bytes(data)
        expected = directory / "expected"
        expected.write_text(self.expected_output)
        exchange = directory / "result.raw"
        with exchange.open("xb") as out:
            if self.public_git:
                out.truncate(min(self.result_limit, 64 * 2**20) if adaptive_exchange else self.result_limit)
            else:
                os.posix_fallocate(out.fileno(), 0, self.result_limit)
        request_name = str(request).replace(",", ",,")
        expected_name = str(expected).replace(",", ",,")
        exchange_name = str(exchange).replace(",", ",,")
        devices = [
            "-fw_cfg", f"name=opt/nix-aws/request,file={request_name}",
            "-fw_cfg", f"name=opt/nix-aws/expected,file={expected_name}",
            "-drive", f"file={exchange_name},if=virtio,format=raw,cache=none,aio=native"
                      + (",id=nix-result" if adaptive_exchange else ""),
        ]
        if adaptive_exchange:
            devices += ["-fw_cfg", f"name=opt/nix-aws/adaptive-exchange,string={self.result_limit}"]
        if self.inputs is not None:
            input_disk = directory / "inputs.raw"
            prepare_input_disk(plan, self.inputs, input_disk)
            input_name = str(input_disk).replace(",", ",,")
            devices += ["-fw_cfg", "name=opt/nix-aws/closure,string=offline-closure-v1", "-drive",
                        f"file={input_name},if=virtio,format=raw,readonly=on,cache=none,aio=native"]
        if self.public_git:
            devices += ["-fw_cfg", f"name=opt/nix-aws/closure,string={GIT_PROTOCOL}"]
            if self.cache_policy is not None:
                policy = self.cache_policy
                if (set(policy) != {"substituters", "trusted_public_keys"}
                        or not isinstance(policy["substituters"], list) or not policy["substituters"]
                        or not isinstance(policy["trusted_public_keys"], list) or not policy["trusted_public_keys"]
                        or len(policy["substituters"]) > 16 or len(policy["trusted_public_keys"]) > 32
                        or any(not isinstance(url, str) or not re.fullmatch(r"https://[A-Za-z0-9.-]+", url)
                               for url in policy["substituters"])
                        or any(not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+:[A-Za-z0-9+/=]+", key)
                               for key in policy["trusted_public_keys"])):
                    raise ValueError("Invalid trusted cache policy")
                policy_file = directory / "cache-policy.json"
                policy_file.write_text(json.dumps(policy))
                policy_path = str(policy_file).replace(",", ",,")
                devices += ["-fw_cfg", f"name=opt/nix-aws/cache-policy,file={policy_path}"]
        return devices

    def result_header(self, directory: Path) -> tuple[bytes, int]:
        try:
            with (directory / "result.raw").open("rb") as source:
                header = source.read(16)
        except FileNotFoundError:
            return b"", 0
        return struct.unpack(">8sQ", header) if len(header) == 16 else (b"", 0)

    def check_result_capacity(self, directory: Path) -> None:
        magic, length = self.result_header(directory)
        if self.is_closure and magic == b"NIXBIG01" and length > self.result_limit:
            raise ResultCapacityExceeded(length, self.result_limit)

    def result_committed(self, directory: Path) -> bool:
        magic, length = self.result_header(directory)
        expected_magic = b"NIXCLS01" if self.is_closure else b"NIXNAR01"
        return magic == expected_magic and 0 < length <= self.result_limit - 16

    def collect(self, directory: Path, reserve_disk_bytes: int) -> None:
        self.check_result_capacity(directory)
        with (directory / "result.raw").open("rb") as source:
            header = source.read(16)
            if len(header) != 16:
                raise ValueError("Guest result header is missing")
            magic, length = struct.unpack(">8sQ", header)
            expected_magic = b"NIXCLS01" if self.is_closure else b"NIXNAR01"
            if magic != expected_magic or not 0 < length <= self.result_limit - 16:
                raise ValueError("Guest did not return a bounded result for this protocol")
            if shutil.disk_usage(self.result.parent).free < length + reserve_disk_bytes:
                raise ValueError("Insufficient space to collect NAR while keeping the disk reserve")
            # Keep the caller's existing result untouched and publish atomically.
            with tempfile.NamedTemporaryFile(dir=self.result.parent) as output:
                remaining = length
                while remaining:
                    chunk = source.read(min(remaining, 1024**2))
                    if not chunk:
                        raise ValueError("Guest NAR is truncated")
                    output.write(chunk)
                    remaining -= len(chunk)
                output.flush()
                os.link(output.name, self.result)


@dataclass(frozen=True)
class ProtectionSample:
    under_pressure: bool
    services_healthy: bool
    memory_critical: bool = False


@dataclass
class Protection:
    pressured: int = 0
    healthy: int = 0
    throttled: bool = False
    accepting: bool = True

    def observe(self, sample: ProtectionSample, *, lease_valid: bool) -> str:
        if not lease_valid or not sample.services_healthy or sample.memory_critical:
            self.accepting = False
            return "stop"
        if sample.under_pressure:
            self.healthy = 0
            self.pressured += 1
            self.accepting = False
            if self.pressured >= 2 and not self.throttled:
                self.throttled = True
                return "throttle"
            return "wait"
        self.pressured = 0
        self.healthy += 1
        if not self.accepting and self.healthy >= 3:
            self.accepting = True
            if self.throttled:
                self.throttled = False
                return "restore"
        return "wait"


def _checked_disk(source: Path, expected_digest: str, destination: Path, limits: VmLimits) -> None:
    # Measure and copy from a single open file. Bound the copy even if it grows.
    with source.open("rb") as src:
        size = os.fstat(src.fileno()).st_size
        if not 0 < size <= limits.disk_bytes:
            raise ValueError("Raw VM image exceeds the workspace limit or is empty")
        if shutil.disk_usage(destination.parent).free < size + limits.reserve_disk_bytes:
            raise ValueError("Insufficient space for VM disk and service reserve")
        digest = hashlib.sha256()
        remaining = size
        with destination.open("xb") as dst:
            while remaining and (chunk := src.read(min(remaining, 1024 * 1024))):
                dst.write(chunk)
                digest.update(chunk)
                remaining -= len(chunk)
            if remaining or src.read(1) or digest.hexdigest() != expected_digest:
                raise ValueError("VM image does not match the pinned digest")


def _launch_fenced() -> None:
    """Run inside the transient unit and verify effective limits before starting QEMU."""
    cpu, ram, tasks, bandwidth = map(int, sys.argv[2:6])
    device, deadline_file, *command = sys.argv[6:]
    try:
        membership = next(line[3:] for line in Path("/proc/self/cgroup").read_text().splitlines()
                          if line.startswith("0::"))
        group = Path("/sys/fs/cgroup") / membership.lstrip("/")
        quota, period = map(int, (group / "cpu.max").read_text().split())
        read_write = {f"rbps={bandwidth}", f"wbps={bandwidth}"}
        if (quota > period * cpu or int((group / "memory.max").read_text()) > ram
                or int((group / "memory.swap.max").read_text()) != 0
                or int((group / "pids.max").read_text()) > tasks
                or not any(fields[0] == device and read_write <= set(fields[1:])
                           for line in (group / "io.max").read_text().splitlines()
                           if (fields := line.split()))):
            raise ValueError("effective cgroup limits do not match the VM profile")
        for family, kind in ((socket.AF_INET, socket.SOCK_STREAM),
                             (socket.AF_INET6, socket.SOCK_STREAM),
                             (socket.AF_PACKET, socket.SOCK_DGRAM)):
            try:
                with socket.socket(family, kind):
                    raise ValueError("network socket restriction is ineffective")
            except OSError as exc:
                if exc.errno not in {errno.EAFNOSUPPORT, errno.EPERM, errno.EACCES}:
                    raise
    except (OSError, ValueError, StopIteration) as exc:
        print(f"VM start denied: {exc}", file=sys.stderr)
        sys.exit(78)
    if deadline_file != "-":
        expiry = Path(deadline_file)
        if expiry.name != "lease-deadline" or not expiry.parent.name.startswith("nix-build-vm-"):
            sys.exit(78)
        code = _watch_lease(expiry, command)
        # Exit code 2 is also a possible QEMU error. Only claim this workspace
        # from the controller once the local lease has actually expired.
        if code == 2 and _read_deadline(expiry) <= time.monotonic():
            shutil.rmtree(expiry.parent)
        sys.exit(code)
    os.execvp(command[0], command)


def _read_deadline(file: Path) -> float:
    try:
        deadline = float(file.read_text())
        if math.isfinite(deadline):
            return deadline
    except (OSError, ValueError):
        pass
    return 0


def _watch_lease(file: Path, command: list[str]) -> int:
    """Remain in the service cgroup and stop the guest if the lease expires."""
    if _read_deadline(file) <= time.monotonic():
        return 2
    with subprocess.Popen(command) as process:
        while (remaining := _read_deadline(file) - time.monotonic()) > 0:
            try:
                code = process.wait(timeout=min(remaining, 0.25))
                # Forward a useful exit status if the guest was killed by a signal.
                return code if code >= 0 else 128 - code
            except subprocess.TimeoutExpired:
                pass
        process.kill()
        return 2


def _write_deadline(file: Path, deadline: float) -> None:
    pending = file.with_suffix(".pending")
    pending.write_text(str(deadline))
    pending.replace(file)


def run_local_vm(
    source: Path, expected_digest: str, workspace: Path, limits: VmLimits,
    sample: Callable[[], ProtectionSample], lease_valid: Callable[[], bool],
    *, use_kvm: bool = True, poll_seconds: float = 1.0, serial_log: Path | None = None,
    lease_deadline: Callable[[], float] | None = None, build: OfflineBuild | None = None,
) -> int:
    """Run a pinned raw x86_64 image offline. This is a local C1 test entry point."""
    protection = Protection()
    if protection.observe(sample(), lease_valid=lease_valid()) != "wait" or not protection.accepting:
        raise ValueError("Host protection checks denied VM start")
    unit = f"nix-build-vm-{uuid.uuid4().hex}.service"
    temp = Path(tempfile.mkdtemp(prefix="nix-build-vm-", dir=workspace))
    owns_unit = False
    try:
        disk = temp / "disk.raw"
        _checked_disk(source, expected_digest, disk, limits)
        exchange = build.prepare(temp, disk, limits) if build is not None else []
        if protection.observe(sample(), lease_valid=lease_valid()) != "wait" or not protection.accepting:
            raise ValueError("Host protection checks denied VM start after staging")
        guest_mib = limits.memory_mib - 128
        if guest_mib < 16:
            raise ValueError("RAM limit must include guest memory and QEMU overhead")
        properties = limits.properties(disk)
        device_id = disk.stat().st_dev
        device = f"{os.major(device_id)}:{os.minor(device_id)}"
        expiry = temp / "lease-deadline"
        if lease_deadline is not None:
            _write_deadline(expiry, lease_deadline())
        drive = str(disk).replace(",", ",,")
        command = ["systemd-run", "--user", "--remain-after-exit", "--quiet",
                   "--property=Type=exec",
                   "--unit", unit, *[f"--property={p}" for p in properties], "--",
                   sys.executable, str(Path(__file__).resolve()), "--launch-fenced",
                   str(limits.cpus), str(limits.memory_mib * 2**20), str(limits.max_tasks),
                   str(limits.io_bytes_per_second),
                   device, str(expiry) if lease_deadline is not None else "-",
                   "qemu-system-x86_64", "-accel", "kvm" if use_kvm else "tcg",
                   "-m", str(guest_mib), "-smp", str(limits.cpus),
                   "-display", "none", "-serial", f"file:{serial_log}" if serial_log else "none",
                   "-monitor", "none",
                   "-nic", "none", "-no-reboot", "-drive",
                   f"file={drive},if=virtio,format=raw,cache=none,aio=native", *exchange]
        failed = False
        try:
            owns_unit = True
            subprocess.run(command, check=True, timeout=15)
            status_timed_out = False
            while True:
                try:
                    status = subprocess.check_output(
                        ["systemctl", "--user", "show", unit,
                         "-p", "SubState", "-p", "ExecMainStatus"], text=True, timeout=5,
                    )
                except subprocess.TimeoutExpired:
                    if status_timed_out:
                        raise
                    # The in-unit watchdog continues to enforce the last deadline.
                    status_timed_out = True
                    continue
                status_timed_out = False
                state = dict(line.split("=", 1) for line in status.splitlines())
                if state["SubState"] != "running":
                    failed = state["SubState"] == "failed"
                    if state["SubState"] == "exited":
                        if build is not None:
                            if not lease_valid():
                                return 2
                            build.collect(temp, limits.reserve_disk_bytes)
                        return 0
                    return int(state["ExecMainStatus"]) or 1
                action = protection.observe(sample(), lease_valid=lease_valid())
                if action == "stop":
                    return 2
                if lease_deadline is not None:
                    _write_deadline(expiry, lease_deadline())
                if action in {"throttle", "restore"}:
                    cpu = limits.cpus * (50 if action == "throttle" else 100)
                    io = (max(1, limits.io_bytes_per_second // 2)
                          if action == "throttle" else limits.io_bytes_per_second)
                    subprocess.run(
                        ["systemctl", "--user", "set-property", "--runtime", unit,
                         f"CPUQuota={cpu}%", f"IOReadBandwidthMax={disk} {io}",
                         f"IOWriteBandwidthMax={disk} {io}"], check=True, timeout=5,
                    )
                time.sleep(poll_seconds)
        finally:
            subprocess.run(["systemctl", "--user", "stop", unit], check=True, timeout=15)
            owns_unit = False
            if failed:
                subprocess.run(["systemctl", "--user", "reset-failed", unit],
                               check=False, capture_output=True, timeout=5)
    finally:
        if not owns_unit:
            try:
                shutil.rmtree(temp)
            except FileNotFoundError:
                # The in-unit watchdog can already have removed it.
                if temp.exists():
                    raise


if __name__ == "__main__" and sys.argv[1:2] == ["--launch-fenced"]:
    _launch_fenced()
