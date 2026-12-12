# Nix Build Service — design

Status: Phase 1 implemented, deployed and live-tested. Evolves the existing job
mode into an agent-oriented, CI-like build service. The cache/bucket stays parked.

## Goal

An AI agent (or GitHub CI) submits a build job and disconnects. A cloud
orchestrator owns the whole build lifecycle — provision, monitor, retry,
publish, cleanup — with its own persistent state. The agent comes back and
consumes the result from the shared cache by substitution.

## Agent ergonomics (the driving principle)

Clean separation of concerns:

- The agent owns the Nix code. It fixes eval/build errors.
- The service owns the infrastructure. It provisions, retries transient
  failures (spot interruption, capacity, tunnel), monitors, publishes, cleans.
- The interface is a simple job contract plus the cache.

Consequences that save agent effort:

- Transient infra failures auto-retry and never reach the agent. Only genuine
  build errors surface, with a structured error (derivation, message, log
  excerpt) so the agent fixes code, not infra.
- Consumption is pure cache substitution. No manual fetch/copy of results.
- Jobs are idempotent and content-addressed (keyed by the target derivation).
  Re-submitting the same inputs returns the same job or a cache hit.
- One structured status call returns state, progress, result path, error, cost.
- A skill wraps submit/status/consume and the auth, so the agent invokes the
  skill instead of reconstructing commands.
- The cache is the completion signal: when the result path is substitutable,
  the build is done. Polling is optional, not required.

## Architecture

```mermaid
flowchart LR
  A[AI agent / skill] -->|submit job| API[Job API]
  G[GitHub push/PR] -->|trigger| API
  API --> O[Orchestrator: Step Functions]
  O -->|provision spot| W[Nix worker AMI]
  W -->|autonomous nix build| W
  W -->|post-build-hook publish| C[(Shared cache S3+CloudFront)]
  W -->|progress/completion events| EB[EventBridge]
  EB --> O
  O -->|retry on transient failure| W
  O -->|state| DB[(DynamoDB jobs)]
  O -->|notify| A
  A -->|substitute result| C
  O --> M[CloudWatch monitoring]
```

## Job contract

Submit input:

```json
{
  "flake": "github:owner/repo/REV or staged-source-ref",
  "attr": "nixosConfigurations.hybrid2gb.config.system.build.toplevel",
  "system": "x86_64-linux",
  "profile": "standard"
}
```

Submit output (idempotent):

```json
{ "job_id": "j-...", "state": "queued", "result_path": "/nix/store/...-toplevel", "deduplicated": false }
```

Status output:

```json
{
  "job_id": "j-...",
  "state": "queued|provisioning|building|retrying|completed|failed",
  "progress": { "built": 145, "total": 812, "current": "firefox-esr" },
  "result_path": "/nix/store/...-toplevel",
  "cached": true,
  "error": { "kind": "build|eval|infra", "derivation": "...", "message": "...", "log_excerpt": "..." },
  "cost_usd": 0.42,
  "attempts": 2
}
```

`job_id` is derived from the target derivation (content-addressed), so identical
inputs deduplicate. `error.kind` separates permanent build/eval errors (surface
to agent) from transient infra errors (auto-retry).

In plain terms, Nix already computes a unique fingerprint for every build from
all of its inputs (source, dependencies, build recipe). That fingerprint is the
`.drv` hash, and we use it as the job id. The same inputs always produce the same
fingerprint, so submitting the same build twice is the same job. The service
returns the existing result instead of building again. Two agents or CI runs that
need the same firefox-esr build trigger one build and both consume it from the
cache. After a failure, re-submitting resumes from the cached derivations and
rebuilds only what is missing.

## Orchestration state machine (Step Functions)

- CheckCache: if `result_path` is substitutable, go to Completed.
- Provision: EC2 Fleet spot (reuse existing fleet logic), budget check first.
- Build/Wait: worker runs autonomously; wait for completion event or marker,
  bounded by the profile TTL.
- Retry decision: transient infra failure -> terminate the previous worker and
  provision again (max 3 attempts, resume from cache); permanent build/eval
  error -> Failed.
- Completed: record result, notify, Cleanup.
- Failed: record structured error, notify, Cleanup.
- Cleanup: terminate worker and release resources (always runs).

Retry policy distinguishes failure kinds via the worker exit code and event
`error.kind`. Spot interruption and capacity errors are transient; a non-zero
nix build with an eval/build error is permanent.

## Worker and events

The worker is the existing AMI `build-job` mode. Extend the post-build-hook to
emit EventBridge events alongside cache publication:

```json
{ "job_id": "j-...", "type": "build_progress|build_completed|build_failed|worker_interrupted",
  "derivation": "...", "built_count": 145, "error": { "kind": "build", "message": "..." } }
```

The worker publishes each completed derivation to the cache (instance role,
vault-independent) and writes a completion marker. On spot interruption the
orchestrator re-provisions; cached derivations substitute, only missing ones
rebuild.

