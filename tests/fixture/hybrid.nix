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
  dependency = derivation {
    name = "nix-aws-offline-closure-input";
    inherit (spec) system;
    builder = "${pinnedShell}/bin/bash";
    args = [ "-c" "printf 'Hybrid closure dependency v1\n' > $out" ];
  };
in
{
  # The pilot uses the Bash output already present in the pinned guest image.
  # Give pure flake evaluation the same store dependency as the offline request.
  package = derivation (spec // { builder = "${pinnedShell}/bin/bash"; });
  closure = derivation {
    name = "nix-aws-offline-closure-report";
    inherit (spec) system;
    inherit dependency;
    builder = "${pinnedShell}/bin/bash";
    args = [ "-c" ''printf '%s\n' "$dependency" > "$out"'' ];
  };
  publicGitClosure = pkgs.runCommand "nix-aws-hybrid-large-result" {
    nativeBuildInputs = [ pkgs.openssl ];
  } ''
    mkdir "$out"
    head -c 142606336 /dev/zero | openssl enc -aes-256-ctr -nosalt \
      -K 0000000000000000000000000000000000000000000000000000000000000000 \
      -iv 00000000000000000000000000000000 > "$out/stage-one.bin"
    printf '%s\n' '${dependency}' > "$out/dependency-path"
  '';
  request = pkgs.writeText "hybrid-fixture.nix" ''
    let spec = builtins.fromJSON ${builtins.toJSON (builtins.toJSON spec)};
    in derivation (spec // { builder = builtins.storePath "${shell}" + "/bin/bash"; })
  '';
}
