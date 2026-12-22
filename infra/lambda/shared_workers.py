"""Central queue for the opt-in shared-worker fixture."""

import base64
import binascii
import hashlib
import json
import os
import re
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from hmac import compare_digest


class Rejected(ValueError):
    """Invalid request or state transition."""


class Unauthorized(Rejected):
    """Presented credentials do not authenticate the worker."""


class QueueConflict(RuntimeError):
    """Concurrent write prevented the operation."""


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", value):
        raise Rejected("Invalid identifier")
    return value


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


class DynamoQueue:
    def __init__(self, client, table):
        self.client = client
        self.table = table

    def get(self, key):
        response = self.client.get_item(
            TableName=self.table, Key={"id": {"S": key}}, ConsistentRead=True,
        )
        item = response.get("Item")
        if item is None:
            return 0, {}
        return int(item["version"]["N"]), json.loads(item["record"]["S"])

    def candidates(self, scope, now):
        """Yield up to 64 queued jobs. Later pages are read only when earlier jobs do not fit."""
        start = {}
        for _ in range(_CANDIDATE_PAGES):
            response = self.client.query(
                TableName=self.table, IndexName="pending", Limit=16,
                KeyConditionExpression="queue_scope = :scope AND queue_order > :now",
                ExpressionAttributeValues={":scope": {"S": scope}, ":now": {"S": f"{now:012d}~"}},
                **start,
            )
            yield from (item["id"]["S"] for item in response["Items"])
            if "LastEvaluatedKey" not in response:
                return
            start = {"ExclusiveStartKey": response["LastEvaluatedKey"]}

    def write(self, *changes):
        requests = []
        for key, version, record in changes:
            item = {"id": {"S": key}, "version": {"N": str(version + 1)},
                    "record": {"S": json.dumps(record)}}
            if record.get("state") == "queued":
                item["queue_scope"] = {"S": record["scope"]}
                item["queue_order"] = {"S": f"{record['deadline']:012d}#{key}"}
            put = {"TableName": self.table, "Item": item}
            if version:
                put["ConditionExpression"] = "#version = :previous"
                put["ExpressionAttributeNames"] = {"#version": "version"}
                put["ExpressionAttributeValues"] = {":previous": {"N": str(version)}}
            else:
                put["ConditionExpression"] = "attribute_not_exists(#id)"
                put["ExpressionAttributeNames"] = {"#id": "id"}
            requests.append({"Put": put})
        try:
            self.client.transact_write_items(TransactItems=requests)
        except self.client.exceptions.TransactionCanceledException as exc:
            codes = {entry.get("Code") for entry in exc.response.get("CancellationReasons", [])}
            if codes - {"None"} and codes <= {"None", "ConditionalCheckFailed", "TransactionConflict"}:
                raise QueueConflict from exc
            raise


_NAR_ID = r"[0123456789abcdfghijklmnpqrsvwxyz]{32}"
_STORE_PATH = rf"/nix/store/{_NAR_ID}-[A-Za-z0-9+._?=-]{{1,211}}"
_CLOSURE_PROTOCOL = "offline-closure-v1"
_GIT_PROTOCOL = "public-git-v1"
_CLOSURE_PROTOCOLS = (_CLOSURE_PROTOCOL, _GIT_PROTOCOL)
_CLOSURE_RESULT_LIMIT = 128 * 1024**2
_GIT_RESULT_LIMIT = 2 * 1024**3
_MAX_GIT_RESULT_LIMIT = 8 * 1024**3
_CLOSURE_PART_BYTES = 256 * 1024**2
_RESOURCE_FIELDS = ("guest_cpus", "guest_memory_mib", "guest_disk_bytes", "result_disk_bytes")
_GIT_TTL_LIMIT = 24 * 3600
_DELIVERY_RESERVE = 1800
_STAGED_PUBLICATION_SECONDS = 3600
_MIN_PUBLICATION_WINDOW = 960  # Deployed closure Lambda timeout (900 s) plus coordination.
_OBSERVATION_WINDOW = 300
_PROGRESS_WINDOW = 900
_MAX_CONSOLE_BYTES = 64 * 1024**2
_CANDIDATE_PAGES = 4
_ATTEMPT_REASONS = frozenset({
    "build_deadline", "progress_unverified", "cancelled", "lease_lost",
    "startup_failed", "build_failed", "export_failed", "host_pressure",
    "shutdown_unconfirmed", "worker_failed", "transfer_failed", "delivery_retry", "result_too_large",
    "guest_memory_unverified",
})


