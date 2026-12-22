"""Publish a verified shared-worker fixture to a trusted local binary cache."""

import argparse
import base64
import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from pathlib import Path
from threading import Timer
from urllib.parse import quote

_STORE_PATH = re.compile(r"/nix/store/[0123456789abcdfghijklmnpqrsvwxyz]{32}-[A-Za-z0-9+._?=-]{1,211}")
_IDENTIFIER = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}")
_MAX_NAR_BYTES = 64 * 1024**2
_MAX_PATHS = 64


class PublicationRejected(ValueError):
    """The candidate or cache is incompatible with the trusted fixture manifest."""


def _expect_identity(candidate, manifest):
    job = candidate.get("job")
    project = candidate.get("project")
    result_ref = candidate.get("result_ref")
    if (candidate.get("state") != "staged" or candidate.get("target") != ".#fixture"
            or any(candidate.get(key) != manifest.get(key) for key in ("job", "project", "system"))
            or not isinstance(job, str) or not re.fullmatch(r"[a-f0-9]{64}", job)
            or not isinstance(result_ref, str) or not _IDENTIFIER.fullmatch(result_ref)
            or type(candidate.get("attempt")) is not int or candidate["attempt"] not in (1, 2)
            or candidate.get("system") not in ("x86_64-linux", "aarch64-linux")
            or not isinstance(project, str) or not _IDENTIFIER.fullmatch(project)):
        raise PublicationRejected("Candidate does not match the authorized fixture")


def _closure(manifest, max_bytes=_MAX_NAR_BYTES, max_paths=_MAX_PATHS):
    paths = manifest["paths"]
    root = manifest["root"]
    if not isinstance(paths, dict) or root not in paths or not 1 <= len(paths) <= max_paths:
        raise PublicationRejected("Invalid result closure")
    sizes = 0
    for path, meta in paths.items():
        if (not _STORE_PATH.fullmatch(path) or not isinstance(meta.get("narHash"), str)
                or not re.fullmatch(r"sha256-[a-zA-Z0-9+/]{43}=", meta["narHash"])
                or type(meta.get("narSize")) is not int or not 0 < meta["narSize"] <= max_bytes
                or not isinstance(meta.get("references"), list)
                or len(set(meta["references"])) != len(meta["references"])
                or any(ref not in paths for ref in meta["references"])):
            raise PublicationRejected("Invalid trusted NAR metadata")
        sizes += meta["narSize"]
    if sizes > max_bytes:
        raise PublicationRejected("Result exceeds the NAR size limit")
    visited = set()
    todo = [root]
    while todo:
        path = todo.pop()
        if path not in visited:
            visited.add(path)
            todo.extend(paths[path]["references"])
    if visited != paths.keys():
        raise PublicationRejected("Manifest includes paths outside the result closure")
    return root, paths


@contextmanager
def _stage_dir(root, candidate):
    # The uploader controls the attempt directory and file contents, never the trusted roots.
    with ExitStack() as stack:
        parent = None
        for part in (root, candidate["job"], str(candidate["attempt"]), candidate["result_ref"]):
            parent = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            stack.callback(os.close, parent)
        yield parent


def _copy_verified_nar(directory, filename, target, metadata):
    descriptor = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(descriptor, "rb") as source:
        status = os.fstat(source.fileno())
        expected_size = metadata["narSize"]
        if not stat.S_ISREG(status.st_mode) or status.st_size != expected_size:
            raise PublicationRejected("Staged NAR size or type mismatch")
        with target.open("xb") as out:
            remaining = expected_size
            digest = hashlib.sha256()
            while remaining and (chunk := source.read(min(remaining, 1024**2))):
                out.write(chunk)
                digest.update(chunk)
                remaining -= len(chunk)
            expected_hash = base64.b64decode(metadata["narHash"].removeprefix("sha256-"), validate=True)
            if remaining or source.read(1) or digest.digest() != expected_hash:
                raise PublicationRejected("Staged NAR hash mismatch")


def _nix(*args, stdin=None):
    return subprocess.run(
        ["nix", "--extra-experimental-features", "nix-command", "--option", "substituters", "", *args],
        stdin=stdin, text=True, capture_output=True, check=True,
    ).stdout.strip()


