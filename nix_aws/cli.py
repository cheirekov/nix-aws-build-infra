from __future__ import annotations

import argparse
import base64
import contextlib
import datetime as dt
import hashlib
import json
import os
import pathlib
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.parse
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, replace
from typing import Any

from .lease import LeaseError, LeaseManager, LeaseRecord

DEFAULT_REGION = "eu-central-1"
DEFAULT_PROJECT = "nix-aws-build-infra"
DEFAULT_PROFILE = "nix-aws-build"
DEFAULT_BUDGET = 25.0
ROLE_RE = re.compile(r":assumed-role/AWSReservedSSO_NixAwsBuildOperator_[^/]+/")
BUILD_ACTIVITY_TYPE = 105
DEFAULT_PUBLIC_SUBSTITUTERS = ("https://cache.nixos.org",)
UPSTREAM_CACHES = json.loads(pathlib.Path(__file__).with_name("upstream-caches.json").read_text())
DEFAULT_LOCAL_LEDGER = pathlib.Path("/var/lib/nix-aws/local-builds.jsonl")
DEFAULT_LOCAL_THRESHOLD_MIN = 5.0
DEFAULT_LOCAL_THRESHOLD_USD = 0.50

HEAVY_DERIVATIONS: tuple[tuple[str, float], ...] = (
    ("firefox", 3600.0),
    ("chromium", 5400.0),
    ("llvm", 2400.0),
    ("webkitgtk", 3000.0),
    ("rustc", 1800.0),
    ("gcc", 1800.0),
    ("linux", 1200.0),
    ("systemd", 900.0),
)


@dataclass(frozen=True)
class BuildProfile:
    name: str
    vcpus: int
    memory_gib: int
    volume_gb: int
    iops: int
    throughput: int
    ttl_hours: int
    instance_types: tuple[str, ...]
    max_jobs: int = 2
    cores: int = 16
    job_spot_hourly_cap: float = 0.45


# Keep these in sync with the orchestrator's memory-heavy Spot pools.
MEMORY_HEAVY_INSTANCE_TYPES = {
    "x86_64-linux": ("r8a.4xlarge", "m7i.8xlarge", "r7i.4xlarge", "m8i.8xlarge"),
    "aarch64-linux": ("r8g.4xlarge", "m8g.8xlarge", "m7g.8xlarge"),
}


PROFILES: dict[tuple[str, str], BuildProfile] = {
    ("x86_64-linux", "standard"): BuildProfile(
        "standard",
        16,
        32,
        150,
        3000,
        125,
        4,
        ("c7i.4xlarge", "c6a.4xlarge", "c8a.4xlarge", "m7i.4xlarge"),
    ),
    ("x86_64-linux", "large"): BuildProfile(
        "large",
        32,
        64,
        350,
        6000,
        250,
        10,
        ("c8i.8xlarge", "c6a.8xlarge", "c7i.8xlarge", "m7i.8xlarge"),
        cores=32,
        job_spot_hourly_cap=0.70,
    ),
    ("aarch64-linux", "standard"): BuildProfile(
        "standard",
        16,
        32,
        150,
        3000,
        125,
        4,
        ("c8g.4xlarge", "c7g.4xlarge", "m8g.4xlarge", "m7g.4xlarge"),
    ),
    ("aarch64-linux", "large"): BuildProfile(
        "large",
        32,
        64,
        350,
        6000,
        250,
        10,
        ("c8g.8xlarge", "c7g.8xlarge", "m8g.8xlarge", "m7g.8xlarge"),
        cores=32,
        job_spot_hourly_cap=0.70,
    ),
}


@dataclass
class SessionState:
    session_id: str
    system: str
    profile: str
    started_at: str
    expires_at: int
    instance_id: str
    fleet_id: str
    launch_template_id: str
    parameter_name: str
    ready_parameter_name: str
    tunnel_pid: int
    local_port: int
    ssh_key: str
    host_key: str
    lock_table: str
    estimated_hourly_cost: float
    lease_id: str = ""
    cache_url: str = ""


class NixAwsError(RuntimeError):
    pass


class SignalExit(BaseException):
    def __init__(self, signum: int):
        self.signum = signum
        super().__init__(signal.Signals(signum).name)


@contextlib.contextmanager
def ignore_termination_signals() -> Iterable[None]:
    previous = {
        signum: signal.signal(signum, signal.SIG_IGN)
        for signum in (signal.SIGINT, signal.SIGTERM)
    }
    try:
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def deadline_timer(expires_at: int) -> str:
    """Power the instance off at the deadline, even when the runner never starts or hangs."""
    return (
        "systemd-run --unit=nix-aws-build-deadline --timer-property=AccuracySec=1s "
        f"--on-calendar=@{int(expires_at)} /usr/sbin/shutdown -h now"
    )