def closure_plan(job):
    plan = job["worker_plan"]
    attribute = plan["attribute"]
    hosts = plan["trusted_hosts"]
    fields = {"protocol", "commit", "attribute", "store_path", "expression_sha256", "trusted_hosts"}
    git = plan["protocol"] == _GIT_PROTOCOL
    fields |= {"repository", "source_nar_hash", "drv_path", "system"} if git else {"input_sha256", "input_bytes"}
    if (set(plan) != fields
            or plan["protocol"] not in _CLOSURE_PROTOCOLS or job["system"] != "x86_64-linux"
            or not re.fullmatch(r"[a-f0-9]{40}", plan["commit"])
            or job.get("commit") != plan["commit"] or job.get("target") != f".#{attribute}"
            or len(attribute) > 160 or not re.fullmatch(r"[A-Za-z0-9_+-]+(?:\.[A-Za-z0-9_+-]+)*", attribute)
            or not re.fullmatch(_STORE_PATH, plan["store_path"])
            or not re.fullmatch(r"[a-f0-9]{64}", plan["expression_sha256"])
            or not isinstance(hosts, list) or not 1 <= len(hosts) <= 16
            or len({identifier(host) for host in hosts}) != len(hosts)):
        raise Rejected("Invalid approved worker closure plan")
    if git:
        repository = plan["repository"]
        if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}", repository)
                or job.get("source_ref") != f"https://github.com/{repository}.git"
                or plan["system"] != job["system"]
                or not re.fullmatch(_STORE_PATH, plan["drv_path"]) or not plan["drv_path"].endswith(".drv")
                or not re.fullmatch(r"sha256-[A-Za-z0-9+/]{43}=", plan["source_nar_hash"])):
            raise Rejected("Invalid public Git worker closure plan")
        raw = (json.dumps({key: value for key, value in plan.items() if key not in {
            "trusted_hosts", "expression_sha256",
        }}, sort_keys=True) + "\n").encode()
        if hashlib.sha256(raw).hexdigest() != plan["expression_sha256"]:
            raise Rejected("Public Git plan digest does not match the approval")
    elif (not re.fullmatch(r"[a-f0-9]{64}", plan["input_sha256"])
          or type(plan["input_bytes"]) is not int or not 1 <= plan["input_bytes"] <= 512 * 1024**2):
        raise Rejected("Invalid approved offline inputs")
    return plan


class S3Staging:
    def __init__(self, client, bucket, clock=time.time):
        self.client = client
        self.bucket = bucket
        self.clock = clock

    def grant(self, candidate, store_hash, expires_at):
        if not isinstance(store_hash, str) or not re.fullmatch(_NAR_ID, store_hash):
            raise Rejected("Invalid store hash")
        response = self.client.get_object(
            Bucket=self.bucket, Key=f"manifests/{candidate['job']}.json",
        )
        with response["Body"] as body:
            data = body.read(65537)
        if len(data) > 65536 or hashlib.sha256(data).hexdigest() != candidate["staging_manifest_sha256"]:
            raise Rejected("Staging manifest does not match the job")
        manifest = json.loads(data)
        if any(manifest.get(field) != candidate[field] for field in ("job", "project", "system")):
            raise Rejected("Staging manifest belongs to a different job")
        paths = manifest["paths"]
        by_hash = {}
        for path, meta in paths.items():
            match = re.fullmatch(rf"/nix/store/({_NAR_ID})-[A-Za-z0-9+._?=-]{{1,211}}", path)
            size = meta["narSize"]
            nar_hash = meta["narHash"]
            if (not match or match[1] in by_hash or type(size) is not int or size < 1
                    or not re.fullmatch(r"sha256-[a-zA-Z0-9+/]{43}=", nar_hash)):
                raise Rejected("Invalid staging NAR metadata")
            by_hash[match[1]] = (size, nar_hash.removeprefix("sha256-"))
        if (len(by_hash) > 64 or sum(size for size, _ in by_hash.values()) > 64 * 1024**2
                or store_hash not in by_hash):
            raise Rejected("Staging NAR is outside the authorized fixture")
        size, checksum = by_hash[store_hash]
        key = f"attempts/{candidate['job']}/{candidate['attempt']}/{candidate['result_ref']}/{store_hash}.nar"
        return self._put_grant(key, size, checksum, candidate["result_ref"], expires_at)

    def _expires_in(self, expires_at):
        expires_in = min(45, int(expires_at - self.clock()) - 1)
        if expires_in < 1:
            raise Rejected("Lease expired while preparing artifact transfer")
        return expires_in

    def _put_grant(self, key, size, checksum, result_ref, expires_at):
        expires_in = self._expires_in(expires_at)
        url = self.client.generate_presigned_url(
            "put_object",
            Params={"Bucket": self.bucket, "Key": key, "ContentLength": size,
                    "ChecksumSHA256": checksum, "IfNoneMatch": "*"},
            ExpiresIn=expires_in,
            HttpMethod="PUT",
        )
        return {"url": url, "result_ref": result_ref, "headers": {
            "Content-Length": str(size), "x-amz-checksum-sha256": checksum, "If-None-Match": "*",
        }}

    def closure_inputs(self, plan, expires_at):
        result = {}
        for field, key in (
            ("inputs", f"closure-inputs/{plan['input_sha256']}.export"),
            ("plan", f"closure-inputs/{plan['expression_sha256']}.json"),
        ):
            expires_in = self._expires_in(expires_at)
            result[field] = self.client.generate_presigned_url(
                "get_object", Params={"Bucket": self.bucket, "Key": key},
                ExpiresIn=expires_in, HttpMethod="GET",
            )
        return result

    @staticmethod
    def _closure_checksum(size, sha256, limit):
        if (type(size) is not int or not 1 <= size <= limit
                or not isinstance(sha256, str) or not re.fullmatch(r"[a-f0-9]{64}", sha256)):
            raise Rejected("Invalid worker closure size or digest")
        return base64.b64encode(bytes.fromhex(sha256)).decode()

    def closure_grant(self, job, attempt, lease, size, sha256, expires_at, *, limit=_CLOSURE_RESULT_LIMIT):
        checksum = self._closure_checksum(size, sha256, limit)
        return self._put_grant(f"attempts/{job}/{attempt}/{lease}/closure.export", size, checksum, lease, expires_at)

    def closure_part_grant(self, job, attempt, lease, receipt, index, expires_at, *, limit):
        parts = self._closure_parts(job, attempt, lease, receipt, limit)
        if type(index) is not int or not 0 <= index < len(parts):
            raise Rejected("Invalid closure part index")
        key, size, checksum = parts[index]
        return self._put_grant(key, size, checksum, lease, expires_at)

    def _closure_parts(self, job, attempt, lease, receipt, limit):
        size = receipt["size"]
        self._closure_checksum(size, receipt["sha256"], limit)
        digests = receipt["parts"]
        if not isinstance(digests, list) or len(digests) != (size + _CLOSURE_PART_BYTES - 1) // _CLOSURE_PART_BYTES:
            raise Rejected("Invalid closure part count")
        parts = []
        for index, digest in enumerate(digests):
            length = min(_CLOSURE_PART_BYTES, size - index * _CLOSURE_PART_BYTES)
            checksum = self._closure_checksum(length, digest, _CLOSURE_PART_BYTES)
            parts.append((f"attempts/{job}/{attempt}/{lease}/closure.parts/{index:04d}-{digest}", length, checksum))
        return parts

    def confirm_closure(self, job, attempt, lease, size, sha256, *, limit=_CLOSURE_RESULT_LIMIT, parts=None):
        if parts is None:
            checksum = self._closure_checksum(size, sha256, limit)
            self._confirm_object((f"attempts/{job}/{attempt}/{lease}/closure.export", size, checksum))
            return
        objects = self._closure_parts(job, attempt, lease, {"size": size, "sha256": sha256, "parts": parts}, limit)
        with ThreadPoolExecutor(max_workers=8) as pool:
            for _ in pool.map(self._confirm_object, objects):
                pass

    def _confirm_object(self, target):
        key, size, checksum = target
        try:
            meta = self.client.head_object(
                Bucket=self.bucket, Key=key, ChecksumMode="ENABLED",
            )
        except self.client.exceptions.ClientError as error:
            if error.response["Error"]["Code"] not in ("NoSuchKey", "NotFound", "404"):
                raise
            raise Rejected("The approved closure object does not exist") from None
        if meta.get("ContentLength") != size or meta.get("ChecksumSHA256") != checksum:
            raise Rejected("Uploaded closure disagrees with the accepted size or digest")


