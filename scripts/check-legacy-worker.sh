#!/usr/bin/env bash
set -eEuo pipefail

if (($# < 2)) || [[ ! $1 =~ ^[a-f0-9]{64}$ || ! $2 =~ ^nix-aws-worker-runtime:[a-z0-9]+$ ]]; then
  printf 'Usage: %s ARCHIVE_SHA256 IMAGE_TAG [EXISTING_SERVICE ...] < runtime.tar.gz\n' "$0" >&2
  exit 2
fi

archive_hash=$1
image=$2
shift 2
services=("$@")
root_dir=$(docker info --format '{{.DockerRootDir}}')
read -r device source < <(findmnt -rn -T "$root_dir" -o MAJ:MIN,SOURCE)
[[ $device =~ ^[0-9]+:[0-9]+$ && -b $source ]] || {
  printf 'Unable to resolve Docker data device (%s %s)\n' "$device" "$source" >&2
  exit 1
}
info_before=()
for service in "${services[@]}"; do
  info_before+=("$(systemctl show "$service" --property=ActiveState --property=MainPID)")
  systemctl is-active --quiet "$service"
done

work=$(mktemp -d /var/tmp/nix-worker-probe.XXXXXX)
name=nix-worker-probe-${work##*.}
loaded=false
cleanup() {
  docker rm -f "$name" >/dev/null 2>&1 || true
  if "$loaded" && [[ ${NIX_AWS_KEEP_PROBE_IMAGE:-false} != true ]]; then
    docker image rm "$image" >/dev/null
  fi
  rm -r -- "$work"
}
trap cleanup EXIT
trap 'printf "Legacy worker probe failed at line %s\n" "$LINENO" >&2' ERR

if ! docker image inspect "$image" >/dev/null 2>&1; then
  cat > "$work/runtime.tar.gz"
  printf '%s  %s\n' "$archive_hash" "$work/runtime.tar.gz" | sha256sum --check
  docker load --input "$work/runtime.tar.gz"
  loaded=true
fi
printf 'Probe profile source=%s device=%s\n' "$source" "$device"
container_args=(
  --rm --name "$name" --pull=never --network=none --read-only
  # KVM may have mode 0600 on the host. Docker exposes a private device node.
  # Keep the owning UID for this probe, with all Linux capabilities dropped.
  --user=0:0
  --cap-drop=ALL --security-opt=no-new-privileges --device /dev/kvm --memory=1g --pids-limit=64
  --cpu-period=100000 --cpu-quota=100000 --device-read-bps "$source:8388608"
  --device-write-bps "$source:8388608" --ulimit memlock=2147483648:2147483648
)
probe_args=(verify-legacy --cpus 1 --memory-mib 1024 --tasks 64 --device "$device"
  --io-bps 8388608 --paused-guest-mib 256)
timeout 20 docker run "${container_args[@]}" "$image" "${probe_args[@]}"

for i in "${!info_before[@]}"; do
  service=${services[i]}
  state=$(systemctl show "$service" --property=ActiveState --property=MainPID)
  [[ $state == "${info_before[i]}" ]]
  printf '%s active with the same MainPID\n' "$service"
done
