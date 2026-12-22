# Integration: local builds, cache reuse, and CI

## Authentication modes

The public template defaults to the scoped `nix-aws-build` Identity Center (SSO)
profile and the `NixAwsBuildOperator` role gate. A private single-operator
deployment can instead take credentials from the unlocked Codex Vault Desktop
broker without changing that default.

Set the mode in the ignored `.deployment/auth.json` (shape in
`deployment.auth.example.json`):

```json
{
  "auth_mode": "vault",
  "vault_environment": "YOUR_VAULT_ENVIRONMENT",
  "aws_profile": "YOUR_VAULT_PROFILE",
  "operator_role_pattern": ":assumed-role/YOUR_OPERATOR_ROLE/",
  "aws_region": "eu-central-1"
}
```

`scripts/run-with-auth.sh <args>` reads the hint. With `auth_mode` absent or
`sso` it execs `nix-aws` directly. With `vault` it wraps the CLI in
`codex-vault aws exec --environment <env>` and sets `NIX_AWS_PROFILE` and
`NIX_AWS_OPERATOR_ROLE_PATTERN`, so the existing CLI role gate accepts the
Vault role. The caller must unlock the Vault window first; the
`nix-build-router` skill relays the approval link when it is locked.

This is an explicit opt-in that broadens privilege to the Vault role for a
private deployment. The public SSO default and the GitHub OIDC CI path stay
unchanged. The hint holds no secrets and stays out of version control.

## Auto-publishing locally built outputs

The goal is that everything built locally which no public upstream cache already
serves ends up in our signed cache, so every project and CI job can substitute it
later.

Capture happens in two places. The daemon post-build-hook records every locally
built output (`OUT_PATHS`) to `/var/lib/nix-aws/local-builds.jsonl`. Install it
with `scripts/install-local-hook.sh` (sudo, idempotent, restarts `nix-daemon`).
`nix-aws build` also writes a `.built-paths` manifest next to its raw log, so
reconciliation works even before the hook is installed.

Installing the hook needs root for `/etc/nix/nix.conf` and the daemon restart.
The Codex sandbox sets no-new-privileges, so run `scripts/install-local-hook.sh`
in a normal terminal with sudo. `cache push-local` works without the hook for the
manifests that `nix-aws build` writes.

Reconcile with:

```console
nix-aws cache push-local
nix-aws cache push-local --since-days 7
nix-aws cache push-local ./result
```

`push-local` gathers recorded outputs, skips paths already reconciled, drops
paths a public substituter serves (`NIX_AWS_PUBLIC_SUBSTITUTERS`, default
`https://cache.nixos.org`), drops paths already in our cache, and publishes the
rest with the same semantics as `cache push`.

### Self-containment constraint

A Nix binary cache must be self-contained: every reference of a published path
has to be valid in that same cache. This was verified locally —
`nix copy --no-recursive` to a binary cache fails with
`cannot add ... because the reference ... is not valid`. We therefore cannot
exclude public-cache references at upload time. The public filter applies to the
output paths (is this output already available upstream?), and the required
closure is copied recursively, skipping paths already present in our cache. The
common base closure is uploaded once and reused; later pushes are small deltas.

Local publishing uses the isolated `nix-aws-local-1` signing key from Secrets
Manager in a mode-0600 runtime file that is removed after use.

## Cache layering

Order substituters so the cheapest source wins: upstream public base
(`https://cache.nixos.org`, and for nix2office also
`https://cache.cyberus-linux.com`) followed by our CloudFront cache, then build
only the misses. `scripts/render-client-config.sh` emits the client fragment;
keep `cache.nixos.org` as a fallback. Aligning nixpkgs pins across projects and
warming a shared base closure amortizes a one-time mass rebuild over every
project that shares the pin.

## Estimation and approval

`nix-aws plan --system <system> --profile standard <installable>` runs
`nix build --dry-run`, parses derivations to build versus paths to fetch,
estimates build time from the per-derivation `build-telemetry.jsonl` ledger, and
reports remote Spot cost. The `nix-build-router` skill uses the recommendation
(`substitute`, `local`, `ask-remote`) to build locally under a threshold and ask
the operator above it. Thresholds default to 5 minutes and USD 0.50
(`NIX_AWS_LOCAL_THRESHOLD_MIN`, `NIX_AWS_LOCAL_THRESHOLD_USD`). A cold cache
reports low confidence.

## Remote build robustness

Three fixes keep long remote builds reliable.

Substituters and negative TTL. `builder_nix_config` sets a sane
`narinfo-cache-negative-ttl` (default 300s, `NIX_AWS_NARINFO_NEGATIVE_TTL`) and a
clean substituter list (project cache plus `NIX_AWS_PUBLIC_SUBSTITUTERS`),
clearing inherited `extra-substituters`. This stops an irrelevant upstream cache
from stalling the build with endless uncached miss queries. The remote builder
(`packer/runtime/start-runner.sh`) uses the same sane TTL and clean substituters.

