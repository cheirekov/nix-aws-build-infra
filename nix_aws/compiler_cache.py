"""Ccache settings for a trusted compiler adapter on a persistent worker disk."""

import hashlib
import os
import re
import stat
from pathlib import Path


def ccache_environment(root: Path, scope: str, build_dir: Path, size_bytes: int,
                       toolchain_digest: str) -> dict[str, str]:
    """Return settings for a private cache on an operator-provided volume.

    The volume and its permissions are part of the trust boundary. This adapter
    does not grant arbitrary derivations access to the host filesystem.
    """
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._/-]{0,255}", scope):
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
