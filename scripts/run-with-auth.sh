#!/usr/bin/env bash
# Run nix-aws with the deployment auth mode. In vault mode the CLI is wrapped
# in the codex-vault launcher so credentials come from the unlocked Desktop
# broker instead of the scoped SSO profile. The caller must ensure the Vault
# window is unlocked first; this script does not request approval.
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
auth_file="${repo_root}/.deployment/auth.json"

if [[ ! -f "$auth_file" ]]; then
  exec nix-aws "$@"
fi

mapfile -t auth < <(
  python3 - "$auth_file" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
print(d.get("auth_mode", "sso"))
print(d.get("vault_environment", ""))
print(d.get("aws_profile", d.get("vault_environment", "")))
print(d.get("operator_role_pattern", ""))
print(d.get("aws_region", "eu-central-1"))
PY
)

if [[ "${auth[0]}" != "vault" ]]; then
  exec nix-aws "$@"
fi

# Commands that need no AWS credentials run directly even in vault mode, so a
# long build does not hold a run-scoped Vault ticket for its whole duration.
case "${1:-} ${2:-}" in
  "session exec" | "session status") exec nix-aws "$@" ;;
esac
if [[ "${1:-}" == "logs" ]]; then
  exec nix-aws "$@"
fi

launcher="${CODEX_VAULT_LAUNCHER:-$HOME/.local/share/codex-vault/profile/bin/codex-vault}"
if [[ ! -x "$launcher" ]]; then
  launcher="/usr/local/bin/codex-vault-system"
fi

exec "$launcher" aws exec --environment "${auth[1]}" -- \
  env NIX_AWS_AUTH_MODE=vault NIX_AWS_PROFILE="${auth[2]}" NIX_AWS_OPERATOR_ROLE_PATTERN="${auth[3]}" \
  NIX_AWS_REGION="${auth[4]}" nix-aws "$@"
