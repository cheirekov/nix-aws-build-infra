#!/usr/bin/env bash
set -euo pipefail

log_file=/var/log/nix-aws-runner.log
exec > >(tee -a "${log_file}") 2>&1

project_name="$(</etc/nix-aws-runner/project-name)"
aws_region="$(</etc/nix-aws-runner/aws-region)"
run_parameter="$(</etc/nix-aws-runner/run-parameter)"

log() {
  printf '[runner-bootstrap] %s\n' "$*"
}

aws_retry() {
  local attempt
  for ((attempt = 1; attempt <= 12; attempt++)); do
    if "$@"; then
      return 0
    fi
    if ((attempt == 12)); then
      log "AWS request failed after ${attempt} attempts" >&2
      return 1
    fi
    log "AWS request failed (attempt ${attempt}/12); retrying in 5 seconds" >&2
    sleep 5
  done
}

log "loading one-time configuration ${run_parameter}"
run_config="$(aws_retry aws ssm get-parameter \
  --region "${aws_region}" \
  --name "${run_parameter}" \
  --with-decryption \
  --query Parameter.Value \
  --output text)"

run_mode="$(jq -r '.mode // "github-runner"' <<<"${run_config}")"
if [[ "${run_mode}" == "build-job" ]]; then
  job_id="$(jq -er .job_id <<<"${run_config}")"
  attempt_token="$(jq -r '.attempt_token // ""' <<<"${run_config}")"
  job_parameter="/${project_name}/jobs/${job_id}"
  if [[ -n "${attempt_token}" ]]; then
    job_parameter+="/${attempt_token}"
  fi
  status_parameter="${job_parameter}/status"
  heartbeat_pid=
  disk_monitor_pid=
  phase_file="/run/nix-aws-job-phase"
  disk_sample_file="/run/nix-aws-job-disk"
  publication_scratch_file="/run/nix-aws-job-publication-scratch"
  disk_limit="$(jq -er '(.adaptive_disk_max_gib // 0) | select(type == "number" and . == floor and . >= 0 and . <= 1024)' <<<"${run_config}")"
  if ((disk_limit > 0)); then
    # shellcheck source=/dev/null
    source /opt/nix-aws-build-infra/bin/grow-build-disk.sh
  fi
  printf '%s\n' bootstrap >"${phase_file}"
  status_published=false
  # Invoked by the EXIT trap below.
  # shellcheck disable=SC2329
  build_job_exit() {
    local code=$?
    if [[ "${status_published}" != true ]]; then
      # Use a short write here so a broken SSM connection cannot prevent termination.
      local fallback
      fallback="$(jq -cn --arg phase "$(cat "${phase_file}" 2>/dev/null || printf bootstrap)" \
        '{state:"failed",error:{kind:"infra",message:("worker exited during " + $phase)}}')"
      timeout 15s aws ssm put-parameter --region "${aws_region}" --name "${status_parameter}" \
        --type String --value "${marker:-${fallback}}" \
        --overwrite >/dev/null || true
    fi
    if [[ -n "${heartbeat_pid}" ]]; then
      kill "${heartbeat_pid}" 2>/dev/null || true
    fi
    if [[ -n "${disk_monitor_pid}" ]]; then
      kill "${disk_monitor_pid}" 2>/dev/null || true
    fi
    log "job ${job_id} exited (code ${code}); shutting down"
    shutdown -h now
  }
  trap build_job_exit EXIT
  if [[ -n "${attempt_token}" ]]; then
    if ((disk_limit > 0)); then
      (
        trap - EXIT
        while true; do
          if [[ "$(cat "${phase_file}")" != bootstrap ]]; then
            if sample="$(build_disk_sample "${disk_limit}")"; then
              printf '%s\n' "${sample}" >"${disk_sample_file}.tmp"
              mv "${disk_sample_file}.tmp" "${disk_sample_file}"
            fi
          fi
          sleep 10
        done
      ) &
      disk_monitor_pid=$!
    fi
    (
      trap - EXIT
      while true; do
        phase="$(cat "${phase_file}" 2>/dev/null || printf bootstrap)"
        bytes=0
        if [[ "${phase}" == nix_build ]]; then
          bytes="$(stat -Lc %s /run/nix-aws-job-build-log 2>/dev/null || printf 0)"
        fi
        disk=null
        if ((disk_limit > 0)) && [[ -f "${disk_sample_file}" ]]; then
          disk="$(cat "${disk_sample_file}")" || disk=null
        fi
        scratch=0
        if [[ "${phase}" == cache_publish && -f "${publication_scratch_file}" ]]; then
          scratch="$(cat "${publication_scratch_file}")" || scratch=0
          [[ "${scratch}" =~ ^[0-9]+$ ]] || scratch=0
        fi
        heartbeat="$(jq -cn --arg phase "${phase}" --argjson bytes "${bytes}" --argjson disk "${disk}" \
          --argjson scratch "${scratch}" \
          '{phase:$phase,log_bytes:$bytes} + (if $disk == null then {} else {disk:$disk} end)
           + (if $scratch == 0 then {} else {publication_scratch_bytes:$scratch} end)')"
        AWS_MAX_ATTEMPTS=2 timeout 15s aws ssm put-parameter --region "${aws_region}" \
          --name "${job_parameter}/heartbeat" --type String --value "${heartbeat}" --overwrite >/dev/null ||
          log "could not write worker heartbeat"
        sleep "$((disk_limit > 0 ? 20 : 60))"
      done
    ) &
    heartbeat_pid=$!
  fi
