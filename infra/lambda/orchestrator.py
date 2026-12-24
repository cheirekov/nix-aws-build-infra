"""Step Functions build orchestrator.

Owns the build lifecycle so the submitting agent can disconnect: check the
cache, reserve an idempotent job record, provision an ephemeral spot worker,
poll for completion, retry transient infrastructure failures, and clean up.
The worker runs the existing AMI build-job mode and publishes to the cache
under its own instance role, so no agent credentials are needed during a build.
"""

import base64
import calendar
import hashlib
import json
import os
import re
import shlex
import time
import uuid

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

PROJECT = os.environ["PROJECT_NAME"]
_STORE_PATH = re.compile(r"/nix/store/[0123456789abcdfghijklmnpqrsvwxyz]{32}-[A-Za-z0-9+._?=-]{1,211}")
REGION = os.environ["AWS_REGION"]
CACHE_URL = os.environ["CACHE_URL"].rstrip("/")
CACHE_VERIFIER_ARN = os.environ.get("CACHE_VERIFIER_ARN", "")
JOBS_TABLE = os.environ["JOBS_TABLE"]
BUDGET_TABLE = os.environ.get("BUDGET_TABLE", "")
KMS_KEY_ID = os.environ["KMS_KEY_ID"]
INSTANCE_PROFILE = os.environ["INSTANCE_PROFILE"]
SECURITY_GROUP_ID = os.environ["SECURITY_GROUP_ID"]
SUBNET_IDS = json.loads(os.environ["SUBNET_IDS"])
SUBNET_ZONES = json.loads(os.environ.get("SUBNET_ZONES", "{}"))
NOTIFY_TOPIC_ARN = os.environ.get("NOTIFY_TOPIC_ARN", "")
MONTHLY_BUDGET_USD = float(os.environ.get("MONTHLY_BUDGET_USD", "25"))
MAX_ATTEMPTS = 2
CAPACITY_RETRY_DELAYS = (60, 120, 240)
CAPACITY_ERROR_CODES = {"UnfulfillableCapacity", "InsufficientInstanceCapacity"}
STARTUP_GRACE_SECONDS = 8 * 60
HEARTBEAT_TIMEOUT_SECONDS = 3 * 60
QUIET_BUILD_SECONDS = 15 * 60
MIN_RETRY_SECONDS = STARTUP_GRACE_SECONDS + 60
RETRYABLE_FAILURES = {"oom", "heartbeat_lost", "spot_interruption", "resume_infra"}
SPOT_STATE_REASONS = {"Server.SpotInstanceTermination", "Server.SpotInstanceShutdown"}
STOPPED_STATES = {"terminated", "absent"}
CONTENTION_REASONS = {"TransactionConflict", "ThrottlingError", "ProvisionedThroughputExceeded"}


class BudgetExceeded(RuntimeError):
    """The atomic monthly reservation did not fit the approved budget."""


class BudgetContention(RuntimeError):
    """Another job used the shared budget counters first. Step Functions retries this name."""


class CleanupIncomplete(RuntimeError):
    """AWS has yet to confirm that the attempt's resources were released."""


class SpotCapacityUnavailable(RuntimeError):
    """EC2 confirmed that the current Spot request could not be fulfilled."""


# Instance pools and TTL per (system, profile), mirroring the CLI profiles.
PROFILES = {
    ("x86_64-linux", "standard"): {
        "types": ["c7i.4xlarge", "c6a.4xlarge", "c8a.4xlarge", "m7i.4xlarge"],
        "volume_gb": 150, "iops": 3000, "throughput": 125, "ttl_hours": 4,
        "max_jobs": 2, "cores": 16, "spot_hourly_cap": 0.45,
    },
    ("x86_64-linux", "large"): {
        "types": ["c8i.8xlarge", "c6a.8xlarge", "c7i.8xlarge", "m7i.8xlarge"],
        "volume_gb": 350, "iops": 6000, "throughput": 250, "ttl_hours": 10,
        "max_jobs": 2, "cores": 32, "spot_hourly_cap": 0.70,
    },
    ("aarch64-linux", "standard"): {
        "types": ["c8g.4xlarge", "c7g.4xlarge", "m8g.4xlarge", "m7g.4xlarge"],
        "volume_gb": 150, "iops": 3000, "throughput": 125, "ttl_hours": 4,
        "max_jobs": 2, "cores": 16, "spot_hourly_cap": 0.45,
    },
    ("aarch64-linux", "large"): {
        "types": ["c8g.8xlarge", "c7g.8xlarge", "m8g.8xlarge", "m7g.8xlarge"],
        "volume_gb": 350, "iops": 6000, "throughput": 250, "ttl_hours": 10,
        "max_jobs": 2, "cores": 32, "spot_hourly_cap": 0.70,
    },
}

# Keep these workload-specific pools in sync with the CLI's Spot estimates.
MEMORY_HEAVY_INSTANCE_TYPES = {
    "x86_64-linux": ("r8a.4xlarge", "m7i.8xlarge", "r7i.4xlarge", "m8i.8xlarge"),
    "aarch64-linux": ("r8g.4xlarge", "m8g.8xlarge", "m7g.8xlarge"),
}

ec2 = boto3.client("ec2", region_name=REGION)
# A resumable build runs in a guest and keeps its disk and memory on a second
# volume. Its pools are Intel families with nested virtualization, and the guest
# fits the smallest of them so that any replacement can hold its saved memory.
RESUME_PROFILES = {
    ("x86_64-linux", "standard"): {"types": ("c8i.4xlarge", "m8i.4xlarge"), "memory_mib": 27 * 1024, "cpus": 16},
    ("x86_64-linux", "large"): {"types": ("c8i.8xlarge", "m8i.8xlarge"), "memory_mib": 58 * 1024, "cpus": 32},
}
# The memory copy and the guest disk share this volume.
RESUME_IOPS, RESUME_THROUGHPUT = 16_000, 500
RESUME_EXTRA_GIB = 8  # guest base image and filesystem overhead
RESUME_RESULT_GIB = 32  # exported closure, when the job gives no estimate
RESUME_MAX_ATTEMPTS = 3  # An interrupted attempt keeps its work.
# ModifyVolume has no client token. Let the durable intent control submission.
ec2_resize = boto3.client("ec2", region_name=REGION, config=Config(retries={"total_max_attempts": 1}))
ssm = boto3.client("ssm", region_name=REGION)
sns = boto3.client("sns", region_name=REGION)
lambda_client = boto3.client(
    "lambda", region_name=REGION,
    # Leave time inside this Lambda's own 900 s limit to act on a slow verifier.
    config=Config(connect_timeout=10, read_timeout=840, retries={"total_max_attempts": 1}),
)
dynamodb = boto3.resource("dynamodb", region_name=REGION)
table = dynamodb.Table(JOBS_TABLE)
# A dedicated low-level client. The resource meta.client still carries the
# DynamoDB document-transformation handler, which would re-type the explicit
# {"N": ...} attribute values below into maps and break the expressions.
ddb = boto3.client("dynamodb", region_name=REGION)


def _now():
    return int(time.time())


def _ignore_not_found(fn, *codes):
    try:
        return fn()
    except ClientError as exc:
        if exc.response["Error"]["Code"] not in codes:
            raise


class CacheProbeUnavailable(RuntimeError):
    """The project cache could not distinguish a hit from a miss."""


def verify_result_closure(store_path):
    """Ask the trusted cache publisher to verify signatures and NAR contents."""
    if not CACHE_VERIFIER_ARN:
        return False
    try:
        response = lambda_client.invoke(
            FunctionName=CACHE_VERIFIER_ARN,
            InvocationType="RequestResponse",
            Payload=json.dumps({"action": "probe_closure_cache", "store_path": store_path}).encode(),
        )
        payload = json.loads(response["Payload"].read())
    except (ClientError, BotoCoreError, ValueError, KeyError, TypeError) as exc:
        print(f"[orchestrator] cache verification failed: {type(exc).__name__}: {exc}"[:600])
        return None
    if not isinstance(response, dict) or response.get("FunctionError") or not isinstance(payload, dict):
        return None
    if payload.get("state") == "miss":
        return False
    if payload.get("state") == "published" and payload.get("store_path") == store_path:
        return True
    return None


def check_cache(job):
    """A result is reusable only after the trusted verifier accepts its closure."""
    out_path = job["out_path"]
    cached = verify_result_closure(out_path)
    if cached is None:
        raise CacheProbeUnavailable("Project cache could not establish whether the result exists")
    job["cached"] = cached
    if cached:
        job["result_path"] = out_path
        job["state"] = "completed"
        job["cache_verified"] = True
        job["deduplicated"] = False
    return job


def _budget_month(now=None):
    value = time.gmtime(now)
    return f"{value.tm_year:04d}-{value.tm_mon:02d}"


def _micros(value):
    return round(float(value) * 1_000_000)


def _stored_number(item, field):
    value = item.get(field, 0)
    if isinstance(value, dict):
        value = value.get("N", 0)
    return int(value or 0)


def _budget_already_settled(job):
    if int(job.get("budget_released_micros", 0)):
        return True
    existing = ddb.get_item(
        TableName=JOBS_TABLE, Key={"job_id": {"S": job["job_id"]}}, ConsistentRead=True,
    ).get("Item", {})
    released = _stored_number(existing, "budget_released_micros")
    if released:
        job["budget_released_micros"] = released
        job["budget_settled_cost_micros"] = _stored_number(existing, "budget_settled_cost_micros")
    return bool(released)


def _budget_admission(projected):
    """Atomically reserve a slice of the monthly budget for one active job."""
    amount = _micros(projected)
    budget = _micros(MONTHLY_BUDGET_USD)
    if amount > budget:
        raise BudgetExceeded("monthly budget ceiling reached")
    return amount, budget


def _cancellation_codes(exc):
    return {reason.get("Code") for reason in exc.response.get("CancellationReasons", [])} - {None, "None"}


def _month_start(year, month):
    return int(calendar.timegm((year, month, 1, 0, 0, 0, 0, 0, 0)))


