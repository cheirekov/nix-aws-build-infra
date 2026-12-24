# The guest that runs one build so that its memory can move to another machine.
# It holds no AWS credentials and no signing key. The host takes the finished
# closure from the output disk and publishes it the usual way.
{ nixpkgs ? <nixpkgs>, system ? "x86_64-linux" }:
let
  # A string would copy nixpkgs again and make an evaluation without builds fail.
  guest = import (nixpkgs + "/nixos/lib/eval-config.nix") {
    inherit system;
    modules = [
      ({ config, modulesPath, pkgs, ... }: {
        imports = [ "${modulesPath}/profiles/qemu-guest.nix" ];
        boot.loader.grub.device = "/dev/vda";
        # A guest that cannot continue must exit instead of waiting for the deadline.
        boot.kernelParams = [ "console=ttyS0" "panic=1" "boot.panic_on_fail" ];
        boot.kernelModules = [ "virtio_console" ];
        boot.growPartition = true;
        fileSystems."/" = { device = "/dev/disk/by-label/nixos"; fsType = "ext4"; autoResize = true; };
        documentation.enable = false;
        system.stateVersion = "26.11";
        nix.settings.experimental-features = [ "nix-command" "flakes" ];
        # The task of this build supplies substituters, keys and parallelism.
        nix.extraOptions = "!include /var/lib/nix-aws-build/nix.conf";
        systemd.services.nix-aws-build = {
          wantedBy = [ "multi-user.target" ];
          after = [ "network-online.target" "nix-daemon.socket" ];
          wants = [ "network-online.target" ];
          path = [ config.nix.package pkgs.coreutils pkgs.curl pkgs.gitMinimal pkgs.gnutar config.systemd.package ];
          environment.HOME = "/root";
          serviceConfig = { Type = "oneshot"; TimeoutStartSec = "infinity"; };
          script = ''
            log=/dev/virtio-ports/log
            status=/dev/virtio-ports/status
            code=1
            result=-
            # Repository code must never reach the credentials of the host machine.
            imds=blocked
            if curl -sS -m 3 -o /dev/null -X PUT -H 'X-aws-ec2-metadata-token-ttl-seconds: 60' \
              http://169.254.169.254/latest/api/token 2>/dev/null; then
              imds=reachable
            fi
            trap 'echo "done code=$code result=$result imds=$imds" >"$status"; sync; systemctl poweroff' EXIT
            [ "$imds" = blocked ]
            work=/var/lib/nix-aws-build
            if [ ! -e "$work/ready" ]; then
              rm -rf "$work"
              mkdir -p "$work/task"
              tar -xf /dev/vdb -C "$work/task"
              cp "$work/task/nix.conf" "$work/nix.conf"
              sync
              touch "$work/ready"
              sync
            fi
            systemctl restart nix-daemon.service
            if [ -d "$work/task/source" ]; then
              cd "$work/task/source"
            fi
            mapfile -t flags <"$work/task/flags"
            set +e
            nix build "''${flags[@]}" "$(cat "$work/task/installable")" --out-link "$work/result" </dev/null >"$log" 2>&1
            code=$?
            set -e
            if [ "$code" = 0 ]; then
              result="$(readlink -f "$work/result")"
              nix-store --export $(nix-store --query --requisites "$result") >/dev/vdc || code=1
              sync
            fi
          '';
        };
      })
    ];
  };
in
(import (nixpkgs + "/nixos/lib/make-disk-image.nix") {
  inherit (guest) config pkgs;
  lib = guest.pkgs.lib;
  name = "nix-aws-build-guest";
  format = "raw";
  diskSize = "auto";
  additionalSpace = "1024M";
}) // { inherit (guest.config.system.build) toplevel; }
