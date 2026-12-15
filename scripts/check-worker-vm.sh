#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
snapshot="$(mktemp -d)"
runtime=
cleanup_worker_test() {
  if [[ -n "${runtime}" ]]; then
    rm -r -- "${runtime}"
  fi
  rm -r -- "${snapshot}"
}
trap cleanup_worker_test EXIT

# Copy source inputs for the image and test. In particular leave out the
# ignored deployment directory, local plans and keys.
git -C "${repo_root}" ls-files -z --cached --others --exclude-standard -- \
  flake.nix flake.lock nix_aws tests deployments pyproject.toml |
  tar -C "${repo_root}" --null -T - -cf - |
  tar -C "${snapshot}" -xf -

build_options=(--no-link --no-write-lock-file --print-out-paths --print-build-logs
  --option builders "" --option post-build-hook ""
  --option substituters https://cache.nixos.org --option max-jobs 2)

case "${1:-}" in
  --portable)
    nix build "${build_options[@]}" "path:${snapshot}#worker-artifacts"
    ;;
  --direct)
    runtime="$(mktemp -d)"
    nix build "${build_options[@]}" "path:${snapshot}#worker-vm-image"
    driver="$(nix build "${build_options[@]}" "path:${snapshot}#worker-vm-limits.driver")"
    QEMU_OPTS="-cpu host" XDG_RUNTIME_DIR="${runtime}" timeout 610 \
      "${driver}/bin/nixos-test-driver" --log-level debug -o "${runtime}"
    ;;
  "")
    nix build "${build_options[@]}" \
      "path:${snapshot}#worker-vm-image" "path:${snapshot}#worker-vm-limits"
    ;;
  *)
    printf 'Usage: %s [--direct|--portable]\n' "${0##*/}" >&2
    exit 2
    ;;
esac