def _legacy_monthly_cost(month):
    """Read pre-ledger spend once, before the first reservation of a month."""
    year, month_number = (int(value) for value in month.split("-"))
    start = _month_start(year, month_number)
    end = _month_start(year + (month_number == 12), 1 if month_number == 12 else month_number + 1)
    total = 0.0
    paginator = ddb.get_paginator("scan")
    for page in paginator.paginate(
        TableName=JOBS_TABLE,
        FilterExpression="created_at >= :start AND created_at < :end AND attribute_not_exists(budget_month)",
        ExpressionAttributeValues={":start": {"N": str(start)}, ":end": {"N": str(end)}},
        ConsistentRead=True,
    ):
        for item in page.get("Items", []):
            cost_cell = item.get("cost_usd", {})
            try:
                total += float(cost_cell.get("N", cost_cell.get("S", 0)))
            except (TypeError, ValueError):
                pass
    return total


def _budget_snapshot(month):
    existing = ddb.get_item(
        TableName=BUDGET_TABLE, Key={"month": {"S": month}}, ConsistentRead=True,
    ).get("Item")
    if existing:
        return _stored_number(existing, "spent_micros"), _stored_number(existing, "reserved_micros"), True
    return _micros(_legacy_monthly_cost(month)), 0, False


def _release_budget(job, actual_cost):
    """Release this job's reservation and record its measured cost exactly once."""
    amount = int(job.get("budget_reserved_micros", 0))
    month = job.get("budget_month")
    if not amount or not month:
        return
    settled = _micros(actual_cost)
    ddb.transact_write_items(
        TransactItems=[
            {"Update": {
                "TableName": BUDGET_TABLE,
                "Key": {"month": {"S": month}},
                "UpdateExpression": (
                    "SET reserved_micros = reserved_micros - :reserved "
                    "ADD spent_micros :spent"
                ),
                "ConditionExpression": "reserved_micros >= :reserved",
                "ExpressionAttributeValues": {
                    ":reserved": {"N": str(amount)},
                    ":spent": {"N": str(settled)},
                },
            }},
            {"Update": {
                "TableName": JOBS_TABLE,
                "Key": {"job_id": {"S": job["job_id"]}},
                "UpdateExpression": (
                    "SET budget_released_micros = :reserved, budget_settled_cost_micros = :spent, "
                    "budget_settlement_pending = :pending"
                ),
                "ConditionExpression": (
                    "execution_id = :owner AND "
                    "(attribute_not_exists(budget_released_micros) OR budget_released_micros = :zero)"
                ),
                "ExpressionAttributeValues": {
                    ":owner": {"S": job["execution_id"]},
                    ":reserved": {"N": str(amount)},
                    ":spent": {"N": str(settled)},
                    ":zero": {"N": "0"},
                    ":pending": {"BOOL": False},
                },
            }},
        ],
    )
    job["budget_released_micros"] = amount
    job["budget_settled_cost_micros"] = settled


def _settle_budget(job, now):
    """Record the job's cost, or mark it pending while cleanup is unconfirmed. Safe to repeat."""
    if job.get("cleanup_error") and job.get("adaptive_disk_max_gib"):
        # Settlement remains blocked. Estimate at the admitted ceiling even
        # when the read failure causing pending cleanup also affects DynamoDB.
        job["attempt_volume_upper_gib"] = job["adaptive_disk_max_gib"]
    cost = round(_attempt_cost(job, PROFILES[(job["system"], job["profile"])], now), 4)
    job["budget_settlement_pending"] = False
    if job.get("budget_month") and int(job.get("budget_reserved_micros", 0)):
        if _budget_already_settled(job):
            cost = job["budget_settled_cost_micros"] / 1_000_000
        elif job.get("cleanup_error"):
            job["budget_settlement_pending"] = True
        else:
            try:
                _release_budget(job, cost)
            except ClientError as exc:
                if (exc.response["Error"]["Code"] != "TransactionCanceledException"
                        or not _budget_already_settled(job)):
                    codes = _cancellation_codes(exc)
                    if codes and codes <= CONTENTION_REASONS:
                        raise BudgetContention("budget settlement was contended") from exc
                    raise
            cost = job["budget_settled_cost_micros"] / 1_000_000
    job["cost_usd"] = cost


def _spot_disk(job, profile):
    sizing = job.get("spot_disk")
    if sizing is None:
        return profile["volume_gb"], 0
    fields = {"workspace_gib", "result_gib", "max_ebs_gib"}
    if (not isinstance(sizing, dict) or set(sizing) != fields
            or any(type(value) is not int or not 1 <= value <= 1024 for value in sizing.values())):
        raise ValueError("Invalid EC2 disk envelope")
    # One result in the Nix store plus up to one result's worth of upload
    # scratch. Space for the base image and free-space reserve is separate.
    required = sizing["workspace_gib"] + 2 * sizing["result_gib"]
    volume = max(profile["volume_gb"], required + 16)
    if volume > sizing["max_ebs_gib"]:
        raise ValueError(f"EC2 needs {volume} GiB EBS, approved maximum is {sizing['max_ebs_gib']} GiB")
    return volume, required


def _spot_overhead(volume, profile):
    # Same conservative gp3 estimate as the CLI within the approved envelope.
    return 0.10 + (volume - profile["volume_gb"]) * 0.10 / 730


def _spot_cost(seconds, volume, profile):
    return seconds / 3600 * (profile["spot_hourly_cap"] + _spot_overhead(volume, profile))


def _state_gib(job, volume):
    if not job.get("resume"):
        return 0
    memory = RESUME_PROFILES[(job["system"], job["profile"])]["memory_mib"]
    result = (job.get("spot_disk") or {}).get("result_gib", RESUME_RESULT_GIB)
    # Guest disk, saved memory, exported closure and the base image.
    return volume + memory // 1024 + result + RESUME_EXTRA_GIB


def _state_cost(job, seconds, volume):
    """gp3 size, IOPS and throughput of the state volume, at list prices rounded up."""
    if not job.get("resume"):
        return 0
    hourly = ((job.get("state_gib") or _state_gib(job, volume)) * 0.10 + (RESUME_IOPS - 3000) * 0.006
              + (RESUME_THROUGHPUT - 125) * 0.048) / 730
    return seconds / 3600 * hourly


def _job_cost(job, seconds, volume, profile):
    return _spot_cost(seconds, volume, profile) + _state_cost(job, seconds, volume)


def _state_total(job, now, profile):
    """The state volume is billed from its creation until it is deleted."""
    created = job.get("state_volume_created_at")
    if not created:
        return 0
    end = job.get("state_volume_until") or now
    return _state_cost(job, max(0, end - created), job.get("volume_gib", profile["volume_gb"]))


def _attempt_billing_volume(job, profile):
    return max(
        job.get("volume_gib", profile["volume_gb"]),
        job.get("attempt_volume_gib", 0),
        job.get("attempt_volume_upper_gib", 0),
    )


def _attempt_cost(job, profile, now):
    billing = job.get("attempt_billing", {})
    cost = _state_total(job, now, profile) + sum(
        _spot_cost(attempt["seconds"], attempt["volume_gib"], profile) for attempt in billing.values()
    )
    if job.get("attempt_token") in billing or job.get("attempt_cleanup_confirmed"):
        return cost
    seconds = max(0, now - int(job["started_at"])) if job.get("started_at") else 0
    if not billing:
        seconds = max(seconds, int(job.get("worker_seconds", 0)))
    return cost + _spot_cost(seconds, _attempt_billing_volume(job, profile), profile)


def _resume_rejection(job, volume):
    """Explain why this job cannot keep its state across machines."""
    if (job["system"], job["profile"]) not in RESUME_PROFILES:
        return "resume is available only for x86_64-linux"
    if job.get("workload") == "memory-heavy":
        return "resume does not support the memory-heavy workload"
    if job.get("build_to_end"):
        return "resume does not support build_to_end disk growth"
    sizing = job.get("spot_disk")
    total = volume + _state_gib(job, volume)
    if sizing and total > sizing["max_ebs_gib"]:
        return f"resume needs {total} GiB EBS in two volumes, approved maximum is {sizing['max_ebs_gib']} GiB"
    return None


def _disk_recovery_proposal(job, failure):
    """Quote a fresh, bounded attempt only when the failure measured a deficit."""
    sizing = job.get("spot_disk")
    disk = failure.get("disk")
    profile = PROFILES.get((job.get("system"), job.get("profile")))
    # The state volume of a resumable job keeps its size.
    if (job.get("resume") or sizing is None or profile is None
            or not isinstance(disk, dict) or disk.get("phase") != "cache_publish"):
        return None
    needed, available = disk.get("required_bytes"), disk.get("available_bytes")
    if type(needed) is not int or type(available) is not int or not 0 <= available < needed < 2**63:
        return None
    gib = 2**30
    # Account for the measured shortage and any space the realized closure
    # already consumed beyond the original estimate.
    realized = disk.get("closure_bytes")
    measured_result = (realized + gib - 1) // gib if type(realized) is int and 0 < realized < 2**63 else 0
    larger = sizing | {"result_gib": max(sizing["result_gib"], measured_result)}
    current, _ = _spot_disk(job, profile)
    if job.get("attempt_fs_grown"):
        current = max(current, job.get("attempt_volume_gib", 0))
    target = current + (needed - available + gib - 1) // gib
    largest_required = larger["workspace_gib"] + 2 * larger["result_gib"] + 16
    larger["workspace_gib"] += max(0, target - largest_required)
    try:
        volume, _ = _spot_disk(job | {"spot_disk": larger}, profile)
    except ValueError:
        return {"state": "outside_approved_disk", "minimum_ebs_gib": max(target, largest_required),
                "approved_max_ebs_gib": sizing["max_ebs_gib"]}
    return {
        "state": "approval_required",
        "spot_disk": larger,
        "ebs_gib": volume,
        "upper_bound_usd_estimate": round(profile["ttl_hours"] * (profile["spot_hourly_cap"]
                                                                + _spot_overhead(volume, profile)), 4),
    }


