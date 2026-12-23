#!/usr/bin/env bash
# Turn a running official NixOS instance into the build worker image.
set -euo pipefail

: "${FLAKE:?FLAKE is required}" "${NIX_SYSTEM:?NIX_SYSTEM is required}" "${PROJECT_NAME:?PROJECT_NAME is required}"
export NIX_CONFIG='experimental-features = nix-command flakes'

system="$(nix build --no-link --print-out-paths \
  "${FLAKE}#nixosConfigurations.spot-worker-${NIX_SYSTEM}.config.system.build.toplevel")"
nix-env --profile /nix/var/nix/profiles/system --set "${system}"
# The new system starts with the first boot of an instance from this image.
"${system}/bin/switch-to-configuration" boot

install -d -m 0755 /etc/nix-aws-runner
printf '%s\n' "${PROJECT_NAME}" >/etc/nix-aws-runner/project-name
sed -e "s/__PROJECT_NAME__/${PROJECT_NAME}/g" -e '/"run_as_user"/d' -e 's/\("metrics_collection_interval": 60\),/\1/' \
  /tmp/amazon-cloudwatch-agent.json >/etc/nix-aws-runner/amazon-cloudwatch-agent.json
"${system}/sw/bin/jq" -e . /etc/nix-aws-runner/amazon-cloudwatch-agent.json >/dev/null

# Every instance creates its own identity.
find /etc/ssh -maxdepth 1 -name 'ssh_host_*' -delete
find /var/lib/amazon/ssm -mindepth 1 -delete 2>/dev/null || true
: >/etc/machine-id
nix-collect-garbage --delete-old >/dev/null 2>&1
test -e /nix/var/nix/profiles/system/init
sync
