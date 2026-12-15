{ pkgs, ... }:

{
  fileSystems."/var/lib/nix-aws/compiler-cache" = {
    device = "/dev/disk/by-id/virtio-nix-aws-cache";
    fsType = "ext4";
    options = [ "nodev" "nosuid" "noexec" "nofail" "x-systemd.device-timeout=10s" ];
  };

  systemd.services.nix-aws-compiler-cache = {
    requiredBy = [ "offline-build.service" ];
    before = [ "offline-build.service" ];
    unitConfig.RequiresMountsFor = "/var/lib/nix-aws/compiler-cache";
    path = [ pkgs.coreutils pkgs.util-linux ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      RuntimeDirectory = "nix-aws-compiler-control";
    };
    script = ''
      set -eu
      mountpoint -q /var/lib/nix-aws/compiler-cache
      test "$(ls /sys/class/net)" = lo
      mode=$(cat /sys/firmware/qemu_fw_cfg/by_name/opt/nix-aws/compiler-phase/raw)
      case "$mode" in run|pause) ;; *) exit 1;; esac
      printf '%s\n' "$mode" > /run/nix-aws-compiler-control/phase
      install -d -m 2770 -g nixbld /var/lib/nix-aws/compiler-cache/objects
    '';
  };

  nix.settings.extra-sandbox-paths = [
    "/compiler-cache=/var/lib/nix-aws/compiler-cache/objects"
    "/compiler-control=/run/nix-aws-compiler-control"
  ];
}
