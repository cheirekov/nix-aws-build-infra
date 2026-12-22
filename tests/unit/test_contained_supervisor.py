"""Run the host supervisor with a stub docker. No root, KVM or Docker is needed."""

import hashlib
import json
import os
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/run-contained-public-git.sh"
BLOCK_DEVICE = next((path for path in sorted(Path("/dev").glob("*")) if path.is_block_device()), None)
pytestmark = pytest.mark.skipif(
    BLOCK_DEVICE is None or not all(shutil.which(tool) for tool in ("bash", "jq", "flock", "python3", "df", "awk")),
    reason="Requires bash, jq, flock and a visible block device",
)
JOB = "a" * 64

DOCKER = r"""
containers=$LAB/containers
log() { printf '%s\n' "$*" >>"$LAB/events"; }
case "$1" in
  image) echo runtime-id ;;
  ps)
    for file in "$containers"/*; do
      name=${file##*/}
      if [[ -e "$file" && ("$*" == *'name=^/nix-pg- '* || "$*" == *"name=^/$name\$"*) ]]; then echo "$name"; fi
    done
    ;;
  stop | rm)
    for name in "$@"; do
      [[ "$name" == nix-pg-* ]] || continue
      kind=${name#nix-pg-}
      if [[ -e "$containers/$name" ]]; then
        log "$1 ${kind%-*}"
        kill "$(cat "$containers/$name")" 2>/dev/null
        rm -f "$containers/$name"
      else
        log "$1 missing ${kind%-*}"
      fi
    done
    ;;
  run)
    name=
    for value in "$@"; do [[ "$value" != nix-pg-* ]] || name=$value; done
    [[ -n "$name" ]] || { cat >/dev/null; exit 0; }
    work=$(echo "$LAB"/state/public-git-attempt.*)
    trap 'rm -f "$containers/$name"; exit 143' TERM
    case "$name" in
      *-broker-*)
        echo $$ >"$containers/$name"
        cp "$LAB/plan.json" "$work/control/plan.json"
        echo 1 >"$work/control/lease-deadline"
        until [[ -e "$work/control/completed" ]]; do sleep 1; done
        log "completed $(cat "$work/control/completed")"
        if [[ -e "$work/control/retention-enabled" ]]; then log "retention promised"; fi
        if [[ -e "$work/outcome.json" ]]; then log "outcome $(cat "$work/outcome.json")"; fi
        if [[ -e "$work/closure.export" ]]; then log "delivers $(cat "$work/closure.export")"; fi
        status=$(head -1 "$LAB/broker-status")
        sed -i 1d "$LAB/broker-status"
        ;;
      *-proxy-*)
        echo $$ >"$containers/$name"
        python3 -c 'import socket, sys; socket.socket(socket.AF_UNIX).bind(sys.argv[1])' "$work/egress/proxy.sock"
        while :; do sleep 1; done
        ;;
      *-build-*)
        log "guest started"
        if [[ -e "$LAB/late-container" ]]; then
          # The host check fails before Docker has registered the container.
          touch "$LAB/unhealthy"
          for ((i = 0; i < 100; i++)); do
            ! grep -q 'stop missing build' "$LAB/events" || break
            sleep 1
          done
        fi
        echo $$ >"$containers/$name"
        if [[ -e "$LAB/late-container" ]]; then for ((i = 0; i < 40; i++)); do sleep 1; done; fi
        status=$(cat "$LAB/build-status")
        [[ "$status" != 0 ]] || echo new-export >"$work/closure.export"
        log "guest finished"
        ;;
    esac
    rm -f "$containers/$name"
    exit "$status"
    ;;
esac
"""


class Lab:
    def __init__(self, path):
        self.path = path
        self.state = path / "state"
        self.runtime = self.state / "runtime"
        self.retained = self.state / ".public-git-retained"
        self.incoming = self.state / ".public-git-retained.new"
        for directory in (path / "bin", path / "containers", self.runtime / "code/nix_aws", self.state / "cache"):
            directory.mkdir(parents=True)
        self.tool("docker", DOCKER)
        self.tool("systemctl", 'case "$1" in is-active) [[ ! -e "$LAB/unhealthy" ]] ;; show) echo 42 ;; esac')
        self.tool("findmnt", f'case "$*" in *SOURCE*) echo "1:1 {BLOCK_DEVICE}" ;; *) echo 1:1 ;; esac')
        # Run every wait ten times faster.
        self.tool("sleep", f'exec {shutil.which("sleep")} "$(awk -v n="$1" \'BEGIN {{print n / 10}}\')"')
        shutil.copy(SCRIPT, self.runtime / "supervisor.sh")
        self.prepare("true")
        (self.runtime / "guest.raw").write_text("image")
        (self.runtime / "cache-policy.json").write_text("{}")
        (self.runtime / "host.json").write_text(json.dumps({
            "runtime": "runtime", "runtime_id": "runtime-id", "python": "python3", "qemu_bin": "/qemu",
            "guest_sha256": "0" * 64, "compiler_cache_directory": str(self.state / "cache"),
            "protect_services": ["database"], "lease_seconds": 600, "credential_directory": "/auth",
            "egress_hosts": ["cache.example.org"], "egress_bytes": 1000,
        }))
        (self.runtime / "profile.json").write_text(json.dumps({
            "limits": {"cpus": 1, "memory_mib": 600, "disk_bytes": 10**7, "io_bytes_per_second": 1000,
                       "max_tasks": 10, "timeout_seconds": 60, "reserve_disk_bytes": 1000},
            "minimum_available_mib": 1, "guest_memory_mib": 200, "guest_disk_bytes": 10**6,
            "output": {"max_bytes": 4096},
        }))
        plan = json.dumps({"store_path": "/nix/store/result"})
        (path / "plan.json").write_text(plan)
        self.plan_sha = hashlib.sha256(plan.encode()).hexdigest()
        (path / "build-status").write_text("0")
        self.broker(0)

    def tool(self, name, body):
        file = self.path / "bin" / name
        file.write_text(f"#!{shutil.which('bash')}\n{body}\n")
        file.chmod(0o755)

    def prepare(self, body):
        (self.runtime / "prepare-compiler-cache.sh").write_text(body + "\n")

    def broker(self, *statuses):
        (self.path / "broker-status").write_text("".join(f"{status}\n" for status in statuses))

    def start(self, *mode):
        (self.path / "events").write_text("")
        env = os.environ | {"LAB": str(self.path), "PATH": f"{self.path / 'bin'}:{os.environ['PATH']}"}
        with (self.path / "output").open("w") as output:
            return subprocess.Popen(
                ["bash", self.runtime / "supervisor.sh", *mode, self.runtime, JOB, self.state],
                env=env, stdout=output, stderr=subprocess.STDOUT, start_new_session=True,
            )

    def run(self, *mode):
        process = self.start(*mode or ("--attempt",))
        try:
            return process.wait(timeout=40)
        finally:
            self.kill(process)

    def kill(self, process):
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()

    @property
    def events(self):
        return (self.path / "events").read_text().splitlines()

    def keep(self, directory, plan_sha, content):
        directory.mkdir(mode=0o700)
        if plan_sha is not None:
            (directory / "plan-sha").write_text(plan_sha + "\n")
        if content is not None:
            (directory / "closure.export").write_text(content + "\n")

    def kept(self):
        return ((self.retained / "plan-sha").read_text().strip(),
                (self.retained / "closure.export").read_text().strip())


