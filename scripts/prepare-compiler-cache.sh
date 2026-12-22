#!/usr/bin/env bash
# Give one approved plan a private compiler cache volume for its project.
# The host supervisor calls this while it holds the worker slot, so no guest is
# using a volume. Operator configuration in host.json is optional:
#   compiler_cache.default_volume_bytes and max_total_bytes
#   compiler_cache.projects["owner/repository"].scope and volume_bytes
set -eEuo pipefail
umask 077

config=$1
plan=$2
image_sha=$3
held=$4 # Bytes that must stay free for this job and the host reserve.
minimum=$((2 ** 30))

fail() {
  printf 'Compiler cache: %s\n' "$1" >&2
  exit 1
}
[[ "$image_sha" =~ ^[0-9a-f]{64}$ && "$held" =~ ^[0-9]+$ ]] || fail 'invalid arguments'
directory=$(jq -er .compiler_cache_directory "$config")
[[ "$directory" == /* && -d "$directory" && ! -L "$directory" && $(stat -c %a "$directory") == 700 ]] ||
  fail 'the cache directory must be private'
repository=$(jq -er .repository "$plan")
system=$(jq -er .system "$plan")
plan_sha=$(sha256sum "$plan" | cut -d ' ' -f1)
policy="$directory/$plan_sha.json"

setting() {
  jq -r --arg repository "$repository" "$1" "$config"
}
volume_name() {
  printf '%s.raw\n' "$(printf %s "$1" | sha256sum | cut -d ' ' -f1)"
}
public_scope=nix-build-service/public-github
default_bytes=$(setting '.compiler_cache.default_volume_bytes // 17179869184')
total_limit=$(setting '.compiler_cache.max_total_bytes // 137438953472')
# Always take the scope from the current configuration, so an operator can move
# a project to another cache even for a plan that ran before.
# shellcheck disable=SC2016 # jq expands $repository.
scope=$(setting '.compiler_cache.projects[$repository].scope // ""')
[[ -n "$scope" ]] || scope="$public_scope/$repository/$system"
# shellcheck disable=SC2016 # jq expands $repository.
wanted=$(setting '.compiler_cache.projects[$repository].volume_bytes // ""')
[[ -n "$wanted" ]] || wanted=$default_bytes
[[ "$scope" =~ ^[a-zA-Z0-9][a-zA-Z0-9._/-]{0,255}$ ]] || fail 'invalid scope'
for value in "$default_bytes" "$wanted" "$total_limit"; do
  [[ "$value" =~ ^[1-9][0-9]{0,14}$ ]] || fail 'invalid size'
done
((wanted >= 16 * 2 ** 20 && wanted % 2 ** 20 == 0)) || fail 'invalid volume size'
volume="$directory/$(volume_name "$scope")"

# Keep disk maintenance behind every other process on the host. Wait for a
# tracked child, so a stop request ends the work at once.
child=
stop() {
  trap - TERM INT
  if [[ -n "$child" ]]; then
    kill -TERM "$child" 2>/dev/null || true
    wait "$child" || true
  fi
  exit 143
}
trap stop TERM INT
background() {
  local result=0
  timeout 900 ionice -c3 nice -n 19 "$@" &
  child=$!
  wait "$child" || result=$?
  child=
  return "$result"
}
# The caller holds the worker slot, so these belong to a killed preparation.
find "$directory" -maxdepth 1 -type f \( -name 'volume.??????' -o -name 'policy.??????' \) -delete
# Measure the filesystem, since removing a sparse file frees less than its size.
available() {
  printf '%s\n' "$(($(df -B1 --output=avail "$directory" | tail -1) - held))"
}

usable() {
  local status=0
  [[ -f "$volume" && ! -L "$volume" ]] || return 1
  [[ $(stat -c '%u %h %a' "$volume") == "$(id -u) 1 600" ]] || return 1
  (($(stat -c '%b * %B' "$volume") >= $(stat -c %s "$volume"))) || return 1
  # Replay the journal after an interrupted guest. Attempt a full repair only
  # when the automatic check cannot finish.
  background e2fsck -p "$volume" >/dev/null 2>&1 || status=$?
  ((status < 4)) && return 0
  status=0
  background e2fsck -fy "$volume" >/dev/null 2>&1 || status=$?
  ((status < 4))
}
declare -A reserved=()
while IFS= read -r name; do
  reserved[$(volume_name "$name")]=1
done < <(jq -r --arg public "$public_scope" --arg system "$system" '(.compiler_cache.projects // {}) | to_entries[] |
  if (.value.scope // "") == "" then "\($public)/\(.key)/\($system)" else .value.scope end' "$config")
used() {
  find "$directory" -maxdepth 1 -type f -name '*.raw' -printf '%s\n' | awk '{sum += $1} END {printf "%.0f\n", sum}'
}

if usable; then
  action=reused
else
  [[ ! -L "$volume" ]] || fail 'the cache volume cannot be a symbolic link'
  action=created
  if [[ -e "$volume" ]]; then
    unlink "$volume"
    action=replaced
  fi
  # Remove the least recently used projects that the operator did not reserve.
  while IFS=$'\t' read -r _ name; do
    (($(used) + wanted > total_limit || wanted > $(available))) || break
    [[ -z ${reserved[$name]:-} ]] || continue
    unlink "$directory/$name"
    printf 'Compiler cache: removed the least recently used volume %s\n' "$name"
  done < <(find "$directory" -maxdepth 1 -type f -name '*.raw' -printf '%T@\t%f\n' | sort -n)
  room=$((total_limit - $(used)))
  free=$(available)
  ((room <= free)) || room=$free
  # A smaller cache costs hits, while refusing the job costs the whole build.
  ((wanted <= room)) || wanted=$((room / 2 ** 20 * 2 ** 20))
  ((wanted >= minimum || wanted >= default_bytes)) || fail "only $room bytes remain for a cache volume"
  pending=$(mktemp "$directory/volume.XXXXXX")
  trap 'unlink "$pending" 2>/dev/null || true' EXIT
  truncate -s "$wanted" "$pending"
  background mkfs.ext4 -q -F -E nodiscard "$pending"
  fallocate --keep-size -l "$wanted" "$pending"
  mv -T -- "$pending" "$volume"
  trap - EXIT
fi
touch "$volume"
size=$(stat -c %s "$volume")
pending=$(mktemp "$directory/policy.XXXXXX")
jq -n --arg scope "$scope" --arg plan "$plan_sha" --arg image "$image_sha" --argjson bytes "$size" \
  '{scope: $scope, plan_sha256: $plan, image_sha256: $image, volume_bytes: $bytes}' >"$pending"
mv -T -- "$pending" "$policy"
printf 'Compiler cache: %s %s bytes for %s\n' "$action" "$size" "$scope"
