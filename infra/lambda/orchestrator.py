"""Step Functions build orchestrator.

Owns the build lifecycle so the submitting agent can disconnect: check the
cache, reserve an idempotent job record, provision an ephemeral spot worker,
poll for completion, retry transient infrastructure failures, and clean up.
The worker runs the existing AMI build-job mode and publishes to the cache
under its own instance role, so no agent credentials are needed during a build.
"""

import base64
import json
import os
import shlex
import time
import urllib.error
import urllib.request
import uuid

import boto3
from botocore.exceptions import BotoCoreError, ClientError

PROJECT = os.environ["PROJECT_NAME"]
REGION = os.environ["AWS_REGION"]
CACHE_URL = os.environ["CACHE_URL"].rstrip("/")
JOBS_TABLE = os.environ["JOBS_TABLE"]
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
MIN_RETRY_SECONDS = STARTUP_GRACE_SECONDS + 60
RETRYABLE_FAILURES = {"oom", "heartbeat_lost", "spot_interruption"}
SPOT_STATE_REASONS = {"Server.SpotInstanceTermination", "Server.SpotInstanceShutdown"}
STOPPED_STATES = {"terminated", "absent"}


class CleanupIncomplete(RuntimeError):
    """AWS has yet to confirm that the attempt's resources were released."""


class SpotCapacityUnavailable(RuntimeError):
    """EC2 confirmed that the current Spot request could not be fulfilled."""


# Instance pools and TTL per (system, profile), mirroring the CLI profiles.
PROFILES = {
    ("x86_64-linux", "standard"): {
        "types": ["c7i.4xlarge", "m7i.4xlarge", "c6i.4xlarge", "m6i.4xlarge"],
        "volume_gb": 150, "iops": 3000, "throughput": 125, "ttl_hours": 4,
        "max_jobs": 2, "cores": 4, "spot_hourly_cap": 0.35,
    },
    ("x86_64-linux", "large"): {
        "types": ["c7i.8xlarge", "m7i.8xlarge", "c6i.8xlarge", "m6i.8xlarge"],
        "volume_gb": 350, "iops": 6000, "throughput": 250, "ttl_hours": 10,
        "max_jobs": 4, "cores": 4, "spot_hourly_cap": 0.70,
    },
    ("aarch64-linux", "standard"): {
        "types": ["c7g.4xlarge", "m7g.4xlarge", "c6g.4xlarge", "m6g.4xlarge"],
        "volume_gb": 150, "iops": 3000, "throughput": 125, "ttl_hours": 4,
        "max_jobs": 2, "cores": 4, "spot_hourly_cap": 0.35,
    },
    ("aarch64-linux", "large"): {
        "types": ["c7g.8xlarge", "m7g.8xlarge", "c6g.8xlarge", "m6g.8xlarge"],
        "volume_gb": 350, "iops": 6000, "throughput": 250, "ttl_hours": 10,
        "max_jobs": 4, "cores": 4, "spot_hourly_cap": 0.70,
    },
}

# Keep these workload-specific pools in sync with the CLI's Spot estimates.
MEMORY_HEAVY_INSTANCE_TYPES = {
    "x86_64-linux": ("m7i.8xlarge", "m6i.8xlarge", "r6i.4xlarge", "r7i.4xlarge"),
    "aarch64-linux": ("m7g.8xlarge", "m6g.8xlarge"),
}

ec2 = boto3.client("ec2", region_name=REGION)
ssm = boto3.client("ssm", region_name=REGION)
sns = boto3.client("sns", region_name=REGION)
dynamodb = boto3.resource("dynamodb", region_name=REGION)
table = dynamodb.Table(JOBS_TABLE)
# A dedicated low-level client. The resource meta.client still carries the
# DynamoDB document-transformation handler, which would re-type the explicit
# {"N": ...} attribute values below into maps and break the expressions.
ddb = boto3.client("dynamodb", region_name=REGION)


def _store_hash(path):
    return path.removeprefix("/nix/store/").split("-", 1)[0]


def _now():
    return int(time.time())


def _ignore_not_found(fn, *codes):
    try:
        return fn()
    except ClientError as exc:
        if exc.response["Error"]["Code"] not in codes:
            raise


