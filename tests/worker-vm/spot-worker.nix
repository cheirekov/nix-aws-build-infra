# Boot the EC2 worker module and exercise the parts that differ from Ubuntu.
{ pkgs }:
let
  hookFixture = pkgs.writeText "hook-fixture.nix" ''
    derivation {
      name = "hook-fixture";
      system = builtins.currentSystem;
      builder = "/bin/sh";
      args = [ "-c" "echo ok > $out" ];
    }
  '';
in
pkgs.testers.runNixOSTest {
  name = "nix-aws-spot-worker";
  nodes.worker = { lib, ... }: {
    imports = [ ../../packer/nixos/worker.nix ];
    # There is no EC2 metadata or CloudWatch in this machine.
    virtualisation.amazon-init.enable = false;
    systemd.services.fetch-ec2-metadata.enable = false;
    services.amazon-ssm-agent.enable = lib.mkForce false;
    services.amazon-cloudwatch-agent.enable = lib.mkForce false;
    virtualisation.memorySize = 2048;
    networking.hostName = lib.mkForce "worker";
    systemd.services."serial-getty@ttyS0".enable = lib.mkForce false;
  };
  testScript = ''
    worker.wait_for_unit("multi-user.target")

    # The launch template and the runner use these fixed paths.
    worker.succeed("test -x /opt/nix-aws-build-infra/bin/start-runner.sh")
    worker.succeed("test -x /nix/var/nix/profiles/default/bin/nix")
    worker.succeed("test -x /usr/sbin/shutdown && test -x /usr/bin/bash")
    worker.fail("systemctl is-active sshd.service")

    # A job overrides the image defaults through the included file.
    worker.succeed("printf 'max-jobs = 3\ncores = 5\n' > /etc/nix-aws-runner/nix.conf")
    worker.succeed("systemctl restart nix-daemon.service")
    assert worker.succeed("nix config show max-jobs").strip() == "3"
    assert worker.succeed("nix config show cores").strip() == "5"

    # A remote-builder session builds through the daemon, which runs the hook with its own path.
    worker.succeed(
        "printf 'substituters =\npost-build-hook = /opt/nix-aws-build-infra/bin/post-build-hook.sh\n'"
        " >> /etc/nix-aws-runner/nix.conf",
        "printf 'NIX_CACHE_STORE_URL=file:///var/tmp/cache\nNIX_AWS_BUILT_PATHS_FILE=/run/built-paths\n'"
        " > /etc/nix-aws-runner/cache.env",
        "systemctl restart nix-daemon.service",
    )
    built = worker.succeed(
        "su nixremote -s /bin/sh -c 'nix build --no-link --print-out-paths -f ${hookFixture}'"
    ).strip()
    worker.succeed(f"grep -Fx {built} /run/built-paths")
    worker.succeed(f"nix path-info --store file:///var/tmp/cache {built}")

    # The runner reads build times from the logs that the daemon writes.
    timings = worker.succeed(
        "bash -c 'source /opt/nix-aws-build-infra/bin/derivation-timings.sh; derivation_timings 1 0'"
    )
    assert '"hook-fixture":' in timings, timings

    # The runtime override of the launch template reaches a unit from the store.
    worker.succeed("mkdir -p /run/systemd/system/nix-aws-runner.service.d")
    worker.succeed("printf '[Service]\nRestart=no\n' > /run/systemd/system/nix-aws-runner.service.d/build-job.conf")
    worker.succeed("systemctl daemon-reload")
    assert "Restart=no" in worker.succeed("systemctl show -p Restart nix-aws-runner.service")

    # A remote-builder session starts SSH under the name used on Ubuntu.
    worker.succeed("systemctl start ssh.service")
    worker.succeed("test -s /etc/ssh/ssh_host_ed25519_key.pub")

    # Every tool the runner calls must come from the unit's own path.
    path = worker.succeed("systemctl show -p Environment --value nix-aws-runner.service")
    path = next(item for item in path.split() if item.startswith("PATH="))
    for tool in ("aws", "jq", "git", "tar", "zstd", "growpart", "resize2fs", "tune2fs", "lsblk", "findmnt",
                 "blockdev", "flock", "ssh-keygen", "nix", "systemctl", "shutdown", "base64", "awk", "timeout"):
        worker.succeed(f"env {path} bash -c 'command -v {tool}'")
  '';
}
