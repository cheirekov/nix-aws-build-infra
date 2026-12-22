"""Verify the live container's v1 resource limits before using KVM."""

import hashlib
import json
import os
import re
import resource
import shutil
import socket
import stat
import subprocess
import tempfile
import time
from contextlib import contextmanager, nullcontext
from pathlib import Path

from .compiler_cache import cache_volume_devices, open_cache_volume
from .worker_capabilities import V1_CONTROLLERS, legacy_groups, memberships
from .worker_health import HealthThresholds, ProcHostHealth
from .worker_vm import OfflineBuild, ResultCapacityExceeded, VmLimits, _read_deadline

SHUTDOWN_GRACE_SECONDS = 30
_DRAIN_REASONS = {b"build_deadline", b"progress_unverified", b"cancelled", b"lease_lost"}


class _StopGuest(ValueError):
    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


def _read_drain_reason(path: Path) -> str | None:
    # The control directory is mounted read-only in the builder. Never follow
    # a link or block on a non-file, even if the operator misconfigures it.
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as source:
            info = os.fstat(source.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_mode & 0o022 or info.st_nlink != 1):
                return None
            raw = source.read(65)
    except OSError:
        return None
    reason = raw.strip()
    return reason.decode("ascii") if len(raw) <= 64 and reason in _DRAIN_REASONS else None


def _write_outcome(path: Path, outcome: dict) -> None:
    fd, pending = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as file:
            json.dump(outcome, file)
        os.replace(pending, path)
    finally:
        Path(pending).unlink(missing_ok=True)


def verify_v1_limits(*, cpus: int, memory_bytes: int, tasks: int, device: str, io_bps: int,
                     proc: Path = Path("/proc"), pid: int | None = None) -> dict:
    if min(cpus, memory_bytes, tasks, io_bps) <= 0 or not re.fullmatch(r"[0-9]+:[0-9]+", device):
        raise ValueError("Invalid v1 resource profile")
    member = memberships((proc / "self/cgroup").read_text())
    groups = legacy_groups(member, (proc / "self/mountinfo").read_text())
    if not V1_CONTROLLERS <= groups.keys():
        raise ValueError("v1 executor requires cpu, memory, pids and blkio memberships")
    pid = pid if pid is not None else os.getpid()
    for controller, group in groups.items():
        if str(pid) not in (group / "cgroup.procs").read_text().split():
            raise ValueError(f"Process is not attached to its {controller} cgroup")

    def limit(controller: str, file: str) -> int:
        return int((groups[controller] / file).read_text())

    quota = limit("cpu", "cpu.cfs_quota_us")
    period = limit("cpu", "cpu.cfs_period_us")
    memory = limit("memory", "memory.limit_in_bytes")
    pids = limit("pids", "pids.max")
    if period <= 0 or not 0 < quota <= cpus * period:
        raise ValueError("v1 CPU quota exceeds the profile")
    if not 0 < memory <= memory_bytes or not 0 < pids <= tasks:
        raise ValueError("v1 memory or task limit exceeds the profile")

    bandwidth = {}
    for direction in ("read", "write"):
        raw = (groups["blkio"] / f"blkio.throttle.{direction}_bps_device").read_text()
        entries = [fields[1] for line in raw.splitlines()
                   if len(fields := line.split()) == 2 and fields[0] == device]
        if len(entries) != 1 or not 0 < int(entries[0]) <= io_bps:
            raise ValueError(f"v1 {direction} bandwidth is not limited on {device}")
        bandwidth[direction] = int(entries[0])

    return {
        "cpu_quota_us": quota, "cpu_period_us": period, "memory_bytes": memory,
        "tasks": pids, "device": device, "io_bps": bandwidth,
        # A separate check must demonstrate locked guest memory. A v1 memory
        # limit alone cannot provide this guarantee on a host without memsw.
        "memory_lock": "unverified",
    }


