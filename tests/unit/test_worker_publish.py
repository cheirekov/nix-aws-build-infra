import functools
import hashlib
import json
import shutil
import subprocess
import sys
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from nix_aws import worker_publish, worker_publisher_lambda
from nix_aws.worker_publish import PublicationRejected, publish_fixture

pytestmark = pytest.mark.skipif(shutil.which("nix") is None, reason="Nix CLI required for signing fixture")


def test_dependency_order_for_a_deep_system_closure():
    paths = [f"path-{index}" for index in range(4096)]
    source = {
        path: {"references": [path, paths[index - 1]] if index else [path, "external"]}
        for index, path in reversed(list(enumerate(paths)))
    }
    assert worker_publisher_lambda._dependency_order(source) == tuple(paths)
    source[paths[1]]["references"].append(paths[2])
    with pytest.raises(PublicationRejected, match="reference cycle"):
        worker_publisher_lambda._dependency_order(source)


def test_fixture_lambda_imports_from_its_deployed_package(tmp_path):
    package = tmp_path / "nix_aws"
    package.mkdir()
    for module in (worker_publish, worker_publisher_lambda):
        shutil.copyfile(module.__file__, package / Path(module.__file__).name)
    subprocess.run([sys.executable, "-c", "from nix_aws.worker_publisher_lambda import lambda_handler"],
                   cwd=tmp_path, env={"PYTHONPATH": str(tmp_path)}, check=True)


@pytest.fixture
def fixture(tmp_path):
    trusted = tmp_path / "trusted-store"
    trusted_store = f"local?root={trusted}"
    root = worker_publish._nix(
        "--store", trusted_store, "eval", "--impure", "--raw",
        "--expr", 'builtins.toFile "fixture-root" ("ref " + builtins.toFile "dependency" "test")',
    )
    paths = json.loads(worker_publish._nix("--store", trusted_store, "path-info", "--json", "--recursive", root))
    assert len(paths) == 2
    identity = {"job": "a" * 64, "project": "trusted-project", "system": "x86_64-linux"}
    manifest = identity | {"root": root, "paths": paths}
    candidate = identity | {"target": ".#fixture", "state": "staged", "attempt": 2, "result_ref": "result"}
    staging = tmp_path / "staging"
    stage = staging / identity["job"] / "2" / candidate["result_ref"]
    stage.mkdir(parents=True)
    for path in paths:
        name = path.split("/")[-1].split("-", 1)[0]
        with (stage / f"{name}.nar").open("xb") as out:
            subprocess.run(["nix", "--extra-experimental-features", "nix-command", "nar", "pack", str(trusted) + path],
                           stdout=out, check=True)
    secret = tmp_path / "secret-key"
    secret.touch(mode=0o600)
    secret.write_text(worker_publish._nix("key", "generate-secret", "--key-name", "fixture-key") + "\n")
    with secret.open("rb") as source:
        public = worker_publish._nix("key", "convert-secret-to-public", stdin=source)
    return candidate, manifest, staging, tmp_path / "cache", secret, public


def restore(root, cache, public, store):
    worker_publish._nix("--option", "trusted-public-keys", public, "copy",
                        "--from", cache.as_uri(), "--to", f"local?root={store}", root)


