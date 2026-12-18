#!/usr/bin/env bash

# Retry delivery while the exact realized output is still rooted on this worker.
# Exit 75 when the approved time window cannot accommodate another operation.
publish_result() {
  local deadline=$1 nix=$2 destination=$3 public_cache=$4 scratch=$5 result=$6
  local round remaining copy_complete=false

  [[ "${result}" == /nix/store/* ]] || return 1
  for ((round = 1; round <= 3; round++)); do
    # A copy can succeed remotely while its client sees a connection failure.
    # A verified complete closure makes a second upload unnecessary.
    if ((round > 1)) || [[ "${copy_complete}" == true ]]; then
      if verify_published_result "${deadline}" "${nix}" "${public_cache}" "${result}"; then
        return 0
      fi
    fi

    if [[ "${copy_complete}" == false ]]; then
      remaining=$((deadline - $(date +%s)))
      ((remaining > 10)) || return 75
      # Leave room to verify even when a stalled copy uses its entire slice.
      if TMPDIR="${scratch}" timeout -k 5s "$((remaining * 3 / 4))s" \
        "${nix}" copy --option narinfo-cache-negative-ttl 0 --to "${destination}" "${result}"; then
        copy_complete=true
        if verify_published_result "${deadline}" "${nix}" "${public_cache}" "${result}"; then
          return 0
        fi
      fi
    fi

    if ((round < 3)); then
      remaining=$((deadline - $(date +%s)))
      ((remaining > 10)) || return 75
      printf '[cache-publish] delivery round %s failed; retrying on the same worker\n' "${round}" >&2
      sleep 5
    fi
  done
  return 1
}

verify_published_result() {
  local deadline=$1 nix=$2 public_cache=$3 result=$4 remaining
  remaining=$((deadline - $(date +%s) - 5))
  ((remaining > 0)) || return 75
  timeout -k 5s "$((remaining < 300 ? remaining : 300))s" "${nix}" store verify \
    --store "${public_cache}" --sigs-needed 1 --option narinfo-cache-negative-ttl 0 \
    --recursive "${result}"
}