fi
nix_bin_dir=/nix/var/nix/profiles/default/bin
# NixOS keeps /etc/nix/nix.conf in the store and includes a file for each job.
nix_conf=/etc/nix/nix.conf
if [[ -L "${nix_conf}" ]]; then
  nix_conf=/etc/nix-aws-runner/nix.conf
fi

if [[ ! -x "${nix_bin_dir}/nix" ]]; then
  log "Nix executable is missing from ${nix_bin_dir}"
  exit 1
fi
runner_path="${nix_bin_dir}:${PATH}"

provisioner_config="$(aws_retry aws ssm get-parameter \
  --region "${aws_region}" \
  --name "/${project_name}/config/provisioner" \
  --query Parameter.Value \
  --output text)"
cache_public_key="$(aws_retry aws ssm get-parameter \
  --region "${aws_region}" \
  --name "/${project_name}/config/cache-public-key" \
  --query Parameter.Value \
  --output text)"
cache_local_public_key="$(aws_retry aws ssm get-parameter \
  --region "${aws_region}" \
  --name "/${project_name}/config/cache-local-public-key" \
  --query Parameter.Value \
  --output text)"

cache_bucket="$(jq -er .cache_bucket <<<"${provisioner_config}")"
cache_url="$(jq -er .cache_url <<<"${provisioner_config}")"
if [[ "${run_mode}" == "remote-builder" || "${run_mode}" == "build-job" ]]; then
  signing_secret="$(jq -er .local_cache_signing_secret_arn <<<"${provisioner_config}")"
else
  signing_secret="$(jq -er .cache_signing_secret_arn <<<"${provisioner_config}")"
fi
signing_key_file=/run/nix-cache-signing-key

aws_retry aws secretsmanager get-secret-value \
  --region "${aws_region}" \
  --secret-id "${signing_secret}" \
  --query SecretString \
  --output text >"${signing_key_file}"
chown root:gha-runner "${signing_key_file}"
chmod 0640 "${signing_key_file}"

cache_store_url="s3://${cache_bucket}?region=${aws_region}&compression=zstd&parallel-compression=true&write-nar-listing=true&secret-key=${signing_key_file}"
build_manifest_file=/run/nix-aws-build-infra/built-paths
install -d -m 0755 /run/nix-aws-build-infra
install -m 0644 /dev/null "${build_manifest_file}"
trusted_cache_keys="${cache_public_key}"
if [[ "${cache_local_public_key}" == *:* ]]; then
  trusted_cache_keys+=" ${cache_local_public_key}"
