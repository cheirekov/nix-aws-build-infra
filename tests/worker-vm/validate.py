"""Runs inside the disposable NixOS test host as the worker account."""

import hashlib
import os
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from nix_aws.worker_health import HealthThresholds, ProcHostHealth
from nix_aws.worker_vm import OfflineBuild, VmLimits, run_local_vm


class Health(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(204)
        self.end_headers()

    def log_message(self, *_):
        pass


def main(source: Path, pinned_hash: Path, workspace: Path, bash: str) -> None:
    limit = 16 * 2**20
    uses = []
    built = False
    measured = None
    serial = workspace / "guest-serial.log"

    def local_health():
        start = time.monotonic()
        with urllib.request.urlopen(f"http://127.0.0.1:{service.server_port}", timeout=1) as response:
            assert response.status == 204
        return time.monotonic() - start

    def service_healthy():
        uses.append(local_health())
        return uses[-1] <= 0.5

    host_health = ProcHostHealth(workspace, HealthThresholds(
        reserve_memory_bytes=512 * 2**20, critical_memory_bytes=256 * 2**20,
        reserve_disk_bytes=2**30, max_swap_pages_per_second=0, max_sample_age_seconds=60,
    ), (service_healthy,))

    def sample():
        nonlocal built, measured
        protection = host_health()
        units = subprocess.check_output(
            ["systemctl", "--user", "list-units", "nix-build-vm-*.service",
             "--state=running", "--no-legend", "--plain"],
            text=True,
        ).splitlines()
        if units:
            unit = units[0].split()[0]
            group = subprocess.check_output(
                ["systemctl", "--user", "show", unit, "-p", "ControlGroup", "--value"], text=True,
            ).strip()
            measured = Path("/sys/fs/cgroup" + group)
            assert (measured / "cpu.max").read_text().split() == ["100000", "100000"]
            assert int((measured / "memory.max").read_text()) == 1536 * 2**20
            assert (measured / "memory.swap.max").read_text().strip() == "0"
            assert (measured / "pids.max").read_text().strip() == "64"
            assert f"rbps={limit} wbps={limit}" in (measured / "io.max").read_text()
            log = serial.read_text(errors="replace") if serial.exists() else ""
            if "C1_NIX_BUILD_OK" in log:
                counters = (measured / "io.stat").read_text()
                assert "rbytes=" in counters and "wbytes=" in counters
                built = True
        return protection

    with ThreadingHTTPServer(("127.0.0.1", 0), Health) as service:
        thread = threading.Thread(target=service.serve_forever, daemon=True)
        thread.start()
        try:
            baseline = max(local_health() for _ in range(5))
            profile = VmLimits(
                cpus=1, memory_mib=1536, disk_bytes=7 * 2**30, io_bytes_per_second=limit,
                max_tasks=64, timeout_seconds=420, reserve_disk_bytes=2**30,
            )
            pin = pinned_hash.read_text().strip()
            use_kvm = os.access("/dev/kvm", os.R_OK | os.W_OK)
            result = run_local_vm(source, pin, workspace, profile, sample, lambda: not built,
                                  use_kvm=use_kvm, serial_log=serial)
            assert result == 2, (
                f"worker exited with {result}\n"
                + (serial.read_text(errors="replace")[-4000:] if serial.exists() else "no boot log")
            )
            assert measured and not measured.exists()
            assert not list(workspace.glob("nix-build-vm-*"))
            assert built
            assert max(uses) <= 0.5
            print(f"C1 offline build and cleanup passed; "
                  f"baseline {baseline:.3f}s, loaded {max(uses):.3f}s")
            for name in ("package", "system"):
                serial.unlink(missing_ok=True)
                expected = f"{name}-{uuid.uuid4().hex}"
                expression = workspace / "request.nix"
                expression.write_text(f'''
derivation {{
  name = "{name}";
  system = "x86_64-linux";
  builder = builtins.storePath "{bash}" + "/bin/bash";
  args = [ "-c" "printf {expected} > $out" ];
}}
''')
                out = workspace / "result.nar"
                restored = workspace / "restored"
                output_path = subprocess.check_output(
                    ["nix", "--extra-experimental-features", "nix-command", "eval", "--offline",
                     "--raw", "--file", str(expression), "outPath"],
                    text=True,
                )
                request = OfflineBuild(expression, hashlib.sha256(expression.read_bytes()).hexdigest(),
                                       out, 2**20, output_path)
                deadline = time.monotonic() + 180
                result = run_local_vm(source, pin, workspace, profile, host_health,
                                      lambda end=deadline: time.monotonic() < end, use_kvm=use_kvm,
                                      serial_log=serial, lease_deadline=lambda end=deadline: end,
                                      build=request)
                assert result == 0, serial.read_text(errors="replace")[-4000:]
                with out.open("rb") as nar:
                    subprocess.run(["nix-store", "--restore", str(restored)], stdin=nar, check=True)
                assert restored.read_text() == expected
                print(f"D4 exported and verified NAR for caller-supplied {name} expression")
                out.unlink()
                restored.unlink()
                expression.unlink()
        finally:
            serial.unlink(missing_ok=True)
            service.shutdown()
            thread.join(timeout=3)


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4])
