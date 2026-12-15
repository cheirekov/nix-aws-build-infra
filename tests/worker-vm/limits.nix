{ pkgs, image }:
let
  archive = pkgs.runCommand "worker-vm-fixture-zstd" { nativeBuildInputs = [ pkgs.zstd ]; } ''
    set -- ${image}/*.img
    test "$#" = 1
    mkdir -p "$out"
    zstd -q -1 "$1" -o "$out/guest.raw.zst"
    sha256sum "$1" | cut -d' ' -f1 > "$out/guest.sha256"
  '';
in pkgs.testers.runNixOSTest {
  name = "worker-vm-limits";
  nodes.host = { pkgs, ... }: {
    virtualisation = {
      memorySize = 4096;
      cores = 4;
      emptyDiskImages = [ 10240 ];
    };
    users.users.fixture = {
      isNormalUser = true;
      uid = 1000;
      linger = true;
      extraGroups = [ "kvm" ];
    };
    systemd.services."user@".serviceConfig.Delegate = "cpu io memory pids";
    environment.systemPackages = [
      pkgs.e2fsprogs pkgs.gitMinimal pkgs.nix pkgs.python3 pkgs.qemu_kvm pkgs.util-linux pkgs.zstd
    ];
    environment.etc."c1/nix_aws/worker_vm.py".source = ../../nix_aws/worker_vm.py;
    environment.etc."c1/nix_aws/worker_health.py".source = ../../nix_aws/worker_health.py;
    environment.etc."c1/nix_aws/worker_bundle.py".source = ../../nix_aws/worker_bundle.py;
    environment.etc."c1/nix_aws/worker_publish.py".source = ../../nix_aws/worker_publish.py;
    environment.etc."c1/validate.py".source = ./validate.py;
    environment.etc."c1/check-io".source = pkgs.writeShellScript "worker-io-fixture" ''
      set -eu
      group="$(sed -n 's/^0:://p' /proc/self/cgroup)"
      grep -q 'rbps=4194304 wbps=4194304' "/sys/fs/cgroup$group/io.max"
      disk="$(mktemp /worker-scratch/io-fixture.XXXXXX)"
      trap 'unlink "$disk"' EXIT
      start="$(date +%s%N)"
      dd if=/dev/zero of="$disk" bs=1M count=32 oflag=direct status=none
      written=$(( ($(date +%s%N) - start) / 1000000 ))
      start="$(date +%s%N)"
      dd if="$disk" of=/dev/null bs=1M iflag=direct status=none
      read_ms=$(( ($(date +%s%N) - start) / 1000000 ))
      test "$written" -ge 6500
      test "$read_ms" -ge 6500
      printf 'C1_IO_FIXTURE write=%sms read=%sms limit=4MiB/s\n' "$written" "$read_ms"
    '';
  };
  testScript = ''
    host.start()
    host.wait_for_unit("user@1000.service")
    host.succeed("test -b /dev/vdb && mkfs.ext4 -q /dev/vdb && mkdir -p /worker-scratch && mount /dev/vdb /worker-scratch && chown fixture /worker-scratch")
    print(host.succeed(
        "runuser -u fixture -- env XDG_RUNTIME_DIR=/run/user/1000 systemd-run --user "
        "--pipe --wait --collect -p 'IOReadBandwidthMax=/worker-scratch 4194304' "
        "-p 'IOWriteBandwidthMax=/worker-scratch 4194304' /etc/c1/check-io"
    ))
    host.succeed("zstd -qd --sparse ${archive}/guest.raw.zst -o /worker-scratch/guest.raw")
    print(host.succeed(
        "runuser -u fixture -- env XDG_RUNTIME_DIR=/run/user/1000 PYTHONPATH=/etc/c1 "
        "python3 /etc/c1/validate.py /worker-scratch/guest.raw ${archive}/guest.sha256 "
        "/worker-scratch ${pkgs.bash}"
    ))
    host.succeed("test -z \"$(ls -A /worker-scratch | grep '^nix-build-vm-' || true)\"")
    host.succeed("test -z \"$(runuser -u fixture -- env XDG_RUNTIME_DIR=/run/user/1000 "
                 "systemctl --user list-units 'nix-build-vm-*' --all --no-legend)\"")
  '';
}