fi
install -m 0644 /dev/null /etc/nix-aws-runner/cache.env
{
  printf 'AWS_REGION=%q\n' "${aws_region}"
  printf 'NIX_CACHE_BUCKET=%q\n' "${cache_bucket}"
  printf 'NIX_CACHE_URL=%q\n' "${cache_url}"
  printf 'NIX_CACHE_PUBLIC_KEY=%q\n' "${cache_public_key}"
  printf 'NIX_CACHE_SIGNING_KEY_FILE=%q\n' "${signing_key_file}"
  printf 'NIX_CACHE_STORE_URL=%q\n' "${cache_store_url}"
  printf 'NIX_AWS_BUILT_PATHS_FILE=%q\n' "${build_manifest_file}"
} >/etc/nix-aws-runner/cache.env

substituters="${cache_url} https://cache.nixos.org"
public_keys="${trusted_cache_keys} cache.nixos.org-1:6NCHdD59X431o0gWypbMrAURkbJ16ZPMQFGspcDShjY="
managed_cache_policy=false
if [[ "${run_mode}" == "build-job" ]]; then
  max_jobs="$(jq -er '(.max_jobs // 2) | select(type == "number" and . > 0 and floor == .)' <<<"${run_config}")"
  cores="$(jq -er '(.cores // 4) | select(type == "number" and . > 0 and floor == .)' <<<"${run_config}")"
  if jq -e '.cache_policy != null' <<<"${run_config}" >/dev/null; then
    managed_cache_policy=true
    substituters="$(jq -er '.cache_policy.substituters | select(length > 0 and all(.[]; test("^https://[^[:space:]#]+$"))) | join(" ")' <<<"${run_config}")"
    public_keys="$(jq -er '.cache_policy.trusted_public_keys | select(length > 0 and all(.[]; test("^[A-Za-z0-9._-]+:[A-Za-z0-9+/=]+$"))) | join(" ")' <<<"${run_config}")"
    printf 'accept-flake-config = false\nrequire-sigs = true\n' >>"${nix_conf}"
  fi
  printf 'max-jobs = %s\ncores = %s\n' "${max_jobs}" "${cores}" >>"${nix_conf}"
  # Advertise the feature explicitly for local scheduling of browser builds.
  printf 'extra-system-features = big-parallel\n' >>"${nix_conf}"
  # Keep the daemon alive when a build child is OOM-killed, so its cgroup
  # counters remain readable and Nix can return the build error.
  install -d /run/systemd/system/nix-daemon.service.d
  printf '[Service]\nOOMPolicy=continue\n' >/run/systemd/system/nix-daemon.service.d/build-job.conf
  systemctl daemon-reload
  log "job ${job_id} parallelism: max-jobs=${max_jobs}, cores=${cores}"
fi

cat >>"${nix_conf}" <<EOF
substituters = ${substituters}
trusted-public-keys = ${public_keys}
post-build-hook = /opt/nix-aws-build-infra/bin/post-build-hook.sh
narinfo-cache-negative-ttl = 300
EOF
systemctl restart nix-daemon.service

cloudwatch_control=/opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl
if [[ -x "${cloudwatch_control}" ]]; then # NixOS starts the agent at boot.
  "${cloudwatch_control}" \
    -a fetch-config \
    -m ec2 \
    -s \
    -c file:/etc/nix-aws-runner/amazon-cloudwatch-agent.json
fi