def test_trusted_result_reuse_requires_the_whole_signed_closure(fixture, tmp_path):
    _, manifest, _, cache, secret, public = fixture
    root = manifest["root"]
    plan = {
        "protocol": "offline-closure-v1", "commit": "a" * 40, "attribute": "packages.x86_64-linux.fixture",
        "system": "x86_64-linux", "drv_path": f"/nix/store/{'a' * 32}-fixture.drv",
        "source_nar_hash": "sha256-" + "a" * 43 + "=", "store_path": root,
        "input_bytes": 64, "input_sha256": "a" * 64,
    }
    store = f"local?root={tmp_path / 'trusted-store'}"
    archive = tmp_path / "result.export"

    def export(*paths):
        with archive.open("wb") as stream:
            subprocess.run(["nix-store", "--store", store, "--export", *paths], stdout=stream, check=True)

    extra = worker_publish._nix("--store", store, "eval", "--impure", "--raw", "--expr",
                                'builtins.toFile "unrelated" "outside result closure"')
    cache.mkdir()
    assert not worker_publish.has_verified_closure(cache.as_uri(), root, public)
    export(*manifest["paths"], extra)
    with pytest.raises(PublicationRejected, match="outside the result closure"):
        worker_publish.publish_trusted_closure(plan, archive, 2**20, cache, secret, public)
    assert not list(cache.glob("*.narinfo"))

    export(*manifest["paths"])
    assert worker_publish.publish_trusted_closure(plan, archive, 2**20, cache, secret, public) == root
    assert worker_publish.has_verified_closure(cache.as_uri(), root, public)
    restore(root, cache, public, tmp_path / "trusted-result-consumer")
    dependency, = manifest["paths"][root]["references"]
    (cache / (dependency.split("/")[-1].split("-", 1)[0] + ".narinfo")).unlink()
    assert not worker_publish.has_verified_closure(cache.as_uri(), root, public)


def test_closure_publisher_binds_the_result_to_the_trusted_attempt(fixture, tmp_path):
    _, manifest, _, cache, secret, public = fixture
    plan = {"protocol": "offline-closure-v1", "commit": "a" * 40, "attribute": "packages.x86_64-linux.fixture",
            "system": "x86_64-linux", "store_path": manifest["root"], "input_bytes": 64, "input_sha256": "a" * 64,
            "drv_path": f"/nix/store/{'a' * 32}-fixture.drv", "source_nar_hash": "sha256-" + "a" * 43 + "="}
    raw = json.dumps(plan).encode()
    archive = subprocess.check_output([
        "nix-store", "--store", f"local?root={tmp_path / 'trusted-store'}", "--export", *manifest["paths"],
    ])
    candidate = {"state": "staged", "job": "a" * 64, "attempt": 1, "worker_host": "trusted",
                 "system": "x86_64-linux", "target": f".#{plan['attribute']}", "result_ref": "b" * 48,
                 "result_bytes": len(archive), "result_sha256": hashlib.sha256(archive).hexdigest(),
                 "worker_plan": plan | {"expression_sha256": hashlib.sha256(raw).hexdigest(), "trusted_hosts": ["trusted"]}}
    s3 = Mock()
    key = Mock(return_value=secret)
    with pytest.raises(PublicationRejected, match="trusted worker"):
        worker_publisher_lambda._publish_closure(candidate | {"worker_host": "other"}, s3, "stage", tmp_path, cache, key, public)
    s3.get_object.side_effect = [{"Body": BytesIO(raw)}, {"Body": BytesIO(b"x" * len(archive)), "ContentLength": len(archive)}]
    with pytest.raises(PublicationRejected, match="accepted receipt"):
        worker_publisher_lambda._publish_closure(candidate, s3, "stage", tmp_path, cache, key, public)
    key.assert_not_called()
    s3.get_object.side_effect = [{"Body": BytesIO(raw)}, {"Body": BytesIO(archive), "ContentLength": len(archive)}]
    # A syntactically valid export with a different authenticated digest must
    # also be rejected before reading the signing key.
    with pytest.raises(PublicationRejected, match="accepted receipt"):
        worker_publisher_lambda._publish_closure(
            candidate | {"result_sha256": "0" * 64}, s3, "stage", tmp_path, cache, key, public,
        )
    key.assert_not_called()
    assert not cache.exists()
    s3.get_object.side_effect = [{"Body": BytesIO(raw)}, {"Body": BytesIO(archive), "ContentLength": len(archive)}]
    assert worker_publisher_lambda._publish_closure(candidate, s3, "stage", tmp_path, cache, key, public) == manifest["root"]
    assert worker_publish.has_verified_closure(cache.as_uri(), manifest["root"], public)


