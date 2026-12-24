#!/usr/bin/env bash

# Build in a guest whose memory survives a Spot interruption. The state volume
# is the only extra EBS disk and the orchestrator attaches it after launch.

resume_state_mount=/var/lib/nix-aws-state

resume_state_device() {
  local root
  root="/dev/$(lsblk -dnro PKNAME "$(findmnt -no SOURCE /)")"
  lsblk -dnpo NAME,SERIAL | awk -v root="$root" '$1 != root && $2 ~ /^vol/ {print $1}'
}

# Succeed only for a readable device without any known signature. The contents of
# a new volume are unspecified, so they may differ from zeros. An ext4 magic
# number without a valid superblock may be a damaged saved state.
resume_state_is_new() {
  local device=$1 magic probe=0
  magic="$(
    set -o pipefail
    dd if="${device}" bs=1024 skip=1 count=1 status=none | od -An -tx1 -j56 -N2 | tr -d ' \n'
  )" || magic=
  blkid -p "${device}" >/dev/null 2>&1 || probe=$?
  printf 'State volume %s: blkid=%s ext4_magic=%s\n' "${device}" "${probe}" "${magic:-unreadable}"
  [[ "${magic}" =~ ^[0-9a-f]{4}$ && "${magic}" != 53ef ]] && ((probe == 2))
}

resume_mount_state() {
  local device='' type
  # The orchestrator attaches the volume on its next status check.
  for _ in $(seq 120); do
    device="$(resume_state_device)"
    [[ -b "${device}" ]] && break
    sleep 5
  done
  lsblk -dpo NAME,SERIAL,SIZE,TYPE || true
  if [[ ! -b "${device}" ]]; then
    printf 'The state volume did not appear\n'
    return 1
  fi
  if resume_state_is_new "${device}"; then
    printf 'Formatting the new state volume\n'
    mkfs.ext4 -q "${device}" || {
      printf 'The state volume could not be formatted\n'
      return 1
    }
  else
    type="$(blkid -p -o value -s TYPE "${device}" 2>/dev/null)" || type=
    if [[ "${type}" != ext4 ]]; then
      printf 'The state volume has unexpected contents and was not formatted\n'
      return 1
    fi
  fi
  install -d -m 0700 "${resume_state_mount}"
  mount -t ext4 "${device}" "${resume_state_mount}" || {
    printf 'The state volume could not be mounted\n'
    return 1
  }
}

# The files the guest reads on its first boot.
# Arguments: DIRECTORY INSTALLABLE SOURCE NIX_CONF FLAG...
resume_write_task() {
  local task=$1 installable=$2 source=$3 nix_conf=$4
  shift 4
  rm -rf "${task}"
  install -d -m 0700 "${task}"
  printf '%s\n' "${installable}" >"${task}/installable"
  printf '%s\n' "$@" >"${task}/flags"
  printf '%s\n' "${nix_conf}" >"${task}/nix.conf"
  if [[ -d "${source}" ]]; then
    cp -a "${source}" "${task}/source"
  fi
}

# Return the status of the build, 75 after an interruption notice, or 70 when
# the infrastructure failed and another machine may continue.
# The result is left in the host store with a root at JOB_DIR/result.
# Arguments: JOB_DIR INSTALLABLE SOURCE NIX_CONF MEMORY_MIB CPUS DISK_GIB FLAG...
resume_build() {
  local job_dir=$1 installable=$2 source=$3 nix_conf=$4 memory=$5 cpus=$6 disk=$7
  shift 7
  local state="${resume_state_mount}/guest" image="${job_dir}/guest-image" nix="${nix_bin_dir:?}" status code result
  # shellcheck source=/dev/null
  source /opt/nix-aws-build-infra/bin/resume.env
  # EC2 instances with nested virtualization are Intel.
  [[ -c /dev/kvm ]] || modprobe kvm_intel
  resume_mount_state || return 70
  if [[ ! -f "${state}/config.json" ]]; then
    # The image belongs to this worker. The cache hook must not upload it.
    "${nix}/nix-build" "${RESUME_GUEST_NIX}" --arg nixpkgs "${RESUME_NIXPKGS}" --out-link "${image}" \
      --option post-build-hook '' || return 70
    resume_write_task "${job_dir}/task" "${installable}" "${source}" "${nix_conf}" "$@"
  fi
  set +e
  # Repository code runs in the guest. Its network must not reach the instance
  # credentials, while the VPC resolver stays available.
  "${RESUME_PYTHON}" -B /opt/nix-aws-build-infra/bin/resume_vm.py \
    --state "${state}" --image "${image}/nixos.img" --task "${job_dir}/task" --qemu "${RESUME_QEMU}" \
    --memory-mib "${memory}" --cpus "${cpus}" --disk-gib "${disk}" --output-gib "${disk}" \
    --bandwidth "${RESUME_BANDWIDTH:-400}" --result "${job_dir}/resume.json" -- \
    systemd-run --scope --quiet --property=IPAddressDeny=link-local \
    --property=IPAddressDeny=fd00:ec2::/32 --property=IPAddressAllow=169.254.169.253
  status=$?
  set -e
  if ((status == 28)); then
    return 1 # The log names the full volume.
  elif ((status == 75)); then
    return 75
  elif ((status != 0)); then
    return 70
  fi
  if [[ "$(jq -r .imds "${job_dir}/resume.json")" != blocked ]]; then
    printf 'The guest could reach the instance credentials\n'
    return 70
  fi
  code="$(jq -er .code "${job_dir}/resume.json")" || return 70
  if ((code != 0)); then
    if [[ "$(jq -r '.oom // false' "${job_dir}/resume.json")" == true ]]; then
      printf 'The build guest ran out of memory\n'
    fi
    return "${code}"
  fi
  result="$(jq -er .result "${job_dir}/resume.json")" || return 70
  "${nix}/nix-store" --import <"${state}/output.img" >/dev/null || return 70
  "${nix}/nix-store" --realise "${result}" --add-root "${job_dir}/result" >/dev/null
}

resume_release_state() {
  sync
  ! mountpoint -q "${resume_state_mount}" || umount "${resume_state_mount}"
}
