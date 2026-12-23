# GitHub Actions with the Nix build orchestrator

The reusable workflow submits a build from a trusted public repository to AWS.
Its GitHub-hosted job finishes after submission. Step Functions owns the build,
timeouts, retries, and cleanup. The GitHub App posts a separate Check on the
exact submitted commit. A successful submission is an acknowledgement.

## Configure the AWS and GitHub deployment

1. Add each caller to `allowed_repositories` with its immutable GitHub repository
   ID. Use the existing [OIDC subject configuration](github-app.md) with the
   immutable owner and repository IDs. Set up the matching GitHub environment,
   normally `aws-build`. Restrict it to trusted branches or tags and use any
   approval rules required by the repository.
2. Install a GitHub App with repository **Checks: Read and write** on these
   repositories. A dedicated reporting App needs only that permission and the
   automatic Metadata permission. Store its PEM in an AWS Secrets Manager secret
   using the default Secrets Manager KMS key. Set `github_checks_app_id` and
   `github_checks_key_secret_arn` in the deployment variables. Both values are
   required to enable this integration. The Actions runner and the EC2 worker
   receive no App private key.
3. Deploy the reviewed infrastructure and rebuild both AMIs. New AMIs carry the
   `BuildJobProtocol=6` tag. A deployment with the shared-worker publisher uses
   it to verify the cache and accepts protocols 4, 5 and 6. Without that
   publisher the orchestrator accepts protocols 5 and 6. Every Spot job on an
   older AMI fails at provisioning, so make the new AMIs available together with
   the orchestrator. Growing the disk of a running worker requires protocol 6.
   Coordinate the rollout after active executions finish.
4. Read `tofu -chdir=infra output -json github_job_submission`. For each repository,
   set `NIX_AWS_JOB_ROLE_ARN` to its `role_arn` and `NIX_AWS_JOB_SUBMIT_ARN`
   to its `function_arn` in the matching GitHub environment. Each role can invoke
   only that repository's submission function.

## Add a workflow to a Nix project

This example submits a manual build. Use a protected `push` ref for automatic
CI. Pin the reusable workflow to the published infrastructure commit.

```yaml
name: Build Nix package
on: workflow_dispatch

permissions:
  id-token: write

jobs:
  build:
    uses: OWNER/nix-aws-build-infra/.github/workflows/nix-job.yml@INFRA_COMMIT_SHA
    with:
      system: x86_64-linux
      profile: standard
      flake_attribute: default
      verification_script: scripts/verify-result.sh
```

The worker checks out `github.sha` and uses the committed `flake.lock`. Set
`commit` to assert an expected SHA, for example after validating a release
ref and version. `verification_script` is optional and receives the result
symlink as its first argument. It runs from the checkout as an unprivileged user
with private networking. Keep Nix dependencies in the flake and make the
verification work with the result and files from the same commit.

Pick `standard` for routine builds, `large` with `throughput` for many
independent derivations, and `large` with `memory-heavy` for a dominant heavy
derivation such as Chromium. The memory-heavy profile uses 128 GiB Spot workers
with `1 × 16` initially and `1 × 8` on the single eligible build retry. The x86
pool includes `r8a.4xlarge`, `m7i.8xlarge`, `r7i.4xlarge`, and `m8i.8xlarge`.
The ARM pool uses `r8g.4xlarge`, `m8g.8xlarge`, and `m7g.8xlarge`. All attempts share the original
deadline and Spot price cap.
The job marker records elapsed seconds and the daemon cgroup memory peak when
available. Build logs show whether the compiler actually used the requested
parallelism.

## Read the result and use it in delivery

The Actions summary contains the Step Functions execution ARN. The commit
receives a Check named `Nix AWS / ATTRIBUTE / SYSTEM / PROFILE / WORKLOAD`.
A successful Check confirms the Nix build, the configured verification, closure
publication, and a cache read. The worker runs verification even when Nix
substitutes the output from cache. Intermediate build products can be available
to other builds before CI approval.

Use the App's Check as the gate for a downstream workflow or branch protection.
A downstream workflow consuming a Check should verify the App identity,
check name, success conclusion, and exact SHA before substituting the reported
store path with the project's cache URL and public signing keys. The submission
job itself is short-lived and should not be used as a release approval.

