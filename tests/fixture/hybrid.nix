{ pkgs }:
let
  shell = pkgs.bash;
  shellPath = builtins.unsafeDiscardStringContext "${shell}";
  pinnedShell = builtins.appendContext shellPath { "${shellPath}".path = true; };
  spec = {
    name = "nix-aws-hybrid-github-canary";
    system = pkgs.stdenv.hostPlatform.system;
    args = [ "-c" "printf 'GitHub hybrid canary v1\n' > $out" ];
  };
in
{
  # The pilot uses the Bash output already present in the pinned guest image.
  # Give pure flake evaluation the same store dependency as the offline request.
  package = derivation (spec // { builder = "${pinnedShell}/bin/bash"; });
  request = pkgs.writeText "hybrid-fixture.nix" ''
    let spec = builtins.fromJSON ${builtins.toJSON (builtins.toJSON spec)};
    in derivation (spec // { builder = builtins.storePath "${shell}" + "/bin/bash"; })
  '';
}