class App:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.region = os.environ.get("NIX_AWS_REGION", DEFAULT_REGION)
        self.project = os.environ.get("NIX_AWS_PROJECT", DEFAULT_PROJECT)
        self.aws_profile = os.environ.get("NIX_AWS_PROFILE", DEFAULT_PROFILE)
        runtime_base = pathlib.Path(
            os.environ.get("XDG_RUNTIME_DIR", f"/tmp/nix-aws-{os.getuid()}")
        )
        state_base = pathlib.Path(
            os.environ.get("XDG_STATE_HOME", pathlib.Path.home() / ".local/state")
        )
        self.runtime_dir = pathlib.Path(os.environ.get("NIX_AWS_RUNTIME_DIR", runtime_base / "nix-aws"))
        self.state_dir = state_base / "nix-aws"
        self.logs_dir = self.state_dir / "logs"
        for directory, mode in (
            (self.runtime_dir, 0o700),
            (self.state_dir, 0o700),
            (self.logs_dir, 0o700),
        ):
            directory.mkdir(parents=True, exist_ok=True, mode=mode)
            directory.chmod(mode)
        self.state_file = self.runtime_dir / "session.json"
        self.last_build_log: pathlib.Path | None = None

    def lease_manager(self) -> LeaseManager:
        return LeaseManager(self.aws, self.project)

    def aws(
        self,
        *arguments: str,
        capture: bool = True,
        check: bool = True,
        stdout: Any | None = None,
    ) -> subprocess.CompletedProcess[str]:
        command = [*self.aws_prefix(), *arguments, "--region", self.region]
        kwargs: dict[str, Any] = {"check": check, "text": True}
        if stdout is not None:
            kwargs["stdout"] = stdout
        elif capture:
            kwargs["capture_output"] = True
        return subprocess.run(command, **kwargs)  # noqa: PLW1510 -- check is supplied in kwargs

    def aws_prefix(self) -> list[str]:
        # Vault supplies credentials for the command environment. Selecting a
        # CLI profile explicitly bypasses that credential source.
        if os.environ.get("NIX_AWS_AUTH_MODE") == "vault":
            return ["aws"]
        return ["aws", "--profile", self.aws_profile]

    def aws_json(self, *arguments: str) -> Any:
        result = self.aws(*arguments, "--output", "json")
        try:
            return json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise NixAwsError(f"AWS returned invalid JSON for {arguments[0]}") from exc

    def require_operator_identity(self) -> dict[str, Any]:
        try:
            identity = self.aws_json("sts", "get-caller-identity")
        except subprocess.CalledProcessError as exc:
            if os.environ.get("NIX_AWS_AUTH_MODE") == "vault":
                raise NixAwsError(
                    f"AWS credentials from the Codex Vault session are unavailable: {failure_message(exc)}"
                ) from exc
            raise NixAwsError(
                f"AWS SSO profile '{self.aws_profile}' is unavailable; run "
                f"'aws sso login --profile {self.aws_profile}'"
            ) from exc
        arn = str(identity.get("Arn", ""))
        override = os.environ.get("NIX_AWS_OPERATOR_ROLE_PATTERN")
        role_re = re.compile(override) if override else ROLE_RE
        if not role_re.search(arn):
            raise NixAwsError(
                f"Refusing AWS mutation through {arn!r}; use the {DEFAULT_PROFILE!r} "
                "Identity Center profile assigned to NixAwsBuildOperator"
            )
        return identity

    def root_device(self, ami_id: str) -> str:
        """Ubuntu and NixOS images name the root device differently."""
        images = self.aws_json("ec2", "describe-images", "--image-ids", ami_id)["Images"]
        return str(images[0]["RootDeviceName"])

    def ssm_value(self, name: str, *, decrypt: bool = False) -> str:
        args = ["ssm", "get-parameter", "--name", name]
        if decrypt:
            args.append("--with-decryption")
        args.extend(["--query", "Parameter.Value", "--output", "text"])
        return self.aws(*args).stdout.strip()

    def provisioner_config(self) -> dict[str, Any]:
        value = self.ssm_value(f"/{self.project}/config/provisioner")
        return json.loads(value)

    def new_log(self, label: str, suffix: str = "log") -> pathlib.Path:
        stamp = dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%SZ")
        safe_label = re.sub(r"[^A-Za-z0-9_.-]+", "-", label).strip("-")
        self.prune_logs()
        path = self.logs_dir / f"{stamp}-{safe_label}.{suffix}"
        path.touch(mode=0o600, exist_ok=True)
        path.chmod(0o600)
        return path

    def prune_logs(self, days: int = 30) -> None:
        cutoff = time.time() - days * 86400
        for path in self.logs_dir.iterdir():
            if path.is_file() and path.stat().st_mtime < cutoff:
                path.unlink()

    def run_logged(
        self, command: Sequence[str], label: str, env: dict[str, str] | None = None
    ) -> int:
        log_path = self.new_log(label)
        print(f"[nix-aws] log: {log_path}", file=sys.stderr)
        with log_path.open("w", encoding="utf-8") as log:
            log.write(f"$ {shlex.join(command)}\n")
            log.flush()
            process = subprocess.Popen(
                list(command),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                env=env,
            )
            assert process.stdout is not None
            for line in process.stdout:
                sys.stdout.write(line)
                sys.stdout.flush()
                log.write(line)
                log.flush()
            return process.wait()

    def run_monitored_build(
        self,
        installable: str,
        extra_args: Sequence[str],
        env: dict[str, str] | None = None,
        remote_vcpus: int | None = None,
    ) -> int:
        raw_path = self.new_log("build", "jsonl")
        self.last_build_log = raw_path
        print(f"[nix-aws] raw Nix log: {raw_path}", file=sys.stderr)
        nix_command = [
            "nix",
            "build",
            "--log-format",
            "internal-json",
            "-v",
            "--out-link",
            "result",
            installable,
            *extra_args,
        ]
        nix_process = subprocess.Popen(
            nix_command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env,
        )
        nom_process = subprocess.Popen(["nom", "--json"], stdin=subprocess.PIPE, env=env)
        assert nix_process.stdout is not None
        assert nom_process.stdin is not None
        build_starts: dict[int, tuple[float, str]] = {}
        build_durations: dict[str, float] = {}
        remote_builds: set[str] = set()
        line_buffer = ""

        def observe(chunk_text: str) -> None:
            nonlocal line_buffer
            line_buffer += chunk_text
            while "\n" in line_buffer:
                line, line_buffer = line_buffer.split("\n", 1)
                if not line.startswith("@nix "):
                    continue
                try:
                    event = json.loads(line.removeprefix("@nix "))
                except json.JSONDecodeError:
                    continue
                event_id = event.get("id")
                # Nix gives a stop event only the ID, so the type is checked at the start.
                if event.get("action") == "start" and event.get("type") == BUILD_ACTIVITY_TYPE:
                    fields = event.get("fields", [])
                    drv = fields[0] if fields and isinstance(fields[0], str) else ""
                    # A remote builder reports the same build again inside the outer activity.
                    if event_id is not None and drv not in {active for _, active in build_starts.values()}:
                        build_starts[event_id] = (time.monotonic(), drv)
                        if len(fields) > 1 and fields[1]:  # The builder machine. Empty means this computer.
                            remote_builds.add(drv)
                elif event.get("action") == "stop" and event_id in build_starts:
                    started, drv = build_starts.pop(event_id)
                    if drv:
                        build_durations[drv] = build_durations.get(drv, 0.0) + (
                            time.monotonic() - started
                        )

        with raw_path.open("wb") as raw:
            while chunk := nix_process.stdout.read(65536):
                raw.write(chunk)
                raw.flush()
                observe(chunk.decode("utf-8", errors="replace"))
                try:
                    nom_process.stdin.write(chunk)
                    nom_process.stdin.flush()
                except BrokenPipeError:
                    pass
        with contextlib.suppress(BrokenPipeError):
            nom_process.stdin.close()
        nix_status = nix_process.wait()
        nom_status = nom_process.wait()
        self.record_build_telemetry(installable, build_durations)
        if nix_status == 0:
            self.record_local_timings(build_durations, remote_builds, remote_vcpus, raw_path.name)
        return nix_status if nix_status != 0 else nom_status

    def record_local_timings(
        self, durations: dict[str, float], remote: set[str], remote_vcpus: int | None, source: str,
    ) -> None:
        """Add the builds of one successful run to the history that nix-aws advise reads."""
        from .advisor import classify, describe, record_history

        try:
            derivations = describe(sorted(durations))
            for on_builder, vcpus in ((False, os.cpu_count()), (True, remote_vcpus)):
                measured = {
                    drv: (derivations[drv]["system"], seconds) for drv, seconds in durations.items()
                    if (drv in remote) == on_builder and classify(derivations[drv]) != "download"
                }
                if measured and vcpus:
                    record_history(self.state_dir / "build-history.jsonl", measured, vcpus, source)
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
            print(f"[nix-aws] build times were not recorded: {exc}", file=sys.stderr)

    def record_job_timings(self, status: dict[str, Any], job_id: str) -> None:
        """Add the build times that a worker measured. Reading a status twice adds nothing."""
        from .advisor import record_history

        attempts = status.get("attempt_metrics") or {}
        metrics = attempts.get(str(status.get("attempts"))) or status.get("metrics") or {}
        if not metrics.get("derivations"):
            return  # A cached result, or a worker image that does not report build times.
        try:
            measured = {name: (metrics["system"], float(seconds)) for name, seconds in metrics["derivations"].items()}
            record_history(self.state_dir / "build-history.jsonl", measured, int(metrics["vcpus"]), job_id)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            print(f"[nix-aws] build times were not recorded: {exc}", file=sys.stderr)

    @staticmethod
    def built_derivations_from_log(raw_path: pathlib.Path) -> list[str]:
        derivations: set[str] = set()
        for line in raw_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.startswith("@nix "):
                continue
            try:
                event = json.loads(line.removeprefix("@nix "))
            except json.JSONDecodeError:
                continue
            fields = event.get("fields", [])
            if (
                event.get("action") == "start"
                and event.get("type") == BUILD_ACTIVITY_TYPE
                and fields
                and isinstance(fields[0], str)
                and fields[0].startswith("/nix/store/")
                and fields[0].endswith(".drv")
            ):
                derivations.add(fields[0])
        return sorted(derivations)

    def locally_built_outputs(self) -> list[str]:
        if self.last_build_log is None:
            raise NixAwsError("the local build log is unavailable")
        derivations = self.built_derivations_from_log(self.last_build_log)
        if not derivations:
            return []
        result = subprocess.run(
            ["nix-store", "--query", "--outputs", *derivations],
            check=True,
            text=True,
            capture_output=True,
        )
        outputs = sorted(
            {
                line
                for line in result.stdout.splitlines()
                if line.startswith("/nix/store/")
            }
        )
        manifest = self.last_build_log.with_suffix(".built-paths")
        manifest.write_text("".join(f"{path}\n" for path in outputs), encoding="utf-8")
        manifest.chmod(0o600)
        print(f"[nix-aws] locally built output manifest: {manifest}", file=sys.stderr)
        return outputs

    def resolve_store_paths(self, targets: Iterable[str]) -> list[str]:
        resolved: list[str] = []
        installables: list[str] = []
        for target in targets:
            candidate = pathlib.Path(target)
            if candidate.exists() or candidate.is_symlink():
                path = str(candidate.resolve(strict=True))
                if not path.startswith("/nix/store/"):
                    raise NixAwsError(f"{target!r} does not resolve into /nix/store")
                resolved.append(path)
            elif target.startswith("/nix/store/"):
                resolved.append(target)
            else:
                installables.append(target)
        if installables:
            command = ["nix", "build", "--no-link", "--print-out-paths", *installables]
            result = subprocess.run(command, check=True, text=True, capture_output=True)
            resolved.extend(
                line for line in result.stdout.splitlines() if line.startswith("/nix/store/")
            )
        if not resolved:
            raise NixAwsError("no Nix store paths were resolved")
        return sorted(set(resolved))

    def cache_push(self, targets: Iterable[str]) -> None:
        """Publish selected paths with the closure a valid binary cache requires.

        A cache can register a path only after its references are valid in that
        same cache. Starting from selected paths bounds the operation; recursive
        ``nix copy`` adds missing dependencies in a safe order and skips paths
        already present in the destination cache.
        """
        self.require_operator_identity()
        config = self.provisioner_config()
        secret_arn = config.get("local_cache_signing_secret_arn")
        if not secret_arn:
            raise NixAwsError("the local cache signing secret has not been deployed")
        paths = self.resolve_store_paths(targets)
        key_path = self.runtime_dir / f"local-signing-key-{uuid.uuid4().hex}"
        key_path.touch(mode=0o600, exist_ok=False)
        key_path.chmod(0o600)
        try:
            with key_path.open("w", encoding="utf-8") as key_file:
                self.aws(
                    "secretsmanager",
                    "get-secret-value",
                    "--secret-id",
                    str(secret_arn),
                    "--query",
                    "SecretString",
                    "--output",
                    "text",
                    capture=False,
                    stdout=key_file,
                )
            bucket = str(config["cache_bucket"])
            cache_url = str(config["cache_url"])
            store_url = (
                f"s3://{bucket}?region={self.region}&compression=zstd"
                f"&parallel-compression=true&write-nar-listing=true"
                f"&secret-key={urllib.parse.quote(str(key_path), safe='/')}"
            )
            command = ["nix", "copy", "-L", "--to", store_url, *paths]
            status = self.run_logged(command, "cache-push")
            if status:
                raise NixAwsError(f"nix copy failed with status {status}")
            for path in paths:
                for attempt in range(6):
                    result = subprocess.run(
                        ["nix", "path-info", "--store", cache_url, path],
                        check=False,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    if result.returncode == 0:
                        break
                    if attempt == 5:
                        raise NixAwsError(f"CloudFront did not expose the signed path: {path}")
                    time.sleep(2)
            print(f"[nix-aws] published and verified {len(paths)} store path(s)")
        finally:
            with contextlib.suppress(FileNotFoundError):
                key_path.unlink()

    def public_substituters(self) -> list[str]:
        raw = os.environ.get("NIX_AWS_PUBLIC_SUBSTITUTERS", "").strip()
        if raw:
            return [url for url in re.split(r"[\s,]+", raw) if url]
        return list(DEFAULT_PUBLIC_SUBSTITUTERS)

    def local_ledger_path(self) -> pathlib.Path:
        override = os.environ.get("NIX_AWS_LOCAL_LEDGER")
        return pathlib.Path(override) if override else DEFAULT_LOCAL_LEDGER

    @staticmethod
    def path_in_store(store_url: str, path: str) -> bool:
        result = subprocess.run(
            ["nix", "path-info", "--store", store_url, path],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return result.returncode == 0

    def verified_cache_closure(self, cache_url: str, path: str) -> bool | None:
        """Verify the full runtime closure. None means the answer is unknown."""
        try:
            policy = self.provisioner_config().get("build_job_cache_policy")
            keys = (policy or {}).get("trusted_public_keys")
            if not isinstance(keys, list) or not keys or not all(isinstance(key, str) for key in keys):
                return None
            result = subprocess.run(
                ["nix", "store", "verify", "--store", cache_url, "--recursive",
                 "--sigs-needed", "1", "--option", "trusted-public-keys", " ".join(keys),
                 "--option", "extra-trusted-public-keys", "",
                 "--option", "narinfo-cache-negative-ttl", "0", path],
                check=False,
                text=True,
                capture_output=True,
                timeout=600,
            )
        except (OSError, NixAwsError, ValueError, subprocess.CalledProcessError,
                subprocess.TimeoutExpired):
            return None
        if result.returncode == 0:
            return True
        # Nix reports an absent result this way. Outages and bad contents differ.
        if f"path '{path}' is not valid" in result.stderr:
            return False
        return None

    def filter_public_paths(self, paths: Iterable[str]) -> list[str]:
        """Drop output paths an upstream public substituter already serves."""
        substituters = self.public_substituters()
        kept: list[str] = []
        for path in sorted(set(paths)):
            if not path.startswith("/nix/store/"):
                continue
            if any(App.path_in_store(url, path) for url in substituters):
                continue
            kept.append(path)
        return kept

    def reconciled_paths(self) -> set[str]:
        marker = self.state_dir / "reconciled-paths"
        if marker.exists():
            return set(marker.read_text(encoding="utf-8").splitlines())
        return set()

    def mark_reconciled(self, paths: Iterable[str]) -> None:
        marker = self.state_dir / "reconciled-paths"
        with marker.open("a", encoding="utf-8") as handle:
            for path in paths:
                handle.write(f"{path}\n")

    def local_build_candidates(self, since_days: int) -> list[str]:
        """Locally built outputs from build manifests and the daemon hook ledger."""
        cutoff = time.time() - since_days * 86400
        paths: set[str] = set()
        for manifest in self.logs_dir.glob("*.built-paths"):
            if manifest.stat().st_mtime < cutoff:
                continue
            for line in manifest.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("/nix/store/"):
                    paths.add(line)
        ledger = self.local_ledger_path()
        if ledger.exists():
            for line in ledger.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if float(record.get("ts", 0)) < cutoff:
                    continue
                for output in record.get("outputs", []):
                    if isinstance(output, str) and output.startswith("/nix/store/"):
                        paths.add(output)
        return sorted(paths)

    def cache_push_local(self, since_days: int, targets: Sequence[str]) -> None:
        """Publish locally built outputs that no public upstream cache serves.

        Nix binary caches must stay self-contained, so each published output
        still carries the closure its references require. The public filter
        only decides which locally built outputs are worth publishing at all.
        """
        config = self.provisioner_config()
        cache_url = str(config["cache_url"])
        recorded = (
            self.resolve_store_paths(targets)
            if targets
            else self.local_build_candidates(since_days)
        )
        already = self.reconciled_paths()
        candidates = [path for path in recorded if path not in already]
        if not candidates:
            print("[nix-aws] no new locally built paths to reconcile")
            return
        unique = self.filter_public_paths(candidates)
        fresh = [path for path in unique if not self.path_in_store(cache_url, path)]
        print(
            f"[nix-aws] local reconciliation: {len(candidates)} new, "
            f"{len(candidates) - len(unique)} already public, "
            f"{len(unique) - len(fresh)} already in our cache, "
            f"{len(fresh)} to publish"
        )
        if fresh:
            self.cache_push(fresh)
        self.mark_reconciled(candidates)

    def record_build_telemetry(self, installable: str, durations: dict[str, float]) -> None:
        if not durations:
            return
        record = {
            "ts": int(time.time()),
            "installable": installable,
            "system": getattr(self.args, "system", "x86_64-linux"),
            "mode": "remote" if getattr(self.args, "remote", False) else "local",
            "derivations": {drv: round(seconds, 3) for drv, seconds in durations.items()},
        }
        telemetry = self.state_dir / "build-telemetry.jsonl"
        try:
            with telemetry.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record) + "\n")
        except OSError as exc:
            print(f"[nix-aws] build times were not recorded: {exc}", file=sys.stderr)

    def load_telemetry(self) -> dict[str, float]:
        telemetry = self.state_dir / "build-telemetry.jsonl"
        by_drv: dict[str, float] = {}
        if not telemetry.exists():
            return by_drv
        for line in telemetry.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            for drv, seconds in record.get("derivations", {}).items():
                by_drv[drv] = max(by_drv.get(drv, 0.0), float(seconds))
        return by_drv

    @staticmethod
    def derivation_name(drv: str) -> str:
        base = drv.removeprefix("/nix/store/")
        return base.split("-", 1)[1].removesuffix(".drv") if "-" in base else base

    @staticmethod
    def heavy_derivation_seconds(name: str) -> float | None:
        for prefix, seconds in HEAVY_DERIVATIONS:
            if name.startswith(prefix):
                return seconds
        return None

    @staticmethod
    def parse_dry_run(text: str) -> tuple[list[str], list[str]]:
        to_build: list[str] = []
        to_fetch: list[str] = []
        mode: str | None = None
        for line in text.splitlines():
            if "will be built" in line:
                mode = "build"
                continue
            if "will be fetched" in line:
                mode = "fetch"
                continue
            if line[:1] in (" ", "\t"):
                path = line.strip()
                if not path.startswith("/nix/store/"):
                    continue
                if mode == "build" and path.endswith(".drv"):
                    to_build.append(path)
                elif mode == "fetch":
                    to_fetch.append(path)
            elif line.strip():
                mode = None
        return to_build, to_fetch

    def plan(
        self,
        installable: str,
        system: str,
        profile_name: str,
        nix_args: Sequence[str],
    ) -> dict[str, Any]:
        workload = self.job_workload(profile_name)
        try:
            cache_policy = self.provisioner_config().get("build_job_cache_policy")
        except (OSError, NixAwsError, ValueError, subprocess.CalledProcessError):
            cache_policy = None
        caches = cache_policy or UPSTREAM_CACHES
        # A previous interactive flake approval must not alter this dry-run's
        # cache policy. Nix stores those approvals in its XDG data directory.
        with tempfile.TemporaryDirectory(prefix="nix-aws-plan-") as data_dir:
            dry = subprocess.run(
                [
                    "nix", "build", "--dry-run", installable, *nix_args,
                    "--no-accept-flake-config",
                    "--option", "substituters", " ".join(caches["substituters"]),
                    "--option", "trusted-public-keys", " ".join(caches["trusted_public_keys"]),
                    "--option", "require-sigs", "true",
                ],
                env={**os.environ, "XDG_DATA_HOME": data_dir},
                stdin=subprocess.DEVNULL,
                check=False,
                text=True,
                capture_output=True,
            )
        to_build, to_fetch = self.parse_dry_run(dry.stdout + dry.stderr)
        history = self.load_telemetry()
        by_name: dict[str, float] = {}
        for drv, seconds in history.items():
            name = self.derivation_name(drv)
            by_name[name] = max(by_name.get(name, 0.0), seconds)
        estimated = 0.0
        matched = 0
        heavy_matched = 0
        for drv in to_build:
            seconds = history.get(drv)
            if seconds is None:
                seconds = by_name.get(self.derivation_name(drv))
            if seconds is not None:
                estimated += seconds
                matched += 1
            else:
                heavy = self.heavy_derivation_seconds(self.derivation_name(drv))
                if heavy is not None:
                    estimated += heavy
                    heavy_matched += 1
        total = len(to_build) + len(to_fetch)
        coverage = round(100.0 * len(to_fetch) / total, 1) if total else 100.0
        if to_build and matched == len(to_build):
            confidence = "high"
        elif matched:
            confidence = "medium"
        else:
            confidence = "low"
        unknown_time = dry.returncode != 0 or bool(
            to_build and (matched + heavy_matched == 0
                          or workload == "memory-heavy" and matched < len(to_build))
        )
        threshold_min = float(
            os.environ.get("NIX_AWS_LOCAL_THRESHOLD_MIN", DEFAULT_LOCAL_THRESHOLD_MIN)
        )
        threshold_usd = float(
            os.environ.get("NIX_AWS_LOCAL_THRESHOLD_USD", DEFAULT_LOCAL_THRESHOLD_USD)
        )
        profile = PROFILES[(system, profile_name)]
        cost: dict[str, Any] | None = None
        try:
            low, high = self.estimate(system, profile_name)
            cost = {
                "hourly_usd": {"low": round(low, 4), "high": round(high, 4)},
                "ttl_upper_usd": round(high * profile.ttl_hours, 2),
            }
        except NixAwsError:
            cost = None
        if dry.returncode != 0:
            recommendation = "error"
            confidence = "unknown"
        elif not to_build:
            recommendation = "substitute"
        elif unknown_time:
            recommendation = "ask-remote"
            confidence = "unknown"
        elif estimated <= threshold_min * 60:
            recommendation = "local"
        else:
            recommendation = "ask-remote"
        result = {
            "installable": installable,
            "system": system,
            "profile": profile_name,
            "derivations_to_build": len(to_build),
            "paths_to_fetch": len(to_fetch),
            "cache_coverage_pct": coverage if dry.returncode == 0 else None,
            "estimated_build_seconds": None if unknown_time else round(estimated, 1),
            "estimated_build_minutes": None if unknown_time else round(estimated / 60, 1),
            "history_matched": matched,
            "confidence": confidence,
            "remote_cost": cost,
            "orchestrated_job": {
                "workload": workload,
                "max_jobs": 1 if workload == "memory-heavy" else profile.max_jobs,
                "cores": 16 if workload == "memory-heavy" else profile.cores,
                "total_time_limit_hours": profile.ttl_hours,
                "ec2_profile_ebs_gib": profile.volume_gb,
                "spot_hourly_cap_usd": profile.job_spot_hourly_cap,
                "reserved_estimate_usd": round(
                    (profile.job_spot_hourly_cap + 0.10) * profile.ttl_hours, 2
                ),
            },
            "threshold": {"minutes": threshold_min, "usd": threshold_usd},
            "recommendation": recommendation,
            "dry_run_status": dry.returncode,
            "heavy_matched": heavy_matched,
            "cache_substituters": caches["substituters"],
            "project_cache_config_available": cache_policy is not None,
        }
        if dry.returncode != 0:
            result["error"] = (dry.stderr.strip() or dry.stdout.strip())[-600:]
            result["coverage_note"] = "dry-run failed; coverage and estimate are unknown"
        else:
            result["coverage_note"] = (
                "coverage reflects this machine's dry-run; project-cache hits are unknown "
                "if the policy is unavailable or access differs from the AWS worker"
            )
            if unknown_time:
                result["estimate_note"] = "insufficient history for a build-time estimate"
        return result

    def state_save(self, state: SessionState) -> None:
        temporary = self.state_file.with_suffix(".tmp")
        temporary.write_text(json.dumps(asdict(state), indent=2) + "\n", encoding="utf-8")
        temporary.chmod(0o600)
        temporary.replace(self.state_file)

    def state_load(self) -> SessionState:
        if not self.state_file.exists():
            raise NixAwsError("no active local nix-aws session")
        return SessionState(**json.loads(self.state_file.read_text(encoding="utf-8")))

    def state_remove(self) -> None:
        with contextlib.suppress(FileNotFoundError):
            self.state_file.unlink()

    def lock_acquire(self, table: str, session_id: str, expires_at: int) -> str:
        try:
            acquired = self.lease_manager().acquire(table, session_id, "local", expires_at)
        except LeaseError as exc:
            raise NixAwsError(str(exc)) from exc
        if acquired.recovered is not None:
            previous = acquired.recovered
            assert previous.lease is not None
            print(
                f"[nix-aws] recovered {previous.state} global lease from "
                f"{previous.lease.owner} after confirming no active EC2 instance or fleet",
                file=sys.stderr,
            )
        return acquired.lease.lease_id

    def lock_release(self, table: str, session_id: str, lease_id: str) -> bool:
        try:
            return self.lease_manager().release_owned(table, session_id, lease_id)
        except LeaseError as exc:
            raise NixAwsError(str(exc)) from exc

    def put_session_history(self, state: SessionState, ended_at: int) -> None:
        duration_hours = max(
            0.0, (ended_at - int(dt.datetime.fromisoformat(state.started_at).timestamp())) / 3600
        )
        estimated = round(duration_hours * state.estimated_hourly_cost, 4)
        item = {
            "pk": {"S": f"SESSION#{state.session_id}"},
            "owner": {"S": state.session_id},
            "created_at": {"N": str(int(dt.datetime.fromisoformat(state.started_at).timestamp()))},
            "expires_at": {"N": str(ended_at + 93 * 86400)},
            "ended_at": {"N": str(ended_at)},
            "estimated_cost": {"N": str(estimated)},
            "system": {"S": state.system},
            "profile": {"S": state.profile},
        }
        self.aws(
            "dynamodb",
            "put-item",
            "--table-name",
            state.lock_table,
            "--item",
            json.dumps(item, separators=(",", ":")),
            check=False,
        )

    def spot_prices(self, profile: BuildProfile) -> list[float]:
        start = dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        data = self.aws_json(
            "ec2",
            "describe-spot-price-history",
            "--instance-types",
            *profile.instance_types,
            "--product-descriptions",
            "Linux/UNIX",
            "--start-time",
            start,
        )
        prices = [float(entry["SpotPrice"]) for entry in data.get("SpotPriceHistory", [])]
        return prices

    def estimate(self, system: str, profile_name: str) -> tuple[float, float]:
        self.require_operator_identity()
        profile = PROFILES[(system, profile_name)]
        if self.job_workload(profile_name) == "memory-heavy":
            profile = replace(
                profile, memory_gib=128,
                instance_types=MEMORY_HEAVY_INSTANCE_TYPES[system],
            )
        prices = self.spot_prices(profile)
        if not prices:
            raise NixAwsError("AWS returned no current Spot prices for the selected profile")
        # Conservative regional gp3/public-IPv4 approximation. The CLI labels
        # this as an estimate and the constants can be overridden without a release.
        ebs_gb_month = float(os.environ.get("NIX_AWS_EBS_GB_MONTH_USD", "0.10"))
        public_ipv4_hour = float(os.environ.get("NIX_AWS_PUBLIC_IPV4_HOUR_USD", "0.005"))
        ebs_hour = profile.volume_gb * ebs_gb_month / 730
        extra_iops_hour = max(0, profile.iops - 3000) * 0.005 / 730
        extra_throughput_hour = max(0, profile.throughput - 125) * 0.04 / 730
        overhead = ebs_hour + extra_iops_hour + extra_throughput_hour + public_ipv4_hour
        return min(prices) + overhead, max(prices) + overhead

    def monthly_estimate(self, table: str) -> float:
        month_start = int(
            dt.datetime.now(dt.UTC)
            .replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            .timestamp()
        )
        data = self.aws_json(
            "dynamodb",
            "scan",
            "--table-name",
            table,
            "--filter-expression",
            "begins_with(pk, :prefix) AND created_at >= :start",
            "--expression-attribute-values",
            json.dumps({":prefix": {"S": "SESSION#"}, ":start": {"N": str(month_start)}}),
        )
        return sum(
            float(item.get("estimated_cost", {}).get("N", "0")) for item in data.get("Items", [])
        )

    def orchestrated_month(self) -> dict[str, float]:
        """Read the orchestrator's ledger of the current month."""
        month = dt.datetime.now(dt.UTC).strftime("%Y-%m")
        try:
            output = self.aws(
                "dynamodb", "get-item", "--table-name", f"{self.project}-budget",
                "--key", json.dumps({"month": {"S": month}}), "--consistent-read", "--output", "json",
            ).stdout
            # The AWS CLI prints nothing when the month has no record yet.
            item = json.loads(output.strip() or "{}").get("Item", {})
            return {
                name: int(item.get(f"{name}_micros", {}).get("N", "0")) / 1_000_000
                for name in ("spent", "reserved")
            }
        except (OSError, ValueError, subprocess.CalledProcessError) as exc:
            raise NixAwsError(f"the orchestrator ledger cannot be read: {failure_message(exc)}") from exc

    def budget_preflight(
        self,
        table: str,
        system: str,
        profile_name: str,
        allow_override: bool,
    ) -> float:
        low, high = self.estimate(system, profile_name)
        profile = PROFILES[(system, profile_name)]
        projected = high * profile.ttl_hours
        month = self.monthly_estimate(table)
        try:
            ledger = self.orchestrated_month()
            month += ledger["spent"] + ledger["reserved"]
        except NixAwsError as exc:
            print(f"[nix-aws] warning: {exc}; the recorded month covers sessions only", file=sys.stderr)
            if not allow_override:
                raise NixAwsError(
                    "spending on orchestrated builds is unknown; "
                    "use --allow-budget-override after reviewing it"
                ) from exc
        print(
            f"[nix-aws] estimated hourly cost: ${low:.2f}-${high:.2f}; "
            f"TTL upper estimate: ${projected:.2f}; recorded month: ${month:.2f}"
        )
        budget = float(os.environ.get("NIX_AWS_MONTHLY_BUDGET_USD", str(DEFAULT_BUDGET)))
        if month + projected > budget and not allow_override:
            raise NixAwsError(
                f"projected ${month + projected:.2f} exceeds ${budget:.2f} soft ceiling; "
                "use --allow-budget-override after reviewing the estimate"
            )
        return high

    @staticmethod
    def free_port() -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            return int(sock.getsockname()[1])

    def create_spot_fleet(
        self,
        fleet_config: dict[str, Any],
        *,
        before_attempt: Callable[[], None] | None = None,
    ) -> tuple[str, str]:
        """Launch one instance, excluding capacity-starved pools between attempts.

        An instant EC2 Fleet evaluates every supplied override, but makes only one
        synchronous launch attempt.  A subsequent request is therefore required
        after InsufficientInstanceCapacity.  Keep the recommended allocation
        strategy for every request and remove only the pool AWS just rejected.
        """
        remaining = list(fleet_config["LaunchTemplateConfigs"][0]["Overrides"])
        capacity_failures: list[str] = []
        while remaining:
            if before_attempt is not None:
                before_attempt()
            request = json.loads(json.dumps(fleet_config))
            request["LaunchTemplateConfigs"][0]["Overrides"] = remaining
            fleet = self.aws_json(
                "ec2",
                "create-fleet",
                "--cli-input-json",
                json.dumps(request, separators=(",", ":")),
            )
            fleet_id = str(fleet.get("FleetId", ""))
            instances = [
                instance_id
                for group in fleet.get("Instances", [])
                for instance_id in group.get("InstanceIds", [])
            ]
            if instances:
                return fleet_id, str(instances[0])

            if fleet_id:
                self.aws(
                    "ec2",
                    "delete-fleets",
                    "--fleet-ids",
                    fleet_id,
                    "--terminate-instances",
                    check=False,
                )
            errors = fleet.get("Errors", [])
            if not errors or any(
                error.get("ErrorCode") != "InsufficientInstanceCapacity" for error in errors
            ):
                raise NixAwsError(f"EC2 Fleet failed: {json.dumps(errors)}")

            rejected = {
                (
                    error.get("LaunchTemplateAndOverrides", {})
                    .get("Overrides", {})
                    .get("SubnetId"),
                    error.get("LaunchTemplateAndOverrides", {})
                    .get("Overrides", {})
                    .get("InstanceType"),
                )
                for error in errors
            }
            next_remaining = [
                override
                for override in remaining
                if (override.get("SubnetId"), override.get("InstanceType")) not in rejected
            ]
            if len(next_remaining) == len(remaining):
                raise NixAwsError(f"EC2 Fleet failed: {json.dumps(errors)}")
            capacity_failures.extend(
                f"{instance_type}@{subnet}"
                for subnet, instance_type in rejected
                if subnet and instance_type
            )
            remaining = next_remaining
            print(
                "[nix-aws] Spot capacity unavailable in "
                f"{', '.join(capacity_failures)}; retrying across "
                f"{len(remaining)} remaining pools",
                file=sys.stderr,
            )

        raise NixAwsError("EC2 Fleet exhausted every configured Spot capacity pool")

    def session_start(
        self,
        system: str,
        profile_name: str,
        allow_budget_override: bool,
    ) -> SessionState:
        self.require_operator_identity()
        if self.state_file.exists():
            existing = self.state_load()
            if self.session_alive(existing):
                raise NixAwsError(f"session {existing.session_id} is already active")
            print(
                f"[nix-aws] recovering interrupted local session {existing.session_id}",
                file=sys.stderr,
            )
            self.session_stop(quiet=True)
        config = self.provisioner_config()
        lock_table = str(config["build_lock_table"])
        profile = PROFILES[(system, profile_name)]
        hourly = self.budget_preflight(lock_table, system, profile_name, allow_budget_override)
        session_id = uuid.uuid4().hex
        expires_at = int(time.time()) + profile.ttl_hours * 3600
        lease_id = ""
        state: SessionState | None = None
        tunnel: subprocess.Popen[Any] | None = None
        try:
            lease_id = self.lock_acquire(lock_table, session_id, expires_at + 900)
            key_path = self.runtime_dir / f"id_ed25519-{session_id}"
            parameter_name = f"/{self.project}/sessions/{session_id}/config"
            ready_parameter_name = f"/{self.project}/sessions/{session_id}/ready"
            state = SessionState(
                session_id=session_id,
                system=system,
                profile=profile_name,
                started_at=dt.datetime.now(dt.UTC).isoformat(),
                expires_at=expires_at,
                instance_id="",
                fleet_id="",
                launch_template_id="",
                parameter_name=parameter_name,
                ready_parameter_name=ready_parameter_name,
                tunnel_pid=0,
                local_port=0,
                ssh_key=str(key_path),
                host_key="",
                lock_table=lock_table,
                estimated_hourly_cost=hourly,
                lease_id=lease_id,
                cache_url=str(config.get("cache_url", "")),
            )
            self.state_save(state)
            subprocess.run(
                ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key_path)],
                check=True,
            )
            public_key = key_path.with_suffix(".pub").read_text(encoding="utf-8").strip()
            run_config = {
                "mode": "remote-builder",
                "authorized_key": public_key,
                "session_id": session_id,
                "expires_at": expires_at,
            }
            self.aws(
                "ssm",
                "put-parameter",
                "--name",
                parameter_name,
                "--description",
                f"Ephemeral local Nix builder session {session_id}",
                "--type",
                "SecureString",
                "--key-id",
                str(config["kms_key_id"]),
                "--value",
                json.dumps(run_config, separators=(",", ":")),
            )
            ami_id = self.ssm_value(f"/{self.project}/ami/{system}")
            if not re.fullmatch(r"ami-[0-9a-f]+", ami_id):
                raise NixAwsError(f"AMI for {system} is not ready: {ami_id!r}")
            user_data = "\n".join(
                [
                    "#!/usr/bin/env bash",
                    "set -euo pipefail",
                    deadline_timer(expires_at),
                    f"printf '%s\\n' {shlex.quote(self.region)} > /etc/nix-aws-runner/aws-region",
                    f"printf '%s\\n' {shlex.quote(parameter_name)} > /etc/nix-aws-runner/run-parameter",
                    "systemctl start nix-aws-runner.service",
                ]
            )
            launch_data = {
                "ImageId": ami_id,
                "IamInstanceProfile": {"Name": config["local_instance_profile_name"]},
                "SecurityGroupIds": [config["runner_security_group_id"]],
                "UserData": base64.b64encode(user_data.encode()).decode(),
                "MetadataOptions": {
                    "HttpTokens": "required",
                    "HttpEndpoint": "enabled",
                    "HttpPutResponseHopLimit": 1,
                },
                "InstanceInitiatedShutdownBehavior": "terminate",
                "BlockDeviceMappings": [
                    {
                        "DeviceName": self.root_device(ami_id),
                        "Ebs": {
                            "DeleteOnTermination": True,
                            "Encrypted": True,
                            "VolumeType": "gp3",
                            "VolumeSize": profile.volume_gb,
                            "Iops": profile.iops,
                            "Throughput": profile.throughput,
                        },
                    }
                ],
                "TagSpecifications": [
                    {
                        "ResourceType": resource_type,
                        "Tags": [
                            {"Key": "Name", "Value": f"nix-aws-local-{session_id[:12]}"},
                            {"Key": "ManagedBy", "Value": self.project},
                            {"Key": "Project", "Value": self.project},
                            {"Key": "SessionId", "Value": session_id},
                            {"Key": "ExpiresAt", "Value": str(expires_at)},
                        ],
                    }
                    for resource_type in ("instance", "volume")
                ],
            }
            template = self.aws_json(
                "ec2",
                "create-launch-template",
                "--launch-template-name",
                f"{self.project}-local-{session_id}",
                "--tag-specifications",
                f"ResourceType=launch-template,Tags=[{{Key=ManagedBy,Value={self.project}}},"
                f"{{Key=Project,Value={self.project}}},{{Key=SessionId,Value={session_id}}}]",
                "--launch-template-data",
                json.dumps(launch_data, separators=(",", ":")),
            )
            state.launch_template_id = template["LaunchTemplate"]["LaunchTemplateId"]
            self.state_save(state)
            overrides = [
                {"SubnetId": subnet, "InstanceType": instance_type}
                for subnet in config["runner_subnet_ids"]
                for instance_type in profile.instance_types
            ]
            fleet_config = {
                "Type": "instant",
                "SpotOptions": {
                    "AllocationStrategy": "price-capacity-optimized",
                    "InstanceInterruptionBehavior": "terminate",
                },
                "TargetCapacitySpecification": {
                    "TotalTargetCapacity": 1,
                    "DefaultTargetCapacityType": "spot",
                },
                "LaunchTemplateConfigs": [
                    {
                        "LaunchTemplateSpecification": {
                            "LaunchTemplateId": state.launch_template_id,
                            "Version": "$Latest",
                        },
                        "Overrides": overrides,
                    }
                ],
                "TagSpecifications": [
                    {
                        "ResourceType": "fleet",
                        "Tags": [
                            {"Key": "ManagedBy", "Value": self.project},
                            {"Key": "Project", "Value": self.project},
                            {"Key": "SessionId", "Value": session_id},
                        ],
                    }
                ],
            }
            state.fleet_id, state.instance_id = self.create_spot_fleet(
                fleet_config,
                before_attempt=lambda: self.lease_manager().touch(
                    lock_table, session_id, lease_id, "launching"
                ),
            )
            self.state_save(state)
            self.lease_manager().touch(
                lock_table,
                session_id,
                lease_id,
                "active",
                instance_id=state.instance_id,
                fleet_id=state.fleet_id,
            )
            self.aws("ec2", "wait", "instance-running", "--instance-ids", state.instance_id)
            deadline = time.monotonic() + 900
            ready: dict[str, Any] | None = None
            while time.monotonic() < deadline:
                response = self.aws(
                    "ssm",
                    "get-parameter",
                    "--name",
                    ready_parameter_name,
                    "--query",
                    "Parameter.Value",
                    "--output",
                    "text",
                    check=False,
                )
                if response.returncode == 0:
                    ready = json.loads(response.stdout)
                    break
                time.sleep(10)
            if ready is None:
                raise NixAwsError("remote builder did not become ready within 15 minutes")
            expected_machine = {"x86_64-linux": "x86_64", "aarch64-linux": "aarch64"}[system]
            if ready.get("machine") != expected_machine:
                raise NixAwsError(
                    f"AMI architecture mismatch: expected {expected_machine}, "
                    f"got {ready.get('machine')!r}"
                )
            local_port = self.free_port()
            tunnel_log = self.new_log(f"ssm-{session_id[:8]}")
            tunnel_handle = tunnel_log.open("w", encoding="utf-8")
            tunnel = subprocess.Popen(
                [
                    *self.aws_prefix(),
                    "ssm",
                    "start-session",
                    "--region",
                    self.region,
                    "--target",
                    state.instance_id,
                    "--document-name",
                    "AWS-StartPortForwardingSession",
                    "--parameters",
                    json.dumps({"portNumber": ["22"], "localPortNumber": [str(local_port)]}),
                ],
                stdout=tunnel_handle,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                if tunnel.poll() is not None:
                    raise NixAwsError(f"SSM tunnel exited; inspect {tunnel_log}")
                try:
                    with socket.create_connection(("127.0.0.1", local_port), timeout=1):
                        break
                except OSError:
                    time.sleep(1)
            else:
                raise NixAwsError(f"SSM tunnel did not open; inspect {tunnel_log}")
            state.tunnel_pid = tunnel.pid
            state.local_port = local_port
            state.host_key = str(ready["host_key"])
            self.state_save(state)
            print(
                f"[nix-aws] session {session_id} ready on {state.instance_id}; "
                f"{system}/{profile_name}, expires "
                f"{dt.datetime.fromtimestamp(expires_at, tz=dt.UTC).isoformat()}"
            )
            return state
        except BaseException:
            if tunnel is not None and tunnel.poll() is None:
                tunnel.terminate()
            try:
                if state is not None:
                    self.stop_state(state, quiet=True)
                else:
                    current = self.lease_manager().get(lock_table)
                    if current is not None and current.owner == session_id:
                        self.lock_release(lock_table, session_id, lease_id)
            except (
                LeaseError,
                NixAwsError,
                OSError,
                subprocess.CalledProcessError,
                ValueError,
            ) as cleanup_exc:
                print(
                    f"[nix-aws] interrupted-session cleanup incomplete: {cleanup_exc}; "
                    "the lease was retained if any EC2 resource could still be active",
                    file=sys.stderr,
                )
            raise

    def session_alive(self, state: SessionState) -> bool:
        if state.tunnel_pid <= 0:
            return False
        try:
            os.kill(state.tunnel_pid, 0)
            return state.expires_at > int(time.time())
        except OSError:
            return False

    def builder_nix_config(self, state: SessionState) -> str:
        host_key = urllib.parse.quote(state.host_key, safe="")
        builder_uri = (
            f"ssh-ng://nixremote@127.0.0.1:{state.local_port}?base64-ssh-public-host-key={host_key}"
        )
        jobs = PROFILES[(state.system, state.profile)].vcpus
        negative_ttl = os.environ.get("NIX_AWS_NARINFO_NEGATIVE_TTL", "300")
        lines = [
            f"builders = {builder_uri} {state.system} {state.ssh_key} {jobs} 1 big-parallel,kvm,nixos-test -",
            "builders-use-substitutes = true",
            "max-jobs = 0",
            f"narinfo-cache-negative-ttl = {negative_ttl}",
        ]
        if state.cache_url:
            clean = " ".join([state.cache_url, *self.public_substituters()])
            lines.append("extra-substituters =")
            lines.append(f"substituters = {clean}")
        return "\n".join(lines)

    def session_exec(
        self,
        command: Sequence[str] = (),
        *,
        monitored_build: str | None = None,
        extra_args: Sequence[str] = (),
    ) -> int:
        state = self.state_load()
        if not self.session_alive(state):
            raise NixAwsError("the local SSM tunnel is not running; stop and recreate the session")
        env = os.environ.copy()
        existing = env.get("NIX_CONFIG", "").strip()
        env["NIX_CONFIG"] = "\n".join(filter(None, (existing, self.builder_nix_config(state))))
        keepalive = os.environ.get(
            "NIX_AWS_SSH_OPTS",
            "-o ServerAliveInterval=15 -o ServerAliveCountMax=4 -o TCPKeepAlive=yes",
        )
        env["NIX_SSHOPTS"] = " ".join(filter(None, (env.get("NIX_SSHOPTS", ""), keepalive)))
        if monitored_build is not None:
            vcpus = PROFILES[(state.system, state.profile)].vcpus
            return self.run_monitored_build(monitored_build, extra_args, env, remote_vcpus=vcpus)
        return self.run_logged(command, f"session-{state.session_id[:8]}", env)

    def cleanup_aws_resources(
        self,
        *,
        fleet_id: str,
        instance_id: str,
        launch_template_id: str,
        parameters: Iterable[str],
    ) -> None:
        if fleet_id:
            self.aws(
                "ec2",
                "delete-fleets",
                "--fleet-ids",
                fleet_id,
                "--terminate-instances",
                check=False,
            )
        elif instance_id:
            self.aws("ec2", "terminate-instances", "--instance-ids", instance_id, check=False)
        if launch_template_id:
            self.aws(
                "ec2",
                "delete-launch-template",
                "--launch-template-id",
                launch_template_id,
                check=False,
            )
        for parameter in parameters:
            if parameter:
                self.aws("ssm", "delete-parameter", "--name", parameter, check=False)

    def wait_for_lease_resources_inactive(
        self,
        state: SessionState,
        *,
        timeout_seconds: int = 300,
    ) -> None:
        if state.instance_id and not self.instance_already_gone(state.instance_id):
            self.aws(
                "ec2",
                "wait",
                "instance-terminated",
                "--instance-ids",
                state.instance_id,
                check=False,
            )
        deadline = time.monotonic() + timeout_seconds
        owner = LeaseRecord(
            owner=state.session_id,
            owner_kind="local",
            expires_at=state.expires_at,
            created_at=0,
        )
        while True:
            try:
                resources = self.lease_manager().resources(owner)
            except (LeaseError, subprocess.CalledProcessError) as exc:
                raise NixAwsError(
                    f"could not verify EC2 resources for lease owner {state.session_id}: {exc}"
                ) from exc
            if not resources.active:
                return
            if time.monotonic() >= deadline:
                details = json.dumps(
                    {
                        "instances": list(resources.instances),
                        "fleets": list(resources.fleets),
                    },
                    separators=(",", ":"),
                )
                raise NixAwsError(
                    f"EC2 resources for {state.session_id} remain active after termination: {details}; "
                    "the global lease was retained"
                )
            time.sleep(5)

    def instance_already_gone(self, instance_id: str) -> bool:
        """True when the instance is terminated or absent, so cleanup skips the wait."""
        try:
            states = self.aws_json(
                "ec2",
                "describe-instances",
                "--instance-ids",
                instance_id,
                "--query",
                "Reservations[].Instances[].State.Name",
            )
        except (NixAwsError, subprocess.CalledProcessError):
            return True
        if not isinstance(states, list) or not states:
            return True
        return all(state in ("terminated", "shutting-down") for state in states)

    def terminate_owner_tagged_resources(self, state: SessionState) -> None:
        try:
            resources = self.lease_manager().resources(
                LeaseRecord(
                    owner=state.session_id,
                    owner_kind="local",
                    expires_at=state.expires_at,
                    created_at=0,
                )
            )
        except (LeaseError, subprocess.CalledProcessError) as exc:
            raise NixAwsError(
                f"could not inspect resources owned by {state.session_id}; retaining the lease"
            ) from exc
        for fleet in resources.fleets:
            self.aws(
                "ec2",
                "delete-fleets",
                "--fleet-ids",
                fleet["fleet_id"],
                "--terminate-instances",
                check=False,
            )
        for instance in resources.instances:
            self.aws(
                "ec2",
                "terminate-instances",
                "--instance-ids",
                instance["instance_id"],
                check=False,
            )

    def stop_state(self, state: SessionState, *, quiet: bool = False) -> None:
        with ignore_termination_signals():
            with contextlib.suppress(ProcessLookupError):
                if state.tunnel_pid > 0:
                    os.killpg(state.tunnel_pid, signal.SIGTERM)
            self.terminate_owner_tagged_resources(state)
            self.cleanup_aws_resources(
                fleet_id=state.fleet_id,
                instance_id=state.instance_id,
                launch_template_id=state.launch_template_id,
                parameters=(state.parameter_name, state.ready_parameter_name),
            )
            self.wait_for_lease_resources_inactive(state)
            if state.launch_template_id:
                self.aws(
                    "ec2",
                    "delete-launch-template",
                    "--launch-template-id",
                    state.launch_template_id,
                    check=False,
                )
            ended_at = int(time.time())
            self.put_session_history(state, ended_at)
            self.lock_release(state.lock_table, state.session_id, state.lease_id)
            for path in (
                pathlib.Path(state.ssh_key),
                pathlib.Path(state.ssh_key).with_suffix(".pub"),
            ):
                with contextlib.suppress(FileNotFoundError):
                    path.unlink()
            self.state_remove()
        if not quiet:
            print(f"[nix-aws] stopped session {state.session_id}")

    def session_stop(self, *, quiet: bool = False) -> None:
        self.require_operator_identity()
        state = self.state_load()
        self.stop_state(state, quiet=quiet)

    def session_save(self, *, quiet: bool = False) -> None:
        """Flush completed outputs and clean up while credentials are still valid.

        The remote post-build-hook already publishes each completed derivation,
        so this best-effort pushes the local result closure, then terminates the
        builder and releases the lease before the Vault window expires.
        """
        self.require_operator_identity()
        state = self.state_load()
        result = pathlib.Path("result")
        if result.exists() or result.is_symlink():
            try:
                self.cache_push(["./result"])
            except NixAwsError as exc:
                print(f"[nix-aws] cache flush skipped: {exc}", file=sys.stderr)
        self.stop_state(state, quiet=quiet)
        if not quiet:
            print("[nix-aws] session saved: outputs cached, builder terminated, lease released")

    def job_state_file(self, job_id: str) -> pathlib.Path:
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", job_id):
            raise NixAwsError("Invalid local job ID")
        return self.runtime_dir / f"job-{job_id}.json"

    def job_state_for_client(self, identifier: str) -> dict[str, Any]:
        if not identifier.startswith("arn:"):
            return json.loads(self.job_state_file(identifier).read_text(encoding="utf-8"))
        machine = self.provisioner_config()["build_state_machine_arn"]
        prefix = machine.replace(":stateMachine:", ":execution:", 1) + ":"
        if not identifier.startswith(prefix) or not re.fullmatch(r"[a-zA-Z0-9_-]+", identifier[len(prefix):]):
            raise NixAwsError("Execution ARN does not identify a build in this deployment")
        execution = self.aws_json("stepfunctions", "describe-execution", "--execution-arn", identifier)
        job = json.loads(execution["input"])
        shared = job.get("execution_policy") in {"shared-closure", "shared-worker", "resume-publication"}
        return {
            "job_id": job["job_id"], "execution_arn": identifier, "shared_closure": shared,
            "orchestrated": not shared,
            "status_parameter": f"/{self.project}/jobs/{job['job_id']}/status",
            "execution": execution,
        }

    def resolve_target(self, installable: str) -> tuple[str, str, str]:
        """Return (job_id, drv_path, out_path) content-addressed by the derivation.

        Nix derives the derivation path from every build input, so identical
        inputs always produce the same job id. Re-submitting a target is
        idempotent and deduplicates against an in-flight or cached job.
        """
        drv = subprocess.run(
            ["nix", "eval", "--raw", f"{installable}.drvPath"],
            check=False,
            text=True,
            capture_output=True,
        )
        out = subprocess.run(
            ["nix", "eval", "--raw", f"{installable}.outPath"],
            check=False,
            text=True,
            capture_output=True,
        )
        if drv.returncode != 0 or out.returncode != 0:
            tail = (drv.stderr.strip() or out.stderr.strip())[-500:]
            raise NixAwsError(f"cannot evaluate {installable!r} to a derivation: {tail}")
        drv_path = drv.stdout.strip()
        out_path = out.stdout.strip()
        if not drv_path.startswith("/nix/store/") or not out_path.startswith("/nix/store/"):
            raise NixAwsError(f"{installable!r} did not resolve to a derivation")
        job_id = drv_path.removeprefix("/nix/store/").split("-", 1)[0]
        return job_id, drv_path, out_path

    def job_marker(self, state: dict[str, Any]) -> dict[str, Any]:
        try:
            return json.loads(self.ssm_value(state["status_parameter"]))
        except (NixAwsError, subprocess.CalledProcessError, json.JSONDecodeError, KeyError):
            return {"state": "running"}

    def job_existing(self, job_id: str) -> dict[str, Any] | None:
        """Return an in-flight or completed job for this content-addressed id.

        A local cached record needs no SSM marker. The shared SSM status gives
        cross-machine deduplication while a builder is running or has finished.
        """
        state_file = self.job_state_file(job_id)
        if state_file.exists():
            state = json.loads(state_file.read_text(encoding="utf-8"))
            if state.get("cached") and state.get("cache_verified") and state.get("result_path"):
                return {
                    "job_id": job_id, "state": "completed", "cached": True,
                    "result_path": state["result_path"], "deduplicated": True,
                }
        try:
            marker = json.loads(self.ssm_value(f"/{self.project}/jobs/{job_id}/status"))
        except (NixAwsError, subprocess.CalledProcessError, json.JSONDecodeError):
            return None
        marker_state = marker.get("state")
        if marker_state == "completed" and marker.get("cache_verified") is True and marker.get("result_path"):
            return {
                "job_id": job_id, "state": "completed", "cached": True,
                "result_path": marker["result_path"], "deduplicated": True,
            }
        if marker_state in ("running", "building", "provisioning", "waiting_for_capacity"):
            return {"job_id": job_id, "state": marker_state, "deduplicated": True}
        return None

    def job_record_cached(
        self, job_id: str, system: str, profile_name: str, installable: str, out_path: str
    ) -> str:
        state = {
            "job_id": job_id, "system": system, "profile": profile_name,
            "installable": installable, "result_path": out_path,
            "state": "completed", "cached": True,
            "cache_verified": True,
            "status_parameter": f"/{self.project}/jobs/{job_id}/status",
        }
        state_file = self.job_state_file(job_id)
        state_file.write_text(json.dumps(state, indent=2), encoding="utf-8")
        state_file.chmod(0o600)
        print(json.dumps({
            "job_id": job_id, "state": "completed", "cached": True,
            "result_path": out_path, "deduplicated": True,
        }, indent=2))
        return job_id

    def job_workload(self, profile_name: str) -> str:
        workload = getattr(self.args, "workload", "throughput")
        if workload == "memory-heavy" and profile_name != "large":
            raise NixAwsError("memory-heavy requires --profile large")
        return workload

    def job_start_orchestrated(
        self,
        job_id: str,
        installable: str,
        system: str,
        profile_name: str,
        config: dict[str, Any],
        out_path: str,
        drv_path: str,
        spot_disk: dict[str, int] | None = None,
        build_to_end: bool = False,
        resume: bool = False,
    ) -> str:
        workload = self.job_workload(profile_name)
        state_machine_arn = config.get("build_state_machine_arn")
        if not state_machine_arn:
            raise NixAwsError(
                "the build orchestrator is not deployed yet; use nix-aws job submit "
                "or apply infra/jobs.tf first"
            )
        source_kind, source_ref, job_installable = self.stage_job_source(
            installable, config, job_id
        )
        job_input = {
            "job_id": job_id, "installable": job_installable, "system": system,
            "profile": profile_name, "out_path": out_path, "drv_path": drv_path,
            "source_kind": source_kind, "source_ref": source_ref, "attempts": 0,
            "workload": workload,
            "execution_policy": "aws-spot", "trust_domain": "local-operator",
        }
        if spot_disk is not None:
            job_input["spot_disk"] = spot_disk
        if build_to_end:
            job_input["build_to_end"] = True
        if resume:
            job_input["resume"] = True
        execution = self.aws_json(
            "stepfunctions", "start-execution",
            "--state-machine-arn", str(state_machine_arn),
            "--name", f"{job_id}-{uuid.uuid4().hex[:8]}",
            "--input", json.dumps(job_input, separators=(",", ":")),
        )
        execution_arn = str(execution["executionArn"])
        state = {
            "job_id": job_id, "system": system, "profile": profile_name,
            "installable": job_installable, "out_path": out_path,
            "status_parameter": f"/{self.project}/jobs/{job_id}/status",
            "execution_arn": execution_arn, "orchestrated": True,
        }
        state_file = self.job_state_file(job_id)
        state_file.write_text(json.dumps(state, indent=2), encoding="utf-8")
        state_file.chmod(0o600)
        print(json.dumps({
            "job_id": job_id, "execution_arn": execution_arn, "orchestrated": True,
        }, indent=2))
        return job_id

    def stage_job_source(
        self, installable: str, config: dict[str, Any], job_id: str
    ) -> tuple[str, str, str]:
        """Return (source_kind, source_ref, job_installable) for the remote build.

        A local flake path is tarred (excluding secrets and VCS metadata) and
        staged to the cache bucket staging prefix; a flake reference is fetched
        by the remote directly. Decoupling the build from the SSH tunnel means
        the remote evaluates and builds autonomously and publishes to the cache.
        """
        path_part, _, attr = installable.partition("#")
        candidate = pathlib.Path(path_part) if path_part else pathlib.Path(".")
        if path_part and candidate.exists():
            root = candidate.resolve()
            staging_key = f"staging/{job_id}/src.tar.zst"
            archive = self.runtime_dir / f"job-src-{job_id}.tar.zst"
            subprocess.run(
                [
                    "tar", "--zstd", "-cf", str(archive), "-C", str(root),
                    "--exclude=.git", "--exclude=*.key", "--exclude=*.age",
                    "--exclude=keys", "--exclude=.secrets", "--exclude=credentials.json",
                    "--exclude=result", "--exclude=.deployment", "."
                ],
                check=True,
            )
            self.aws("s3", "cp", str(archive), f"s3://{config['cache_bucket']}/{staging_key}")
            archive.unlink()
            return "s3", staging_key, (f".#{attr}" if attr else ".#")
        return "flake", installable, installable

    def job_submit(
        self, installable: str, system: str, profile_name: str, allow_budget_override: bool
    ) -> str:
        return self._job_submit(
            installable, system, profile_name, allow_budget_override, orchestrated=False
        )

    def job_start(
        self, installable: str, system: str, profile_name: str, allow_budget_override: bool,
        *, spot_disk: dict[str, int] | None = None, build_to_end: bool = False, resume: bool = False,
    ) -> str:
        """Submit to the cloud orchestrator and disconnect (agent-oriented path)."""
        return self._job_submit(
            installable, system, profile_name, allow_budget_override, orchestrated=True, spot_disk=spot_disk,
            build_to_end=build_to_end, resume=resume,
        )

    def job_start_public_git(
        self, installable: str, plan_file: pathlib.Path | None, profile: str, *,
        result_reference: str | None = None,
    ) -> str:
        from .worker_bundle import (
            PUBLIC_INSTALLABLE,
            evaluate_public_git,
            git_plan_bytes,
            size_result,
        )

        match = PUBLIC_INSTALLABLE.fullmatch(installable)
        if not match:
            raise NixAwsError("Shared public Git requires github:OWNER/REPOSITORY/COMMIT#ATTRIBUTE")
        repository, commit, attribute = match.groups()
        self.require_operator_identity()
        config = self.provisioner_config()
        owner, _, repo = repository.partition("/")
        policy = config.get("github_closure_projects", {}).get(repo)
        if owner != config.get("github_owner") or not policy:
            raise NixAwsError("This repository has no configured shared worker policy")
        if plan_file is None:
            plan = evaluate_public_git(repository, commit, attribute, "x86_64-linux")
        else:
            with plan_file.open("rb") as file:
                raw = file.read(8193)
            if not 1 <= len(raw) <= 8192:
                raise NixAwsError("Public Git plan exceeds its size limit")
            plan = json.loads(raw)
            if not isinstance(plan, dict) or (repository, commit, attribute) != tuple(
                plan.get(key) for key in ("repository", "commit", "attribute")
            ):
                raise NixAwsError("Public Git installable does not match the approved plan")
        raw = git_plan_bytes(plan)
        plan = json.loads(raw)
        workload = self.job_workload(profile)
        if result_reference:
            sizing = size_result(result_reference, config["cache_url"], reference=True)
            if sizing["source"] == "unknown":
                raise NixAwsError("Unable to size the reference closure from the project cache")
            exchange_limit = (policy.get("public_git_resources") or {}).get("result_disk_bytes", 2**31)
            required = sizing["suggested_result_disk_bytes"]
            if required > exchange_limit:
                raise NixAwsError(f"Result exchange estimate {required} bytes exceeds the profile limit {exchange_limit} bytes")
            if not sizing["fits_current_publisher"]:
                raise NixAwsError("The estimated closure exceeds the current publisher capacity")
        worker_plan = plan | {"trusted_hosts": sorted(policy["trusted_hosts"]),
                              "expression_sha256": hashlib.sha256(raw).hexdigest()}
        job_id = "op-" + hashlib.sha256(raw + f"{profile}/{workload}".encode()).hexdigest()[:40]
        request = {
            "job_id": job_id, "execution_policy": "shared-closure", "trust_domain": "local-operator",
            "installable": f".#{attribute}", "target": f".#{attribute}", "system": plan["system"],
            "source_kind": "github", "source_ref": f"https://github.com/{repository}.git",
            "commit": commit, "project": policy["project"],
            "ttl_seconds": policy.get("public_git_ttl_seconds") or policy["ttl_seconds"],
            "max_attempts": policy.get("public_git_max_attempts", 2),
            "profile": profile, "workload": workload, "worker_plan": worker_plan,
        }
        if policy.get("public_git_review_seconds") is not None:
            request["review_seconds"] = policy["public_git_review_seconds"]
        if policy.get("public_git_resources") is not None:
            request["resources"] = policy["public_git_resources"]
        response = self.aws_json(
            "stepfunctions", "start-execution", "--state-machine-arn", config["build_state_machine_arn"],
            "--name", f"{job_id}-{uuid.uuid4().hex[:8]}", "--input", json.dumps(request, separators=(",", ":")),
        )
        state = {"job_id": job_id, "execution_arn": response["executionArn"], "shared_closure": True}
        file = self.job_state_file(job_id)
        file.write_text(json.dumps(state), encoding="utf-8")
        file.chmod(0o600)
        print(json.dumps(state, indent=2))
        return job_id

    def _job_submit(
        self,
        installable: str,
        system: str,
        profile_name: str,
        allow_budget_override: bool,
        *,
        orchestrated: bool,
        spot_disk: dict[str, int] | None = None,
        build_to_end: bool = False,
        resume: bool = False,
    ) -> str:
        job_id, _drv_path, out_path = self.resolve_target(installable)
        self.require_operator_identity()
        config = self.provisioner_config()
        cache_url = str(config["cache_url"])
        cached = self.verified_cache_closure(cache_url, out_path)
        if cached:
            return self.job_record_cached(job_id, system, profile_name, installable, out_path)
        if orchestrated:
            legacy = self.job_existing(job_id)
            if legacy and legacy.get("state") in {"running", "building", "provisioning", "waiting_for_capacity"}:
                raise NixAwsError(f"Unscoped job {job_id} is still active. Check its status before resubmitting.")
            identity = [job_id, system, profile_name, self.job_workload(profile_name),
                        "aws-spot", "local-operator"]
            if spot_disk is not None:
                identity.append(spot_disk)
            if build_to_end:
                identity.append("build-to-end")
            if resume:
                identity.append("resume")
            job_id = "op-" + hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:40]
        existing = self.job_existing(job_id)
        if existing is not None and existing.get("state") == "completed":
            # The fresh closure verification above already failed. Never let a
            # stale local/SSM success marker turn that into a cache hit.
            existing = None
        if existing is not None:
            print(json.dumps(existing, indent=2))
            return job_id
        if orchestrated:
            return self.job_start_orchestrated(
                job_id, installable, system, profile_name, config, out_path, _drv_path,
                **({"spot_disk": spot_disk} if spot_disk is not None else {}),
                **({"build_to_end": True} if build_to_end else {}),
                **({"resume": True} if resume else {}),
            )
        if cached is None:
            raise NixAwsError(
                f"The project cache could not be verified for {out_path}, so no builder was started. "
                "Check access to the cache and try again."
            )
        lock_table = str(config["build_lock_table"])
        profile = PROFILES[(system, profile_name)]
        self.budget_preflight(lock_table, system, profile_name, allow_budget_override)
        expires_at = int(time.time()) + profile.ttl_hours * 3600
        # A missing image must fail before this job holds the lease.
        ami_id = self.ssm_value(f"/{self.project}/ami/{system}")
        if not re.fullmatch(r"ami-[0-9a-f]+", ami_id):
            raise NixAwsError(f"AMI for {system} is not ready: {ami_id!r}")
        root_device = self.root_device(ami_id)
        lease_id = self.lock_acquire(lock_table, job_id, expires_at + 900)
        source_kind, source_ref, job_installable = self.stage_job_source(installable, config, job_id)
        parameter_name = f"/{self.project}/jobs/{job_id}/config"
        status_parameter = f"/{self.project}/jobs/{job_id}/status"
        run_config = {
            "mode": "build-job", "job_id": job_id, "installable": job_installable,
            "source_kind": source_kind, "source_ref": source_ref, "system": system,
            "expires_at": expires_at,
            "max_jobs": profile.max_jobs,
            "cores": profile.cores,
            "cache_policy": config.get("build_job_cache_policy"),
        }
        self.aws(
            "ssm", "put-parameter", "--name", parameter_name, "--type", "SecureString",
            "--key-id", str(config["kms_key_id"]),
            "--value", json.dumps(run_config, separators=(",", ":")),
        )
        user_data = "\n".join(
            [
                "#!/usr/bin/env bash",
                "set -euo pipefail",
                deadline_timer(expires_at),
                f"printf '%s\\n' {shlex.quote(self.region)} > /etc/nix-aws-runner/aws-region",
                f"printf '%s\\n' {shlex.quote(parameter_name)} > /etc/nix-aws-runner/run-parameter",
                "systemctl start nix-aws-runner.service",
            ]
        )
        launch_data = {
            "ImageId": ami_id,
            "IamInstanceProfile": {"Name": config["local_instance_profile_name"]},
            "SecurityGroupIds": [config["runner_security_group_id"]],
            "UserData": base64.b64encode(user_data.encode()).decode(),
            "MetadataOptions": {"HttpTokens": "required", "HttpEndpoint": "enabled", "HttpPutResponseHopLimit": 1},
            "InstanceInitiatedShutdownBehavior": "terminate",
            "BlockDeviceMappings": [
                {"DeviceName": root_device, "Ebs": {"DeleteOnTermination": True, "Encrypted": True, "VolumeType": "gp3", "VolumeSize": profile.volume_gb, "Iops": profile.iops, "Throughput": profile.throughput}}
            ],
            "TagSpecifications": [
                {"ResourceType": rt, "Tags": [
                    {"Key": "Name", "Value": f"nix-aws-job-{job_id[:12]}"},
                    {"Key": "ManagedBy", "Value": self.project},
                    {"Key": "Project", "Value": self.project},
                    {"Key": "SessionId", "Value": job_id},
                    {"Key": "ExpiresAt", "Value": str(expires_at)},
                ]}
                for rt in ("instance", "volume")
            ],
        }
        template = self.aws_json(
            "ec2", "create-launch-template",
            "--launch-template-name", f"{self.project}-job-{job_id}",
            "--launch-template-data", json.dumps(launch_data, separators=(",", ":")),
        )
        launch_template_id = template["LaunchTemplate"]["LaunchTemplateId"]
        overrides = [
            {"SubnetId": subnet, "InstanceType": instance_type}
            for subnet in config["runner_subnet_ids"]
            for instance_type in profile.instance_types
        ]
        fleet_config = {
            "Type": "instant",
            "SpotOptions": {"AllocationStrategy": "price-capacity-optimized", "InstanceInterruptionBehavior": "terminate"},
            "TargetCapacitySpecification": {"TotalTargetCapacity": 1, "DefaultTargetCapacityType": "spot"},
            "LaunchTemplateConfigs": [
                {"LaunchTemplateSpecification": {"LaunchTemplateId": launch_template_id, "Version": "$Latest"}, "Overrides": overrides}
            ],
        }
        fleet_id, instance_id = self.create_spot_fleet(
            fleet_config,
            before_attempt=lambda: self.lease_manager().touch(lock_table, job_id, lease_id, "launching"),
        )
        self.lease_manager().touch(lock_table, job_id, lease_id, "active", instance_id=instance_id, fleet_id=fleet_id)
        self.aws(
            "ssm", "put-parameter", "--name", status_parameter, "--type", "String",
            "--overwrite", "--value", json.dumps({
                "state": "building", "job_id": job_id,
                "instance_id": instance_id, "started_at": int(time.time()),
            }, separators=(",", ":")),
        )
        job_state = {
            "job_id": job_id, "system": system, "profile": profile_name,
            "instance_id": instance_id, "fleet_id": fleet_id,
            "launch_template_id": launch_template_id, "parameter_name": parameter_name,
            "status_parameter": status_parameter, "lock_table": lock_table,
            "lease_id": lease_id, "expires_at": expires_at, "installable": job_installable,
        }
        state_file = self.job_state_file(job_id)
        state_file.write_text(json.dumps(job_state, indent=2), encoding="utf-8")
        state_file.chmod(0o600)
        print(json.dumps({"job_id": job_id, "instance_id": instance_id, "status_parameter": status_parameter, "source_kind": source_kind}, indent=2))
        return job_id

    def describe_execution(self, execution_arn: str) -> dict[str, Any]:
        try:
            return self.aws_json(
                "stepfunctions", "describe-execution", "--execution-arn", execution_arn
            )
        except (NixAwsError, subprocess.CalledProcessError):
            return {}

    def execution_status(self, execution_arn: str) -> str:
        return str(self.describe_execution(execution_arn).get("status", ""))

    def job_status(self, job_id: str) -> dict[str, Any]:
        state = self.job_state_for_client(job_id)
        job_id = state.get("job_id", job_id)
        if state.get("shared_closure"):
            execution = state.get("execution") or self.aws_json(
                "stepfunctions", "describe-execution", "--execution-arn", state["execution_arn"],
            )
            status = execution["status"]
            payload = json.loads(execution.get("output") or "{}")
            shared = payload.get("shared_worker", payload)
            if status == "SUCCEEDED" and shared.get("state") == "published":
                return {"job_id": job_id, "state": "completed", "result_path": shared["store_path"],
                        "attempt": shared["attempt"], "cached": shared["attempt"] == 0}
            detail = {}
            phase = None
            try:
                history = self.aws_json(
                    "stepfunctions", "get-execution-history", "--execution-arn", state["execution_arn"],
                    "--reverse-order", "--max-items", "30",
                )
                for event in history.get("events", []):
                    output = event.get("lambdaFunctionSucceededEventDetails", {}).get("output")
                    if output:
                        candidate = json.loads(output)
                        if isinstance(candidate, dict) and isinstance(candidate.get("detail"), dict):
                            detail = candidate["detail"]
                            phase = candidate.get("state")
                            break
            except (NixAwsError, subprocess.CalledProcessError, ValueError):
                pass
            finished = "cancelled" if execution.get("error") == "SharedWorkerCancelled" else "failed"
            return {"job_id": job_id, "state": "running" if status == "RUNNING" else finished,
                    "execution_status": status, "execution_arn": state["execution_arn"],
                    "error": execution.get("error"), **({"worker_state": phase} if phase else {}),
                    **({"worker": detail} if detail else {})}
        if state.get("cached") and state.get("cache_verified") and state.get("result_path"):
            return {
                "job_id": job_id, "state": "completed", "cached": True,
                "result_path": state["result_path"],
            }
        marker = self.job_marker(state)
        if state.get("orchestrated") and state.get("execution_arn"):
            execution = state.get("execution") or self.describe_execution(state["execution_arn"])
            marker = self.orchestrated_status(execution, marker)
        if marker.get("state") == "completed":
            self.record_job_timings(marker, job_id)
        return {"job_id": job_id, **marker}

    @staticmethod
    def orchestrated_status(execution: dict[str, Any], marker: dict[str, Any]) -> dict[str, Any]:
        """Describe one execution. Other runs of the same job share its marker."""
        status = execution.get("status")
        finished = marker.get("state") in ("completed", "failed")
        if status == "RUNNING" and finished:
            return {"state": "running"}
        if status == "SUCCEEDED":
            try:
                payload = json.loads(execution.get("output") or "{}")
            except ValueError:
                payload = {}
            if (
                isinstance(payload, dict)
                and payload.get("state") == "completed"
                and payload.get("cache_verified") is True
                and payload.get("result_path")
            ):
                same = marker.get("state") == "completed" and marker.get("result_path") == payload["result_path"]
                return {
                    **(marker if same else {}),
                    "state": "completed",
                    "cached": bool(
                        payload.get("cached")
                        or payload.get("deduplicated_state") == "completed"
                    ),
                    "cache_verified": True,
                    "result_path": payload["result_path"],
                }
        if status in ("FAILED", "TIMED_OUT", "ABORTED"):
            # Any other error ended the execution before it wrote a marker.
            wrote_marker = execution.get("error") in (None, "BuildFailed", "States.Timeout")
            if wrote_marker and marker.get("state") == "failed":
                return marker
            cause = f": {execution['cause']}" if execution.get("cause") else ""
            return {
                **(marker if wrote_marker and not finished else {}),
                "state": "failed",
                "error": {"kind": "infra", "message": f"orchestrator execution {status}{cause}"},
            }
        return marker

    def job_fetch(self, job_id: str) -> int:
        marker = self.job_status(job_id)
        if marker.get("state") != "completed" or not marker.get("result_path"):
            raise NixAwsError(f"job {job_id} is not completed yet: {marker.get('state')}")
        result_path = str(marker["result_path"])
        cache_url = str(self.provisioner_config()["cache_url"])
        # The check at submission remembers that the path was missing. Ask the cache again.
        status = self.run_logged(
            ["nix", "copy", "--option", "narinfo-cache-negative-ttl", "0", "--from", cache_url, result_path],
            f"job-fetch-{job_id[:8]}",
        )
        if status == 0:
            link = pathlib.Path("result")
            with contextlib.suppress(FileNotFoundError):
                link.unlink()
            link.symlink_to(result_path)
        return status

    def job_cancel(self, job_id: str) -> None:
        state = self.job_state_for_client(job_id)
        job_id = state.get("job_id", job_id)
        if not state.get("execution_arn") or not (state.get("shared_closure") or state.get("orchestrated")):
            raise NixAwsError("Cancellation requires an orchestrated execution")
        self.require_operator_identity()
        execution = state["execution_arn"]
        if self.execution_status(execution) != "RUNNING":
            raise NixAwsError("Cancellation requires a running execution")
        digest = hashlib.sha256(execution.encode()).hexdigest()
        prefix = digest if state.get("shared_closure") else f"{job_id}/{digest}"
        self.aws("ssm", "put-parameter", "--name", f"/{self.project}/jobs/{prefix}/cancel",
                 "--type", "String", "--value", "requested", "--overwrite")
        print(json.dumps({"job_id": job_id, "execution_arn": execution, "state": "cancel_requested"}))

    def job_resume_publication(self, identifier: str) -> None:
        self.require_operator_identity()
        state = self.job_state_for_client(identifier)
        if not state.get("shared_closure"):
            raise NixAwsError("Publication recovery requires a staged shared job")
        original = state["execution_arn"]
        if self.execution_status(original) != "FAILED":
            raise NixAwsError("Publication recovery requires a failed execution")
        source = self.provisioner_config()["build_state_machine_arn"]
        prefix = source.replace(":stateMachine:", ":execution:", 1) + ":"
        if not original.startswith(prefix):
            raise NixAwsError("Execution ARN does not identify a build in this deployment")
        base = "publish-" + hashlib.sha256(original.encode()).hexdigest()[:32]
        # A finished execution keeps its name, so each new recovery gets the next one.
        for attempt in range(1, 21):
            recovery_id = base if attempt == 1 else f"{base}-{attempt}"
            request = {"execution_policy": "resume-publication", "original_execution_id": original,
                       "job_id": recovery_id}
            try:
                response = self.aws_json(
                    "stepfunctions", "start-execution", "--state-machine-arn", source,
                    "--name", recovery_id, "--input", json.dumps(request, separators=(",", ":")),
                )
                break
            except subprocess.CalledProcessError:
                previous = self.describe_execution(prefix + recovery_id)
                if not previous:
                    raise
            if json.loads(previous["input"]) != request:
                raise NixAwsError("Existing publication recovery has different inputs")
            if previous["status"] not in ("FAILED", "TIMED_OUT", "ABORTED"):
                response = previous
                break
        else:
            raise NixAwsError("Publication recovery failed 20 times. Check the publisher before another attempt.")
        print(json.dumps({"job_id": recovery_id, "execution_arn": response["executionArn"]}, indent=2))


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="nix-aws")
    commands = root.add_subparsers(dest="command", required=True)

    build = commands.add_parser("build", help="build locally or on an ephemeral AWS builder")
    build.add_argument("installable")
    build.add_argument("nix_args", nargs=argparse.REMAINDER)
    build.add_argument("--remote", action="store_true")
    build.add_argument("--push", action="store_true")
    build.add_argument(
        "--system", choices=("x86_64-linux", "aarch64-linux"), default="x86_64-linux"
    )
    build.add_argument("--profile", choices=("standard", "large"), default="standard")
    build.add_argument("--allow-budget-override", action="store_true")

    session = commands.add_parser("session", help="manage a reusable AWS builder")
    session_commands = session.add_subparsers(dest="session_command", required=True)
    start = session_commands.add_parser("start")
    start.add_argument(
        "--system", choices=("x86_64-linux", "aarch64-linux"), default="x86_64-linux"
    )
    start.add_argument("--profile", choices=("standard", "large"), default="standard")
    start.add_argument("--allow-budget-override", action="store_true")
    session_commands.add_parser("status")
    session_commands.add_parser("stop")
    session_commands.add_parser("save")
    execute = session_commands.add_parser("exec")
    execute.add_argument("exec_command", nargs=argparse.REMAINDER)

    cache = commands.add_parser("cache")
    cache_commands = cache.add_subparsers(dest="cache_command", required=True)
    push = cache_commands.add_parser(
        "push", help="publish targets and the dependency closure required by the cache"
    )
    push.add_argument(
        "--closure",
        action="store_true",
        help="deprecated; cache push always includes the required dependency closure",
    )
    push.add_argument("targets", nargs="+")

    push_local = cache_commands.add_parser(
        "push-local",
        help="publish locally built outputs that public upstream caches do not serve",
    )
    push_local.add_argument("--since-days", type=int, default=30)
    push_local.add_argument("targets", nargs="*")

    plan_cmd = commands.add_parser(
        "plan", help="estimate cache coverage, build time and remote cost before building"
    )
    sizing = plan_cmd.add_mutually_exclusive_group()
    sizing.add_argument("--result-store-path", help="measure the exact output closure if already available")
    sizing.add_argument("--result-reference", help="estimate result capacity from an existing related closure")
    plan_cmd.add_argument("--result-store", default="local", help="store to query for result size metadata")
    plan_cmd.add_argument("installable")
    plan_cmd.add_argument("nix_args", nargs=argparse.REMAINDER)
    plan_cmd.add_argument(
        "--system", choices=("x86_64-linux", "aarch64-linux"), default="x86_64-linux"
    )
    plan_cmd.add_argument("--profile", choices=("standard", "large"), default="standard")
    plan_cmd.add_argument("--workload", choices=("throughput", "memory-heavy"), default="throughput")
    plan_cmd.add_argument("--worker-snapshot", type=pathlib.Path,
                          help="simulate placement using only this local JSON snapshot")

    worker = commands.add_parser("worker", help="check the local host before onboarding")
    worker_commands = worker.add_subparsers(dest="worker_command", required=True)
    diagnose = worker_commands.add_parser("diagnose", help="report host capabilities as JSON")
    diagnose.add_argument("--workspace", type=pathlib.Path, default=pathlib.Path.cwd())
    diagnose.add_argument("--min-free-gib", type=int, default=0)
    diagnose.add_argument("--endpoint", action="append", default=[], metavar="HTTPS_URL")
    legacy = worker_commands.add_parser("verify-legacy", help="measure limits inside a cgroup v1 worker")
    legacy.add_argument("--cpus", required=True, type=int)
    legacy.add_argument("--memory-mib", required=True, type=int)
    legacy.add_argument("--tasks", required=True, type=int)
    legacy.add_argument("--device", required=True)
    legacy.add_argument("--io-bps", required=True, type=int)
    legacy.add_argument("--paused-guest-mib", type=int)
    legacy_build = worker_commands.add_parser("build-contained", help="run a pinned offline job in a v1 container")
    legacy_build.add_argument("--request", required=True, type=pathlib.Path)
    legacy_build.add_argument("--lease-file", type=pathlib.Path)
    legacy_build.add_argument("--outcome-file", type=pathlib.Path, help="write the supervisor's terminal status")
    legacy_build.add_argument("--worker-plan", type=pathlib.Path)
    legacy_build.add_argument("--closure-inputs", type=pathlib.Path)
    legacy_build.add_argument("--https-proxy", type=pathlib.Path,
                              help="connect the public Git guest to a leased Unix HTTPS proxy")
    cache_policy = legacy_build.add_mutually_exclusive_group()
    cache_policy.add_argument("--compiler-cache-policy", type=pathlib.Path,
                              help="private operator policy for a preallocated compiler cache volume")
    cache_policy.add_argument("--compiler-cache-policy-dir", type=pathlib.Path,
                              help="require the local policy named by the approved plan's SHA-256")
    prepare_offline = worker_commands.add_parser("prepare-offline", help="export a pinned Git target's offline inputs")
    prepare_offline.add_argument("--repository", required=True, type=pathlib.Path)
    prepare_offline.add_argument("--commit", required=True)
    prepare_offline.add_argument("--attribute", required=True)
    prepare_offline.add_argument("--system", choices=("x86_64-linux", "aarch64-linux"), required=True)
    prepare_offline.add_argument("--destination", required=True, type=pathlib.Path)
    prepare_offline.add_argument("--max-input-bytes", type=int, default=512 * 2**20)
    prepare_offline.add_argument("--cache")
    prepare_offline.add_argument("--cache-public-key", type=pathlib.Path)
    inspect_offline = worker_commands.add_parser("inspect-offline", help="measure the input set against pilot limits")
    size_result = worker_commands.add_parser("size-result", help="size a realized or comparable closure without building")
    size_result.add_argument("store_path")
    size_result.add_argument("--store", default="local")
    size_result.add_argument("--reference", action="store_true", help="treat metadata as an estimate for a related build")
    inspect_offline.add_argument("--repository", required=True, type=pathlib.Path)
    inspect_offline.add_argument("--commit", required=True)
    inspect_offline.add_argument("--attribute", required=True)
    inspect_offline.add_argument("--system", choices=("x86_64-linux", "aarch64-linux"), required=True)
    prepare_git = worker_commands.add_parser("prepare-public-git", help="pin a public GitHub target without an input export")
    prepare_git.add_argument("--repository", required=True)
    prepare_git.add_argument("--commit", required=True)
    prepare_git.add_argument("--attribute", required=True)
    prepare_git.add_argument("--destination", required=True, type=pathlib.Path)
    stage_offline = worker_commands.add_parser("stage-offline", help="approve an evaluated offline closure in private S3")
    stage_offline.add_argument("--bundle", type=pathlib.Path, required=True)
    stage_offline.add_argument("--repository-id", required=True)
    stage_offline.add_argument("--profile", choices=("standard", "large"), default="standard")
    stage_offline.add_argument("--workload", choices=("throughput", "memory-heavy"), default="throughput")
    stage_offline.add_argument("--bucket", required=True)
    stage_offline.add_argument("--account", required=True)
    stage_offline.add_argument("--aws-region", required=True)
    contained_lease = worker_commands.add_parser("serve-contained-lease",
                                               help="hold and stage one contained build lease")
    contained_lease.add_argument("--credential", required=True, type=pathlib.Path)
    contained_lease.add_argument("--job", help="limit pickup to one approved job")
    contained_lease.add_argument("--control", required=True, type=pathlib.Path)
    contained_lease.add_argument("--nar", required=True, type=pathlib.Path)
    contained_lease.add_argument("--wait", required=True, type=float)
    contained_lease.add_argument("--idle-wait", type=float,
                                 help="wait this long for any approved job without shortening its window")
    contained_lease.add_argument("--console", type=pathlib.Path, help="read the guest's bounded progress log")
    contained_lease.add_argument("--capacity", type=pathlib.Path, help="operator-verified worker profile")
    contained_lease.add_argument("--recover-expired", action="store_true",
                                 help="confirm expired cleanup after the host supervisor proves inactivity")
    lease_source = contained_lease.add_mutually_exclusive_group()
    lease_source.add_argument("--worker-plan", type=pathlib.Path)
    lease_source.add_argument("--public-git", action="store_true", help="accept a public Git plan from the lease")
    enroll = worker_commands.add_parser("enroll", help="redeem a central invitation from stdin")
    enroll.add_argument("--endpoint", required=True)
    enroll.add_argument("--host", required=True)
    enroll.add_argument("--credential", required=True, type=pathlib.Path)
    for action in ("invite-local", "redeem-local"):
        invitation = worker_commands.add_parser(action, help="exercise the local onboarding ledger")
        invitation.add_argument("--ledger", type=pathlib.Path, required=True)
        invitation.add_argument("--host", required=True, metavar="HOST_ID")

    advise = commands.add_parser("advise", help="compare local, own-worker, Spot and On-Demand builds")
    advise.add_argument("installable")
    advise.add_argument("--system", choices=("x86_64-linux", "aarch64-linux"), default="x86_64-linux")
    advise.add_argument("--similar", action="append", default=[], metavar="NAME=HYDRA_JOB",
                        help="use the Hydra timing of a comparable package")
    advise.add_argument("--prefer", choices=("cost", "time"), default="cost")
    advise.add_argument("--local-hours", type=float, default=2,
                        help="longest build to suggest for this computer")
    advise.add_argument("--workers", type=pathlib.Path, help="private JSON list of own workers")
    advise.add_argument("--check", action="store_true",
                        help="then build the earlier steps here and run unpack, patch and configure of large builds")
    advise.add_argument("--json", action="store_true")

    job = commands.add_parser("job", help="autonomous remote build job decoupled from the SSH tunnel")
    job_commands = job.add_subparsers(dest="job_command", required=True)
    job_submit = job_commands.add_parser("submit")
    job_submit.add_argument("installable")
    job_submit.add_argument("--system", choices=("x86_64-linux", "aarch64-linux"), default="x86_64-linux")
    job_submit.add_argument("--profile", choices=("standard", "large"), default="standard")
    job_submit.add_argument("--allow-budget-override", action="store_true")
    job_start = job_commands.add_parser(
        "start", help="submit to the cloud orchestrator and disconnect"
    )
    job_start.add_argument("installable")
    job_start.add_argument(
        "--system", choices=("x86_64-linux", "aarch64-linux"), default="x86_64-linux"
    )
    job_start.add_argument("--profile", choices=("standard", "large"), default="standard")
    job_start.add_argument("--workload", choices=("throughput", "memory-heavy"), default="throughput")
    job_start.add_argument("--allow-budget-override", action="store_true")
    shared_job = job_start.add_mutually_exclusive_group()
    shared_job.add_argument("--shared-public-git", action="store_true",
                           help="evaluate an exact public Git commit and submit only to shared workers")
    shared_job.add_argument("--public-git-plan", type=pathlib.Path,
                           help="submit an evaluator-pinned public Git target to the shared worker route only")
    job_start.add_argument("--result-reference",
                           help="check the shared result exchange and publisher using a related cached output")
    job_start.add_argument("--spot-disk", type=pathlib.Path,
                           help="approved JSON workspace_gib, result_gib and max_ebs_gib for EC2")
    job_start.add_argument("--build-to-end", action="store_true",
                           help="authorize one measured EC2 disk retry within the approved limits")
    job_start.add_argument("--resume", action="store_true",
                           help="x86_64 only: keep the build through a Spot interruption in a guest "
                                "with a second EBS volume")
    job_status = job_commands.add_parser("status")
    job_status.add_argument("job_id", help="local job ID or execution ARN")
    job_cancel = job_commands.add_parser("cancel", help="request an orchestrated job to stop and release its worker")
    job_cancel.add_argument("job_id", help="local job ID or execution ARN")
    job_fetch = job_commands.add_parser("fetch")
    job_fetch.add_argument("job_id", help="local job ID or execution ARN")
    job_consume = job_commands.add_parser(
        "consume", help="substitute a completed job result into the local store"
    )
    job_consume.add_argument("job_id", help="local job ID or execution ARN")
    job_resume = job_commands.add_parser("resume-publication", help="verify and publish a staged shared result")
    job_resume.add_argument("execution_arn", help="failed shared build execution ARN")

    logs = commands.add_parser("logs")
    log_commands = logs.add_subparsers(dest="logs_command", required=True)
    log_commands.add_parser("list")
    tail = log_commands.add_parser("tail")
    tail.add_argument("path", nargs="?")
    show = log_commands.add_parser("show")
    show.add_argument("path", nargs="?")

    cost = commands.add_parser("cost")
    cost_commands = cost.add_subparsers(dest="cost_command", required=True)
    estimate = cost_commands.add_parser("estimate")
    estimate.add_argument(
        "--system", choices=("x86_64-linux", "aarch64-linux"), default="x86_64-linux"
    )
    estimate.add_argument("--profile", choices=("standard", "large"), default="standard")
    cost_commands.add_parser("status")

    lease = commands.add_parser("lease", help="inspect or safely recover the global build lease")
    lease_commands = lease.add_subparsers(dest="lease_command", required=True)
    lease_commands.add_parser("status")
    release = lease_commands.add_parser("release")
    release.add_argument(
        "--force",
        action="store_true",
        help="release only after DynamoDB and EC2 prove the lease is recoverable",
    )
    return root