@pytest.fixture
def lab():
    # The proxy socket path must stay below the Unix limit of about 108 bytes.
    with tempfile.TemporaryDirectory(prefix="nix-aws-", dir="/tmp") as directory:
        yield Lab(Path(directory))


def test_service_failure_during_cache_preparation_prevents_the_guest(lab):
    lab.prepare('touch "$LAB/unhealthy"\n'
                'until grep -q "stop missing build" "$LAB/events"; do sleep 1; done')
    assert lab.run() == 1
    assert "guest started" not in lab.events
    assert "completed failed" in lab.events
    assert any(event.startswith("outcome") and "host_pressure" in event for event in lab.events)


def test_monitor_stops_a_container_that_appears_after_the_host_check_failed(lab):
    (lab.path / "late-container").touch()
    assert lab.run() == 1
    assert "stop build" in lab.events
    assert "guest finished" not in lab.events


def test_requeued_job_retries_at_once_and_delivers_the_kept_export(lab):
    lab.broker(75, 0)
    process = lab.start()
    try:
        assert process.wait(timeout=40) == 0, (lab.path / "output").read_text()
    finally:
        lab.kill(process)
    assert lab.events.count("guest started") == 1
    assert lab.events.count("delivers new-export") == 2
    assert not lab.retained.exists() and not lab.incoming.exists()


@pytest.mark.parametrize("delivered", [True, False])
def test_newer_export_replaces_the_older_one_only_after_failed_delivery(lab, delivered):
    lab.keep(lab.retained, "b" * 64, "old-export")
    lab.broker(0 if delivered else 1)
    assert lab.run() == (0 if delivered else 1)
    assert "retention promised" in lab.events
    assert lab.kept() == (("b" * 64, "old-export") if delivered else (lab.plan_sha, "new-export"))
    assert not lab.incoming.exists()


@pytest.mark.parametrize("problem", ["build", "storage"])
def test_delivery_retry_is_not_promised_without_a_kept_export(lab, problem):
    if problem == "build":
        (lab.path / "build-status").write_text("1")
    else:
        lab.tool("ln", "exit 1")
    lab.broker(1)
    assert lab.run() == 1
    assert "guest finished" in lab.events
    assert "retention promised" not in lab.events
    assert not lab.retained.exists()


@pytest.mark.parametrize("plan_sha,content", [(None, "old-export"), ("b" * 64, None)])
def test_partly_removed_export_does_not_block_the_worker(lab, plan_sha, content):
    lab.keep(lab.retained, plan_sha, content)
    if content is not None:
        os.utime(lab.retained / "closure.export", (1, 1))
    lab.broker(1)
    assert lab.run() == 1
    assert "guest finished" in lab.events, (lab.path / "output").read_text()
    assert lab.kept() == (lab.plan_sha, "new-export")


def test_export_of_a_killed_delivery_is_used_without_a_guest(lab):
    lab.keep(lab.retained, "b" * 64, "old-export")
    lab.keep(lab.incoming, lab.plan_sha, "finished-export")
    assert lab.run() == 0
    assert "guest started" not in lab.events
    assert "delivers finished-export" in lab.events
    assert not lab.retained.exists() and not lab.incoming.exists()


def test_stop_request_interrupts_cache_preparation(lab):
    lab.prepare("trap 'echo \"preparation stopped\" >>\"$LAB/events\"; exit 143' TERM\n"
                'touch "$LAB/preparing"\nsleep 200 &\nwait "$!"')
    process = lab.start("--attempt")
    try:
        until = time.monotonic() + 20
        while not (lab.path / "preparing").exists() and time.monotonic() < until:
            time.sleep(0.05)
        process.terminate()
        assert process.wait(timeout=8) == 143
    finally:
        lab.kill(process)
    # The broker may confirm the stop only after the disk work has ended.
    assert lab.events.index("preparation stopped") < lab.events.index("completed failed")
    assert "guest started" not in lab.events
