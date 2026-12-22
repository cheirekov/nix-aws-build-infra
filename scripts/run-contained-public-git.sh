#!/usr/bin/env bash
# Run one evaluator-approved job in a dedicated transient service on the worker.
set -eEuo pipefail
umask 077

check_compiler_cache() {
  local runtime_dir=$1 state=$2 plan_sha=$3 policy_dir image_sha runtime python
  [[ "$plan_sha" =~ ^[0-9a-f]{64}$ ]] || {
    printf 'Invalid compiler cache plan digest\n' >&2
    return 1
  }
  policy_dir=$(jq -er .compiler_cache_directory "$runtime_dir/host.json")
  image_sha=$(jq -er .guest_sha256 "$runtime_dir/host.json")
  runtime=$(jq -er .runtime "$runtime_dir/host.json")
  python=$(jq -er .python "$runtime_dir/host.json")
  [[ $(docker image inspect "$runtime" --format '{{.Id}}') == "$(jq -er .runtime_id "$runtime_dir/host.json")" ]]
  [[ $(findmnt -rn -T "$state" -o MAJ:MIN) == "$(findmnt -rn -T "$policy_dir" -o MAJ:MIN)" ]]
  docker run --rm -i --pull=never --read-only --network=none --user 0:0 --cap-drop=ALL \
    --security-opt=no-new-privileges --pids-limit=32 --memory=128m \
    --env PYTHONDONTWRITEBYTECODE=1 --env PYTHONPATH=/code \
    --mount "type=bind,source=$runtime_dir/code,target=/code,readonly" \
    --mount "type=bind,source=$policy_dir,target=/compiler-cache" \
    --entrypoint "$python" "$runtime" - /compiler-cache /compiler-cache "$plan_sha" "$image_sha" <<'PYTHON'
import sys
from pathlib import Path

from nix_aws.compiler_cache import open_cache_volume

directory, state, plan, image = sys.argv[1:]
try:
    with open_cache_volume(Path(directory) / (plan + ".json"), Path(state), plan, image):
        print("Compiler cache preflight passed")
except (OSError, ValueError) as error:
    raise SystemExit(f"Compiler cache preflight failed: {error}") from None
PYTHON
}

