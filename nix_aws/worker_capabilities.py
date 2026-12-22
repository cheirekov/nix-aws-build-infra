"""Report what a worker can probe without giving it a build lease."""

import os
import re
import stat
from pathlib import Path

CONTROLLERS = {"cpu", "io", "memory", "pids"}
V1_CONTROLLERS = {"cpu", "blkio", "memory", "pids"}


def memberships(raw: str) -> dict[str, str]:
    result = {}
    for line in raw.splitlines():
        fields = line.split(":", 2)
        if len(fields) == 3 and fields[2].startswith("/") and ".." not in Path(fields[2]).parts:
            for controller in fields[1].split(","):
                result[controller] = fields[2]
    return result


def legacy_mounts(raw: str) -> dict[str, tuple[Path, Path]]:
    result = {}
    for line in raw.splitlines():
        before, sep, after = line.partition(" - ")
        left, right = before.split(), after.split()
        if not sep or len(left) < 6 or len(right) < 3 or right[0] != "cgroup":
            continue
        root, directory = (Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), field))
                           for field in left[3:5])
        for controller in set(right[2].split(",")) & V1_CONTROLLERS:
            result[controller] = root, directory
    return result


def legacy_groups(member: dict[str, str], mountinfo: str) -> dict[str, Path]:
    result = {}
    for controller, (root, mount) in legacy_mounts(mountinfo).items():
        try:
            path = Path(member[controller]).relative_to(root)
        except (KeyError, ValueError):
            continue
        result[controller] = mount / path
    return result


def probe_kvm(device: Path) -> bool:
    """A device node and mode bits alone do not prove access through a container."""
    import fcntl

    try:
        if not stat.S_ISCHR(device.stat().st_mode):
            return False
        fd = os.open(device, os.O_RDWR | os.O_CLOEXEC)
        try:
            return fcntl.ioctl(fd, 0xAE00) == 12  # KVM_GET_API_VERSION
        finally:
            os.close(fd)
    except OSError:
        return False


def execution_options(system, hierarchy, member, mountinfo, controllers, writable, runtime,
                      kvm_access, swap_limit_visible) -> list[dict]:
    legacy = legacy_groups(member, mountinfo)
    common = [] if system == "x86_64-linux" else ["x86_64_image_unavailable_for_system"]
    if not kvm_access:
        common = [*common, "kvm_open_failed"]
    return [
        {
            "executor": "systemd-v2",
            "available": hierarchy == "v2" and not common and writable
            and CONTROLLERS <= set(controllers) and runtime["systemd_run"] and runtime["qemu_x86_64"],
            "blockers": common + [
                reason for problem, reason in (
                    (hierarchy != "v2", "unified_hierarchy_required"),
                    (not writable or not CONTROLLERS <= set(controllers), "delegation_unavailable"),
                    (not runtime["systemd_run"], "systemd_run_unavailable"),
                    (not runtime["qemu_x86_64"], "qemu_unavailable"),
                ) if problem
            ],
            "limits": "unverified_until_transient_unit_probe",
        },
        {
            "executor": "portable-kvm",
            "available": False,
            "blockers": common + (["legacy_controllers_unverified"]
                                   if hierarchy in {"v1", "hybrid"}
                                   and not V1_CONTROLLERS <= legacy.keys() else [])
            + ["runtime_limits_unverified"],
            "observed_legacy_controllers": sorted(legacy),
            "swap_control": ("locked_memory_probe_required"
                             if hierarchy in {"v1", "hybrid"} and not swap_limit_visible
                             else "effective_limit_probe_required"),
        },
    ]