def test_publish_and_restore_signed_closure_with_retry(fixture, tmp_path, monkeypatch):
    candidate, manifest, staging, cache, _secret, public = fixture
    real_nix = worker_publish._nix

    dependency, = manifest["paths"][manifest["root"]]["references"]

    def temporary_failure(*args, **kwargs):
        if args[0] == "copy":
            real_nix(*args[:-1], dependency, **kwargs)
            raise subprocess.CalledProcessError(1, ["nix", "copy"])
        return real_nix(*args, **kwargs)

    monkeypatch.setattr(worker_publish, "_nix", temporary_failure)
    with pytest.raises(subprocess.CalledProcessError):
        publish_fixture(*fixture)
    assert len(list(cache.glob("*.narinfo"))) == 1
    monkeypatch.setattr(worker_publish, "_nix", real_nix)

    root = publish_fixture(*fixture)
    assert root == manifest["root"] and len(list(cache.glob("*.narinfo"))) == 2
    before = {path: path.stat().st_mtime_ns for path in cache.glob("*.narinfo")}
    assert publish_fixture(*fixture) == root
    assert {path: path.stat().st_mtime_ns for path in cache.glob("*.narinfo")} == before

    store = tmp_path / "empty-store"
    restore(root, cache, public, store)
    assert all((store / path.lstrip("/")).exists() for path in manifest["paths"])
    worker_publish._nix(
        "--store", f"local?root={store}", "--option", "trusted-public-keys", public,
        "store", "verify", "--recursive", "--sigs-needed", "1", root,
    )
    assert not worker_publish.has_verified_closure(cache.as_uri(), root, "unknown")
    assert (staging / candidate["job"] / "2" / "result").is_dir()


def test_staged_parts_are_read_in_order_and_detect_incomplete_objects():
    s3 = Mock()
    s3.get_object.side_effect = [
        {"Body": BytesIO(b"abcd"), "ContentLength": 4},
        {"Body": BytesIO(b"e"), "ContentLength": 2},
    ]
    stream = worker_publisher_lambda.StagedParts(s3, "stage", [("first", 4), ("second", 2)])
    try:
        assert stream.read(3) == b"abc"
        assert stream.read(3) == b"d"
        assert stream.read(3) == b"e"
        with pytest.raises(PublicationRejected, match="wrong length"):
            stream.read(3)
    finally:
        stream.close()
    assert [entry.kwargs["Key"] for entry in s3.get_object.call_args_list] == ["first", "second"]