An identical submission from the same workflow run and attempt returns the same
AWS execution. A fresh GitHub rerun has its own execution. An overlapping
execution with the same build and verification inputs reports a duplicate instead
of approving an unverified result. Step Functions retries Check publication
independently of the build. If publication exhausts retries, inspect the
`ReportGitHub` state and use Step Functions redrive after fixing the reporting
configuration.

## Validate a deployment

Run **Orchestrated Nix build fixture** on a trusted ref. Confirm the Actions
submission completes, the commit Check succeeds, the output substitutes from
the cache, and the instance, launch template and fleet have been cleaned up.
Repeat with **reject_result** and confirm the same commit receives a failed
Check for that execution even though Nix can substitute the fixture. Run the
fixture on each architecture used by the deployment. Compare time, peak RAM and
the estimated cost of a completed real build before raising concurrency.

### Pinned hybrid pilot

The reusable workflow accepts `execution_policy: shared-worker`. It submits
only a deployment-approved recipe for the exact caller repository, commit,
attribute, system and profile. Configure `github_hybrid_recipes` for the
repository and enable the signed shared-worker route. The recipe pins the
offline expression, expected store path and independently known NAR digest and
size. The GitHub role cannot supply or override these values. The submission
Lambda uses AWS STS to validate a GitHub OIDC token and binds the SHA, repository
ID, run ID and attempt to the verified token claims. The workflow
fails at submission if they do not match. The route has no Spot fallback.

For the x86 pilot, create the recipe from the same commit using
`checks.x86_64-linux.hybrid-fixture` and
`checks.x86_64-linux.hybrid-fixture-request`. Start an enrolled worker with the
approved offline request and wait for its assignment. Dispatch
**Orchestrated Nix build fixture** on that ref with `shared_worker: true`, then
verify that the Check reports the signed store path and that a fresh store can
substitute it. Existing Spot fixture inputs retain their behavior.

The pinned pilot handles one small result with no runtime references. The
worker runs without guest networking.

### Evaluator-approved offline closures

The optional `shared-closure` policy accepts a prepared public Git repository
target. In `github_closure_projects`, configure the caller's project, trusted
worker IDs and bounded job lifetime. The worker must be enrolled in the same
project and architecture. The initial limits are x86_64, one static `out`,
512 MiB of staged inputs, 128 MiB of exported result, and at most 30 minutes.
Hybrid jobs run offline. This policy accepts an empty `verification_script`.

The trusted evaluator uses `nix-aws worker prepare-offline` for the exact commit
and flake attribute. With authorized AWS credentials, `nix-aws worker
stage-offline` writes to the private staging bucket. It verifies the AWS account
and uses conditional, checksum-bound writes. The evaluator's credentials need
`s3:PutObject` and `s3:GetObject` on `closure-inputs/*` and its own
`prepared/REPOSITORY_ID/*` prefix. The GitHub execution role needs no direct S3
access. It submits only the commit, target, resource profile and OIDC proof.
The submission Lambda reads the approval from the repository's configured
prefix and selects trusted hosts from the deployment configuration.

Run `nix-aws worker inspect-offline` with the same repository, commit,
attribute and system before staging. It reports the number of paths selected
from the local store and their uncompressed NAR bytes. Any reported blocker
stops submission. The measurement covers the evaluator's locally available
inputs. Transfer readiness and the eventual result size are separate checks.

```bash
nix-aws worker prepare-offline --repository "$REPO_CHECKOUT" --commit "$SHA" \
  --attribute "$ATTRIBUTE" --system x86_64-linux --destination "$BUNDLE"
nix-aws worker stage-offline --bundle "$BUNDLE" --repository-id "$REPOSITORY_ID" \
  --bucket "$PRIVATE_STAGING_BUCKET" --account "$AWS_ACCOUNT" --aws-region eu-central-1
```