## State, concurrency, budget

- DynamoDB jobs table: job_id, state, inputs, result_path, attempts, cost,
  timestamps. Conditional put for idempotency.
- Concurrency: Step Functions max concurrent executions (budget-driven, e.g. 4).
  Replaces the single global lease with per-job coordination.
- Budget: per-job cost cap (profile TTL x spot price) and a monthly cap checked
  before provisioning. Status reports actual cost.

## Notification

EventBridge completion rule -> SNS (email/webhook) for async notification. The
agent may also poll the status API, or simply substitute the result (the cache
is the completion signal). Notification is optional, not required for correctness.

## GitHub CI/CD integration

GitHub is a trigger and a status display, not the build runtime. A push/PR or
workflow_dispatch fires a webhook to the Job API (API Gateway), which starts the
orchestrator. The build runs on an ephemeral AWS spot worker under the service's
own IAM role. The worker is not a GitHub Actions runner. A small Lambda reports
the result back to GitHub as a check run (status plus a link to the build log).
The trigger maps repo + rev to a build target through a per-repo build config.

This keeps GitHub Actions out of the build path entirely. No GitHub-hosted runner
and no self-hosted runner is used, so no Actions minutes are consumed and the
design is immune to GitHub Actions pricing changes.

### GitHub Free Tier cost (verified live, late 2026)

- GitHub Free includes $12/month of compute for GitHub-hosted runners in private
  repos (about 2000 minutes on a 2-core Linux runner). Public repos are free on
  standard GitHub-hosted runners.
- Self-hosted runners currently cost nothing on GitHub's bill and do not consume
  the included compute. A $0.002/min self-hosted platform fee was announced for
  1 March 2026, then suspended. As of November 2026 it is still suspended.
- This design uses neither hosted nor self-hosted GitHub runners. GitHub
  consumption is 0 minutes / $0 of the $12, regardless of whether the suspended
  fee is reinstated. The only compute cost is the AWS spot worker, paid per second
  for the build duration.

The dynamic runner the operator intuited is exactly this ephemeral spot worker:
spun up per job, terminated after, paid only while building. No idle runner cost.
Using GitHub-hosted runners for heavy builds would instead burn 60-120 minutes
per firefox-esr build and exhaust the $12 allowance.

## Skill integration

Evolve `nix-build-router` into the service client: estimate (plan) -> decide
local vs service -> submit (idempotent) -> return control -> status/consume by
substitution. The skill handles vault auth transparently and surfaces only
genuine build errors. The agent invokes the skill, not raw AWS commands.

### Skill synchronization (gears, not fights)

The service uses its own IAM role (instance role for workers). GitHub integration
uses a webhook secret and a GitHub App token for check runs, not runner OIDC.
The agent vault is needed only for the brief submit call, never for the build.
A vault window expiring mid-build therefore no longer matters, removing the
worst friction: waiting for an unlock while the agent improvises workarounds.

Clear contracts, each skill hands off cleanly to the next:

- `vault-access` owns auth and exposes an "ensure unlocked" primitive: relay the
  approval link once, wait cleanly, no improvisation.
- `nix-build-router` conducts: reads project state via `project-evidence-context`,
  estimates, decides, calls `vault-access` for auth once, submits, disconnects,
  later consumes from the cache. It never bypasses `vault-access`.
- The service builds autonomously under its own role.
- The cache is the consumption interface.

The credential-caching workaround becomes unnecessary because the build does not
depend on the agent vault.

### Concrete skill actions

Separate composable actions, plus one convenience wrapper for short builds:

- `nix-aws plan` — estimate, no auth. Returns local-vs-service recommendation,
  expected time and cost.
- `nix-aws job submit` — brief auth via vault-access, returns job_id, disconnects.
- `nix-aws job status <id>` — no auth, returns structured progress/state/error.
- `nix-aws job consume` — no auth, substitutes the result into the local store.
- `nix-aws build` — convenience wrapper (plan -> approve -> submit -> consume) for
  short builds where waiting is fine.

For long builds the agent uses the separate actions: submit, disconnect, do other
work, come back and consume. The build never occupies the agent's context window.

### Why this is easier for the agent

- One skill call per phase, structured JSON output. No raw AWS CLI reconstruction.
- Auth is delegated to vault-access. The agent never rebuilds credential flows.
- Transient infra failures auto-retry inside the service. The agent sees only
  genuine build errors, with derivation + message + log excerpt.
- Submit then disconnect frees the agent for other work. Consumption is a later
  substitution, not a held connection.
- The cache is the completion signal. The agent can simply try to substitute the
  result path; if it resolves, the build is done. Polling is optional.

## Provider portability

- Portable core: the worker (nix build script in the AMI) and the cache
  (S3-compatible: R2, B2, Hetzner OS, MinIO). This is the sticky value.
- Thin AWS-specific orchestration (Step Functions, DynamoDB, EventBridge) behind
  the Job API interface, so it can be reimplemented elsewhere later.
