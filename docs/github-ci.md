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
3. Deploy the reviewed infrastructure and rebuild both AMIs. The orchestrated
   GitHub worker requires the `BuildJobProtocol=3` AMI tag. Coordinate the
   rollout after active executions finish.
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
with `1 × 8` initially and `1 × 4` on the single eligible build retry. The x86
pool includes `m7i.8xlarge`, `m6i.8xlarge`, `r6i.4xlarge`, and `r7i.4xlarge`.
The ARM pool uses `m7g.8xlarge` and `m6g.8xlarge`. All attempts share the original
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
worker runs without guest networking. Source and dependency staging for
arbitrary closures, verification scripts on the hybrid route and automatic
reuse before worker admission remain separate implementation work.

The reusable workflow supports GitHub.com public flake repositories, trusted
`workflow_dispatch` and `push` events, and single-result targets. Private source
delivery requires a separate private-source setup.
