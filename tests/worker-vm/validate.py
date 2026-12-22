"""Runs inside the disposable NixOS test host as the worker account."""

import hashlib
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from nix_aws.worker_bundle import prepare_inputs
from nix_aws.worker_health import HealthThresholds, ProcHostHealth
from nix_aws.worker_publish import _nix, has_verified_closure, publish_trusted_closure
from nix_aws.worker_vm import OfflineBuild, VmLimits, run_local_vm


class Health(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(204)
        self.end_headers()

    def log_message(self, *_):
        pass


def build_git_closure(source, pin, workspace, profile, host_health, use_kvm, serial, bash):
    with tempfile.TemporaryDirectory(dir=workspace) as directory:
        scratch = Path(directory)
        repo = scratch / "source"
        repo.mkdir()
        (repo / "flake.nix").write_text("""
{
  outputs = { self }: let
    mk = attrs: derivation ({
      system = "x86_64-linux";
      builder = builtins.appendContext "@BASH@/bin/bash" { "@BASH@".path = true; };
    } // attrs);
    dep = mk {
      name = "project-data";
      src = ./input.txt;
      args = [ "-c" ''IFS= read -r line < "$src"; printf '%s\\n' "$line" > "$out"'' ];
    };
  in {
    packages.x86_64-linux.report = mk {
      name = "report";
      dependency = dep;
      args = [ "-c" ''printf '%s\\n' "$dependency" > "$out"'' ];
    };
  };
}
""".replace("@BASH@", bash))
        expected = f"committed-input-{uuid.uuid4().hex}\n"
        (repo / "input.txt").write_text(expected)
        git = ["git", "-C", str(repo), "-c", "user.name=Worker fixture", "-c", "user.email=fixture@example.invalid"]
        subprocess.run([*git, "init", "-q"], check=True)
        subprocess.run([*git, "add", "flake.nix", "input.txt"], check=True)
        subprocess.run([*git, "commit", "-qm", "Pin test source"], check=True)
        commit = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
        (repo / "input.txt").write_text("uncommitted source should be ignored\n")
        bundle = scratch / "bundle"
        plan = prepare_inputs(repo, commit, "packages.x86_64-linux.report", "x86_64-linux", bundle, 64 * 2**20)
        request = bundle / "plan.json"
        archive = scratch / "result.export"
        build = OfflineBuild(request, hashlib.sha256(request.read_bytes()).hexdigest(), archive,
                             8 * 2**20, plan["store_path"], inputs=bundle / "inputs.export")
        secret = scratch / "secret"
        secret.touch(mode=0o600)
        secret.write_text(_nix("key", "generate-secret", "--key-name", "closure-fixture") + "\n")
        with secret.open("rb") as key:
            public = _nix("key", "convert-secret-to-public", stdin=key)
        cache = scratch / "cache"
        cache.mkdir()
        assert not has_verified_closure(cache.as_uri(), plan["store_path"], public)
        serial.unlink(missing_ok=True)
        deadline = time.monotonic() + 180
        result = run_local_vm(source, pin, workspace, profile, host_health,
                              lambda: time.monotonic() < deadline, use_kvm=use_kvm,
                              serial_log=serial, lease_deadline=lambda: deadline, build=build)
        assert result == 0, serial.read_text(errors="replace")[-4000:]
        root = publish_trusted_closure(plan, archive, 8 * 2**20, cache, secret, public)
        clean = scratch / "clean"
        _nix("--option", "trusted-public-keys", public, "copy", "--from", cache.as_uri(),
             "--to", f"local?root={clean}", root)
        reference = (clean / root.lstrip("/")).read_text().strip()
        assert reference != root and (clean / reference.lstrip("/")).read_text() == expected
        repeat = scratch / "repeat"
        replay = prepare_inputs(repo, commit, "packages.x86_64-linux.report", "x86_64-linux", repeat, 64 * 2**20,
                                cache_probe=lambda path: has_verified_closure(cache.as_uri(), path, public))
        assert replay["state"] == "cache-hit" and replay["store_path"] == root and not repeat.exists()
        print("D4/D5 Git commit built offline and restored with its dependency from signed cache")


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
        # The test runner can fall back to software emulation. The image
        # copy and hash can then take longer than a minute before QEMU starts.
        reserve_disk_bytes=2**30, max_swap_pages_per_second=0, max_sample_age_seconds=240,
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
            # The outer NixOS test VM may itself be emulated. Access to
            # /dev/kvm inside it does not prove that nested KVM can boot.
            use_kvm = False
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
            build_git_closure(source, pin, workspace, profile, host_health, use_kvm, serial, bash)
        finally:
            serial.unlink(missing_ok=True)
            service.shutdown()
            thread.join(timeout=3)


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4])