The reusable workflow submits with `execution_policy: shared-closure`. Step
Functions checks the signed cache before it can enqueue a worker. A verified
hit reports **Signed closure verified in cache**. A confirmed miss proceeds to
the approved worker route. If the cache is unavailable or an existing entry
cannot be verified, the execution fails with the reason `cache_unknown` before
a worker is assigned. The route has no transition to EC2.
Only the trusted worker holding the active lease receives transfer grants. The
publisher signs after rechecking the accepted attempt and staged bytes, then
verifies delivery from the project cache before reporting success.

Deploy the updated publisher image and the infrastructure plan together. This
path remains opt-in. For a targeted rollout, explicitly target the worker API
Lambda, both closure routes, and both invocation permissions. Confirm the
applied actions against the reviewed plan and query the live routes before
dispatching. A targeted apply of the stage alone omitted these five operations
in the December 15 pilot.

The December 15 pilot built commit `98b21fa` on an enrolled x86_64 worker under a
supervised contained lease. A fresh Nix store verified both signed paths from
CloudFront. A second submission verified the same closure and returned a
successful Check without entering the worker queue. The worker slot was empty
and the temporary GitHub environment rule was removed after the test.
The private operator record contains the cold-build and cache-hit Check links.

This offline route requires the evaluator to export the approved inputs. The
public Git route below covers guest-side fetching and larger results.

### Public Git hybrid builds

A repository with an explicit shared-closure policy can select
`execution_policy: shared-public-git`. The evaluator pins the public
repository, commit, source NAR hash and expected Nix derivation and output.
Only the approval JSON is staged. The leased guest fetches and re-evaluates
the exact source over its restricted HTTPS proxy with Nix sandboxing enabled.
The host runs the proxy separately from credentials and from the network-isolated
build container. Give the proxy a fixed allowlist and an aggregate byte limit.
Repository-controlled flake settings cannot add substituters or signing keys.

```bash
nix-aws worker prepare-public-git --repository "$OWNER/$REPOSITORY" \
  --commit "$SHA" --attribute "$ATTRIBUTE" --destination "$BUNDLE/plan.json"
nix-aws worker stage-offline --bundle "$BUNDLE" --repository-id "$REPOSITORY_ID" \
  --bucket "$PRIVATE_STAGING_BUCKET" --account "$AWS_ACCOUNT" --aws-region eu-central-1

nix-aws job start "github:$OWNER/$REPOSITORY/$SHA#$ATTRIBUTE" \
  --public-git-plan "$BUNDLE/plan.json"
```

From an authorized operator client, a pinned public target can also be evaluated
and submitted in one command. Pass `--result-reference /nix/store/…` for a related
output in the project cache to check exchange and publisher capacity before submission.

```bash
nix-aws job start "github:$OWNER/$REPOSITORY/$SHA#$ATTRIBUTE" --shared-public-git
```

GitHub reads the evaluator approval for its authenticated SHA. The operator CLI
submits its pinned plan under the same repository policy to the same shared
route. It has no EC2 fallback. Use `job status`, `job consume` and
`job cancel` with the CLI submission ID. Cancellation requests a lease stop.
An assigned slot stays fenced until the worker confirms cleanup.

For an enrolled public-Git worker with progress reporting, set
`public_git_review_seconds` in the repository's closure policy. The first
review checks fresh Ninja progress. The coordinator can continue the same
attempt, keep observing when progress is uncertain, or request a drain on
cancellation or the build deadline. `public_git_max_attempts` allows one or two
attempts and defaults to two. The second attempt follows a lost lease with a
confirmed stop, or repeats only the delivery.
`public_git_ttl_seconds` caps the whole job. Adaptive jobs reserve the last
30 minutes for delivery and cleanup. The worker's independent resource
limits and renewable lease still apply. The CLI status and final GitHub
Check surface the worker's structured reason when available.
Growing logs are reported as activity. A rising Ninja counter gives a
stronger progress signal. A quiet phase continues under the same deadline
and host checks. If a protected service fails its health check, the
supervisor stops the guest and the broker stops reading or uploading
the result. The job status asks the operator to verify the host reserve
or select another worker, with a signed-cache check before recompiling.
If the guest finished the export but delivery failed, the hybrid supervisor
keeps one private export per host. A subsequent lease for the same approved
plan can upload that export without booting a guest. The broker authenticates
the bytes again and the publisher verifies the signed closure. The supervisor
reclaims exports older than 24 hours when it next starts. The retained bytes
count against the host's free-space reserve. A different plan cannot reuse
the export.
With two attempts authorized, a transient transfer failure after the upload
grant can trigger a delivery-only lease on the same host. The coordinator
checks whether staging already has the completed upload first. The retry
uses the remaining delivery window and stops if the private export is
missing, without launching a build guest.