def latest_log(app: App) -> pathlib.Path:
    logs = sorted(
        (path for path in app.logs_dir.iterdir() if path.is_file()),
        key=lambda path: path.stat().st_mtime,
    )
    if not logs:
        raise NixAwsError("no nix-aws logs exist")
    return logs[-1]


def run_advise(args: argparse.Namespace) -> int:
    """Compare build routes with public data. This needs no AWS credentials."""
    from .advisor import advise, render

    similar = dict(item.split("=", 1) for item in args.similar if "=" in item)
    if len(similar) != len(args.similar):
        raise NixAwsError("--similar expects NAME=HYDRA_JOB")
    state = pathlib.Path(os.environ.get("XDG_STATE_HOME", pathlib.Path.home() / ".local/state")) / "nix-aws"
    config = pathlib.Path(os.environ.get("XDG_CONFIG_HOME", pathlib.Path.home() / ".config")) / "nix-aws"
    report = advise(
        args.installable, args.system, state=state, workers=args.workers or config / "workers.json",
        profiles=PROFILES, region=os.environ.get("NIX_AWS_REGION", "eu-central-1"), caches=UPSTREAM_CACHES,
        parse_dry_run=App.parse_dry_run, similar=similar, prefer=args.prefer, local_hours=args.local_hours,
    )
    print(json.dumps(report, indent=2) if args.json else render(report))
    if not args.check:
        return 0
    work = report["work"]
    return check_before_paying(work["check_first"], work["probe"], args.system, UPSTREAM_CACHES)


