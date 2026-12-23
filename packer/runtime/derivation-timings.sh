#!/usr/bin/env bash

# Print {"name-version": seconds} for the longest derivations this machine built
# since a time. Nix creates the log of a derivation when its build starts and
# closes it when the build ends. A rebuild reuses the file and keeps its birth
# time, so this holds only on a fresh worker.
# Downloads with a fixed hash are left out, since they would take the few places.
derivation_timings() {
  local since=$1 minimum=${2:-5} logs=${3:-/nix/var/log/nix/drvs} store=${4:-/nix/store}
  local seconds name drv kept=0
  find "${logs}" -type f -name '*.drv*' -newermt "@$((since - 1))" -exec stat -c '%W %Y %n' {} + |
    awk -v since="${since}" -v minimum="${minimum}" '
      # A birth time of 0 means the filesystem does not record one.
      $1 >= since && $2 - $1 >= minimum {
        count = split($3, parts, "/")
        name = parts[count - 1] parts[count]
        sub(/\.drv(\.bz2)?$/, "", name)
        print $2 - $1, name
      }' |
    sort -rn |
    while read -r seconds name; do
      drv="${store}/${name}.drv"
      # A fixed-output derivation names a hash algorithm and a hash for its output.
      if ((kept < 8)) && ! grep -qE '^Derive\(\[\("out","[^"]*","[^"]+","[^"]+"\)' "${drv}" 2>/dev/null; then
        printf '%s %s\n' "${seconds}" "${name:33}"
        kept=$((kept + 1))
      fi
    done |
    jq -cRn 'reduce (inputs | capture("^(?<seconds>[0-9]+) (?<name>.+)$")) as $item
      ({}; .[$item.name[0:80]] = ([.[$item.name[0:80]] // 0, ($item.seconds | tonumber)] | max))'
}