def _make_unsigned_cache(directory, paths, cache):
    (cache / "nix-cache-info").write_text("StoreDir: /nix/store\nWantMassQuery: 1\n")
    for path, meta in paths.items():
        nar = Path(path).name.split("-", 1)[0] + ".nar"
        _copy_verified_nar(directory, nar, cache / nar, meta)
        _write_unsigned_metadata(cache, path, meta, nar)


def _write_unsigned_metadata(cache, path, meta, url):
    name = Path(path).name.split("-", 1)[0]
    digest = base64.b64decode(meta["narHash"].removeprefix("sha256-"), validate=True).hex()
    references = " ".join(Path(ref).name for ref in sorted(meta["references"]))
    (cache / f"{name}.narinfo").write_text(
        f"StorePath: {path}\nURL: {url}\nCompression: none\n"
        f"NarHash: sha256:{digest}\nNarSize: {meta['narSize']}\nReferences: {references}\n"
        + (f"CA: {meta['ca']}\n" if meta.get("ca") else "")
    )


def _compare_cache_metadata(expected, actual):
    for path, source in expected.items():
        delivered = actual.get(path) or {}
        for field in ("narHash", "narSize", "references"):
            equal = (sorted(delivered.get(field) or []) == sorted(source[field])
                     if field == "references" else delivered.get(field) == source[field])
            if not equal or field not in delivered:
                raise PublicationRejected(f"Cache metadata mismatch for {path}: {field}")
        # Legacy Nix export/import drops CA. A retained CA must agree, and
        # all observed CA claims are independently verified before acceptance.
        if source.get("ca") and source["ca"] != delivered.get("ca"):
            raise PublicationRejected(f"Cache metadata mismatch for {path}: ca")


def _verify_content_addressed_entries(paths, public_keys):
    claims = {path: meta for path, meta in paths.items() if meta.get("ca")}
    if not claims:
        return
    with tempfile.TemporaryDirectory(prefix="nix-cache-ca-claims-") as directory:
        cache = Path(directory)
        (cache / "nix-cache-info").write_text("StoreDir: /nix/store\n")
        # Validate each claim without signatures, then validate each signature
        # without its CA claim. Nix normally accepts either as sufficient.
        for verify_ca in (True, False):
            for path, meta in claims.items():
                references = " ".join(Path(ref).name for ref in meta["references"])
                narinfo = (
                    f"StorePath: {path}\nURL: unused.nar\nCompression: none\n"
                    f"NarHash: {meta['narHash']}\nNarSize: {meta['narSize']}\nReferences: {references}\n"
                )
                if verify_ca:
                    narinfo += f"CA: {meta['ca']}\n"
                else:
                    narinfo += "".join(f"Sig: {sig}\n" for sig in meta.get("signatures", []))
                (cache / f"{Path(path).name.split('-', 1)[0]}.narinfo").write_text(narinfo)
            _nix("--store", cache.as_uri(), "--option", "trusted-public-keys",
                 "" if verify_ca else public_keys, "--option", "extra-trusted-public-keys", "",
                 "store", "verify", "--no-contents", "--sigs-needed", "1", *claims)


def _verify_cache(cache, paths, public_key, root=None):
    if not paths:
        return
    url = cache.as_uri()
    actual = json.loads(_nix("--store", url, "path-info", "--json", *paths))
    _compare_cache_metadata(paths, actual)
    _verify_content_addressed_entries(actual, public_key)
    # Give Nix only this publisher's key. Nix verifies the signature and actual NAR contents.
    args = ("--recursive", root) if root else tuple(paths)
    _nix("--store", url, "--option", "trusted-public-keys", public_key,
         "--option", "extra-trusted-public-keys", "", "store", "verify", "--sigs-needed", "1", *args)


def publish_fixture(candidate, manifest, staging: Path, cache: Path, secret_key: Path | Callable[[], Path],
                    public_key: str) -> str:
    """Verify an authorized staged candidate and publish its complete fixture closure."""
    _expect_identity(candidate, manifest)
    root, paths = _closure(manifest)
    with tempfile.TemporaryDirectory(prefix="nix-worker-verified-") as directory:
        unsigned = Path(directory)
        with _stage_dir(staging, candidate) as result:
            _make_unsigned_cache(result, paths, unsigned)
        _publish_verified_store(unsigned.as_uri(), root, paths, cache, secret_key, public_key)
    return root