# Longest run of one derivation during --check. An early step is expected to be short.
CHECK_STEP_SECONDS = 15 * 60
CHECK_PROBE_SECONDS = 30 * 60


def planned_builds(dry_run: str) -> list[str]:
    return App.parse_dry_run(dry_run)[0]


def check_before_paying(steps: list[str], probes: list[str], system: str, caches: dict) -> int:
    """Build the earlier steps here, then run the first phases of each large derivation."""
    from .advisor import describe, package_name, probe, probe_spec

    if not steps and not probes:
        return 0
    settings = json.loads(subprocess.run(
        ["nix", "--extra-experimental-features", "nix-command", "config", "show", "--json"],
        check=True, capture_output=True, text=True, timeout=30,
    ).stdout)
    if system not in (settings["system"]["value"], *settings["extra-platforms"]["value"]):
        print(f"[nix-aws] --check cannot run {system} builds on this computer", file=sys.stderr)
        return 1
    if settings["sandbox"]["value"] not in (True, "true"):
        print("[nix-aws] --check runs code from the target, so it needs sandbox = true", file=sys.stderr)
        return 1
    # The same caches as the analysis. Without them a download could turn into a build here.
    options = ["--option", "extra-substituters", " ".join(caches["substituters"]),
               "--option", "extra-trusted-public-keys", " ".join(caches["trusted_public_keys"]),
               "--option", "sandbox-fallback", "false", "--option", "builders", ""]
    if steps:
        command = ["nix", "--extra-experimental-features", "nix-command", "build", "--no-link", "--keep-going",
                   *(f"{drv}^*" for drv in steps), *options]
        dry = subprocess.run([*command, "--dry-run"], check=False, capture_output=True, text=True)
        unplanned = sorted({package_name(drv) for drv in set(planned_builds(dry.stdout + dry.stderr)) - set(steps)})
        if dry.returncode or unplanned:
            reason = f"it would also build {', '.join(unplanned)}" if unplanned else dry.stderr.strip()[-500:]
            print(f"[nix-aws] not checked: {reason}", file=sys.stderr)
            return 1
        print(f"[nix-aws] checking {len(steps)} earlier steps on this computer", file=sys.stderr)
        status = subprocess.run([*command, "--option", "timeout", str(CHECK_STEP_SECONDS)], check=False).returncode
        if status:
            return status
    failed = 0
    derivations = describe(probes)
    for drv in probes:
        name, spec = package_name(drv), probe_spec(derivations[drv])
        if spec is None:
            print(f"[nix-aws] {name} was not checked: stdenv does not drive its phases", file=sys.stderr)
            continue
        print(f"[nix-aws] running unpack, patch and configure of {name}", file=sys.stderr)
        failed = probe(spec, [*options, "--option", "timeout", str(CHECK_PROBE_SECONDS)], planned_builds) or failed
    return failed


