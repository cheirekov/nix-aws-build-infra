# An ordinary C++ package that keeps compiler results across lost workers.
# The cache directory exists only in the guest, so other builders run without it.
{ ccacheStdenv, protobuf }:

let
  stdenv = ccacheStdenv.override {
    extraConfig = ''
      export CCACHE_CONFIGPATH=/dev/null CCACHE_COMPILERCHECK=content CCACHE_UMASK=007
      export CCACHE_DIR=/compiler-cache CCACHE_MAXSIZE=8GiB CCACHE_BASEDIR="$NIX_BUILD_TOP"
      if [ ! -w /compiler-cache ]; then export CCACHE_DISABLE=1; fi
    '';
  };
in
(protobuf.override { inherit stdenv; }).overrideAttrs (old: {
  pname = "nix-aws-recovery-acceptance";
  separateDebugInfo = false;
  doCheck = false;
  doInstallCheck = false;
  preBuild = (old.preBuild or "") + ''
    if [ -w /compiler-cache ]; then CCACHE_DIR=/compiler-cache ccache --zero-stats || true; fi
  '';
  postBuild = (old.postBuild or "") + ''
    if [ -w /compiler-cache ]; then CCACHE_DIR=/compiler-cache ccache --print-stats | grep -E 'hit|miss' || true; fi
  '';
})
