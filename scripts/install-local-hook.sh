#!/usr/bin/env bash
# Installs the local post-build-hook so every locally built output is recorded
# for `nix-aws cache push-local`. Idempotent. Requires sudo because the Nix
# daemon runs as root and reads /etc/nix/nix.conf.
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
hook_src="$repo_root/scripts/local-post-build-hook.sh"
hook_dst="/usr/local/lib/nix-aws/local-post-build-hook.sh"
ledger_dir="/var/lib/nix-aws"
nix_conf="/etc/nix/nix.conf"

sudo install -D -m 0755 "$hook_src" "$hook_dst"
sudo install -d -m 0755 "$ledger_dir"

if ! sudo grep -q "^post-build-hook = $hook_dst$" "$nix_conf" 2>/dev/null; then
  sudo sed -i '/^post-build-hook[[:space:]]*=/d' "$nix_conf"
  printf 'post-build-hook = %s\n' "$hook_dst" | sudo tee -a "$nix_conf" >/dev/null
fi

sudo systemctl restart nix-daemon 2>/dev/null || true
printf 'installed local post-build-hook -> %s\n' "$hook_dst"
printf 'ledger -> %s/local-builds.jsonl\n' "$ledger_dir"
