import fcntl
import hashlib
import json
import os
import shutil
import signal
import subprocess
import time
from contextlib import suppress
from pathlib import Path

import pytest

from nix_aws.compiler_cache import ccache_environment, open_cache_volume


@pytest.fixture
def cache_policy(tmp_path):
    scope = "project/trusted"
    root = tmp_path / "volumes"
    size = 16 * 2**20
    root.mkdir(mode=0o700)
    volume = root / (hashlib.sha256(scope.encode()).hexdigest() + ".raw")
    with volume.open("xb") as disk:
        os.fchmod(disk.fileno(), 0o600)
        os.posix_fallocate(disk.fileno(), 0, size)
    policy = root / "policy.json"
    policy.write_text(json.dumps({
        "scope": scope, "volume_bytes": size, "plan_sha256": "a" * 64, "image_sha256": "b" * 64,
    }))
    policy.chmod(0o600)
    return policy, volume


def test_cache_holds_one_validated_inode_until_guest_exit(tmp_path, cache_policy):
    policy, volume = cache_policy
    with open_cache_volume(policy, tmp_path, "a" * 64, "b" * 64) as fds:
        assert all(os.fstat(fd).st_ino == volume.stat().st_ino for fd in fds)
        writable, probe = (fcntl.fcntl(fd, fcntl.F_GETFL) for fd in fds)
        assert writable & os.O_ACCMODE == os.O_RDWR
        assert writable & os.O_DIRECT
        assert probe & os.O_ACCMODE == os.O_RDONLY
        assert probe & os.O_DIRECT
        with pytest.raises(ValueError, match="active writer"), open_cache_volume(policy, tmp_path, "a" * 64, "b" * 64):
            pytest.fail("another guest acquired the active volume")
    with open_cache_volume(policy, tmp_path, "a" * 64, "b" * 64):
        pass


@pytest.mark.parametrize("plan,image", [("c", "b"), ("a", "c")])
def test_cache_rejects_another_plan_or_image(tmp_path, cache_policy, plan, image):
    policy, _ = cache_policy
    with (pytest.raises(ValueError, match="does not authorize"),
          open_cache_volume(policy, tmp_path, plan * 64, image * 64)):
        pytest.fail("the scope was attached to an unapproved guest")


def test_cache_rejects_unreserved_or_aliased_volume(tmp_path, cache_policy):
    policy, volume = cache_policy
    alias = volume.with_suffix(".alias")
    os.link(volume, alias)
    with (pytest.raises(ValueError, match="preallocated, private"),
          open_cache_volume(policy, tmp_path, "a" * 64, "b" * 64)):
        pytest.fail("aliased disk accepted")
    alias.unlink()
    with volume.open("wb") as disk:
        disk.truncate(16 * 2**20)
    with (pytest.raises(ValueError, match="preallocated, private"),
          open_cache_volume(policy, tmp_path, "a" * 64, "b" * 64)):
        pytest.fail("sparse disk accepted")