if [[ "${run_mode}" == "remote-builder" ]]; then
  session_id="$(jq -er .session_id <<<"${run_config}")"
  authorized_key="$(jq -er .authorized_key <<<"${run_config}")"
  expires_at="$(jq -er .expires_at <<<"${run_config}")"
  ready_parameter="/${project_name}/sessions/${session_id}/ready"

  install -d -m 0700 -o nixremote -g nixremote /home/nixremote/.ssh
  printf '%s\n' "${authorized_key}" >/home/nixremote/.ssh/authorized_keys
  chown nixremote:nixremote /home/nixremote/.ssh/authorized_keys
  chmod 0600 /home/nixremote/.ssh/authorized_keys
  ssh-keygen -A
  install -d -m 0755 /etc/ssh/sshd_config.d
  cat >/etc/ssh/sshd_config.d/90-nix-aws-remote-builder.conf <<'EOF'
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
PubkeyAuthentication yes
AllowUsers nixremote
EOF
  systemctl start ssh.service

  host_key="$(base64 -w0 /etc/ssh/ssh_host_ed25519_key.pub)"
  ready_value="$(jq -cn \
    --arg host_key "${host_key}" \
    --arg session_id "${session_id}" \
    --arg system "$(uname -m)" \
    '{host_key:$host_key,session_id:$session_id,machine:$system}')"
  aws_retry aws ssm put-parameter \
    --region "${aws_region}" \
    --name "${ready_parameter}" \
    --type String \
    --value "${ready_value}" \
    --overwrite >/dev/null
  unset authorized_key ready_value run_config

  log "remote builder ${session_id} is ready"
  while (("$(date +%s)" < expires_at)); do
    sleep 60
  done
  log "remote builder ${session_id} reached its TTL; shutting down"
  shutdown -h now
  exit 0
fi

if [[ "${run_mode}" == "build-job" ]]; then
  installable="$(jq -er .installable <<<"${run_config}")"
  expires_at="$(jq -er '.expires_at | select(type == "number" and . > 0 and . == floor)' <<<"${run_config}")"
  # shellcheck source=/dev/null
  source /opt/nix-aws-build-infra/bin/publish-result.sh
  source_kind="$(jq -er .source_kind <<<"${run_config}")"
  source_ref="$(jq -er .source_ref <<<"${run_config}")"
  required_free_gib="$(jq -er '.required_free_gib // 0' <<<"${run_config}")"
  estimated_result_gib="$(jq -er '.result_gib // 0' <<<"${run_config}")"
  available_disk_bytes() {
    df -B1 --output=avail "$1" | tail -n 1
  }
  job_dir=/nix/var/nix/nix-aws-job
  if ((required_free_gib > 0)); then
    available="$(available_disk_bytes /nix/store)"
    if [[ "$(stat -c %d /nix/store)" != "$(stat -c %d /tmp)" ]] ||
      ((available < required_free_gib * 2 ** 30)); then
      marker="$(jq -cn --argjson needed "$required_free_gib" --argjson available "$available" '
        {state:"failed", error:{kind:"resource_mismatch",message:"EC2 build filesystems cannot provide the approved disk capacity",
          required_free_gib:$needed, available_bytes:$available}}')"
      exit 1
    fi
  fi
  install -d -m 0755 "${job_dir}"
  src="${job_dir}/src"
  printf '%s\n' source >"${phase_file}"
  if [[ "${source_kind}" == "s3" ]]; then
    aws_retry aws s3 cp "s3://${cache_bucket}/${source_ref}" "${job_dir}/src.tar.zst" --region "${aws_region}"
    install -d -m 0755 "${src}"
    tar --zstd -xf "${job_dir}/src.tar.zst" -C "${src}"
  elif [[ "${source_kind}" == "git" ]]; then
    git clone "${source_ref}" "${src}"
  elif [[ "${source_kind}" == "github" ]]; then
    commit="$(jq -er '.commit | select(test("^[a-f0-9]{40}$"))' <<<"${run_config}")"
    git init --quiet "${src}"
    GIT_TERMINAL_PROMPT=0 git -C "${src}" fetch --no-tags --depth=1 "${source_ref}" "${commit}"
    git -C "${src}" checkout --quiet --detach FETCH_HEAD
    [[ "$(git -C "${src}" rev-parse HEAD)" == "${commit}" ]]
    log "job ${job_id} checked out commit ${commit}"
  else
    src="${source_ref}"
  fi
  log "job ${job_id} building ${installable} (source ${source_kind})"
  build_log="${job_dir}/build.log"
  ln -sfn "${build_log}" /run/nix-aws-job-build-log
  oom_kills() {
    local service group events
    for service in nix-aws-runner.service nix-daemon.service; do
      group="$(systemctl show --property=ControlGroup --value "${service}")"
      events="/sys/fs/cgroup${group}/memory.events"
      if [[ -n "${group}" && -r "${events}" ]]; then
        awk '$1 == "oom_kill" { print $2 }' "${events}"
      fi
    done | awk '{ count += $1 } END { print count + 0 }'
  }
  oom_before="$(oom_kills)"
  started_at="$(date +%s)"
  # Compiler output shows progress in CloudWatch and to the orchestrator.
  nix_flags=(--print-build-logs)
  if [[ "${managed_cache_policy}" == true ]]; then
    # Keep stored interactive flake approvals out of the managed build.
    export XDG_DATA_HOME="${job_dir}/nix-data"
    nix_flags+=(--no-accept-flake-config)
  fi
  if [[ "${source_kind}" == "github" ]]; then
    nix_flags+=(--no-write-lock-file --no-update-lock-file)
  fi
  if [[ -d "${src}" ]]; then
    cd "${src}"
  fi
  set +e
  printf '%s\n' nix_build >"${phase_file}"
  log "job ${job_id} phase=nix_build"
  if jq -e '.resume != null' <<<"${run_config}" >/dev/null; then
    # shellcheck source=/dev/null
    source /opt/nix-aws-build-infra/bin/resume-build.sh
    guest_conf="max-jobs = ${max_jobs}
