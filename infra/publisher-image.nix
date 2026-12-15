{ pkgs }:
let
  python = pkgs.python3.withPackages (ps: [ ps.awslambdaric ps.boto3 ]);
  launch = pkgs.writeShellScript "nix-worker-publisher-runtime" ''
    set -eu
    export HOME="$(${pkgs.coreutils}/bin/mktemp -d /tmp/nix-publisher-home.XXXXXX)"
    export XDG_CACHE_HOME="$HOME/cache"
    export NIX_REMOTE="local?root=$HOME/store"
    exec ${python}/bin/python3 -m awslambdaric "$@"
  '';
  app = pkgs.runCommand "nix-worker-publisher-code" { } ''
    mkdir -p "$out/nix_aws"
    cp ${../nix_aws/worker_bundle.py} "$out/nix_aws/worker_bundle.py"
    cp ${../nix_aws/worker_publish.py} "$out/nix_aws/worker_publish.py"
    cp ${../nix_aws/worker_publisher_lambda.py} "$out/nix_aws/worker_publisher_lambda.py"
  '';
in
pkgs.dockerTools.buildLayeredImage {
  name = "nix-worker-publisher";
  tag = "fixture";
  contents = [ pkgs.cacert pkgs.nix ];
  config = {
    Entrypoint = [ launch ];
    Cmd = [ "nix_aws.worker_publisher_lambda.lambda_handler" ];
    WorkingDir = app;
    Env = [
      "PYTHONPATH=${app}"
      "PATH=${pkgs.nix}/bin"
      "NIX_SSL_CERT_FILE=${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt"
      "SSL_CERT_FILE=${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt"
    ];
  };
}
