"""Trusted Lambda entry point for publishing a staged shared-worker fixture."""

import json
import os
import tempfile
from pathlib import Path
from subprocess import CalledProcessError

from .worker_publish import PublicationRejected, _nix, publish_s3_fixture


class CacheUnavailable(RuntimeError):
    """The cache could not yet deliver and verify the whole closure."""


def _put_if_missing(s3, bucket, key, file):
    # A legitimate existing project-cache entry can use another compression or signing key.
    # The full delivered closure is checked against the local signed cache after all writes.
    try:
        with file.open("rb") as body:
            s3.put_object(Bucket=bucket, Key=key, Body=body, IfNoneMatch="*")
    except s3.exceptions.ClientError as exc:
        status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        if status != 412:
            raise CacheUnavailable("Project cache rejected the conditional write") from exc


def _publish_cache(s3, bucket, cache, root, cache_url, allowed_keys):
    source = json.loads(_nix("--store", cache.as_uri(), "path-info", "--json", "--recursive", root))
    _put_if_missing(s3, bucket, "nix-cache-info", cache / "nix-cache-info")
    for archive in sorted((cache / "nar").iterdir()):
        _put_if_missing(s3, bucket, f"nar/{archive.name}", archive)
    pending = dict(source)
    while pending:
        ready = [path for path, meta in pending.items()
                 if all(ref == path or ref not in pending for ref in meta["references"])]
        if not ready:
            raise PublicationRejected("Cache fixture contains a reference cycle")
        for path in ready:
            name = Path(path).name.split("-", 1)[0] + ".narinfo"
            _put_if_missing(s3, bucket, name, cache / name)
            del pending[path]

    remote = ("--store", cache_url, "--option", "narinfo-cache-negative-ttl", "0",
              "--option", "narinfo-cache-positive-ttl", "0", "--option", "download-attempts", "2",
              "--option", "trusted-public-keys", allowed_keys,
              "--option", "extra-trusted-public-keys", "")
    try:
        delivered = json.loads(_nix(*remote, "path-info", "--json", "--recursive", root))
        if set(delivered) != set(source):
            raise PublicationRejected("Project cache returned a different closure")
        for path, meta in source.items():
            remote_meta = delivered[path] or {}
            if (remote_meta.get("narHash") != meta["narHash"]
                    or remote_meta.get("narSize") != meta["narSize"]
                    or remote_meta.get("ca")
                    or sorted(remote_meta.get("references", [])) != sorted(meta["references"])):
                raise PublicationRejected("Project cache returned different NAR metadata")
        _nix(*remote, "store", "verify", "--recursive", "--sigs-needed", "1", root)
    except CalledProcessError as exc:
        raise CacheUnavailable("Project cache did not verify the signed closure") from exc


def publish_candidate(candidate, s3, secrets, config):
    """Stage, sign and deliver one bounded fixture, then return a publication receipt."""
    with tempfile.TemporaryDirectory(prefix="worker-publisher-") as directory:
        workspace = Path(directory)
        secret = workspace / "signing-key"
        cache = workspace / "signed"

        def signing_key():
            value = secrets.get_secret_value(SecretId=config["PUBLISHER_SECRET_ARN"])["SecretString"]
            secret.touch(mode=0o600, exist_ok=False)
            secret.write_text(value)
            return secret

        root = publish_s3_fixture(
            candidate, s3, config["STAGING_BUCKET"], cache, signing_key,
            config["PUBLISHER_PUBLIC_KEY"],
        )
        _publish_cache(s3, config["PROJECT_CACHE_BUCKET"], cache, root,
                       config["PROJECT_CACHE_URL"], config["PROJECT_CACHE_KEYS"])
    return {"job": candidate["job"], "attempt": candidate["attempt"],
            "result_ref": candidate["result_ref"], "store_path": root}


def lambda_handler(event, context):
    import boto3

    return publish_candidate(event, boto3.client("s3"), boto3.client("secretsmanager"), os.environ)
