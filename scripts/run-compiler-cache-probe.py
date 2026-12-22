"""Run the compiler cache acceptance test inside the limited legacy worker."""

import fcntl
import hashlib
import json
import os
import re
import stat
import threading
import time
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from nix_aws.worker_legacy import run_contained_offline
from nix_aws.worker_vm import OfflineBuild, VmLimits, _write_deadline

WORK = Path("/work")
PAUSE_MARKER = "NIX_AWS_COMPILER_CACHE_PAUSE_READY"
VOLUME_BYTES = 128 * 2**20


@contextmanager
def private_volume(volume):
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(volume, flags), "r+b") as disk:
        info = os.fstat(disk.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077
                or info.st_nlink != 1 or info.st_size != VOLUME_BYTES or info.st_dev != WORK.stat().st_dev):
            raise ValueError("The compiler cache requires a private bounded volume on the worker I/O device")
        fcntl.flock(disk, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


@dataclass(frozen=True)
class CompilerProbeBuild(OfflineBuild):
    volume: Path | None = None
    phase: str = "run"

    def prepare(self, directory, disk, limits):
        if self.volume is None or self.phase not in ("run", "pause"):
            raise ValueError("Invalid compiler cache test volume or phase")
        devices = super().prepare(directory, disk, limits)
        phase = directory / "compiler-phase"
        phase.write_text(self.phase)
        volume = str(self.volume).replace(",", ",,")
        return devices + [
            "-fw_cfg", f"name=opt/nix-aws/compiler-phase,file={phase}",
            "-drive", f"file={volume},if=none,id=compiler-cache,format=raw,cache=none,aio=native",
            # Keep the optional volume after the guest's positional boot, result and input disks.
            "-device", "virtio-blk-pci,drive=compiler-cache,serial=nix-aws-cache,addr=0x1e",
        ]


def monitor_console(directory, console, deadline, stopped, paused):
    while not stopped.wait(0.1):
        for log in directory.glob("guest-*/console.log"):
            with suppress(FileNotFoundError, FileExistsError):
                os.link(log, console)
        if paused is not None and console.exists():
            with console.open("rb") as stream:
                output = stream.read(2**20).decode(errors="replace")
            if PAUSE_MARKER in output:
                paused.set()
                _write_deadline(deadline, 0)
                return


def run_attempt(config, name, volume, *, pause=False):
    workspace = WORK / name
    workspace.mkdir(mode=0o700)
    deadline = workspace / "lease-deadline"
    console = workspace / "serial.log"
    plan = WORK / "plan.json"
    result = workspace / "result.export"
    limits = VmLimits(**config["limits"])
    build = CompilerProbeBuild(plan, config["plan_sha256"], result, 128 * 2**20, config["store_path"],
                               inputs=WORK / "inputs.export", volume=volume, phase="pause" if pause else "run")
    stopped = threading.Event()
    paused = threading.Event() if pause else None
    thread = threading.Thread(target=monitor_console, args=(workspace, console, deadline, stopped, paused))
    _write_deadline(deadline, time.monotonic() + limits.timeout_seconds)
    with private_volume(volume):
        thread.start()
        try:
            report = run_contained_offline(Path("/image.raw"), config["image_sha256"], workspace, limits,
                                           config["device"], config["guest_memory_mib"],
                                           config["minimum_available_mib"], build, lease_file=deadline)
        except ValueError as exc:
            if not (paused is not None and paused.is_set() and "lost its coordinator lease" in str(exc)):
                raise
            report = {"interrupted": True}
        finally:
            stopped.set()
            thread.join(timeout=3)
    if list(workspace.glob("guest-*")):
        raise ValueError("The temporary guest did not clean up")
    log = console.read_text(errors="replace")
    kind = "HALF" if pause else "FINAL"
    values = re.findall(rf"CCACHE_{kind}_HITS=(\d+) CCACHE_{kind}_MISSES=(\d+)", log)
    if len(set(values)) != 1:
        raise ValueError("Could not read one set of compiler cache counters")
    hits, misses = map(int, values[0])
    report.update(hits=hits, misses=misses)
    if pause:
        if not paused.is_set() or result.exists() or (hits, misses) != (0, 6):
            raise ValueError("The stopped guest must have cached six objects and returned no result")
    else:
        with result.open("rb") as artifact:
            report["result_sha256"] = hashlib.file_digest(artifact, "sha256").hexdigest()
        times = re.findall(r"CCACHE_COMPILE_AND_LINK_MS=(\d+)", log)
        if len(set(times)) != 1:
            raise ValueError("Could not read the compile and link time")
        report["compile_and_link_ms"] = int(times[0])
    print(json.dumps({"phase": name} | report), flush=True)
    return report


def main():
    config = json.loads((WORK / "limits.json").read_text())
    cold = run_attempt(config, "cold", WORK / "cold-cache.raw")
    run_attempt(config, "interrupted", WORK / "resume-cache.raw", pause=True)
    resumed = run_attempt(config, "resumed", WORK / "resume-cache.raw")
    if ((cold["hits"], cold["misses"]) != (0, 12) or (resumed["hits"], resumed["misses"]) != (6, 6)
            or resumed["result_sha256"] != cold["result_sha256"]):
        raise ValueError("The fresh guest did not recover exactly the saved objects and reproduce the result")
    print("Ninja cache acceptance passed across replacement guests.", flush=True)


if __name__ == "__main__":
    main()