if [[ ${1:-} == --check-compiler-cache ]]; then
  [[ $# == 4 ]] || exit 2
  check_compiler_cache "$2" "$3" "$4"
  exit
fi

# Keep a registered worker available. Each pass serves at most one job from a
# clean attempt directory. The coordinator decides which approved jobs this
# host may take, and its worker mode pauses or drains the host.
if [[ ${1:-} == --agent ]]; then
  [[ $# == 3 ]] || exit 2
  child=
  stop_agent() {
    trap - TERM INT
    if [[ -n "$child" ]]; then
      kill -TERM "$child" 2>/dev/null || true
      wait "$child" || true
    fi
    exit 0
  }
  trap stop_agent TERM INT
  while :; do
    bash "$0" --attempt "$2" any "$3" &
    child=$!
    status=0
    wait "$child" || status=$?
    [[ "$status" == 0 ]] || printf 'Worker attempt ended with status %s\n' "$status"
    sleep 15 &
    child=$!
    wait "$child" || true
  done
fi

# Retry only after the coordinator explicitly requeues the same job and the
# child has released the host lock and removed the previous containers.
if [[ ${1:-} != --attempt ]]; then
  bash "$0" --attempt "$@" &
  attempt_pid=$!
  stop_attempt() {
    kill -TERM "$attempt_pid" 2>/dev/null || true
    wait "$attempt_pid" || true
    exit 143
  }
  trap stop_attempt TERM INT
  status=0
  wait "$attempt_pid" || status=$?
  trap - TERM INT
  [[ "$status" != 0 ]] || exit 0
  [[ "$status" == 75 ]] || exit "$status"
  exec bash "$0" --attempt "$@"
fi
shift

runtime_dir=$1
job=$2
state=$3
[[ "$job" == any || "$job" =~ ^[0-9a-f]{64}$ ]]
[[ "$state" == /* && "$runtime_dir" == "$state/"* ]]
[[ -d "$runtime_dir/code/nix_aws" && -r "$runtime_dir/guest.raw" ]]
config="$runtime_dir/host.json"
profile="$runtime_dir/profile.json"
# Hold the fence until the broker, guest and proxy have stopped. A previously
# deployed supervisor may lack the fence, so verify the Docker inventory too.
exec 9>"$state/.public-git-supervisor.lock"
flock -n 9 || {
  printf 'A worker supervisor already holds the host slot\n' >&2
  exit 1
}
if [[ "$job" == any ]]; then
  # The lock proves that no supervisor owns these leftovers of a killed attempt.
  # Remove them before the broker confirms to the coordinator that work stopped.
  docker ps -a --filter 'name=^/nix-pg-' --format '{{.Names}}' | xargs -r docker rm -f >/dev/null
  find "$state" -xdev -mindepth 1 -maxdepth 1 -type d -name 'public-git-attempt.??????' -exec rm -r -- {} +
fi
existing=$(docker ps -a --filter 'name=^/nix-pg-' --format '{{.Names}}')
[[ -z "$existing" ]] || {
  printf 'Existing worker containers require confirmed cleanup\n' >&2
  exit 1
}
install -d -m 700 "$state/logs"
if [[ "$job" == any ]]; then
  logs=$(mktemp -d "$state/logs/agent.XXXXXX")
else
  logs="$state/logs/$job"
fi
if [[ "$job" != any ]] && ! mkdir -m 700 "$logs" 2>/dev/null; then
  [[ -d "$logs" && ! -L "$logs" ]] || exit 1
  logs=$(mktemp -d "$logs/attempt.XXXXXX")
fi
exec > >(exec tee -a "$logs/supervisor.log" 9>&-) 2>&1

work=$(mktemp -d "$state/public-git-attempt.XXXXXX")
short=${work##*.}
builder="nix-pg-build-$short"
broker="nix-pg-broker-$short"
proxy="nix-pg-proxy-$short"
broker_pid=
proxy_pid=
monitor_pid=
prepare_pid=
retained="$state/.public-git-retained"
incoming="$retained.new"
kept= # The directory above that holds this attempt's finished export.
mark() {
  printf '%s\n' "$1" >"$work/control/.completed"
  mv "$work/control/.completed" "$work/control/completed"
}
container_absent() {
  local matches
  matches=$(docker ps -a --filter "name=^/$1$" --format '{{.Names}}') && [[ -z "$matches" ]]
}
export_usable() {
  [[ -d "$retained" && ! -L "$retained" && -f "$retained/plan-sha" &&
    -f "$retained/closure.export" && ! -L "$retained/closure.export" ]]
}
# Rename before deleting, so an interrupted cleanup leaves no partial export.
drop_export() {
  [[ -e "$1" || -L "$1" ]] || return 0
  mv -T -- "$1" "$work/dropped" && rm -r -- "$work/dropped"
}
# The host retains one export, keyed by the coordinator-approved plan digest.
# Store the new one beside the older one until its delivery outcome is known.
store_export() {
  [[ -s "$work/closure.export" ]] && mkdir -m 700 "$work/retained" &&
    printf '%s\n' "$plan_sha" >"$work/retained/plan-sha" &&
    ln -- "$work/closure.export" "$work/retained/closure.export" &&
    mv -T -- "$work/retained" "$incoming"
}
promote_export() {
  drop_export "$retained" && mv -T -- "$incoming" "$retained"
}
clean() {
  local status=$?
  trap - EXIT
  if [[ -n "$monitor_pid" ]]; then
    kill "$monitor_pid" 2>/dev/null || true
    wait "$monitor_pid" 2>/dev/null || true
  fi
  if [[ -n "$prepare_pid" ]]; then
    kill -TERM "$prepare_pid" 2>/dev/null || true
    wait "$prepare_pid" 2>/dev/null || true
  fi
  docker rm -f "$builder" "$proxy" >/dev/null 2>&1 || true
  if [[ -n "$proxy_pid" ]]; then wait "$proxy_pid" 2>/dev/null || true; fi
  if [[ -n "$broker_pid" ]]; then
    if container_absent "$builder" && [[ -s "$work/control/lease-deadline" && ! -e "$work/control/completed" ]]; then
      mark failed
      timeout 22 tail --pid="$broker_pid" -f /dev/null || true
    fi
    docker rm -f "$broker" >/dev/null 2>&1 || true
    wait "$broker_pid" 2>/dev/null || true
  fi
  for name in "$builder" "$broker" "$proxy"; do
    container_absent "$name" || exit 1
  done
  if [[ "$kept" == "$retained" ]] || { [[ "$kept" == "$incoming" ]] && promote_export; }; then
    printf '%s\n' 'Kept the finished export for a later delivery attempt.'
  fi
  rm -r -- "$work" || exit 1
  # An idle agent pass has no job log worth keeping.
  if [[ "$job" == any ]]; then rm -r -- "$logs"; fi
  exit "$status"
}
trap clean EXIT
trap 'exit 143' TERM
trap 'exit 130' INT
mkdir "$work/control" "$work/egress"
touch "$work/control/not-ready"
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
io_bps=$(jq -er .limits.io_bytes_per_second "$profile")
tasks=$(jq -er .limits.max_tasks "$profile")
seconds=$(jq -er .limits.timeout_seconds "$profile")
min_mem=$(jq -er .minimum_available_mib "$profile")
size_guest() {
  cpus=$(jq -er .limits.cpus "$profile")
  mib=$(jq -er .limits.memory_mib "$profile")
  disk_bytes=$(jq -er .limits.disk_bytes "$profile")
}
size_guest
reserve=$(jq -er .limits.reserve_disk_bytes "$profile")
lease_seconds=$(jq -er .lease_seconds "$config")
# An attempt killed during delivery leaves its complete export here.
if [[ -d "$incoming" ]]; then promote_export; fi
if ! export_usable || (($(date +%s) - $(stat -c %Y "$retained/closure.export") > 86400)); then
  drop_export "$retained"
fi
(($(awk '$1 == "MemAvailable:" {print $2}' /proc/meminfo) >= (min_mem + 256) * 1024))
(($(df -B1 --output=avail "$work" | tail -1) >= reserve))
mapfile -t services < <(jq -r '.protect_services[]' "$config")
declare -A before=()
record_services() {
  local service
  for service in "${services[@]}"; do
    systemctl is-active --quiet "$service" || return 1
    before[$service]=$(systemctl show "$service" --property=MainPID --value)
  done
}
record_services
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

# Advertise only capacity that fits the approved VM, exchange, result copy and host reserve.
python3 - "$profile" "$work/capacity.json" "$(stat -c %s "$runtime_dir/guest.raw")" <<'PY'
import json
import sys
from pathlib import Path

profile = json.loads(Path(sys.argv[1]).read_text())
limits = profile["limits"]
guest_disk = profile.get("guest_disk_bytes", int(sys.argv[3]))
result_disk = profile["output"]["max_bytes"]
if (guest_disk < int(sys.argv[3]) or guest_disk + 2 * result_disk + 3 * 2**20 > limits["disk_bytes"]
        or (profile["guest_memory_mib"] + 384) > limits["memory_mib"]
        or not 4096 <= result_disk <= 8 * 2**30 or result_disk % 512):
    raise SystemExit("VM, result exchange or memory does not fit the approved worker profile")
Path(sys.argv[2]).write_text(json.dumps({
    "guest_cpus": limits["cpus"], "guest_memory_mib": profile["guest_memory_mib"],
    "guest_disk_bytes": guest_disk, "result_disk_bytes": result_disk,
}))
PY

common=(--rm --pull=never --read-only --user 0:0 --cap-drop=ALL --security-opt=no-new-privileges
  --env PYTHONDONTWRITEBYTECODE=1 --env PYTHONPATH=/code --env "PATH=$qemu"
  --mount "type=bind,source=$runtime_dir/code,target=/code,readonly" --entrypoint "$python")
auth=$(jq -er .credential_directory "$config")
# A guest may start only when its full memory and disk fit beside the reserve.
# While the host is idle, a service restart is routine and sets a new baseline.
host_ready() {
  record_services && healthy &&
    (($(awk '$1 == "MemAvailable:" {print $2}' /proc/meminfo) >= (mib + min_mem) * 1024)) &&
    (($(df -B1 --output=avail "$work" | tail -1) >= disk_bytes + reserve))
}
pickup=(--job "$job")
if [[ "$job" == any ]]; then pickup=(--idle-wait 3600); fi
if [[ "$job" != any ]] || host_ready; then unlink "$work/control/not-ready"; fi
docker run "${common[@]}" --name "$broker" --network=host --memory=256m --pids-limit=32 --cpus=1 \
  --mount "type=bind,source=$auth,target=/auth,readonly" \
  --mount "type=bind,source=$work/control,target=/control" --mount "type=bind,source=$work,target=/result,readonly" \
  --mount "type=bind,source=$logs,target=/logs,readonly" \
  "$runtime" -m nix_aws worker serve-contained-lease --public-git --recover-expired "${pickup[@]}" \
  --credential /auth/worker-auth.json --control /control --nar /result/closure.export --wait "$lease_seconds" \
  --console /logs/guest.log --capacity /result/capacity.json \
  >"$logs/broker.log" 2>&1 &
broker_pid=$!
for ((i = 0; i < 120; i++)); do
  [[ -s "$work/control/lease-deadline" ]] && break
  kill -0 "$broker_pid" 2>/dev/null || break
  if [[ "$job" == any ]]; then
    i=0
    if ((SECONDS % 5 == 0)); then
      if host_ready; then rm -f "$work/control/not-ready"; else touch "$work/control/not-ready"; fi
    fi
  fi
  sleep 1
done
if [[ ! -s "$work/control/lease-deadline" ]]; then
  if kill -0 "$broker_pid" 2>/dev/null; then
    cat "$logs/broker.log"
    exit 1
  fi
  broker_rc=0
  wait "$broker_pid" || broker_rc=$?
  broker_pid=
  cat "$logs/broker.log"
  exit "$broker_rc"
fi
if [[ "$job" == any ]]; then
  job=$(cat "$work/control/job")
  [[ "$job" =~ ^[0-9a-f]{64}$ ]]
  ln -sfn "$logs" "$state/logs/$job.latest"
  printf 'Serving job %s\n' "$job"
fi

if [[ -s "$work/control/resources.json" ]]; then
  python3 "$runtime_dir/code/nix_aws/worker_profile.py" "$profile" "$work/control/resources.json" \
    >"$work/profile.json"
  profile="$work/profile.json"
  size_guest
fi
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
if export_usable && [[ $(cat "$retained/plan-sha") == "$plan_sha" ]] &&
  (($(stat -c %s "$retained/closure.export") <= $(jq -er .output.max_bytes "$work/request.json") - 16)); then
  # The current lease authorizes the same immutable output. The broker still
  # rehashes the bytes and the independent publisher verifies the closure.
  ln -- "$retained/closure.export" "$work/closure.export"
  kept=$retained
fi
# Another process may have taken memory between the claim and this point. Hold
# the renewed lease for a short time before giving up on an approved build.
if [[ -z "$kept" && ! -e "$work/control/delivery-only" ]]; then
  for ((i = 0; i < 60; i++)); do
    host_ready && break
    kill -0 "$broker_pid" 2>/dev/null || break
    sleep 5
  done
fi
(
  while sleep 5; do
    if ! healthy ||
      (($(awk '$1 == "MemAvailable:" {print $2}' /proc/meminfo) < min_mem * 1024)) ||
      (($(df -B1 --output=avail "$work" | tail -1) < reserve)); then
      printf '%s\n' 'Host service or resource reserve check failed; stopping the isolated job.'
      printf '%s\n' '{"reason":"host_pressure","cache_shutdown":"unconfirmed"}' >"$work/.host-stop"
      touch "$work/control/host-pressure"
      # The guest container may still be starting. Repeat until cleanup ends this loop.
      while :; do
        docker stop -t 2 "$builder" >/dev/null 2>&1 || true
        sleep 1
      done
    fi
  done
) 9>&- & # A leftover sleep must not hold the host slot.
monitor_pid=$!
if [[ -z "$kept" && -e "$work/control/delivery-only" ]]; then
  outcome=failed
  printf '%s\n' 'The retained export is unavailable for this delivery-only lease.'
elif [[ -z "$kept" ]]; then
  (($(awk '$1 == "MemAvailable:" {print $2}' /proc/meminfo) >= (mib + min_mem) * 1024))
  (($(df -B1 --output=avail "$work" | tail -1) >= disk_bytes + reserve))
  bash "$(dirname "$0")/prepare-compiler-cache.sh" "$config" "$work/control/plan.json" "$image_sha" \
    "$((disk_bytes + reserve))" &
  prepare_pid=$!
  wait "$prepare_pid"
  prepare_pid=
  check_compiler_cache "$runtime_dir" "$work" "$plan_sha"

  mapfile -t permit < <(jq -er '.egress_hosts[]' "$config")
  egress=()
  for host in "${permit[@]}"; do egress+=(--host "$host"); done
  docker run "${common[@]}" --name "$proxy" --network=host --memory=256m --pids-limit=64 --cpus=1 \
    --mount "type=bind,source=$work/egress,target=/egress" "$runtime" \
    -m nix_aws.worker_egress serve /egress/proxy.sock --max-bytes "$(jq -er .egress_bytes "$config")" "${egress[@]}" \
    >"$logs/proxy.log" 2>&1 &
  proxy_pid=$!
  for ((i = 0; i < 30; i++)); do
    [[ -S "$work/egress/proxy.sock" ]] && break
    kill -0 "$proxy_pid" 2>/dev/null || break
    sleep .2
  done
  [[ -S "$work/egress/proxy.sock" ]] || {
    cat "$logs/proxy.log"
    exit 1
  }

  opts=(--name "$builder" --network=none --pids-limit "$tasks" --memory "${mib}m" --device=/dev/kvm
    --cpu-period=100000 --cpu-quota "$((cpus * 100000))"
    --device-read-bps "$backing:$io_bps" --device-write-bps "$backing:$io_bps"
    --ulimit "memlock=$((mib * 2 ** 20)):$((mib * 2 ** 20))"
    --mount "type=bind,source=$work,target=/work"
    --mount "type=bind,source=$logs,target=/logs"
    --mount "type=bind,source=$policy_dir,target=/compiler-policy"
    --mount "type=bind,source=$work/control,target=/work/control,readonly"
    --mount "type=bind,source=$work/egress,target=/egress,readonly"
    --mount "type=bind,source=$runtime_dir/guest.raw,target=/image.raw,readonly")
  if [[ $(jq -r '.adaptive_exchange // false' "$config") == true ]]; then
    opts+=(--env NIX_AWS_ADAPTIVE_EXCHANGE=1)
  fi
  if [[ -n "$compat" ]]; then
    printf '%s  %s\n' "$compat" "$runtime_dir/close-range-compat.so" | sha256sum --check --status
    opts+=(--env LD_PRELOAD=/close-range-compat.so
      --mount "type=bind,source=$runtime_dir/close-range-compat.so,target=/close-range-compat.so,readonly")
  fi
  outcome=failed
  # The host check can fail while the cache is prepared. Start no guest then.
  if [[ ! -e "$work/.host-stop" ]]; then
    # Wait for a tracked child, so a stop request reaches the cleanup trap at once.
    timeout --kill-after=5 "$((seconds + 45))" docker run "${common[@]}" "${opts[@]}" "$runtime" \
      -m nix_aws worker build-contained --request /work/request.json --lease-file /work/control/lease-deadline \
      --worker-plan /work/control/plan.json --compiler-cache-policy-dir /compiler-policy \
      --https-proxy /egress/proxy.sock --outcome-file /work/outcome.json &
    if wait "$!"; then
      outcome=success
    fi
  fi
else
  outcome=success
  printf '%s\n' 'Resuming delivery of the approved export without starting a build guest.'
fi
if ! container_absent "$builder"; then
  docker rm -f "$builder" >/dev/null
  outcome=failed
fi
container_absent "$builder" || exit 1
if [[ "$outcome" == success && -z "$kept" ]] && store_export; then
  kept=$incoming
fi
# The broker offers a delivery retry only when this marker exists.
if [[ -n "$kept" ]]; then touch "$work/control/retention-enabled"; fi
if [[ -f "$work/.host-stop" ]]; then
  mv "$work/.host-stop" "$work/outcome.json"
  outcome=failed
fi
mark "$outcome"
broker_rc=0
wait "$broker_pid" || broker_rc=$?
broker_pid=
if [[ "$broker_rc" == 0 && -n "$kept" ]]; then
  drop_export "$kept"
  kept=
fi
cat "$logs/broker.log"
healthy
printf 'Contained build state: %s\n' "$outcome"
case "$broker_rc" in
  75 | 137 | 143) exit 75 ;;
esac
[[ "$broker_rc" == 0 && "$outcome" == success ]]
