"""Run one Nix build in a virtual machine whose memory can outlive a Spot machine.

Everything lives in one directory on a volume that survives the machine: the
guest disk, the memory state and a marker for a complete save. The marker is
removed before the guest runs again, so old memory never meets a newer disk.
Without a usable marker the guest boots from its disk and Nix reuses every
derivation that had already finished there.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

MIB = 2**20
# EC2 announces a Spot interruption this long before it stops the machine.
NOTICE_SECONDS = 120
# Time within the notice that is not available for writing memory: noticing it,
# stopping the guest with its disk synchronised, and a margin for a slower disk.
DETECT_SECONDS, SETTLE_SECONDS, MARGIN_SECONDS = 5, 15, 20
# The slowest final write measured on EC2, where 29.3 s covered at least 2481 MiB.
FINAL_WRITE_MIB_PER_SECOND = 85
INTERRUPTED = 75  # EX_TEMPFAIL
DISK_FULL = 28  # ENOSPC
STATUS = re.compile(r"^done code=(\d+) result=(/nix/store/[\w+.?=-]+|-) imds=(blocked|reachable)$", re.MULTILINE)


class GuestGone(RuntimeError):
    pass


def say(message):
    print(f"[resume-vm] {message}", flush=True)


def save_budget_mib(rate=FINAL_WRITE_MIB_PER_SECOND):
    """Changed memory that can still be written after an interruption notice."""
    return int(rate * (NOTICE_SECONDS - DETECT_SECONDS - SETTLE_SECONDS - MARGIN_SECONDS))


def pending_mib(ram, seconds_since_sync, memory_mib):
    """Upper estimate of the memory that a save would still have to write.

    QEMU counts newly changed pages only when a pass ends, so the pages changed
    since then are estimated from the last measured rate.
    """
    changed = ram.get("dirty-pages-rate", 0) * ram.get("page-size", 4096) * seconds_since_sync
    return min(memory_mib, int((ram.get("remaining", 0) + changed) / MIB))


def sync(path):
    handle = os.open(path, os.O_RDONLY)
    try:
        os.fsync(handle)
    finally:
        os.close(handle)


def write_json(path, value):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value))
    sync(temporary)
    temporary.replace(path)
    sync(path.parent)


def read_json(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def qemu_version(qemu):
    command = [str(qemu / "bin/qemu-system-x86_64"), "--version"]
    return subprocess.run(command, check=True, capture_output=True, text=True).stdout.split("\n")[0]


def prepare(state, *, image, task, qemu, memory_mib, cpus, disk_gib, output_gib):
    """Create the guest files once. A directory with a configuration is kept."""
    config = read_json(state / "config.json")
    if config:
        return config
    state.mkdir(parents=True, exist_ok=True)
    for name in ("base.img", "disk.qcow2", "task.img", "output.img", "state.ram", "saved.json",
                 "booted", "console", "log", "status"):
        (state / name).unlink(missing_ok=True)
    subprocess.run(["cp", "--sparse=always", "--reflink=auto", str(image), str(state / "base.img")], check=True)
    (state / "base.img").chmod(0o600)
    subprocess.run([str(qemu / "bin/qemu-img"), "create", "-q", "-f", "qcow2", "-b", "base.img", "-F", "raw",
                    str(state / "disk.qcow2"), f"{disk_gib}G"], check=True)
    with tarfile.open(state / "task.img", "w") as archive:
        archive.add(task, arcname=".")
    # A raw disk needs whole sectors.
    with open(state / "task.img", "ab") as handle:
        handle.truncate((handle.tell() + MIB - 1) // MIB * MIB)
    with open(state / "output.img", "wb") as handle:
        handle.truncate(output_gib * 1024 * MIB)
    config = {"memory_mib": memory_mib, "cpus": cpus, "qemu": qemu_version(qemu)}
    for name in ("base.img", "disk.qcow2", "task.img", "output.img"):
        sync(state / name)
    write_json(state / "config.json", config)
    return config


def qemu_args(state, config, qemu, qmp, incoming):
    """The machine must be identical for the save and for the restore."""
    args = [
        str(qemu / "bin/qemu-system-x86_64"), "-machine", "q35,accel=kvm",
        # A fixed model lets another host of the same instance family continue.
        "-cpu", "Haswell-v4", "-smp", str(config["cpus"]), "-m", str(config["memory_mib"]),
        "-nographic", "-no-reboot", "-monitor", "none",
        "-chardev", f"file,id=console,path={state}/console,append=on", "-serial", "chardev:console",
        "-qmp", f"unix:{qmp},server=on,wait=off",
        "-netdev", "user,id=net", "-device", "virtio-net-pci,netdev=net",
        "-device", "virtio-serial-pci",
    ]
    for port in ("log", "status"):
        args += ["-chardev", f"file,id={port},path={state}/{port},append=on",
                 "-device", f"virtserialport,chardev={port},name={port}"]
    for name, kind in (("disk.qcow2", "qcow2"), ("task.img", "raw"), ("output.img", "raw")):
        args += ["-drive", f"file={state}/{name},if=virtio,format={kind},cache=none,aio=native,discard=unmap"]
    if incoming:
        args += ["-incoming", "defer"]
    return args


class Guest:
    """A QEMU process and its QMP connection."""

    def __init__(self, state, config, qemu, wrap, incoming, bandwidth):
        self.directory = tempfile.TemporaryDirectory(prefix="resume-", dir="/tmp")
        qmp = Path(self.directory.name) / "qmp"
        with open(state / "qemu.log", "a") as log:
            self.process = subprocess.Popen(
                [*wrap, *qemu_args(state, config, qemu, qmp, incoming)],
                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
            )
        link = socket.socket(socket.AF_UNIX)
        for attempt in range(300):
            try:
                link.connect(str(qmp))
                break
            except OSError:
                if self.process.poll() is not None or attempt == 299:
                    self.close()
                    raise GuestGone((state / "qemu.log").read_text()[-2000:]) from None
                time.sleep(0.1)
        self.stream = link.makefile("rw")
        self._read()
        self.command("qmp_capabilities")
        self.command("migrate-set-capabilities", capabilities=[
            {"capability": name, "state": True} for name in ("mapped-ram", "multifd")])
        self.command("migrate-set-parameters", **{"multifd-channels": 4, "direct-io": True})

    def _read(self):
        try:
            line = self.stream.readline()
        except OSError:
            line = ""
        if not line:
            raise GuestGone("the guest process closed its control connection")
        return json.loads(line)

    def command(self, verb, **arguments):
        try:
            self.stream.write(json.dumps({"execute": verb, "arguments": arguments}) + "\n")
            self.stream.flush()
        except OSError:
            raise GuestGone(f"the guest process ended before {verb}") from None
        while True:
            reply = self._read()
            if "return" in reply:
                return reply["return"]
            if "error" in reply:
                raise RuntimeError(f"{verb}: {reply['error']}")

    def running(self):
        return self.process.poll() is None

    def close(self):
        if self.running():
            self.process.kill()
        self.process.wait()
        self.directory.cleanup()


def start(state, config, qemu, wrap, bandwidth, make_guest=Guest):
    """Continue from memory when a complete save exists, otherwise boot the disk."""
    marker = state / "saved.json"
    if marker.exists():
        saved = read_json(marker)
        guest, restored = None, False
        try:
            if not saved or saved.get("config") != config or qemu_version(qemu) != config["qemu"]:
                raise RuntimeError("the saved memory belongs to another machine configuration")
            guest = make_guest(state, config, qemu, wrap, True, bandwidth)
            guest.command("migrate-incoming", uri=f"file:{state}/state.ram")
            while (info := guest.command("query-migrate")).get("status") not in ("completed", "failed"):
                time.sleep(0.1)
            if info["status"] != "completed":
                raise RuntimeError(f"restore failed: {info}")
            restored = True
        except RuntimeError as error:  # GuestGone included
            say(f"cannot continue from saved memory: {error}")
            if guest:
                guest.close()
        # The disk changes as soon as the guest runs. This memory is then stale.
        marker.unlink()
        sync(state)
        if restored:
            guest.command("cont")
            return guest, "memory"
    how = "disk" if (state / "booted").exists() else None
    (state / "booted").touch()
    return make_guest(state, config, qemu, wrap, False, bandwidth), how


def spot_notice(url):
    """True once the instance metadata announces an interruption."""
    try:
        token = urllib.request.urlopen(urllib.request.Request(
            f"{url}/latest/api/token", method="PUT",
            headers={"X-aws-ec2-metadata-token-ttl-seconds": "60"}), timeout=2).read().decode()
        urllib.request.urlopen(urllib.request.Request(
            f"{url}/latest/meta-data/spot/instance-action",
            headers={"X-aws-ec2-metadata-token": token}), timeout=2).read()
        return True
    except OSError:  # Includes the 404 returned until EC2 has decided to interrupt.
        return False


def follow(path, position):
    """Copy what the guest wrote since the last call to the worker log."""
    try:
        with open(path, "rb") as handle:
            handle.seek(position)
            data = handle.read()
    except OSError:
        return position
    if data:
        sys.stdout.flush()
        sys.stdout.buffer.write(data)
        sys.stdout.flush()
    return position + len(data)


def save(guest, state, config, copying):
    """Stop the guest, write the remaining memory and publish the marker.

    A status from an earlier restore also reads "completed", so only copying,
    a copy this process started, may already hold the memory.
    """
    began = time.monotonic()
    guest.command("stop")
    guest.command("migrate-set-parameters", **{"downtime-limit": 2000000, "max-bandwidth": 10240 * MIB})
    info = guest.command("query-migrate")
    if not copying or info.get("status") not in ("setup", "active", "device", "completed"):
        guest.command("migrate", uri=f"file:{state}/state.ram")
    while (info := guest.command("query-migrate"))["status"] not in ("completed", "failed", "cancelled"):
        time.sleep(0.1)
    if info["status"] != "completed":
        raise RuntimeError(f"save failed: {info}")
    guest.command("quit")
    guest.process.wait()
    for name in ("state.ram", "disk.qcow2", "output.img", "log", "status"):
        sync(state / name)
    seconds = round(time.monotonic() - began, 1)
    write_json(state / "saved.json", {"config": config, "seconds": seconds})
    return seconds


class MemoryCopy:
    """Keep a copy of the guest memory on disk and estimate what is still missing."""

    def __init__(self, guest, state, config, bandwidth):
        self.guest, self.uri, self.bandwidth = guest, f"file:{state}/state.ram", bandwidth
        self.memory_mib = config["memory_mib"]
        self.pending = config["memory_mib"]
        self.passes, self.synced, self.started, self.broken = 0, 0.0, False, False

    def step(self, now):
        if self.broken or not self.bandwidth:
            return
        info = self.guest.command("query-migrate")
        status, ram = info.get("status"), info.get("ram", {})
        if not self.started or status == "completed":
            if status == "completed":
                # Every page was written and QEMU paused the guest. Continue and copy again.
                self.guest.command("cont")
            # A tiny downtime target keeps the copy going while the guest runs.
            self.guest.command("migrate-set-parameters", **{
                "max-bandwidth": self.bandwidth * MIB, "downtime-limit": 1})
            self.guest.command("migrate", uri=self.uri)
            self.started, self.passes, self.synced = True, 0, now
        elif status in ("failed", "cancelled"):
            self.fail(info)
        elif status == "active":
            if ram.get("dirty-sync-count", 0) != self.passes:
                self.passes, self.synced = ram.get("dirty-sync-count", 0), now
            # Until the first pass ends, QEMU does not count the copied pages
            # that changed again, so nothing is known to be protected.
            self.pending = (self.memory_mib if self.passes < 2
                            else pending_mib(ram, now - self.synced, self.memory_mib))

    def fail(self, reason):
        """Protection is optional. Losing it must never stop the build."""
        say(f"memory copy stopped, the build continues without protection: {reason}")
        self.broken, self.pending = True, self.memory_mib


def watch(guest, state, config, notice, log_position, bandwidth, clock=time.monotonic, wait=time.sleep):
    """Run until the build ends or an interruption notice arrives."""
    budget = save_budget_mib()
    memory = MemoryCopy(guest, state, config, bandwidth)
    previous = reported = clock()
    checked, unprotected = None, 0.0

    def outcome(kind, **more):
        return {"outcome": kind, "unprotected_seconds": round(unprotected), **more}

    try:
        while guest.running():
            now = clock()
            if checked is None or now - checked >= 2:
                checked = now
                if notice():
                    say(f"interruption notice, about {memory.pending} MiB to write, budget {budget} MiB")
                    try:
                        seconds = save(guest, state, config, memory.started and not memory.broken)
                    except (OSError, RuntimeError) as error:
                        say(f"memory was not saved, the disk keeps finished derivations: {error}")
                        return outcome("unsaved", pending_mib=memory.pending)
                    say(f"saved in {seconds} s")
                    return outcome("saved", save_seconds=seconds, pending_mib=memory.pending)
            log_position = follow(state / "log", log_position)
            # QEMU pauses the guest instead of failing a write it cannot store.
            if guest.command("query-status").get("status") == "io-error":
                say("No space left on device on the state volume")
                return outcome("disk_full")
            try:
                memory.step(now)
            except GuestGone:
                raise
            except RuntimeError as error:
                memory.fail(error)
            if memory.pending > budget:
                unprotected += now - previous
            previous = now
            if now - reported >= 60:
                reported = now
                say(f"protected={str(memory.pending <= budget).lower()} pending_mib={memory.pending} "
                    f"budget_mib={budget} unprotected_seconds={round(unprotected)}")
            wait(1)
    except GuestGone as error:
        # Normal when the guest powers off between two commands.
        say(f"guest ended: {error}")
    follow(state / "log", log_position)
    return outcome("finished")


def build_status(state):
    try:
        found = STATUS.findall((state / "status").read_text(errors="replace").replace("\r", ""))
    except OSError:
        return None
    if not found:
        return None
    code, result, imds = found[-1]
    return {"code": int(code), "result": "" if result == "-" else result, "imds": imds}


def out_of_memory(state):
    """The guest kernel reports its OOM kills only on its own console."""
    try:
        return b"Out of memory: Killed process" in (state / "console").read_bytes()
    except OSError:
        return False


def run(args, make_guest=Guest):
    state, qemu = Path(args.state).resolve(), Path(args.qemu)
    config = prepare(state, image=args.image, task=args.task, qemu=qemu, memory_mib=args.memory_mib,
                     cpus=args.cpus, disk_gib=args.disk_gib, output_gib=args.output_gib)

    def notice():
        return Path(args.notice_file).exists() if args.notice_file else spot_notice(args.notice_url)

    position = (state / "log").stat().st_size if (state / "log").exists() else 0
    if not (state / "saved.json").exists():
        (state / "status").unlink(missing_ok=True)
    guest, resumed = start(state, config, qemu, args.wrap, args.bandwidth, make_guest)
    say(f"guest started, resumed={resumed or 'no'}, memory={config['memory_mib']} MiB, cpus={config['cpus']}")
    try:
        result = watch(guest, state, config, notice, position, args.bandwidth)
    finally:
        guest.close()
    result["resumed"] = resumed
    if result["outcome"] == "finished":
        status = build_status(state)
        if status is None:
            result["outcome"] = "lost"
        else:
            result.update(status)
            result["oom"] = out_of_memory(state)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--state", required=True, help="directory on the surviving volume")
    parser.add_argument("--image", required=True, help="raw guest image, copied on the first start")
    parser.add_argument("--task", required=True, help="directory handed to the guest on the first start")
    parser.add_argument("--qemu", required=True, help="QEMU installation prefix")
    parser.add_argument("--memory-mib", type=int, required=True)
    parser.add_argument("--cpus", type=int, required=True)
    parser.add_argument("--disk-gib", type=int, required=True)
    parser.add_argument("--output-gib", type=int, required=True)
    parser.add_argument("--bandwidth", type=int, default=125, help="MiB/s for the running memory copy, 0 writes memory only at the notice")
    parser.add_argument("--notice-url", default="http://169.254.169.254")
    parser.add_argument("--notice-file", help="for tests: the notice is the existence of this file")
    parser.add_argument("--result", required=True, help="where to write the outcome as JSON")
    parser.add_argument("wrap", nargs="*", help="command prefix for QEMU, after --")
    args = parser.parse_args(argv)
    outcome = run(args)
    write_json(Path(args.result).resolve(), outcome)
    say(json.dumps(outcome))
    if outcome["outcome"] in ("saved", "unsaved"):
        return INTERRUPTED
    if outcome["outcome"] == "disk_full":
        return DISK_FULL
    return 0 if outcome["outcome"] == "finished" else 1


if __name__ == "__main__":
    sys.exit(main())
