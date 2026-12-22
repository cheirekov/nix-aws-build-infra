"""Local, unprivileged checks for shared build hosts."""

import hashlib
import http.client
import os
import platform
import re
import secrets
import shutil
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

from .worker_capabilities import (
    CONTROLLERS,
    execution_options,
    legacy_groups,
    memberships,
    probe_kvm,
)

SYSTEMS = {"x86_64": "x86_64-linux", "aarch64": "aarch64-linux"}
QUOTA_OPTIONS = {"quota", "usrquota", "grpquota", "prjquota", "uquota", "gquota", "pquota"}


def _read(path: Path) -> str:
    try:
        return path.read_text().strip()
    except OSError:
        return ""


def _quota_options(workspace: Path, mountinfo: str) -> list[str]:
    path = workspace.resolve()
    options: set[str] = set()
    depth = -1
    for line in mountinfo.splitlines():
        mount, _, fs = line.partition(" - ")
        fields, filesystem = mount.split(), fs.split()
        if len(fields) < 6 or len(filesystem) < 3:
            continue
        point = Path(re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), fields[4]))
        if path.is_relative_to(point) and len(point.parts) >= depth:
            depth = len(point.parts)
            options = set(fields[5].split(",")) | set(filesystem[2].split(","))
    return sorted(QUOTA_OPTIONS & options)


def _https_probe(url: str) -> dict:
    try:
        target = urlsplit(url)
        if target.scheme != "https" or not target.hostname or target.username is not None \
                or target.query or target.fragment:
            return {"status": "invalid_https_endpoint"}
        connection = http.client.HTTPSConnection(target.hostname, target.port, timeout=3)
        try:
            connection.request("HEAD", target.path or "/")
            status = connection.getresponse().status
        finally:
            connection.close()
        return {"host": target.hostname, "http_status": status,
                "status": "ok" if 200 <= status < 300 else "unexpected_http_status"}
    except (OSError, ValueError, http.client.HTTPException) as exc:
        return {"status": "unreachable", "reason": type(exc).__name__}


def diagnose(
    workspace: Path, endpoints: list[str], *, min_free_gib: int = 0,
    proc: Path = Path("/proc"), cgroups: Path = Path("/sys/fs/cgroup"),
    kvm: Path = Path("/dev/kvm"),
) -> dict:
    linux = platform.system() == "Linux"
    system = SYSTEMS.get(platform.machine()) if linux else None
    member = memberships(_read(proc / "self/cgroup"))
    unified = member.get("")
    legacy = bool(set(member) - {"", "name=systemd"})
    hierarchy = ("hybrid" if unified is not None else "v1") if legacy else (
        "v2" if unified is not None else "unknown"
    )
    group = cgroups / unified.lstrip("/") if unified is not None else None
    mountinfo = _read(proc / "self/mountinfo")
    controllers = sorted(CONTROLLERS & set(_read(group / "cgroup.controllers").split())) if group else []
    writable = bool(group and all(os.access(path, os.W_OK) for path in (
        group, group / "cgroup.procs", group / "cgroup.subtree_control",
    )))
    psi = {name: bool(_read(proc / "pressure" / name)) for name in ("cpu", "memory", "io")}
    try:
        fs = os.statvfs(workspace)
        free_bytes = fs.f_bavail * fs.f_frsize
    except OSError:
        free_bytes = None
    if legacy:
        memory_group = legacy_groups(member, mountinfo).get("memory")
        swap_limit_visible = bool(memory_group and (memory_group / "memory.memsw.limit_in_bytes").is_file())
    else:
        swap_limit_visible = bool(group and (group / "memory.swap.max").is_file())
    kvm_access = probe_kvm(kvm)
    runtime = {
        "python": platform.python_version(),
        "qemu_x86_64": shutil.which("qemu-system-x86_64") is not None,
        "systemd_run": shutil.which("systemd-run") is not None,
    }
    probes = [_https_probe(url) for url in endpoints]
    blockers = [name for name, ok in {
        "unsupported_system": system is not None,
        "fixture_architecture_unavailable": system in (None, "x86_64-linux"),
        "unsupported_cgroup_hierarchy": hierarchy == "v2",
        "legacy_swap_limit_unavailable": not legacy or swap_limit_visible,
        "host_python_unavailable": sys.version_info >= (3, 11),
        "qemu_unavailable": runtime["qemu_x86_64"],
        "systemd_run_unavailable": runtime["systemd_run"],
        "kvm_access_unavailable": kvm_access,
        "cgroup_controllers_unavailable": set(controllers) == CONTROLLERS and writable,
        "psi_unavailable": all(psi.values()),
        "insufficient_disk": free_bytes is not None and free_bytes >= min_free_gib * 2**30,
        "endpoint_probe_failed": all(probe["status"] == "ok" for probe in probes),
    }.items() if not ok]
    return {
        "system": system, "mode": "observe", "kvm_access": kvm_access,
        "runtime": runtime, "cgroup_hierarchy": hierarchy, "swap_limit_visible": swap_limit_visible,
        "cgroup_controllers": controllers, "cgroup_writable": writable, "psi": psi,
        "free_disk_bytes": free_bytes, "disk_quota": "unverified",
        "quota_mount_options": _quota_options(workspace, mountinfo),
        "endpoint_checks": probes, "blockers": [*blockers, "disk_quota_unverified"],
        "executors": execution_options(system, hierarchy, member, mountinfo, controllers, writable,
                                      runtime, kvm_access, swap_limit_visible),
    }


def _invitation_db(path: Path) -> sqlite3.Connection:
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PermissionError("The onboarding ledger must be private to the current user")
    finally:
        os.close(fd)
    db = sqlite3.connect(path)
    db.execute(
        "CREATE TABLE IF NOT EXISTS invitations "
        "(digest TEXT PRIMARY KEY, host TEXT NOT NULL, expires_at INTEGER NOT NULL)"
    )
    return db


def create_invitation(path: Path, host: str, *, expires_in: int = 600) -> str:
    if not host or not 1 <= expires_in <= 900:
        raise ValueError("Provide a host ID and a lifetime between 1 and 900 seconds")
    ticket = secrets.token_urlsafe(32)
    digest = hashlib.sha256(ticket.encode()).hexdigest()
    with closing(_invitation_db(path)) as db, db:
        db.execute("INSERT INTO invitations VALUES (?, ?, ?)",
                   (digest, host, int(time.time()) + expires_in))
    return ticket


def redeem_invitation(path: Path, host: str, ticket: str) -> bool:
    digest = hashlib.sha256(ticket.encode()).hexdigest()
    with closing(_invitation_db(path)) as db, db:
        return db.execute(
            "DELETE FROM invitations WHERE digest = ? AND host = ? AND expires_at > ?",
            (digest, host, int(time.time())),
        ).rowcount == 1
