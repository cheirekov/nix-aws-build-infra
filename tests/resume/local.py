"""Interrupt the resume controller on a laptop and check the finished build.

Usage: local.py WORK_DIRECTORY NAME PLAN
WORK_DIRECTORY holds the links image and qemu. PLAN is a comma separated list of
interruptions: save:TEXT:COUNT sends the notice after TEXT appeared COUNT times
in the build log, kill:TEXT:COUNT kills the machine without any notice.
"""
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

work, name, plan = Path(sys.argv[1]).resolve(), sys.argv[2], sys.argv[3]
here = Path(__file__).resolve().parent
run = work / name
state, task, notice = run / "state", run / "task", run / "notice"
task.mkdir(parents=True)
(task / "source").mkdir()
shutil.copy(here / "project/flake.nix", task / "source/flake.nix")
(task / "installable").write_text(".#default")
(task / "flags").write_text("--no-write-lock-file\n--print-build-logs\n")
(task / "nix.conf").write_text("max-jobs = 1\ncores = 8\n")


def say(*items):
    print(time.strftime("%H:%M:%S"), *items, flush=True)


def seen(text):
    try:
        return (state / "log").read_bytes().count(text.encode())
    except OSError:
        return 0


steps = [step.split(":") for step in plan.split(",") if step]
started = time.time()
for attempt, step in enumerate([*steps, None], 1):
    notice.unlink(missing_ok=True)
    command = [sys.executable, "-B", str(here.parents[1] / "nix_aws/resume_vm.py"),
               "--state", str(state), "--image", str(work / "image/nixos.img"), "--task", str(task),
               "--qemu", str((work / "qemu").resolve()), "--memory-mib", "8192", "--cpus", "8",
               "--disk-gib", "40", "--output-gib", "8", "--notice-file", str(notice),
               "--result", str(run / f"result-{attempt}.json")]
    with open(run / f"controller-{attempt}.log", "w") as log:
        process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        say("attempt", attempt, "started", step or "to the end")
        while process.poll() is None:
            if step and seen(step[1]) >= int(step[2]):
                if step[0] == "save":
                    notice.touch()
                else:
                    os.killpg(process.pid, signal.SIGKILL)
                say("interrupted by", step[0], "after", round(time.time() - started), "s")
                step = None
            time.sleep(1)
    result = run / f"result-{attempt}.json"
    say("attempt", attempt, "exit", process.returncode, result.read_text() if result.exists() else "no result")
    if process.returncode == 0:
        break
record = json.loads(result.read_text())
store = run / "store"
with open(state / "output.img", "rb") as stream:
    subprocess.run(["nix-store", "--store", str(store), "--import"], stdin=stream, check=True,
                   stdout=subprocess.DEVNULL)
out = store / record["result"].lstrip("/")
say("total", round(time.time() - started), "s; result", record["result"])
say("vmlinux sha256", (out / "vmlinux.sha256").read_text().strip(), "first", (out / "first").read_text())
