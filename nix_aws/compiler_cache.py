"""Ccache settings for a trusted compiler adapter on a persistent worker disk."""

import fcntl
import hashlib
import json
import os
import re
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

SCOPE_PATTERN = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._/-]{0,255}")


def ccache_environment(root: Path, scope: str, build_dir: Path, size_bytes: int,
                       toolchain_digest: str) -> dict[str, str]:
    """Return settings for a private cache on an operator-provided volume.

    The volume and its permissions are part of the trust boundary. This adapter
    does not grant arbitrary derivations access to the host filesystem.
    """
    if not SCOPE_PATTERN.fullmatch(scope):
        raise ValueError("Invalid compiler cache scope")
    if not root.is_absolute() or not build_dir.is_absolute() or size_bytes < 2**20:
        raise ValueError("Compiler cache requires absolute directories and a size of at least 1 MiB")
    if not re.fullmatch(r"[a-f0-9]{64}", toolchain_digest):
        raise ValueError("Compiler cache requires a pinned toolchain digest")
    namespace = hashlib.sha256(scope.encode()).hexdigest()
    directory = root / namespace
    directory.mkdir(mode=0o700, exist_ok=True)
    status = directory.lstat()
    if not stat.S_ISDIR(status.st_mode) or status.st_uid != os.geteuid() or status.st_mode & 0o077:
        raise ValueError("Compiler cache scope directory must be private")
    # A fresh configuration keeps ambient settings such as sloppiness out.
    # CCACHE_BASEDIR permits equivalent relative paths in disposable workspaces.
    return {
        "CCACHE_CONFIGPATH": "/dev/null",
        "CCACHE_DIR": str(directory),
        "CCACHE_BASEDIR": str(build_dir),
        "CCACHE_COMPILERCHECK": "content",
        "CCACHE_MAXSIZE": f"{size_bytes // 2**20} MiB",
        "CCACHE_NAMESPACE": toolchain_digest,
    }


@contextmanager
def open_cache_volume(policy: Path, workspace: Path, plan_sha256: str, image_sha256: str) -> Iterator[tuple[int, int]]:
    """Lock one operator-provisioned scope and give QEMU the validated inode."""
    if not policy.is_absolute():
        raise ValueError("Compiler cache policy requires an absolute path")
    directory = os.open(policy.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        owner = os.geteuid()
        parent = os.fstat(directory)
        if parent.st_uid != owner or parent.st_mode & 0o077:
            raise ValueError("Compiler cache policy directory must be private")
        flags = os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(policy.name, os.O_RDONLY | flags, dir_fd=directory)
        with os.fdopen(fd, "rb") as source:
            status = os.fstat(source.fileno())
            if (not stat.S_ISREG(status.st_mode) or status.st_uid != owner or status.st_mode & 0o077
                    or status.st_nlink != 1 or not 0 < status.st_size <= 16 * 1024):
                raise ValueError("Compiler cache policy must be a bounded private file")
            raw = source.read(16 * 1024 + 1)
            if len(raw) != status.st_size:
                raise ValueError("Compiler cache policy size changed while reading")
            data = json.loads(raw)
        if not isinstance(data, dict) or set(data) != {"scope", "plan_sha256", "image_sha256", "volume_bytes"}:
            raise ValueError("Invalid compiler cache policy")
        scope, size = data["scope"], data["volume_bytes"]
        if (not isinstance(scope, str) or not SCOPE_PATTERN.fullmatch(scope)
                or type(size) is not int or size < 16 * 2**20 or size % 2**20):
            raise ValueError("Invalid compiler cache scope or volume size")
        if (data["plan_sha256"] != plan_sha256 or data["image_sha256"] != image_sha256
                or not all(isinstance(digest, str) and re.fullmatch(r"[a-f0-9]{64}", digest)
                           for digest in (plan_sha256, image_sha256))):
            raise ValueError("Compiler cache policy does not authorize this closure plan and guest image")
        name = hashlib.sha256(scope.encode()).hexdigest() + ".raw"
        volume = os.open(name, os.O_RDWR | os.O_DIRECT | flags, dir_fd=directory)
        try:
            status = os.fstat(volume)
            if (not stat.S_ISREG(status.st_mode) or status.st_uid != owner or status.st_mode & 0o077
                    or status.st_nlink != 1 or status.st_dev != workspace.stat().st_dev
                    or status.st_size != size or status.st_blocks * 512 < size):
                raise ValueError("Compiler cache must be preallocated, private and on the worker I/O device")
            try:
                fcntl.flock(volume, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ValueError("Compiler cache already has an active writer") from exc
            probe = os.open(name, os.O_RDONLY | os.O_DIRECT | flags, dir_fd=directory)
            try:
                check = os.fstat(probe)
                if (check.st_dev, check.st_ino) != (status.st_dev, status.st_ino):
                    raise ValueError("Compiler cache volume changed while opening")
                yield volume, probe
            finally:
                os.close(probe)
        finally:
            os.close(volume)
    finally:
        os.close(directory)


def cache_volume_devices(write_fd: int, read_fd: int) -> list[str]:
    # QEMU opens the raw format probe read-only with direct I/O before opening the writable disk.
    # Keep the optional volume after the guest's positional boot, result and input disks.
    return [
        "-add-fd", f"fd={write_fd},set=1", "-add-fd", f"fd={read_fd},set=1",
        "-drive", "file=/dev/fdset/1,if=none,id=compiler-cache,format=raw,cache=none,aio=native",
        "-device", "virtio-blk-pci,drive=compiler-cache,serial=nix-aws-cache,addr=0x1e",
    ]
