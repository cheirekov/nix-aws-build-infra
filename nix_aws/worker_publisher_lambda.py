"""Trusted Lambda entry point for publishing a staged shared-worker fixture."""

import hashlib
import json
import os
import re
import shutil
import tempfile
from concurrent.futures import ThreadPoolExecutor
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from subprocess import CalledProcessError
from urllib.parse import quote

from .worker_publish import (
    _STORE_PATH,
    PublicationRejected,
    _compare_cache_metadata,
    _nix,
    _verify_cache,
    _verify_content_addressed_entries,
    _write_unsigned_metadata,
    has_verified_closure,
    publish_s3_fixture,
    publish_trusted_stream,
)


class CacheUnavailable(RuntimeError):
    """The cache could not yet deliver and verify the whole closure."""


class StagedParts:
    """Read a sequence of immutable S3 objects as one bounded stream."""

    def __init__(self, s3, bucket, entries):
        self.s3 = s3
        self.bucket = bucket
        self.entries = iter(entries)
        self.body = None
        self.remaining = 0

    def read(self, length):
        if self.body is None:
            entry = next(self.entries, None)
            if entry is None:
                return b""
            key, size = entry
            reply = self.s3.get_object(Bucket=self.bucket, Key=key)
            self.body = reply["Body"]
            self.remaining = size
            if reply["ContentLength"] != size:
                raise PublicationRejected("Staged part has the wrong length")
        part = self.body.read(min(length, self.remaining))
        if not part or len(part) > self.remaining:
            raise PublicationRejected("Staged part has the wrong length")
        self.remaining -= len(part)
        if not self.remaining:
            self.close()
        return part

    def close(self):
        if self.body is not None:
            self.body.close()
            self.body = None


def _put_if_missing(s3, bucket, key, file):
    # A legitimate existing project-cache entry can use another compression or signing key.
    # The full delivered closure is checked against the local signed cache after all writes.
    try:
        with file.open("rb") as body:
            s3.put_object(Bucket=bucket, Key=key, Body=body, IfNoneMatch="*")
        return True
    except s3.exceptions.ClientError as exc:
        status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        if status != 412:
            raise CacheUnavailable("Project cache rejected the conditional write") from exc
        return False


def _origin_has_root(s3, bucket, root):
    key = Path(root).name.split("-", 1)[0] + ".narinfo"
    origin = s3.list_objects_v2(Bucket=bucket, Prefix=key, MaxKeys=1)
    return any(entry["Key"] == key for entry in origin.get("Contents", []))


def _publish_cache(s3, bucket, cache, root, cache_url, allowed_keys):
    source = json.loads(_nix("--store", cache.as_uri(), "path-info", "--json", "--recursive", root))
    _put_if_missing(s3, bucket, "nix-cache-info", cache / "nix-cache-info")
    for archive in sorted((cache / "nar").iterdir()):
        _put_if_missing(s3, bucket, f"nar/{archive.name}", archive)
    for path in _dependency_order(source):
        name = Path(path).name.split("-", 1)[0] + ".narinfo"
        _put_if_missing(s3, bucket, name, cache / name)
    _verify_delivered_cache(source, root, cache_url, allowed_keys)


def _dependency_order(source):
    graph = {
        path: [ref for ref in meta["references"] if ref != path and ref in source]
        for path, meta in source.items()
    }
    try:
        # Resolve the full graph before publishing metadata, so a cycle cannot
        # leave a partially published result.
        return tuple(TopologicalSorter(graph).static_order())
    except CycleError as error:
        raise PublicationRejected("Cache closure contains a reference cycle") from error


def _remote_cache(cache_url, allowed_keys):
    return ("--store", cache_url, "--option", "narinfo-cache-negative-ttl", "0",
            "--option", "narinfo-cache-positive-ttl", "0", "--option", "download-attempts", "2",
            "--option", "trusted-public-keys", allowed_keys,
            "--option", "extra-trusted-public-keys", "")


def _compare_existing_entries(paths, existing, cache_url, allowed_keys):
    """Reject a different build of a shared dependency before its dependents are published."""
    if not existing:
        return
    try:
        actual = json.loads(_nix(*_remote_cache(cache_url, allowed_keys), "path-info", "--json", *existing))
    except CalledProcessError as exc:
        raise CacheUnavailable("Project cache did not return its existing entries") from exc
    if any(not actual.get(path) for path in existing):
        raise CacheUnavailable("Project cache did not return its existing entries")
    _compare_cache_metadata({path: paths[path] for path in existing}, actual)


def _verify_delivered_cache(source, root, cache_url, allowed_keys):
    remote = _remote_cache(cache_url, allowed_keys)
    try:
        delivered = json.loads(_nix(*remote, "path-info", "--json", "--recursive", root))
        if set(delivered) != set(source):
            raise PublicationRejected("Project cache returned a different closure")
        _compare_cache_metadata(source, delivered)
        _verify_content_addressed_entries(delivered, allowed_keys)
        _nix(*remote, "store", "verify", "--recursive", "--sigs-needed", "1", root)
    except CalledProcessError as exc:
        raise CacheUnavailable("Project cache did not verify the signed closure") from exc