def probe_locked_kvm(memory_mib: int, limit_bytes: int) -> dict:
    if not 16 <= memory_mib <= 512 or (memory_mib + 128) * 2**20 > limit_bytes:
        raise ValueError("The paused KVM probe requires at least 128 MiB of memory headroom")
    command = [
        "qemu-system-x86_64", "-accel", "kvm", "-machine", "microvm",
        "-m", str(memory_mib), "-smp", "1", "-display", "none", "-nic", "none", "-monitor",
        "none", "-serial", "none", "-nodefaults", "-S", "-overcommit", "mem-lock=on-fault",
    ]
    with subprocess.Popen(command, stdout=subprocess.DEVNULL) as guest:
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and guest.poll() is None:
                memory = _guest_memory(guest.pid)
                if memory is not None and memory[0] >= memory_mib * 1024 and memory[1] == 0:
                    return {"memory_lock": "paused_probe", "locked_kib": memory[0], "swap_kib": memory[1]}
                time.sleep(0.1)
            raise ValueError("QEMU did not demonstrate locked RAM inside the configured v1 limits")
        finally:
            if guest.poll() is None:
                guest.kill()


def _process_status(pid: int | str) -> dict[str, str]:
    return dict(line.split(":", 1) for line in Path(f"/proc/{pid}/status").read_text().splitlines())


def _guest_memory(pid: int) -> tuple[int, int] | None:
    try:
        status = _process_status(pid)
    except FileNotFoundError:
        return None
    if "VmLck" not in status or "VmSwap" not in status:
        return None
    return int(status["VmLck"].split()[0]), int(status["VmSwap"].split()[0])


def _check_guest_memory(guest: subprocess.Popen, required_kib: int, result_committed=None) -> int | None:
    memory = _guest_memory(guest.pid)
    if guest.poll() is not None:
        return None
    if memory is None:
        # Linux can remove the QEMU address space just before waitpid sees exit.
        try:
            guest.wait(timeout=2 if result_committed is not None and result_committed() else 0.25)
        except subprocess.TimeoutExpired:
            raise _StopGuest("guest_memory_unverified", "Legacy guest memory became unreadable before exit") from None
        return None
    locked, swapped = memory
    if locked < required_kib or swapped:
        raise _StopGuest("host_pressure", f"Legacy memory guard found locked={locked} KiB and swap={swapped} KiB")
    return locked


@contextmanager
def _qmp(path: Path, check_ready):
    with socket.socket(socket.AF_UNIX) as control:
        control.settimeout(0.5)
        check_ready("connect")
        control.connect(str(path))
        pending = b""

        def receive(phase: str) -> dict:
            nonlocal pending
            while True:
                check_ready(phase)
                line, newline, rest = pending.partition(b"\n")
                if newline:
                    pending = rest
                    reply = json.loads(line)
                    if not isinstance(reply, dict):
                        raise ValueError(f"Invalid QEMU monitor message during {phase}")
                    return reply
                if len(pending) >= 8192:
                    raise ValueError(f"QEMU monitor exceeded the message limit during {phase}")
                try:
                    chunk = control.recv(8192 - len(pending))
                except TimeoutError:
                    continue
                if not chunk:
                    raise ValueError(f"QEMU monitor closed during {phase}")
                pending += chunk

        if "QMP" not in receive("greeting"):
            raise ValueError("Invalid QEMU monitor greeting")

        def send(name: str, arguments=None) -> None:
            check_ready(name)
            command = {"execute": name, "id": name}
            if arguments is not None:
                command["arguments"] = arguments
            control.sendall(json.dumps(command).encode() + b"\n")

        def request(name: str, arguments=None) -> None:
            send(name, arguments)
            for _ in range(10):
                response = receive(name)
                if response.get("id") == name:
                    if "return" not in response:
                        raise ValueError(f"QEMU refused {name}")
                    break
            else:
                raise ValueError(f"QEMU did not acknowledge {name}")

        request("qmp_capabilities")
        yield request, send, receive


def _resume_guest(path: Path, check_ready) -> None:
    with _qmp(path, check_ready) as (request, _, _):
        request("cont")


