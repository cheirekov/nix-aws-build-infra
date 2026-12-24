"""Formatting must accept a new volume with any contents and never erase saved state."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "packer/runtime/resume-build.sh"
os.environ["PATH"] += ":/usr/sbin:/sbin"
pytestmark = pytest.mark.skipif(
    not all(shutil.which(tool) for tool in ("bash", "blkid", "mkfs.ext4", "od")), reason="needs disk tools")


def is_new(path):
    done = subprocess.run(["bash", "-euo", "pipefail", "-c", f'source "{SCRIPT}"; resume_state_is_new "$1"', "_", path],
                          capture_output=True, text=True, check=False)
    return done.returncode == 0, done.stdout


@pytest.fixture
def disk(tmp_path):
    path = tmp_path / "disk"
    with path.open("wb") as handle:
        handle.truncate(64 << 20)
    return path


def test_zeros_and_arbitrary_bytes_are_new(disk):
    assert is_new(disk)[0]
    with disk.open("r+b") as handle:
        handle.write(b"\xa7" * (8 << 20))
    fresh, log = is_new(disk)
    assert fresh and "blkid=2 ext4_magic=a7a7" in log


def test_saved_state_is_never_new_even_with_a_damaged_superblock(disk):
    subprocess.run(["mkfs.ext4", "-q", "-F", disk], check=True)
    assert not is_new(disk)[0]
    with disk.open("r+b") as handle:
        handle.seek(1100)
        handle.write(b"XXXX")
    fresh, log = is_new(disk)
    assert not fresh and "ext4_magic=53ef" in log


def test_unreadable_device_is_never_new(tmp_path):
    fresh, log = is_new(tmp_path / "missing")
    assert not fresh and "ext4_magic=unreadable" in log
