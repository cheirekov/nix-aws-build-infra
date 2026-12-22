import asyncio
import hashlib
import json
import socket
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from nix_aws import worker_egress
from nix_aws.worker_bundle import git_plan_bytes
from nix_aws.worker_client import run_contained_lease
from nix_aws.worker_vm import OfflineBuild, ResultCapacityExceeded, VmLimits


def plan():
    return {
        "protocol": "public-git-v1", "repository": "example/project",
        "commit": "a" * 40, "attribute": "packages.x86_64-linux.large",
        "system": "x86_64-linux", "source_nar_hash": "sha256-" + "A" * 43 + "=",
        "drv_path": "/nix/store/" + "a" * 32 + "-large.drv",
        "store_path": "/nix/store/" + "b" * 32 + "-large",
    }


def test_public_git_snapshot_is_digest_bound_and_has_no_input_device(tmp_path):
    approved = plan()
    raw = git_plan_bytes(approved)
    pin = hashlib.sha256(raw).hexdigest()
    wire = approved | {"expression_sha256": pin, "trusted_hosts": ["worker-1"]}
    assert git_plan_bytes(wire) == raw
    with pytest.raises(ValueError, match="digest"):
        git_plan_bytes(wire | {"commit": "c" * 40})
    request = tmp_path / "source.json"
    request.write_bytes(raw)
    image = tmp_path / "image.raw"
    image.touch()
    result = tmp_path / "export"
    build = OfflineBuild(request, pin, result, 4096, approved["store_path"], public_git=True)
    limits = VmLimits(1, 2048, 8 * 2**30, 2**20, 32, 30, 2**30)
    args = build.prepare(tmp_path, image, limits)
    assert "name=opt/nix-aws/closure,string=public-git-v1" in args
    assert not (tmp_path / "inputs.raw").exists()
    payload = b"closure!"
    (tmp_path / "result.raw").write_bytes(b"NIXCLS01" + len(payload).to_bytes(8, "big") + payload)
    build.collect(tmp_path, limits.reserve_disk_bytes)
    assert result.read_bytes() == payload
    (tmp_path / "result.raw").write_bytes(b"NIXBIG01" + (8192).to_bytes(8, "big"))
    with pytest.raises(ResultCapacityExceeded) as error:
        build.collect(tmp_path, limits.reserve_disk_bytes)
    assert (error.value.required_bytes, error.value.available_bytes) == (8192, 4096)
    assert result.read_bytes() == payload


@pytest.mark.parametrize("valid", [False, True])
def test_public_git_pickup_uses_only_the_lease_plan(tmp_path, monkeypatch, valid):
    approved = plan()
    raw = git_plan_bytes(approved)
    pin = hashlib.sha256(raw).hexdigest() if valid else "0" * 64
    job = "a" * 64
    client = Mock()
    client.request.side_effect = [
        {"state": "assigned", "job": job, "lease": "lease-1", "valid_for_seconds": 60,
         "worker_plan": approved | {"expression_sha256": pin, "trusted_hosts": ["worker-1"]}},
        {"state": "queued"},
    ]

    def finish_build(_seconds):
        assert (tmp_path / "plan.json").read_bytes() == raw
        assert (tmp_path / "lease-deadline").is_file()
        (tmp_path / "completed").write_text("failed")

    monkeypatch.setattr("nix_aws.worker_client.time.sleep", finish_build)
    if valid:
        assert run_contained_lease(client, None, tmp_path, tmp_path / "result",
                                   wait_seconds=15, public_git=True) == {"job": job, "state": "queued"}
    else:
        with pytest.raises(ValueError, match="digest"):
            run_contained_lease(client, None, tmp_path, tmp_path / "result",
                                wait_seconds=15, public_git=True)
        assert not (tmp_path / "lease-deadline").exists()
    assert client.request.call_args_list == [
        call("/claim", ready=True, protocol="public-git-v1"),
        call("/release", lease="lease-1", stopped=True),
    ]
    client.download_closure_inputs.assert_not_called()


@pytest.mark.parametrize("completion", ["failed", "success"])
def test_adaptive_git_worker_reports_progress_and_waits_for_confirmed_drain(tmp_path, monkeypatch, completion):
    approved = plan()
    pin = hashlib.sha256(git_plan_bytes(approved)).hexdigest()
    tick = [0.0]
    job = "a" * 64
    client = Mock()
    outcome = {"cache_shutdown": "clean", "reason": "build_deadline"}
    client.request.side_effect = [
        {"state": "assigned", "job": job, "lease": "lease-1", "valid_for_seconds": 60, "adaptive": True,
         "worker_plan": approved | {"expression_sha256": pin, "trusted_hosts": ["worker-1"]}},
        {"valid_for_seconds": 60},
        {"valid_for_seconds": 50, "drain_reason": "build_deadline"},
        {"state": "failed"},
    ]
    console = tmp_path / "guest.log"

    def sleep(seconds):
        tick[0] += seconds
        if tick[0] == 10:
            console.write_text("test-app> [123/500] CXX obj/example.o\n")
        if tick[0] == 60:
            assert (tmp_path / "drain-reason").read_text() == "build_deadline"
            assert client.request.call_count == 3
            (tmp_path / "outcome.json").write_text(json.dumps(
                outcome | ({"reason": "success"} if completion == "success" else {}),
            ))
            (tmp_path / "completed").write_text(completion)

    monkeypatch.setattr("nix_aws.worker_client.time", SimpleNamespace(monotonic=lambda: tick[0], sleep=sleep))
    assert run_contained_lease(client, job, tmp_path, tmp_path / "closure.export",
                               wait_seconds=300, public_git=True, console=console) == {"job": job, "state": "failed"}
    assert client.request.call_args_list == [
        call("/claim", ready=True, protocol="public-git-v1", adaptive=True, job=job),
        call("/renew", lease="lease-1", observation={"result_ready": False, "ninja": 123,
                                                     "log_bytes": console.stat().st_size}),
        call("/renew", lease="lease-1", observation={"result_ready": False, "ninja": 123,
                                                     "log_bytes": console.stat().st_size}),
        call("/release", lease="lease-1", stopped=True, outcome=outcome),
    ]
    client.upload_closure.assert_not_called()


