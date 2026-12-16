"""Verify the live container's v1 resource limits before using KVM."""

import hashlib
import json
import os
import re
import resource
import socket
import subprocess
import tempfile
import time
from contextlib import nullcontext
from pathlib import Path

from .compiler_cache import cache_volume_devices, open_cache_volume
from .worker_capabilities import V1_CONTROLLERS, legacy_groups, memberships
from .worker_health import HealthThresholds, ProcHostHealth
from .worker_vm import OfflineBuild, VmLimits, _read_deadline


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


def _check_guest_memory(guest: subprocess.Popen, required_kib: int) -> int | None:
    memory = _guest_memory(guest.pid)
    if guest.poll() is not None:
        return None
    if memory is None:
        # Linux can remove the QEMU address space just before waitpid sees exit.
        try:
            guest.wait(timeout=0.25)
        except subprocess.TimeoutExpired:
            raise ValueError("Legacy guest memory became unreadable before exit") from None
        return None
    locked, swapped = memory
    if locked < required_kib or swapped:
        raise ValueError(f"Legacy memory guard found locked={locked} KiB and swap={swapped} KiB")
    return locked


def _resume_guest(path: Path, check_ready) -> None:
    with socket.socket(socket.AF_UNIX) as control:
        control.settimeout(0.5)
        control.connect(str(path))
        pending = b""

        def receive(phase: str) -> dict:
            nonlocal pending
            while True:
                check_ready(phase)
                line, newline, rest = pending.partition(b"\n")
                if newline:
                    pending = rest
                    return json.loads(line)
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
        for name in ("qmp_capabilities", "cont"):
            check_ready(name)
            control.sendall(json.dumps({"execute": name, "id": name}).encode() + b"\n")
            for _ in range(10):
                response = receive(name)
                if response.get("id") == name:
                    if "return" not in response:
                        raise ValueError(f"QEMU refused {name}")
                    break
            else:
                raise ValueError(f"QEMU did not acknowledge {name}")


def run_contained_offline(image: Path, image_digest: str, workspace: Path, limits: VmLimits,
                          device: str, memory_mib: int, minimum_available_mib: int,
                          build: OfflineBuild, *, lease_file: Path | None = None,
                          compiler_cache_policy: Path | None = None, https_proxy: Path | None = None,
                          disk_bytes: int | None = None, console_log: Path | None = None) -> dict:
    """Run a pinned offline job in a container whose effective v1 limits we verify."""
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
            raise ValueError("Legacy host reserve or swap activity check prevented execution")

    deadline = time.monotonic() + limits.timeout_seconds

    def require_time():
        now = time.monotonic()
        if now >= deadline:
            raise ValueError("Legacy guest exceeded its approved deadline")
        if lease_file is not None and _read_deadline(lease_file) <= now:
            raise ValueError("Legacy guest lost its coordinator lease")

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
        devices = build.prepare(temp, image, limits)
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
                while guest.poll() is None:
                    require_time()
                    check_health()
                    if console.exists() and console.stat().st_size > console_limit:
                        raise ValueError("Legacy guest exceeded its console log limit")
                    locked_now = _check_guest_memory(guest, memory_mib * 1024)
                    if locked_now is None:
                        break
                    locked = locked_now
                    time.sleep(0.25)
                if guest.returncode:
                    raise ValueError(f"Legacy guest exited with code {guest.returncode}")
                require_time()
                build.collect(temp, limits.reserve_disk_bytes)
            except ValueError as exc:
                # The guest boots a pinned image with no credentials. Keep a
                # bounded tail for diagnosis, even when it did not return a NAR.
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
    return report
