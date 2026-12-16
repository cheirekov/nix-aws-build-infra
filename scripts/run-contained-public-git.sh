#!/usr/bin/env bash
# Run one evaluator-approved job in a dedicated transient service on the worker.
set -eEuo pipefail
umask 077

runtime_dir=$1
job=$2
state=$3
[[ "$job" =~ ^[0-9a-f]{64}$ && "$state" == /* && "$runtime_dir" == "$state/"* ]]
[[ -d "$runtime_dir/code/nix_aws" && -r "$runtime_dir/guest.raw" ]]
config="$runtime_dir/host.json"
profile="$runtime_dir/profile.json"
logs="$state/logs/$job"
install -d -m 700 "$state/logs"
mkdir -m 700 "$logs"
exec > >(tee -a "$logs/supervisor.log") 2>&1

work=$(mktemp -d "$state/public-git-attempt.XXXXXX")
short=${work##*.}
builder="nix-pg-build-$short"
broker="nix-pg-broker-$short"
proxy="nix-pg-proxy-$short"
broker_pid=
proxy_pid=
monitor_pid=
mark() {
  printf '%s\n' "$1" > "$work/control/.completed"
  mv "$work/control/.completed" "$work/control/completed"
}
clean() {
  trap - EXIT
  if [[ -n "$monitor_pid" ]]; then kill "$monitor_pid" 2>/dev/null || true; wait "$monitor_pid" 2>/dev/null || true; fi
  docker rm -f "$builder" "$proxy" >/dev/null 2>&1 || true
  if [[ -n "$proxy_pid" ]]; then wait "$proxy_pid" 2>/dev/null || true; fi
  if [[ -n "$broker_pid" ]]; then
    if ! docker inspect "$builder" >/dev/null 2>&1 && [[ -s "$work/control/lease-deadline" && ! -e "$work/control/completed" ]]; then
      mark failed
      timeout 22 tail --pid="$broker_pid" -f /dev/null || true
    fi
    docker rm -f "$broker" >/dev/null 2>&1 || true
    wait "$broker_pid" 2>/dev/null || true
  fi
  docker info --format '{{.ServerVersion}}' >/dev/null || return 1
  for name in "$builder" "$broker" "$proxy"; do
    if docker inspect "$name" >/dev/null 2>&1; then return 1; fi
  done
  rm -r -- "$work"
}
trap clean EXIT
trap 'exit 143' TERM
trap 'exit 130' INT
mkdir "$work/control" "$work/egress"
cp "$runtime_dir/cache-policy.json" "$work/cache-policy.json"

runtime=$(jq -er .runtime "$config")
python=$(jq -er .python "$config")
qemu=$(jq -er .qemu_bin "$config")
image_sha=$(jq -er .guest_sha256 "$config")
policy_dir=$(jq -er .compiler_cache_directory "$config")
compat=$(jq -r '.compat_sha256 // ""' "$config")
read -r device backing < <(findmnt -rn -T "$work" -o MAJ:MIN,SOURCE)
[[ -b "$backing" && $(findmnt -rn -T "$policy_dir" -o MAJ:MIN) == "$device" ]]
[[ $(docker image inspect "$runtime" --format '{{.Id}}') == "$(jq -er .runtime_id "$config")" ]]
cpus=$(jq -er .limits.cpus "$profile")
mib=$(jq -er .limits.memory_mib "$profile")
io_bps=$(jq -er .limits.io_bytes_per_second "$profile")
tasks=$(jq -er .limits.max_tasks "$profile")
seconds=$(jq -er .limits.timeout_seconds "$profile")
min_mem=$(jq -er .minimum_available_mib "$profile")
disk_bytes=$(jq -er .limits.disk_bytes "$profile")
reserve=$(jq -er .limits.reserve_disk_bytes "$profile")
lease_seconds=$(jq -er .lease_seconds "$config")
(( $(awk '$1 == "MemAvailable:" {print $2}' /proc/meminfo) >= (mib + min_mem) * 1024 ))
(( $(df -B1 --output=avail "$work" | tail -1) >= disk_bytes + reserve ))
mapfile -t services < <(jq -r '.protect_services[]' "$config")
declare -A before=()
for service in "${services[@]}"; do
  systemctl is-active --quiet "$service"
  before[$service]=$(systemctl show "$service" --property=MainPID --value)
done
health_url=$(jq -r '.health_url // ""' "$config")
healthy() {
  local service
  for service in "${services[@]}"; do
    systemctl is-active --quiet "$service" &&
      [[ $(systemctl show "$service" --property=MainPID --value) == "${before[$service]}" ]] || return 1
  done
  [[ -z "$health_url" ]] || curl --noproxy '*' -sS -o /dev/null --max-time 2 "$health_url"
}
healthy

common=(--rm --pull=never --read-only --user 0:0 --cap-drop=ALL --security-opt=no-new-privileges
  --env PYTHONDONTWRITEBYTECODE=1 --env PYTHONPATH=/code --env "PATH=$qemu"
  --mount "type=bind,source=$runtime_dir/code,target=/code,readonly" --entrypoint "$python")
auth=$(jq -er .credential_directory "$config")
docker run "${common[@]}" --name "$broker" --network=host --memory=256m --pids-limit=32 --cpus=1 \
  --mount "type=bind,source=$auth,target=/auth,readonly" \
  --mount "type=bind,source=$work/control,target=/control" --mount "type=bind,source=$work,target=/result,readonly" \
  "$runtime" -m nix_aws worker serve-contained-lease --public-git --job "$job" \
  --credential /auth/worker-auth.json --control /control --nar /result/closure.export --wait "$lease_seconds" \
  > "$logs/broker.log" 2>&1 &
broker_pid=$!
for ((i=0;i<120;i++)); do
  [[ -s "$work/control/lease-deadline" ]] && break
  kill -0 "$broker_pid" 2>/dev/null || break
  sleep 1
done
[[ -s "$work/control/lease-deadline" ]] || { cat "$logs/broker.log"; exit 1; }

python3 - "$work" "$profile" "$image_sha" "$device" <<'PY'
import hashlib
import json
import sys
from pathlib import Path
w = Path(sys.argv[1])
raw = (w / "control/plan.json").read_bytes()
result = json.loads(raw)["store_path"]
request = json.loads(Path(sys.argv[2]).read_text())
request.update(
    image="/image.raw", image_sha256=sys.argv[3], device=sys.argv[4], workspace="/work",
    cache_policy=json.loads((w / "cache-policy.json").read_text()),
    expression="/work/control/plan.json", expression_sha256=hashlib.sha256(raw).hexdigest(),
)
request["output"].update(store_path=result)
(w / "request.json").write_text(json.dumps(request))
PY
plan_sha=$(sha256sum "$work/control/plan.json" | cut -d ' ' -f1)
test -s "$policy_dir/$plan_sha.json"

mapfile -t permit < <(jq -er '.egress_hosts[]' "$config")
egress=()
for host in "${permit[@]}"; do egress+=(--host "$host"); done
docker run "${common[@]}" --name "$proxy" --network=host --memory=256m --pids-limit=64 --cpus=1 \
  --mount "type=bind,source=$work/egress,target=/egress" "$runtime" \
  -m nix_aws.worker_egress serve /egress/proxy.sock --max-bytes "$(jq -er .egress_bytes "$config")" "${egress[@]}" \
  > "$logs/proxy.log" 2>&1 &
proxy_pid=$!
for ((i=0;i<30;i++)); do
  [[ -S "$work/egress/proxy.sock" ]] && break
  kill -0 "$proxy_pid" 2>/dev/null || break
  sleep .2
done
[[ -S "$work/egress/proxy.sock" ]] || { cat "$logs/proxy.log"; exit 1; }

opts=(--name "$builder" --network=none --pids-limit "$tasks" --memory "${mib}m" --device=/dev/kvm
  --cpu-period=100000 --cpu-quota "$((cpus * 100000))"
  --device-read-bps "$backing:$io_bps" --device-write-bps "$backing:$io_bps"
  --ulimit "memlock=$((mib * 2**20)):$((mib * 2**20))"
  --mount "type=bind,source=$work,target=/work"
  --mount "type=bind,source=$logs,target=/logs"
  --mount "type=bind,source=$policy_dir,target=/compiler-policy"
  --mount "type=bind,source=$work/control,target=/work/control,readonly"
  --mount "type=bind,source=$work/egress,target=/egress,readonly"
  --mount "type=bind,source=$runtime_dir/guest.raw,target=/image.raw,readonly")
if [[ -n "$compat" ]]; then
  printf '%s  %s\n' "$compat" "$runtime_dir/close-range-compat.so" | sha256sum --check --status
  opts+=(--env LD_PRELOAD=/close-range-compat.so
    --mount "type=bind,source=$runtime_dir/close-range-compat.so,target=/close-range-compat.so,readonly")
fi
(
  while sleep 5; do
    if ! healthy; then
      printf '%s\n' 'Existing service check failed; stopping the isolated job.'
      docker stop -t 2 "$builder" >/dev/null 2>&1 || true
      exit 1
    fi
  done
) &
monitor_pid=$!
outcome=failed
if timeout --kill-after=5 "$((seconds + 15))" docker run "${common[@]}" "${opts[@]}" "$runtime" \
    -m nix_aws worker build-contained --request /work/request.json --lease-file /work/control/lease-deadline \
    --worker-plan /work/control/plan.json --compiler-cache-policy-dir /compiler-policy --https-proxy /egress/proxy.sock; then
  outcome=success
fi
if docker inspect "$builder" >/dev/null 2>&1; then
  docker rm -f "$builder" >/dev/null
  outcome=failed
fi
if docker inspect "$builder" >/dev/null 2>&1; then exit 1; fi
mark "$outcome"
broker_rc=0
wait "$broker_pid" || broker_rc=$?
broker_pid=
cat "$logs/broker.log"
healthy
printf 'Contained build state: %s\n' "$outcome"
[[ "$broker_rc" == 0 && "$outcome" == success ]]