def _deliver_closure(s3, config, source, root, paths, cache, signing_key, public_key):
    from .worker_bundle import PUBLISHER_RESERVE_BYTES

    bucket = config["PROJECT_CACHE_BUCKET"]
    cache_url, allowed_keys = config["PROJECT_CACHE_URL"], config["PROJECT_CACHE_KEYS"]
    # The caller already authenticated and imported the exact staged export.
    # A lost receipt should not recompress or resign a complete delivery.
    if _origin_has_root(s3, bucket, root):
        try:
            _verify_delivered_cache(paths, root, cache_url, allowed_keys)
        except CacheUnavailable:
            pass  # A partial delivery may be repaired with conditional writes.
        else:
            return
    cache.mkdir()
    # Leave room for the largest single compressed NAR, including overhead
    # for an incompressible input and space for the local filesystem.
    largest = max(meta["narSize"] for meta in paths.values())
    if shutil.disk_usage(cache).free < largest + largest // 100 + PUBLISHER_RESERVE_BYTES:
        raise PublicationRejected("Publisher lacks space for the largest NAR and safety reserve")
    key_path = signing_key()
    with key_path.open("rb") as private:
        if _nix("key", "convert-secret-to-public", stdin=private) != public_key:
            raise PublicationRejected("Signing key does not match the authorized public key")
    destination = f"{cache.as_uri()}?secret-key={quote(str(key_path.resolve()), safe='/')}&compression=zstd"
    order = _dependency_order(paths)
    # Metadata is written after its NAR, so an entry left by an interrupted
    # attempt is complete. Skip it and let a large closure make progress in
    # each attempt. The full delivery check below still reads every path.
    with ThreadPoolExecutor(max_workers=8) as pool:
        delivered = {path for path, present in zip(
            order, pool.map(lambda item: _origin_has_root(s3, bucket, item), order), strict=True) if present}
    _compare_existing_entries(paths, sorted(delivered), cache_url, allowed_keys)
    for path in delivered:
        # Nix copies a path only when its references exist in the destination.
        # This local entry satisfies that check and is never uploaded.
        _write_unsigned_metadata(cache, path, paths[path], "nar/delivered-earlier.nar")
    for index, path in enumerate(item for item in order if item not in delivered):
        _nix("copy", "--from", source, "--to", destination, "--no-recursive", "--no-check-sigs", path)
        _verify_cache(cache, {path: paths[path]}, public_key)
        name = Path(path).name.split("-", 1)[0] + ".narinfo"
        url, = (line[5:] for line in (cache / name).read_text().splitlines() if line.startswith("URL: "))
        if not re.fullmatch(r"nar/[0-9a-z]+\.nar\.zst", url):
            raise PublicationRejected("Invalid generated NAR URL")
        if (cache / url).stat().st_size > 5_000_000_000:
            raise PublicationRejected("A compressed NAR exceeds the single-object upload limit")
        if index == 0:
            _put_if_missing(s3, bucket, "nix-cache-info", cache / "nix-cache-info")
        _put_if_missing(s3, bucket, url, cache / url)
        if not _put_if_missing(s3, bucket, name, cache / name):
            # Another publisher added this path after the comparison above.
            _compare_existing_entries(paths, [path], cache_url, allowed_keys)
        (cache / url).unlink()
    _verify_delivered_cache(paths, root, cache_url, allowed_keys)


