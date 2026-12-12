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
import time
import urllib.error
import urllib.request
import uuid

import boto3
from botocore.exceptions import ClientError

PROJECT = os.environ["PROJECT_NAME"]
REGION = os.environ["AWS_REGION"]
CACHE_URL = os.environ["CACHE_URL"].rstrip("/")
JOBS_TABLE = os.environ["JOBS_TABLE"]
KMS_KEY_ID = os.environ["KMS_KEY_ID"]
INSTANCE_PROFILE = os.environ["INSTANCE_PROFILE"]
SECURITY_GROUP_ID = os.environ["SECURITY_GROUP_ID"]
SUBNET_IDS = json.loads(os.environ["SUBNET_IDS"])
NOTIFY_TOPIC_ARN = os.environ.get("NOTIFY_TOPIC_ARN", "")
MONTHLY_BUDGET_USD = float(os.environ.get("MONTHLY_BUDGET_USD", "25"))
MAX_ATTEMPTS = int(os.environ.get("MAX_ATTEMPTS", "3"))

# Instance pools and TTL per (system, profile), mirroring the CLI profiles.
PROFILES = {
    ("x86_64-linux", "standard"): {
        "types": ["c7i.4xlarge", "m7i.4xlarge", "c6i.4xlarge", "m6i.4xlarge"],
        "volume_gb": 150, "iops": 3000, "throughput": 125, "ttl_hours": 4,
    },
    ("x86_64-linux", "large"): {
        "types": ["c7i.8xlarge", "m7i.8xlarge", "c6i.8xlarge", "m6i.8xlarge"],
        "volume_gb": 350, "iops": 6000, "throughput": 250, "ttl_hours": 10,
    },
    ("aarch64-linux", "standard"): {
        "types": ["c7g.4xlarge", "m7g.4xlarge", "c6g.4xlarge", "m6g.4xlarge"],
        "volume_gb": 150, "iops": 3000, "throughput": 125, "ttl_hours": 4,
    },
    ("aarch64-linux", "large"): {
        "types": ["c7g.8xlarge", "m7g.8xlarge", "c6g.8xlarge", "m6g.8xlarge"],
        "volume_gb": 350, "iops": 6000, "throughput": 250, "ttl_hours": 10,
    },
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

TERMINAL_STATES = ("completed", "failed")


def _store_hash(path):
    return path.removeprefix("/nix/store/").split("-", 1)[0]


def _now():
    return int(time.time())


def _suppress_clienterror(fn):
    try:
        fn()
    except ClientError:
        pass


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
    """Idempotent reservation. An active job deduplicates; a terminal one resumes.

    A provisioning record with no instance is an orphan from an execution that
    died before provisioning, so it is recovered rather than deduplicated.
    """
    profile = PROFILES[(job["system"], job["profile"])]
    projected = profile["ttl_hours"] * 0.35
    if _monthly_cost() + projected > MONTHLY_BUDGET_USD:
        job["reserved"] = False
        job["state"] = "failed"
        job["error"] = {"kind": "infra", "message": "monthly budget ceiling reached"}
        return job
    item = {
        "job_id": {"S": job["job_id"]},
        "state": {"S": "provisioning"},
        "installable": {"S": job["installable"]},
        "system": {"S": job["system"]},
        "profile": {"S": job["profile"]},
        "out_path": {"S": job["out_path"]},
        "attempts": {"N": "0"},
        "created_at": {"N": str(_now())},
        "expires_at": {"N": str(_now() + 93 * 86400)},
    }
    try:
        ddb.put_item(
            TableName=JOBS_TABLE,
            Item=item,
            ConditionExpression=(
                "attribute_not_exists(job_id) OR #s IN (:completed, :failed) "
                "OR (#s = :provisioning AND attribute_not_exists(instance_id))"
            ),
            ExpressionAttributeNames={"#s": "state"},
            ExpressionAttributeValues={
                ":completed": {"S": "completed"}, ":failed": {"S": "failed"},
                ":provisioning": {"S": "provisioning"},
            },
        )
        job["reserved"] = True
        job["deduplicated"] = False
        job["attempts"] = 0
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise
        existing = table.get_item(Key={"job_id": job["job_id"]}).get("Item", {})
        job["reserved"] = False
        job["deduplicated"] = True
        job["state"] = existing.get("state", "building")
        job["result_path"] = existing.get("result_path", "")
    return job


def _launch_data(job, profile, ami_id, parameter_name, deadline):
    job_id = job["job_id"]
    user_data = "\n".join([
        "#!/usr/bin/env bash",
        "set -euo pipefail",
        f"echo {REGION} > /etc/nix-aws-runner/aws-region",
        f"echo {parameter_name} > /etc/nix-aws-runner/run-parameter",
        "systemctl enable --now nix-aws-runner.service",
    ])
    tags = [
        {"Key": "Name", "Value": f"nix-aws-job-{job_id[:12]}"},
        {"Key": "ManagedBy", "Value": PROJECT},
        {"Key": "Project", "Value": PROJECT},
        {"Key": "SessionId", "Value": job_id},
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


def _create_fleet(launch_template_id, overrides, job_id):
    """One instant spot fleet, excluding capacity-starved pools between tries."""
    remaining = list(overrides)
    last_errors = []
    while remaining:
        fleet = ec2.create_fleet(
            Type="instant",
            SpotOptions={
                "AllocationStrategy": "price-capacity-optimized",
                "InstanceInterruptionBehavior": "terminate",
            },
            TargetCapacitySpecification={"TotalTargetCapacity": 1, "DefaultTargetCapacityType": "spot"},
            LaunchTemplateConfigs=[{
                "LaunchTemplateSpecification": {
                    "LaunchTemplateId": launch_template_id, "Version": "$Latest",
                },
                "Overrides": remaining,
            }],
            TagSpecifications=[{
                "ResourceType": "fleet",
                "Tags": [
                    {"Key": "ManagedBy", "Value": PROJECT},
                    {"Key": "Project", "Value": PROJECT},
                    {"Key": "SessionId", "Value": job_id},
                ],
            }],
        )
        instances = [i for g in fleet.get("Instances", []) for i in g.get("InstanceIds", [])]
        fleet_id = fleet.get("FleetId", "")
        if instances:
            return fleet_id, instances[0]
        errors = fleet.get("Errors", [])
        last_errors = errors
        print(f"[orchestrator] create-fleet fleet_id={fleet_id} instances=0 errors={json.dumps(errors)[:1200]}", flush=True)
        rejected = {
            e.get("LaunchTemplateAndOverrides", {}).get("Overrides", {}).get("InstanceType")
            for e in errors
        }
        if fleet_id:
            ec2.delete_fleets(FleetIds=[fleet_id], TerminateInstances=True)
        remaining = [o for o in remaining if o["InstanceType"] not in rejected]
        if not remaining or not errors:
            break
    raise RuntimeError(f"no spot capacity for profile; last fleet errors: {json.dumps(last_errors)[:800]}")


def _put_status(job_id, marker):
    ssm.put_parameter(
        Name=f"/{PROJECT}/jobs/{job_id}/status", Type="String",
        Value=json.dumps(marker), Overwrite=True,
    )


def _update_job(job, **fields):
    names, values, updates = {}, {}, []
    for key, value in fields.items():
        names[f"#{key}"] = key
        values[f":{key}"] = (
            {"N": str(value)} if isinstance(value, (int, float)) else {"S": str(value)}
        )
        updates.append(f"#{key} = :{key}")
    ddb.update_item(
        TableName=JOBS_TABLE, Key={"job_id": {"S": job["job_id"]}},
        UpdateExpression="SET " + ", ".join(updates),
        ExpressionAttributeNames=names, ExpressionAttributeValues=values,
    )


def provision(job):
    profile = PROFILES[(job["system"], job["profile"])]
    attempts = int(job.get("attempts", 0)) + 1
    job["attempts"] = attempts
    deadline = _now() + profile["ttl_hours"] * 3600
    job["build_deadline"] = deadline
    system = job["system"]
    job_id = job["job_id"]
    ami_id = ssm.get_parameter(Name=f"/{PROJECT}/ami/{system}")["Parameter"]["Value"]
    parameter_name = f"/{PROJECT}/jobs/{job_id}/config"
    # This expires_at is the worker-facing build deadline carried in the SSM
    # run configuration. The DynamoDB expires_at attribute is the 93-day TTL
    # set in reserve() and must stay independent of individual build attempts.
    run_config = {
        "mode": "build-job", "job_id": job_id, "installable": job["installable"],
        "source_kind": job["source_kind"], "source_ref": job["source_ref"],
        "system": system, "expires_at": deadline,
    }
    ssm.put_parameter(
        Name=parameter_name, Type="SecureString", KeyId=KMS_KEY_ID,
        Value=json.dumps(run_config), Overwrite=True,
    )
    launch_data = _launch_data(job, profile, ami_id, parameter_name, deadline)
    template = ec2.create_launch_template(
        LaunchTemplateName=f"{PROJECT}-job-{job_id[:12]}-{attempts}-{uuid.uuid4().hex[:6]}",
        LaunchTemplateData=launch_data,
        TagSpecifications=[{
            "ResourceType": "launch-template",
            "Tags": launch_data["TagSpecifications"][0]["Tags"],
        }],
    )
    launch_template_id = template["LaunchTemplate"]["LaunchTemplateId"]
    job["launch_template_id"] = launch_template_id
    overrides = [{"SubnetId": s, "InstanceType": t} for s in SUBNET_IDS for t in profile["types"]]
    fleet_id, instance_id = _create_fleet(launch_template_id, overrides, job_id)
    job["instance_id"] = instance_id
    job["fleet_id"] = fleet_id
    job["parameter_name"] = parameter_name
    job["state"] = "building"
    job["started_at"] = _now()
    _update_job(
        job, state="building", instance_id=instance_id, fleet_id=fleet_id,
        launch_template_id=launch_template_id, attempts=attempts, build_deadline=deadline,
    )
    _put_status(job_id, {
        "state": "building", "job_id": job_id, "instance_id": instance_id, "started_at": _now(),
    })
    return job


def _instance_state(instance_id):
    if not instance_id:
        return "absent"
    try:
        reservations = ec2.describe_instances(InstanceIds=[instance_id]).get("Reservations", [])
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "InvalidInstanceID.NotFound":
            return "absent"
        return "unknown"
    for reservation in reservations:
        for instance in reservation.get("Instances", []):
            return instance.get("State", {}).get("Name", "absent")
    return "absent"


def check_status(job):
    job_id = job["job_id"]
    try:
        raw = ssm.get_parameter(Name=f"/{PROJECT}/jobs/{job_id}/status")["Parameter"]["Value"]
        marker = json.loads(raw)
    except (ClientError, KeyError, json.JSONDecodeError):
        marker = {"state": "building"}
    build_state = marker.get("state", "building")
    job["result_path"] = marker.get("result_path", "") or job.get("result_path", "")
    job["error"] = marker.get("error")
    instance_state = _instance_state(job.get("instance_id", ""))
    job["instance_state"] = instance_state
    if build_state not in TERMINAL_STATES and instance_state in ("terminated", "shutting-down", "absent"):
        build_state = "interrupted"
        job["error"] = {"kind": "infra", "message": "worker instance terminated (spot interruption)"}
    elif build_state == "building" and _now() > int(job.get("build_deadline", 0)):
        build_state = "timeout"
        job["error"] = {"kind": "infra", "message": "build exceeded the profile TTL"}
    job["build_state"] = build_state
    return job


def finalize(job):
    completed = job.get("build_state") == "completed"
    job["state"] = "completed" if completed else "failed"
    started = int(job.get("started_at", _now()))
    duration_hours = max(0.0, (_now() - started) / 3600)
    cost = round(duration_hours * 0.30, 4)
    job["cost_usd"] = cost
    _update_job(
        job, state=job["state"], result_path=job.get("result_path", ""),
        cost_usd=cost, ended_at=_now(),
    )
    _put_status(job["job_id"], {
        "state": job["state"],
        "result_path": job.get("result_path", ""),
        "error": job.get("error"),
        "exit_code": 0 if completed else 1,
    })
    if NOTIFY_TOPIC_ARN:
        sns.publish(
            TopicArn=NOTIFY_TOPIC_ARN,
            Subject=f"nix build {job['state']}: {job['installable']}",
            Message=json.dumps({
                k: job.get(k)
                for k in ("job_id", "state", "result_path", "error", "cost_usd", "attempts")
            }),
        )
    return job


def cleanup(job):
    instance_id = job.get("instance_id", "")
    fleet_id = job.get("fleet_id", "")
    launch_template_id = job.get("launch_template_id", "")
    job_id = job["job_id"]
    if instance_id:
        _suppress_clienterror(lambda: ec2.terminate_instances(InstanceIds=[instance_id]))
    if fleet_id:
        _suppress_clienterror(lambda: ec2.delete_fleets(FleetIds=[fleet_id], TerminateInstances=False))
    if launch_template_id:
        _suppress_clienterror(lambda: ec2.delete_launch_template(LaunchTemplateId=launch_template_id))
    _suppress_clienterror(lambda: ssm.delete_parameter(Name=f"/{PROJECT}/jobs/{job_id}/config"))
    job["cleaned"] = True
    return job


ACTIONS = {
    "check_cache": check_cache,
    "reserve": reserve,
    "provision": provision,
    "check_status": check_status,
    "finalize": finalize,
    "cleanup": cleanup,
}


def handler(event, context):
    action = event["action"]
    job = event["job"]
    return ACTIONS[action](job)