class Coordinator:
    def __init__(self, store, clock=time.time):
        self.store = store
        self.clock = clock

    def enqueue(self, key, job, start):
        project = identifier(job["project"])
        system = job["system"]
        ttl = job["ttl_seconds"]
        manifest_digest = job.get("staging_manifest_sha256")
        worker_plan = job.get("worker_plan")
        is_closure = job.get("execution_policy") == "shared-closure"
        if is_closure:
            closure_plan(job)
            if manifest_digest is not None:
                raise Rejected("Closure jobs cannot supply a fixture manifest")
        if manifest_digest is not None and (not isinstance(manifest_digest, str)
                                            or not re.fullmatch(r"[a-f0-9]{64}", manifest_digest)):
            raise Rejected("Invalid staging manifest digest")
        if not is_closure and worker_plan is not None and (
            not isinstance(worker_plan, dict)
            or set(worker_plan) != {"commit", "attribute", "expression_sha256", "store_path"}
            or any(not isinstance(value, str) for value in worker_plan.values())
            or not re.fullmatch(r"[a-f0-9]{40}", worker_plan["commit"])
            or not re.fullmatch(r"[a-f0-9]{64}", worker_plan["expression_sha256"])
            or not re.fullmatch(rf"/nix/store/{_NAR_ID}-[A-Za-z0-9+._?=-]{{1,211}}", worker_plan["store_path"])
            or len(worker_plan["attribute"]) > 160
            or not re.fullmatch(r"[A-Za-z0-9_+-]+(?:\.[A-Za-z0-9_+-]+)*", worker_plan["attribute"])
            or not manifest_digest
        ):
            raise Rejected("Invalid pinned worker plan")
        target = job.get("target")
        git = is_closure and worker_plan["protocol"] == _GIT_PROTOCOL
        max_attempts = job.get("max_attempts", 2)
        review_seconds = job.get("review_seconds")
        resources = job.get("resources")
        ttl_limit = _GIT_TTL_LIMIT if git else 1800 if is_closure else 900
        if (system not in ("x86_64-linux", "aarch64-linux") or (not is_closure and target != ".#fixture")
                or type(ttl) is not int or not 1 <= ttl <= ttl_limit or type(max_attempts) is not int
                or max_attempts not in ((1, 2) if git else (2,))):
            raise Rejected("Shared execution accepts bounded fixture or closure jobs")
        if review_seconds is not None and (
            not git or type(review_seconds) is not int
            or not 300 <= review_seconds < ttl - _DELIVERY_RESERVE
        ):
            raise Rejected("Adaptive review requires a bounded public Git window and delivery reserve")
        if resources is not None and (
            not git or review_seconds is None or not isinstance(resources, dict)
            or set(resources) != set(_RESOURCE_FIELDS)
            or any(type(value) is not int or value < 1 for value in resources.values())
            or not 4096 <= resources["result_disk_bytes"] <= _MAX_GIT_RESULT_LIMIT
            or resources["result_disk_bytes"] % 512 or resources["guest_disk_bytes"] % 512
        ):
            raise Rejected("Invalid hybrid job resource envelope")
        deadline = int(datetime.fromisoformat(start).timestamp()) + ttl
        scope = f"{project}/{system}"
        version, row = self.store.get(key)
        if not version:
            self.store.write((key, version, {
                "scope": scope, "target": target, "deadline": deadline,
                "state": "queued", "attempt": 0, "max_attempts": max_attempts,
                "staging_manifest_sha256": manifest_digest,
            } | ({"worker_plan": worker_plan} if worker_plan is not None else {})
              | ({"review_seconds": review_seconds} if review_seconds is not None else {})
              | ({"resources": resources} if resources is not None else {})))
        elif (row["scope"], row["deadline"], row.get("staging_manifest_sha256"), row.get("worker_plan"),
              row.get("max_attempts", 2), row.get("review_seconds"), row.get("resources")) != (
                  scope, deadline, manifest_digest, worker_plan, max_attempts, review_seconds, resources):
            raise Rejected("Execution already has different inputs")
        return self.status(key)

    def status(self, key):
        _, row = self.store.get(key)
        state = row["state"]
        if self.clock() >= row["deadline"]:
            state = {"queued": "expired", "assigned": "cleanup_pending"}.get(state, state)
        status = {"state": state, "attempt": row["attempt"], "result_ref": row.get("result_ref")}
        if state == "published":
            status["store_path"] = row["published_store_path"]
        if row.get("review_seconds") or row.get("outcome"):
            status["detail"] = {
                name: row[name] for name in (
                    "worker_host", "deadline", "last_heartbeat_at", "last_progress_at",
                    "progress", "log_bytes", "last_log_at", "review_at", "review_decision", "drain_reason",
                    "outcome", "resources", "capacity",
                ) if name in row
            }
            status["detail"]["cleanup"] = "pending" if row["state"] == "assigned" else "released"
            if state == "failed" and row.get("outcome", {}).get("reason") == "host_pressure":
                status["detail"]["operator_action"] = {
                    "reason": "host_pressure",
                    "next": "verify_host_reserve_or_choose_another_worker",
                    "verify_cache_before_rebuild": True,
                }
        return status

    def request_cancel(self, key):
        version, row = self.store.get(key)
        if row.get("state") == "queued":
            row["state"] = "cancelled"
        elif row.get("state") == "assigned" and not row.get("cancel_requested"):
            row["cancel_requested"] = True
        else:
            return self.status(key)
        self.store.write((key, version, row))
        return self.status(key)

    def publication_candidate(self, key, *, operator_resume=False):
        _, row = self.store.get(key)
        if row.get("state") != "staged":
            raise Rejected("Execution has no eligible staged result")
        project, system = row["scope"].split("/")
        candidate = {
            "state": "staged", "job": key.removeprefix("job#"), "project": project,
            "system": system, "target": row["target"], "attempt": row["attempt"],
            "result_ref": row["result_ref"],
        } | ({"staging_manifest_sha256": row["staging_manifest_sha256"]}
             if row.get("staging_manifest_sha256") else {})
        if row.get("result_sha256"):
            candidate.update({field: row[field] for field in ("worker_plan", "worker_host", "result_sha256", "result_bytes")})
        if "result_parts" in row:
            candidate["result_parts"] = row["result_parts"]
        if row.get("review_seconds"):
            publication_deadline = row.get("publication_deadline", row["deadline"])
            candidate["publication_window_open"] = (
                operator_resume or self.clock() + _MIN_PUBLICATION_WINDOW <= publication_deadline
            )
        if row.get("resources"):
            candidate["result_disk_bytes"] = row["resources"]["result_disk_bytes"]
        return candidate

    def mark_published(self, key, receipt):
        version, row = self.store.get(key)
        path = receipt.get("store_path")
        if (row.get("state") not in ("staged", "published")
                or not (row.get("staging_manifest_sha256") or row.get("result_sha256"))
                or receipt.get("job") != key.removeprefix("job#")
                or type(receipt.get("attempt")) is not int or receipt["attempt"] != row["attempt"]
                or receipt.get("result_ref") != row["result_ref"]
                or not isinstance(path, str)
                or not re.fullmatch(_STORE_PATH, path)
                or (row.get("result_sha256") and (path != row["worker_plan"]["store_path"]
                    or receipt.get("result_sha256") != row["result_sha256"]))):
            raise Rejected("Publication receipt does not match the accepted attempt")
        if row["state"] == "published":
            if row["published_store_path"] != path:
                raise Rejected("Publication receipt disagrees with the verified output")
        else:
            row.update(state="published", published_store_path=path)
            self.store.write((key, version, row))
        return {"state": "published", "attempt": row["attempt"], "store_path": path}

    def invite(self, host, project, system):
        if system not in ("x86_64-linux", "aarch64-linux"):
            raise Rejected("Unsupported system")
        key = f"host#{identifier(host)}"
        version, worker = self.store.get(key)
        now = int(self.clock())
        if version and worker.get("invitation_deadline", now + 1) > now:
            raise Rejected("Host is already registered or has an active invitation")
        token = secrets.token_hex(32)
        self.store.write((key, version, {
            "scope": f"{identifier(project)}/{system}", "invitation": digest(token),
            "invitation_deadline": now + 600, "mode": "observe",
        }))
        return {"invitation": token}

    def enroll(self, host, invitation):
        key = f"host#{identifier(host)}"
        version, worker = self.store.get(key)
        if (not compare_digest(worker.get("invitation", ""), digest(identifier(invitation)))
                or self.clock() >= worker["invitation_deadline"]):
            raise Unauthorized("Invitation invalid or expired")
        token = secrets.token_hex(32)
        self.store.write((key, version, {
            "scope": worker["scope"], "mode": "observe", "credential": digest(token),
        }))
        return {"token": token}

    def set_mode(self, host, mode, project=None):
        key = f"host#{identifier(host)}"
        version, worker = self.store.get(key)
        if (not worker.get("credential") or worker["mode"] == "revoked"
                or mode not in ("enabled", "draining", "revoked")
                or (mode == "enabled" and worker["scope"].split("/")[0] != project)):
            raise Rejected("Worker mode change rejected")
        worker["mode"] = "disabled" if mode == "draining" and not worker.get("job") else mode
        if worker["mode"] != "draining":
            worker.pop("retry_job", None)
        self.store.write((key, version, worker))
        return {"mode": worker["mode"]}

    def _worker(self, host, token):
        key = f"host#{identifier(host)}"
        version, worker = self.store.get(key)
        if not compare_digest(worker.get("credential", ""), digest(identifier(token))):
            raise Unauthorized("Worker authentication failed")
        return key, version, worker

    def _assignment(self, key, row):
        return {"state": "assigned", "lease": row["lease"], "job": key.removeprefix("job#"),
                "target": row["target"], "valid_for_seconds": max(0, int(row["expires"] - self.clock()))} | (
                    {"worker_plan": row["worker_plan"]} if "worker_plan" in row else {}
                ) | ({"adaptive": True} if row.get("review_seconds") else {}) | (
                    {"resources": row["resources"]} if row.get("resources") else {}
                ) | ({"delivery_only": True} if row.get("delivery_retry_host") else {})

    def claim(self, host, token, session, ready, protocol=None, job=None, adaptive=False, capacity=None):
        host_key, host_version, worker = self._worker(host, token)
        identifier(session)
        if type(ready) is not bool or type(adaptive) is not bool:
            raise Rejected("Readiness must be boolean")
        if capacity is not None and (
            not isinstance(capacity, dict) or set(capacity) != set(_RESOURCE_FIELDS)
            or any(type(value) is not int or value < 1 for value in capacity.values())
        ):
            raise Rejected("Invalid worker capacity")
        if protocol not in (None, *_CLOSURE_PROTOCOLS) or (job is not None and not re.fullmatch(r"[a-f0-9]{64}", job)):
            raise Rejected("Invalid requested job or worker protocol")
        now = int(self.clock())
        if key := worker.get("job"):
            _, row = self.store.get(key)
            if row.get("lease") != worker["lease"]:
                raise QueueConflict("Worker changed while reading its active assignment")
            if (row.get("worker_plan", {}).get("protocol") == protocol
                    and (job is None or key == f"job#{job}") and row["session"] == session and row["expires"] > now and ready
                    and worker["mode"] in ("enabled", "draining")):
                return self._assignment(key, row)
            return {"state": "cleanup_required", "lease": worker["lease"],
                    "recoverable": row["expires"] <= now and worker["mode"] != "revoked",
                    "job": key.removeprefix("job#")}
        retry_job = worker.get("retry_job")
        retry_only = (worker["mode"] == "draining" and retry_job is not None
                      and (retry_job == f"job#{job}" if job is not None
                           else adaptive and protocol in _CLOSURE_PROTOCOLS))
        if (worker["mode"] != "enabled" and not retry_only) or not ready:
            return {"state": "idle"}
        candidates = [f"job#{job}"] if job is not None else [retry_job] if retry_only else self.store.candidates(worker["scope"], now)
        for key in candidates:
            version, row = self.store.get(key)
            plan = row.get("worker_plan", {})
            if (row.get("state") != "queued" or row["scope"] != worker["scope"]
                    or row["deadline"] <= now or plan.get("protocol") != protocol
                    or (protocol in _CLOSURE_PROTOCOLS and host not in plan["trusted_hosts"])):
                continue
            if row.get("review_seconds"):
                stop_at = row["deadline"] - _DELIVERY_RESERVE
                retry_host = row.get("delivery_retry_host")
                if not adaptive or (retry_host and retry_host != host) or (
                    now + 60 >= (row["deadline"] if retry_host else stop_at)
                ):
                    continue
                if (resources := row.get("resources")) and (
                    capacity is None or any(resources[resource] > capacity[resource] for resource in _RESOURCE_FIELDS)
                ):
                    if job is not None:
                        if capacity is not None and plan["trusted_hosts"] == [host]:
                            row.update(state="failed", worker_host=host, capacity=capacity,
                                       outcome={"reason": "resource_mismatch"})
                            self.store.write((key, version, row))
                        return {"state": "resource_mismatch"}
                    continue
                row["review_at"] = min(stop_at, now + row["review_seconds"])
                for field in ("progress", "last_progress_at", "log_bytes", "last_log_at", "outcome", "review_decision",
                              "drain_reason", "drain_until"):
                    row.pop(field, None)
            row.update(state="assigned", session=session, lease=secrets.token_hex(24),
                       expires=min(row["deadline"], now + 60), attempt=row["attempt"] + 1,
                       worker_host=host, assigned_at=now)
            worker.pop("retry_job", None)
            worker.update(job=key, lease=row["lease"])
            self.store.write((host_key, host_version, worker), (key, version, row))
            return self._assignment(key, row)
        if retry_only:
            worker.pop("retry_job", None)
            worker["mode"] = "disabled"
            self.store.write((host_key, host_version, worker))
        return {"state": "idle"}

    def _active(self, worker, lease):
        if not worker.get("job") or worker["lease"] != lease:
            raise Rejected("Lease does not belong to worker")
        key = worker["job"]
        version, row = self.store.get(key)
        if row.get("lease") != lease or row["state"] != "assigned":
            raise QueueConflict("Worker changed while reading its active assignment")
        return key, version, row

    def renew(self, host, token, lease, session, observation=None):
        host_key, host_version, worker = self._worker(host, token)
        key, version, row = self._active(worker, lease)
        now = int(self.clock())
        adaptive = bool(row.get("review_seconds"))
        if (row["session"] != session or row["expires"] <= now or (row.get("cancel_requested") and not adaptive)
                or worker["mode"] not in ("enabled", "draining")):
            raise Rejected("Lease cannot be renewed")
        row["expires"] = min(row["deadline"], now + 60)
        reply = {}
        if adaptive:
            row["last_heartbeat_at"] = now
            self.review_progress(row, now, observation)
            if "drain_reason" in row:
                row["expires"] = min(row["expires"], row["drain_until"])
                reply["drain_reason"] = row["drain_reason"]
        self.store.write((host_key, host_version, worker), (key, version, row))
        return reply | {"valid_for_seconds": max(0, int(row["expires"] - self.clock()))}

    @staticmethod
    def review_progress(row, now, observation):
        if "drain_reason" in row:
            return
        observation = observation or {}
        if (not isinstance(observation, dict) or set(observation) - {"ninja", "log_bytes", "result_ready"}
                or type(observation.get("result_ready", False)) is not bool):
            raise Rejected("Invalid worker observation")
        if (ninja := observation.get("ninja")) is not None:
            if type(ninja) is not int or not 1 <= ninja <= 10_000_000:
                raise Rejected("Invalid worker progress")
            if ninja > row.get("progress", 0):
                row.update(progress=ninja, last_progress_at=now)
        if "log_bytes" in observation:
            size = observation["log_bytes"]
            if type(size) is not int or not 0 <= size <= _MAX_CONSOLE_BYTES:
                raise Rejected("Invalid worker console size")
            if size > row.get("log_bytes", 0):
                row.update(log_bytes=size, last_log_at=now)
        stop_at = row["deadline"] - _DELIVERY_RESERVE
        reason = None
        if row.get("cancel_requested"):
            reason = "cancelled"
        elif observation.get("result_ready"):
            row["review_decision"] = "transferring"
        elif now >= stop_at and not row.get("delivery_retry_host"):
            reason = "build_deadline"
        elif now >= row["review_at"]:
            if now - row.get("last_progress_at", -_PROGRESS_WINDOW) <= _PROGRESS_WINDOW:
                row.update(review_decision="continue", review_at=min(stop_at, now + 3600))
            else:
                # Quiet linking and some build systems provide no Ninja counters.
                # Missing progress is not positive evidence of a stalled build.
                decision = ("activity_observed" if now - row.get("last_log_at", -_PROGRESS_WINDOW) <= _PROGRESS_WINDOW
                            else "progress_unverified")
                row.update(review_decision=decision, review_at=min(stop_at, now + _OBSERVATION_WINDOW))
        if reason:
            row.update(drain_reason=reason, drain_until=now + 50, review_decision="drain")

    def upload_grant(self, host, token, lease, session, store_hash, staging):
        _, _, worker = self._worker(host, token)
        key, _, row = self._active(worker, lease)
        if (row["session"] != session or row["expires"] - self.clock() < 2
                or not row.get("staging_manifest_sha256")
                or worker["mode"] not in ("enabled", "draining")):
            raise Rejected("Lease cannot get an upload grant")
        project, system = row["scope"].split("/")
        return staging.grant({
            "job": key.removeprefix("job#"), "project": project, "system": system,
            "attempt": row["attempt"], "result_ref": lease,
            "staging_manifest_sha256": row["staging_manifest_sha256"],
        }, store_hash, row["expires"])

    def closure_transfer(self, host, token, lease, session, staging, result=None, part=None):
        _, _, worker = self._worker(host, token)
        key, version, row = self._active(worker, lease)
        plan = row.get("worker_plan", {})
        protocol = plan.get("protocol")
        if (row["session"] != session or row["expires"] - self.clock() < 2 or row.get("cancel_requested")
                or row.get("drain_reason")
                or worker["mode"] not in ("enabled", "draining") or protocol not in _CLOSURE_PROTOCOLS
                or row.get("worker_host") != host or host not in plan["trusted_hosts"]):
            raise Rejected("Lease cannot transfer this closure")
        if result is None:
            if protocol != _CLOSURE_PROTOCOL:
                raise Rejected("Public Git closures do not require staged input bytes")
            return staging.closure_inputs(plan, row["expires"])
        limit = self._closure_limit(row)
        receipt = {"size": result["size"], "sha256": result["sha256"]}
        job = key.removeprefix("job#")
        if "parts" in result:
            if protocol != _GIT_PROTOCOL:
                raise Rejected("Segmented closure staging requires a public Git job")
            receipt["parts"] = result["parts"]
            grant = staging.closure_part_grant(job, row["attempt"], lease, receipt, part, row["expires"], limit=limit)
        else:
            if part is not None:
                raise Rejected("Part index requires a closure manifest")
            grant = staging.closure_grant(job, row["attempt"], lease, receipt["size"], receipt["sha256"],
                                          row["expires"], limit=limit)
        if row.get("approved_upload") != receipt:
            if "approved_upload" in row:
                raise Rejected("An attempt cannot change its approved upload")
            row["approved_upload"] = receipt
            self.store.write((key, version, row))
        return grant

    @staticmethod
    def _closure_limit(row):
        if row.get("resources"):
            return row["resources"]["result_disk_bytes"] - 16
        return _GIT_RESULT_LIMIT if row["worker_plan"]["protocol"] == _GIT_PROTOCOL else _CLOSURE_RESULT_LIMIT

    def release(self, host, token, lease, session, stopped, result_ref=None, result=None, staging=None,
                outcome=None, recover_expired=False):
        host_key, host_version, worker = self._worker(host, token)
        identifier(lease)
        if stopped is not True:
            raise Rejected("Worker stop must be confirmed")
        if worker.get("last_release") == lease:
            return {"state": worker.get("last_release_state", "released")}
        key, version, row = self._active(worker, lease)
        now = int(self.clock())
        live = row["expires"] > now and worker["mode"] in ("enabled", "draining")
        if type(recover_expired) is not bool:
            raise Rejected("Recovery flag must be boolean")
        if recover_expired:
            if (row["expires"] > now or worker["mode"] == "revoked"
                    or any(value is not None for value in (result_ref, result, outcome))):
                raise Rejected("Recovery requires an expired lease and confirmed stop without a result")
            row["outcome"] = {"reason": "lease_lost", "cache_shutdown": "unconfirmed"}
        elif (live or row.get("review_seconds")) and row["session"] != session:
            raise Rejected("Only the owning session can confirm worker cleanup")
        if outcome is not None and row["session"] == session:
            if (not isinstance(outcome, dict)
                    or set(outcome) - {"reason", "cache_shutdown", "required_bytes", "available_bytes"}
                    or outcome.get("reason") not in _ATTEMPT_REASONS
                    or outcome.get("cache_shutdown") not in ("clean", "unconfirmed")):
                raise Rejected("Invalid worker outcome")
            if outcome["reason"] == "result_too_large":
                required = outcome.get("required_bytes")
                available = outcome.get("available_bytes")
                if (type(required) is not int or type(available) is not int
                        or not 4096 <= available < required < 2**63 or available > _MAX_GIT_RESULT_LIMIT
                        or (row.get("resources") and available != row["resources"]["result_disk_bytes"])):
                    raise Rejected("Invalid result capacity observation")
            elif set(outcome) != {"reason", "cache_shutdown"}:
                raise Rejected("Unexpected result capacity observation")
            row["outcome"] = outcome
        elif row.get("review_seconds") and result_ref is None and not recover_expired:
            row["outcome"] = {"reason": row.get("drain_reason", "worker_failed"), "cache_shutdown": "unconfirmed"}
        state = "failed"
        if row.get("cancel_requested"):
            state = "cancelled"
        elif live and result_ref is not None and not row.get("drain_reason"):
            plan = row.get("worker_plan", {})
            is_closure = plan.get("protocol") in _CLOSURE_PROTOCOLS
            if (is_closure or row.get("staging_manifest_sha256")) and result_ref != lease:
                raise Rejected("Result must point to this attempt's staging prefix")
            if is_closure:
                if staging is None or not isinstance(result, dict) or row.get("worker_host") != host:
                    raise Rejected("Closure result requires a staged receipt from the worker")
                approved = row.get("approved_upload", {})
                if ("parts" in result or "parts" in approved) and result != approved:
                    raise Rejected("Result does not match the approved part manifest")
                self._confirm_result(staging, key, row, lease, result)
                if row["expires"] <= self.clock():
                    raise Rejected("Lease expired while confirming the closure")
            row["result_ref"] = identifier(result_ref)
            state = "staged"
        elif (staging is not None and (recover_expired or not row.get("drain_reason"))
              and (approved := row.get("approved_upload"))
              and (recover_expired or row["session"] == session)):
            # A lost PUT response or an expired lease can prevent the broker
            # from returning a receipt even though S3 committed the upload.
            try:
                self._confirm_result(staging, key, row, lease, approved)
            except Rejected:
                state = "expired" if row["deadline"] <= now else "failed"
                if state == "failed" and not row.get("review_seconds") and row["attempt"] < row["max_attempts"]:
                    state = "queued"
            else:
                row["result_ref"] = lease
                state = "staged"
        elif row["deadline"] <= now:
            state = "expired"
        elif not row.get("review_seconds") and row["attempt"] < row.get("max_attempts", 2):
            state = "queued"
        if state == "failed" and row.get("review_seconds") and row["attempt"] < row["max_attempts"]:
            reason = row.get("outcome", {}).get("reason")
            started = row.get("assigned_at")
            if (reason == "delivery_retry" and row.get("approved_upload")
                    and row["deadline"] - now >= 120):
                row["delivery_retry_host"] = host
                state = "queued"
            elif (reason == "lease_lost" and started is not None and not row.get("delivery_retry_host")
                    and row["deadline"] - _DELIVERY_RESERVE - now >= max(120, now - started + 60)):
                state = "queued"
        if state == "staged" and row.get("review_seconds"):
            # The compute deadline still bounds the guest. A verified S3
            # receipt gets a separate, nonrenewable window for delivery.
            row["publication_deadline"] = int(self.clock()) + _STAGED_PUBLICATION_SECONDS
        row["state"] = state
        for field in ("lease", "session", "expires", "approved_upload"):
            row.pop(field, None)
        del worker["job"], worker["lease"]
        worker["last_release"] = lease
        worker["last_release_state"] = state
        if worker["mode"] == "draining":
            if state == "queued":
                worker["retry_job"] = key
            else:
                worker["mode"] = "disabled"
        self.store.write((host_key, host_version, worker), (key, version, row))
        return {"state": state}

    def _confirm_result(self, staging, key, row, lease, receipt):
        staging.confirm_closure(key.removeprefix("job#"), row["attempt"], lease, receipt["size"],
                                receipt["sha256"], limit=self._closure_limit(row), parts=receipt.get("parts"))
        row.update(result_bytes=receipt["size"], result_sha256=receipt["sha256"])
        if "parts" in receipt:
            row["result_parts"] = receipt["parts"]


