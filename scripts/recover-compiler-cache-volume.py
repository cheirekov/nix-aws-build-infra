#!/usr/bin/env python3
"""Offline maintenance for a worker's preallocated raw ext4 compiler cache."""

import argparse
import ctypes
import errno
import fcntl
import json
import os
import re
import selectors
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

MIB = 2**20
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
FILE_FLAGS = os.O_NOFOLLOW | os.O_NONBLOCK
DECLINED_REPAIR = re.compile(rb"\? no(?:[\r\n]|$)|skipping journal recovery", re.IGNORECASE)


def private(status):
    return status.st_uid == os.geteuid() and not status.st_mode & 0o077


@contextmanager
def directory(path, parent=None):
    fd = os.open(path, DIR_FLAGS, dir_fd=parent)
    try:
        if not private(os.fstat(fd)):
            raise ValueError(f"{path}: directory must be private and owned by the worker user")
        yield fd
    finally:
        os.close(fd)


def identity(status):
    return [status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns, status.st_ctime_ns]


def ensure_current(fd, parent, name, expected):
    status = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if identity(status) != expected or identity(os.fstat(fd)) != expected or status.st_nlink != 1:
        raise ValueError(f"{name}: file changed; leave the worker drained and re-inspect")


def check_volume(status, device, size):
    if (not stat.S_ISREG(status.st_mode) or not private(status) or status.st_nlink != 1
            or status.st_dev != device or status.st_size != size or status.st_blocks * 512 < size):
        raise ValueError("Expected a private, single-link, fully allocated raw file of policy size")


@contextmanager
def offline_volume(parent, name, size, run):
    fd = os.open(name, FILE_FLAGS | os.O_RDONLY, dir_fd=parent)
    try:
        status = os.fstat(fd)
        check_volume(status, os.fstat(parent).st_dev, size)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError(f"{name}: cache volume is locked by another process") from exc
        ensure_current(fd, parent, name, identity(status))
        attached = run(["losetup", "-j"], fd)
        if attached.returncode or attached.stdout.strip():
            raise ValueError(f"{name}: cannot verify that the volume is detached from loop devices")
        yield fd, identity(status)
    finally:
        os.close(fd)


def headroom(parent):
    usage = os.fstatvfs(parent)
    return usage.f_bavail * usage.f_frsize


def require_space(parent, size):
    if headroom(parent) < size:
        raise ValueError(f"Insufficient available space: need {size} bytes including disk reserve")