def run(args: argparse.Namespace) -> int:
    if args.command == "plan" and getattr(args, "worker_snapshot", None) is not None:
        from .worker_plan import plan_snapshot

        print(json.dumps(plan_snapshot(args.worker_snapshot, args.system), indent=2))
        return 0
    if args.command == "worker":
        if args.worker_command == "prepare-public-git":
            from .worker_bundle import prepare_public_git

            print(json.dumps(prepare_public_git(args.repository, args.commit, args.attribute, "x86_64-linux",
                                               args.destination), indent=2))
            return 0
        if args.worker_command == "stage-offline":
            from .worker_bundle import stage_approved_inputs

            key = stage_approved_inputs(args.bundle, args.repository_id, args.profile, args.workload,
                                        args.bucket, args.account, args.aws_region)
            print(json.dumps({"approval_key": key}))
            return 0
        if args.worker_command == "size-result":
            from .worker_bundle import size_result

            print(json.dumps(size_result(args.store_path, args.store, reference=args.reference), indent=2))
            return 0
        if args.worker_command == "inspect-offline":
            from .worker_bundle import inspect_offline_inputs

            report = inspect_offline_inputs(args.repository, args.commit, args.attribute, args.system)
            print(json.dumps(report, indent=2))
            return 1 if report["blockers"] else 0
        if args.worker_command == "prepare-offline":
            from .worker_bundle import prepare_inputs

            cache_probe = None
            if bool(args.cache) != bool(args.cache_public_key):
                raise NixAwsError("Cache reuse requires both --cache and --cache-public-key")
            if args.cache:
                from .worker_publish import has_verified_closure

                public_key = args.cache_public_key.read_text().strip()

                def cache_probe(path: str) -> bool:
                    return has_verified_closure(args.cache, path, public_key)

            report = prepare_inputs(args.repository, args.commit, args.attribute, args.system,
                                    args.destination, args.max_input_bytes, cache_probe=cache_probe)
            print(json.dumps(report, indent=2))
            return 0
        if args.worker_command == "serve-contained-lease":
            from .worker_client import WorkerClient, run_contained_lease

            credential = json.loads(args.credential.read_text())
            client = WorkerClient.from_endpoint(credential["endpoint"], credential["host"], credential["token"])
            plan = json.loads(args.worker_plan.read_text()) if args.worker_plan else None
            result = run_contained_lease(client, args.job, args.control, args.nar,
                                         wait_seconds=args.wait, worker_plan=plan, public_git=args.public_git,
                                         console=args.console,
                                         capacity=json.loads(args.capacity.read_text()) if args.capacity else None,
                                         recover_expired=args.recover_expired, idle_seconds=args.idle_wait)
            print(json.dumps(result, indent=2))
            if result["state"] == "queued":
                return 75
            if args.idle_wait is not None and result["state"] == "no_assignment":
                return 0
            return 0 if (result["state"] == "staged" or result.get("previous_state") == "staged") else 1
        if args.worker_command == "enroll":
            from .worker_client import enroll_worker

            print(json.dumps(enroll_worker(args.endpoint, args.host, args.credential,
                                          sys.stdin.readline(128).strip())))
            return 0
        if args.worker_command == "build-contained":
            from .worker_legacy import run_contained_offline
            from .worker_vm import OfflineBuild, VmLimits

            request = json.loads(args.request.read_text())
            output = request["output"]
            compiler_cache_policy = args.compiler_cache_policy
            public_git = args.https_proxy is not None
            closure = args.closure_inputs is not None or public_git
            if closure:
                if args.worker_plan is None or args.lease_file is None:
                    raise NixAwsError("Closure builds require an approved plan and a coordinator lease")
                plan = args.worker_plan.read_bytes()
                if (hashlib.sha256(plan).hexdigest() != request["expression_sha256"]
                        or json.loads(plan)["store_path"] != output["store_path"]):
                    raise NixAwsError("The offline request does not match the approved closure plan")
                if args.compiler_cache_policy_dir is not None:
                    compiler_cache_policy = args.compiler_cache_policy_dir / f"{request['expression_sha256']}.json"
            elif args.worker_plan is not None:
                plan = json.loads(args.worker_plan.read_text())
                if (args.lease_file is None or request["expression_sha256"] != plan["expression_sha256"]
                        or output["store_path"] != plan["store_path"]):
                    raise NixAwsError("The offline request does not match the approved worker plan")
            if args.compiler_cache_policy_dir is not None and not closure:
                raise NixAwsError("Automatic compiler cache selection requires an approved closure")
            build = OfflineBuild(pathlib.Path(request["expression"]), request["expression_sha256"],
                                 pathlib.Path(output["nar"]), output["max_bytes"], output["store_path"],
                                 inputs=args.closure_inputs, public_git=public_git,
                                 cache_policy=request.get("cache_policy") if public_git else None)
            report = run_contained_offline(
                pathlib.Path(request["image"]), request["image_sha256"],
                pathlib.Path(request["workspace"]), VmLimits(**request["limits"]), request["device"],
                request["guest_memory_mib"], request["minimum_available_mib"], build,
                lease_file=args.lease_file, compiler_cache_policy=compiler_cache_policy, https_proxy=args.https_proxy,
                disk_bytes=request.get("guest_disk_bytes"),
                console_log=pathlib.Path(request["console_log"]) if "console_log" in request else None,
                outcome_file=args.outcome_file,
            )
            print(json.dumps(report, indent=2))
            return 0
        if args.worker_command == "verify-legacy":
            from .worker_legacy import probe_locked_kvm, verify_v1_limits

            report = verify_v1_limits(cpus=args.cpus, memory_bytes=args.memory_mib * 2**20,
                                      tasks=args.tasks, device=args.device, io_bps=args.io_bps)
            if args.paused_guest_mib is not None:
                report.update(probe_locked_kvm(args.paused_guest_mib, report["memory_bytes"]))
            print(json.dumps(report, indent=2))
            return 0
        from .worker_onboarding import create_invitation, diagnose, redeem_invitation

        if args.worker_command == "invite-local":
            if not args.host.strip():
                raise NixAwsError("--host must be non-empty")
            print(json.dumps({"ticket": create_invitation(args.ledger, args.host)}))
            return 0
        if args.worker_command == "redeem-local":
            accepted = redeem_invitation(args.ledger, args.host, sys.stdin.readline().strip())
            print(json.dumps({"accepted": accepted, "mode": "observe"}))
            return 0 if accepted else 1

        if args.min_free_gib < 0:
            raise NixAwsError("--min-free-gib must be non-negative")
        print(json.dumps(diagnose(args.workspace, args.endpoint, min_free_gib=args.min_free_gib),
                         indent=2))
        return 0
    if args.command == "advise":
        return run_advise(args)
    app = App(args)
    if args.command == "build":
        if args.remote and args.push:
            raise NixAwsError(
                "remote builders publish automatically; --push is only for local builds"
            )
        if args.remote:
            app.session_start(args.system, args.profile, args.allow_budget_override)
            try:
                status = app.session_exec(
                    monitored_build=args.installable, extra_args=args.nix_args
                )
            finally:
                app.session_stop(quiet=True)
            return status
        status = app.run_monitored_build(args.installable, args.nix_args)
        if status == 0 and args.push:
            outputs = app.locally_built_outputs()
            if outputs:
                app.cache_push(outputs)
            else:
                print("[nix-aws] no local build outputs; nothing to publish")
        return status
    if args.command == "session":
        if args.session_command == "start":
            app.session_start(args.system, args.profile, args.allow_budget_override)
            return 0
        if args.session_command == "stop":
            app.session_stop()
            return 0
        if args.session_command == "save":
            app.session_save()
            return 0
        if args.session_command == "status":
            state = app.state_load()
            payload = asdict(state) | {"alive": app.session_alive(state)}
            print(json.dumps(payload, indent=2))
            return 0
        command = args.exec_command
        if command and command[0] == "--":
            command = command[1:]
        if not command:
            raise NixAwsError("session exec requires a command after --")
        return app.session_exec(command)
    if args.command == "cache":
        if args.cache_command == "push-local":
            app.cache_push_local(args.since_days, args.targets)
        else:
            app.cache_push(args.targets)
        return 0
    if args.command == "plan":
        result = app.plan(args.installable, args.system, args.profile, args.nix_args)
        if result_path := args.result_store_path or args.result_reference:
            from .worker_bundle import size_result

            result["result_capacity"] = size_result(result_path, args.result_store, reference=bool(args.result_reference))
        else:
            result["result_capacity"] = {"source": "unknown", "note": "No realized or comparable closure was supplied"}
        print(json.dumps(result, indent=2))
        return 0
    if args.command == "job":
        if args.job_command == "submit":
            app.job_submit(args.installable, args.system, args.profile, args.allow_budget_override)
            return 0
        if args.job_command == "start":
            if args.shared_public_git or args.public_git_plan is not None:
                if (args.system != "x86_64-linux" or args.allow_budget_override or args.spot_disk
                        or args.build_to_end or args.resume):
                    raise NixAwsError("Public Git shared jobs require x86_64 and have no EC2 fallback")
                app.job_start_public_git(args.installable, args.public_git_plan, args.profile,
                                         result_reference=args.result_reference)
            else:
                if args.result_reference:
                    raise NixAwsError("--result-reference requires the shared public Git route")
                options = {}
                if args.spot_disk:
                    sizing = json.loads(args.spot_disk.read_text())
                    if (not isinstance(sizing, dict) or set(sizing) != {"workspace_gib", "result_gib", "max_ebs_gib"}
                            or any(type(value) is not int or not 1 <= value <= 1024 for value in sizing.values())):
                        raise NixAwsError("Invalid EC2 disk envelope")
                    demand = sizing["workspace_gib"] + 2 * sizing["result_gib"] + 16
                    if max(demand, PROFILES[(args.system, args.profile)].volume_gb) > sizing["max_ebs_gib"]:
                        raise NixAwsError("EC2 disk demand exceeds the approved maximum")
                    options["spot_disk"] = sizing
                if args.build_to_end:
                    if not args.spot_disk:
                        raise NixAwsError("--build-to-end requires an approved --spot-disk envelope")
                    options["build_to_end"] = True
                if args.resume:
                    if args.system != "x86_64-linux" or args.workload != "throughput" or args.build_to_end:
                        raise NixAwsError("--resume requires x86_64-linux, the throughput workload "
                                          "and no --build-to-end")
                    options["resume"] = True
                app.job_start(args.installable, args.system, args.profile, args.allow_budget_override, **options)
            return 0
        if args.job_command == "status":
            print(json.dumps(app.job_status(args.job_id), indent=2))
            return 0
        if args.job_command == "cancel":
            app.job_cancel(args.job_id)
            return 0
        if args.job_command == "resume-publication":
            app.job_resume_publication(args.execution_arn)
            return 0
        return app.job_fetch(args.job_id)
    if args.command == "logs":
        if args.logs_command == "list":
            for path in sorted(app.logs_dir.iterdir()):
                if path.is_file():
                    print(path)
            return 0
        path = pathlib.Path(args.path) if args.path else latest_log(app)
        if args.logs_command == "show":
            return subprocess.run(["less", "+G", str(path)], check=False).returncode
        return subprocess.run(["tail", "-F", str(path)], check=False).returncode
    if args.command == "cost":
        app.require_operator_identity()
        config = app.provisioner_config()
        if args.cost_command == "estimate":
            low, high = app.estimate(args.system, args.profile)
            profile = PROFILES[(args.system, args.profile)]
            print(
                json.dumps(
                    {
                        "system": args.system,
                        "profile": args.profile,
                        "hourly_usd": {"low": round(low, 4), "high": round(high, 4)},
                        "ttl_hours": profile.ttl_hours,
                        "ttl_upper_usd": round(high * profile.ttl_hours, 2),
                    },
                    indent=2,
                )
            )
            return 0
        table = str(config["build_lock_table"])
        sessions = app.monthly_estimate(table)
        report = {
            "recorded_month_usd": None,
            "sessions_usd": round(sessions, 2),
            "reserved_usd": None,
            "orchestrator_ledger_read": False,
            "soft_ceiling_usd": float(os.environ.get("NIX_AWS_MONTHLY_BUDGET_USD", str(DEFAULT_BUDGET))),
        }
        try:
            ledger = app.orchestrated_month()
            # Sessions are recorded separately and never enter the ledger.
            report.update(recorded_month_usd=round(sessions + ledger["spent"], 2),
                          reserved_usd=round(ledger["reserved"], 2), orchestrator_ledger_read=True)
        except NixAwsError as exc:
            report["unknown_reason"] = str(exc)
        print(json.dumps(report, indent=2))
        return 0
    if args.command == "lease":
        app.require_operator_identity()
        table = str(app.provisioner_config()["build_lock_table"])
        manager = app.lease_manager()
        if args.lease_command == "status":
            print(json.dumps(manager.inspect(table).as_dict(), indent=2))
            return 0
        if not args.force:
            raise NixAwsError(
                "lease release requires --force; it still refuses active or recently provisioning owners"
            )
        try:
            previous = manager.force_release(table)
        except LeaseError as exc:
            raise NixAwsError(str(exc)) from exc
        if previous.lease is None:
            print("[nix-aws] global lease is already free")
        else:
            print(
                f"[nix-aws] released {previous.state} lease owned by "
                f"{previous.lease.owner} after confirming no active EC2 instance or fleet"
            )
        return 0
    raise NixAwsError("unknown command")


