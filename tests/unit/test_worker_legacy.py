import pytest

from nix_aws.worker_legacy import verify_v1_limits


def test_legacy_readback_checks_membership_and_exact_backing_device(tmp_path):
    proc = tmp_path / "proc"
    (proc / "self").mkdir(parents=True)
    mountlines, memberships = [], []
    files = {
        "cpu": {"cpu.cfs_quota_us": "100000", "cpu.cfs_period_us": "100000"},
        "memory": {"memory.limit_in_bytes": str(1024 * 2**20)},
        "pids": {"pids.max": "64"},
        "blkio": {
            "blkio.throttle.read_bps_device": "253:0 8388608",
            "blkio.throttle.write_bps_device": "253:0 8388608",
        },
    }
    for i, (controller, content) in enumerate(files.items(), start=1):
        mount = tmp_path / controller
        mount.mkdir()
        mountlines.append(f"{i} 0 0:{i} /docker/task {mount} ro - cgroup cgroup rw,{controller}")
        memberships.append(f"{i}:{controller}:/docker/task")
        for file, value in (content | {"cgroup.procs": "42\n"}).items():
            (mount / file).write_text(value)
    (proc / "self/cgroup").write_text("\n".join(memberships))
    (proc / "self/mountinfo").write_text("\n".join(mountlines))
    options = {"cpus": 1, "memory_bytes": 1024 * 2**20, "tasks": 64,
               "io_bps": 8388608, "proc": proc, "pid": 42}
    report = verify_v1_limits(device="253:0", **options)
    assert report["io_bps"] == {"read": 8388608, "write": 8388608}
    assert report["memory_lock"] == "unverified"
    with pytest.raises(ValueError, match="bandwidth"):
        verify_v1_limits(device="253:1", **options)
    (tmp_path / "cpu/cpu.cfs_quota_us").write_text("-1")
    with pytest.raises(ValueError, match="quota"):
        verify_v1_limits(device="253:0", **options)
    (tmp_path / "pids/cgroup.procs").write_text("7\n")
    with pytest.raises(ValueError, match="pids cgroup"):
        verify_v1_limits(device="253:0", **options)