def _existing_reservation(job, existing):
    """Reconstruct the terminal state when a Lambda response was lost."""
    job.update(
        reserved=True, deduplicated=False, attempts=0,
        build_deadline=int(existing["build_deadline"]),
        budget_month=existing.get("budget_month"),
        budget_reserved_micros=_stored_number(existing, "budget_reserved_micros"),
        result_path=existing.get("result_path", ""),
    )
    profile = PROFILES[(job["system"], job["profile"])]
    job["volume_gib"], _ = _spot_disk(job, profile)
    state = existing.get("state")
    if state not in {"completed", "failed"}:
        return job
    verified = state == "completed" and existing.get("cache_verified") is True
    if verified:
        verified = (existing.get("result_path") == _expected_reserved_output(job, existing)
                    and verify_result_closure(existing["result_path"]) is True)
    job.update(
        reserved=False, deduplicated=True, state=state if verified else "failed",
        cache_verified=verified,
        deduplicated_state=state if verified else "failed",
    )
    if state == "completed" and not verified:
        job["error"] = {"kind": "cache", "message": "the earlier result is not verified in the project cache"}
    return job


def _expected_reserved_output(job, existing):
    if job.get("out_path"):
        return job["out_path"]
    # GitHub job IDs bind repo, commit, attribute, verification and profile.
    # Only a completed job for that identity can supply its previously verified output.
    if job.get("github") and existing.get("state") == "completed" and existing.get("cache_verified") is True:
        return existing.get("result_path")
    return None


def reserve(job):
    """Deduplicate active jobs and admit one profile time window."""
    profile = PROFILES[(job["system"], job["profile"])]
    try:
        volume, _ = _spot_disk(job, profile)
        if job.get("resume") and (reason := _resume_rejection(job, volume)):
            raise ValueError(reason)
    except ValueError as exc:
        job.update(reserved=False, deduplicated=False, state="failed",
                   error={"kind": "resource_mismatch", "message": str(exc)})
        return job
    existing = table.get_item(Key={"job_id": job["job_id"]}, ConsistentRead=True).get("Item", {})
    if existing.get("execution_id") == job["execution_id"]:
        # A Lambda response may be lost after the conditional write succeeded.
        return _existing_reservation(job, existing)
    if job.get("github") and existing.get("state") == "completed" and not existing.get("cleanup_pending"):
        path = _expected_reserved_output(job, existing)
        if CACHE_VERIFIER_ARN and isinstance(path, str) and _STORE_PATH.fullmatch(path):
            cached = verify_result_closure(path)
            if cached is None:
                raise CacheProbeUnavailable("Cannot verify the previously published GitHub result")
            if cached:
                job.update(reserved=False, deduplicated=True, state="completed", deduplicated_state="completed",
                           cache_verified=True, result_path=path)
                return job
    budget_volume = (job["spot_disk"]["max_ebs_gib"] if job.get("build_to_end") is True
                     and job.get("spot_disk") else volume)
    projected = _job_cost(job, profile["ttl_hours"] * 3600, budget_volume, profile)
    now = _now()
    deadline = now + profile["ttl_hours"] * 3600
    month = _budget_month(now)
    spent, held, initialized = _budget_snapshot(month)
    try:
        amount, budget = _budget_admission(projected)
        if spent + held + amount > budget:
            raise BudgetExceeded("monthly budget ceiling reached")
    except BudgetExceeded:
        job.update(reserved=False, deduplicated=False, state="failed",
                   error={"kind": "infra", "message": "monthly budget ceiling reached"})
        return job
    item = {
        "job_id": {"S": job["job_id"]},
        "state": {"S": "provisioning"},
        "execution_id": {"S": job["execution_id"]},
        "installable": {"S": job["installable"]},
        "system": {"S": job["system"]},
        "profile": {"S": job["profile"]},
        "out_path": {"S": job.get("out_path", "")},
        "attempts": {"N": "0"},
        "cost_usd": {"N": str(round(projected, 4))},
        "budget_month": {"S": month},
        "budget_reserved_micros": {"N": str(amount)},
        "cache_verified": {"BOOL": False},
        "build_deadline": {"N": str(deadline)},
        "created_at": {"N": str(now)},
        "expires_at": {"N": str(now + 93 * 86400)},
    }
    try:
        ddb.transact_write_items(
            TransactItems=[
                {"Put": {
                    "TableName": JOBS_TABLE,
                    "Item": item,
                    "ConditionExpression": (
                        "attribute_not_exists(job_id) OR ("
                        "#s IN (:completed, :failed) AND attribute_not_exists(cleanup_pending) AND "
                        "(attribute_not_exists(budget_month) OR budget_released_micros > :zero))"
                    ),
                    "ExpressionAttributeNames": {"#s": "state"},
                    "ExpressionAttributeValues": {
                        ":completed": {"S": "completed"}, ":failed": {"S": "failed"},
                        ":zero": {"N": "0"},
                    },
                }},
                {"Update": {
                    "TableName": BUDGET_TABLE,
                    "Key": {"month": {"S": month}},
                    "UpdateExpression": (
                        "SET spent_micros = if_not_exists(spent_micros, :opening) "
                        "ADD reserved_micros :amount"
                    ),
                    "ConditionExpression": (
                        "spent_micros = :opening AND reserved_micros = :held"
                        if initialized else "attribute_not_exists(#month)"
                    ),
                    "ExpressionAttributeValues": {
                        ":amount": {"N": str(amount)},
                        ":opening": {"N": str(spent)},
                        **({":held": {"N": str(held)}} if initialized else {}),
                    },
                    **({} if initialized else {"ExpressionAttributeNames": {"#month": "month"}}),
                }},
            ],
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] not in {
            "ConditionalCheckFailedException", "TransactionCanceledException",
        }:
            raise
        existing = table.get_item(Key={"job_id": job["job_id"]}, ConsistentRead=True).get("Item", {})
        if existing.get("execution_id") == job["execution_id"]:
            return _existing_reservation(job, existing)
        state = existing.get("state")
        blocked = existing and (
            state not in {"completed", "failed"} or "cleanup_pending" in existing
            or ("budget_month" in existing and not _stored_number(existing, "budget_released_micros"))
        )
        reasons = exc.response.get("CancellationReasons", [])
        if not existing or (
            not blocked and (not reasons or reasons[0].get("Code") != "ConditionalCheckFailed")
        ):
            # A different job may have updated the monthly counters. Step
            # Functions repeats the step with a new, strongly consistent read.
            if _cancellation_codes(exc) <= CONTENTION_REASONS | {"ConditionalCheckFailed"}:
                raise BudgetContention("budget reservation was contended") from exc
            raise
        result_path = existing.get("result_path", "")
        verified = (
            state == "completed" and existing.get("cache_verified") is True
            and result_path == _expected_reserved_output(job, existing) and verify_result_closure(result_path) is True
        )
        if state == "completed" and not verified:
            state = "failed"
            job["error"] = {"kind": "cache", "message": "the earlier result is not verified in the project cache"}
        state = state or "building"
        job.update(reserved=False, deduplicated=True, state=state,
                   deduplicated_state=state, cache_verified=verified, result_path=result_path)
        return job
    job.update(reserved=True, deduplicated=False, attempts=0, build_deadline=deadline,
               budget_month=month, budget_reserved_micros=amount,
               volume_gib=volume if job.get("spot_disk") is not None else profile["volume_gb"])
    return job


def _launch_data(job, profile, image, parameter_name, deadline):
    job_id = job["job_id"]
    user_data = "\n".join([
        "#!/usr/bin/env bash",
        "set -euo pipefail",
        f"if (( $(date +%s) >= {deadline} )); then shutdown -h now; exit 0; fi",
        f"echo {shlex.quote(REGION)} > /etc/nix-aws-runner/aws-region",
        f"echo {shlex.quote(parameter_name)} > /etc/nix-aws-runner/run-parameter",
        "mkdir -p /run/systemd/system/nix-aws-runner.service.d",
        (
            r"printf '[Service]\nRestart=no\nOOMPolicy=continue\n' > "
            "/run/systemd/system/nix-aws-runner.service.d/build-job.conf"
        ),
        "systemctl daemon-reload",
        (
            "systemd-run --unit=nix-aws-build-deadline --timer-property=AccuracySec=1s "
            f"--on-calendar=@{deadline} /usr/sbin/shutdown -h now"
        ),
        "systemctl start nix-aws-runner.service",
    ])
    tags = [
        {"Key": "Name", "Value": f"nix-aws-job-{job_id[:12]}"},
        {"Key": "ManagedBy", "Value": PROJECT},
        {"Key": "Project", "Value": PROJECT},
        {"Key": "SessionId", "Value": job_id},
        {"Key": "BuildAttempt", "Value": job["attempt_token"]},
        {"Key": "ExpiresAt", "Value": str(deadline)},
    ]
    return {
        "ImageId": image["ImageId"],
        "IamInstanceProfile": {"Name": INSTANCE_PROFILE},
        "SecurityGroupIds": [SECURITY_GROUP_ID],
        "UserData": base64.b64encode(user_data.encode()).decode(),
        "MetadataOptions": {
            "HttpTokens": "required", "HttpEndpoint": "enabled", "HttpPutResponseHopLimit": 1,
        },
        "InstanceInitiatedShutdownBehavior": "terminate",
        "BlockDeviceMappings": [{
            # Ubuntu and NixOS images name the root device differently.
            "DeviceName": image["RootDeviceName"],
            "Ebs": {
                "DeleteOnTermination": True, "Encrypted": True, "VolumeType": "gp3",
                "VolumeSize": profile["volume_gb"], "Iops": profile["iops"],
                "Throughput": profile["throughput"],
            },
        }],
        "TagSpecifications": [
            {"ResourceType": rt, "Tags": tags}
            for rt in ("instance", "volume")
        ],
    }


