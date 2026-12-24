import json
from pathlib import Path

import pytest

from nix_aws import resume_vm

CONFIG = {"memory_mib": 4096, "cpus": 4, "qemu": "QEMU emulator version 11"}
QEMU = Path("/qemu")


class FakeGuest:
    """Answers the QMP commands and records their order."""

    def __init__(self, state, incoming=False, statuses=(), polls=10):
        self.state, self.incoming, self.commands = state, incoming, []
        self.statuses, self.polls, self.closed = list(statuses), polls, False
        self.process = self

    def command(self, verb, **arguments):
        self.commands.append(verb)
        if verb == "cont":
            # Old memory must be unusable before the guest can change its disk.
            assert not (self.state / "saved.json").exists()
        if verb == "query-migrate":
            return self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        return {}

    def running(self):
        self.polls -= 1
        return self.polls >= 0 and "quit" not in self.commands

    def wait(self):
        pass

    def close(self):
        self.closed = True


@pytest.fixture(autouse=True)
def version(monkeypatch):
    monkeypatch.setattr(resume_vm, "qemu_version", lambda _qemu: CONFIG["qemu"])


def maker(made, **behaviour):
    def make(state, config, qemu, wrap, incoming, bandwidth):
        guest = FakeGuest(state, incoming, **behaviour)
        made.append(guest)
        return guest
    return make


def saved_state(tmp_path, config=CONFIG):
    (tmp_path / "saved.json").write_text(json.dumps({"config": config}))
    (tmp_path / "booted").touch()


def test_budget_leaves_room_inside_the_notice():
    assert resume_vm.save_budget_mib() == 85 * 80
    assert resume_vm.save_budget_mib(100) < 100 * resume_vm.NOTICE_SECONDS


def test_pending_counts_pages_changed_since_the_last_pass_and_stays_within_memory():
    ram = {"remaining": 100 * 2**20, "dirty-pages-rate": 25600, "page-size": 4096}
    assert resume_vm.pending_mib(ram, 0, 4096) == 100
    assert resume_vm.pending_mib(ram, 3, 4096) == 400
    assert resume_vm.pending_mib(ram, 1000, 4096) == 4096


def test_complete_save_is_continued_once(tmp_path):
    saved_state(tmp_path)
    made = []
    guest, how = resume_vm.start(tmp_path, CONFIG, QEMU, [], 100,
                                 maker(made, statuses=[{"status": "completed"}]))
    assert how == "memory" and guest.incoming
    assert guest.commands == ["migrate-incoming", "query-migrate", "cont"]
    assert not (tmp_path / "saved.json").exists()


@pytest.mark.parametrize("marker_config,status", [
    (CONFIG | {"memory_mib": 8192}, "completed"),
    (CONFIG, "failed"),
])
def test_unusable_memory_boots_the_disk_instead(tmp_path, marker_config, status):
    saved_state(tmp_path, marker_config)
    made = []
    guest, how = resume_vm.start(tmp_path, CONFIG, QEMU, [], 100, maker(made, statuses=[{"status": status}]))
    assert how == "disk" and not guest.incoming
    assert all(other.closed for other in made if other is not guest)
    assert not (tmp_path / "saved.json").exists()


def test_first_boot_is_not_reported_as_a_resume(tmp_path):
    guest, how = resume_vm.start(tmp_path, CONFIG, QEMU, [], 100, maker([]))
    assert how is None and not guest.incoming


def run_watch(tmp_path, guest, notice):
    clock = iter(range(1000))
    for name in ("state.ram", "disk.qcow2", "output.img", "log", "status"):
        (tmp_path / name).touch()
    return resume_vm.watch(guest, tmp_path, CONFIG, notice, 0, 100,
                           clock=lambda: next(clock), wait=lambda _s: None)


def test_notice_saves_memory_and_publishes_the_marker_last(tmp_path):
    guest = FakeGuest(tmp_path, statuses=[
        {"status": None}, {"status": "active", "ram": {"remaining": 0}}, {"status": "completed"}])
    notices = iter([False, True])
    result = run_watch(tmp_path, guest, lambda: next(notices))
    assert result["outcome"] == "saved"
    assert guest.commands.index("stop") < guest.commands.index("quit")
    assert json.loads((tmp_path / "saved.json").read_text())["config"] == CONFIG