def test_segmented_result_imports_and_restores_the_signed_closure(fixture, tmp_path, monkeypatch):
    from nix_aws import worker_bundle

    _, manifest, _, cache, secret, public = fixture
    root = manifest["root"]
    archive = subprocess.check_output([
        "nix-store", "--store", f"local?root={tmp_path / 'trusted-store'}", "--export", *manifest["paths"],
    ])
    monkeypatch.setattr(worker_bundle, "PUBLIC_RESULT_PART_BYTES", 256)
    plan = {
        "protocol": "public-git-v1", "repository": "example/project",
        "commit": "a" * 40, "attribute": "packages.x86_64-linux.fixture", "system": "x86_64-linux",
        "source_nar_hash": "sha256-" + "a" * 43 + "=", "store_path": root,
        "drv_path": f"/nix/store/{'a' * 32}-fixture.drv",
    }
    wire = plan | {"trusted_hosts": ["worker"],
                   "expression_sha256": hashlib.sha256(worker_bundle.git_plan_bytes(plan)).hexdigest()}
    chunks = [archive[offset:offset + length] for _, offset, length in worker_bundle.result_parts(len(archive))]
    parts = [hashlib.sha256(chunk).hexdigest() for chunk in chunks]
    candidate = {
        "state": "staged", "job": "a" * 64, "attempt": 1, "worker_host": "worker",
        "system": plan["system"], "target": f".#{plan['attribute']}", "result_ref": "a" * 48,
        "result_bytes": len(archive), "result_sha256": hashlib.sha256(archive).hexdigest(),
        "worker_plan": wire, "result_parts": parts,
    }
    prefix = f"attempts/{candidate['job']}/1/{candidate['result_ref']}/closure.parts"
    objects = {f"{prefix}/{index:04d}-{digest}": chunks[index] for index, digest in enumerate(parts)}
    s3 = Mock()

    def get_object(*, Bucket, Key):
        assert Bucket == "stage"
        data = objects[Key]
        return {"Body": BytesIO(data), "ContentLength": len(data)}

    s3.get_object.side_effect = get_object
    published = worker_publisher_lambda._publish_closure(
        candidate, s3, "stage", tmp_path, cache, lambda: secret, public,
    )
    assert published == root and len(parts) > 1
    restore(root, cache, public, tmp_path / "restored")

    remote = tmp_path / "remote"
    remote.mkdir()
    writes = []

    def put_object(*, Bucket, Key, Body, IfNoneMatch):
        assert Bucket == "project" and IfNoneMatch == "*"
        writes.append(Key)
        if Key.startswith("nar/"):
            assert len(list(Path(Body.name).parent.iterdir())) == 1
        target = remote / Key
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(Body.read())

    s3.put_object.side_effect = put_object
    s3.list_objects_v2.side_effect = lambda *, Bucket, Prefix, MaxKeys: {
        "Contents": [{"Key": Prefix}] if (remote / Prefix).is_file() else [],
    }
    config = {"STAGING_BUCKET": "stage", "PROJECT_CACHE_BUCKET": "project",
              "PROJECT_CACHE_URL": remote.as_uri(), "PROJECT_CACHE_KEYS": public,
              "PUBLISHER_PUBLIC_KEY": public, "PUBLISHER_SECRET_ARN": "fixture"}
    secrets = Mock()
    secrets.get_secret_value.return_value = {"SecretString": secret.read_text()}
    # Lose the first attempt before it can write the root metadata.
    root_info = Path(root).name.split("-", 1)[0] + ".narinfo"

    def interrupted(**request):
        if request["Key"] == root_info:
            raise worker_publisher_lambda.CacheUnavailable("interrupted")
        put_object(**request)

    s3.exceptions.ClientError = type("ClientError", (Exception,), {})
    s3.put_object.side_effect = interrupted
    with pytest.raises(worker_publisher_lambda.CacheUnavailable, match="interrupted"):
        worker_publisher_lambda.publish_candidate(candidate, s3, secrets, config)
    first_attempt = {key for key in writes if key.endswith(".narinfo")}
    assert first_attempt and root_info not in first_attempt
    writes.clear()
    s3.put_object.side_effect = put_object
    receipt = worker_publisher_lambda.publish_candidate(candidate, s3, secrets, config)
    assert receipt["store_path"] == root
    assert first_attempt.isdisjoint(writes)
    assert writes[-1] == Path(root).name.split("-", 1)[0] + ".narinfo"
    restore(root, remote, public, tmp_path / "remote-consumer")
    s3.put_object.reset_mock()
    secrets.get_secret_value.reset_mock()
    assert worker_publisher_lambda.publish_candidate(candidate, s3, secrets, config) == receipt
    s3.put_object.assert_not_called()
    secrets.get_secret_value.assert_not_called()


def test_refuse_tampering_old_stage_and_cross_project(fixture):
    candidate, manifest, staging, cache, secret, public = fixture
    state = candidate | {"state": "assigned"}
    with pytest.raises(PublicationRejected, match="authorized fixture"):
        publish_fixture(state, manifest, staging, cache, secret, public)
    with pytest.raises(PublicationRejected, match="authorized fixture"):
        publish_fixture(candidate | {"project": "other"}, manifest, staging, cache, secret, public)
    with pytest.raises(FileNotFoundError):
        publish_fixture(candidate | {"attempt": 1}, manifest, staging, cache, secret, public)
    stage = staging / candidate["job"] / "2" / candidate["result_ref"]
    nar = next(stage.glob("*.nar"))
    original = nar.read_bytes()
    nar.write_bytes(b"X" + original[1:])
    with pytest.raises(PublicationRejected, match="hash mismatch"):
        publish_fixture(*fixture)
    nar.unlink()
    outside = staging / "outside.nar"
    outside.write_bytes(original)
    nar.symlink_to(outside)
    with pytest.raises(OSError):
        publish_fixture(*fixture)
    assert not list(cache.glob("*.narinfo"))