def _create_fleet(launch_template_id, overrides, job, profile):
    """One instant spot fleet, excluding capacity-starved pools between tries."""
    remaining = list(overrides)
    last_errors = []
    error_codes = set()
    for request in range(len(overrides)):
        fleet_args = {
            "Type": "instant",
            "ClientToken": f"{job['attempt_token']}-{request}",
            "SpotOptions": {
                "AllocationStrategy": "price-capacity-optimized",
                "InstanceInterruptionBehavior": "terminate",
                "MaxTotalPrice": str(profile["spot_hourly_cap"]),
            },
            "TargetCapacitySpecification": {"TotalTargetCapacity": 1, "DefaultTargetCapacityType": "spot"},
            "LaunchTemplateConfigs": [{
                "LaunchTemplateSpecification": {
                    "LaunchTemplateId": launch_template_id, "Version": "$Latest",
                },
                "Overrides": remaining,
            }],
            "TagSpecifications": [{
                "ResourceType": "fleet",
                "Tags": [
                    {"Key": "ManagedBy", "Value": PROJECT},
                    {"Key": "Project", "Value": PROJECT},
                    {"Key": "SessionId", "Value": job["job_id"]},
                    {"Key": "BuildAttempt", "Value": job["attempt_token"]},
                    {"Key": "ExpiresAt", "Value": str(job["build_deadline"])},
                ],
            }],
        }
        try:
            fleet = ec2.create_fleet(**fleet_args)
        except ClientError as exc:
            code = exc.response["Error"]["Code"]
            if (error_codes | {code}) <= CAPACITY_ERROR_CODES:
                raise SpotCapacityUnavailable(
                    f"no Spot capacity within the profile price cap: {code}"
                ) from exc
            raise
        instances = [i for g in fleet.get("Instances", []) for i in g.get("InstanceIds", [])]
        fleet_id = fleet.get("FleetId", "")
        if instances:
            return fleet_id, instances[0]
        errors = fleet.get("Errors", [])
        last_errors = errors
        error_codes.update(error.get("ErrorCode") for error in errors)
        if not errors:
            error_codes.add(None)
        print(f"[orchestrator] create-fleet fleet_id={fleet_id} instances=0 errors={json.dumps(errors)[:1200]}", flush=True)
        rejected = [
            e.get("LaunchTemplateAndOverrides", {}).get("Overrides", {}) for e in errors
        ]
        if fleet_id:
            _delete_fleet(fleet_id)
        available = [
            o for o in remaining
            if not any(r.get("InstanceType") == o["InstanceType"]
                       and r.get("SubnetId", o["SubnetId"]) == o["SubnetId"]
                       for r in rejected)
        ]
        if not available or available == remaining:
            break
        remaining = available
    if error_codes and error_codes <= CAPACITY_ERROR_CODES:
        raise SpotCapacityUnavailable(
            f"no Spot capacity within the profile price cap: {json.dumps(last_errors)[:800]}"
        )
    raise RuntimeError(f"EC2 Fleet returned no worker: {json.dumps(last_errors)[:800]}")


def _delete_fleet(fleet_id):
    result = _ignore_not_found(
        lambda: ec2.delete_fleets(FleetIds=[fleet_id], TerminateInstances=True),
        "InvalidFleetId.NotFound",
    )
    for entry in (result or {}).get("UnsuccessfulFleetDeletions", []):
        error = entry["Error"]
        if error["Code"] != "fleetIdDoesNotExist":
            raise CleanupIncomplete(f"could not delete fleet {fleet_id}: {error['Code']}")


def _put_status(job_id, marker):
    value = json.dumps(marker, ensure_ascii=False, separators=(",", ":"))
    if len(value.encode()) > 4096 and marker.get("error"):
        error = {key: val for key, val in marker["error"].items() if key != "log_excerpt"}
        value = json.dumps({**marker, "error": error}, ensure_ascii=False, separators=(",", ":"))
    ssm.put_parameter(
        Name=f"/{PROJECT}/jobs/{job_id}/status", Type="String",
        Value=value, Overwrite=True,
    )


def _update_job(job, *, remove=(), **fields):
    names, values, updates = {}, {}, []
    for key, value in fields.items():
        names[f"#{key}"] = key
        if isinstance(value, bool):
            values[f":{key}"] = {"BOOL": value}
        elif isinstance(value, (int, float)):
            values[f":{key}"] = {"N": str(value)}
        else:
            values[f":{key}"] = {"S": str(value)}
        updates.append(f"#{key} = :{key}")
    names["#owner"] = "execution_id"
    values[":owner"] = {"S": job["execution_id"]}
    names.update({f"#{key}": key for key in remove})
    remove_clause = " REMOVE " + ", ".join(f"#{key}" for key in remove) if remove else ""
    ddb.update_item(
        TableName=JOBS_TABLE, Key={"job_id": {"S": job["job_id"]}},
        UpdateExpression="SET " + ", ".join(updates) + remove_clause,
        ConditionExpression="#owner = :owner",
        ExpressionAttributeNames=names, ExpressionAttributeValues=values,
    )


def _parameter(job, name):
    return f"/{PROJECT}/jobs/{job['job_id']}/{name}"


def _cancel_name(job):
    execution = hashlib.sha256(job["execution_id"].encode()).hexdigest()
    return f"{execution}/cancel"


def _operator_cancelled(job):
    marker = _get_parameter(job, _cancel_name(job))
    if not marker or marker.get("Value") != "requested":
        return False
    job.pop("capacity_unavailable", None)
    job.pop("capacity_wait_seconds", None)
    job["retry_build"] = False
    _failed(job, "cancelled", "operator requested cancellation")
    return True


def prepare_attempt(job):
    if _operator_cancelled(job):
        job["skip_provision"] = True
        return job
    if job.get("cleanup_error"):
        job["skip_provision"] = True
        job["retry_skipped"] = "previous attempt cleanup is pending"
        return job
    capacity_retry = job.get("state") == "waiting_for_capacity"
    minimum = job.get("retry_required_seconds", MIN_RETRY_SECONDS)
    if job["attempts"] and job["build_deadline"] - _now() < minimum:
        job["skip_provision"] = True
        job["retry_skipped"] = "insufficient time in the approved build window after cleanup"
        return job
    job["skip_provision"] = False
    if "retry_volume_gib" in job:
        profile = PROFILES[(job["system"], job["profile"])]
        now = _now()
        cost = _attempt_cost(job, profile, now) + _job_cost(
            job, job["build_deadline"] - now, job["retry_volume_gib"], profile,
        )
        if _micros(cost) > job.get("budget_reserved_micros", 0):
            job["skip_provision"] = True
            job["retry_skipped"] = "the larger disk is outside the reserved budget after cleanup"
            return job
        job["volume_gib"] = job.pop("retry_volume_gib")
        job["spot_disk"] = job.pop("retry_spot_disk")
    if capacity_retry:
        job["capacity_retries"] = job.get("capacity_retries", 0) + 1
    else:
        job["attempts"] += 1
    job["attempt_token"] = uuid.uuid4().hex
    job["started_at"] = _now()
    job["state"] = "provisioning"
    for field in (
        "instance_id", "fleet_id", "launch_template_id", "error", "build_state",
        "capacity_unavailable", "capacity_wait_seconds", "worker_activity",
        "disk_growth", "adaptive_disk_max_gib", "attempt_volume_gib",
        "attempt_volume_upper_gib", "attempt_root_volume_id", "attempt_fs_grown", "attempt_cleanup_confirmed",
    ):
        job.pop(field, None)
    return job


