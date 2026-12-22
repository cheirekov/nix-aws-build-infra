import hashlib
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from nix_aws.compiler_cache import open_cache_volume

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/prepare-compiler-cache.sh"
MIB = 2**20
pytestmark = pytest.mark.skipif(
    not all(shutil.which(tool) for tool in ("bash", "jq", "mkfs.ext4", "e2fsck", "fallocate")),
    reason="Requires bash, jq, util-linux and e2fsprogs",
)


@pytest.fixture
def worker(tmp_path):
    directory = tmp_path / "caches"
    directory.mkdir(mode=0o700)
    settings = {"default_volume_bytes": 16 * MIB, "max_total_bytes": 40 * MIB}
    clock = iter(range(1_000_000_000, 2_000_000_000, 1000))

    def prepare(repository, commit="a", image="b" * 64, held=0, check=True, **extra):
        config = tmp_path / "host.json"
        config.write_text(json.dumps({"compiler_cache_directory": str(directory), "compiler_cache": settings | extra}))
        plan = tmp_path / "plan.json"
        plan.write_text(json.dumps({"repository": repository, "system": "x86_64-linux", "commit": commit}))
        result = subprocess.run(["bash", SCRIPT, config, plan, image, str(held)],
                                capture_output=True, text=True, check=False)
        if not check:
            return result
        assert result.returncode == 0, result.stderr
        digest = hashlib.sha256(plan.read_bytes()).hexdigest()
        policy = directory / f"{digest}.json"
        with open_cache_volume(policy, tmp_path, digest, image):
            pass
        volume = directory / (hashlib.sha256(json.loads(policy.read_text())["scope"].encode()).hexdigest() + ".raw")
        stamp = next(clock)
        os.utime(volume, (stamp, stamp))
        return result.stdout, volume

    return prepare


def test_new_project_and_later_revision_and_image_share_one_volume(worker):
    output, first = worker("owner/new-project")
    assert "created" in output
    inode = first.stat().st_ino
    output, second = worker("owner/new-project", commit="next", image="c" * 64)
    assert "reused" in output
    assert (second, second.stat().st_ino) == (first, inode)
    _, other = worker("owner/other")
    assert other != first


def test_operator_can_move_a_known_plan_to_another_scope(worker):
    _, first = worker("owner/project")
    _, moved = worker("owner/project", projects={"owner/project": {"scope": "operator/isolated"}})
    assert moved != first


def test_least_recently_used_volume_is_removed_but_reserved_project_stays(worker):
    reserved = {"owner/heavy": {"scope": "operator/heavy", "volume_bytes": 16 * MIB}}
    _, heavy = worker("owner/heavy", projects=reserved)
    _, old = worker("owner/old", projects=reserved)
    output, new = worker("owner/new", projects=reserved)
    assert "removed the least recently used" in output
    assert heavy.exists() and new.exists() and not old.exists()


def test_damaged_volume_is_replaced_instead_of_blocking_the_build(worker):
    _, volume = worker("owner/project")
    with volume.open("r+b") as disk:
        disk.write(bytes(volume.stat().st_size))
    output, replaced = worker("owner/project", commit="next")
    assert "replaced" in output and replaced == volume


def test_refuses_to_use_the_host_reserve(worker):
    result = worker("owner/project", held=2**60, check=False)
    assert result.returncode == 1
    assert "remain for a cache volume" in result.stderr


def test_listed_project_without_a_scope_keeps_its_volume(worker):
    listed = {"owner/heavy": {"volume_bytes": 16 * MIB}}
    _, heavy = worker("owner/heavy", projects=listed)
    _, old = worker("owner/old", projects=listed)
    _, new = worker("owner/new", projects=listed)
    assert heavy.exists() and new.exists() and not old.exists()


def test_leftovers_of_a_killed_preparation_are_removed(worker, tmp_path):
    _, volume = worker("owner/project")
    leftovers = [tmp_path / "caches" / name for name in ("volume.a1B2c3", "policy.a1B2c3")]
    for path in leftovers:
        path.write_bytes(b"partial")
    worker("owner/project", commit="next")
    assert volume.exists() and not any(path.exists() for path in leftovers)


def test_stop_request_ends_disk_work_and_removes_the_partial_volume(worker, tmp_path):
    worker("owner/other")
    tools = tmp_path / "bin"
    tools.mkdir()
    (tools / "mkfs.ext4").write_text(
        f"#!{shutil.which('bash')}\necho $$ >{tmp_path / 'formatting'}\nexec sleep 30\n")
    (tools / "mkfs.ext4").chmod(0o755)
    (tmp_path / "plan.json").write_text(json.dumps({"repository": "owner/project", "system": "x86_64-linux"}))
    process = subprocess.Popen(
        ["bash", SCRIPT, tmp_path / "host.json", tmp_path / "plan.json", "b" * 64, "0"],
        env=os.environ | {"PATH": f"{tools}:{os.environ['PATH']}"},
    )
    marker = tmp_path / "formatting"
    try:
        until = time.monotonic() + 20
        while not (marker.exists() and marker.read_text().strip()) and time.monotonic() < until:
            time.sleep(0.05)
        process.terminate()
        assert process.wait(timeout=5) == 143
        assert not list((tmp_path / "caches").glob("volume.*"))
        with pytest.raises(ProcessLookupError):
            os.kill(int(marker.read_text()), 0)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
