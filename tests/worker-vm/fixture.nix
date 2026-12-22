{ pkgs, ... }:
let
  smoke = pkgs.writeText "worker-smoke.nix" ''
    derivation {
      name = "offline-worker-smoke";
      system = "x86_64-linux";
      builder = builtins.storePath "${pkgs.bash}" + "/bin/bash";
      args = [ "-c" "printf healthy > $out" ];
    }
  '';
in
{
  systemd.services.worker-smoke = {
    wantedBy = [ "multi-user.target" ];
    after = [ "nix-daemon.socket" ];
    path = [ pkgs.nix pkgs.coreutils ];
    serviceConfig = {
      Type = "oneshot";
      User = "nobody";
      StandardOutput = "tty";
      StandardError = "tty";
      TTYPath = "/dev/ttyS0";
    };
    script = ''
      set -eu
      test "$(ls /sys/class/net)" = lo
      nix store info --store daemon
      output="$(nix build --offline --no-link --print-out-paths --file ${smoke})"
      test "$(cat "$output")" = healthy
      echo C1_NIX_BUILD_OK
    '';
  };
}
