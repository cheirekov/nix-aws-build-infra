{ pkgs, ... }:
let
  runBuild = pkgs.writeText "offline-build.py" ''
    import json
    import os
    import struct
    import subprocess
    import time
    from pathlib import Path

    firmware = Path("/sys/firmware/qemu_fw_cfg/by_name/opt/nix-aws")
    request = Path("/run/offline-build/request.nix")
    request.write_bytes((firmware / "request/raw").read_bytes())
    expected = (firmware / "expected/raw").read_text()
    protocol_file = firmware / "closure/raw"
    protocol = protocol_file.read_text() if protocol_file.is_file() else ""
    closure = bool(protocol)
    options = ["--offline", "--option", "substitute", "false"]
    if protocol == "public-git-v1":
        plan = json.loads(request.read_bytes())
        if plan["protocol"] != protocol or plan["store_path"] != expected:
            raise ValueError("Invalid public Git build request")
        source = "github:{repository}/{commit}".format(**plan)
        flags = ["--no-accept-flake-config", "--no-update-lock-file", "--no-write-lock-file",
                 "--option", "allow-import-from-derivation", "false"]
        metadata = json.loads(subprocess.check_output(["nix", "flake", "metadata", "--json", *flags, source]))
        locked = metadata["locked"]
        if locked.get("rev") != plan["commit"] or locked.get("narHash") != plan["source_nar_hash"]:
            raise ValueError("Public Git source differs from the evaluator approval")
        target = source + "#" + plan["attribute"]
        observed = json.loads(subprocess.check_output([
            "nix", "eval", "--json", *flags, target, "--apply",
            "pkg: { inherit (pkg) system drvPath; storePath = pkg.outPath; }",
        ]))
        if observed != {"system": plan["system"], "drvPath": plan["drv_path"], "storePath": expected}:
            raise ValueError("Public Git derivation or output differs from the evaluator approval")
        cache_policy = firmware / "cache-policy/raw"
        options = [*flags, "--option", "require-sigs", "true", "--option", "substituters"]
        if cache_policy.is_file():
            cache = json.loads(cache_policy.read_bytes())
            options += [" ".join(cache["substituters"]), "--option", "trusted-public-keys",
                        " ".join(cache["trusted_public_keys"])]
        else:
            options += ["https://cache.nixos.org"]
        installable = [target]
    elif protocol == "offline-closure-v1":
        plan = json.loads(request.read_bytes())
        if plan["protocol"] != "offline-closure-v1" or plan["store_path"] != expected:
            raise ValueError("Invalid offline closure request")
        with open("/dev/vdc", "rb") as archive:
            subprocess.run(["nix-store", "--import", "--store", "daemon"], stdin=archive,
                           stdout=subprocess.DEVNULL, check=True)
        invalid = subprocess.check_output([
            "nix-store", "--check-validity", "--print-invalid", "--store", "daemon", expected,
        ], text=True).splitlines()
        if invalid != [expected]:
            raise ValueError("The target already exists in the guest; expected a cold build")
        installable = [plan["drv_path"] + "^out"]
    elif not closure:
        installable = ["--file", str(request)]
    else:
        raise ValueError("Unknown worker closure protocol")
    build_logs = ["--print-build-logs"] if (
        (firmware / "compiler-phase/raw").exists() or os.environ.get("NIX_AWS_PRINT_BUILD_LOGS") == "1"
    ) else []
    paths = subprocess.check_output([
        "nix", "build", "--store", "daemon", "--no-link", "--print-out-paths",
        "--option", "builders", "", *options, *build_logs, *installable,
    ], text=True).splitlines()
    if paths != [expected]:
        raise ValueError("Offline build produced a different output from the approved store path")
    if closure:
        # NAR sizes now belong to the exact realized output graph. The export
        # framing adds extra bytes, checked separately while streaming.
        info = json.loads(subprocess.check_output([
            "nix", "path-info", "--store", "daemon", "--json", "--recursive", expected,
        ]))
        nar_bytes = sum(entry["narSize"] for entry in info.values())
        print(f"NIX_AWS_CLOSURE paths={len(info)} nar_bytes={nar_bytes}", flush=True)
        references = subprocess.check_output([
            "nix-store", "--query", "--requisites", "--store", "daemon", expected,
        ], text=True).splitlines()
        command = ["nix-store", "--export", "--store", "daemon", *references]
        magic = b"NIXCLS01"
    else:
        command = ["nix", "store", "dump-path", expected]
        magic = b"NIXNAR01"
    with open("/dev/vdb", "r+b", buffering=0) as disk:
        capacity = disk.seek(0, os.SEEK_END)
        exchange_policy = firmware / "adaptive-exchange/raw"
        ceiling = int(exchange_policy.read_text()) if exchange_policy.is_file() else 0

        def overflow(required):
            disk.seek(0)
            disk.write(struct.pack(">8sQ", b"NIXBIG01", required))
            os.fsync(disk.fileno())
            raise ValueError(f"Result disk capacity {capacity} bytes, need at least {required} bytes")

        def ensure_capacity(required, position):
            if required <= disk.seek(0, os.SEEK_END):
                disk.seek(position)
                return
            if required <= ceiling:
                disk.seek(0)
                disk.write(struct.pack(">8sQ", b"NIXGROW1", required))
                os.fsync(disk.fileno())
                until = time.monotonic() + 30
                while time.monotonic() < until:
                    if disk.seek(0, os.SEEK_END) >= required:
                        disk.seek(position)
                        return
                    time.sleep(0.25)
            overflow(required)

        if closure and nar_bytes + 16 > capacity:
            minimum = nar_bytes + 16
            ensure_capacity(max(minimum, min(ceiling, minimum + 2**20)), 16)
        disk.seek(16)
        with subprocess.Popen(command, stdout=subprocess.PIPE) as export:
            length = 0
            try:
                while chunk := export.stdout.read(1024**2):
                    length += len(chunk)
                    if ceiling or length + 16 > capacity:
                        ensure_capacity(length + 16, length - len(chunk) + 16)
                    disk.write(chunk)
                if export.wait() or not length:
                    raise ValueError("Unable to export built output")
            finally:
                if export.poll() is None:
                    export.kill()
        disk.seek(0)
        disk.write(struct.pack(">8sQ", magic, length))
        os.fsync(disk.fileno())
        capacity = disk.seek(0, os.SEEK_END)
        print(f"NIX_AWS_EXPORT result_bytes={length} capacity_bytes={capacity}", flush=True)
  '';
in
{
  boot.kernelModules = [ "qemu_fw_cfg" ];
  systemd.services.offline-build = {
    wantedBy = [ "multi-user.target" ];
    after = [ "nix-daemon.socket" "systemd-modules-load.service" ];
    unitConfig.ConditionPathExists = "/sys/firmware/qemu_fw_cfg/by_name/opt/nix-aws/request/raw";
    path = [ pkgs.nix pkgs.systemd ];
    serviceConfig = {
      Type = "oneshot";
      RuntimeDirectory = "offline-build";
      StandardOutput = "journal+console";
      StandardError = "journal+console";
    };
    script = ''
      set -eu
      trap 'systemctl --no-block poweroff' EXIT
      ${pkgs.python3}/bin/python3 ${runBuild}
    '';
  };
}