def _publish_closure(candidate, s3, bucket, workspace, cache, signing_key, public_key, *, deliver=None):
    from .worker_bundle import (
        GIT_PROTOCOL,
        PUBLIC_RESULT_LIMIT,
        PUBLISHER_RESERVE_BYTES,
        git_plan_bytes,
        publisher_workspace_bytes,
        result_parts,
        validate_plan,
    )

    job = candidate["job"]
    attempt = candidate["attempt"]
    reference = candidate["result_ref"]
    wire = candidate["worker_plan"]
    size = candidate["result_bytes"]
    sha256 = candidate["result_sha256"]
    git = wire["protocol"] == GIT_PROTOCOL
    result_disk = candidate.get("result_disk_bytes", 2 * 1024**3)
    if "result_disk_bytes" in candidate and (not git or type(result_disk) is not int
                                             or not 4096 <= result_disk <= PUBLIC_RESULT_LIMIT
                                             or result_disk % 512):
        raise PublicationRejected("Invalid result exchange capacity")
    limit = result_disk - 16 if git and "result_disk_bytes" in candidate else (
        2 * 1024**3 if git else 128 * 1024**2
    )
    if (candidate["state"] != "staged" or candidate["system"] != "x86_64-linux"
            or not re.fullmatch(r"[a-f0-9]{64}", job) or type(attempt) is not int or attempt not in (1, 2)
            or not re.fullmatch(r"[a-f0-9]{48}", reference) or not re.fullmatch(r"[a-f0-9]{64}", sha256)
            or not re.fullmatch(r"[a-f0-9]{64}", wire["expression_sha256"])
            or wire["protocol"] not in ("offline-closure-v1", GIT_PROTOCOL)
            or candidate["worker_host"] not in wire["trusted_hosts"]
            or type(size) is not int or not 1 <= size <= limit):
        raise PublicationRejected("Closure receipt does not identify a trusted worker and attempt")
    if git:
        plan = json.loads(git_plan_bytes(wire))
    else:
        request = s3.get_object(Bucket=bucket, Key=f"closure-inputs/{wire['expression_sha256']}.json")
        with request["Body"] as body:
            raw = body.read(8193)
        if not 1 <= len(raw) <= 8192 or hashlib.sha256(raw).hexdigest() != wire["expression_sha256"]:
            raise PublicationRejected("Approved worker plan changed before publication")
        plan = json.loads(raw)
        validate_plan(plan)
        if any(plan[field] != wire[field] for field in ("commit", "attribute", "store_path", "input_bytes", "input_sha256")):
            raise PublicationRejected("Result disagrees with the approved worker plan")
    if plan["system"] != candidate["system"] or candidate["target"] != f".#{plan['attribute']}":
        raise PublicationRejected("Result disagrees with the approved worker plan")

    required = size + PUBLISHER_RESERVE_BYTES if deliver else publisher_workspace_bytes(size)
    if "result_disk_bytes" in candidate and shutil.disk_usage(workspace).free < required:
        raise PublicationRejected("Publisher lacks space for the import, signed cache and safety reserve")
    prefix = f"attempts/{job}/{attempt}/{reference}"
    if "result_parts" in candidate:
        digests = candidate["result_parts"]
        ranges = list(result_parts(size))
        if (not git or not isinstance(digests, list) or len(digests) != len(ranges)
                or any(not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)
                       for digest in digests)):
            raise PublicationRejected("Invalid staged closure part manifest")
        stream = StagedParts(s3, bucket, (
            (f"{prefix}/closure.parts/{index:04d}-{digests[index]}", length)
            for index, _, length in ranges
        ))
        try:
            return publish_trusted_stream(plan, stream, size, cache, signing_key, public_key,
                                          receipt=(size, sha256), deliver=deliver)
        finally:
            stream.close()
    response = s3.get_object(Bucket=bucket, Key=f"{prefix}/closure.export")
    with response["Body"] as body:
        if response["ContentLength"] != size:
            raise PublicationRejected("Staged closure disagrees with the accepted receipt")
        return publish_trusted_stream(plan, body, size, cache, signing_key, public_key,
                                      receipt=(size, sha256), deliver=deliver)


def publish_candidate(candidate, s3, secrets, config):
    """Stage, sign and deliver a verified worker result."""
    with tempfile.TemporaryDirectory(prefix="worker-publisher-") as directory:
        workspace = Path(directory)
        secret = workspace / "signing-key"
        cache = workspace / "signed"

        def signing_key():
            value = secrets.get_secret_value(SecretId=config["PUBLISHER_SECRET_ARN"])["SecretString"]
            secret.touch(mode=0o600, exist_ok=False)
            secret.write_text(value)
            return secret

        receipt = {"job": candidate["job"], "attempt": candidate["attempt"], "result_ref": candidate["result_ref"]}
        bucket = config["STAGING_BUCKET"]
        public = config["PUBLISHER_PUBLIC_KEY"]
        if "result_sha256" in candidate:
            def deliver(*args):
                _deliver_closure(s3, config, *args)

            root = _publish_closure(candidate, s3, bucket, workspace, cache, signing_key, public, deliver=deliver)
            receipt["result_sha256"] = candidate["result_sha256"]
        else:
            root = publish_s3_fixture(candidate, s3, bucket, cache, signing_key, public)
            _publish_cache(s3, config["PROJECT_CACHE_BUCKET"], cache, root,
                           config["PROJECT_CACHE_URL"], config["PROJECT_CACHE_KEYS"])
    return receipt | {"store_path": root}


def probe_cache(s3, config, root):
    if not _STORE_PATH.fullmatch(root):
        raise ValueError("Cache probe requires a Nix store path")
    # An unauthenticated S3-backed HTTP cache can return 403 for missing keys.
    # Use an exact, trusted origin listing to distinguish absence from outage.
    if not _origin_has_root(s3, config["PROJECT_CACHE_BUCKET"], root):
        return {"state": "miss", "attempt": 0}
    if has_verified_closure(config["PROJECT_CACHE_URL"], root, config["PROJECT_CACHE_KEYS"]):
        return {"state": "published", "attempt": 0, "store_path": root}
    raise CacheUnavailable("An existing cache entry could not be verified")


def lambda_handler(event, context):
    import boto3

    s3 = boto3.client("s3")
    if event.get("action") == "probe_closure_cache":
        return probe_cache(s3, os.environ, event["store_path"])
    return publish_candidate(event, s3, boto3.client("secretsmanager"), os.environ)
