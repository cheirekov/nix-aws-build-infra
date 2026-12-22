import fcntl
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/recover-compiler-cache-volume.py"
SIZE = 16 * 2**20
REQUIRED = ("mkfs.ext4", "e2fsck", "debugfs", "blkid", "losetup", "ionice", "nice", "fallocate")
pytestmark = pytest.mark.skipif(
    sys.platform != "linux" or not all(shutil.which(tool) for tool in REQUIRED),
    reason="Linux ext4 maintenance tools required",
)


@pytest.fixture
def volume(tmp_path):
    tmp_path.chmod(0o700)
    path = tmp_path / "cache.raw"
    with path.open("wb") as file:
        os.posix_fallocate(file.fileno(), 0, SIZE)
    path.chmod(0o600)
    subprocess.run(["mkfs.ext4", "-q", "-F", "-E", "nodiscard", path], check=True)
    data = tmp_path / "object"
    data.write_bytes(b"reusable compiler output")
    debugfs(path, f"write {data} /object", write=True)
    assert path.stat().st_blocks * 512 >= SIZE
    return path


def debugfs(path, command, *, write=False):
    flags = ["-w"] if write else []
    return subprocess.run(
        ["debugfs", *flags, "-R", command, path], check=True, capture_output=True,
    ).stdout


def run(action, volume, *flags, expected=0, reserve=0):
    result = subprocess.run(
        [sys.executable, SCRIPT, action, volume, "--size-bytes", str(SIZE),
         "--reserve-bytes", str(reserve), "--copy-mib-per-second", "256", *flags],
        check=False, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == expected, result.stderr
    return result


def candidate(volume):
    return volume.parent / (volume.name + ".recovery") / "candidate.raw"


def test_recover_copy_and_atomically_activate(volume):
    debugfs(volume, "set_super_value free_blocks_count 1", write=True)
    initial = volume.read_bytes()
    original_inode = volume.stat().st_ino
    inspection = json.loads(run("inspect", volume, expected=2).stdout)
    assert inspection["status"] == "needs_recovery"
    assert inspection["allocated_bytes"] >= SIZE
    assert volume.read_bytes() == initial

    prepared = json.loads(run("prepare", volume, "--repair-all").stdout)
    assert prepared["status"] == "prepared"
    assert prepared["repair_exit"] & 1
    assert volume.stat().st_ino == original_inode
    assert volume.read_bytes() == initial
    recovered = candidate(volume)
    candidate_inode = recovered.stat().st_ino
    assert candidate_inode != original_inode
    assert recovered.stat().st_blocks * 512 >= SIZE
    assert debugfs(recovered, "cat /object") == b"reusable compiler output"

    activated = json.loads(run("activate", volume).stdout)
    assert activated == {"status": "activated", "preserved_original": str(recovered)}
    assert volume.stat().st_ino == candidate_inode
    assert recovered.stat().st_ino == original_inode
    assert recovered.read_bytes() == initial
    assert json.loads(run("inspect", volume).stdout)["status"] == "clean"
    assert "already replaced" in run("activate", volume, expected=1).stderr
    run("prepare", volume, expected=1)
    assert recovered.read_bytes() == initial


def test_refuse_worker_lock_and_low_space(volume):
    with volume.open("rb") as running_worker:
        fcntl.flock(running_worker, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for action in ("inspect", "prepare", "activate"):
            assert "locked" in run(action, volume, expected=1).stderr
    available = os.statvfs(volume)
    reserve = available.f_bavail * available.f_frsize
    report = json.loads(run("inspect", volume, reserve=reserve).stdout)
    assert report["can_prepare"] is False
    assert "Insufficient available space" in run(
        "prepare", volume, expected=1, reserve=reserve,
    ).stderr
    assert not candidate(volume).parent.exists()


@pytest.mark.parametrize("changed", ["original", "candidate", "candidate_lock"])
def test_activation_refuses_stale_or_busy_volume(volume, changed):
    initial = volume.read_bytes()
    original_inode = volume.stat().st_ino
    run("prepare", volume)
    copy = candidate(volume)
    if changed == "candidate_lock":
        with copy.open("rb") as writer:
            fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
            assert "locked" in run("activate", volume, expected=1).stderr
    else:
        path = volume if changed == "original" else copy
        debugfs(path, "set_super_value free_blocks_count 1", write=True)
        assert "changed" in run("activate", volume, expected=1).stderr
    assert volume.stat().st_ino == original_inode
    if changed != "original":
        assert volume.read_bytes() == initial


def test_reject_unsupported_check_and_incomplete_copy(volume):
    initial = volume.read_bytes()
    fake_fsck = volume.parent / "unsupported"
    fake_fsck.write_text("#!/bin/sh\nexit 8\n")
    fake_fsck.chmod(0o700)
    rejected = run("prepare", volume, "--e2fsck", str(fake_fsck), expected=1)
    assert "compatible e2fsprogs" in rejected.stderr
    assert not candidate(volume).parent.exists()

    result = run("prepare", volume, "--copy-mib-per-second", "1",
                 "--timeout-seconds", "1", expected=1)
    assert "time limit" in result.stderr or "timed out" in result.stderr
    assert not candidate(volume).parent.exists()
    assert volume.read_bytes() == initial


def test_reject_aliases_and_sparse_volume(volume):
    alias = volume.with_name("alias.raw")
    alias.symlink_to(volume)
    run("inspect", alias, expected=1)
    alias.unlink()
    alias.hardlink_to(volume)
    assert "single-link" in run("inspect", volume, expected=1).stderr
    alias.unlink()
    with alias.open("wb") as raw:
        raw.truncate(SIZE)
    alias.chmod(0o600)
    assert "fully allocated" in run("inspect", alias, expected=1).stderr


def test_repair_success_alone_does_not_make_candidate_activatable(volume):
    initial = volume.read_bytes()
    fake_fsck = volume.parent / "check"
    fake_fsck.write_text(
        "#!/bin/sh\n"
        "case \"$*\" in\n"
        "  *' -p '*) touch " + str(volume.parent / "repaired") + ";;\n"
        "  *) if [ -e " + str(volume.parent / "repaired") + " ]; then exit 4; fi;;\n"
        "esac\n"
    )
    fake_fsck.chmod(0o700)
    assert "failed its read-only check" in run(
        "prepare", volume, "--e2fsck", str(fake_fsck), expected=1,
    ).stderr
    assert volume.read_bytes() == initial
    assert not candidate(volume).parent.exists()