Credential structure. The build itself needs no local AWS credentials; the
remote builder publishes through its instance role. Only provision and cleanup
touch AWS. `scripts/run-with-auth.sh` passes `session exec`, `session status` and
`logs` through without a Vault ticket, so a long build holds no run-scoped
credential. Use `session start` (Vault) then `session exec` (plain) then
`session stop` (Vault).

Graceful save. `nix-aws session save` flushes the local result closure,
terminates the builder and releases the lease while credentials are valid. The
remote post-build-hook already publishes each completed derivation continuously,
so an interruption repeats only the in-progress derivation. The builder
self-terminates at its TTL.

Concurrency. The DynamoDB lease is global; one remote builder runs at a time
across projects. Check `nix-aws lease status` before starting a second remote
build.

## Decoupled build jobs

For long builds, `nix-aws job` decouples build execution from the SSH tunnel
lifetime. The remote builder runs `nix build` autonomously, publishes each
completed derivation to the cache through its instance role, writes a completion
marker, and shuts down. The local side only submits, polls and fetches, so a
tunnel drop or local disconnect cannot kill the build.

`nix-aws job start` stages the source and hands the build to the Step Functions
orchestrator, then disconnects. `job submit` is the direct path that provisions a
Spot builder itself and stays for manual one-off builds. Both write the same
content-addressed identity and status marker, so `status` and `fetch` serve either.

```console
nix-aws job start <installable> --system x86_64-linux --profile standard
nix-aws job status <job-id>
nix-aws job fetch <job-id>
```

`submit` provisions a Spot builder with no tunnel, staging a local flake path to
the cache bucket `staging/` prefix (excluding `.git`, `*.key`, `.secrets`,
`.deployment`) or passing a flake reference for the remote to fetch. It starts no
builder when the project cache cannot be verified. `status` reads the execution
of an orchestrated job first and adds details from the SSM completion marker.
For `submit` it reads the marker. `fetch` copies the result closure from the cache
once the job completes. A Spot reclamation is tolerable: completed derivations
are cached, so re-submitting resumes from the cache instead of rebuilding.

The standard build-job profile starts at two concurrent Nix jobs with four cores
per job on both architectures. With `job start`, a kernel OOM kill or a lost
worker heartbeat can trigger one retry at one job and two cores. The retry uses
the same Spot pool and the remaining time from the original profile window.
`nix-aws job status` exposes the first attempt's reason and the final outcome.

`plan` and the AWS build-job worker read the deployment's
`build_job_cache_policy` from the provisioner configuration. It contains the
project cache and publisher public keys, cache.nixos.org, and the Cyberus cache
with its `ctrl-os` key. The dry-run and managed worker use this policy with
signature checks and without automatic flake configuration approval. When the
deployment configuration is unavailable, `plan` falls back to the built-in
public pair and reports project-cache coverage as unknown. A dry-run reflects
the submitting machine's local store and cache access.

Roll out the state machine, Lambda, and both runner AMIs together once old
executions have drained. `job start` checks the AMI's build-job protocol tag
before launching. The AMIs are built with `scripts/deploy.sh build-amis`.
Source staging is transient (1-day expiration). Staging a private deployment still places its
source in the encrypted cache bucket briefly; a dedicated staging bucket is the
hardened follow-up. The build itself does not need decrypted secrets, since
sops-nix decrypts at activation.

## GitHub Actions

Use the [orchestrated GitHub Actions workflow](github-ci.md) for trusted public
repositories. Its GitHub-hosted job submits the exact commit and AWS publishes
a separate check after the build and verification.

## CI decision gate

The reusable `nix-build.yml` already provisions an ephemeral runner for trusted
repositories. Apply the same judgment in CI: substitute from the cache first,
use path filters to skip irrelevant builds, treat the budget preflight as a cost
ceiling, and push to the cache only on trusted/main branches. Never invoke the
privileged workflow for untrusted pull-request code. GitHub arm64 hosted runners
are free for public repositories and can carry ARM CI without AWS.

## Cache warming on a base pin change

When a project moves its nixpkgs/base pin (for example nix2office onto
Cyberus/CTRL-OS), build the common base closure once per architecture on a cheap
Spot builder and push it. Later tasks then substitute the base instead of
rebuilding it, turning a mass rebuild into a one-time amortized cost.

## Deferred decisions

The multi-cloud builder comparison and cache storage migration are deferred until
more intensive usage. AWS EC2 Spot and S3+CloudFront remain primary. A cache
GC/lifecycle policy and egress/pull metrics are the next proposed steps to inform
the storage decision; they are not applied yet, and the bucket currently has no
object expiration.