def test_reject_incomplete_manifest_and_wrong_cache_key(fixture):
    candidate, manifest, staging, cache, secret, public = fixture
    broken = manifest | {"paths": {manifest["root"]: manifest["paths"][manifest["root"]]}}
    with pytest.raises(PublicationRejected, match="trusted NAR metadata"):
        publish_fixture(candidate, broken, staging, cache, secret, public)
    assert not cache.exists()
    with pytest.raises(PublicationRejected, match="Signing key"):
        publish_fixture(candidate, manifest, staging, cache, secret, "")
    assert not list(cache.glob("*.narinfo"))


def test_replay_does_not_accept_forged_cache_signature(fixture):
    publish_fixture(*fixture)
    _candidate, manifest, _stage, cache, _secret, _public = fixture
    root_hash = manifest["root"].split("/")[-1].split("-", 1)[0]
    narinfo = cache / f"{root_hash}.narinfo"
    published = narinfo.read_text()
    assert "Sig: fixture-key:" in published
    before, signature = published.split("Sig: fixture-key:", maxsplit=1)
    leading = "A" if signature.startswith("B") else "B"
    forged = before + "Sig: fixture-key:" + leading + signature[1:]
    narinfo.write_text(forged)
    with pytest.raises(subprocess.CalledProcessError):
        publish_fixture(*fixture)
    assert narinfo.read_text() == forged


def test_existing_fixed_output_survives_legacy_export_and_publication(fixture, tmp_path):
    _, _, _, _, secret, public = fixture
    store = f"local?root={tmp_path / 'mixed-source'}"
    payload = tmp_path / "payload"
    payload.write_text("fixed output\n")
    dependency = worker_publish._nix("--store", store, "store", "add",
                                     "--name", "fixed-input", str(payload))
    root = worker_publish._nix("--store", store, "eval", "--impure", "--raw", "--expr",
                              f'builtins.toFile "mixed-root" (builtins.storePath "{dependency}")')
    source = json.loads(worker_publish._nix("--store", store, "path-info", "--json", "--recursive", root))
    assert set(source) == {root, dependency}
    assert source[dependency]["ca"].startswith("fixed:r:")
    archive = subprocess.check_output(["nix-store", "--store", store, "--export", *source])
    imported = f"local?root={tmp_path / 'mixed-imported'}"
    subprocess.run(["nix-store", "--store", imported, "--import"], input=archive, check=True)
    expected = json.loads(worker_publish._nix("--store", imported, "path-info", "--json", "--recursive", root))
    assert expected[root]["ca"] is None
    assert expected[dependency]["ca"] is None
    cache = tmp_path / "already-published"
    destination = f"{cache.as_uri()}?secret-key={secret}"
    worker_publish._nix("copy", "--from", store, "--to", destination, dependency)
    worker_publish._publish_verified_store(imported, root, expected, cache, secret, public)
    worker_publisher_lambda._verify_delivered_cache(expected, root, cache.as_uri(), public)
    assert worker_publish.has_verified_closure(cache.as_uri(), root, public)
    restore(root, cache, public, tmp_path / "mixed-consumer")

    narinfo = cache / f"{Path(dependency).name.split('-', 1)[0]}.narinfo"
    original = narinfo.read_text()
    for changed in (
        original.replace(source[dependency]["ca"], "fixed:r:sha256:" + "0" * 52),
        "\n".join(line for line in original.splitlines() if not line.startswith("Sig: ")) + "\n",
    ):
        narinfo.write_text(changed)
        assert not worker_publish.has_verified_closure(cache.as_uri(), root, public)
        with pytest.raises(worker_publisher_lambda.CacheUnavailable):
            worker_publisher_lambda._verify_delivered_cache(expected, root, cache.as_uri(), public)
    narinfo.write_text(original)
    nar = next(line[5:] for line in original.splitlines() if line.startswith("URL: "))
    (cache / nar).unlink()
    assert not worker_publish.has_verified_closure(cache.as_uri(), root, public)


