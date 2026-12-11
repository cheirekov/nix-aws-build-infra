# Nix Build Service — design

Status: proposal for review. Evolves the existing job mode (Phase 2) into an
agent-oriented, CI-like build service. The cache/bucket stays parked.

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

## Orchestration state machine (Step Functions)

- CheckCache: if `result_path` is substitutable, go to Completed.
- Provision: EC2 Fleet spot (reuse existing fleet logic), budget check first.
- Build/Wait: worker runs autonomously; wait for completion event or marker,
  bounded by the profile TTL.
- Retry decision: transient infra failure -> Provision again (max 3 attempts,
  resume from cache); permanent build/eval error -> Failed.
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

GitHub is a trigger, not the build runtime. A push/PR or workflow_dispatch fires
a webhook to the Job API (API Gateway), which starts the orchestrator. The build
runs on an ephemeral AWS spot worker registered as a self-hosted runner, and the
result is reported back as a GitHub check run.

### GitHub Free Tier cost (verified against official billing docs)

Self-hosted runners are free and do not consume included compute or incur a
platform charge. GitHub Free includes $12/month of compute for GitHub-hosted
runners in private repos (about 2000 Linux minutes); public repos are free on
standard GitHub-hosted runners. A proposed $0.002/min self-hosted charge for
private repos (announced Dec 2025) is not reflected in the current docs; the
design is robust either way because orchestration runs in AWS.

With Step Functions orchestration in AWS plus ephemeral self-hosted AWS workers
and a webhook trigger, GitHub consumption is ~0 minutes / $0 of the $12. The
dynamic runner is the ephemeral spot instance: spun up per job, terminated after,
paid only for build duration. Using GitHub-hosted runners for heavy builds would
instead burn 60-120 minutes per firefox-esr build and exhaust the allowance.

## Skill integration

Evolve `nix-build-router` into the service client: estimate (plan) -> decide
local vs service -> submit (idempotent) -> return control -> status/consume by
substitution. The skill handles vault auth transparently and surfaces only
genuine build errors. The agent invokes the skill, not raw AWS commands.

### Skill synchronization (gears, not fights)

The service uses its own IAM role (instance role for workers, OIDC for GitHub).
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

- Primary orchestrator: Step Functions as the single orchestrator; GitHub is a
  webhook trigger. Chosen for Free Tier cost (self-hosted workers, ~0 GitHub minutes).
- Job identity: target derivation hash (content-addressed, re-submit = cache hit).
- Notification: webhook plus poll, with the cache as the source of truth.

Still open:

- Local private source staging security: dedicated staging bucket (hardened).

## Not a rewrite

The worker + cache + job mode are the portable, working core. This adds the
orchestration layer incrementally. No discard of the existing foundation.
