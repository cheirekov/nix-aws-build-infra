#!/usr/bin/env bash
# Records locally built Nix outputs for `nix-aws cache push-local`.
# Invoked by the Nix daemon post-build-hook. It must stay fast, avoid the
# network, and never fail a build. Publishing happens later in the operator
# context where the signing key and AWS credentials are available.
set -uo pipefail

ledger="${NIX_AWS_LOCAL_LEDGER:-/var/lib/nix-aws/local-builds.jsonl}"
[[ -n "${OUT_PATHS:-}" ]] || exit 0

dir="$(dirname "$ledger")"
mkdir -p "$dir" 2>/dev/null || true
chmod 0755 "$dir" 2>/dev/null || true

read -r -a outputs <<<"${OUT_PATHS}"
ts="$(date +%s)"
drv="${DRV_PATH:-}"
json_outputs="$(printf '"%s",' "${outputs[@]}" | sed 's/,$//')"

{
  flock 9
  printf '{"ts":%s,"drv":"%s","outputs":[%s]}\n' "$ts" "$drv" "$json_outputs" >>"$ledger"
  chmod 0644 "$ledger" 2>/dev/null || true
} 9>>"$ledger.lock"

exit 0
