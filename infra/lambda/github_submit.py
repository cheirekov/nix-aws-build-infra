"""Submit an immutable commit from the repository bound to this Lambda."""

import base64
import hashlib
import json
import os
import re
import time

import boto3

states = boto3.client("stepfunctions")
STORE_PATH = r"/nix/store/[0123456789abcdfghijklmnpqrsvwxyz]{32}-[A-Za-z0-9+._?=-]{1,211}"


def hybrid_plan(event, workload):
    recipe = json.loads(os.environ.get("HYBRID_RECIPE", "null"))
    if not recipe or not os.environ.get("HYBRID_STAGING_BUCKET"):
        raise ValueError("This repository has no approved hybrid recipe")
    expected = {key: event[key] for key in ("commit", "attribute", "system", "profile")}
    if any(recipe.get(key) != value for key, value in (expected | {"workload": workload}).items()):
        raise ValueError("Requested commit, target or profile does not match the hybrid recipe")
    if event.get("verification"):
        raise ValueError("Pinned offline hybrid recipes verify the exact NAR instead of running a verifier")
    if (
        not re.fullmatch(STORE_PATH, recipe.get("store_path", ""))
        or not re.fullmatch(r"[a-f0-9]{64}", recipe.get("expression_sha256", ""))
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}", recipe.get("project", ""))
        or not re.fullmatch(r"sha256-[A-Za-z0-9+/]{43}=", recipe.get("nar_hash", ""))
        or type(recipe.get("nar_size")) is not int
        or not 1 <= recipe["nar_size"] <= 64 * 1024**2
        or type(recipe.get("ttl_seconds")) is not int
        or not 1 <= recipe["ttl_seconds"] <= 900
    ):
        raise ValueError("Invalid hybrid recipe")
    return recipe


def verify_hybrid_identity(event, repository, repository_id):
    token = event.get("github_proof", "")
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", token):
        raise ValueError("A signed GitHub job identity is required for a hybrid submission")
    if len(token) > 20000:
        raise ValueError("GitHub identity token is too large")
    payload = token.split(".")[1]
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (UnicodeError, ValueError):
        raise ValueError("Invalid GitHub job identity") from None
    expected = {
        "iss": "https://token.actions.githubusercontent.com", "aud": "sts.amazonaws.com",
        "repository_id": repository_id, "repository": repository, "sha": event["commit"],
        "run_id": event["run_id"], "run_attempt": event["run_attempt"],
    }
    if not isinstance(claims, dict) or any(claims.get(key) != value for key, value in expected.items()):
        raise ValueError("GitHub request does not match the OIDC job identity")
    if claims.get("event_name") not in {"workflow_dispatch", "push"}:
        raise ValueError("Unapproved GitHub event for hybrid submissions")
    sts = boto3.client("sts")
    try:
        proof = sts.assume_role_with_web_identity(
            RoleArn=os.environ["GITHUB_PROOF_ROLE_ARN"],
            RoleSessionName=f"hybrid-proof-{event['run_id']}",
            WebIdentityToken=token, DurationSeconds=900,
            Policy=json.dumps({"Version": "2012-10-17", "Statement": [
                {"Effect": "Deny", "Action": "*", "Resource": "*"},
            ]}),
        )
    except sts.exceptions.ClientError:
        raise ValueError("AWS rejected the GitHub job identity") from None
    if not isinstance(claims.get("sub"), str) or proof.get("SubjectFromWebIdentityToken") != claims["sub"]:
        raise ValueError("AWS did not confirm the GitHub subject")


def stage_hybrid_manifest(execution_arn, recipe, system):
    job = hashlib.sha256(execution_arn.encode()).hexdigest()
    root = recipe["store_path"]
    manifest = json.dumps({
        "job": job, "project": recipe["project"], "system": system, "root": root,
        "paths": {root: {"narHash": recipe["nar_hash"], "narSize": recipe["nar_size"], "references": []}},
    }, sort_keys=True).encode()
    storage = boto3.client("s3")
    try:
        storage.put_object(
            Bucket=os.environ["HYBRID_STAGING_BUCKET"], Key=f"manifests/{job}.json",
            Body=manifest, ContentType="application/json", IfNoneMatch="*",
        )
    except storage.exceptions.ClientError as error:
        if error.response["Error"]["Code"] != "PreconditionFailed":
            raise
        # A replay has the same execution key and digest. The coordinator and
        # publisher independently check that the stored bytes match this digest.
    return hashlib.sha256(manifest).hexdigest()


