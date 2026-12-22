#!/usr/bin/env bash

# Bytes behind a partition. Boot partitions may precede the root partition, so
# comparing only the disk and partition sizes would report space in use as free.
unclaimed_tail_bytes() {
  local disk_bytes=$1 start_sector=$2 part_bytes=$3
  printf '%s\n' "$((disk_bytes - start_sector * 512 - part_bytes))"
}

# Read only the AMI's mounted ext4 root device. Never discover a writable
# device from repository content or from a message sent to the instance.
build_disk_sample() {
  local source fstype parent partition disk_bytes part_bytes start tail_bytes fs_bytes size free status=ready
  read -r size free < <(df -B1 --output=size,avail /nix/store | tail -n 1) || return
  read -r source fstype < <(findmnt -no SOURCE,FSTYPE --target /) || return
  if [[ "${fstype}" != ext4 || ! -b "${source}" ||
    "$(stat -c %d /)" != "$(stat -c %d /nix/store)" ]]; then
    status=unsupported
  else
    parent="$(lsblk -dnro PKNAME "${source}")"
    partition="$(cat "/sys/class/block/${source##*/}/partition" 2>/dev/null)" || partition=
    if [[ ! "${parent}" =~ ^nvme[0-9]+n[0-9]+$ || ! "${partition}" =~ ^[0-9]+$ ]]; then
      status=unsupported
    else
      disk_bytes="$(blockdev --getsize64 "/dev/${parent}")" || return
      part_bytes="$(blockdev --getsize64 "${source}")" || return
      start="$(cat "/sys/class/block/${source##*/}/start")" || return
      tail_bytes="$(unclaimed_tail_bytes "${disk_bytes}" "${start}" "${part_bytes}")"
      fs_bytes="$(LC_ALL=C tune2fs -l "${source}" | awk '
        /^Block count:/ { count = $3 }
        /^Block size:/ { size = $3 }
        END { if (count && size) printf "%.0f\n", count * size; else exit 1 }
      ')" || return
      if ((disk_bytes > $1 * 2 ** 30)); then
        status=unsupported
      elif ((tail_bytes > 2 ** 30 || part_bytes - fs_bytes > 2 ** 30)); then
        status=growing
        # A previous invocation may already have grown the partition.
        if ((tail_bytes > 2 ** 30)) &&
          ! TMPDIR=/run timeout 20s growpart "/dev/${parent}" "${partition}" >&2; then
          status=resize_failed
        fi
        if [[ "${status}" == growing ]]; then
          if timeout 20s resize2fs "${source}" >&2; then
            read -r size free < <(df -B1 --output=size,avail /nix/store | tail -n 1) || return
            status=ready
          else
            status=resize_failed
          fi
        fi
      fi
    fi
  fi
  jq -cn --arg status "${status}" --argjson free "${free}" --argjson size "${size}" \
    --argjson sampled_at "$(date +%s)" \
    '{status:$status,free_bytes:$free,size_bytes:$size,sampled_at:$sampled_at}'
}