- Kubernetes is an option only for sustained heavy volume; for bursty builds the
  cluster idle cost and ops burden are not justified.

## Implementation phases

- P1: Job API + DynamoDB state + Step Functions state machine + worker events +
  auto-retry. The core orchestration over the existing worker.
- P2: notification + GitHub trigger + concurrency/budget enforcement.
- P3: skill integration + CloudWatch monitoring dashboard + portability abstraction.

## Open decisions

Resolved:

- Primary orchestrator: Step Functions as the single orchestrator. GitHub is a
  webhook trigger and check-run display, not a build runtime. No GitHub Actions
  runner (hosted or self-hosted) is used, so GitHub minutes stay at 0 and the
  design is immune to Actions pricing changes.
- Job identity: target derivation hash (content-addressed, re-submit = cache hit).
- Notification: webhook plus poll, with the cache as the source of truth.
- Skill shape: separate composable actions (plan/submit/status/consume) plus a
  convenience build wrapper. vault-access owns auth; nix-build-router conducts.

Still open:

- Local private source staging security: dedicated staging bucket (hardened).

## Not a rewrite

The worker + cache + job mode are the portable, working core. This adds the
orchestration layer incrementally. No discard of the existing foundation.

## Implementation status (2026-12-12)

Deployed and live-tested, fast-forwarded into `main` (93 unit tests):

- Content-addressed jobs, the Step Functions orchestrator, the durable jobs table
  and the client `nix-aws job start` path are live and were exercised end to end
  by a real `hybrid2gb` system build.
- The worker writes its own status marker under the builder instance role. A live
  run confirmed the worker reports failure promptly (the execution ended FAILED
  in minutes, not after the full TTL), the cache was reused across attempts, and
  the Step Functions terminal reflects the real outcome.

Fixes landed in the deployed pass:

- The builder role gained `ssm:PutParameter` and `ssm:GetParameter` on
  `jobs/*`, so the worker can report completed or failed instead of failing with
  AccessDenied.
- The state machine now ends in a Fail state on build failure, cleans up the
  previous worker before a timeout or spot retry provisions again, stores cost as
  a number so the monthly budget engages, and separates the per-attempt build
  deadline from the 93-day table TTL.
- The watchdog no longer sweeps the job status parameters that `job status` and
  `job consume` read.
- The SSO operator policy document gained the states and jobs-parameter
  permissions required by `job start`, `status` and `fetch`.

The live test surfaced a genuine build error, not an infrastructure one: the
watchdog derivation test `test_select_fd` fails with `OSError: [Errno 24] Too
many open files` under the build sandbox. That is a project-level derivation
override owned by the build-target repository, not by this infrastructure.

Pending:

- P2: GitHub webhook trigger plus check-run reporting, concurrency/budget enforcement.
- P3: skill integration (nix-build-router service client), CloudWatch dashboard,
  portability abstraction.

## Concrete orchestration spec

Job input (client to StartExecution):

```json
{
  "job_id": "<drv hash>",
  "installable": ".#nixosConfigurations.hybrid2gb.config.system.build.toplevel",
  "system": "x86_64-linux",
  "profile": "standard",
  "out_path": "/nix/store/...-toplevel",
  "drv_path": "/nix/store/...-toplevel.drv",
  "source_kind": "s3|flake|git",
  "source_ref": "staging/<job_id>/src.tar.zst or a flake reference",
  "attempts": 0
}
```

DynamoDB jobs table (`<project>-jobs`, pay-per-request, PITR, TTL on expires_at):
job_id (hash), state, installable, system, profile, out_path, result_path, attempts,
cost_usd, build_deadline, instance_id, fleet_id, launch_template_id, created_at,
ended_at, expires_at (history garbage collection at 93 days).

State machine: CheckCache -> Reserve -> Provision -> WaitBuild(30s) -> CheckStatus
-> {completed or failed -> Finalize; interrupted or timeout -> RetryChoice;
building -> WaitBuild}. RetryChoice: attempts < 3 -> CleanupRetry -> Provision,
else Finalize. Finalize -> Cleanup -> DoneChoice -> Succeeded or Failed. A cache
hit or dedup goes straight to Succeeded. CleanupRetry terminates the previous
worker before a retry provision, so a timeout or spot interruption never double
bills. The terminal reflects the build outcome, so a failed build ends the
execution with a Fail state. Provision Catch -> Finalize. Lambda tasks retry
transient service errors (3x, backoff 2).

Failure kinds: `build` (nix build or eval error, permanent, surfaces to the agent),
`infra` (spot interruption, TTL timeout, capacity, budget; transient retries or a
clean failure). The worker writes error.kind=build with a log excerpt; the
orchestrator sets error.kind=infra for interruption and timeout.

TTL per profile: standard 4h, large 10h. The per-attempt build deadline is
`build_deadline`, distinct from `expires_at`, which is the 93-day table history
TTL. `cost_usd` is stored as a number so the monthly budget ceiling engages
before provisioning.