def dispatch(coordinator, event):
    action = event["action"]
    if action == "resume_publication":
        execution = event["execution_id"]
        original = event["original_execution_id"]
        # Both executions must belong to this state machine. Worker HTTP has
        # no route to this control-plane action.
        if (not isinstance(original, str) or original == execution
                or original.rsplit(":", 1)[0] != execution.rsplit(":", 1)[0]
                or not re.fullmatch(r"[a-zA-Z0-9_-]+", original.rsplit(":", 1)[-1])):
            raise Rejected("Publication recovery requires an earlier build in this deployment")
        status = coordinator.status(f"job#{digest(original)}")
        if status["state"] == "published":
            # A previous resume may have committed the receipt before the
            # client received it. Require a cache probe again before success.
            return {"state": "published", "store_path": status["store_path"]}
        return coordinator.publication_candidate(f"job#{digest(original)}", operator_resume=True)
    if action in ("enqueue", "status", "publication_candidate", "mark_published"):
        key = f"job#{digest(event['execution_id'])}"
        if action == "enqueue":
            return coordinator.enqueue(key, event["job"], event["start"])
        if action == "publication_candidate":
            return coordinator.publication_candidate(key)
        if action == "mark_published":
            return coordinator.mark_published(key, event["receipt"])
        return coordinator.status(key)
    method = {
        "invite": coordinator.invite, "enroll": coordinator.enroll,
        "set_mode": coordinator.set_mode, "claim": coordinator.claim,
        "renew": coordinator.renew, "release": coordinator.release,
    }.get(action)
    if method is None:
        raise Rejected("Unsupported action")
    return method(**event["request"])


