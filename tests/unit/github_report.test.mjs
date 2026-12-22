import assert from "node:assert/strict";
import { generateKeyPairSync } from "node:crypto";
import { test } from "node:test";

import { checkSubmission, publish } from "../../infra/lambda/github_report.mjs";

test("shared result must match the authenticated submission", () => {
  const job = {
    github: {
      repository: "owner/repository", repository_id: "123", commit: "a".repeat(40),
      attribute: "target", run_id: "1", run_attempt: "2", execution: "the-execution",
    },
    system: "x86_64-linux", profile: "standard", workload: "throughput",
    execution_policy: "shared-worker",
  };
  const saved = JSON.stringify(job);
  assert.doesNotThrow(() => checkSubmission(job, saved));
  assert.throws(() => checkSubmission(job, undefined), /authenticated GitHub submission/);
  assert.throws(() => checkSubmission({ ...job, execution_policy: "aws-spot" }, saved));
  assert.throws(() => checkSubmission({ ...job, github: { ...job.github, commit: "b".repeat(40) } }, saved));
  const closure = { ...job, execution_policy: "shared-closure", state: "completed", result_path: "/nix/store/result" };
  assert.doesNotThrow(() => checkSubmission(closure, JSON.stringify(closure)));
  assert.throws(() => checkSubmission({ ...closure, result_path: "/nix/store/another" }, JSON.stringify(closure)), /evaluator approval/);
});

test("reports the exact SHA and updates the same Check on delivery retry", async (t) => {
  const { privateKey } = generateKeyPairSync("rsa", { modulusLength: 2048 });
  const sha = "a".repeat(40);
  const github = {
    repository: "owner/repo", repository_id: "7", commit: sha, attribute: "br",
    run_id: "9", execution: "ci-test-9-1",
  };
  const writes = [];
  t.mock.method(globalThis, "fetch", async (url, request) => {
    let data;
    if (url.endsWith("/installation")) {
      data = { id: 12 };
    } else if (url.endsWith("/access_tokens")) {
      assert.deepEqual(JSON.parse(request.body), {
        repository_ids: [7], permissions: { checks: "write" },
      });
      data = { token: "fixture" };
    } else if (request.method === "GET") {
      assert.ok(url.includes(`/commits/${sha}/check-runs`));
      data = { check_runs: writes.length ? [{ external_id: github.execution, id: 13 }] : [] };
    } else {
      writes.push({ url, method: request.method, payload: JSON.parse(request.body) });
      data = { id: 13 };
    }
    return new Response(JSON.stringify(data));
  });

  const failure = { github, state: "failed", error: { kind: "verification", message: "private log" } };
  await publish(failure, "42", privateKey);
  await publish(failure, "42", privateKey);
  assert.equal(writes[0].method, "POST");
  assert.equal(writes[0].payload.head_sha, sha);
  assert.equal(writes[0].payload.conclusion, "failure");
  assert.ok(!JSON.stringify(writes).includes("private log"));
  assert.equal(writes[1].method, "PATCH");
  assert.ok(writes[1].url.endsWith("/13"));
  await publish({ github, execution_policy: "shared-closure", state: "completed",
    shared_attempt: 0, cache_verified: true, result_path: "/nix/store/result" }, "42", privateKey);
  assert.equal(writes[2].payload.output.summary, "Reused signed result /nix/store/result");
  await publish({ github, state: "completed", cache_verified: false,
    result_path: "/nix/store/result" }, "42", privateKey);
  assert.equal(writes[3].payload.conclusion, "failure");
  await publish({ github, state: "completed", cache_verified: true, deduplicated: true,
    deduplicated_state: "completed", result_path: "/nix/store/result" }, "42", privateKey);
  assert.equal(writes[4].payload.conclusion, "success");
  assert.equal(writes[4].payload.output.summary, "Reused signed result /nix/store/result");
  await publish({ github, state: "failed", deduplicated: true,
    deduplicated_state: "failed", error: { kind: "cache", message: "missing closure" } }, "42", privateKey);
  assert.equal(writes[5].payload.conclusion, "failure");
  assert.equal(writes[5].payload.output.summary,
    "The result could not be published and read from the cache.");
  await publish({ github, state: "failed", error: { kind: "disk_space", message: "private disk log" },
    operator_action: { reason: "disk_capacity" } }, "42", privateKey);
  assert.match(writes[6].payload.output.summary, /Review the disk budget and check the cache/);
  await publish({ github, state: "failed", worker_status: "cancelled", execution_policy: "shared-closure",
    shared_worker: { state: "cancelled", attempt: 0, detail: { cleanup: "released" } } }, "42", privateKey);
  assert.equal(writes[7].payload.output.summary, "The operator requested cancellation.");
  assert.ok(!JSON.stringify(writes).includes("private disk log"));
});
