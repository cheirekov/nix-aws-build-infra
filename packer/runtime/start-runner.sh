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
nix_bin_dir=/nix/var/nix/profiles/default/bin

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

cat >>/etc/nix/nix.conf <<EOF
substituters = ${cache_url} https://cache.nixos.org
trusted-public-keys = ${trusted_cache_keys} cache.nixos.org-1:6NCHdD59X431o0gWypbMrAURkbJ16ZPMQFGspcDShjY=
post-build-hook = /opt/nix-aws-build-infra/bin/post-build-hook.sh
narinfo-cache-negative-ttl = 300
EOF
systemctl restart nix-daemon.service

/opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl \
  -a fetch-config \
  -m ec2 \
  -s \
  -c file:/etc/nix-aws-runner/amazon-cloudwatch-agent.json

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
  systemctl enable --now ssh.service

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
  job_id="$(jq -er .job_id <<<"${run_config}")"
  installable="$(jq -er .installable <<<"${run_config}")"
  source_kind="$(jq -er .source_kind <<<"${run_config}")"
  source_ref="$(jq -er .source_ref <<<"${run_config}")"
  status_parameter="/${project_name}/jobs/${job_id}/status"
  job_dir=/run/nix-aws-job
  install -d -m 0755 "${job_dir}"
  src="${job_dir}/src"
  if [[ "${source_kind}" == "s3" ]]; then
    aws_retry aws s3 cp "s3://${cache_bucket}/${source_ref}" "${job_dir}/src.tar.zst" --region "${aws_region}"
    install -d -m 0755 "${src}"
    tar --zstd -xf "${job_dir}/src.tar.zst" -C "${src}"
  elif [[ "${source_kind}" == "git" ]]; then
    git clone "${source_ref}" "${src}"
  else
    src="${source_ref}"
  fi
  log "job ${job_id} building ${installable} (source ${source_kind})"
  build_log="${job_dir}/build.log"
  set +e
  if [[ -d "${src}" ]]; then
    (cd "${src}" && PATH="${runner_path}" nix build "${installable}" --out-link "${job_dir}/result") 2>&1 | tee "${build_log}"
  else
    PATH="${runner_path}" nix build "${installable}" --out-link "${job_dir}/result" 2>&1 | tee "${build_log}"
  fi
  build_status=${PIPESTATUS[0]}
  set -e
  result_path=""
  if [[ -e "${job_dir}/result" ]]; then
    result_path="$(readlink -f "${job_dir}/result")"
  fi
  if ((build_status == 0)); then
    marker="$(jq -cn --arg state completed --arg result "${result_path}" --argjson code 0 '{state:$state,result_path:$result,exit_code:$code}')"
  else
    excerpt="$(tail -n 40 "${build_log}" 2>/dev/null || true)"
    message="$(tail -n 1 "${build_log}" 2>/dev/null || true)"
    marker="$(jq -cn --arg state failed --arg result "${result_path}" --argjson code "${build_status}" \
      --arg message "${message}" --arg excerpt "${excerpt}" \
      '{state:$state,result_path:$result,exit_code:$code,error:{kind:"build",message:$message,log_excerpt:$excerpt}}')"
  fi
  aws_retry aws ssm put-parameter --region "${aws_region}" --name "${status_parameter}" --type String --value "${marker}" --overwrite >/dev/null
  log "job ${job_id} finished (exit ${build_status}); shutting down"
  shutdown -h now
  exit "${build_status}"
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