def test_s3_candidate_publisher_uses_exact_prefix_and_verified_manifest(fixture):
    candidate, manifest, stage, cache, secret, public = fixture
    raw = json.dumps(manifest).encode()
    candidate |= {"staging_manifest_sha256": hashlib.sha256(raw).hexdigest()}
    relative = f"{candidate['job']}/{candidate['attempt']}/{candidate['result_ref']}"
    keys = [f"attempts/{relative}/{nar.name}" for nar in (stage / relative).glob("*.nar")]
    manifest_key = f"manifests/{candidate['job']}.json"
    objects = {key: (stage / key.removeprefix("attempts/")).read_bytes() for key in keys}
    objects[manifest_key] = raw
    requested = []

    class Bucket:
        def get_object(self, *, Bucket, Key):
            assert Bucket == "private-bucket"
            requested.append(Key)
            return {"ContentLength": len(objects[Key]), "Body": BytesIO(objects[Key])}

    s3 = Bucket()
    objects[manifest_key] = raw + b" "
    with pytest.raises(PublicationRejected, match="manifest does not match"):
        worker_publish.publish_s3_fixture(candidate, s3, "private-bucket", cache, secret, public)
    assert requested == [manifest_key]
    assert not cache.exists()
    objects[manifest_key] = raw
    requested.clear()
    malformed = objects[keys[0]]
    objects[keys[0]] = b"X" + malformed[1:]
    with pytest.raises(PublicationRejected, match="hash mismatch"):
        worker_publish.publish_s3_fixture(candidate, s3, "private-bucket", cache, secret, public)
    assert not list(cache.glob("*.narinfo"))
    requested.clear()
    objects[keys[0]] = malformed
    assert worker_publish.publish_s3_fixture(candidate, s3, "private-bucket", cache, secret, public) == manifest["root"]
    assert requested[0] == manifest_key and set(requested[1:]) == set(keys)


def test_publisher_reports_receipt_after_project_cache_serves_closure(fixture, tmp_path):
    candidate, manifest, stage, _cache, secret, public = fixture
    raw = json.dumps(manifest).encode()
    candidate |= {"staging_manifest_sha256": hashlib.sha256(raw).hexdigest()}
    project_cache = tmp_path / "project"
    project_cache.mkdir()
    writes = []
    calls = []

    class ClientError(Exception):
        def __init__(self, status):
            self.response = {"ResponseMetadata": {"HTTPStatusCode": status}}

    class S3:
        exceptions = SimpleNamespace(ClientError=ClientError)

        def get_object(self, *, Bucket, Key):
            assert Bucket == "staging"
            calls.append(Key)
            value = (raw if Key == f"manifests/{candidate['job']}.json"
                     else (stage / Key.removeprefix("attempts/")).read_bytes())
            return {"Body": BytesIO(value), "ContentLength": len(value)}

        def put_object(self, *, Bucket, Key, Body, IfNoneMatch):
            assert Bucket == "project" and IfNoneMatch == "*"
            writes.append(Key)
            path = project_cache / Key
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                with path.open("xb") as out:
                    out.write(Body.read())
            except FileExistsError as exc:
                raise ClientError(412) from exc

    class Secrets:
        def get_secret_value(self, *, SecretId):
            assert SecretId == "local-cache-signing"
            calls.append("secret")
            return {"SecretString": secret.read_text()}

    config = {
        "STAGING_BUCKET": "staging", "PROJECT_CACHE_BUCKET": "project",
        "PROJECT_CACHE_KEYS": public, "PUBLISHER_PUBLIC_KEY": public,
        "PUBLISHER_SECRET_ARN": "local-cache-signing",
    }
    handler = functools.partial(SimpleHTTPRequestHandler, directory=project_cache)
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        config["PROJECT_CACHE_URL"] = f"http://127.0.0.1:{server.server_port}"
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            s3, secrets = S3(), Secrets()
            receipt = worker_publisher_lambda.publish_candidate(candidate, s3, secrets, config)
            assert receipt == {"job": candidate["job"], "attempt": 2, "result_ref": "result",
                               "store_path": manifest["root"]}
            root_hash = manifest["root"].split("/")[-1].split("-", 1)[0]
            assert writes[-1] == f"{root_hash}.narinfo"
            assert calls[-1] == "secret" and len(calls) == 4
            assert worker_publisher_lambda.publish_candidate(candidate, s3, secrets, config) == receipt

            nar = next((project_cache / "nar").iterdir())
            nar.write_bytes(b"corrupt")
            with pytest.raises(worker_publisher_lambda.CacheUnavailable, match="did not verify"):
                worker_publisher_lambda.publish_candidate(candidate, s3, secrets, config)
            assert nar.read_bytes() == b"corrupt"
        finally:
            server.shutdown()
            thread.join(timeout=3)


