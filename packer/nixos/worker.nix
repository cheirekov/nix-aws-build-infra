# An ephemeral EC2 build worker on top of the official NixOS image.
# start-runner.sh is shared with the Ubuntu image, so provide the paths it expects.
{ config, lib, modulesPath, pkgs, ... }:
let
  # A build that can move to another Spot machine runs in a guest of its own.
  # Only Intel instance families offer the nested virtualization that it needs.
  resumable = pkgs.stdenv.hostPlatform.isx86_64;
  buildGuest = import ./build-guest.nix { nixpkgs = pkgs.path; };
  runtime = pkgs.runCommand "nix-aws-worker-runtime" { nativeBuildInputs = [ pkgs.makeWrapper ]; } ''
    install -D -m 0755 -t "$out/bin" ${../runtime}/start-runner.sh ${../runtime}/post-build-hook.sh
    install -m 0644 -t "$out/bin" ${../runtime}/publish-result.sh ${../runtime}/grow-build-disk.sh
    install -m 0644 -t "$out/bin" ${../runtime}/derivation-timings.sh
    ${lib.optionalString resumable ''
      install -m 0644 -t "$out/bin" ${../runtime}/resume-build.sh
      install -m 0644 ${../../nix_aws/resume_vm.py} "$out/bin/resume_vm.py"
      printf '%s=%q\n' RESUME_PYTHON ${pkgs.python3}/bin/python3 RESUME_QEMU ${pkgs.qemu_kvm} \
        RESUME_NIXPKGS ${pkgs.path} RESUME_GUEST_NIX ${./build-guest.nix} >"$out/bin/resume.env"
    ''}
    patchShebangs "$out/bin"
  '';
  tools = with pkgs; [
    awscli2 bash cloud-utils coreutils curl e2fsprogs findutils gawk git gnugrep gnused gnutar gzip
    jq openssh util-linux xz zstd
  ];
in
{
  imports = [ "${modulesPath}/virtualisation/amazon-image.nix" ];

  system.stateVersion = "26.11";
  documentation.enable = false;
  environment.systemPackages = tools;
  # The guest system is in the image, so a job only assembles its disk.
  system.extraDependencies = lib.optional resumable buildGuest.toplevel;

  nix.settings = {
    experimental-features = [ "nix-command" "flakes" ];
    accept-flake-config = true;
    max-jobs = "auto";
    cores = 0;
    trusted-users = [ "root" "gha-runner" "nixremote" ];
  };
  # The runner writes the settings of one job here. Later values win.
  nix.extraOptions = "!include /etc/nix-aws-runner/nix.conf";

  users.users = lib.genAttrs [ "gha-runner" "nixremote" ] (name: {
    isNormalUser = true;
    group = name;
  });
  users.groups = { gha-runner = { }; nixremote = { }; };

  systemd.tmpfiles.rules = [
    "d /etc/nix-aws-runner 0755 root root -"
    "d /opt/nix-aws-build-infra 0755 root root -"
    "L+ /opt/nix-aws-build-infra/bin - - - - ${runtime}/bin"
    "L+ /nix/var/nix/profiles/default - - - - /run/current-system/sw"
    "d /usr/sbin 0755 root root -"
    "L+ /usr/sbin/shutdown - - - - /run/current-system/sw/bin/shutdown"
    "L+ /usr/bin/bash - - - - ${pkgs.bash}/bin/bash"
  ];

  # The launch template starts this unit after it has written the job reference.
  systemd.services.nix-aws-runner = {
    description = "Ephemeral GitHub Actions or remote Nix builder";
    after = [ "network-online.target" "nix-daemon.socket" ];
    wants = [ "network-online.target" ];
    path = tools ++ [ config.nix.package config.systemd.package ];
    startLimitIntervalSec = 300;
    startLimitBurst = 5;
    serviceConfig = {
      ExecStart = "${runtime}/bin/start-runner.sh";
      TimeoutStartSec = "12h";
      TimeoutStopSec = "5min";
      Restart = "on-failure";
      RestartSec = "15s";
    };
  };

  # The daemon runs the post-build hook, which locks its list of built paths.
  systemd.services.nix-daemon.path = [ pkgs.util-linux ];

  # Only a remote-builder session starts SSH. Host keys appear on that first start.
  services.openssh = {
    enable = true;
    settings = {
      PasswordAuthentication = false;
      KbdInteractiveAuthentication = false;
      PermitRootLogin = lib.mkForce "no";
      AllowUsers = [ "nixremote" ];
    };
  };
  systemd.services.sshd = {
    aliases = [ "ssh.service" ];
    wantedBy = lib.mkForce [ ];
  };

  services.amazon-cloudwatch-agent = {
    enable = true;
    configurationFile = "/etc/nix-aws-runner/amazon-cloudwatch-agent.json";
    user = "root";
  };
}
