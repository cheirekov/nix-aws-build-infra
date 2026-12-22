# Local and ephemeral builds

Select the deployment and the required named SSO profile before commands that
mutate AWS or publish cache data:

```console
export NIX_AWS_PROFILE=nix-aws-build
export NIX_AWS_REGION=DEPLOYMENT_REGION
export NIX_AWS_PROJECT=DEPLOYMENT_PROJECT_NAME
export NIX_AWS_MONTHLY_BUDGET_USD=DEPLOYMENT_SOFT_BUDGET
aws sso login --profile "$NIX_AWS_PROFILE"
```

The defaults are `nix-aws-build`, `eu-central-1`, and
`nix-aws-build-infra`. Read-only local builds need no AWS session once the
CloudFront substituter and public keys are configured in Nix.

## Local by default

```console
nix-aws build .#package
nix-aws build --push .#package
nix-aws cache push ./result
```

The first command only reads the public CloudFront cache. `build --push` starts
from outputs built by that invocation, while `cache push` starts from its named
targets. Both let Nix add only the dependency closure required for a valid
project cache, skipping paths already present there. This prevents an output
from referring to a path that exists only in another substituter; it does not
scan or mirror unrelated local store paths. The command obtains the isolated
`nix-aws-local-1` signing key in a mode-0600 runtime file, verifies every named
published output through CloudFront, and removes the key.
Remote builders started by `nix-aws` use the same isolated local signing
identity inside a dedicated EC2 role and publish automatically. GitHub runners
alone use the separate CI signing identity. Their post-build hooks start from
locally built outputs, include missing required references, and retry those
outputs at the end of a successful job.

## Publish everything built locally

```console
nix-aws cache push-local
nix-aws cache push-local --since-days 7
```

This reconciles locally built outputs into the shared cache, skipping paths a
public upstream substituter already serves and paths already in our cache. Set
`NIX_AWS_PUBLIC_SUBSTITUTERS` to the upstream public caches for the project. The
daemon post-build-hook (`scripts/install-local-hook.sh`) records plain
`nix build` outputs as well. See [Integration](integration.md) for the
self-containment constraint and cache layering.

## Estimate before building

```console
nix-aws plan --system x86_64-linux --profile standard .#package
```

The plan reports cache coverage, an estimated build time from the telemetry
ledger, remote Spot cost and a recommendation. The `nix-build-router` skill uses
it to build locally under a threshold and ask the operator above it.

## One-shot remote build

```console
nix-aws build --remote --system x86_64-linux --profile standard .#package
nix-aws build --remote --system aarch64-linux --profile large .#package
```

`standard` provides 16 vCPU, a 150 GB gp3 volume and a four-hour TTL. `large`
provides 32 vCPU, a 350 GB gp3 volume and a ten-hour TTL. The watchdog enforces
an absolute twelve-hour ceiling. There is no On-Demand fallback.

## Reusable session

```console
nix-aws session start --system aarch64-linux --profile standard
nix-aws session exec -- nom build .#nixosConfigurations.oc.config.system.build.toplevel
nix-aws session exec -- nix-build ./legacy-package.nix
nix-aws session status
nix-aws session stop
```

The connection uses an SSM port-forward to SSH with an ephemeral key and a
pinned per-instance host key. No EC2 inbound port is opened. Only one local or
GitHub builder can hold the global lease.

## Interrupted build and lease recovery

`nix-aws` handles normal exit, `SIGINT`, and `SIGTERM` by terminating the owned
Fleet/instance and retaining the lease until EC2 proves that no owner-tagged
instance or Fleet is active. A one-shot command interrupted during provisioning
also persists enough provisional state to run the same cleanup. `SIGKILL`, host
loss, or an AWS outage can still leave an owner record for later recovery.

Inspect both the strongly consistent DynamoDB record and its matching EC2
resources before taking operator action:

```console
nix-aws lease status
```

The reported states are:

- `free`: no global lease exists;
- `unleased-active`: a project-tagged EC2 builder exists without a lease, so a
  second builder is blocked pending cleanup;
- `active`: a matching EC2 instance or Fleet exists, even if the lease timestamp
  has expired; this lease is never recovered or released;
- `provisioning`: there is no resource yet, but the owner was created or
  heartbeated within the five-minute launch grace period;
- `expired`: the timestamp has passed and no matching EC2 resource exists;
- `orphaned`: the unexpired owner has neither a matching EC2 resource nor a
  recent heartbeat.

A new local or GitHub build automatically replaces only `expired` or `orphaned`
records. Replacement is conditional on the exact DynamoDB lease version, so a
concurrent owner or heartbeat wins without being overwritten. To remove a
verified recoverable record without starting a build, run:

```console
nix-aws lease release --force
```

`--force` does not bypass the safety checks: the command refuses `active`,
`unleased-active`, `provisioning`, malformed, or concurrently changed leases. If status cannot
query DynamoDB or EC2, do not edit the table manually. Restore AWS/SSO access,
run status again, and either stop the matching local session with `nix-aws
session stop` or wait for the tagged EC2 resources to terminate. The watchdog
performs the same EC2 check before deleting an expired record. DynamoDB native
TTL is deliberately limited to session-history garbage collection; operational
lease expiry is never an unconditional TTL deletion.

## Monitoring and cost

```console
nix-aws logs list
nix-aws logs tail
nix-aws cost estimate --system aarch64-linux --profile large
nix-aws cost status
```

Build JSONL and terminal logs are stored under
`$XDG_STATE_HOME/nix-aws/logs` and pruned after 30 days. Cost output is an
estimate based on current Spot prices and the selected disk/TTL. The default
monthly soft ceiling is USD 25; override it only after reviewing the estimate.
The recorded monthly figure adds local sessions and the orchestrator's ledger of
finished builds. `reserved_usd` shows the amount held for active builds. When the
ledger cannot be read, the monthly figure is `null` and `unknown_reason` explains
why. Remote sessions and `job submit` count both amounts against the ceiling and
require `--allow-budget-override` while the ledger is unreadable. Reading it needs
`dynamodb:GetItem` on the deployment's budget table. AWS Budget notifications,
based on the activated `Project` cost-allocation tag, cover both CI and local
builders but are delayed alerts rather than a hard real-time stop.

## Nix and Home Manager client configuration

After infrastructure apply, render the generated fragment:

```console
./scripts/render-client-config.sh >nix-aws-cache.nix
```

Use its `substituters` and `trusted-public-keys` in system Nix settings. A
standalone Home Manager user cannot change a system Nix daemon's trusted keys
unless the daemon configuration permits it; on NixOS, prefer the system-level
`nix.settings` declaration. Keep `https://cache.nixos.org` as a fallback.
