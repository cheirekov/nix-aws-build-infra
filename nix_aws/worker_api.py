"""HTTPS entry point for the local C2 fixture, bound to loopback."""

import argparse
import json
import ssl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .worker_queue import WorkerQueue, WorkerQueueError


def _handler(queue: WorkerQueue):
    class WorkerHandler(BaseHTTPRequestHandler):
        timeout = 5

        def log_message(self, *_):
            pass

        def _reply(self, status: int, value: dict) -> None:
            body = json.dumps(value).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 4096:
                    raise ValueError("Invalid request size")
                self.connection.settimeout(5)
                data = json.loads(self.rfile.read(size))
                host = data["host"]
                if self.path == "/enroll":
                    reply = {"token": queue.enroll(host, data["invitation"], data["system"], data["project"]),
                             "mode": "observe"}
                else:
                    scheme, _, token = self.headers.get("Authorization", "").partition(" ")
                    if scheme != "Bearer" or not token:
                        self._reply(401, {"error": "Worker credential required"})
                        return
                    if self.path == "/claim":
                        reply = queue.claim(host, token, data["session"], ready=data["ready"])
                    elif self.path == "/renew":
                        reply = {"valid_for_seconds": queue.renew(host, token, data["lease"], data["session"])}
                    elif self.path == "/release":
                        reply = queue.release(host, token, data["lease"], stopped=data["stopped"],
                                              session=data.get("session"), result_ref=data.get("result_ref"))
                    else:
                        self._reply(404, {"error": "Unknown route"})
                        return
            except WorkerQueueError as exc:
                self._reply(409, {"error": str(exc)})
                return
            except (TypeError, KeyError, ValueError, TimeoutError):
                self._reply(400, {"error": "Malformed request"})
                return
            self._reply(200, reply)

    return WorkerHandler


def local_server(queue: WorkerQueue, port: int, cert: Path, key: Path) -> ThreadingHTTPServer:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(cert, key)
    server = ThreadingHTTPServer(("127.0.0.1", port), _handler(queue), bind_and_activate=False)
    try:
        server.server_bind()
        server.server_activate()
        server.socket = context.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
    except BaseException:
        server.server_close()
        raise
    return server


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Local worker queue fixture")
    parser.add_argument("--ledger", type=Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve")
    serve.add_argument("--port", type=int, default=8443)
    serve.add_argument("--cert", type=Path, required=True)
    serve.add_argument("--key", type=Path, required=True)
    mode = commands.add_parser("mode")
    mode.add_argument("host")
    mode.add_argument("mode")
    mode.add_argument("--project")
    enqueue = commands.add_parser("enqueue")
    enqueue.add_argument("job")
    enqueue.add_argument("project")
    enqueue.add_argument("system")
    enqueue.add_argument("target")
    enqueue.add_argument("deadline", type=int, help="Unix timestamp in seconds")
    args = parser.parse_args(argv)
    try:
        queue = WorkerQueue(args.ledger)
        if args.command == "mode":
            queue.set_mode(args.host, args.mode, project=args.project)
        elif args.command == "enqueue":
            queue.enqueue(args.job, args.project, args.system, args.target, args.deadline)
        else:
            with local_server(queue, args.port, args.cert, args.key) as server:
                server.serve_forever()
    except WorkerQueueError as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
