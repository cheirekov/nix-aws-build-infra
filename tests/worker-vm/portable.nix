{ pkgs, source, guestImage }:
let
  app = pkgs.runCommand "portable-nix-worker-agent" { } ''
    mkdir -p "$out"
    cp -R ${source} "$out/nix_aws"
  '';
  entrypoint = pkgs.writeShellScript "portable-nix-worker" ''
    export PYTHONPATH=${app}
    export PATH=${pkgs.lib.makeBinPath [ pkgs.qemu_kvm ]}
    exec ${pkgs.python3}/bin/python3 -m nix_aws worker "$@"
  '';
  runtime = pkgs.dockerTools.buildLayeredImage {
    name = "nix-aws-worker-runtime";
    config = {
      Entrypoint = [ entrypoint ];
      Cmd = [ "diagnose" "--workspace" "/" ];
      User = "65534:65534";
      Env = [ "SSL_CERT_FILE=${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt" ];
    };
  };
in
{
  inherit runtime;
  artifacts = pkgs.runCommand "nix-aws-worker-artifacts"
    { nativeBuildInputs = [ pkgs.zstd ]; } ''
    mkdir -p "$out"
    ln -s ${runtime} "$out/runtime.tar.gz"
    set -- ${guestImage}/*.img
    test "$#" -eq 1
    zstd -q -1 "$1" -o "$out/guest.raw.zst"
    sha256sum "$1" | cut -d' ' -f1 > "$out/guest.raw.sha256"
    (cd "$out"; sha256sum runtime.tar.gz guest.raw.zst guest.raw.sha256 > SHA256SUMS)
  '';
}