@pytest.mark.parametrize("frontend", ["ninja", "make"])
def test_compiler_objects_survive_killing_build_and_removing_workspace(tmp_path, frontend):
    if not all(shutil.which(binary) for binary in ("ccache", "cc", frontend)):
        pytest.skip(f"Requires ccache, cc and {frontend}")
    env = {k: v for k, v in os.environ.items() if not k.startswith("CCACHE_")}
    root = tmp_path / "persistent"
    root.mkdir(mode=0o700)
    compiler = Path(shutil.which("cc")).resolve()
    with compiler.open("rb") as binary:
        toolchain_digest = hashlib.file_digest(binary, "sha256").hexdigest()
    units = 12
    object_files = [f"part-{n}.o" for n in range(units)]
    filenames = " ".join(object_files)
    first_half = " ".join(object_files[:units // 2])

    def populate(work: Path, *, block=False, header=1, flag="-O2"):
        work.mkdir()
        (work / "common.h").write_text(f"#define OFFSET {header}\n")
        for i in range(units):
            functions = "\n".join(f"int f{i}_{j}(int n) {{ return n * {j + 1} + OFFSET; }}"
                                  for j in range(500))
            (work / f"part-{i}.c").write_text(f'#include "common.h"\n{functions}\n')
        (work / "main.c").write_text("int main(void) { return 0; }\n")
        (work / "gate.sh").write_text(
            "touch reached\nexec sleep 30\n" if block else "touch reached\n"
        )
        if frontend == "ninja":
            (work / "build.ninja").write_text(
                f"rule compile\n  command = ccache cc {flag} -c $in -o $out\n"
                "rule gate\n  command = sh gate.sh\n"
                "rule link\n  command = cc $in main.c -o $out\n"
                f"build reached: gate {first_half}\n"
                + "".join(f"build part-{i}.o: compile part-{i}.c"
                          + (" || reached" if i >= units // 2 else "") + "\n"
                          for i in range(units))
                + f"build result: link {filenames}\ndefault result\n"
            )
        else:
            (work / "Makefile").write_text(
                f"result: {filenames} main.c\n\tcc $^ -o $@\n"
                f"%.o: %.c\n\tccache cc {flag} -c $< -o $@\n"
                f"reached: {first_half}\n\tsh gate.sh\n"
                f"{' '.join(object_files[units // 2:])}: | reached\n"
            )

    def run(work: Path, scope: str, digest=toolchain_digest):
        options = env | ccache_environment(root, scope, work, 64 * 2**20, digest)
        start = time.monotonic()
        subprocess.run([frontend, "-j2"], cwd=work, env=options,
                       check=True, timeout=30, capture_output=True)
        elapsed = time.monotonic() - start
        stats = subprocess.check_output(["ccache", "--print-stats"], text=True, env=options)
        return {key: int(value) for key, value in map(str.split, stats.splitlines())}, elapsed

    cold = tmp_path / "cold"
    populate(cold)
    cold_stats, cold_elapsed = run(cold, "cold")
    assert cold_stats["cache_miss"] == units

    aborted = tmp_path / "aborted"
    populate(aborted, block=True)
    options = env | ccache_environment(root, "repeat", aborted, 64 * 2**20, toolchain_digest)
    command = [frontend, "-j2"]
    with subprocess.Popen(command, cwd=aborted, env=options, start_new_session=True,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as build:
        try:
            deadline = time.monotonic() + 20
            while not (aborted / "reached").exists():
                assert build.poll() is None and time.monotonic() < deadline
                time.sleep(0.02)
            assert not (aborted / "result").exists()
        finally:
            with suppress(ProcessLookupError):
                os.killpg(build.pid, signal.SIGKILL)
    shutil.rmtree(aborted)

    resumed = tmp_path / "resumed"
    populate(resumed)
    stats, warm_elapsed = run(resumed, "repeat")
    hits = stats["direct_cache_hit"] + stats["preprocessed_cache_hit"]
    assert hits == units // 2
    assert stats["cache_miss"] == units
    assert (resumed / "result").read_bytes() == (cold / "result").read_bytes()
    print(f"{frontend}: recovered {hits}/{units} objects, cold {cold_elapsed:.3f}s, "
          f"resumed {warm_elapsed:.3f}s (local disk)")

    changed = tmp_path / "changed"
    populate(changed, header=2)
    invalidated, _ = run(changed, "repeat")
    assert invalidated["cache_miss"] == 2 * units
    assert (changed / "result").read_bytes() != (cold / "result").read_bytes()

    flags = tmp_path / "changed-flags"
    populate(flags, flag="-O0")
    invalidated, _ = run(flags, "repeat")
    assert invalidated["cache_miss"] == 3 * units

    compiler_scope = tmp_path / "changed-toolchain"
    populate(compiler_scope)
    invalidated, _ = run(compiler_scope, "repeat", digest="f" * 64)
    assert invalidated["cache_miss"] == 4 * units