class Maintenance:
    def __init__(self, args):
        self.args = args
        self.deadline = time.monotonic() + args.timeout_seconds

    def remaining(self):
        delay = self.deadline - time.monotonic()
        if delay <= 0:
            raise ValueError("Maintenance time limit reached")
        return delay

    def command(self, command, fd):
        target = [] if fd is None else [f"/proc/self/fd/{fd}"]
        return ["ionice", "-c", "3", "nice", "-n", "19", *command, *target]

    @staticmethod
    def environment():
        return {**os.environ, "LC_ALL": "C", "E2FSCK_CONFIG": "/dev/null"}

    def run(self, command, fd, *, diagnostics=False):
        return subprocess.run(
            self.command(command, fd), pass_fds=(fd,), stdin=subprocess.DEVNULL,
            stdout=sys.stderr if diagnostics else subprocess.PIPE, stderr=subprocess.STDOUT,
            timeout=self.remaining(), check=False, env=self.environment(),
        )

    def read_only_check(self, fd):
        # e2fsck can return 0 after declining a summary-counter fix in -n mode.
        # Stream diagnostics and retain only enough overlap for a split message.
        declined = False
        tail = b""
        with subprocess.Popen(
            self.command([self.args.e2fsck, "-f", "-n"], fd), pass_fds=(fd,),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            env=self.environment(),
        ) as process:
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(process.stdout, selectors.EVENT_READ)
                    while selector.select(self.remaining()):
                        chunk = os.read(process.stdout.fileno(), 4096)
                        if not chunk:
                            break
                        sys.stderr.buffer.write(chunk)
                        sys.stderr.buffer.flush()
                        declined |= bool(DECLINED_REPAIR.search(tail + chunk))
                        tail = (tail + chunk)[-64:]
                    else:
                        raise ValueError("Read-only e2fsck time limit reached")
                status = process.wait(timeout=self.remaining())
            except BaseException:
                process.kill()
                raise
        return 4 if status == 0 and declined else status

    def fsck(self, fd, *, repair=False):
        result = self.run(["blkid", "-p", "-s", "TYPE", "-o", "value"], fd)
        if result.returncode or result.stdout.strip() != b"ext4":
            raise ValueError("Could not identify the cache file as raw ext4")
        mode = "-y" if self.args.repair_all else "-p"
        if repair:
            status = self.run(
                [self.args.e2fsck, "-f", mode, "-E", "nodiscard"], fd, diagnostics=True,
            ).returncode
        else:
            status = self.read_only_check(fd)
        if repair and status == 4 and not self.args.repair_all:
            raise ValueError(
                "e2fsck preen left uncorrected errors; review the log before using --repair-all"
            )
        allowed = {0, 1, 2, 3} if repair else {0, 4}
        if status not in allowed:
            raise ValueError(
                f"e2fsck exited {status}; use a compatible e2fsprogs "
                "and review the diagnostics"
            )
        return status

    def copy(self, source, copy):
        allocation = self.run(
            ["fallocate", "--length", str(self.args.size_bytes)], copy, diagnostics=True,
        )
        allocation.check_returncode()
        started = time.monotonic()
        transferred = 0
        flushed = 0
        offset = 0
        while offset < self.args.size_bytes:
            try:
                # The destination is preallocated and reads as zeros in unwritten extents.
                offset = os.lseek(source, offset, os.SEEK_DATA)
                end = os.lseek(source, offset, os.SEEK_HOLE)
            except OSError as error:
                if error.errno == errno.ENXIO:
                    break
                if error.errno not in (errno.EINVAL, errno.EOPNOTSUPP):
                    raise
                end = self.args.size_bytes
            if not offset < end <= self.args.size_bytes:
                raise ValueError("Source extent is outside the cache volume")
            while offset < end:
                data = os.pread(source, min(MIB, end - offset), offset)
                if not data:
                    raise ValueError("Source became shorter during copy")
                remaining = memoryview(data)
                while remaining:
                    written = os.pwrite(copy, remaining, offset)
                    offset += written
                    remaining = remaining[written:]
                transferred += len(data)
                if transferred - flushed >= 32 * MIB:
                    require_space(copy, self.args.reserve_bytes)
                    os.fdatasync(copy)
                    flushed = transferred
                # Charge both directions to the rate and periodically constrain dirty writeback.
                delay = 2 * transferred / (self.args.copy_mib_per_second * MIB)
                delay -= time.monotonic() - started
                time.sleep(min(max(0, delay), self.remaining()))
                self.remaining()
        os.fsync(copy)
        self.remaining()

    def prepare(self, source, original, parent, staged_name):
        self.fsck(source)  # Test read-only access and feature compatibility before copying.
        require_space(parent, self.args.size_bytes + self.args.reserve_bytes)
        os.mkdir(staged_name, mode=0o700, dir_fd=parent)
        with directory(staged_name, parent) as stage:
            try:
                copy = os.open(
                    "candidate.raw", os.O_RDWR | os.O_CREAT | os.O_EXCL | FILE_FLAGS,
                    mode=0o600, dir_fd=stage,
                )
                with os.fdopen(copy, "r+b"):
                    self.copy(source, copy)
                    repair_status = self.fsck(copy, repair=True)
                    os.fsync(copy)
                    if self.fsck(copy) != 0:
                        raise ValueError("Repaired candidate failed its read-only check")
                    status = os.fstat(copy)
                    check_volume(status, os.fstat(parent).st_dev, self.args.size_bytes)
                    ensure_current(source, parent, self.args.volume.name, original)
                    require_space(parent, self.args.reserve_bytes)
                fd = os.open(
                    "prepared.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL | FILE_FLAGS,
                    mode=0o600, dir_fd=stage,
                )
                with os.fdopen(fd, "w") as manifest:
                    json.dump({"original": original, "candidate": identity(status)}, manifest)
                    manifest.flush()
                    os.fsync(manifest.fileno())
                os.fsync(stage)
                os.fsync(parent)
            except BaseException:
                for name in ("prepared.json", "candidate.raw"):
                    try:
                        os.unlink(name, dir_fd=stage)
                    except FileNotFoundError:
                        pass
                os.rmdir(staged_name, dir_fd=parent)
                raise
        return {"status": "prepared", "repair_exit": repair_status}

    def activate(self, source, original, parent, staged_name):
        with directory(staged_name, parent) as stage:
            manifest = os.open("prepared.json", os.O_RDONLY | FILE_FLAGS, dir_fd=stage)
            with os.fdopen(manifest, "rb") as stream:
                status = os.fstat(stream.fileno())
                if (not stat.S_ISREG(status.st_mode) or not private(status)
                        or status.st_nlink != 1 or not 0 < status.st_size <= 4096):
                    raise ValueError("Invalid recovery manifest file")
                prepared = json.loads(stream.read(4096))
            if not isinstance(prepared, dict) or set(prepared) != {"original", "candidate"}:
                raise ValueError("Invalid recovery manifest")
            if prepared["original"] != original:
                raise ValueError("Active volume changed after preparation or was already replaced")
            with offline_volume(stage, "candidate.raw", self.args.size_bytes, self.run) as (
                candidate, prepared_id
            ):
                if prepared["candidate"] != prepared_id or self.fsck(candidate) != 0:
                    raise ValueError("Candidate changed or failed activation check")
                require_space(parent, self.args.reserve_bytes)
                ensure_current(source, parent, self.args.volume.name, original)
                ensure_current(candidate, stage, "candidate.raw", prepared_id)
                self.remaining()
                exchange(parent, self.args.volume.name, stage, "candidate.raw")
                # After the exchange, worker opens see the new inode. Hold both locks to fsync.
                os.fsync(stage)
                os.fsync(parent)
        return {"status": "activated", "preserved_original": str(
            self.args.volume.parent / staged_name / "candidate.raw"
        )}