cores = ${cores}
substituters = ${substituters}
trusted-public-keys = ${public_keys}
extra-system-features = big-parallel
narinfo-cache-negative-ttl = 300"
    if [[ "${managed_cache_policy}" == true ]]; then
      guest_conf+=$'\naccept-flake-config = false\nrequire-sigs = true'
    else
      guest_conf+=$'\naccept-flake-config = true'
    fi
    PATH="${runner_path}" resume_build "${job_dir}" "${installable}" "${src}" "${guest_conf}" \
      "$(jq -er .resume.memory_mib <<<"${run_config}")" "$(jq -er .resume.cpus <<<"${run_config}")" \
      "$(jq -er .resume.disk_gib <<<"${run_config}")" "${nix_flags[@]}" </dev/null 2>&1 | tee "${build_log}"
    build_status=${PIPESTATUS[0]}
    if ((build_status == 75)); then
      set -e
      # The volume must be quiet before the orchestrator releases this machine.
      resume_release_state
      marker="$(jq -cn '{state:"failed",exit_code:75,result_path:"",
        error:{kind:"spot_interruption",message:"the worker stopped its build after the interruption notice"}}')"
      aws_retry timeout 15s aws ssm put-parameter --region "${aws_region}" --name "${status_parameter}" \
        --type String --value "${marker}" --overwrite >/dev/null
      status_published=true
      # EC2 reclaims the machine within the notice. The trap would end it sooner.
      sleep 150
      exit 0
    fi
    resume_release_state || log "the state volume stays mounted until shutdown"
  else
    PATH="${runner_path}" nix build "${nix_flags[@]}" "${installable}" --out-link "${job_dir}/result" </dev/null 2>&1 | tee "${build_log}"
    build_status=${PIPESTATUS[0]}
  fi
  set -e
  result_path=""
  if [[ -e "${job_dir}/result" ]]; then
    result_path="$(readlink -f "${job_dir}/result")"
  fi
  kind=build
  disk_failure=null
  if ((build_status != 0 && "$(oom_kills)" > oom_before)); then
    kind=oom
  elif ((build_status != 0)) && grep -Fxq 'The build guest ran out of memory' "${build_log}"; then
    kind=oom
  elif ((build_status == 70)) && jq -e '.resume != null' <<<"${run_config}" >/dev/null; then
    kind=resume_infra
  elif ((build_status != 0)) && grep -Fq 'No space left on device' "${build_log}"; then
    kind=disk_space
    disk_failure="$(jq -cn --arg phase nix_build --argjson free "$(available_disk_bytes /nix/store)" \
      '{phase:$phase,available_bytes:$free}')"
  fi
  if ((build_status == 0)) && [[ "${source_kind}" == "github" ]]; then
    printf '%s\n' verification >"${phase_file}"
    verification="$(jq -r '.verification // ""' <<<"${run_config}")"
    if [[ -n "${verification}" ]]; then
      script="$(realpath -e -- "${src}/${verification}" || true)"
      if [[ "${script}" != "${src}/"* || ! -f "${script}" ]]; then
        printf 'Verification script must resolve to a file in the exact checkout\n' | tee -a "${build_log}"
        build_status=1
      else
        # Repository tests run with read-only system files and no instance network.
        systemd-run --quiet --wait --pipe --collect --uid=nobody \
          --working-directory="${src}" --property=PrivateNetwork=yes \
          --property=PrivateTmp=yes --property=ProtectSystem=strict \
          --property=NoNewPrivileges=yes --property=PrivateDevices=yes \
          /usr/bin/bash "${script}" "${job_dir}/result" 2>&1 | tee -a "${build_log}" ||
          build_status=1
      fi
      kind=verification
    fi
  fi
  if ((build_status == 0)); then
    kind=cache
    printf '%s\n' cache_publish >"${phase_file}"
    log "job ${job_id} phase=cache_publish"
    if ((required_free_gib > 0)); then
      # Report the realized closure now that Nix knows its exact paths.
      if stats="$("${nix_bin_dir}/nix" path-info --json --recursive "${result_path}" |
        jq -ce '[.[] | .narSize] | select(length > 0 and all(.[]; type == "number")) |
          {nar_bytes:add,largest_nar_bytes:max}')"; then
        log "job ${job_id} phase=cache_publish estimated_result_gib=${estimated_result_gib} closure=${stats}"
        largest="$(jq -er .largest_nar_bytes <<<"${stats}")"
        available="$(available_disk_bytes "${job_dir}")"
        required=$((largest + 128 * 2 ** 20))
        printf '%s\n' "${required}" >"${publication_scratch_file}.tmp"
        mv "${publication_scratch_file}.tmp" "${publication_scratch_file}"
        if ((available < required && disk_limit > 0)); then
          # Keep the realized output rooted while the controller has a chance
          # to react to the pressure sample and the kernel sees the resize.
          wait_deadline=$(($(date +%s) + 180))
          while ((available < required && $(date +%s) < wait_deadline && \
          $(date +%s) + 120 < expires_at)); do
            sleep 5
            available="$(available_disk_bytes "${job_dir}")"
          done
        fi
        if ((available < required)); then
          kind=disk_space
          disk_failure="$(jq -cn --arg phase cache_publish --argjson free "$available" \
            --argjson required "$required" --argjson closure "$(jq -er .nar_bytes <<<"${stats}")" \
            '{phase:$phase,available_bytes:$free,required_bytes:$required,closure_bytes:$closure}')"
          printf 'Publication requires scratch for a %s byte NAR and the disk reserve\n' "${largest}" | tee -a "${build_log}"
          build_status=1
        fi
      else
        printf 'Unable to measure the realized closure for delivery\n' | tee -a "${build_log}"
        build_status=1
      fi
    fi
    if ((build_status == 0)); then
      # The post-build hook is best effort. Require the complete closure here,
      # even when nix build reused an already substituted output.
      if ! publish_result "${expires_at}" "${nix_bin_dir}/nix" "${cache_store_url}" "${cache_url}" \
        "${job_dir}" "${result_path}" 2>&1 | tee -a "${build_log}"; then
        printf 'The worker could not verify the published closure within its approved window\n' |
          tee -a "${build_log}"
        build_status=1
      fi
      if ((build_status == 0)); then
        log "job ${job_id} phase=cache_verified result=${result_path}"
      fi
    fi
  fi
  cache_verified=false
  if ((build_status == 0)) && [[ "${kind}" == cache ]] && [[ "${result_path}" == /nix/store/* ]]; then
    cache_verified=true
  fi
  if ((build_status == 0)); then
    marker="$(jq -cn --arg state completed --arg result "${result_path}" --argjson code 0 --argjson verified "${cache_verified}" \
      '{state:$state,result_path:$result,exit_code:$code,cache_verified:$verified,cache_verification:(if $verified then "full-closure" else null end)}')"
  else
    excerpt="$(tail -n 40 "${build_log}" | tail -c 1900)"
    message="$(tail -n 1 "${build_log}" | tail -c 200)"
    if [[ "${kind}" == "oom" ]]; then
      message="kernel recorded an OOM kill in the worker or Nix daemon cgroup"
    fi
    marker="$(jq -cn --arg state failed --arg result "${result_path}" --argjson code "${build_status}" \
      --arg kind "${kind}" --arg message "${message}" --arg excerpt "${excerpt}" --argjson disk "$disk_failure" \
      '{state:$state,result_path:$result,exit_code:$code,error:({kind:$kind,message:$message,log_excerpt:$excerpt}
        + (if $disk == null then {} else {disk:$disk} end))}')"
    if (
      export LC_ALL=C
      ((${#marker} > 3000))
    ); then
      marker="$(jq -c 'del(.error.log_excerpt)' <<<"${marker}")"
    fi
  fi
  daemon_cgroup="$(systemctl show --property=ControlGroup --value nix-daemon.service)"
  peak_file="/sys/fs/cgroup${daemon_cgroup}/memory.peak"
  memory_peak=0
  # The host daemon did not run a resumable build, so it has no numbers to give.
  resumable="$(jq -r '.resume != null' <<<"${run_config}")"
  if [[ "${resumable}" != true && -n "${daemon_cgroup}" && -r "${peak_file}" ]]; then
    memory_peak="$(<"${peak_file}")"
  fi
  marker="$(jq -c --argjson seconds "$(($(date +%s) - started_at))" \
    --argjson peak "${memory_peak}" --argjson jobs "${max_jobs}" --argjson cores "${cores}" \
    '.metrics = {seconds:$seconds,daemon_peak_bytes:$peak,max_jobs:$jobs,cores:$cores}' <<<"${marker}")"
  if ((build_status == 0)) && [[ "${resumable}" != true ]]; then
    # nix-aws advise learns from these. Losing them must not fail a finished build.
    # shellcheck source=/dev/null
    if source /opt/nix-aws-build-infra/bin/derivation-timings.sh &&
      timings="$(derivation_timings "${started_at}")" &&
      timed="$(jq -c --argjson timings "${timings}" --arg system "$(uname -m)-linux" \
        --argjson threads "$(nproc)" \
        '.metrics += {system:$system, derivations:$timings,
           vcpus:(if .metrics.cores > 0 then [.metrics.cores, $threads] | min else $threads end)}' <<<"${marker}")"; then
      marker="${timed}"
    fi
  fi
  aws_retry timeout 15s aws ssm put-parameter --region "${aws_region}" --name "${status_parameter}" --type String --value "${marker}" --overwrite >/dev/null
  status_published=true
  exit 0
fi

if [[ "${run_mode}" != "github-runner" ]]; then
  log "unsupported runtime mode ${run_mode}"
  exit 2
fi

repository_url="$(jq -er .repository_url <<<"${run_config}")"
registration_token="$(jq -er .registration_token <<<"${run_config}")"
runner_name="$(jq -er .runner_name <<<"${run_config}")"
runner_labels="$(jq -er .runner_labels <<<"${run_config}")"

# The registration token is useful once; remove its encrypted parameter before
# any repository code starts executing.
aws_retry aws ssm delete-parameter --region "${aws_region}" --name "${run_parameter}"
unset run_config

if [[ ! -d /opt/actions-runner-dist ]]; then
  log "this image has no GitHub Actions runner"
  exit 2
fi
rm -rf /opt/actions-runner
cp -a /opt/actions-runner-dist /opt/actions-runner
chown -R gha-runner:gha-runner /opt/actions-runner

log "registering ${runner_name} for ${repository_url}"
runuser -u gha-runner -- env PATH="${runner_path}" /opt/actions-runner/config.sh \
  --unattended \
  --ephemeral \
  --disableupdate \
  --url "${repository_url}" \
  --token "${registration_token}" \
  --name "${runner_name}" \
  --labels "${runner_labels}" \
  --work _work
unset registration_token

log "starting one-job runner"
set +e
runuser -u gha-runner -- env PATH="${runner_path}" /opt/actions-runner/run.sh
runner_status=$?
set -e

log "runner exited with status ${runner_status}; shutting down"
shutdown -h now
exit "${runner_status}"
