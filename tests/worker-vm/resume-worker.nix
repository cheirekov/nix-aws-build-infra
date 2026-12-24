# Run the real runner through an interrupted resumable build and its replacement.
# Needs nested virtualization. EC2 APIs and instance metadata are stand-ins.
{ pkgs }:
let
  buildGuest = import ../../packer/nixos/build-guest.nix { nixpkgs = pkgs.path; };
  project = pkgs.writeTextDir "flake.nix" ''
    {
      outputs = { self }: {
        packages.x86_64-linux.default = derivation {
          name = "resume-vm-fixture";
          system = "x86_64-linux";
          builder = "/bin/sh";
          # Busy long enough for the notice to arrive in the middle.
          args = [ "-c" "echo started; i=0; while [ $i -lt 40000000 ]; do i=$((i+1)); done; echo ok > $out" ];
        };
      };
    }
  '';
  metadata = pkgs.writeText "metadata.py" ''
    import http.server, os
    class Handler(http.server.BaseHTTPRequestHandler):
        def reply(self, code, body=b""):
            self.send_response(code)
            self.end_headers()
            self.wfile.write(body)
        def do_PUT(self):
            self.reply(200, b"token")
        def do_GET(self):
            self.reply(200 if os.path.exists("/run/notice") else 404)
    http.server.ThreadingHTTPServer(("169.254.169.254", 80), Handler).serve_forever()
  '';
  runConfig = builtins.toJSON {
    mode = "build-job";
    job_id = "resume-vm";
    installable = ".#default";
    source_kind = "path";
    source_ref = "/var/tmp/project";
    system = "x86_64-linux";
    expires_at = 4000000000;
    attempt_token = "attempt";
    max_jobs = 1;
    cores = 2;
    cache_policy = {
      substituters = [ "https://127.0.0.1:9" ]; # Refuses at once without a network.
      trusted_public_keys = [ "cache.nixos.org-1:6NCHdD59X431o0gWypbMrAURkbJ16ZPMQFGspcDShjY=" ];
    };
    resume = { memory_mib = 1536; cpus = 2; disk_gib = 12; };
  };
  provisioner = builtins.toJSON {
    cache_bucket = "bucket";
    cache_url = "https://cache.example.test";
    local_cache_signing_secret_arn = "secret";
  };
  standIns = pkgs.symlinkJoin {
    name = "stand-ins";
    paths = [
      (pkgs.writeShellScriptBin "aws" ''
        args="$*" name= value=
        while (($#)); do
          [[ $1 == --name ]] && name=$2
          [[ $1 == --value ]] && value=$2
          shift
        done
        case "$args" in
          *put-parameter*) printf '%s\n' "$value" >>"/var/tmp/params''${name//\//_}" ;;
          *get-secret-value*) echo secret ;;
          *get-parameter*/config/provisioner*) echo '${provisioner}' ;;
          *get-parameter*/config/cache*) echo 'key-1:6NCHdD59X431o0gWypbMrAURkbJ16ZPMQFGspcDShjY=' ;;
          *get-parameter*) echo '${runConfig}' ;;
        esac
      '')
      (pkgs.writeShellScriptBin "shutdown" "echo \"$*\" >>/var/tmp/shutdown")
    ];
  };
in
pkgs.testers.runNixOSTest {
  name = "nix-aws-resume-worker";
  nodes.worker = { lib, ... }: {
    imports = [ ../../packer/nixos/worker.nix ];
    virtualisation.amazon-init.enable = false;
    systemd.services.fetch-ec2-metadata.enable = false;
    services.amazon-ssm-agent.enable = lib.mkForce false;
    services.amazon-cloudwatch-agent.enable = lib.mkForce false;
    networking.hostName = lib.mkForce "worker";
    systemd.services."serial-getty@ttyS0".enable = lib.mkForce false;
    virtualisation.memorySize = 6144;
    virtualisation.cores = 4;
    virtualisation.diskSize = 24576;
    virtualisation.writableStoreUseTmpfs = false;
    virtualisation.qemu.options = [ "-cpu host" ];
    virtualisation.emptyDiskImages = [ { size = 24576; driveConfig.deviceExtraOpts.serial = "volstate"; } ];
    # The guest image is assembled offline, so its build inputs come with the machine.
    virtualisation.additionalPaths = [ (pkgs.writeText "guest-inputs" (builtins.toJSON buildGuest.drvAttrs)) ];
  };
  testScript = ''
    import json

    worker.wait_for_unit("multi-user.target")
    worker.succeed("modprobe kvm_intel || modprobe kvm_amd; test -c /dev/kvm")
    worker.succeed("ip address add 169.254.169.254/32 dev lo")
    worker.succeed("systemd-run --unit=metadata ${pkgs.python3}/bin/python3 ${metadata}")
    worker.succeed("cp -r ${project} /var/tmp/project && chmod -R u+w /var/tmp/project")
    worker.succeed(
        "echo test >/etc/nix-aws-runner/project-name",
        "echo eu-central-1 >/etc/nix-aws-runner/aws-region",
        "echo /test/run >/etc/nix-aws-runner/run-parameter",
    )
    path = worker.succeed("systemctl show -p Environment --value nix-aws-runner.service")
    path = next(item for item in path.split() if item.startswith("PATH="))[5:]

    # The first EC2 trial found a new volume whose first MiB was not zeros.
    disk = worker.succeed("lsblk -dnpo NAME,SERIAL | awk '$2 == \"volstate\" {print $1}'").strip()
    worker.succeed(f"dd if=/dev/urandom of={disk} bs=1M count=8 conv=fsync")

    def runner(unit):
        worker.succeed(
            f"systemd-run --unit={unit} --property=Environment=PATH=${standIns}/bin:{path} "
            # Copying memory while a nested guest runs takes hours on some CPUs.
            # tests/resume covers that copy without nesting.
            "--property=Environment=RESUME_BANDWIDTH=0 "
            "/opt/nix-aws-build-infra/bin/start-runner.sh"
        )

    def status():
        return json.loads(worker.succeed("tail -n 1 /var/tmp/params_test_jobs_resume-vm_attempt_status"))

    runner("first")
    worker.wait_until_succeeds("grep -q 'resume-vm-fixture> started' /var/log/nix-aws-runner.log", timeout=1800)
    worker.succeed("touch /run/notice")
    worker.wait_until_succeeds("test -e /var/tmp/params_test_jobs_resume-vm_attempt_status", timeout=600)
    first = status()
    assert first["error"]["kind"] == "spot_interruption", first
    worker.fail("mountpoint -q /var/lib/nix-aws-state")
    worker.wait_until_succeeds("test -e /var/tmp/shutdown", timeout=600)

    # The replacement starts from an empty job directory with the same state volume.
    worker.succeed("rm /run/notice /var/tmp/shutdown /var/tmp/params_test_jobs_resume-vm_attempt_status")
    worker.succeed("rm -r /nix/var/nix/nix-aws-job")
    runner("second")
    worker.wait_until_succeeds("test -e /var/tmp/shutdown", timeout=1800)
    runner_log = worker.succeed("cat /var/log/nix-aws-runner.log")
    assert "resumed=memory" in runner_log, runner_log[-4000:]
    second = status()
    result = second["result_path"]
    assert result.endswith("-resume-vm-fixture"), second
    assert worker.succeed(f"cat {result}").strip() == "ok"
    # There is no S3 here, so delivery is the first step that can fail.
    assert second["error"]["kind"] == "cache", second
  '';
}