def exchange(parent, name, stage, candidate):
    libc = ctypes.CDLL(None, use_errno=True)
    rename = getattr(libc, "renameat2", None)
    if rename is None:
        raise ValueError("Activation needs renameat2 (glibc 2.28+); use a pinned Python runtime")
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(parent, os.fsencode(name), stage, os.fsencode(candidate), 2) != 0:  # RENAME_EXCHANGE
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def main():
    parser = argparse.ArgumentParser(
        description="Inspect, prepare or explicitly activate a recovered raw ext4 cache volume.",
        epilog=(
            "Drain and keep the worker disabled through all three operations. Run as the worker "
            "volume owner with a compatible e2fsck (prefer the guest's e2fsprogs). Prepare never "
            "repairs the original. Activation exchanges inodes atomically and leaves the original "
            "at VOLUME.recovery/candidate.raw. Retain the recovery directory for rollback. "
            "Run in a device-bandwidth-limited scope on a shared disk if a hard kernel I/O cap "
            "is required, including for e2fsck. The copy cap is a userspace aggregate rate."
        ),
    )
    parser.add_argument("action", choices=["inspect", "prepare", "activate"])
    parser.add_argument("volume", type=Path, help="absolute path of the active .raw volume")
    parser.add_argument("--size-bytes", type=int, required=True, help="exact policy volume size")
    parser.add_argument(
        "--reserve-bytes", type=int, required=True,
        help="host disk headroom to preserve, including the next build's workspace requirements",
    )
    parser.add_argument("--e2fsck", default="e2fsck", help="compatible e2fsck binary")
    parser.add_argument(
        "--timeout-seconds", type=int, default=21600,
        help="whole-operation time budget in seconds (default: 21600)",
    )
    parser.add_argument(
        "--copy-mib-per-second", type=int, default=32,
        help="aggregate copy read/write cap in MiB/s (default: 32)",
    )
    parser.add_argument(
        "--repair-all", action="store_true", help="permit e2fsck -y on the disposable copy only",
    )
    args = parser.parse_args()
    if (not args.volume.is_absolute() or args.volume.suffix != ".raw"
            or args.size_bytes < 16 * MIB or args.size_bytes % MIB
            or min(args.timeout_seconds, args.copy_mib_per_second) < 1 or args.reserve_bytes < 0
            or (args.repair_all and args.action != "prepare")):
        parser.error("invalid volume, size or maintenance settings")
    try:
        # Keep the maintenance interpreter, allocation, copy and fsync at idle I/O priority too.
        os.nice(19)
        subprocess.run(["ionice", "-c", "3", "-p", str(os.getpid())], check=True, timeout=5)
        maintenance = Maintenance(args)
        stage = args.volume.name + ".recovery"
        with directory(args.volume.parent) as parent:
            with offline_volume(parent, args.volume.name, args.size_bytes, maintenance.run) as (
                original_fd, original
            ):
                if args.action == "inspect":
                    status = maintenance.fsck(original_fd)
                    available = headroom(parent)
                    report = {
                        "status": "clean" if status == 0 else "needs_recovery",
                        "check_exit": status,
                        "allocated_bytes": os.fstat(original_fd).st_blocks * 512,
                        "available_bytes": available,
                        "can_prepare": available >= args.size_bytes + args.reserve_bytes,
                    }
                elif args.action == "prepare":
                    report = maintenance.prepare(original_fd, original, parent, stage)
                else:
                    report = maintenance.activate(original_fd, original, parent, stage)
            print(json.dumps(report))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"Recovery preflight failed: {exc}", file=sys.stderr)
        return 1
    return 2 if report["status"] == "needs_recovery" else 0


if __name__ == "__main__":
    sys.exit(main())
