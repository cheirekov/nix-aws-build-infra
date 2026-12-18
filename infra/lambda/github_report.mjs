import { sign } from "node:crypto";

async function github(path, token, method = "GET", data) {
  const response = await fetch(`https://api.github.com${path}`, {
    method,
    headers: {
      Authorization: `Bearer ${token}`,
      Accept: "application/vnd.github+json",
      "Content-Type": "application/json",
      "User-Agent": "nix-aws-build-infra",
    },
    body: data === undefined ? undefined : JSON.stringify(data),
    redirect: "error",
    signal: AbortSignal.timeout(8000),
  });
  if (!response.ok) throw new Error(`GitHub API returned ${response.status} for ${method} ${path}`);
  return response.json();
}

function appJWT(appId, pem) {
  const encode = (value) => Buffer.from(JSON.stringify(value)).toString("base64url");
  const now = Math.floor(Date.now() / 1000);
  const claims = `${encode({ alg: "RS256", typ: "JWT" })}.${encode({ iat: now - 60, exp: now + 480, iss: appId })}`;
  return `${claims}.${sign("sha256", Buffer.from(claims), pem).toString("base64url")}`;
}

export async function publish(job, appId, privateKey) {
  const { repository, repository_id: repositoryId, commit, attribute, run_id: runId, execution } = job.github;
  const repo = `/repos/${repository}`;
  const jwt = appJWT(appId, privateKey);
  const installation = await github(`${repo}/installation`, jwt);
  const { token } = await github(`/app/installations/${installation.id}/access_tokens`, jwt, "POST", {
    repository_ids: [Number(repositoryId)],
    permissions: { checks: "write" },
  });
  const completed = job.state === "completed"
    && (!job.deduplicated || job.deduplicated_state === "completed")
    && job.cache_verified === true;
  const name = `Nix AWS / ${attribute} / ${job.system} / ${job.profile} / ${job.workload}`;
  const workerReasons = {
    cleanup_pending: "cleanup",
    expired: "timeout",
    cache_failed: "cache",
    failed: "attempt_limit",
  };
  const reason = job.cleanup_error ? "cleanup"
    : (job.shared_worker?.detail?.outcome?.reason ?? job.error?.kind
      ?? workerReasons[job.worker_status] ?? "infrastructure");
  const reasons = {
    build: "The derivation build failed.",
    verification: "The repository verification script failed.",
    cache_unknown: "The project cache could not establish whether the signed result exists.",
    cache: "The result could not be published and read from the cache.",
    oom: "The build worker ran out of memory.",
    heartbeat_lost: "The build worker stopped reporting.",
    timeout: "The approved build window expired.",
    cleanup: "The orchestrator could not confirm resource cleanup.",
    attempt_limit: "The worker could not deliver a result within the allowed attempts.",
    build_deadline: "The worker began controlled shutdown at its approved build deadline.",
    progress_unverified: "The worker could not confirm build progress within the observation window.",
    cancelled: "The build was cancelled.",
    lease_lost: "The worker lost its execution lease.",
    startup_failed: "The isolated build guest failed before compilation.",
    build_failed: "The isolated build did not finish successfully.",
    export_failed: "The worker could not export the built result.",
    host_pressure: "The worker stopped to protect the host's available resources.",
    shutdown_unconfirmed: "The worker could not confirm an orderly guest shutdown.",
    transfer_failed: "The worker could not transfer the result within the approved window.",
    delivery_retry: "Delivery could not finish after retrying the retained result.",
    delivery_deadline: "The staged result needs a fresh publication window.",
    result_too_large: "The build finished but the closure exceeded its result disk capacity.",
    guest_memory_unverified: "Guest memory protection could no longer be verified.",
    resource_mismatch: "The approved worker cannot meet the build's requested resources.",
    disk_space: "The worker had insufficient disk capacity for build or publication.",
    cancelled: "The operator requested cancellation.",
  };
  const reused = (job.execution_policy === "shared-closure" && job.shared_attempt === 0)
    || (job.deduplicated && job.deduplicated_state === "completed");
  const deduplicatedActive = job.deduplicated
    && !["completed", "failed"].includes(job.deduplicated_state);
  const outcome = completed
    ? `${reused ? "Reused signed result" : "Published"} ${job.result_path}`
    : deduplicatedActive
      ? "An equivalent build is already active. See its originating GitHub Actions run."
      : (Object.hasOwn(reasons, reason) ? reasons[reason]
        : "AWS could not complete the build. See the Step Functions execution.");
  const summary = !completed && job.operator_action?.reason === "disk_capacity"
    ? `${outcome} Review the disk budget and check the cache before submitting another build.`
    : outcome;
  const check = {
    name, external_id: execution, status: "completed", conclusion: completed ? "success" : "failure",
    details_url: `https://github.com/${repository}/actions/runs/${runId}`,
    output: { title: completed ? (reused ? "Signed closure verified in cache" : "Build, verification and cache publication passed") : "AWS build failed", summary },
  };
  // Find the check for this execution after a lost response, without touching
  // checks created by another attempt or App.
  const list = `${repo}/commits/${commit}/check-runs?filter=all&app_id=${encodeURIComponent(appId)}&check_name=${encodeURIComponent(name)}&per_page=100`;
  let existing;
  for (let page = 1; !existing; page += 1) {
    const { check_runs: runs } = await github(`${list}&page=${page}`, token);
    existing = runs.find((run) => run.external_id === execution);
    if (runs.length < 100) break;
  }
  if (existing) {
    await github(`${repo}/check-runs/${existing.id}`, token, "PATCH", check);
  } else {
    await github(`${repo}/check-runs`, token, "POST", { ...check, head_sha: commit });
  }
}

