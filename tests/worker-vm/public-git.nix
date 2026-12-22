{ lib, ... }:
{
  networking.useDHCP = lib.mkForce true;
  networking.enableIPv6 = false;
  nix.settings.sandbox-fallback = false;

  # Both Nix's fetchers and fixed-output builders use the leased HTTPS proxy.
  systemd.services.nix-daemon.environment.https_proxy = "http://10.0.2.100:3128";
  systemd.services.offline-build = {
    after = [ "network-online.target" ];
    wants = [ "network-online.target" ];
    environment.https_proxy = "http://10.0.2.100:3128";
  };
}
