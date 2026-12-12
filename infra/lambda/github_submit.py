"""Submit an immutable commit from the repository bound to this Lambda."""

import hashlib
import json
import os
import re

import boto3

states = boto3.client("stepfunctions")


def handler(event, _context):
    repository = os.environ["REPOSITORY"]
    repository_id = os.environ["REPOSITORY_ID"]
    machine = os.environ["BUILD_STATE_MACHINE_ARN"]
    commit = event["commit"]
    attribute = event["attribute"]
    verification = event.get("verification", "")
    system = event["system"]
    profile = event["profile"]
    workload = event.get("workload", "throughput")
    run_id = event["run_id"]
    run_attempt = event["run_attempt"]
    if not re.fullmatch(r"[a-f0-9]{40}", commit):
        raise ValueError("commit must be a full Git SHA")
    if len(attribute) > 160 or not re.fullmatch(r"[A-Za-z0-9_+-]+(?:\.[A-Za-z0-9_+-]+)*", attribute):
        raise ValueError("invalid flake attribute")
    if verification and (
        len(verification) > 160
        or not re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*", verification)
        or {".", ".."}.intersection(verification.split("/"))
    ):
        raise ValueError("verification must be a repository-relative script path")
    if system not in {"x86_64-linux", "aarch64-linux"} or profile not in {"standard", "large"}:
        raise ValueError("invalid worker system or profile")
    if workload not in {"throughput", "memory-heavy"} or (
        workload == "memory-heavy" and profile != "large"
    ):
        raise ValueError("memory-heavy requires the large profile")
    if not re.fullmatch(r"[1-9][0-9]{0,19}", run_id) or not re.fullmatch(r"[1-9][0-9]{0,5}", run_attempt):
        raise ValueError("invalid GitHub run identity")

    identity = [repository_id, commit, attribute, verification, system, profile, workload]
    job_id = "ci-" + hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:40]
    # Include the target so matrix jobs in the same GitHub run stay independent.
    name = f"{job_id}-{run_id}-{run_attempt}"
    execution_arn = machine.replace(":stateMachine:", ":execution:", 1) + f":{name}"
    job = {
        "job_id": job_id,
        "system": system,
        "profile": profile,
        "workload": workload,
        "installable": f".#{attribute}",
        "source_kind": "github",
        "source_ref": f"https://github.com/{repository}.git",
        "commit": commit,
        "verification": verification,
        "github": {
            "repository": repository, "repository_id": repository_id, "commit": commit,
            "attribute": attribute, "run_id": run_id, "run_attempt": run_attempt,
            "execution": name,
        },
    }
    try:
        states.start_execution(stateMachineArn=machine, name=name, input=json.dumps(job))
    except states.exceptions.ExecutionAlreadyExists:
        # A retry after a lost response returns the same execution, even if it ended.
        pass
    return {"job_id": job_id, "execution_arn": execution_arn}
