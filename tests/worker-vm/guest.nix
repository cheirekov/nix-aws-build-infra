{ lib, pkgs, ... }:
{
  networking.hostName = "nix-build-guest";
  networking.useDHCP = false;
  networking.firewall.enable = true;
  services.openssh.enable = false;

  boot.loader.grub = {
    enable = true;
    device = "/dev/vda";
  };
  boot.initrd.availableKernelModules = [ "virtio_pci" "virtio_blk" "ata_piix" "sd_mod" ];
  boot.kernelParams = [ "console=ttyS0" ];
  fileSystems."/" = { device = "/dev/disk/by-label/nixos"; fsType = "ext4"; };

  documentation.enable = false;
  system.stateVersion = "26.05";
  nix.settings = {
    sandbox = true;
    substituters = lib.mkForce [ ];
    experimental-features = [ "nix-command" "flakes" ];
  };
}