def _coordinator():
    import boto3

    return Coordinator(DynamoQueue(boto3.client("dynamodb"), os.environ["QUEUE_TABLE"]))


def lambda_handler(event, context):
    coordinator = _coordinator()
    if event["action"] == "status" and (prefix := os.environ.get("CANCEL_PREFIX")):
        import boto3

        ssm = boto3.client("ssm")
        key = digest(event["execution_id"])
        try:
            ssm.get_parameter(Name=f"{prefix}/{key}/cancel")
        except ssm.exceptions.ParameterNotFound:
            pass
        else:
            return coordinator.request_cancel(f"job#{key}")
    return dispatch(coordinator, event)


def _response(status, payload):
    return {"statusCode": status, "body": json.dumps(payload),
            "headers": {"content-type": "application/json", "cache-control": "no-store"}}


def worker_http(coordinator, event, staging=None):
    """API Gateway HTTP API v2 adapter. The route and credential source are fixed."""
    route = event.get("routeKey")
    routes = ("POST /enroll", "POST /claim", "POST /renew", "POST /release")
    staging_routes = ("POST /upload", "POST /closure-inputs", "POST /closure-result")
    if route not in routes and not (route in staging_routes and staging is not None):
        return _response(404, {"error": "unknown_route"})
    headers = event.get("headers") or {}
    if headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        return _response(415, {"error": "json_required"})
    raw = event.get("body")
    try:
        if not isinstance(raw, str) or not 0 < len(raw) <= 5500:
            return _response(413, {"error": "invalid_body_size"})
        body = base64.b64decode(raw, validate=True) if event.get("isBase64Encoded") else raw.encode()
        if not 0 < len(body) <= 4096:
            return _response(413, {"error": "invalid_body_size"})
        request = json.loads(body)
        if not isinstance(request, dict):
            raise TypeError("Object required")
        host = identifier(request["host"])
        if route == "POST /enroll":
            reply = coordinator.enroll(host, request["invitation"]) | {"mode": "observe"}
        else:
            scheme, _, token = headers.get("authorization", "").partition(" ")
            if scheme.lower() != "bearer" or not re.fullmatch(r"[a-f0-9]{64}", token):
                return _response(401, {"error": "worker_credential_required"})
            session = identifier(request["session"])
            if route == "POST /claim":
                reply = coordinator.claim(host, token, session, ready=request["ready"],
                                          protocol=request.get("protocol"), job=request.get("job"),
                                          adaptive=request.get("adaptive", False), capacity=request.get("capacity"))
            elif route == "POST /renew":
                reply = coordinator.renew(host, token, identifier(request["lease"]), session,
                                          observation=request.get("observation"))
            elif route == "POST /upload":
                reply = coordinator.upload_grant(
                    host, token, identifier(request["lease"]), session, request["store_hash"], staging,
                )
            elif route in ("POST /closure-inputs", "POST /closure-result"):
                result = request["result"] if route == "POST /closure-result" else None
                if route == "POST /closure-result" and not isinstance(result, dict):
                    raise Rejected("A result receipt is required")
                reply = coordinator.closure_transfer(host, token, identifier(request["lease"]), session, staging,
                                                     result, request.get("part"))
            else:
                reply = coordinator.release(host, token, identifier(request["lease"]), session,
                                            stopped=request["stopped"],
                                            result_ref=request.get("result_ref"), result=request.get("result"), staging=staging,
                                            outcome=request.get("outcome"), recover_expired=request.get("recover_expired", False))
    except Unauthorized:
        return _response(403, {"error": "worker_authentication_failed"})
    except Rejected:
        return _response(409, {"error": "worker_request_rejected"})
    except QueueConflict:
        return _response(503, {"error": "queue_contention"})
    except (binascii.Error, KeyError, TypeError, UnicodeError, ValueError):
        return _response(400, {"error": "malformed_request"})
    return _response(200, reply)


def worker_http_handler(event, context):
    staging = None
    if bucket := os.environ.get("STAGING_BUCKET"):
        import boto3
        from botocore.config import Config

        region = os.environ["AWS_REGION"]
        dns_suffix = "amazonaws.com.cn" if region.startswith("cn-") else "amazonaws.com"
        # Boto3 can select the global virtual-host endpoint when presigning an upload.
        client = boto3.client(
            "s3", region_name=region, endpoint_url=f"https://s3.{region}.{dns_suffix}",
            config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}),
        )
        staging = S3Staging(client, bucket)
    return worker_http(_coordinator(), event, staging)