The public Git route accepts a static x86_64 output. Existing projects use a
2 GiB result limit. An adaptive project can declare `public_git_resources`
with `guest_cpus`, `guest_memory_mib`, `guest_disk_bytes` and
`result_disk_bytes`. The latter includes the exchange header and can be up
to 8 GiB with the updated worker, coordinator and publisher. The
worker advertises a profile that fits its host reserve before claiming. The
publisher verifies the attempt, archive digest and result closure, then
publishes NARs before their narinfo records. The signed cache check runs before
queueing a new worker. The publisher needs space for the unpacked closure,
its largest individual NAR and a reserve. Check all three before increasing
a project's exchange budget.

Keep the execution ARN returned by submission. From another authorized client,
pass it to `nix-aws job status`, `nix-aws job consume` or `nix-aws job cancel`.
After a shared build failed during publication, an operator can use
`nix-aws job resume-publication "$EXECUTION_ARN"` with the recovery route
deployed. The original staging objects must still exist. The recovery
execution verifies the original attempt, records the receipt on that attempt
and returns a separate execution ARN. A repeated request returns the same
recovery while it runs or after it succeeds. After a failed recovery the same
command starts a new one. Staged objects expire after two days. An existing
receipt is checked against the project cache.

Preflight each configured substituter through the worker's HTTPS proxy.
If a cache responds with a redirect, include its exact approved backend
hostname in the proxy policy and verify a signed path through that route.
Keep the cache endpoint and signing key in the Nix configuration.

## Plan disk for build and delivery

Use the exact realized output when available, or choose a related output with
the same architecture, feature set, debug options and lock for a lower-confidence
estimate. For example, before the installable argument in `nix-aws plan` set
`--result-reference /nix/store/… --result-store https://cache.nixos.org`.
`--result-store-path` measures the exact known output. `nix-aws worker size-result`
can run the storage check by itself. It reports uncompressed closure size,
exchange disk headroom and the publisher's temporary storage estimate for the
import, the largest NAR and a filesystem reserve. Check the exchange estimate
against the selected profile before paying for compute. Unknown closure size needs an
operator-approved bounded policy or a worker route with a suitable transfer backend.
Set `shared_worker_publisher_memory_mib` from observed peak memory for closure
publication. The default is 4096 MiB. Increasing it leaves the exchange and
temporary storage limits in place.

For managed EC2 builds, configure `github_spot_disks` by repository or give
`nix-aws job start --spot-disk sizing.json` the same three integer GiB fields.
Use `workspace_gib` for peak build and inputs excluding the delivered closure,
`result_gib` for closure and publication capacity, and `max_ebs_gib` for the
approved EBS maximum. The orchestrator budgets at least the existing profile
volume and adds space for two copies of the result and 16 GiB for the base
image and reserve. A request outside the permitted size fails before the
reservation. A provisioned protocol-4 worker checks the actual mounted file
systems before starting Nix and measures the realized result before publication.
The Spot price cap and approved build window are separate controls.

On a disk failure or a mount that cannot provide the approved capacity,
`nix-aws job status` returns `operator_action.reason = "disk_capacity"`.
The status preserves the result path when the worker realized it and asks
for a cache check before resubmission. Review the disk envelope and cost
with the evidence in `error`. A failed disk envelope does not trigger an
automatic retry with the same size. Workers with the updated runtime also
report the phase, free bytes and the measured publication requirement.
When the publication phase reports a measured shortfall, the response can
include `operator_action.proposal` with the new volume and estimated upper
cost for a fresh attempt. A proposal marked `approval_required` includes a
`spot_disk` object to pass with `nix-aws job start --spot-disk` after approval.
Submit the same pinned installable and profile. The CLI checks the signed
cache before it sends the job, and AWS reserves budget before provisioning.
If the proposal exceeds the approved disk ceiling, status shows the minimum
required capacity and the previous ceiling for an operator decision.