def failure_message(exc: BaseException) -> str:
    """Include the reason printed by a failed command, which its exception omits."""
    stderr = getattr(exc, "stderr", None)
    if isinstance(exc, subprocess.CalledProcessError) and isinstance(stderr, str) and stderr.strip():
        return f"{exc}\n{stderr.strip()[-2000:]}"
    return str(exc)


def main(argv: Sequence[str] | None = None) -> int:
    args = parser().parse_args(argv)
    for required in ("nix", "nom"):
        if args.command == "build" and shutil.which(required) is None:
            print(f"nix-aws: required executable not found: {required}", file=sys.stderr)
            return 127
    previous_handlers = {
        signum: signal.getsignal(signum) for signum in (signal.SIGINT, signal.SIGTERM)
    }

    def terminate(signum: int, _frame: Any) -> None:
        raise SignalExit(signum)

    for signum in previous_handlers:
        signal.signal(signum, terminate)
    try:
        return run(args)
    except SignalExit as exc:
        print(
            f"nix-aws: received {signal.Signals(exc.signum).name}; cleanup completed or the "
            "lease was retained for safety",
            file=sys.stderr,
        )
        return 128 + exc.signum
    except (LeaseError, NixAwsError, subprocess.SubprocessError, KeyError, ValueError, OSError) as exc:
        print(f"nix-aws: {failure_message(exc)}", file=sys.stderr)
        return 1
    finally:
        for signum, handler in previous_handlers.items():
            signal.signal(signum, handler)


if __name__ == "__main__":
    raise SystemExit(main())