def _grow_result_exchange(build, directory, qmp, limits, check_ready):
    magic, required = build.result_header(directory)
    if magic != b"NIXGROW1":
        return
    current = (directory / "result.raw").stat().st_size
    if required <= current:
        return
    if required > build.result_limit:
        raise ResultCapacityExceeded(required, build.result_limit)
    # Include framing headroom and the host's eventual collection copy.
    size = min(build.result_limit, ((required + 2**20 - 1) // 2**20) * 2**20)
    if shutil.disk_usage(directory).free < 2 * size + limits.reserve_disk_bytes:
        raise _StopGuest("host_pressure", "Host disk reserve prevents result exchange expansion")
    deadline = time.monotonic() + 10

    def guard(phase):
        check_ready(phase)
        if time.monotonic() >= deadline:
            raise TimeoutError("QEMU result exchange expansion timed out")

    with _qmp(qmp, guard) as (request, _, _):
        request("block_resize", {"device": "nix-result", "size": size})


def _poweroff_guest(path: Path, guest: subprocess.Popen, check_health) -> bool:
    deadline = time.monotonic() + SHUTDOWN_GRACE_SECONDS

    def guard(_phase: str) -> None:
        check_health()
        if time.monotonic() >= deadline:
            raise TimeoutError("Guest shutdown grace period expired")

    try:
        with _qmp(path, guard) as (_, send, receive):
            send("system_powerdown")
            while True:
                reply = receive("system_powerdown")
                if reply.get("id") == "system_powerdown" and "return" not in reply:
                    return False
                if reply.get("event") == "SHUTDOWN":
                    data = reply.get("data")
                    if (not isinstance(data, dict) or data.get("guest") is not True
                            or data.get("reason") != "guest-shutdown"):
                        return False
                    break
            while guest.poll() is None:
                guard("QEMU exit")
                time.sleep(0.25)
            return guest.returncode == 0
    except _StopGuest:
        # Host protection must preempt grace and retain its terminal reason.
        raise
    except (OSError, ValueError):
        return False


def _cache_unmounted(fd: int) -> bool:
    # Open a buffered read handle to the same locked raw ext4 volume. The
    # QEMU descriptors use O_DIRECT, which cannot read an unaligned field.
    try:
        with open(f"/proc/self/fd/{fd}", "rb") as volume:
            volume.seek(1024)
            superblock = volume.read(1024)
    except OSError:
        return False
    # EXT4_VALID_FS, with EXT4_FEATURE_INCOMPAT_RECOVER clear.
    return (len(superblock) == 1024 and superblock[56:58] == b"\x53\xef"
            and int.from_bytes(superblock[58:60], "little") == 1
            and (int.from_bytes(superblock[96:100], "little") & 0x4) == 0)


def run_contained_offline(image: Path, image_digest: str, workspace: Path, limits: VmLimits,
                          device: str, memory_mib: int, minimum_available_mib: int,
                          build: OfflineBuild, *, lease_file: Path | None = None,
                          compiler_cache_policy: Path | None = None, https_proxy: Path | None = None,
                          disk_bytes: int | None = None, console_log: Path | None = None,
                          outcome_file: Path | None = None) -> dict:
    """Run a pinned offline job in a container whose effective v1 limits we verify."""
    outcome = {"reason": "startup_failed", "phase": "startup", "cache_shutdown": "unconfirmed"}
    try:
        return _run_contained(
            image, image_digest, workspace, limits, device, memory_mib, minimum_available_mib, build,
            lease_file=lease_file, compiler_cache_policy=compiler_cache_policy, https_proxy=https_proxy,
            disk_bytes=disk_bytes, console_log=console_log, outcome=outcome,
        )
    except _StopGuest as exc:
        outcome["reason"] = exc.reason
        raise
    except ResultCapacityExceeded as exc:
        outcome.update(reason="result_too_large", phase="export",
                       required_bytes=exc.required_bytes, available_bytes=exc.available_bytes)
        raise
    finally:
        if outcome_file is not None:
            _write_outcome(outcome_file, outcome)


def _run_contained(image, image_digest, workspace, limits, device, memory_mib, minimum_available_mib,
                   build, *, lease_file, compiler_cache_policy, https_proxy, disk_bytes, console_log, outcome):
    status = _process_status("self")
    if (int(status["CapEff"], 16) != 0 or int(status["NoNewPrivs"]) != 1
            or {entry.name for entry in Path("/sys/class/net").iterdir()} != {"lo"}):
        raise ValueError("Legacy executor requires an offline container without capabilities")
    readback = verify_v1_limits(
        cpus=limits.cpus, memory_bytes=limits.memory_mib * 2**20, tasks=limits.max_tasks,
        device=device, io_bps=limits.io_bytes_per_second,
    )
    dev = workspace.stat().st_dev
    if f"{os.major(dev)}:{os.minor(dev)}" != device:
        raise ValueError("Legacy workspace is on a different device from the I/O limit")
    if memory_mib < 128 or (memory_mib + 384) * 2**20 > readback["memory_bytes"]:
        raise ValueError("Legacy VM requires headroom for QEMU and the worker agent")
    reserve = minimum_available_mib * 2**20
    sample = ProcHostHealth(workspace, HealthThresholds(
        reserve_memory_bytes=reserve, critical_memory_bytes=reserve,
        reserve_disk_bytes=limits.reserve_disk_bytes, max_swap_pages_per_second=0,
        max_sample_age_seconds=limits.timeout_seconds,
    ), ())

    pressure_samples = 0

    def check_health():
        nonlocal pressure_samples
        health = sample()
        pressure_samples = pressure_samples + 1 if health.under_pressure else 0
        if not health.services_healthy or health.memory_critical or pressure_samples >= 3:
            raise _StopGuest("host_pressure", "Legacy host reserve or swap activity check prevented execution")

    deadline = time.monotonic() + limits.timeout_seconds
    drain_file = lease_file.with_name("drain-reason") if lease_file is not None else None

    def require_time():
        now = time.monotonic()
        if drain_file is not None and (reason := _read_drain_reason(drain_file)) is not None:
            raise _StopGuest(reason, f"Legacy guest received drain request: {reason}")
        if now >= deadline:
            raise _StopGuest("build_deadline", "Legacy guest exceeded its approved deadline")
        if lease_file is not None and _read_deadline(lease_file) <= now:
            raise _StopGuest("lease_lost", "Legacy guest lost its coordinator lease")

    if build.public_git:
        from .worker_egress import guest_network

        if https_proxy is None or lease_file is None:
            raise ValueError("Public Git jobs require a leased egress proxy")
        network = guest_network(https_proxy)
    elif https_proxy is not None:
        raise ValueError("Offline jobs cannot acquire network access")
    else:
        network = ["-nic", "none"]
    require_time()
    check_health()
    cache = nullcontext(())
    if compiler_cache_policy is not None:
        if not build.is_closure or lease_file is None:
            raise ValueError("Compiler cache requires a pinned closure and coordinator lease")
        cache = open_cache_volume(compiler_cache_policy, workspace, build.digest, image_digest)
    with cache as cache_fds, tempfile.TemporaryDirectory(prefix="guest-", dir=workspace) as directory:
        temp = Path(directory)
        if not os.statvfs(image).f_flag & os.ST_RDONLY:
            raise ValueError("The pinned base image must be mounted read-only")
        digest = hashlib.sha256()
        with image.open("rb") as base:
            while chunk := base.read(8 * 2**20):
                require_time()
                digest.update(chunk)
        if digest.hexdigest() != image_digest:
            raise ValueError("Legacy base image does not match the pinned digest")
        disk = temp / "disk.qcow2"
        adaptive_exchange = build.public_git and os.environ.get("NIX_AWS_ADAPTIVE_EXCHANGE") == "1"
        devices = build.prepare(temp, image, limits, adaptive_exchange=adaptive_exchange)
        input_disk = temp / "inputs.raw"
        input_bytes = input_disk.stat().st_size if build.inputs is not None else 0
        overlay_ceiling = limits.disk_bytes - input_bytes - 2 * build.result_limit - 3 * 2**20
        if disk_bytes is not None and (
            not build.public_git or type(disk_bytes) is not int
            or not image.stat().st_size <= disk_bytes <= overlay_ceiling or disk_bytes % 512
        ):
            raise ValueError("Guest disk size is outside the approved workspace")
        subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", "-F", "raw",
                        "-b", str(image), str(disk), *([str(disk_bytes)] if disk_bytes is not None else [])],
                       check=True, timeout=10)
        check_health()
        qmp = temp / "control.sock"
        console = console_log or temp / "console.log"
        if console_log is not None:
            if not build.public_git or not console_log.is_absolute() or not console_log.parent.is_dir():
                raise ValueError("Public Git console needs an absolute job log path")
            with console_log.open("xb"):
                pass
        console_limit = (64 if console_log is not None else 1) * 2**20
        drive = str(disk).replace(",", ",,")
        command = [
            "qemu-system-x86_64", "-accel", "kvm", "-m", str(memory_mib), "-smp", str(limits.cpus),
            "-display", "none", "-serial", f"file:{console}", "-monitor", "none", *network,
            "-no-reboot", "-S", "-overcommit", "mem-lock=on",
            "-qmp", f"unix:{qmp},server=on,wait=off",
            "-drive", f"file={drive},if=virtio,format=qcow2,cache=none,aio=native", *devices,
        ]
        require_time()
        file_limits = resource.getrlimit(resource.RLIMIT_FSIZE)
        soft = min(overlay_ceiling, file_limits[0]) if file_limits[0] != resource.RLIM_INFINITY else overlay_ceiling
        if adaptive_exchange and soft < build.result_limit:
            raise ValueError("File size limit cannot accommodate the approved exchange ceiling")
        if cache_fds:
            if os.fstat(cache_fds[0]).st_size > soft:
                raise ValueError("Compiler cache volume exceeds the VM's file size limit")
            command += cache_volume_devices(*cache_fds)
        try:
            resource.setrlimit(resource.RLIMIT_FSIZE, (soft, file_limits[1]))
            guest = subprocess.Popen(command, stdout=subprocess.DEVNULL, pass_fds=cache_fds)
        finally:
            resource.setrlimit(resource.RLIMIT_FSIZE, file_limits)
        with guest:
            try:
                start_deadline = min(deadline, time.monotonic() + 90)

                def check_start(phase: str) -> None:
                    require_time()
                    check_health()
                    if guest.poll() is not None:
                        raise ValueError(f"QEMU exited during {phase} with code {guest.returncode}")
                    if time.monotonic() >= start_deadline:
                        raise ValueError(f"QEMU startup timed out during {phase}")

                while True:
                    check_start("paused memory lock")
                    memory = _guest_memory(guest.pid)
                    if qmp.exists() and memory is not None and memory[0] >= memory_mib * 1024 and memory[1] == 0:
                        locked = memory[0]
                        break
                    time.sleep(0.25)
                _resume_guest(qmp, check_start)
                outcome.update(phase="build", reason="build_failed")

                def check_start_exchange(_phase):
                    require_time()
                    check_health()

                try:
                    while guest.poll() is None:
                        check_health()
                        if console.exists() and console.stat().st_size > console_limit:
                            raise ValueError("Legacy guest exceeded its console log limit")
                        locked_now = _check_guest_memory(guest, memory_mib * 1024, lambda: build.result_committed(temp))
                        if locked_now is None:
                            break
                        locked = locked_now
                        require_time()
                        if adaptive_exchange:
                            _grow_result_exchange(build, temp, qmp, limits, check_start_exchange)
                        time.sleep(0.25)
                except _StopGuest as exc:
                    if (exc.reason not in ("host_pressure", "guest_memory_unverified") and guest.poll() is None
                            and _poweroff_guest(qmp, guest, check_health)
                            and (not cache_fds or _cache_unmounted(cache_fds[1]))):
                        outcome["cache_shutdown"] = "clean"
                    raise
                if guest.returncode:
                    raise ValueError(f"Legacy guest exited with code {guest.returncode}")
                if cache_fds and _cache_unmounted(cache_fds[1]):
                    outcome["cache_shutdown"] = "clean"
                outcome.update(phase="export", reason="export_failed")
                require_time()
                build.collect(temp, limits.reserve_disk_bytes)
            except ValueError as exc:
                if isinstance(exc, ResultCapacityExceeded):
                    raise
                # The guest can commit an export failure before its memory
                # map disappears during shutdown. Preserve that first cause.
                build.check_result_capacity(temp)
                # The guest boots a pinned image with no credentials. Keep a
                # bounded tail for diagnosis, even when it did not return a NAR.
                if isinstance(exc, _StopGuest):
                    outcome["reason"] = exc.reason
                if console.exists():
                    with console.open("rb") as log:
                        log.seek(max(0, console.stat().st_size - 4000))
                        raise ValueError(f"{exc}\nGuest console:\n{log.read(4000).decode(errors='replace')}") from exc
                raise
            finally:
                if guest.poll() is None:
                    guest.kill()
    report = readback | {"memory_lock": "verified_before_boot", "locked_kib": locked,
                         "store_path": build.expected_output}
    if compiler_cache_policy is not None:
        report["compiler_cache"] = "host_volume"
    outcome["reason"] = "success"
    return report