For operator CLI jobs, add `--build-to-end` with the approved `--spot-disk`
envelope to preapprove one measured EC2 disk recovery attempt. The
orchestrator reserves budget for the approved disk ceiling before the first
attempt. After a publication-space failure it verifies the exact result in
the signed cache. A verified hit completes without a new instance. A confirmed
miss can use the larger measured disk after cleanup if time and reserved
budget cover a comparable cold attempt. An unverified cache or insufficient
capacity leaves the proposal in job status for the operator.
For interrupted attempts with an exact result path, the orchestrator also
checks the signed cache before spending on a replacement. A hit completes
through normal worker cleanup. A cache verification error skips an automatic
retry. A confirmed miss still has to fit the original retry policy.
For an identical GitHub Spot submission, the orchestrator can use the
previous verified output recorded for that exact job identity. It verifies
the full signed closure again before reserving budget. An unknown result
from the verifier gets a short recheck before the workflow reports failure.

For a running orchestrated CLI job, use `nix-aws job cancel JOB_ID`.
The request applies only to that Step Functions execution. The orchestrator
checks it before provisioning, during worker polling and before another
capacity attempt. It finalizes through the normal cleanup and budget
settlement path. Use `nix-aws job status JOB_ID` to confirm the outcome.
During Spot capacity backoff, cancellation is checked when the current
wait finishes, before another instance request.

The reusable workflow supports GitHub.com public flake repositories, trusted
`workflow_dispatch` and `push` events, and single-result targets. Private source
delivery requires a separate private-source setup.

The public Git lease broker can claim the next eligible assignment with
`nix-aws worker serve-contained-lease --public-git`. Supply the credential,
control directory, export path and wait limit. Use `--job` to restrict pickup
to one approved job. The broker validates and writes the digest-bound plan
before it signals the separate worker supervisor to start the guest. The
supervisor owns the container and confirms that it stopped before release.

On older Docker hosts with `close_range` denied as EPERM, build
`.#worker-close-range-compat` and mount its library read-only in the execution
container. Set `LD_PRELOAD` to that mount for the build container. The QEMU
relay can then use GLib's userspace descriptor cleanup with the original
seccomp filter active. Use the standard runtime on hosts where the relay
passes preflight without the compatibility library.

For long jobs, configure `public_git_ttl_seconds` and
`public_git_max_attempts` for the repository. The public Git deadline can
extend to 24 hours. Offline jobs keep their own shorter deadline. The
orchestrator polls longer jobs at a lower rate, while the worker renews its
lease independently.

The guest image can expand its root disk and mount a persistent compiler
cache. Prepare a private runtime directory with the guest image, the
`nix_aws` package, `host.json`, `profile.json`, `cache-policy.json`,
`scripts/prepare-compiler-cache.sh` and `scripts/run-contained-public-git.sh`
as `supervisor.sh`. Install `examples/nix-aws-worker.service` with that directory.
The service claims each approved job by itself, so a new commit or project
needs no change on the host.

The worker reports itself as ready only while the protected services are
healthy and the full profile fits beside the reserve. Each guest then receives
the CPU, memory and disk that its job requested. After a crash the service
removes the containers of the killed attempt, and the coordinator assigns the
same job again when its policy allows a second attempt.

Each repository gets one compiler cache volume, which later commits and guest
images reuse. The optional `compiler_cache` object in `host.json` sets
`default_volume_bytes` (16 GiB), `max_total_bytes` (128 GiB) and, under
`projects`, a `scope` and `volume_bytes` for one `owner/repository`. Volumes of
listed projects are kept. Other volumes are removed by last use when space is
needed. A package uses the volume only when its own build runs ccache with
`/compiler-cache`, as in `tests/fixture/recovery.nix`.

The worker keeps the guest console and broker log and links the newest
attempt as `logs/JOB.latest`. Step Functions shows orchestration phases and GitHub Checks
reports the terminal result.