def approved_closure(event, repository_id, workload):
    policy = json.loads(os.environ.get("HYBRID_CLOSURE_POLICY", "null"))
    bucket = os.environ.get("HYBRID_STAGING_BUCKET")
    if not policy or not bucket or event["system"] != "x86_64-linux" or event.get("verification"):
        raise ValueError("This repository or request has no approved offline closure route")
    identity = {key: event[key] for key in ("commit", "system", "profile", "attribute")}
    identity.update(repository_id=repository_id, workload=workload)
    public_git = event.get("execution_policy") == "shared-public-git"
    prefix = "prepared-git" if public_git else "prepared"
    key = prefix + "/{repository_id}/{commit}/{system}/{profile}/{workload}/{attribute}.json".format(**identity)
    s3 = boto3.client("s3")
    try:
        response = s3.get_object(Bucket=bucket, Key=key)
    except s3.exceptions.ClientError as error:
        if error.response["Error"]["Code"] not in ("NoSuchKey", "NotFound", "404", "AccessDenied"):
            raise
        raise ValueError("No readable evaluator approval for this exact commit and target") from None
    with response["Body"] as body:
        data = body.read(8193)
    if len(data) > 8192:
        raise ValueError("Evaluator approval exceeds the size limit")
    approval = json.loads(data)
    if any(approval.get(key) != value for key, value in identity.items()):
        raise ValueError("Evaluator approval does not match the request")
    values = approval["worker_plan"]
    protocol = "public-git-v1" if public_git else "offline-closure-v1"
    if (values.get("protocol") != protocol
            or identity["commit"] != values.get("commit") or identity["attribute"] != values.get("attribute")
            or not re.fullmatch(STORE_PATH, values.get("store_path", ""))
            or not re.fullmatch(r"[a-f0-9]{64}", values.get("expression_sha256", ""))):
        raise ValueError("Invalid evaluator closure plan")
    fields = ("protocol", "commit", "attribute", "store_path", "expression_sha256")
    if public_git:
        if (values.get("repository") != os.environ["REPOSITORY"] or values.get("system") != identity["system"]
                or not re.fullmatch(STORE_PATH, values.get("drv_path", "")) or not values["drv_path"].endswith(".drv")
                or not re.fullmatch(r"sha256-[A-Za-z0-9+/]{43}=", values.get("source_nar_hash", ""))):
            raise ValueError("Invalid public Git evaluator plan")
        fields += ("repository", "system", "drv_path", "source_nar_hash")
    elif (not re.fullmatch(r"[a-f0-9]{64}", values.get("input_sha256", ""))
          or type(values.get("input_bytes")) is not int or not 1 <= values["input_bytes"] <= 512 * 1024**2):
        raise ValueError("Invalid evaluator closure inputs")
    else:
        fields += ("input_sha256", "input_bytes")
    return {
        "target": f".#{identity['attribute']}", "project": policy["project"],
        "ttl_seconds": (policy.get("public_git_ttl_seconds") if public_git else None) or policy["ttl_seconds"],
        "worker_plan": {field: values[field] for field in fields} | {"trusted_hosts": policy["trusted_hosts"]},
    } | ({"max_attempts": policy.get("public_git_max_attempts", 2)} if public_git else {}) | (
        {field: policy[f"public_git_{field}"] for field in ("review_seconds", "resources")
         if public_git and policy.get(f"public_git_{field}") is not None}
    )


def record_submission(table, execution_arn, job):
    database = boto3.client("dynamodb")
    immutable = {
        key: job[key] for key in ("github", "system", "profile", "workload", "execution_policy")
    }
    if job["execution_policy"] == "shared-closure":
        immutable["result_path"] = job["worker_plan"]["store_path"]
    key = {"execution_arn": {"S": execution_arn}}
    data = {"S": json.dumps(immutable, sort_keys=True)}
    try:
        database.put_item(
            TableName=table,
            Item=key | {"job": data, "expires_at": {"N": str(int(time.time()) + 7 * 86400)}},
            ConditionExpression="attribute_not_exists(execution_arn)",
        )
    except database.exceptions.ConditionalCheckFailedException:
        existing = database.get_item(TableName=table, Key=key, ConsistentRead=True)
        if existing.get("Item", {}).get("job") != data:
            raise ValueError("GitHub execution was already bound to different submission data")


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
    policy = event.get("execution_policy", "aws-spot")
    if policy not in {"aws-spot", "shared-worker", "shared-closure", "shared-public-git"}:
        raise ValueError("Unsupported GitHub execution policy")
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

    recipe = hybrid_plan(event, workload) if policy == "shared-worker" else None
    if policy != "aws-spot":
        verify_hybrid_identity(event, repository, repository_id)
    closure = approved_closure(event, repository_id, workload) if policy in ("shared-closure", "shared-public-git") else None
    identity = [repository_id, commit, attribute, verification, system, profile, workload]
    if recipe is not None:
        identity += [policy, recipe]
    elif closure is not None:
        identity += [policy, closure]
    spot_disk = json.loads(os.environ["SPOT_DISK_POLICY"]) if policy == "aws-spot" and "SPOT_DISK_POLICY" in os.environ else None
    if spot_disk is not None:
        identity.append(spot_disk)
    job_id = "ci-" + hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:40]
    # Include the target so matrix jobs in the same GitHub run stay independent.
    name = f"{job_id}-{run_id}-{run_attempt}"
    execution_arn = machine.replace(":stateMachine:", ":execution:", 1) + f":{name}"
    job = {
        "job_id": job_id,
        "system": system,
        "profile": profile,
        "workload": workload,
        "execution_policy": policy,
        "trust_domain": f"github:{repository_id}",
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
    if recipe is not None:
        job.update(
            project=recipe["project"],
            target=".#fixture",  # Internal bounded publication protocol.
            ttl_seconds=recipe["ttl_seconds"],
            worker_plan={key: recipe[key] for key in ("commit", "attribute", "expression_sha256", "store_path")},
            staging_manifest_sha256=stage_hybrid_manifest(execution_arn, recipe, system),
        )
    elif closure is not None:
        job.update(closure)
        job["execution_policy"] = "shared-closure"
    elif spot_disk is not None:
        job["spot_disk"] = spot_disk
    record_submission(os.environ["SUBMISSIONS_TABLE"], execution_arn, job)
    try:
        states.start_execution(stateMachineArn=machine, name=name, input=json.dumps(job))
    except states.exceptions.ExecutionAlreadyExists:
        # A retry after a lost response returns the same execution, even if it ended.
        pass
    return {"job_id": job_id, "execution_arn": execution_arn}