def _publish_verified_store(source, root, paths, cache, secret_key, public_key, *, compression=None):
    cache.mkdir(parents=True, exist_ok=True)
    cache = cache.resolve()
    key_path = secret_key() if callable(secret_key) else secret_key
    with key_path.open("rb") as private:
        if _nix("key", "convert-secret-to-public", stdin=private) != public_key:
            raise PublicationRejected("Signing key does not match the authorized public key")
    with (cache / ".publisher.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        existing = {path: meta for path, meta in paths.items()
                    if (cache / f"{Path(path).name.split('-', 1)[0]}.narinfo").is_file()}
        if len(existing) != len(paths):
            _verify_cache(cache, existing, public_key)
            destination = f"{cache.as_uri()}?secret-key={quote(str(key_path.resolve()), safe='/')}"
            if compression:
                destination += f"&compression={compression}"
            _nix("copy", "--from", source, "--to", destination, "--no-check-sigs", root)
        _verify_cache(cache, paths, public_key, root)


def _import_checked_stream(store, stream, size, sha256, max_paths):
    from .worker_bundle import copy_and_hash

    # The temporary store is quarantined until every byte is authenticated.
    # Use a file for stdout so the importer never blocks on the path list.
    with tempfile.TemporaryFile() as paths, subprocess.Popen(
        ["nix-store", "--store", store, "--import"], stdin=subprocess.PIPE, stdout=paths,
    ) as importer:
        deadline = Timer(420, importer.kill)
        deadline.start()
        try:
            with importer.stdin as target:
                identity = copy_and_hash(stream, target, size)
        except (ValueError, BrokenPipeError) as error:
            raise PublicationRejected("Staged closure disagrees with the accepted receipt") from error
        else:
            if identity != (size, sha256):
                raise PublicationRejected("Staged closure disagrees with the accepted receipt")
            if importer.wait():
                raise PublicationRejected("Unable to import the staged closure")
        finally:
            deadline.cancel()
            if importer.poll() is None:
                importer.kill()
        paths.seek(0)
        max_listing_bytes = max_paths * 256
        listing = paths.read(max_listing_bytes + 1)
        if len(listing) > max_listing_bytes:
            raise PublicationRejected("Staged closure exceeds the path limit")
        return listing.decode().splitlines()


