{ lib, bash, coreutils, gawk, stdenv, ccache, ninja }:

let
  # Stage the already realized tools and their runtime closures, without the
  # toolchain's bootstrap sources and unrelated realized build outputs.
  tool = package:
    let path = builtins.unsafeDiscardStringContext "${lib.getBin package}";
    in builtins.appendContext path { "${path}".path = true; };
  tools = map tool [ bash coreutils gawk stdenv.cc ccache ninja ];
in
derivation {
  name = "nix-aws-compiler-cache-fixture";
  system = stdenv.hostPlatform.system;
  builder = "${tool bash}/bin/bash";
  PATH = lib.concatMapStringsSep ":" (path: "${path}/bin") tools;
  args = [ "-c" ''
  set -eu
  test -w /compiler-cache
  test ! -e /var/lib/nix-aws/compiler-cache
  test ! -e "$out"
  if compgen -G '*.o' >/dev/null; then
    echo 'Found an object from an earlier build in the workspace' >&2
    exit 1
  fi

  export CCACHE_CONFIGPATH=/dev/null CCACHE_DIR=/compiler-cache CCACHE_COMPILERCHECK=content
  export CCACHE_BASEDIR="$PWD" CCACHE_MAXSIZE=64MiB CCACHE_UMASK=002
  ccache --zero-stats >/dev/null
  cat > common.h <<'HEADER'
  #define OFFSET 17
  HEADER
  cat > main.c <<'MAIN'
  extern unsigned fn_0_0(unsigned);
  int main(void) { return fn_0_0(0) == 17 ? 0 : 1; }
  MAIN

  cat > build.ninja <<'NINJA'
  rule compile
    command = ccache cc -O2 -c $in -o $out
  rule link
    command = cc $in main.c -o $out
  NINJA
  first=()
  objects=()
  for i in $(seq 0 11); do
    object="part-$i.o"
    printf 'build %s: compile part-%s.c\n' "$object" "$i" >> build.ninja
    awk -v unit="$i" 'BEGIN {
      print "#include \"common.h\"";
      for (j=0; j<1400; j++) {
        printf "unsigned fn_%d_%d(unsigned x) { return x * %du + OFFSET; }\n", unit, j, j+1
      }
    }' > "part-$i.c"
    objects+=("$object")
    if ((i < 6)); then first+=("$object"); fi
  done
  printf 'build result: link %s\n' "''${objects[*]}" >> build.ninja

  stats() {
    ccache --print-stats | awk -v type="$1" '
      $1 == "cache_miss" {miss=$2}
      $1 == "direct_cache_hit" || $1 == "preprocessed_cache_hit" {hit+=$2}
      END {printf "CCACHE_%s_HITS=%d CCACHE_%s_MISSES=%d\n", type, hit, type, miss}' >&2
  }

  start=$(date +%s%N)
  ninja -j1 "''${first[@]}" >&2
  if [ "$(cat /compiler-control/phase)" = pause ]; then
    test ! -e result
    test ! -e part-6.o
    stats HALF
    sync -f /compiler-cache
    echo NIX_AWS_COMPILER_CACHE_PAUSE_READY >&2
    sleep 80
    exit 1
  fi
  ninja -j1 result >&2
  printf 'CCACHE_COMPILE_AND_LINK_MS=%s\n' "$(( ($(date +%s%N)-start) / 1000000 ))" >&2
  stats FINAL
  install -Dm755 result "$out/bin/compiler-cache-fixture"
  "$out/bin/compiler-cache-fixture"
  echo 'NIX_AWS_COMPILER_FIXTURE_EXECUTED' >&2
  '' ];
}
