{ pkgs, ... }:
let
  runBuild = pkgs.writeText "offline-build.py" ''
    import json
    import os
    import struct
    import subprocess
    from pathlib import Path

    firmware = Path("/sys/firmware/qemu_fw_cfg/by_name/opt/nix-aws")
    request = Path("/run/offline-build/request.nix")
    request.write_bytes((firmware / "request/raw").read_bytes())
    expected = (firmware / "expected/raw").read_text()
    closure = (firmware / "closure/raw").is_file()
    if closure:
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
    else:
        installable = ["--file", str(request)]
    build_logs = ["--print-build-logs"] if (firmware / "compiler-phase/raw").exists() else []
    paths = subprocess.check_output([
        "nix", "build", "--store", "daemon", "--offline", "--no-link", "--print-out-paths",
        "--option", "builders", "", "--option", "substitute", "false", *build_logs, *installable,
    ], text=True).splitlines()
    if paths != [expected]:
        raise ValueError("Offline build produced a different output from the approved store path")
    if closure:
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
        disk.seek(16)
        with subprocess.Popen(command, stdout=subprocess.PIPE) as export:
            length = 0
            try:
                while chunk := export.stdout.read(1024**2):
                    length += len(chunk)
                    if length + 16 > capacity:
                        raise ValueError("Output exceeds result disk capacity")
                    disk.write(chunk)
                if export.wait() or not length:
                    raise ValueError("Unable to export built output")
            finally:
                if export.poll() is None:
                    export.kill()
        disk.seek(0)
        disk.write(struct.pack(">8sQ", magic, length))
        os.fsync(disk.fileno())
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
