import json
from concurrent.futures import ThreadPoolExecutor
from io import StringIO

from nix_aws import worker_onboarding as worker
from nix_aws.cli import parser, run


def test_diagnostics_keep_host_in_observe_when_checks_are_incomplete(tmp_path, monkeypatch):
    proc = tmp_path / "proc"
    group = tmp_path / "cgroups/user.slice"
    group.mkdir(parents=True)
    (proc / "self").mkdir(parents=True)
    (proc / "pressure").mkdir()
    (proc / "self/cgroup").write_text("0::/user.slice\n")
    (proc / "self/mountinfo").write_text(
        f"1 0 8:1 / / rw - ext4 /dev/root rw,usrquota\n"
        f"2 1 8:2 / {tmp_path} rw - xfs /dev/workspace rw,prjquota\n"
    )
    (proc / "pressure/cpu").write_text("some avg10=0.00\n")
    (group / "cgroup.controllers").write_text("cpu memory")
    monkeypatch.setattr(worker.platform, "system", lambda: "Linux")
    monkeypatch.setattr(worker.platform, "machine", lambda: "aarch64")
    result = worker.diagnose(
        tmp_path, ["http://example.test"], proc=proc, cgroups=group.parent, kvm=tmp_path / "missing",
    )
    assert result["system"] == "aarch64-linux"
    assert result["mode"] == "observe"
    assert result["cgroup_controllers"] == ["cpu", "memory"]
    assert result["disk_quota"] == "unverified"
    assert result["quota_mount_options"] == ["prjquota"]
    assert "endpoint_probe_failed" in result["blockers"]
    assert "psi_unavailable" in result["blockers"]
    assert "cgroup_controllers_unavailable" in result["blockers"]
    assert "kvm_access_unavailable" in result["blockers"]
    assert "fixture_architecture_unavailable" in result["blockers"]
    assert "unsupported_system" not in result["blockers"]


def test_invitation_expiry_scope_and_atomic_redeem(tmp_path, monkeypatch):
    ledger = tmp_path / "invites.sqlite"
    monkeypatch.setattr(worker.time, "time", lambda: 10_000)
    ticket = worker.create_invitation(ledger, "host-a")
    expired = worker.create_invitation(ledger, "host-a", expires_in=1)
    assert ticket.encode() not in ledger.read_bytes()
    monkeypatch.setattr(worker.time, "time", lambda: 10_001)
    assert not worker.redeem_invitation(ledger, "host-b", ticket)
    assert not worker.redeem_invitation(ledger, "host-a", expired)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: worker.redeem_invitation(ledger, "host-a", ticket), range(2)))
    assert sorted(results) == [False, True]


def test_local_onboarding_cli(tmp_path, monkeypatch, capsys):
    opts = ["--ledger", str(tmp_path / "ledger"), "--host", "host-a"]
    assert run(parser().parse_args(["worker", "invite-local", *opts])) == 0
    ticket = json.loads(capsys.readouterr().out)["ticket"]
    monkeypatch.setattr("sys.stdin", StringIO(ticket + "\n"))
    assert run(parser().parse_args(["worker", "redeem-local", *opts])) == 0
    assert json.loads(capsys.readouterr().out) == {"accepted": True, "mode": "observe"}


def test_observe_reports_hybrid_host_and_missing_vm_runtime(tmp_path, monkeypatch):
    proc = tmp_path / "proc"
    (proc / "self").mkdir(parents=True)
    (proc / "self/cgroup").write_text(
        "4:pids:/user.slice\n3:memory:/user.slice\n0::/user.slice\n"
    )
    cgroups = tmp_path / "cgroups"
    (cgroups / "memory").mkdir(parents=True)
    monkeypatch.setattr(worker.platform, "system", lambda: "Linux")
    monkeypatch.setattr(worker.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(worker.shutil, "which", lambda binary: (
        "/usr/bin/systemd-run" if binary == "systemd-run" else None
    ))
    result = worker.diagnose(tmp_path, [], proc=proc, cgroups=cgroups, kvm=tmp_path / "absent")
    assert result["system"] == "x86_64-linux"
    assert result["mode"] == "observe"
    assert result["cgroup_hierarchy"] == "hybrid"
    assert result["swap_limit_visible"] is False
    assert result["executors"][1]["swap_control"] == "locked_memory_probe_required"
    assert result["executors"][1]["available"] is False
    assert "unsupported_cgroup_hierarchy" in result["blockers"]
    assert "legacy_swap_limit_unavailable" in result["blockers"]
    assert "qemu_unavailable" in result["blockers"]
    assert "systemd_run_unavailable" not in result["blockers"]

    (proc / "self/cgroup").write_text("0::/user.slice\n")
    (cgroups / "user.slice").mkdir()
    (cgroups / "user.slice/memory.swap.max").write_text("0")
    result = worker.diagnose(tmp_path, [], proc=proc, cgroups=cgroups, kvm=tmp_path / "absent")
    assert result["cgroup_hierarchy"] == "v2"
    assert result["swap_limit_visible"] is True
    assert "unsupported_cgroup_hierarchy" not in result["blockers"]


def test_legacy_mount_resolution_uses_membership_and_mount_root(tmp_path):
    from nix_aws.worker_capabilities import legacy_groups, memberships

    info = (
        f"36 31 0:32 /docker {tmp_path}/mem rw - cgroup cgroup rw,memory\n"
        f"37 31 0:33 / {tmp_path}/cpu rw - cgroup cgroup rw,cpu,cpuacct\n"
    )
    member = memberships("0::/\n3:memory:/docker/w\n4:cpu,cpuacct:/workers/w\n")
    assert legacy_groups(member, info) == {
        "memory": tmp_path / "mem/w",
        "cpu": tmp_path / "cpu/workers/w",
    }