def _parallelism(job, profile):
    # One heavy derivation may use every vCPU. An OOM retry halves this. The
    # guest of a resumable job keeps its CPUs, and its OOM is never retried.
    reduced = not job.get("resume") and job["attempts"] > 1 and job.get("attempt_failure", {}).get("kind") not in {
        "spot_interruption", "disk_space",
    }
    if job.get("workload") == "memory-heavy":
        if job["profile"] != "large":
            raise ValueError("memory-heavy requires the large profile")
        return (1, 8) if reduced else (1, 16)
    if not reduced:
        return profile["max_jobs"], profile["cores"]
    return max(1, profile["max_jobs"] // 2), max(1, profile["cores"] // 2)


def provision(job):
    if _operator_cancelled(job):
        return job
    profile = PROFILES[(job["system"], job["profile"])]
    volume, required_free_gib = _spot_disk(job, profile)
    if required_free_gib and job.get("volume_gib") != volume:
        return _failed(job, "resource_mismatch", "EC2 disk envelope was not admitted before provisioning")
    deadline = job["build_deadline"]
    if _now() >= deadline:
        raise RuntimeError("approved build window expired before provisioning")
    system = job["system"]
    resume = RESUME_PROFILES[(system, job["profile"])] if job.get("resume") else None
    types = (MEMORY_HEAVY_INSTANCE_TYPES[system]
             if job.get("workload") == "memory-heavy" else profile["types"])
    if resume:
        types = resume["types"]
    overrides = [{"SubnetId": subnet, "InstanceType": instance}
                 for subnet in SUBNET_IDS for instance in types]
    if resume:
        # The saved state can only be attached in its own zone.
        if job.get("state_volume_id"):
            overrides = [o for o in overrides if SUBNET_ZONES.get(o["SubnetId"]) == job["state_zone"]]
            if not overrides:
                return _failed(job, "spot_retry_unavailable", "No subnet in the zone of the saved state")
    elif job.get("attempt_failure", {}).get("kind") == "spot_interruption":
        prior = job.get("attempt_diagnostics", {}).get(str(job["attempts"] - 1), {})
        kind, zone = prior.get("instance_type"), prior.get("availability_zone")
        if not kind or not zone or not all(subnet in SUBNET_ZONES for subnet in SUBNET_IDS):
            return _failed(job, "spot_retry_unavailable",
                           "Cannot identify the interrupted Spot pool. Resubmit when capacity improves "
                           "or use a separately approved execution policy.")
        overrides = [
            o for o in overrides
            if (o["InstanceType"], SUBNET_ZONES[o["SubnetId"]]) != (kind, zone)
        ]
        if not overrides:
            return _failed(job, "spot_retry_unavailable",
                           "No alternate Spot pool in this profile. Resubmit when capacity improves "
                           "or use a separately approved execution policy.")
    token = job["attempt_token"]
    max_jobs, cores = _parallelism(job, profile)
    # Protocol 4 checked cache metadata. It needs an independent verifier.
    protocol = ["4", "5", "6"] if CACHE_VERIFIER_ARN else ["5", "6"]
    # Protocol 7 adds the resumable guest.
    protocol = ["7"] if resume else [*protocol, "7"]
    ami_id = ssm.get_parameter(Name=f"/{PROJECT}/ami/{system}")["Parameter"]["Value"]
    compatible = ec2.describe_images(
        ImageIds=[ami_id], Owners=["self"],
        Filters=[{"Name": "tag:BuildJobProtocol", "Values": protocol}],
    )
    if not compatible["Images"]:
        raise RuntimeError(f"worker AMI for {system} lacks the required build-job protocol; rebuild the AMI")
    config = json.loads(ssm.get_parameter(Name=f"/{PROJECT}/config/provisioner")["Parameter"]["Value"])
    parameter_name = _parameter(job, f"{token}/config")
    run_config = {
        "mode": "build-job", "job_id": job["job_id"], "installable": job["installable"],
        "source_kind": job["source_kind"], "source_ref": job["source_ref"],
        "system": system, "expires_at": deadline, "attempt_token": token,
        "max_jobs": max_jobs, "cores": cores,
        "cache_policy": config["build_job_cache_policy"],
    }
    if "github" in job:
        run_config.update(commit=job["commit"], verification=job["verification"])
    if required_free_gib:
        run_config.update(required_free_gib=required_free_gib, result_gib=job["spot_disk"]["result_gib"])
    if resume:
        run_config.update(cores=min(cores, resume["cpus"]), resume={
            "memory_mib": resume["memory_mib"], "cpus": resume["cpus"], "disk_gib": volume,
        })
        job["state_gib"] = _state_gib(job, volume)
    job.pop("adaptive_disk_max_gib", None)
    image_tags = {tag["Key"]: tag["Value"] for tag in compatible["Images"][0].get("Tags", [])}
    if job.get("build_to_end") is True and required_free_gib and image_tags.get("BuildJobProtocol") in ("6", "7"):
        limit = job["spot_disk"]["max_ebs_gib"]
        required = _spot_cost(profile["ttl_hours"] * 3600, limit, profile)
        if volume < limit and _micros(required) <= job.get("budget_reserved_micros", 0):
            job["adaptive_disk_max_gib"] = limit
    if job.get("adaptive_disk_max_gib"):
        run_config["adaptive_disk_max_gib"] = job["adaptive_disk_max_gib"]
    marker = {
        "state": "provisioning", "attempts": job["attempts"],
        "capacity_retries": job.get("capacity_retries", 0),
        "max_jobs": run_config["max_jobs"], "cores": run_config["cores"],
        "attempt_failure": job.get("attempt_failure"),
    }
    _put_status(job["job_id"], marker)
    ssm.put_parameter(
        Name=parameter_name, Type="SecureString", KeyId=KMS_KEY_ID,
        Value=json.dumps(run_config), Overwrite=True,
    )
    launch_data = _launch_data(
        job, profile | {"volume_gb": volume}, compatible["Images"][0], parameter_name, deadline)
    if resume:
        launch_data["CpuOptions"] = {"NestedVirtualization": "enabled"}
    template = ec2.create_launch_template(
        ClientToken=token,
        LaunchTemplateName=f"{PROJECT}-job-{token}",
        LaunchTemplateData=launch_data,
        TagSpecifications=[{
            "ResourceType": "launch-template",
            "Tags": launch_data["TagSpecifications"][0]["Tags"],
        }],
    )
    launch_template_id = template["LaunchTemplate"]["LaunchTemplateId"]
    job["launch_template_id"] = launch_template_id
    try:
        fleet_id, instance_id = _create_fleet(launch_template_id, overrides, job, profile)
    except SpotCapacityUnavailable as exc:
        job["capacity_unavailable"] = True
        return _failed(job, "spot_capacity", str(exc))
    job.update(instance_id=instance_id, fleet_id=fleet_id, state="building")
    _update_job(
        job, state="building", instance_id=instance_id, fleet_id=fleet_id,
        launch_template_id=launch_template_id, attempts=job["attempts"], active_attempt=token,
        capacity_retries=job.get("capacity_retries", 0), next_retry_at=0, error="null",
        max_jobs=run_config["max_jobs"], cores=run_config["cores"],
    )
    _put_status(job["job_id"], {**marker, "state": "building"})
    return job


def _describe_instance(instance_id):
    if not instance_id:
        return "absent", {}
    try:
        reservations = ec2.describe_instances(InstanceIds=[instance_id]).get("Reservations", [])
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "InvalidInstanceID.NotFound":
            return "absent", {}
        return "unknown", {}
    for reservation in reservations:
        for instance in reservation.get("Instances", []):
            return instance.get("State", {}).get("Name", "absent"), instance
    return "absent", {}


def _instance_state(instance_id):
    return _describe_instance(instance_id)[0]


def _record_worker_exit(job, state, instance):
    reason = instance.get("StateReason", {}).get("Code")
    evidence = {
        "instance_id": job["instance_id"], "state": state,
        "started_at": job["started_at"], "observed_at": _now(),
        "instance_type": instance.get("InstanceType"),
        "availability_zone": instance.get("Placement", {}).get("AvailabilityZone"),
        "launch_time": str(instance["LaunchTime"]) if instance.get("LaunchTime") else None,
        "ec2_state_reason": reason,
    }
    kind, message = "heartbeat_lost", f"worker vanished ({state})"
    if reason in SPOT_STATE_REASONS:
        kind, message = "spot_interruption", reason
    elif not reason and instance.get("SpotInstanceRequestId"):
        request_id = instance["SpotInstanceRequestId"]
        try:
            response = ec2.describe_spot_instance_requests(SpotInstanceRequestIds=[request_id])
        except ClientError as exc:
            evidence["spot_lookup_error"] = exc.response["Error"]["Code"]
        except BotoCoreError as exc:
            evidence["spot_lookup_error"] = type(exc).__name__
        else:
            request = next((r for r in response.get("SpotInstanceRequests", [])
                            if r.get("InstanceId") == job["instance_id"]), {})
            status = request.get("Status", {})
            code = status.get("Code")
            evidence["spot_request_status"] = code
            if status.get("UpdateTime"):
                evidence["spot_status_at"] = str(status["UpdateTime"])
            if code == "instance-terminated-no-capacity":
                kind, message = "spot_interruption", code
    evidence["kind"] = kind
    job.setdefault("attempt_diagnostics", {})[str(job["attempts"])] = {
        key: value for key, value in evidence.items() if value is not None
    }
    return _failed(job, kind, message)


def _get_parameter(job, name):
    result = _ignore_not_found(
        lambda: ssm.get_parameter(Name=_parameter(job, name)), "ParameterNotFound",
    )
    return result["Parameter"] if result else None


def _read_attempt_result(job):
    status = _get_parameter(job, f"{job['attempt_token']}/status")
    if not status:
        return False
    marker = json.loads(status["Value"])
    job.update(
        build_state=marker["state"], result_path=marker.get("result_path", ""),
        error=marker.get("error"),
    )
    if marker["state"] == "completed":
        job["result_cache_verified"] = (
            marker.get("cache_verified") is True and marker.get("cache_verification") == "full-closure"
        )
    else:
        job["result_cache_verified"] = False
    if "metrics" in marker:
        job.setdefault("attempt_metrics", {})[str(job["attempts"])] = marker["metrics"]
    if marker["state"] == "failed" and (marker.get("error") or {}).get("kind") == "infra":
        _reclassify_interrupted_exit(job)
    return True


def _reclassify_interrupted_exit(job, *, final=False):
    """A reclaimed Spot worker reports a generic failure while it shuts down."""
    reported = job["error"]
    diagnostics = job.setdefault("attempt_diagnostics", {})
    attempt = str(job["attempts"])
    earlier = diagnostics.get(attempt, {})
    state, instance = _describe_instance(job["instance_id"])
    _record_worker_exit(job, state, instance)
    # A terminated instance can lack details that the first reading had.
    diagnostics[attempt] = earlier | diagnostics[attempt]
    if job["error"]["kind"] != "spot_interruption":
        job["error"] = reported
        if not final and "ec2_state_reason" not in diagnostics[attempt]:
            # EC2 can report the interruption late. Look again after cleanup.
            job["recheck_worker_exit"] = True


def _observe_worker_activity(job, heartbeat, now):
    try:
        sample = json.loads(heartbeat.get("Value", ""))
    except (ValueError, TypeError):
        return  # Older AMIs emit only a liveness marker.
    if not isinstance(sample, dict):
        return
    phase = sample.get("phase")
    size = sample.get("log_bytes")
    if phase not in ("bootstrap", "source", "nix_build", "verification", "cache_publish"):
        return
    if type(size) is not int or not 0 <= size < 2**63:
        return
    previous = job.get("worker_activity", {})
    changed = previous.get("phase") != phase or size > previous.get("log_bytes", 0)
    last_activity = int(heartbeat["LastModifiedDate"].timestamp()) if changed else previous["last_activity_at"]
    activity = {
        "phase": phase, "log_bytes": size, "last_activity_at": last_activity,
        "progress_unverified": now - last_activity >= QUIET_BUILD_SECONDS,
    }
    disk = sample.get("disk")
    if isinstance(disk, dict):
        free, size = disk.get("free_bytes"), disk.get("size_bytes")
        status = disk.get("status")
        if (type(free) is int and type(size) is int and 0 <= free <= size < 2**50
                and status in ("ready", "growing", "resize_failed", "unsupported")):
            current_disk = {"free_bytes": free, "size_bytes": size, "status": status}
            sampled_at = disk.get("sampled_at")
            heartbeat_at = int(heartbeat["LastModifiedDate"].timestamp())
            if sampled_at is None or (
                type(sampled_at) is int and heartbeat_at - 60 <= sampled_at <= heartbeat_at + 5
                and now - sampled_at <= 90
            ):
                if sampled_at is not None:
                    prior = previous.get("disk", {})
                    current_disk["sampled_at"] = sampled_at
                    elapsed = sampled_at - prior.get("sampled_at", sampled_at)
                    if elapsed == 0 and prior.get("sampled_at") == sampled_at:
                        current_disk["write_bytes_per_second"] = prior.get("write_bytes_per_second", 0)
                    elif (0 < elapsed <= 90 and size == prior.get("size_bytes")
                            and status == prior.get("status") == "ready"):
                        current_disk["write_bytes_per_second"] = max(0, prior["free_bytes"] - free) // elapsed
                required = sample.get("publication_scratch_bytes")
                if phase == "cache_publish" and type(required) is int and 0 < required < 2**50:
                    current_disk["publication_scratch_bytes"] = required
                activity["disk"] = current_disk
    if activity != previous:
        job["worker_activity"] = activity
        _put_status(job["job_id"], {
            "state": "building", "attempts": job["attempts"], "instance_id": job["instance_id"],
            "build_deadline": job["build_deadline"], "worker_activity": activity,
            **({"disk_growth": job["disk_growth"]} if "disk_growth" in job else {}),
        })
    return True


def _volume_tags(job):
    return {
        "ManagedBy": PROJECT, "Project": PROJECT, "SessionId": job["job_id"],
        "BuildAttempt": job["attempt_token"],
    }


def _root_volume_id(instance, *, require_auto_delete=False):
    root = instance.get("RootDeviceName")
    mappings = [entry["Ebs"] for entry in instance.get("BlockDeviceMappings", [])
                if root and entry.get("DeviceName") == root and "Ebs" in entry]
    if len(mappings) == 1 and (not require_auto_delete or mappings[0].get("DeleteOnTermination") is True):
        volume_id = mappings[0].get("VolumeId", "")
        if re.fullmatch(r"vol-[0-9a-f]+", volume_id):
            return volume_id
    return None


def _describe_volume(volume_id):
    response = _ignore_not_found(
        lambda: ec2.describe_volumes(VolumeIds=[volume_id]), "InvalidVolume.NotFound",
    )
    volumes = response["Volumes"] if response else []
    if len(volumes) == 1 and volumes[0]["VolumeId"] == volume_id:
        return volumes[0]
    if volumes or (response and response.get("NextToken")):
        raise CleanupIncomplete("EC2 did not return the exact requested EBS volume")
    return None


def _resize_intent(job):
    if not job.get("adaptive_disk_max_gib"):
        return None
    item = table.get_item(Key={"job_id": job["job_id"]}, ConsistentRead=True).get("Item", {})
    if item.get("execution_id") == job["execution_id"] and item.get("resize_attempt") == job["attempt_token"]:
        intent = json.loads(item["resize_intent"])
        job["attempt_volume_upper_gib"] = max(intent["target_gib"], job.get("attempt_volume_upper_gib", 0))
        return intent
    return None


def _claim_resize(job, intent):
    """Only the live attempt may claim a resize, and only its first claim may submit."""
    try:
        ddb.update_item(
            TableName=JOBS_TABLE, Key={"job_id": {"S": job["job_id"]}},
            UpdateExpression="SET resize_intent = :intent, resize_attempt = :attempt",
            ConditionExpression=(
                "execution_id = :owner AND active_attempt = :attempt AND "
                "(attribute_not_exists(resize_attempt) OR resize_attempt <> :attempt)"
            ),
            ExpressionAttributeValues={
                ":owner": {"S": job["execution_id"]}, ":attempt": {"S": job["attempt_token"]},
                ":intent": {"S": json.dumps(intent)},
            },
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise
        return False
    job["attempt_volume_upper_gib"] = intent["target_gib"]
    return True


def _grow_spot_disk(job, instance, now):
    limit = job.get("adaptive_disk_max_gib", 0)
    if not limit:
        return
    gib = 2**30
    activity = job.get("worker_activity", {})
    disk = activity.get("disk", {})

    def report(state, **details):
        decision = {"state": state, "max_gib": limit, **details}
        if decision != job.get("disk_growth"):
            job["disk_growth"] = decision
            _put_status(job["job_id"], {
                "state": "building", "attempts": job["attempts"], "instance_id": job["instance_id"],
                "build_deadline": job["build_deadline"], "worker_activity": activity,
                "disk_growth": decision,
            })

    intent = _resize_intent(job)
    status = disk.get("status")
    if not intent:
        if status in ("resize_failed", "unsupported"):
            report(status)
            return
        if status != "ready" or activity.get("phase") == "bootstrap":
            return
        required_free = max(
            12 * gib, disk["size_bytes"] // 5,
            disk.get("write_bytes_per_second", 0) * 180 + 2 * gib,
            disk.get("publication_scratch_bytes", 0),
        )
        if disk["free_bytes"] >= required_free:
            return
        if now + 120 >= job["build_deadline"]:
            report("outside_window")
            return
        profile = PROFILES[(job["system"], job["profile"])]
        required = _spot_cost(profile["ttl_hours"] * 3600, limit, profile)
        if _micros(required) > job.get("budget_reserved_micros", 0):
            report("outside_reserved_budget")
            return

    volume_id = _root_volume_id(instance, require_auto_delete=True)
    if not volume_id or (intent and intent["volume_id"] != volume_id):
        report("unverified_volume")
        return
    try:
        volume = _describe_volume(volume_id)
        if volume is None:
            report("unverified_volume")
            return
        tags = {tag["Key"]: tag["Value"] for tag in volume.get("Tags", [])}
        attachments = volume.get("Attachments", [])
        if (not _volume_tags(job).items() <= tags.items() or volume.get("VolumeType") != "gp3"
                or len(attachments) != 1
                or attachments[0].get("InstanceId") != job["instance_id"]
                or attachments[0].get("Device") != instance["RootDeviceName"]
                or attachments[0].get("State") != "attached"):
            report("unverified_volume")
            return
        current = volume["Size"]
        job["attempt_volume_gib"] = max(current, job.get("attempt_volume_gib", 0))
        if current > limit:
            report("outside_approved_disk", volume_gib=current)
            return
        if intent and current >= intent["target_gib"] and status == "ready" and (
            disk["size_bytes"] > intent["previous_fs_bytes"]
        ):
            job["attempt_fs_grown"] = True
            report("applied", volume_gib=current)
            return
        # EC2 reports a volume that was never modified as an error.
        response = _ignore_not_found(
            lambda: ec2.describe_volumes_modifications(VolumeIds=[volume_id]),
            "InvalidVolumeModification.NotFound",
        ) or {}
        change = next((entry for entry in response.get("VolumesModifications", [])
                       if entry["VolumeId"] == volume_id), {})
        modification = change.get("ModificationState")
        if intent:
            details = {"target_gib": intent["target_gib"], "volume_gib": current,
                       "requested_at": intent["requested_at"]}
            if change.get("TargetSize") == intent["target_gib"]:
                details["modification"] = modification
            if status in ("resize_failed", "unsupported"):
                report(status, **details)
            elif details.get("modification") == "failed":
                report("request_failed", **details)
            elif not details.get("modification") and job.get("disk_growth", {}).get("state") == "request_error":
                return
            elif now - intent["requested_at"] >= 180:
                report("resize_unconfirmed", **details)
            else:
                report("requested", **details)
            return
        if modification in ("modifying", "optimizing", "failed"):
            report("existing_modification", modification=modification, volume_gib=current)
            return
    except (ClientError, BotoCoreError) as exc:
        report("readback_error", code=exc.response["Error"]["Code"] if isinstance(exc, ClientError)
               else type(exc).__name__)
        return

    if current >= limit:
        report("ceiling_reached", volume_gib=current)
        return
    # A single bounded increase per attempt avoids submitting again after an
    # ambiguous response. Polls reconcile the same intent until cleanup.
    intent = {"volume_id": volume_id, "target_gib": limit,
              "previous_fs_bytes": disk["size_bytes"], "requested_at": now}
    try:
        if not _claim_resize(job, intent):
            return
    except BotoCoreError:
        # A committed claim may become visible on the next poll. Only a
        # confirmed successful claim is allowed to send the EC2 operation.
        report("intent_unconfirmed", target_gib=limit)
        return
    try:
        ec2_resize.modify_volume(VolumeId=volume_id, Size=limit)
    except ClientError as exc:
        report("request_error", target_gib=limit, code=exc.response["Error"]["Code"])
        return
    except BotoCoreError:
        report("request_unconfirmed", target_gib=limit)
        return
    report("requested", target_gib=limit, requested_at=now)


def _state_token(job):
    """Identify the state volume of one execution, also after a lost Lambda response."""
    return hashlib.sha256(f"{job['execution_id']}:state".encode()).hexdigest()


def _state_volume(job, instance_state, instance):
    """Create the state volume beside the first machine and attach it to each one."""
    if not job.get("resume") or instance_state != "running":
        return
    volume_id = job.get("state_volume_id")
    if not volume_id:
        zone = instance["Placement"]["AvailabilityZone"]
        # The client token makes a repeated Lambda step return the same volume.
        volume_id = ec2.create_volume(
            AvailabilityZone=zone, Size=job["state_gib"], VolumeType="gp3", Iops=RESUME_IOPS,
            Throughput=RESUME_THROUGHPUT, Encrypted=True, ClientToken=_state_token(job),
            TagSpecifications=[{"ResourceType": "volume", "Tags": [
                {"Key": "Name", "Value": f"nix-aws-state-{job['job_id'][:12]}"},
                {"Key": "ManagedBy", "Value": PROJECT},
                {"Key": "Project", "Value": PROJECT},
                # No BuildAttempt tag. The volume outlives each attempt.
                {"Key": "ResumeJob", "Value": job["job_id"]},
                {"Key": "ResumeToken", "Value": _state_token(job)},
                {"Key": "ExpiresAt", "Value": str(job["build_deadline"])},
            ]}],
        )["VolumeId"]
        job.update(state_volume_id=volume_id, state_zone=zone, state_volume_created_at=_now())
        _update_job(job, state_volume_id=volume_id)
    if job.get("state_attached") == job["attempt_token"]:
        return
    try:
        ec2.attach_volume(VolumeId=volume_id, InstanceId=job["instance_id"], Device="/dev/sdf")
    except ClientError as exc:
        # A new volume, or one the previous machine still holds. Try again on the next check.
        if exc.response["Error"]["Code"] not in {"IncorrectState", "VolumeInUse"}:
            raise
        return
    job["state_attached"] = job["attempt_token"]


def _delete_volume(volume_id):
    for _ in range(12):
        try:
            ec2.delete_volume(VolumeId=volume_id)
        except ClientError as exc:
            code = exc.response["Error"]["Code"]
            if code == "VolumeInUse":
                time.sleep(5)
                continue
            if code != "InvalidVolume.NotFound":
                print(f"[orchestrator] could not delete {volume_id}: {code}")
                return False
        except BotoCoreError as exc:
            print(f"[orchestrator] could not delete {volume_id}: {type(exc).__name__}")
            return False
        return True
    return False


def _delete_state_volume(job):
    """Delete the state volume when the job ends. A leftover never fails the build."""
    if not job.get("resume"):
        return
    # A failed status check can lose the ID, so the tag is the authority.
    volumes = {job["state_volume_id"]} if job.get("state_volume_id") else set()
    try:
        found = ec2.describe_volumes(Filters=[
            {"Name": "tag:ManagedBy", "Values": [PROJECT]},
            {"Name": "tag:ResumeToken", "Values": [_state_token(job)]},
        ])["Volumes"]
        volumes.update(volume["VolumeId"] for volume in found)
        if found and not job.get("state_volume_created_at"):
            job["state_volume_created_at"] = int(min(volume["CreateTime"] for volume in found).timestamp())
    except (BotoCoreError, ClientError) as exc:
        print(f"[orchestrator] could not look up the state volume: {exc}"[:600])
    left = [volume_id for volume_id in sorted(volumes) if not _delete_volume(volume_id)]
    job.pop("state_volume_id", None)
    if left:
        # The watchdog removes it after the build window, so charge it until then.
        job.update(state_volume_pending=left, state_volume_until=job["build_deadline"])
    elif volumes:
        job.setdefault("state_volume_until", _now())


def check_status(job):
    if _read_attempt_result(job):
        return job
    if _operator_cancelled(job):
        return job

    now = _now()
    instance_state, instance = _describe_instance(job["instance_id"])
    volume_id = _root_volume_id(instance)
    if volume_id:
        job["attempt_root_volume_id"] = volume_id
    if instance_state in STOPPED_STATES | {"shutting-down"}:
        # The worker may have written its marker and shut down between reads.
        if _read_attempt_result(job):
            return job
        # EC2 instance descriptions can lag right after CreateFleet.
        if instance_state != "absent" or now - job["started_at"] >= STARTUP_GRACE_SECONDS:
            return _record_worker_exit(job, instance_state, instance)
    if now >= job["build_deadline"]:
        return _failed(job, "timeout", "approved build window expired")
    _state_volume(job, instance_state, instance)

    heartbeat = _get_parameter(job, f"{job['attempt_token']}/heartbeat")
    if heartbeat:
        stale = now - heartbeat["LastModifiedDate"].timestamp() >= HEARTBEAT_TIMEOUT_SECONDS
        if stale:
            return _failed(job, "heartbeat_lost", "worker heartbeat expired")
        observed = _observe_worker_activity(job, heartbeat, now)
        if observed and instance_state == "running":
            _grow_spot_disk(job, instance, now)
    elif now - job["started_at"] >= STARTUP_GRACE_SECONDS:
        return _failed(job, "heartbeat_lost", "worker did not send its initial heartbeat")
    job["build_state"] = "building"
    return job


def _failed(job, kind, message):
    job.update(build_state="failed", error={"kind": kind, "message": message})
    return job


def retry_decision(job):
    if job.get("attempt_cleanup_confirmed") and job.pop("recheck_worker_exit", False):
        _reclassify_interrupted_exit(job, final=True)
    failure = job.get("error") or {}
    resume = bool(job.get("resume"))
    eligible = (
        job.get("build_state") == "failed"
        and failure.get("kind") in RETRYABLE_FAILURES
        # The guest keeps its parallelism, so repeating an OOM would fail again.
        and not (resume and failure.get("kind") == "oom")
        and job["attempts"] < (RESUME_MAX_ATTEMPTS if resume else MAX_ATTEMPTS)
    )
    now = _now()
    job["retry_build"] = False
    disk_failure = job.get("build_state") == "failed" and failure.get("kind") in {"disk_space", "resource_mismatch"}
    verify_after_failure = (
        job.get("build_state") == "failed"
        and failure.get("kind") in RETRYABLE_FAILURES | {"cache", "timeout"}
    )
    cached = _probe_retry_result(job) if verify_after_failure or disk_failure else None
    if cached == "hit":
        return job
    if disk_failure:
        intent = _resize_intent(job)
        if intent and not job.get("attempt_fs_grown"):
            heartbeat = _get_parameter(job, f"{job['attempt_token']}/heartbeat")
            try:
                sample = json.loads(heartbeat["Value"]) if heartbeat else {}
                disk = sample["disk"]
                fs_size = disk["size_bytes"]
                if disk["status"] == "ready" and type(fs_size) is int and (
                    intent["previous_fs_bytes"] < fs_size <= intent["target_gib"] * 2**30
                ):
                    job.update(attempt_fs_grown=True, attempt_volume_gib=intent["target_gib"])
            except (TypeError, ValueError, KeyError):
                pass
        job["operator_action"] = {
            "reason": "disk_capacity",
            "next": "review_disk_envelope",
            "result_path": job.get("result_path", ""),
            "verify_cache_before_rebuild": True,
        }
        proposal = _disk_recovery_proposal(job, failure)
        if proposal:
            job["operator_action"]["proposal"] = proposal
        job["retry_skipped"] = "the current disk envelope cannot safely repeat this attempt"
        if (job.get("build_to_end") is True and proposal and proposal["state"] == "approval_required"
                and job["attempts"] < MAX_ATTEMPTS):
            if cached == "miss":
                _authorize_disk_recovery(job, proposal, now)
            else:
                job["retry_skipped"] = "project cache verification is unavailable or has no exact result path"
        return job
    if eligible:
        if cached == "unknown":
            job["retry_skipped"] = "project cache verification is unavailable"
            return job
        metrics = job.get("attempt_metrics", {}).get(str(job["attempts"]), {})
        observed = metrics.get("seconds")
        if type(observed) is not int or observed < 0:
            observed = max(0, now - int(job.get("started_at", now)))
        # A timed-out or interrupted attempt provides a lower bound for a
        # comparable cold retry. Without evidence of reuse, budget for it.
        # A resumable job continues, so only the time to start a machine is certain.
        required = MIN_RETRY_SECONDS if resume else max(MIN_RETRY_SECONDS, observed + STARTUP_GRACE_SECONDS)
        job["retry_required_seconds"] = required
        job["retry_build"] = job["build_deadline"] - now >= required
        job["attempt_failure"] = {"kind": failure["kind"], "message": failure["message"][:200]}
        _update_job(
            job, first_failure=json.dumps(job["attempt_failure"]), attempts=job["attempts"],
            attempt_diagnostics=json.dumps(job.get("attempt_diagnostics", {})),
        )
        if not job["retry_build"]:
            job["retry_skipped"] = f"insufficient time in the approved build window (needs at least {required} seconds)"
    return job


def _probe_retry_result(job):
    expected, realized = job.get("out_path"), job.get("result_path")
    if expected and realized and expected != realized:
        return "unavailable"
    result = expected or realized
    if not CACHE_VERIFIER_ARN or not isinstance(result, str) or not _STORE_PATH.fullmatch(result):
        return "unavailable"
    cached = verify_result_closure(result)
    if cached is True:
        job.update(build_state="completed", result_path=result, result_cache_verified=True)
        job.pop("operator_action", None)
        job.pop("retry_skipped", None)
        job.pop("error", None)
        return "hit"
    return "miss" if cached is False else "unknown"


def _authorize_disk_recovery(job, proposal, now):
    observed = max(0, now - int(job.get("started_at", now)))
    required = max(MIN_RETRY_SECONDS, observed + STARTUP_GRACE_SECONDS)
    remaining = job["build_deadline"] - now
    if remaining < required:
        job["retry_skipped"] = "insufficient time for a measured disk retry in the approved window"
        return
    profile = PROFILES[(job["system"], job["profile"])]
    cost = _attempt_cost(job, profile, now) + _spot_cost(remaining, proposal["ebs_gib"], profile)
    if _micros(cost) > job.get("budget_reserved_micros", 0):
        job["retry_skipped"] = "the larger disk is outside the reserved budget for this window"
        return
    job.update(retry_spot_disk=proposal["spot_disk"], retry_volume_gib=proposal["ebs_gib"],
               retry_required_seconds=required, retry_build=True,
               attempt_failure={"kind": "disk_space", "message": job["error"]["message"][:200]})
    job.pop("operator_action", None)
    job.pop("retry_skipped", None)


def capacity_retry_decision(job):
    """Schedule a fresh EC2 request after the previous request was cleaned up."""
    if _operator_cancelled(job):
        return job
    retries = job.get("capacity_retries", 0)
    if retries >= len(CAPACITY_RETRY_DELAYS):
        job["retry_skipped"] = "Spot capacity retries exhausted"
        return job
    # Derive a stable jitter from the old request token for Lambda replays.
    delay = CAPACITY_RETRY_DELAYS[retries] + int(job["attempt_token"][:4], 16) % 16
    now = _now()
    if job["build_deadline"] - now < delay + MIN_RETRY_SECONDS:
        job["retry_skipped"] = "insufficient time in the approved build window for another Spot request"
        return job
    job.update(state="waiting_for_capacity", capacity_wait_seconds=delay)
    _update_job(
        job, state=job["state"], capacity_retries=retries, next_retry_at=now + delay,
        error=json.dumps(job["error"]),
    )
    _put_status(job["job_id"], {
        "state": job["state"], "attempts": job["attempts"], "capacity_retries": retries,
        "max_capacity_retries": len(CAPACITY_RETRY_DELAYS), "next_retry_at": now + delay,
        "error": job["error"],
    })
    return job


def _public_error(error):
    """Turn an error caught by Step Functions into the job error format."""
    if isinstance(error, dict) and "Error" in error:
        kind = "cache_unknown" if error["Error"] == "CacheProbeUnavailable" else "infra"
        return {"kind": kind, "message": str(error.get("Cause", error["Error"]))[:700]}
    return error


def _record_result(job, now, *, status_required=True):
    """Write the final status and the terminal job row."""
    completed, cache_verified = job["state"] == "completed", job["cache_verified"]
    error = _public_error(job.get("error"))
    attempts = job.get("attempts", 0)
    fields = {
        "state": job["state"], "result_path": job.get("result_path", ""),
        "cost_usd": job["cost_usd"], "ended_at": now, "attempts": attempts,
        "capacity_retries": job.get("capacity_retries", 0), "next_retry_at": 0,
        "error": json.dumps(error),
        "attempt_metrics": json.dumps(job.get("attempt_metrics", {})),
        "attempt_diagnostics": json.dumps(job.get("attempt_diagnostics", {})),
        "cache_verified": cache_verified,
        "budget_settlement_pending": bool(job.get("budget_settlement_pending")),
    }
    if "cleanup_error" in job:
        job["cleanup_error"] = str(job["cleanup_error"])[:350]
        fields["cleanup_pending"] = job["cleanup_error"]
    if job.get("attempt_billing"):
        fields["attempt_billing"] = json.dumps(job["attempt_billing"])
    marker = {
        "state": job["state"], "result_path": job.get("result_path", ""),
        "error": error, "attempts": attempts, "exit_code": 0 if completed else 1,
        "capacity_retries": job.get("capacity_retries", 0), "cache_verified": cache_verified,
        "budget_settlement_pending": job["budget_settlement_pending"],
    }
    for field in ("attempt_failure", "retry_skipped", "retry_required_seconds", "cleanup_error", "worker_activity",
                  "operator_action", "disk_growth", "state_volume_pending"):
        if field in job:
            marker[field] = job[field]
    for field in ("attempt_metrics", "attempt_diagnostics", "attempt_billing"):
        if job.get(field):
            marker[field] = job[field]
    # Status goes first. A settled terminal row lets an identical job reuse this name.
    try:
        _put_status(job["job_id"], marker)
    except ClientError as exc:
        if status_required:
            raise
        print(f"[orchestrator] final status was not written: {exc}"[:600])
    remove = ("cleanup_pending",) if job.get("attempt_cleanup_confirmed") else ()
    _update_job(job, remove=remove, **fields)
    return marker


def finalize(job):
    if not job.get("reserved"):
        job["state"] = "failed"
        return job
    now = _now()
    _delete_state_volume(job)
    # Cleanup fixed the cost. Settle it before the slow closure check.
    _settle_budget(job, now)
    cache_verified = bool(job.get("build_state") == "completed" and job.get("result_path")
                          and (not job.get("out_path") or job["result_path"] == job["out_path"]))
    if cache_verified:
        cache_verified = (verify_result_closure(job["result_path"]) if CACHE_VERIFIER_ARN
                          else job.get("result_cache_verified") is True)
        if cache_verified is None:
            raise CacheProbeUnavailable("Project cache could not establish whether the result exists")
    job["cache_verified"] = cache_verified
    job["state"] = "completed" if cache_verified and not job.get("cleanup_error") else "failed"
    if job.get("build_state") == "completed" and not cache_verified:
        job["error"] = {"kind": "cache", "message": "result is not verified in the project cache"}
    marker = _record_result(job, now)
    if (marker["error"] or {}).get("kind") == "cancelled" and not job.get("cleanup_error"):
        _ignore_not_found(lambda: ssm.delete_parameter(Name=_parameter(job, _cancel_name(job))),
                          "ParameterNotFound")
    if NOTIFY_TOPIC_ARN:
        try:
            sns.publish(
                TopicArn=NOTIFY_TOPIC_ARN,
                Subject=f"nix build {job['state']}: {job['job_id'][:12]}",
                Message=json.dumps(marker),
            )
        except ClientError as exc:
            print(f"[orchestrator] notification failed: {exc}")
    return job


def record_failure(job):
    """Close a job whose Reserve or Finalize step kept failing. Safe to repeat."""
    row = table.get_item(Key={"job_id": job["job_id"]}, ConsistentRead=True).get("Item", {})
    owned = row.get("execution_id") == job["execution_id"]
    caught = job.pop("control_error", None)
    if owned and row.get("state") == "completed":
        # Finalize recorded the result before its response was lost.
        job.update(state="completed", cache_verified=row.get("cache_verified") is True,
                   result_path=row.get("result_path", ""))
        return job
    job.update(state="failed", cache_verified=False,
               error=_public_error(job.get("error") or caught)
               or {"kind": "infra", "message": "the orchestrator could not finish this job"})
    if not owned:
        return job  # This execution holds no reservation.
    _delete_state_volume(job)
    job.update(budget_month=row.get("budget_month"),
               budget_reserved_micros=_stored_number(row, "budget_reserved_micros"))
    now = _now()
    if row.get("state") != "failed":
        # Record the pending settlement first, so another failure leaves it visible.
        profile = PROFILES[(job["system"], job["profile"])]
        settled = _budget_already_settled(job)
        job["cost_usd"] = (job["budget_settled_cost_micros"] / 1_000_000 if settled
                           else round(_attempt_cost(job, profile, now), 4))
        job["budget_settlement_pending"] = not settled
        _record_result(job, now, status_required=False)
    _settle_budget(job, now)
    return job


def _attempt_resources(job):
    """Find resources if Provision failed after EC2 accepted a request."""
    token = job["attempt_token"]
    filters = [
        {"Name": "tag:ManagedBy", "Values": [PROJECT]},
        {"Name": "tag:BuildAttempt", "Values": [token]},
    ]
    if job.get("launch_template_id"):
        templates = [job["launch_template_id"]]
    else:
        templates = [
            template["LaunchTemplateId"]
            for template in ec2.describe_launch_templates(Filters=filters)["LaunchTemplates"]
        ]
    if job.get("fleet_id"):
        fleets = [job["fleet_id"]]
    else:
        fleets = [
            fleet["FleetId"]
            for page in ec2.get_paginator("describe_fleets").paginate()
            for fleet in page["Fleets"]
            if {"BuildAttempt": token, "ManagedBy": PROJECT}.items()
            <= {tag["Key"]: tag["Value"] for tag in fleet.get("Tags", [])}.items()
        ]
    if job.get("instance_id"):
        instances = [job["instance_id"]]
    else:
        instances = [
            instance["InstanceId"]
            for reservation in ec2.describe_instances(Filters=filters)["Reservations"]
            for instance in reservation["Instances"]
        ]
    return templates, fleets, instances


def _close_resize_claims(job):
    if not job.get("adaptive_disk_max_gib"):
        return
    try:
        ddb.update_item(
            TableName=JOBS_TABLE, Key={"job_id": {"S": job["job_id"]}},
            UpdateExpression="REMOVE active_attempt",
            ConditionExpression="execution_id = :owner AND active_attempt = :attempt",
            ExpressionAttributeValues={
                ":owner": {"S": job["execution_id"]}, ":attempt": {"S": job["attempt_token"]},
            },
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise


def _attempt_volumes_remaining(job, root_ids):
    response = ec2.describe_volumes(
        Filters=[{"Name": f"tag:{key}", "Values": [value]} for key, value in _volume_tags(job).items()],
    )
    volumes = response["Volumes"]
    for volume_id in sorted(root_ids):
        # A known root must be absent by ID even if its tags changed.
        exact = _describe_volume(volume_id)
        if exact:
            volumes = [*volumes, exact]
    if volumes:
        job["attempt_volume_gib"] = max(job.get("attempt_volume_gib", 0), *(v["Size"] for v in volumes))
    return bool(volumes or response.get("NextToken"))


def cleanup(job):
    if not job.get("attempt_token"):
        return job
    templates, fleets, instances = _attempt_resources(job)
    # Terminate first. A failed fleet/template deletion must not defer that request.
    for instance in instances:
        _ignore_not_found(
            lambda instance=instance: ec2.terminate_instances(InstanceIds=[instance]),
            "InvalidInstanceID.NotFound",
        )
    _close_resize_claims(job)
    for fleet in fleets:
        _delete_fleet(fleet)
    for template in templates:
        _ignore_not_found(
            lambda template=template: ec2.delete_launch_template(LaunchTemplateId=template),
            "InvalidLaunchTemplateId.NotFound",
        )
    intent = _resize_intent(job)
    root_ids = {volume_id for volume_id in (
        job.get("attempt_root_volume_id"), intent["volume_id"] if intent else None,
    ) if volume_id}
    for _ in range(10):
        if (all(_instance_state(instance) in STOPPED_STATES for instance in instances)
                and not _attempt_volumes_remaining(job, root_ids)):
            break
        time.sleep(5)
    else:
        raise CleanupIncomplete("EC2 instance termination and EBS volume deletion could not be confirmed")
    for field in ("config", "heartbeat", "status"):
        name = _parameter(job, f"{job['attempt_token']}/{field}")
        _ignore_not_found(
            lambda name=name: ssm.delete_parameter(Name=name), "ParameterNotFound",
        )
    billing = job.setdefault("attempt_billing", {})
    profile = PROFILES[(job["system"], job["profile"])]
    if not billing and job.get("worker_seconds"):
        billing["legacy"] = {
            "seconds": int(job["worker_seconds"]),
            "volume_gib": job.get("volume_gib", profile["volume_gb"]),
        }
    if (instances or root_ids or job.get("attempt_volume_gib")) and job.get("started_at"):
        billing.setdefault(job["attempt_token"], {
            "seconds": max(0, _now() - int(job["started_at"])),
            "volume_gib": _attempt_billing_volume(job, profile),
        })
    if billing:
        job["worker_seconds"] = sum(attempt["seconds"] for attempt in billing.values())
    job["attempt_cleanup_confirmed"] = True
    job.pop("cleanup_error", None)
    return job


ACTIONS = {
    "check_cache": check_cache,
    "reserve": reserve,
    "prepare_attempt": prepare_attempt,
    "provision": provision,
    "check_status": check_status,
    "retry_decision": retry_decision,
    "capacity_retry_decision": capacity_retry_decision,
    "finalize": finalize,
    "record_failure": record_failure,
    "cleanup": cleanup,
}


def handler(event, context):
    action = event["action"]
    job = event["job"]
    if "execution_id" in event:
        job["execution_id"] = event["execution_id"]
    return ACTIONS[action](job)