export async function handler(job) {
  const { REPOSITORIES, GITHUB_APP_ID, GITHUB_APP_KEY_ARN, SUBMISSIONS_TABLE } = process.env;
  const repositories = JSON.parse(REPOSITORIES);
  if (!Object.hasOwn(repositories, job.github.repository)
      || String(repositories[job.github.repository]) !== job.github.repository_id
      || !/^[a-f0-9]{40}$/.test(job.github.commit)) {
    throw new Error("Unregistered GitHub repository or invalid commit");
  }
  const arn = job.github_authorization?.execution_arn;
  if (typeof arn !== "string" || !arn.endsWith(`:${job.github.execution}`)) {
    throw new Error("GitHub report is missing the execution identity");
  }
  const { DynamoDBClient, GetItemCommand } = await import("@aws-sdk/client-dynamodb");
  const { Item } = await new DynamoDBClient().send(new GetItemCommand({
    TableName: SUBMISSIONS_TABLE, Key: { execution_arn: { S: arn } }, ConsistentRead: true,
  }));
  checkSubmission(job, Item?.job?.S);
  const { SecretsManagerClient, GetSecretValueCommand } = await import("@aws-sdk/client-secrets-manager");
  const secret = await new SecretsManagerClient().send(
    new GetSecretValueCommand({ SecretId: GITHUB_APP_KEY_ARN }),
  );
  await publish(job, GITHUB_APP_ID, secret.SecretString);
}

export function checkSubmission(job, serialized) {
  const saved = serialized ? JSON.parse(serialized) : {};
  const fields = ["repository", "repository_id", "commit", "attribute", "run_id", "run_attempt", "execution"];
  if (!saved.github || fields.some((field) => saved.github[field] !== job.github[field])
      || ["system", "profile", "workload", "execution_policy"].some((key) => saved[key] !== job[key])) {
    throw new Error("This execution is not bound to the authenticated GitHub submission");
  }
  if (job.execution_policy === "shared-closure" && job.state === "completed"
      && (typeof saved.result_path !== "string" || saved.result_path !== job.result_path)) {
    throw new Error("Shared closure result is not bound to the evaluator approval");
  }
}