def check_cache(job):
    """A result already served by the cache needs no builder."""
    out_path = job["out_path"]
    url = f"{CACHE_URL}/{_store_hash(out_path)}.narinfo"
    cached = False
    try:
        with urllib.request.urlopen(url, timeout=10) as response:
            cached = response.status == 200
    except (urllib.error.HTTPError, urllib.error.URLError):
        cached = False
    job["cached"] = cached
    if cached:
        job["result_path"] = out_path
        job["state"] = "completed"
    return job


def _month_start():
    now = time.gmtime()
    return int(time.mktime((now.tm_year, now.tm_mon, 1, 0, 0, 0, 0, 0, 0)))


def _monthly_cost():
    total = 0.0
    paginator = ddb.get_paginator("scan")
    for page in paginator.paginate(
        TableName=JOBS_TABLE,
        FilterExpression="created_at >= :start",
        ExpressionAttributeValues={":start": {"N": str(_month_start())}},
    ):
        for item in page.get("Items", []):
            cost_cell = item.get("cost_usd", {})
            if "N" in cost_cell:
                total += float(cost_cell["N"])
            elif "S" in cost_cell:
                try:
                    total += float(cost_cell["S"])
                except ValueError:
                    pass
    return total


def reserve(job):
    """Deduplicate active jobs and admit one profile time window."""
    existing = table.get_item(Key={"job_id": job["job_id"]}, ConsistentRead=True).get("Item", {})
    if existing.get("execution_id") == job["execution_id"]:
        # A Lambda response may be lost after the conditional write succeeded.
        job.update(reserved=True, deduplicated=False, attempts=0,
                   build_deadline=int(existing["build_deadline"]))
        return job
    profile = PROFILES[(job["system"], job["profile"])]
    # Allow for EBS and IPv4 in the estimate. The EC2 bid cap applies to Spot only.
    projected = profile["ttl_hours"] * (profile["spot_hourly_cap"] + 0.10)
    if _monthly_cost() + projected > MONTHLY_BUDGET_USD:
        job.update(reserved=False, deduplicated=False, state="failed")
        job["error"] = {"kind": "infra", "message": "monthly budget ceiling reached"}
        return job
    now = _now()
    deadline = now + profile["ttl_hours"] * 3600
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
        "build_deadline": {"N": str(deadline)},
        "created_at": {"N": str(now)},
        "expires_at": {"N": str(now + 93 * 86400)},
    }
    try:
        ddb.put_item(
            TableName=JOBS_TABLE,
            Item=item,
            ConditionExpression=(
                "attribute_not_exists(job_id) OR "
                "(#s IN (:completed, :failed) AND attribute_not_exists(cleanup_pending))"
            ),
            ExpressionAttributeNames={"#s": "state"},
            ExpressionAttributeValues={
                ":completed": {"S": "completed"}, ":failed": {"S": "failed"},
            },
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise
        existing = table.get_item(Key={"job_id": job["job_id"]}, ConsistentRead=True).get("Item", {})
        if existing.get("execution_id") != job["execution_id"]:
            job.update(reserved=False, deduplicated=True, state=existing.get("state", "building"))
            job["result_path"] = existing.get("result_path", "")
            return job
        deadline = int(existing["build_deadline"])
    job.update(reserved=True, deduplicated=False, attempts=0, build_deadline=deadline)
    return job


def _launch_data(job, profile, ami_id, parameter_name, deadline):
    job_id = job["job_id"]
    user_data = "\n".join([
        "#!/usr/bin/env bash",
        "set -euo pipefail",
        f"if (( $(date +%s) >= {deadline} )); then shutdown -h now; exit 0; fi",
        f"echo {shlex.quote(REGION)} > /etc/nix-aws-runner/aws-region",
        f"echo {shlex.quote(parameter_name)} > /etc/nix-aws-runner/run-parameter",
        "mkdir -p /etc/systemd/system/nix-aws-runner.service.d",
        (
            r"printf '[Service]\nRestart=no\nOOMPolicy=continue\n' > "
            "/etc/systemd/system/nix-aws-runner.service.d/build-job.conf"
        ),
        "systemctl daemon-reload",
        (
            "systemd-run --unit=nix-aws-build-deadline --timer-property=AccuracySec=1s "
            f"--on-calendar=@{deadline} /usr/sbin/shutdown -h now"
        ),
        "systemctl enable --now nix-aws-runner.service",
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
        "ImageId": ami_id,
        "IamInstanceProfile": {"Name": INSTANCE_PROFILE},
        "SecurityGroupIds": [SECURITY_GROUP_ID],
        "UserData": base64.b64encode(user_data.encode()).decode(),
        "MetadataOptions": {
            "HttpTokens": "required", "HttpEndpoint": "enabled", "HttpPutResponseHopLimit": 1,
        },
        "InstanceInitiatedShutdownBehavior": "terminate",
        "BlockDeviceMappings": [{
            "DeviceName": "/dev/sda1",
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


def _update_job(job, **fields):
    names, values, updates = {}, {}, []
    for key, value in fields.items():
        names[f"#{key}"] = key
        values[f":{key}"] = (
            {"N": str(value)} if isinstance(value, (int, float)) else {"S": str(value)}
        )
        updates.append(f"#{key} = :{key}")
    names["#owner"] = "execution_id"
    values[":owner"] = {"S": job["execution_id"]}
    ddb.update_item(
        TableName=JOBS_TABLE, Key={"job_id": {"S": job["job_id"]}},
        UpdateExpression="SET " + ", ".join(updates),
        ConditionExpression="#owner = :owner",
        ExpressionAttributeNames=names, ExpressionAttributeValues=values,
    )


def _parameter(job, name):
    return f"/{PROJECT}/jobs/{job['job_id']}/{name}"


def prepare_attempt(job):
    capacity_retry = job.get("state") == "waiting_for_capacity"
    if job["attempts"] and job["build_deadline"] - _now() < MIN_RETRY_SECONDS:
        job["skip_provision"] = True
        job["retry_skipped"] = "insufficient time in the approved build window after cleanup"
        return job
    job["skip_provision"] = False
    if capacity_retry:
        job["capacity_retries"] = job.get("capacity_retries", 0) + 1
    else:
        job["attempts"] += 1
    job["attempt_token"] = uuid.uuid4().hex
    job["started_at"] = _now()
    job["state"] = "provisioning"
    for field in (
        "instance_id", "fleet_id", "launch_template_id", "error", "build_state",
        "capacity_unavailable", "capacity_wait_seconds",
    ):
        job.pop(field, None)
    return job


def _parallelism(job, profile):
    reduced = job["attempts"] > 1 and job.get("attempt_failure", {}).get("kind") != "spot_interruption"
    if job.get("workload") == "memory-heavy":
        if job["profile"] != "large":
            raise ValueError("memory-heavy requires the large profile")
        return (1, 4) if reduced else (1, 8)
    if not reduced:
        return profile["max_jobs"], profile["cores"]
    return max(1, profile["max_jobs"] // 2), max(1, profile["cores"] // 2)


def provision(job):
    profile = PROFILES[(job["system"], job["profile"])]
    deadline = job["build_deadline"]
    if _now() >= deadline:
        raise RuntimeError("approved build window expired before provisioning")
    system = job["system"]
    types = (MEMORY_HEAVY_INSTANCE_TYPES[system]
             if job.get("workload") == "memory-heavy" else profile["types"])
    overrides = [{"SubnetId": subnet, "InstanceType": instance}
                 for subnet in SUBNET_IDS for instance in types]
    if job.get("attempt_failure", {}).get("kind") == "spot_interruption":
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
    protocol = ["3"] if "github" in job else ["2", "3"]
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
    launch_data = _launch_data(job, profile, ami_id, parameter_name, deadline)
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
        launch_template_id=launch_template_id, attempts=job["attempts"],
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
    if "metrics" in marker:
        job.setdefault("attempt_metrics", {})[str(job["attempts"])] = marker["metrics"]
    return True


def check_status(job):
    if _read_attempt_result(job):
        return job

    now = _now()
    instance_state, instance = _describe_instance(job["instance_id"])
    if instance_state in STOPPED_STATES | {"shutting-down"}:
        # The worker may have written its marker and shut down between reads.
        if _read_attempt_result(job):
            return job
        # EC2 instance descriptions can lag right after CreateFleet.
        if instance_state != "absent" or now - job["started_at"] >= STARTUP_GRACE_SECONDS:
            return _record_worker_exit(job, instance_state, instance)
    if now >= job["build_deadline"]:
        return _failed(job, "timeout", "approved build window expired")

    heartbeat = _get_parameter(job, f"{job['attempt_token']}/heartbeat")
    if heartbeat:
        stale = now - heartbeat["LastModifiedDate"].timestamp() >= HEARTBEAT_TIMEOUT_SECONDS
        if stale:
            return _failed(job, "heartbeat_lost", "worker heartbeat expired")
    elif now - job["started_at"] >= STARTUP_GRACE_SECONDS:
        return _failed(job, "heartbeat_lost", "worker did not send its initial heartbeat")
    job["build_state"] = "building"
    return job


def _failed(job, kind, message):
    job.update(build_state="failed", error={"kind": kind, "message": message})
    return job


def retry_decision(job):
    failure = job.get("error") or {}
    eligible = (
        job.get("build_state") == "failed"
        and failure.get("kind") in RETRYABLE_FAILURES
        and job["attempts"] < MAX_ATTEMPTS
    )
    job["retry_build"] = eligible and job["build_deadline"] - _now() >= MIN_RETRY_SECONDS
    if eligible:
        job["attempt_failure"] = {"kind": failure["kind"], "message": failure["message"][:200]}
        _update_job(
            job, first_failure=json.dumps(job["attempt_failure"]), attempts=job["attempts"],
            attempt_diagnostics=json.dumps(job.get("attempt_diagnostics", {})),
        )
        if not job["retry_build"]:
            job["retry_skipped"] = "insufficient time in the approved build window"
    return job


def capacity_retry_decision(job):
    """Schedule a fresh EC2 request after the previous request was cleaned up."""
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


def finalize(job):
    if not job.get("reserved"):
        job["state"] = "failed"
        return job
    completed = job.get("build_state") == "completed" and not job.get("cleanup_error")
    job["state"] = "completed" if completed else "failed"
    now = _now()
    profile = PROFILES[(job["system"], job["profile"])]
    # Approximation at the bid cap plus storage/IPv4, summed across attempts.
    elapsed = job.get("worker_seconds", 0)
    cost = round(elapsed / 3600 * (profile["spot_hourly_cap"] + 0.10), 4)
    job["cost_usd"] = cost
    error = job.get("error")
    if isinstance(error, dict) and "Error" in error:
        error = {"kind": "infra", "message": str(error.get("Cause", error["Error"]))[:700]}
    fields = {
        "state": job["state"], "result_path": job.get("result_path", ""),
        "cost_usd": cost, "ended_at": now, "attempts": job["attempts"],
        "capacity_retries": job.get("capacity_retries", 0), "next_retry_at": 0,
        "error": json.dumps(error),
        "attempt_metrics": json.dumps(job.get("attempt_metrics", {})),
        "attempt_diagnostics": json.dumps(job.get("attempt_diagnostics", {})),
    }
    if "cleanup_error" in job:
        job["cleanup_error"] = str(job["cleanup_error"])[:350]
        fields["cleanup_pending"] = job["cleanup_error"]
    marker = {
        "state": job["state"], "result_path": job.get("result_path", ""),
        "error": error, "attempts": job["attempts"], "exit_code": 0 if completed else 1,
        "capacity_retries": job.get("capacity_retries", 0),
    }
    for field in ("attempt_failure", "retry_skipped", "cleanup_error"):
        if field in job:
            marker[field] = job[field]
    for field in ("attempt_metrics", "attempt_diagnostics"):
        if job.get(field):
            marker[field] = job[field]
    _put_status(job["job_id"], marker)
    _update_job(job, **fields)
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
    for fleet in fleets:
        _delete_fleet(fleet)
    for template in templates:
        _ignore_not_found(
            lambda template=template: ec2.delete_launch_template(LaunchTemplateId=template),
            "InvalidLaunchTemplateId.NotFound",
        )
    for _ in range(10):
        if all(_instance_state(instance) in STOPPED_STATES for instance in instances):
            break
        time.sleep(5)
    else:
        raise CleanupIncomplete("EC2 termination could not be confirmed")
    for field in ("config", "heartbeat", "status"):
        name = _parameter(job, f"{job['attempt_token']}/{field}")
        _ignore_not_found(
            lambda name=name: ssm.delete_parameter(Name=name), "ParameterNotFound",
        )
    if instances:
        job["worker_seconds"] = job.get("worker_seconds", 0) + max(0, _now() - job["started_at"])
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
    "cleanup": cleanup,
}


def handler(event, context):
    action = event["action"]
    job = event["job"]
    if action == "reserve":
        job["execution_id"] = event["execution_id"]
    return ACTIONS[action](job)