def publish_trusted_closure(plan, archive: Path, max_bytes: int, cache: Path,
                            secret_key: Path | Callable[[], Path], public_key: str) -> str:
    """Publish a result delivered by an explicitly trusted local executor.

    The caller must bind the result to its own approved execution. A Nix store
    path identifies a derivation output, not the contents of that output.
    """
    descriptor = os.open(archive, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise PublicationRejected("Invalid worker closure archive")
        return publish_trusted_stream(plan, source, max_bytes, cache, secret_key, public_key)


def publish_trusted_stream(plan, source, max_bytes: int, cache: Path,
                           secret_key: Path | Callable[[], Path], public_key: str, *, receipt=None,
                           deliver=None) -> str:
    from .worker_bundle import (
        GIT_PROTOCOL,
        MAX_BUNDLE_BYTES,
        MAX_INPUT_PATHS,
        PUBLIC_RESULT_LIMIT,
        copy_and_hash,
        validate_git_plan,
        validate_plan,
    )

    if plan.get("protocol") == GIT_PROTOCOL:
        validate_git_plan(plan)
        limit = PUBLIC_RESULT_LIMIT
    else:
        validate_plan(plan)
        limit = MAX_BUNDLE_BYTES
    if not 1 <= max_bytes <= limit:
        raise PublicationRejected("Invalid trusted result size limit")
    root = plan["store_path"]
    with tempfile.TemporaryDirectory(prefix="nix-worker-closure-") as directory:
        store = f"local?root={directory}"
        if receipt is not None:
            size, sha256 = receipt
            if not 0 < size <= max_bytes:
                raise PublicationRejected("Verified archive exceeded its byte limit")
            imported = _import_checked_stream(store, source, size, sha256, MAX_INPUT_PATHS)
        else:
            with tempfile.TemporaryFile(dir=directory) as bounded:
                copy_and_hash(source, bounded, max_bytes)
                bounded.seek(0)
                imported = subprocess.check_output(
                    ["nix-store", "--store", store, "--import"], stdin=bounded, text=True, timeout=420,
                ).splitlines()
        if root not in imported or len(imported) > MAX_INPUT_PATHS:
            raise PublicationRejected("Worker result is missing the approved root or exceeds the path limit")
        paths = json.loads(_nix("--store", store, "path-info", "--json", "--recursive", root))
        if set(imported) != set(paths):
            raise PublicationRejected("Worker export contains paths outside the result closure")
        _closure({"root": root, "paths": paths}, max_bytes, MAX_INPUT_PATHS)
        _nix("--store", store, "store", "verify", "--no-trust", "--recursive", root)
        compression = "zstd" if max_bytes > 512 * 2**20 else None
        if deliver is None:
            _publish_verified_store(store, root, paths, cache, secret_key, public_key, compression=compression)
        else:
            deliver(store, root, paths, cache, secret_key, public_key)
    return root


def has_verified_closure(cache: str, root: str, public_key: str) -> bool:
    """A positive result permits reuse before opening a worker lease."""
    if not _STORE_PATH.fullmatch(root) or not public_key:
        raise ValueError("Cache reuse requires an expected store path and an approved public key")
    try:
        options = ("--store", cache, "--option", "narinfo-cache-negative-ttl", "0",
                   "--option", "narinfo-cache-positive-ttl", "0", "--option", "trusted-public-keys", public_key,
                   "--option", "extra-trusted-public-keys", "")
        paths = json.loads(_nix(*options, "path-info", "--json", "--recursive", root))
        _verify_content_addressed_entries(paths, public_key)
        _nix(*options, "store", "verify", "--recursive", "--sigs-needed", "1", root)
    except subprocess.CalledProcessError:
        return False
    return True


def publish_s3_fixture(candidate, s3, bucket: str, cache: Path, secret_key: Path | Callable[[], Path],
                       public_key: str) -> str:
    """Read an immutable, scoped S3 candidate and run the local publisher on its NARs."""
    job = candidate.get("job")
    expected = candidate.get("staging_manifest_sha256")
    if (not isinstance(job, str) or not re.fullmatch(r"[a-f0-9]{64}", job)
            or not isinstance(expected, str) or not re.fullmatch(r"[a-f0-9]{64}", expected)):
        raise PublicationRejected("Missing trusted S3 manifest pin")
    response = s3.get_object(Bucket=bucket, Key=f"manifests/{job}.json")
    with response["Body"] as body:
        data = body.read(65537)
    if len(data) > 65536 or hashlib.sha256(data).hexdigest() != expected:
        raise PublicationRejected("Staging manifest does not match the accepted job")
    manifest = json.loads(data)
    _expect_identity(candidate, manifest)
    _, paths = _closure(manifest)
    with tempfile.TemporaryDirectory(prefix="nix-worker-staging-") as directory:
        staging = Path(directory)
        relative = f"{job}/{candidate['attempt']}/{candidate['result_ref']}"
        target = staging / relative
        target.mkdir(parents=True)
        for path, meta in paths.items():
            name = Path(path).name.split("-", 1)[0] + ".nar"
            response = s3.get_object(Bucket=bucket, Key=f"attempts/{relative}/{name}")
            with response["Body"] as body:
                if response["ContentLength"] != meta["narSize"]:
                    raise PublicationRejected("Staged S3 object size mismatch")
                with (target / name).open("xb") as out:
                    remaining = meta["narSize"]
                    while remaining and (chunk := body.read(min(remaining, 1024**2))):
                        out.write(chunk)
                        remaining -= len(chunk)
                    if remaining or body.read(1):
                        raise PublicationRejected("Staged S3 object was truncated or oversized")
        return publish_fixture(candidate, manifest, staging, cache, secret_key, public_key)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("candidate", "manifest", "staging", "cache", "secret-key", "public-key"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    args = parser.parse_args()
    root = publish_fixture(json.loads(args.candidate.read_text()), json.loads(args.manifest.read_text()),
                           args.staging, args.cache, args.secret_key, args.public_key.read_text().strip())
    print(root)


if __name__ == "__main__":
    main()