@pytest.mark.parametrize("exists,verified,expected", [
    (False, False, "miss"),
    (True, True, "published"),
    (True, False, None),
])
def test_probe_distinguishes_origin_miss_from_unverified_delivery(monkeypatch, exists, verified, expected):
    root = "/nix/store/" + "a" * 32 + "-result"
    key = "a" * 32 + ".narinfo"
    s3 = Mock()
    s3.list_objects_v2.return_value = {"Contents": [{"Key": key}] if exists else []}
    check = Mock(return_value=verified)
    monkeypatch.setattr(worker_publisher_lambda, "has_verified_closure", check)
    config = {"PROJECT_CACHE_BUCKET": "cache", "PROJECT_CACHE_URL": "https://cache.invalid",
              "PROJECT_CACHE_KEYS": "trusted-key"}
    if expected is None:
        with pytest.raises(worker_publisher_lambda.CacheUnavailable):
            worker_publisher_lambda.probe_cache(s3, config, root)
    else:
        assert worker_publisher_lambda.probe_cache(s3, config, root)["state"] == expected
    s3.list_objects_v2.assert_called_once_with(Bucket="cache", Prefix=key, MaxKeys=1)
    assert check.call_count == int(exists)


@pytest.mark.parametrize("existing", ["listed", "concurrent", "unreadable"])
def test_different_existing_dependency_is_rejected_before_the_root(fixture, tmp_path, existing):
    _, manifest, _, cache, secret, public = fixture
    root, paths = manifest["root"], manifest["paths"]
    dependency, = paths[root]["references"]
    info = {path: Path(path).name.split("-", 1)[0] + ".narinfo" for path in paths}
    remote = tmp_path / "remote"
    remote.mkdir()
    (remote / "nix-cache-info").write_text("StoreDir: /nix/store\n")
    if existing != "unreadable":
        other = paths[dependency] | {"narHash": "sha256-" + "A" * 43 + "="}
        worker_publish._write_unsigned_metadata(remote, dependency, other, "nar/other.nar")
    client_error = type("ClientError", (Exception,), {"response": {"ResponseMetadata": {"HTTPStatusCode": 412}}})
    writes = []

    def put_object(*, Bucket, Key, Body, IfNoneMatch):
        if (remote / Key).exists():
            raise client_error
        writes.append(Key)
        (remote / Key).parent.mkdir(exist_ok=True)
        (remote / Key).write_bytes(Body.read())

    s3 = Mock()
    s3.exceptions.ClientError = client_error
    s3.put_object.side_effect = put_object
    s3.list_objects_v2.side_effect = lambda *, Bucket, Prefix, MaxKeys: {
        "Contents": [{"Key": Prefix}] if Prefix == info[dependency] and existing != "concurrent" else [],
    }
    config = {"PROJECT_CACHE_BUCKET": "project", "PROJECT_CACHE_URL": remote.as_uri(), "PROJECT_CACHE_KEYS": public}
    error = worker_publisher_lambda.CacheUnavailable if existing == "unreadable" else PublicationRejected
    with pytest.raises(error):
        worker_publisher_lambda._deliver_closure(
            s3, config, f"local?root={tmp_path / 'trusted-store'}", root, paths, cache, lambda: secret, public,
        )
    assert info[root] not in writes
    if existing != "concurrent":
        assert writes == []
