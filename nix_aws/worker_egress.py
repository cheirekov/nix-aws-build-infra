"""Restricted HTTPS CONNECT service for one leased build guest."""

import argparse
import asyncio
import ipaddress
import os
import re
import select
import shlex
import socket
import sys
from pathlib import Path

PROXY = "http://10.0.2.100:3128"
HOSTNAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,62})(?:\.[a-z0-9](?:[a-z0-9-]{0,62}))+")
HEADER_BYTES = 8192
CONNECTION_LIMIT = 32
IDLE_SECONDS = 60


def guest_network(proxy: Path) -> list[str]:
    if not proxy.is_absolute() or not proxy.is_socket():
        raise ValueError("The leased HTTPS proxy must be a local Unix socket")
    command = shlex.join((sys.executable, "-m", "nix_aws.worker_egress", "relay", str(proxy)))
    command = command.replace(",", ",,")
    return ["-nic", f"user,model=virtio,restrict=on,ipv6=off,guestfwd=tcp:10.0.2.100:3128-cmd:{command}"]


def _destination(header: bytes, allowed: frozenset[str]) -> str:
    first = header.split(b"\r\n", 1)[0].decode("ascii")
    match = re.fullmatch(r"CONNECT ([a-z0-9.-]+):443 HTTP/1\.[01]", first)
    if match is None or match[1] not in allowed:
        raise ValueError("CONNECT destination is outside the worker policy")
    return match[1]


async def _public_address(host: str) -> str:
    loop = asyncio.get_running_loop()
    results = await loop.getaddrinfo(host, 443, family=socket.AF_INET, type=socket.SOCK_STREAM)
    addresses = [ipaddress.IPv4Address(result[4][0]) for result in results]
    if not addresses or any(not item.is_global or item.is_multicast or item.is_reserved for item in addresses):
        raise ValueError("Approved hostname resolves outside the public Internet")
    # Dial the validated numeric address, with no second DNS lookup.
    return str(addresses[0])


class Proxy:
    def __init__(self, hosts: list[str], max_bytes: int):
        if not hosts or len(hosts) > 64 or any(not HOSTNAME.fullmatch(host) for host in hosts):
            raise ValueError("Worker egress requires explicit DNS names")
        if max_bytes <= 0:
            raise ValueError("Worker egress requires a positive byte limit")
        self.hosts = frozenset(hosts)
        self.remaining = max_bytes
        self.active = 0

    async def pump(self, reader, writer, active):
        while data := await reader.read(64 * 1024):
            active()
            if len(data) > self.remaining:
                self.remaining = 0
                raise ValueError("Worker egress byte limit exceeded")
            self.remaining -= len(data)
            writer.write(data)
            await writer.drain()
            active()

    async def handle(self, reader, writer):
        upstream = None
        counted = False
        try:
            if self.active >= CONNECTION_LIMIT or not self.remaining:
                raise ValueError("Worker egress quota reached")
            self.active += 1
            counted = True
            header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
            host = _destination(header, self.hosts)
            address = await asyncio.wait_for(_public_address(host), 8)
            remote, upstream = await asyncio.wait_for(
                asyncio.open_connection(address, 443, family=socket.AF_INET), 8,
            )
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
            clock = asyncio.get_running_loop().time
            last_active = clock()

            def active():
                nonlocal last_active
                last_active = clock()

            tasks = [asyncio.create_task(self.pump(reader, upstream, active)),
                     asyncio.create_task(self.pump(remote, writer, active))]
            try:
                # A download can be silent in one direction, so both share one idle limit.
                while (left := last_active + IDLE_SECONDS - clock()) > 0:
                    done, _ = await asyncio.wait(tasks, timeout=left, return_when=asyncio.FIRST_COMPLETED)
                    if done:
                        break
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        except (ValueError, OSError, EOFError, asyncio.LimitOverrunError):
            if upstream is None:
                writer.write(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
        finally:
            if upstream is not None:
                upstream.close()
            writer.close()
            if counted:
                self.active -= 1


def relay(path: Path) -> None:
    # QEMU opens one relay for each guest connection. Its container has no IP access.
    with socket.socket(socket.AF_UNIX) as proxy:
        proxy.connect(str(path))
        while True:
            ready, _, _ = select.select([0, proxy], [], [], 65)
            if not ready:
                return
            if 0 in ready:
                data = os.read(0, 64 * 1024)
                if not data:
                    return
                proxy.sendall(data)
            if proxy in ready:
                data = proxy.recv(64 * 1024)
                if not data:
                    return
                remaining = memoryview(data)
                while remaining:
                    remaining = remaining[os.write(1, remaining):]


async def serve(path: Path, policy: Proxy) -> None:
    os.umask(0o077)
    server = await asyncio.start_unix_server(policy.handle, path=path, limit=HEADER_BYTES)
    try:
        async with server:
            await server.serve_forever()
    finally:
        path.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("relay").add_argument("socket", type=Path)
    server = commands.add_parser("serve")
    server.add_argument("socket", type=Path)
    server.add_argument("--host", action="append", required=True)
    server.add_argument("--max-bytes", type=int, required=True)
    args = parser.parse_args(argv)
    if args.command == "relay":
        relay(args.socket)
    else:
        asyncio.run(serve(args.socket, Proxy(args.host, args.max_bytes)))


if __name__ == "__main__":
    main()