def test_failed_save_leaves_no_marker(tmp_path):
    guest = FakeGuest(tmp_path, statuses=[{"status": "failed"}])
    result = run_watch(tmp_path, guest, lambda: True)
    assert result["outcome"] == "unsaved"
    assert not (tmp_path / "saved.json").exists()


def test_broken_copy_does_not_stop_the_build(tmp_path):
    guest = FakeGuest(tmp_path, statuses=[{"status": None}, {"status": "failed"}], polls=5)
    result = run_watch(tmp_path, guest, lambda: False)
    assert result["outcome"] == "finished" and result["unprotected_seconds"] == 0
    assert guest.commands.count("migrate") == 1 and "stop" not in guest.commands


def test_nothing_counts_as_protected_before_the_first_pass_ends(tmp_path):
    active = {"status": "active", "ram": {"remaining": 0, "dirty-sync-count": 1}}
    memory = resume_vm.MemoryCopy(FakeGuest(tmp_path, statuses=[active]), tmp_path, CONFIG, 100)
    memory.step(0)
    memory.step(1)
    assert memory.pending == CONFIG["memory_mib"]
    active["ram"]["dirty-sync-count"] = 2
    memory.step(2)
    assert memory.pending == 0


def test_a_full_state_volume_ends_the_attempt_instead_of_pausing_forever(tmp_path):
    class Full(FakeGuest):
        def command(self, verb, **arguments):
            if verb == "query-status":
                return {"status": "io-error"}
            return super().command(verb, **arguments)

    guest = Full(tmp_path, statuses=[{"status": None}])
    assert run_watch(tmp_path, guest, lambda: False)["outcome"] == "disk_full"


def test_without_a_running_copy_the_notice_writes_all_memory(tmp_path):
    guest = FakeGuest(tmp_path, statuses=[{"status": None}, {"status": "completed"}])
    memory = resume_vm.MemoryCopy(guest, tmp_path, CONFIG, 0)
    memory.step(0)
    assert not guest.commands and memory.pending == CONFIG["memory_mib"]
    for name in ("state.ram", "disk.qcow2", "output.img", "log", "status"):
        (tmp_path / name).touch()
    resume_vm.save(guest, tmp_path, CONFIG, memory.started)
    assert guest.commands.index("stop") < guest.commands.index("migrate") < guest.commands.index("quit")


def test_a_notice_right_after_a_restore_never_reuses_the_old_memory(tmp_path):
    # QEMU keeps reporting the finished incoming migration until a new one starts.
    guest = FakeGuest(tmp_path, statuses=[{"status": "completed"}])
    result = run_watch(tmp_path, guest, lambda: True)
    assert result["outcome"] == "saved"
    assert guest.commands.index("stop") < guest.commands.index("migrate") < guest.commands.index("quit")


def test_a_refused_copy_command_leaves_the_build_running(tmp_path):
    class Refusing(FakeGuest):
        def command(self, verb, **arguments):
            if verb == "migrate":
                raise RuntimeError("no space left")
            return super().command(verb, **arguments)

    guest = Refusing(tmp_path, statuses=[{"status": None}], polls=3)
    result = run_watch(tmp_path, guest, lambda: False)
    assert result["outcome"] == "finished" and "quit" not in guest.commands


def test_a_copy_that_converges_continues_the_guest_and_starts_again(tmp_path):
    guest = FakeGuest(tmp_path, statuses=[{"status": None}, {"status": "completed"}], polls=2)
    run_watch(tmp_path, guest, lambda: False)
    assert guest.commands.index("cont") > guest.commands.index("migrate")
    assert guest.commands.count("migrate") == 2


def test_status_takes_the_last_complete_line(tmp_path):
    (tmp_path / "status").write_text(
        "done code=1 result=- imds=blocked\ndone code=0 result=/nix/store/abc-x-1.0 imds=blocked\n")
    assert resume_vm.build_status(tmp_path) == {"code": 0, "result": "/nix/store/abc-x-1.0", "imds": "blocked"}
    (tmp_path / "status").write_text("done code=0 result=/etc/passwd imds=blocked\n")
    assert resume_vm.build_status(tmp_path) is None


def test_restore_uses_the_same_machine_as_the_save():
    args = resume_vm.qemu_args(Path("/s"), CONFIG, QEMU, "/q", False)
    assert resume_vm.qemu_args(Path("/s"), CONFIG, QEMU, "/q", True) == [*args, "-incoming", "defer"]
