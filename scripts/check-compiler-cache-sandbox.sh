#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
revision="$(jq -er .nodes.nixpkgs.locked.rev "${repo_root}/flake.lock")"
input="github:NixOS/nixpkgs/${revision}"
nixpkgs="$(nix flake metadata --json --offline "${input}" | jq -er .path)"
opts=(--no-link --print-out-paths --option builders "" --option post-build-hook "")
ccache_path="$(nix build "${opts[@]}" --option max-jobs 0 \
  --option substituters https://cache.nixos.org "${input}#ccache^out")"
build_group="$(nix config show build-users-group)"
test -n "${build_group}"

# This diagnostic uses a disposable cache shared only with the local Nix build group.
# A worker serving multiple trust domains must use separate daemons or guests.
temp="$(mktemp -d /var/tmp/nix-ccache-probe.XXXXXX)"
trap 'rm -r -- "${temp}"' EXIT
chmod 0755 "${temp}"
mkdir "${temp}/cache"
setfacl -m "g:${build_group}:rwx,d:g:${build_group}:rwx,d:u:$(id -u):rwx" "${temp}/cache"
touch "${temp}/host-only"

cat > "${temp}/build.nix" <<'EOF'
{ pkgsPath, runId, marker }:
let pkgs = import pkgsPath { }; in
pkgs.runCommand "ccache-sandbox-${runId}" {
  nativeBuildInputs = [ pkgs.stdenv.cc pkgs.ccache ];
  inherit marker;
} ''
  test ! -e "$marker"
  test -w /compiler-cache
  export CCACHE_CONFIGPATH=/dev/null CCACHE_DIR=/compiler-cache CCACHE_COMPILERCHECK=content
  export CCACHE_BASEDIR="$PWD" CCACHE_MAXSIZE=16MiB CCACHE_UMASK=002
  printf 'int replay(int v) { return v * 3; }\n' > expr.c
  ccache cc -O2 -c expr.c -o "$out"
''
EOF

compile_probe() {
  nix build "${opts[@]}" --offline --file "${temp}/build.nix" \
    --arg pkgsPath "${nixpkgs}" --argstr runId "${temp##*/}-$1" \
    --argstr marker "${temp}/host-only" --option sandbox true \
    --option sandbox-fallback false --option extra-sandbox-paths "/compiler-cache=${temp}/cache"
}
first="$(compile_probe first)"
second="$(compile_probe second)"
test "${first}" != "${second}"
cmp "${first}" "${second}"
stats="$(env -i CCACHE_CONFIGPATH=/dev/null CCACHE_DIR="${temp}/cache" \
  "${ccache_path}/bin/ccache" --print-stats)"
awk '$1 == "cache_miss" { misses = $2 }
     $1 == "direct_cache_hit" || $1 == "preprocessed_cache_hit" { hits += $2 }
     END { printf "Nix sandbox compiler cache: %d miss, %d hit\n", misses, hits
           exit !(misses == 1 && hits == 1) }' <<< "${stats}"