def test_adaptive_git_stops_transfer_when_host_services_need_resources(tmp_path, monkeypatch):
    approved = plan()
    pin = hashlib.sha256(git_plan_bytes(approved)).hexdigest()
    job = "a" * 64
    tick = [0.0]
    client = Mock()
    client.request.side_effect = [
        {"state": "assigned", "job": job, "lease": "lease-1", "valid_for_seconds": 60, "adaptive": True,
         "worker_plan": approved | {"expression_sha256": pin, "trusted_hosts": ["worker-1"]}},
        {"state": "failed"},
    ]

    def sleep(seconds):
        tick[0] += seconds
        (tmp_path / "completed").write_text("success")

    def upload(*_args, heartbeat):
        (tmp_path / "host-pressure").touch()
        heartbeat()

    client.upload_closure.side_effect = upload
    monkeypatch.setattr("nix_aws.worker_client.time", SimpleNamespace(monotonic=lambda: tick[0], sleep=sleep))
    with pytest.raises(ValueError, match="Host services"):
        run_contained_lease(client, job, tmp_path, tmp_path / "closure.export",
                            wait_seconds=300, public_git=True, console=tmp_path / "guest.log")
    assert client.request.call_args_list[-1] == call(
        "/release", lease="lease-1", stopped=True,
        outcome={"reason": "host_pressure", "cache_shutdown": "unconfirmed"},
    )
    client.upload_closure.assert_called_once()


@pytest.mark.parametrize("destination", ["cache.nixos.org:80", "169.254.169.254:443", "codeload.github.com:443"])
def test_proxy_only_accepts_allowed_https_connect_hosts(destination):
    with pytest.raises(ValueError, match="outside"):
        worker_egress._destination(f"CONNECT {destination} HTTP/1.1\r\n\r\n".encode(), frozenset({"cache.nixos.org"}))


def test_dns_resolution_denies_local_answers_even_alongside_public(monkeypatch):
    async def check():
        loop = asyncio.get_running_loop()

        async def resolve(*_args, **_kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443))
                    for ip in ("1.1.1.1", "127.0.0.1")]

        monkeypatch.setattr(loop, "getaddrinfo", resolve)
        with pytest.raises(ValueError, match="public Internet"):
            await worker_egress._public_address("cache.nixos.org")

    asyncio.run(check())


@pytest.fixture
def short_directory():
    # Unix socket paths are limited to about 108 bytes, less than some CI temp paths.
    with tempfile.TemporaryDirectory(prefix="nix-aws-", dir="/tmp") as directory:
        yield Path(directory)


def test_qemu_connection_uses_restricted_network_and_only_socket(short_directory):
    path = short_directory / "broker socket"
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(str(path))
        mode, options = worker_egress.guest_network(path)
    assert mode == "-nic"
    assert "restrict=on,ipv6=off" in options
    assert "guestfwd=tcp:10.0.2.100:3128-cmd:" in options
    assert "hostfwd" not in options


@pytest.mark.parametrize("origin_sends", [True, False])
def test_proxy_idle_limit_counts_traffic_in_either_direction(monkeypatch, origin_sends):
    real_wait, real_open = asyncio.wait_for, asyncio.open_connection
    monkeypatch.setattr(worker_egress, "IDLE_SECONDS", 0.6, raising=False)
    # Shorten only the 60 second idle limit.
    monkeypatch.setattr(worker_egress.asyncio, "wait_for",
                        lambda task, limit: real_wait(task, 0.6 if limit == 60 else limit))

    async def check():
        async def origin(reader, writer):
            await reader.readline()
            for _ in range(15 if origin_sends else 0):
                writer.write(b"x" * 100)
                await writer.drain()
                await asyncio.sleep(0.1)
            if not origin_sends:
                await reader.read()
            writer.close()

        async def address(_host):
            return "127.0.0.1"

        async with await asyncio.start_server(origin, "127.0.0.1", 0) as upstream:
            port = upstream.sockets[0].getsockname()[1]
            monkeypatch.setattr(worker_egress, "_public_address", address)
            monkeypatch.setattr(worker_egress.asyncio, "open_connection",
                                lambda host, _port, **options: real_open(host, port, **options))
            proxy = worker_egress.Proxy(["cache.example.org"], 10**6)
            async with await asyncio.start_server(proxy.handle, "127.0.0.1", 0) as server:
                reader, writer = await real_open("127.0.0.1", server.sockets[0].getsockname()[1])
                writer.write(b"CONNECT cache.example.org:443 HTTP/1.1\r\n\r\n")
                await reader.readuntil(b"\r\n\r\n")
                writer.write(b"GET\n")
                received = await real_wait(reader.read(), 10)
                writer.close()
        assert proxy.active == 0
        return len(received)

    assert asyncio.run(check()) == (1500 if origin_sends else 0)
