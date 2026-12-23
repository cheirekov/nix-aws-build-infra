from __future__ import annotations

import argparse
import base64
import io
import itertools
import json
import os
import pathlib
import shutil
import subprocess

import pytest

from nix_aws import cli
from nix_aws.cli import PROFILES, App, NixAwsError, SessionState, SignalExit, parser, run


def test_all_profiles_have_twelve_capacity_pools() -> None:
    for profile in PROFILES.values():
        assert len(profile.instance_types) == 4
        assert profile.ttl_hours <= 10
        assert profile.iops >= 3000


def test_build_defaults_to_local_standard_x86() -> None:
    args = parser().parse_args(["build", ".#fixture"])
    assert args.remote is False
    assert args.push is False
    assert args.system == "x86_64-linux"
    assert args.profile == "standard"


def test_remote_arm_arguments() -> None:
    args = parser().parse_args(
        ["build", "--remote", "--system", "aarch64-linux", "--profile", "large", ".#x"]
    )
    assert args.remote is True
    assert args.system == "aarch64-linux"
    assert args.profile == "large"


@pytest.mark.parametrize(("mode", "profile_args"), [
    ("sso", ["--profile", "example"]),
    ("vault", []),
])
def test_aws_cli_uses_the_selected_credential_source(tmp_path, monkeypatch, mode, profile_args):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("NIX_AWS_PROFILE", "example")
    monkeypatch.setenv("NIX_AWS_AUTH_MODE", mode)
    monkeypatch.setenv("NIX_AWS_REGION", "eu-central-1")
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda command, **kwargs: calls.append(command))
    App(argparse.Namespace()).aws("sts", "get-caller-identity")
    assert calls == [["aws", *profile_args, "sts", "get-caller-identity", "--region", "eu-central-1"]]


def test_state_round_trip(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    app = App(argparse.Namespace())
    state = SessionState(
        session_id="abc",
        system="x86_64-linux",
        profile="standard",
        started_at="2026-08-24T00:00:00+00:00",
        expires_at=2_000_000_000,
        instance_id="i-abc",
        fleet_id="fleet-abc",
        launch_template_id="lt-abc",
        parameter_name="/config",
        ready_parameter_name="/ready",
        tunnel_pid=os.getpid(),
        local_port=12345,
        ssh_key="/tmp/key",
        host_key="AAAA",
        lock_table="locks",
        estimated_hourly_cost=0.5,
    )
    app.state_save(state)
    assert app.state_load() == state
    assert json.loads(app.state_file.read_text())["session_id"] == "abc"


def test_log_files_are_private(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    app = App(argparse.Namespace())

    previous_umask = os.umask(0o002)
    try:
        log_path = app.new_log("fixture")
    finally:
        os.umask(previous_umask)

    assert log_path.stat().st_mode & 0o777 == 0o600


def test_resolve_store_path_rejects_non_store_path(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    app = App(argparse.Namespace())
    ordinary = tmp_path / "ordinary"
    ordinary.write_text("x")
    with pytest.raises(NixAwsError, match="does not resolve"):
        app.resolve_store_paths([str(ordinary)])


def test_operator_identity_rejects_long_lived_admin(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    app = App(argparse.Namespace())
    monkeypatch.setattr(
        app,
        "aws_json",
        lambda *_args: {
            "Account": "123456789012",
            "Arn": "arn:aws:iam::123456789012:user/administrator",
        },
    )

    with pytest.raises(NixAwsError, match="Refusing AWS mutation"):
        app.require_operator_identity()


def test_cleanup_targets_only_session_resources(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    app = App(argparse.Namespace())
    calls: list[tuple[str, ...]] = []

    def record(*arguments: str, **_kwargs: object) -> None:
        calls.append(arguments)

    monkeypatch.setattr(app, "aws", record)
    app.cleanup_aws_resources(
        fleet_id="fleet-session",
        instance_id="i-session",
        launch_template_id="lt-session",
        parameters=("/project/sessions/id/config", "/project/sessions/id/ready"),
    )

    assert calls == [
        ("ec2", "delete-fleets", "--fleet-ids", "fleet-session", "--terminate-instances"),
        ("ec2", "delete-launch-template", "--launch-template-id", "lt-session"),
        ("ssm", "delete-parameter", "--name", "/project/sessions/id/config"),
        ("ssm", "delete-parameter", "--name", "/project/sessions/id/ready"),
    ]


def test_spot_fleet_retries_without_rejected_capacity_pool(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    app = App(argparse.Namespace())
    requests: list[dict[str, object]] = []
    responses = iter(
        [
            {
                "FleetId": "fleet-failed",
                "Errors": [
                    {
                        "ErrorCode": "InsufficientInstanceCapacity",
                        "LaunchTemplateAndOverrides": {
                            "Overrides": {
                                "SubnetId": "subnet-a",
                                "InstanceType": "c7i.4xlarge",
                            }
                        },
                    }
                ],
                "Instances": [],
            },
            {
                "FleetId": "fleet-ready",
                "Errors": [],
                "Instances": [{"InstanceIds": ["i-ready"]}],
            },
        ]
    )

    def fake_aws_json(*arguments: str) -> dict[str, object]:
        requests.append(json.loads(arguments[-1]))
        return next(responses)

    cleanup_calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(app, "aws_json", fake_aws_json)
    monkeypatch.setattr(
        app,
        "aws",
        lambda *arguments, **_kwargs: cleanup_calls.append(arguments),
    )
    config = {
        "LaunchTemplateConfigs": [
            {
                "Overrides": [
                    {"SubnetId": "subnet-a", "InstanceType": "c7i.4xlarge"},
                    {"SubnetId": "subnet-b", "InstanceType": "m7i.4xlarge"},
                ]
            }
        ]
    }

    assert app.create_spot_fleet(config) == ("fleet-ready", "i-ready")
    assert requests[1]["LaunchTemplateConfigs"][0]["Overrides"] == [
        {"SubnetId": "subnet-b", "InstanceType": "m7i.4xlarge"}
    ]
    assert cleanup_calls == [
        (
            "ec2",
            "delete-fleets",
            "--fleet-ids",
            "fleet-failed",
            "--terminate-instances",
        )
    ]


def test_local_build_without_push_never_publishes(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(App, "run_monitored_build", lambda *_args, **_kwargs: 0)

    def unexpected_push(*_args: object, **_kwargs: object) -> None:
        pytest.fail("cache_push must not run without --push")

    monkeypatch.setattr(App, "cache_push", unexpected_push)
    assert run(parser().parse_args(["build", ".#fixture"])) == 0


def test_local_build_pushes_only_outputs_recorded_in_its_build_log(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(App, "run_monitored_build", lambda *_args, **_kwargs: 0)
    monkeypatch.setattr(
        App,
        "locally_built_outputs",
        lambda _self: ["/nix/store/aaa-local-output", "/nix/store/bbb-local-output"],
    )
    calls: list[list[str]] = []
    monkeypatch.setattr(
        App,
        "cache_push",
        lambda _self, targets: calls.append(list(targets)),
    )

    assert run(parser().parse_args(["build", "--push", ".#fixture"])) == 0
    assert calls == [["/nix/store/aaa-local-output", "/nix/store/bbb-local-output"]]


def test_local_build_push_skips_a_fully_substituted_build(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(App, "run_monitored_build", lambda *_args, **_kwargs: 0)
    monkeypatch.setattr(App, "locally_built_outputs", lambda _self: [])

    def unexpected_push(*_args: object, **_kwargs: object) -> None:
        pytest.fail("cache_push must not run when every path was substituted")

    monkeypatch.setattr(App, "cache_push", unexpected_push)
    assert run(parser().parse_args(["build", "--push", ".#fixture"])) == 0
    assert "no local build outputs" in capsys.readouterr().out


def test_locally_built_outputs_uses_only_build_activities(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    app = App(argparse.Namespace())
    raw_log = app.new_log("build", "jsonl")
    raw_log.write_text(
        """@nix {"action":"start","type":105,"fields":["/nix/store/bbb.drv"]}
@nix {"action":"start","type":105,"fields":["/nix/store/aaa.drv"]}
@nix {"action":"start","type":104,"fields":["/nix/store/substitute.drv"]}
@nix {"action":"msg","type":105,"fields":["/nix/store/not-a-build.drv"]}
not-json
""",
        encoding="utf-8",
    )
    app.last_build_log = raw_log
    commands: list[list[str]] = []

    def fake_run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        return subprocess.CompletedProcess(
            command,
            0,
            stdout="/nix/store/zzz-output\n/nix/store/aaa-output\n/nothing\n",
        )

    monkeypatch.setattr("nix_aws.cli.subprocess.run", fake_run)
    assert app.locally_built_outputs() == ["/nix/store/aaa-output", "/nix/store/zzz-output"]
    assert commands == [["nix-store", "--query", "--outputs", "/nix/store/aaa.drv", "/nix/store/bbb.drv"]]
    assert raw_log.with_suffix(".built-paths").read_text() == (
        "/nix/store/aaa-output\n/nix/store/zzz-output\n"
    )


def test_cache_push_includes_the_closure_required_by_the_destination_cache(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    app = App(argparse.Namespace())
    monkeypatch.setattr(app, "require_operator_identity", dict)
    monkeypatch.setattr(
        app,
        "provisioner_config",
        lambda: {
            "local_cache_signing_secret_arn": "arn:secret",
            "cache_bucket": "cache-bucket",
            "cache_url": "https://cache.example.test",
        },
    )
    monkeypatch.setattr(app, "resolve_store_paths", lambda _targets: ["/nix/store/local-output"])

    def fake_aws(*_args: str, **kwargs: object) -> None:
        output = kwargs.get("stdout")
        assert output is not None
        output.write("secret-key")  # type: ignore[union-attr]

    commands: list[list[str]] = []
    monkeypatch.setattr(app, "aws", fake_aws)
    monkeypatch.setattr(
        app,
        "run_logged",
        lambda command, _label: commands.append(list(command)) or 0,
    )
    monkeypatch.setattr(
        "nix_aws.cli.subprocess.run",
        lambda *args, **_kwargs: subprocess.CompletedProcess(args[0], 0),
    )

    app.cache_push(["./result"])

    assert len(commands) == 1
    assert commands[0][:4] == ["nix", "copy", "-L", "--to"]
    assert commands[0][-1] == "/nix/store/local-output"
    assert "--no-recursive" not in commands[0]


def test_cache_push_accepts_the_former_closure_flag_for_compatibility() -> None:
    args = parser().parse_args(["cache", "push", "--closure", "./result"])
    assert args.targets == ["./result"]


def test_remote_and_push_are_mutually_exclusive(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    args = parser().parse_args(["build", "--remote", "--push", ".#fixture"])

    with pytest.raises(NixAwsError, match="remote builders publish automatically"):
        run(args)


def test_remote_build_uses_one_shot_session_and_always_stops(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    calls: list[tuple[object, ...]] = []

    monkeypatch.setattr(
        App,
        "session_start",
        lambda _self, system, profile, override: calls.append(("start", system, profile, override)),
    )

    def fake_exec(
        _self: App,
        command: tuple[str, ...] = (),
        *,
        monitored_build: str | None = None,
        extra_args: tuple[str, ...] = (),
    ) -> int:
        calls.append(("exec", command, monitored_build, extra_args))
        return 0

    monkeypatch.setattr(App, "session_exec", fake_exec)
    monkeypatch.setattr(
        App,
        "session_stop",
        lambda _self, *, quiet=False: calls.append(("stop", quiet)),
    )
    args = parser().parse_args(
        ["build", "--remote", "--system", "x86_64-linux", "--profile", "standard", ".#fixture"]
    )

    assert run(args) == 0
    assert calls == [
        ("start", "x86_64-linux", "standard", False),
        ("exec", (), ".#fixture", []),
        ("stop", True),
    ]


def test_remote_build_stops_when_signal_interrupts_execution(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    calls: list[str] = []
    monkeypatch.setattr(App, "session_start", lambda *_args: calls.append("start"))

    def interrupted(*_args: object, **_kwargs: object) -> int:
        calls.append("exec")
        raise SignalExit(2)

    monkeypatch.setattr(App, "session_exec", interrupted)
    monkeypatch.setattr(
        App, "session_stop", lambda _self, *, quiet=False: calls.append(f"stop:{quiet}")
    )
    args = parser().parse_args(["build", "--remote", ".#fixture"])

    with pytest.raises(SignalExit):
        run(args)
    assert calls == ["start", "exec", "stop:True"]


def test_session_start_cleans_provisional_state_on_signal(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    app = App(argparse.Namespace())
    monkeypatch.setattr(app, "require_operator_identity", dict)
    monkeypatch.setattr(
        app,
        "provisioner_config",
        lambda: {"build_lock_table": "locks"},
    )
    monkeypatch.setattr(app, "budget_preflight", lambda *_args: 0.5)
    monkeypatch.setattr(app, "lock_acquire", lambda *_args: "lease-new")
    monkeypatch.setattr(
        "nix_aws.cli.subprocess.run",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(SignalExit(15)),
    )
    cleaned: list[SessionState] = []
    monkeypatch.setattr(
        app,
        "stop_state",
        lambda state, *, quiet=False: cleaned.append(state),
    )

    with pytest.raises(SignalExit):
        app.session_start("x86_64-linux", "standard", False)
    assert cleaned[0].lease_id == "lease-new"
    assert cleaned[0].instance_id == ""
    assert app.state_file.exists()


def test_parse_dry_run_sections() -> None:
    text = (
        "these 2 derivations will be built:\n"
        "  /nix/store/aaa-foo.drv\n"
        "  /nix/store/bbb-bar.drv\n"
        "these 1 paths will be fetched (1 MiB download):\n"
        "  /nix/store/ccc-baz\n"
    )
    to_build, to_fetch = App.parse_dry_run(text)
    assert to_build == ["/nix/store/aaa-foo.drv", "/nix/store/bbb-bar.drv"]
    assert to_fetch == ["/nix/store/ccc-baz"]


def test_derivation_name_strips_hash_and_suffix() -> None:
    assert App.derivation_name("/nix/store/abc123-nix-aws-build-fixture-1.drv") == "nix-aws-build-fixture-1"


def test_filter_public_paths_drops_upstream_available(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("NIX_AWS_PUBLIC_SUBSTITUTERS", "https://cache.nixos.org https://cache.cyberus-linux.com")
    app = App(argparse.Namespace())
    public = {"/nix/store/pub-hello"}
    monkeypatch.setattr(App, "path_in_store", staticmethod(lambda url, path: path in public))
    kept = app.filter_public_paths(["/nix/store/pub-hello", "/nix/store/own-foo", "/nix/store/own-foo"])
    assert kept == ["/nix/store/own-foo"]


def test_local_build_candidates_reads_manifests_and_ledger(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    ledger = tmp_path / "ledger.jsonl"
    monkeypatch.setenv("NIX_AWS_LOCAL_LEDGER", str(ledger))
    app = App(argparse.Namespace())
    (app.logs_dir / "x.built-paths").write_text("/nix/store/aaa-output\n")
    ledger.write_text(json.dumps({"ts": 9999999999, "drv": "/nix/store/d.drv", "outputs": ["/nix/store/bbb-output"]}) + "\n")
    assert app.local_build_candidates(30) == ["/nix/store/aaa-output", "/nix/store/bbb-output"]


def test_cache_push_local_publishes_only_fresh_unique(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    app = App(argparse.Namespace())
    monkeypatch.setattr(app, "provisioner_config", lambda: {"cache_url": "https://cache.example.test"})
    monkeypatch.setattr(app, "local_build_candidates", lambda _days: ["/nix/store/pub", "/nix/store/ours", "/nix/store/new"])
    monkeypatch.setattr(app, "filter_public_paths", lambda paths: [p for p in paths if p != "/nix/store/pub"])
    monkeypatch.setattr(App, "path_in_store", staticmethod(lambda url, path: path == "/nix/store/ours"))
    pushed: list[list[str]] = []
    monkeypatch.setattr(app, "cache_push", lambda targets: pushed.append(list(targets)))
    app.cache_push_local(30, [])
    assert pushed == [["/nix/store/new"]]
    assert "/nix/store/new" in app.reconciled_paths()


def test_cache_push_local_skips_already_reconciled(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    app = App(argparse.Namespace())
    monkeypatch.setattr(app, "provisioner_config", lambda: {"cache_url": "https://cache.example.test"})
    app.mark_reconciled(["/nix/store/old"])
    monkeypatch.setattr(app, "local_build_candidates", lambda _days: ["/nix/store/old"])
    monkeypatch.setattr(app, "cache_push", lambda *_a: pytest.fail("must not push reconciled paths"))
    app.cache_push_local(30, [])
    assert "no new locally built paths" in capsys.readouterr().out


def test_plan_recommendation_and_coverage(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    app = App(argparse.Namespace())
    dry = "these 1 derivations will be built:\n  /nix/store/aaa-foo.drv\nthese 3 paths will be fetched (1 MiB download):\n  /nix/store/x\n  /nix/store/y\n  /nix/store/z\n"
    monkeypatch.setattr("nix_aws.cli.subprocess.run", lambda *a, **k: subprocess.CompletedProcess(a[0], 0, stdout=dry, stderr=""))
    monkeypatch.setattr(app, "load_telemetry", lambda: {"/nix/store/aaa-foo.drv": 600.0})
    monkeypatch.setattr(app, "estimate", lambda system, profile: (0.2, 0.4))
    result = app.plan(".#foo", "x86_64-linux", "standard", [])
    assert result["derivations_to_build"] == 1
    assert result["paths_to_fetch"] == 3
    assert result["cache_coverage_pct"] == 75.0
    assert result["estimated_build_seconds"] == 600.0
    assert result["confidence"] == "high"
    assert result["recommendation"] == "ask-remote"
    assert result["remote_cost"]["ttl_upper_usd"] == 1.6


def test_plan_cold_cache_unknown_time_without_history(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    app = App(argparse.Namespace())
    dry = "these 1 derivations will be built:\n  /nix/store/aaa-foo.drv\n"
    monkeypatch.setattr("nix_aws.cli.subprocess.run", lambda *a, **k: subprocess.CompletedProcess(a[0], 0, stdout=dry, stderr=""))
    monkeypatch.setattr(app, "load_telemetry", dict)
    monkeypatch.setattr(app, "estimate", lambda *a: (_ for _ in ()).throw(NixAwsError("no aws")))
    result = app.plan(".#foo", "x86_64-linux", "standard", [])
    assert result["confidence"] == "unknown"
    assert result["estimated_build_seconds"] is None
    assert result["recommendation"] == "ask-remote"
    assert result["remote_cost"] is None


def test_push_local_and_plan_parser_defaults() -> None:
    args = parser().parse_args(["cache", "push-local"])
    assert args.cache_command == "push-local"
    assert args.since_days == 30
    assert args.targets == []
    plan_args = parser().parse_args(["plan", "--system", "aarch64-linux", ".#x"])
    assert plan_args.command == "plan"
    assert plan_args.system == "aarch64-linux"


def test_telemetry_round_trip(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    app = App(argparse.Namespace())
    app.record_build_telemetry(".#foo", {"/nix/store/aaa-foo.drv": 12.5})
    assert app.load_telemetry()["/nix/store/aaa-foo.drv"] == 12.5


def _session_state(cache_url: str = "https://cache.example.test") -> SessionState:
    return SessionState(
        session_id="s", system="x86_64-linux", profile="standard", started_at="t",
        expires_at=9999999999, instance_id="", fleet_id="", launch_template_id="",
        parameter_name="p", ready_parameter_name="r", tunnel_pid=0, local_port=50000,
        ssh_key="/tmp/key", host_key="hostkey", lock_table="locks",
        estimated_hourly_cost=0.5, lease_id="l", cache_url=cache_url,
    )


def test_builder_nix_config_sane_ttl_and_clean_substituters(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.delenv("NIX_AWS_NARINFO_NEGATIVE_TTL", raising=False)
    app = App(argparse.Namespace())
    monkeypatch.setattr(app, "public_substituters", lambda: ["https://cache.nixos.org"])
    cfg = app.builder_nix_config(_session_state())
    assert "narinfo-cache-negative-ttl = 300" in cfg
    assert "substituters = https://cache.example.test https://cache.nixos.org" in cfg
    assert "extra-substituters =" in cfg
    assert "max-jobs = 0" in cfg


def test_builder_nix_config_ttl_env_override(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("NIX_AWS_NARINFO_NEGATIVE_TTL", "600")
    app = App(argparse.Namespace())
    assert "narinfo-cache-negative-ttl = 600" in app.builder_nix_config(_session_state())


def test_builder_nix_config_without_cache_url_keeps_daemon_substituters(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    app = App(argparse.Namespace())
    cfg = app.builder_nix_config(_session_state(cache_url=""))
    assert "narinfo-cache-negative-ttl = 300" in cfg
    assert "substituters =" not in cfg


def test_session_state_cache_url_round_trip(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    app = App(argparse.Namespace())
    app.state_save(_session_state())
    assert app.state_load().cache_url == "https://cache.example.test"


def test_session_save_flushes_and_stops(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.chdir(tmp_path)
    (tmp_path / "result").symlink_to("/nix/store/xxx-result")
    app = App(argparse.Namespace())
    monkeypatch.setattr(app, "require_operator_identity", dict)
    monkeypatch.setattr(app, "state_load", lambda: _session_state())
    pushed: list[list[str]] = []
    monkeypatch.setattr(app, "cache_push", lambda targets: pushed.append(list(targets)))
    stopped: list[str] = []
    monkeypatch.setattr(app, "stop_state", lambda state, *, quiet=False: stopped.append(state.session_id))
    app.session_save()
    assert pushed == [["./result"]]
    assert stopped == ["s"]


def test_session_save_without_result_skips_flush(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.chdir(tmp_path)
    app = App(argparse.Namespace())
    monkeypatch.setattr(app, "require_operator_identity", dict)
    monkeypatch.setattr(app, "state_load", lambda: _session_state())
    monkeypatch.setattr(app, "cache_push", lambda *_a: pytest.fail("must not flush without a result"))
    stopped: list[str] = []
    monkeypatch.setattr(app, "stop_state", lambda state, *, quiet=False: stopped.append(state.session_id))
    app.session_save()
    assert stopped == ["s"]


def test_session_save_parser() -> None:
    assert parser().parse_args(["session", "save"]).session_command == "save"


def test_public_substituters_splits_space_and_comma(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv(
        "NIX_AWS_PUBLIC_SUBSTITUTERS",
        "https://cache.nixos.org, https://cache.cyberus-linux.com",
    )
    app = App(argparse.Namespace())
    assert app.public_substituters() == [
        "https://cache.nixos.org",
        "https://cache.cyberus-linux.com",
    ]


def test_heavy_derivation_seconds() -> None:
    assert App.heavy_derivation_seconds("firefox-153.8.0esr") == 3600.0
    assert App.heavy_derivation_seconds("llvm-19.1.0") == 2400.0
    assert App.heavy_derivation_seconds("hello-2.12") is None


def test_plan_uses_heavy_fallback_without_history(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    app = App(argparse.Namespace())
    dry = "these 1 derivations will be built:\n  /nix/store/aaa-firefox-153.8.0esr.drv\n"
    monkeypatch.setattr("nix_aws.cli.subprocess.run", lambda *a, **k: subprocess.CompletedProcess(a[0], 0, stdout=dry, stderr=""))
    monkeypatch.setattr(app, "load_telemetry", dict)
    monkeypatch.setattr(app, "estimate", lambda *a: (_ for _ in ()).throw(NixAwsError("no aws")))
    result = app.plan(".#x", "x86_64-linux", "standard", [])
    assert result["estimated_build_seconds"] == 3600.0
    assert result["recommendation"] == "ask-remote"
    assert result["confidence"] == "low"


def test_instance_already_gone(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    app = App(argparse.Namespace())
    monkeypatch.setattr(app, "aws_json", lambda *a: ["terminated"])
    assert app.instance_already_gone("i-x") is True
    monkeypatch.setattr(app, "aws_json", lambda *a: ["running"])
    assert app.instance_already_gone("i-x") is False
    def boom(*_a: object) -> None:
        raise subprocess.CalledProcessError(1, "aws")
    monkeypatch.setattr(app, "aws_json", boom)
    assert app.instance_already_gone("i-x") is True


def test_session_exec_sets_ssh_keepalive(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    app = App(argparse.Namespace())
    monkeypatch.setattr(app, "state_load", lambda: _session_state())
    monkeypatch.setattr(app, "session_alive", lambda _s: True)
    monkeypatch.setattr(app, "builder_nix_config", lambda _s: "max-jobs = 0")
    captured: dict[str, object] = {}
    def fake_run(_self: object, _command: object, _label: str, env: dict | None = None) -> int:
        captured["env"] = env
        return 0
    monkeypatch.setattr(App, "run_logged", fake_run)
    app.session_exec(["nix", "build", ".#x"])
    assert "ServerAliveInterval=15" in captured["env"]["NIX_SSHOPTS"]


def test_stage_job_source_flake_ref(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    app = App(argparse.Namespace())
    ref = "github:example-owner/example-flake#nixosConfigurations.x.config.system.build.toplevel"
    assert app.stage_job_source(ref, {"cache_bucket": "b"}, "j1") == ("flake", ref, ref)


def test_stage_job_source_local_path_excludes_secrets(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    app = App(argparse.Namespace())
    src = tmp_path / "flake"
    src.mkdir()
    (src / "flake.nix").write_text("{}")
    cmds: list[list[str]] = []
    def fake_run(cmd: list[str], **_k: object) -> subprocess.CompletedProcess:
        cmds.append(cmd)
        pathlib.Path(cmd[cmd.index("-cf") + 1]).touch()
        return subprocess.CompletedProcess(cmd, 0)
    monkeypatch.setattr("nix_aws.cli.subprocess.run", fake_run)
    s3: list[tuple] = []
    monkeypatch.setattr(app, "aws", lambda *a, **_k: s3.append(a))
    kind, ref, inst = app.stage_job_source(f"{src}#nixosConfigurations.x", {"cache_bucket": "b"}, "j1")
    assert kind == "s3"
    assert ref == "staging/j1/src.tar.zst"
    assert inst == ".#nixosConfigurations.x"
    assert "--exclude=*.key" in cmds[0]
    assert "--exclude=*.age" in cmds[0]
    assert "--exclude=keys" in cmds[0]
    assert "--exclude=credentials.json" in cmds[0]
    assert s3[0][:2] == ("s3", "cp")


def _write_job_state(app: App, job_id: str = "j1") -> None:
    app.job_state_file(job_id).write_text(json.dumps({"status_parameter": "/p/jobs/j1/status"}))


def test_job_status_running_without_marker(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    app = App(argparse.Namespace())
    _write_job_state(app)
    monkeypatch.setattr(app, "ssm_value", lambda *_a: (_ for _ in ()).throw(NixAwsError("missing")))
    assert app.job_status("j1") == {"job_id": "j1", "state": "running"}


def test_job_status_completed_marker(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    app = App(argparse.Namespace())
    _write_job_state(app)
    monkeypatch.setattr(app, "ssm_value", lambda *_a: json.dumps({"state": "completed", "result_path": "/nix/store/xxx", "exit_code": 0}))
    assert app.job_status("j1")["state"] == "completed"


def test_job_fetch_rejects_incomplete(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    app = App(argparse.Namespace())
    _write_job_state(app)
    monkeypatch.setattr(app, "job_status", lambda _j: {"state": "running"})
    with pytest.raises(NixAwsError):
        app.job_fetch("j1")


def test_job_fetch_copies_from_cache(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.chdir(tmp_path)
    app = App(argparse.Namespace())
    _write_job_state(app)
    monkeypatch.setattr(app, "job_status", lambda _j: {"state": "completed", "result_path": "/nix/store/xxx"})
    monkeypatch.setattr(app, "provisioner_config", lambda: {"cache_url": "https://cache.example.test"})
    cmds: list[list[str]] = []
    monkeypatch.setattr(app, "run_logged", lambda command, _label: cmds.append(list(command)) or 0)
    assert app.job_fetch("j1") == 0
    # The check at submission leaves a "missing" entry in the Nix cache of this user.
    assert cmds[0][:6] == ["nix", "copy", "--option", "narinfo-cache-negative-ttl", "0", "--from"]
    assert cmds[0][-1] == "/nix/store/xxx"
    assert pathlib.Path("result").is_symlink()


def test_job_submit_parser() -> None:
    args = parser().parse_args(["job", "submit", ".#x", "--system", "aarch64-linux"])
    assert args.job_command == "submit"
    assert args.system == "aarch64-linux"
    assert parser().parse_args(["job", "status", "j1"]).job_command == "status"


def _job_app(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> App:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    return App(argparse.Namespace())


def test_resolve_target_content_addressed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _job_app(tmp_path, monkeypatch)
    drv = "/nix/store/y6028bz1g05lmsrk1rzg82xqkfrrciqg-probe.drv"
    out = "/nix/store/vi10gy22xjzl44lgww5gvvsmcz9v4xvk-probe"
    def fake_run(cmd: list[str], *a: object, **k: object) -> subprocess.CompletedProcess:
        value = drv if cmd[-1].endswith(".drvPath") else out
        return subprocess.CompletedProcess(cmd, 0, stdout=value, stderr="")

    monkeypatch.setattr("nix_aws.cli.subprocess.run", fake_run)
    job_id, drv_path, out_path = app.resolve_target(".#probe")
    assert job_id == "y6028bz1g05lmsrk1rzg82xqkfrrciqg"
    assert drv_path == drv
    assert out_path == out


def test_resolve_target_eval_failure(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _job_app(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "nix_aws.cli.subprocess.run",
        lambda *a, **k: subprocess.CompletedProcess(a[0], 1, stdout="", stderr="error: boom"),
    )
    with pytest.raises(NixAwsError):
        app.resolve_target(".#bad")


def test_job_submit_cache_hit_skips_builder(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _job_app(tmp_path, monkeypatch)
    monkeypatch.setattr(
        app, "resolve_target", lambda _i: ("jhash", "/nix/store/jhash-x.drv", "/nix/store/out-x")
    )
    monkeypatch.setattr(app, "require_operator_identity", dict)
    monkeypatch.setattr(
        app, "provisioner_config",
        lambda: {"cache_url": "https://cache.example.test", "build_lock_table": "t"},
    )
    monkeypatch.setattr(app, "verified_cache_closure", lambda _u, _p: True)
    provisioned: list[int] = []
    monkeypatch.setattr(
        app, "create_spot_fleet", lambda *a, **k: provisioned.append(1) or ("f", "i")
    )
    assert app.job_submit(".#x", "x86_64-linux", "standard", False) == "jhash"
    assert not provisioned
    state = json.loads(app.job_state_file("jhash").read_text())
    assert state["cached"] is True
    assert state["result_path"] == "/nix/store/out-x"


def test_job_submit_ignores_stale_completed_record_after_cache_miss(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _job_app(tmp_path, monkeypatch)
    monkeypatch.setattr(
        app, "resolve_target", lambda _i: ("jhash", "/nix/store/jhash-x.drv", "/nix/store/out-x")
    )
    monkeypatch.setattr(app, "require_operator_identity", dict)
    monkeypatch.setattr(
        app, "provisioner_config",
        lambda: {
            "cache_url": "https://cache.example.test",
            "build_lock_table": "t",
            "build_state_machine_arn": "arn:aws:states:eu-central-1:123:stateMachine:proj-build",
        },
    )
    monkeypatch.setattr(app, "verified_cache_closure", lambda _u, _p: False)
    monkeypatch.setattr(app, "job_existing", lambda _j: {
        "job_id": "jhash", "state": "completed", "result_path": "/nix/store/out-x",
    })
    started: list[str] = []
    monkeypatch.setattr(app, "job_start_orchestrated", lambda *args: started.append(args[0]) or args[0])
    assert app.job_start(".#x", "x86_64-linux", "standard", False) == started[0]


def test_job_submit_dedup_inflight(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _job_app(tmp_path, monkeypatch)
    monkeypatch.setattr(
        app, "resolve_target", lambda _i: ("jhash", "/nix/store/jhash-x.drv", "/nix/store/out-x")
    )
    monkeypatch.setattr(app, "require_operator_identity", dict)
    monkeypatch.setattr(
        app, "provisioner_config",
        lambda: {"cache_url": "https://cache.example.test", "build_lock_table": "t"},
    )
    monkeypatch.setattr(app, "path_in_store", lambda _u, _p: False)
    monkeypatch.setattr(
        app, "job_existing",
        lambda _j: {"job_id": "jhash", "state": "building", "deduplicated": True},
    )
    provisioned: list[int] = []
    monkeypatch.setattr(
        app, "create_spot_fleet", lambda *a, **k: provisioned.append(1) or ("f", "i")
    )
    assert app.job_submit(".#x", "x86_64-linux", "standard", False) == "jhash"
    assert not provisioned


def test_job_existing_local_cached(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _job_app(tmp_path, monkeypatch)
    app.job_state_file("j1").write_text(json.dumps({
        "cached": True, "cache_verified": True, "result_path": "/nix/store/x",
    }))
    existing = app.job_existing("j1")
    assert existing is not None
    assert existing["state"] == "completed"
    assert existing["cached"] is True
    assert existing["deduplicated"] is True


@pytest.mark.parametrize("state", ["building", "waiting_for_capacity"])
def test_job_existing_ssm_active(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, state: str,
) -> None:
    app = _job_app(tmp_path, monkeypatch)
    monkeypatch.setattr(app, "ssm_value", lambda _n: json.dumps({"state": state}))
    existing = app.job_existing("j1")
    assert existing is not None
    assert existing["state"] == state


def test_job_existing_ssm_completed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _job_app(tmp_path, monkeypatch)
    monkeypatch.setattr(
        app, "ssm_value",
        lambda _n: json.dumps({
            "state": "completed", "cache_verified": True, "result_path": "/nix/store/x",
        }),
    )
    existing = app.job_existing("j1")
    assert existing is not None
    assert existing["state"] == "completed"
    assert existing["result_path"] == "/nix/store/x"


def test_job_existing_failed_returns_none(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _job_app(tmp_path, monkeypatch)
    monkeypatch.setattr(app, "ssm_value", lambda _n: json.dumps({"state": "failed"}))
    assert app.job_existing("j1") is None


def test_job_existing_absent_returns_none(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _job_app(tmp_path, monkeypatch)
    monkeypatch.setattr(
        app, "ssm_value", lambda *_a: (_ for _ in ()).throw(NixAwsError("missing"))
    )
    assert app.job_existing("j1") is None


def test_job_status_local_cached(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _job_app(tmp_path, monkeypatch)
    app.job_state_file("j1").write_text(json.dumps({
        "cached": True, "cache_verified": True, "result_path": "/nix/store/x",
    }))
    status = app.job_status("j1")
    assert status["state"] == "completed"
    assert status["cached"] is True
    assert status["result_path"] == "/nix/store/x"


def test_job_consume_parser() -> None:
    assert parser().parse_args(["job", "consume", "j1"]).job_command == "consume"


def test_job_start_starts_execution(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _job_app(tmp_path, monkeypatch)
    monkeypatch.setattr(
        app, "resolve_target", lambda _i: ("jhash", "/nix/store/jhash-x.drv", "/nix/store/out-x")
    )
    monkeypatch.setattr(app, "require_operator_identity", dict)
    monkeypatch.setattr(
        app, "provisioner_config",
        lambda: {
            "cache_url": "https://cache.example.test",
            "build_lock_table": "t",
            "cache_bucket": "b",
            "build_state_machine_arn": "arn:aws:states:eu-central-1:123:stateMachine:proj-build",
        },
    )
    monkeypatch.setattr(app, "path_in_store", lambda _u, _p: False)
    monkeypatch.setattr(app, "job_existing", lambda _j: None)
    monkeypatch.setattr(app, "stage_job_source", lambda _i, _c, _j: ("flake", ".#x", ".#x"))
    calls: list[tuple] = []

    def fake_aws_json(*args: object) -> dict:
        calls.append(args)
        return {"executionArn": "arn:aws:states:eu-central-1:123:execution:proj-build:jhash-1"}

    monkeypatch.setattr(app, "aws_json", fake_aws_json)
    provisioned: list[int] = []
    monkeypatch.setattr(
        app, "create_spot_fleet", lambda *a, **k: provisioned.append(1) or ("f", "i")
    )
    job_id = app.job_start(".#x", "x86_64-linux", "standard", False)
    assert job_id.startswith("op-")
    assert not provisioned
    assert calls[0][:2] == ("stepfunctions", "start-execution")
    payload = json.loads(calls[0][-1])
    assert (payload["execution_policy"], payload["trust_domain"]) == ("aws-spot", "local-operator")
    assert payload["job_id"] == job_id
    state = json.loads(app.job_state_file(job_id).read_text())
    assert state["orchestrated"] is True
    assert state["execution_arn"].startswith("arn:aws:states")
    assert app.job_start(".#x", "x86_64-linux", "large", False) != job_id
    assert app.job_start(".#x", "x86_64-linux", "standard", False) == job_id


def test_job_start_requires_deployed_orchestrator(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _job_app(tmp_path, monkeypatch)
    monkeypatch.setattr(
        app, "resolve_target", lambda _i: ("jhash", "/nix/store/jhash-x.drv", "/nix/store/out-x")
    )
    monkeypatch.setattr(app, "require_operator_identity", dict)
    monkeypatch.setattr(
        app, "provisioner_config",
        lambda: {"cache_url": "https://cache.example.test", "build_lock_table": "t"},
    )
    monkeypatch.setattr(app, "path_in_store", lambda _u, _p: False)
    monkeypatch.setattr(app, "job_existing", lambda _j: None)
    with pytest.raises(NixAwsError):
        app.job_start(".#x", "x86_64-linux", "standard", False)


def test_shared_public_git_start_evaluates_exact_pin_without_plan_file(tmp_path, monkeypatch):
    from nix_aws import worker_bundle

    app = _job_app(tmp_path, monkeypatch)
    monkeypatch.setattr(app, "require_operator_identity", dict)
    monkeypatch.setattr(app, "provisioner_config", lambda: {
        "github_owner": "example",
        "cache_url": "https://cache.example.test",
        "github_closure_projects": {
            "project": {"project": "trusted-project", "trusted_hosts": ["worker"], "ttl_seconds": 900},
        },
        "build_state_machine_arn": "test-state-machine",
    })
    commit = "a" * 40
    attribute = "packages.x86_64-linux.fixture"
    plan = {
        "protocol": worker_bundle.GIT_PROTOCOL, "repository": "example/project",
        "commit": commit, "attribute": attribute, "system": "x86_64-linux",
        "source_nar_hash": "sha256-" + "a" * 43 + "=",
        "drv_path": f"/nix/store/{'a' * 32}-fixture.drv",
        "store_path": f"/nix/store/{'b' * 32}-fixture",
    }
    evaluated = []
    submitted = []

    def evaluate(*args):
        evaluated.append(args)
        return plan

    def aws_json(*args):
        submitted.append(json.loads(args[args.index("--input") + 1]))
        return {"executionArn": "test-execution"}

    monkeypatch.setattr(worker_bundle, "evaluate_public_git", evaluate)
    monkeypatch.setattr(app, "aws_json", aws_json)
    args = parser().parse_args(["job", "start", "--shared-public-git", f"github:example/project/{commit}#{attribute}"])
    assert args.shared_public_git and args.public_git_plan is None
    app.job_start_public_git(args.installable, args.public_git_plan, args.profile)
    assert evaluated == [("example/project", commit, attribute, "x86_64-linux")]
    assert submitted[0]["execution_policy"] == "shared-closure"
    assert submitted[0]["worker_plan"]["trusted_hosts"] == ["worker"]
    assert worker_bundle.git_plan_bytes(submitted[0]["worker_plan"]) == worker_bundle.git_plan_bytes(plan)
    with pytest.raises(NixAwsError, match="no configured shared worker policy"):
        app.job_start_public_git(f"github:other/project/{commit}#{attribute}", None, "standard")
    assert len(evaluated) == len(submitted) == 1
    sizing = {"source": "comparable_closure", "suggested_result_disk_bytes": 6 * 2**30,
              "fits_current_publisher": False}
    monkeypatch.setattr(worker_bundle, "size_result", lambda *_args, **_kwargs: sizing)
    with pytest.raises(NixAwsError, match="exceeds the profile limit"):
        app.job_start_public_git(args.installable, None, "standard", result_reference=plan["store_path"])
    sizing["suggested_result_disk_bytes"] = 2**30
    with pytest.raises(NixAwsError, match="exceeds the current publisher capacity"):
        app.job_start_public_git(args.installable, None, "standard", result_reference=plan["store_path"])
    assert len(submitted) == 1


def test_job_start_parser() -> None:
    args = parser().parse_args(["job", "start", ".#x", "--system", "aarch64-linux"])
    assert args.job_command == "start"
    assert args.system == "aarch64-linux"


def test_plan_failed_dry_run_reports_error(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _job_app(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "nix_aws.cli.subprocess.run",
        lambda *a, **k: subprocess.CompletedProcess(a[0], 1, stdout="", stderr="error: attribute not found"),
    )
    monkeypatch.setattr(app, "load_telemetry", dict)
    monkeypatch.setattr(app, "estimate", lambda *a: (_ for _ in ()).throw(NixAwsError("no aws")))
    result = app.plan(".#bad", "x86_64-linux", "standard", [])
    assert result["recommendation"] == "error"
    assert result["confidence"] == "unknown"
    assert result["dry_run_status"] == 1
    assert result["estimated_build_seconds"] is None
    assert result["cache_coverage_pct"] is None
    assert "attribute not found" in result["error"]


def test_plan_dry_run_uses_the_deployed_cache_policy(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _job_app(tmp_path, monkeypatch)
    cmds: list[list[str]] = []
    dry = """these 1 derivations will be built:
  /nix/store/aaa-foo.drv
"""

    def fake_run(cmd: list[str], *a: object, **k: object) -> subprocess.CompletedProcess:
        cmds.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=dry, stderr="")

    policy = {
        "substituters": ["https://project-cache.test", "https://cache.cyberus-linux.com"],
        "trusted_public_keys": ["project-1:test=", "ctrl-os:baPzGxj33zp/P+GAIJXsr8ss9Law+qEEFViX1+flbv8="],
    }
    monkeypatch.setattr(app, "provisioner_config", lambda: {"build_job_cache_policy": policy})
    monkeypatch.setattr("nix_aws.cli.subprocess.run", fake_run)
    monkeypatch.setattr(app, "load_telemetry", dict)
    monkeypatch.setattr(app, "estimate", lambda *a: (_ for _ in ()).throw(NixAwsError("no aws")))
    result = app.plan(".#foo", "x86_64-linux", "standard", [])
    assert "--no-accept-flake-config" in cmds[0]
    assert cmds[0][cmds[0].index("substituters") + 1] == " ".join(policy["substituters"])
    assert cmds[0][cmds[0].index("trusted-public-keys") + 1] == " ".join(policy["trusted_public_keys"])
    assert result["project_cache_config_available"] is True


def test_plan_reports_heavy_matched(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _job_app(tmp_path, monkeypatch)
    dry = """these 2 derivations will be built:
  /nix/store/aaa-firefox-153.drv
  /nix/store/bbb-llvm-19.drv
"""
    monkeypatch.setattr(
        "nix_aws.cli.subprocess.run",
        lambda *a, **k: subprocess.CompletedProcess(a[0], 0, stdout=dry, stderr=""),
    )
    monkeypatch.setattr(app, "load_telemetry", dict)
    monkeypatch.setattr(app, "estimate", lambda *a: (_ for _ in ()).throw(NixAwsError("no aws")))
    result = app.plan(".#x", "x86_64-linux", "standard", [])
    assert result["heavy_matched"] == 2
    assert result["estimated_build_seconds"] == 6000.0


def test_job_status_orchestrated_execution_failed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _job_app(tmp_path, monkeypatch)
    app.job_state_file("j1").write_text(json.dumps({
        "status_parameter": "/p/jobs/j1/status",
        "orchestrated": True,
        "execution_arn": "arn:aws:states:eu-central-1:123:execution:sm:j1",
    }))
    monkeypatch.setattr(app, "ssm_value", lambda *_a: (_ for _ in ()).throw(NixAwsError("missing")))
    monkeypatch.setattr(app, "aws_json", lambda *_args: {"status": "FAILED"})
    result = app.job_status("j1")
    assert result["state"] == "failed"
    assert result["error"]["kind"] == "infra"


def test_job_status_orchestrated_execution_cache_hit(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _job_app(tmp_path, monkeypatch)
    app.job_state_file("j1").write_text(json.dumps({
        "status_parameter": "/p/jobs/j1/status",
        "orchestrated": True,
        "execution_arn": "arn:aws:states:eu-central-1:123:execution:sm:j1",
    }))
    monkeypatch.setattr(app, "ssm_value", lambda *_a: (_ for _ in ()).throw(NixAwsError("missing")))
    monkeypatch.setattr(app, "aws_json", lambda *_args: {
        "status": "SUCCEEDED",
        "output": json.dumps({
            "state": "completed", "cache_verified": True, "cached": True,
            "result_path": "/nix/store/result",
        }),
    })
    result = app.job_status("j1")
    assert result["state"] == "completed"
    assert result["cached"] is True
    assert result["cache_verified"] is True
    assert result["result_path"] == "/nix/store/result"


@pytest.mark.parametrize("nested", [False, True])
def test_job_status_shared_cache_hit(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, nested: bool
) -> None:
    app = _job_app(tmp_path, monkeypatch)
    app.job_state_file("j1").write_text(json.dumps({
        "shared_closure": True,
        "execution_arn": "arn:aws:states:eu-central-1:123:execution:sm:j1",
    }))
    published = {"state": "published", "attempt": 0, "store_path": "/nix/store/result"}
    payload = {"shared_worker": published} if nested else published
    monkeypatch.setattr(app, "aws_json", lambda *_args: {
        "status": "SUCCEEDED", "output": json.dumps(payload),
    })
    assert app.job_status("j1") == {
        "job_id": "j1",
        "state": "completed",
        "attempt": 0,
        "cached": True,
        "result_path": "/nix/store/result",
    }


def test_job_status_can_resume_by_execution_arn_from_a_clean_client(tmp_path, monkeypatch):
    monkeypatch.setenv("NIX_AWS_RUNTIME_DIR", str(tmp_path / "clean-runtime"))
    app = _job_app(tmp_path, monkeypatch)
    assert app.runtime_dir == tmp_path / "clean-runtime"
    machine = "arn:aws:states:eu-central-1:123:stateMachine:sm"
    execution = "arn:aws:states:eu-central-1:123:execution:sm:run1"
    monkeypatch.setattr(app, "provisioner_config", lambda: {"build_state_machine_arn": machine})
    calls = []

    def describe(*args):
        calls.append(args)
        return {
            "status": "SUCCEEDED",
            "input": json.dumps({"job_id": "job1", "execution_policy": "shared-closure"}),
            "output": json.dumps({"state": "published", "attempt": 0, "store_path": "/nix/store/result"}),
        }

    monkeypatch.setattr(app, "aws_json", describe)
    assert app.job_status(execution)["job_id"] == "job1"
    assert calls == [("stepfunctions", "describe-execution", "--execution-arn", execution)]
    with pytest.raises(NixAwsError, match="this deployment"):
        app.job_status(execution.replace(":123:", ":321:"))
    assert len(calls) == 1


def test_publication_resume_recovers_the_same_execution_after_lost_response(tmp_path, monkeypatch, capsys):
    app = _job_app(tmp_path, monkeypatch)
    machine = "arn:aws:states:eu-central-1:123:stateMachine:sm"
    prefix = "arn:aws:states:eu-central-1:123:execution:sm:"
    original = prefix + "original"
    monkeypatch.setattr(app, "provisioner_config", lambda: {"build_state_machine_arn": machine})
    monkeypatch.setattr(app, "require_operator_identity", dict)
    launch = {}

    def aws_json(*args):
        if args[1] == "start-execution":
            launch.update(name=args[args.index("--name") + 1], request=args[args.index("--input") + 1])
            raise subprocess.CalledProcessError(255, args)
        if args[-1] == original:
            return {"status": "FAILED", "input": '{"job_id":"original","execution_policy":"shared-closure"}'}
        assert args[-1] == prefix + launch["name"]
        return {"executionArn": args[-1], "status": "RUNNING", "input": launch["request"]}

    monkeypatch.setattr(app, "aws_json", aws_json)
    app.job_resume_publication(original)
    assert json.loads(launch["request"]) == {
        "job_id": launch["name"], "original_execution_id": original,
        "execution_policy": "resume-publication",
    }
    assert json.loads(capsys.readouterr().out)["execution_arn"] == prefix + launch["name"]


def test_publication_resume_starts_again_after_a_failed_recovery(tmp_path, monkeypatch, capsys):
    app = _job_app(tmp_path, monkeypatch)
    prefix = "arn:aws:states:eu-central-1:123:execution:sm:"
    original = prefix + "original"
    monkeypatch.setattr(app, "provisioner_config", lambda: {
        "build_state_machine_arn": "arn:aws:states:eu-central-1:123:stateMachine:sm",
    })
    monkeypatch.setattr(app, "require_operator_identity", dict)
    executions = {original: {
        "status": "FAILED", "input": '{"job_id":"original","execution_policy":"shared-closure"}',
    }}

    def aws_json(*args):
        if args[1] == "describe-execution":
            return executions[args[-1]]
        arn = prefix + args[args.index("--name") + 1]
        if arn in executions:
            raise subprocess.CalledProcessError(254, args, stderr="ExecutionAlreadyExists")
        executions[arn] = {"executionArn": arn, "status": "RUNNING", "input": args[args.index("--input") + 1]}
        return executions[arn]

    def resume():
        app.job_resume_publication(original)
        return json.loads(capsys.readouterr().out)["execution_arn"]

    monkeypatch.setattr(app, "aws_json", aws_json)
    first = resume()
    assert resume() == first
    executions[first]["status"] = "FAILED"
    second = resume()
    assert second != first and executions[second]["status"] == "RUNNING"
    assert json.loads(executions[second]["input"])["original_execution_id"] == original
    executions[second]["status"] = "SUCCEEDED"
    assert resume() == second
    assert len(executions) == 3


def test_publication_resume_reports_why_it_could_not_start(tmp_path, monkeypatch):
    app = _job_app(tmp_path, monkeypatch)
    original = "arn:aws:states:eu-central-1:123:execution:sm:original"
    monkeypatch.setattr(app, "provisioner_config", lambda: {
        "build_state_machine_arn": "arn:aws:states:eu-central-1:123:stateMachine:sm",
    })
    monkeypatch.setattr(app, "require_operator_identity", dict)

    def aws_json(*args):
        if args[-1] == original:
            return {"status": "FAILED", "input": '{"job_id":"original","execution_policy":"shared-closure"}'}
        reason = "AccessDenied" if args[1] == "start-execution" else "ExecutionDoesNotExist"
        raise subprocess.CalledProcessError(254, args, stderr=reason)

    monkeypatch.setattr(app, "aws_json", aws_json)
    with pytest.raises(subprocess.CalledProcessError) as error:
        app.job_resume_publication(original)
    assert error.value.stderr == "AccessDenied"


@pytest.mark.parametrize(("execution", "marker", "expected"), [
    # The marker belongs to a later run of the same job.
    ({"status": "SUCCEEDED", "output": {"state": "completed", "cache_verified": True, "result_path": "/nix/store/a"}},
     {"state": "failed", "error": {"kind": "oom"}}, ("completed", None)),
    ({"status": "FAILED", "error": "BuildFailed"},
     {"state": "completed", "result_path": "/nix/store/b"}, ("failed", "infra")),
    # The marker belongs to an earlier run of the same job.
    ({"status": "RUNNING"}, {"state": "failed", "error": {"kind": "oom"}}, ("running", None)),
    ({"status": "FAILED", "error": "BuildBudgetExceeded", "cause": "monthly budget ceiling"},
     {"state": "failed", "error": {"kind": "oom"}}, ("failed", "infra")),
    # The marker belongs to this run.
    ({"status": "RUNNING"}, {"state": "building"}, ("building", None)),
    ({"status": "FAILED", "error": "BuildFailed"},
     {"state": "failed", "error": {"kind": "oom"}}, ("failed", "oom")),
])
def test_status_by_arn_describes_the_requested_execution(tmp_path, monkeypatch, execution, marker, expected):
    app = _job_app(tmp_path, monkeypatch)
    monkeypatch.setattr(app, "provisioner_config", lambda: {
        "build_state_machine_arn": "arn:aws:states:eu-central-1:123:stateMachine:sm",
    })
    described = execution | {
        "input": json.dumps({"job_id": "op-1", "execution_policy": "aws-spot"}),
        "output": json.dumps(execution.get("output", {})),
    }
    monkeypatch.setattr(app, "aws_json", lambda *_args: described)
    monkeypatch.setattr(app, "ssm_value", lambda _name: json.dumps(marker))
    status = app.job_status("arn:aws:states:eu-central-1:123:execution:sm:run1")
    assert (status["state"], (status.get("error") or {}).get("kind")) == expected
    if expected[0] != "completed":
        assert "result_path" not in status


def test_completed_status_keeps_the_measurements_of_the_same_result(tmp_path, monkeypatch):
    app = _job_app(tmp_path, monkeypatch)
    app.job_state_file("j1").write_text(json.dumps({
        "status_parameter": "/p/jobs/j1/status", "orchestrated": True, "execution_arn": "arn",
    }))
    marker = {"state": "completed", "result_path": "/nix/store/a", "attempts": 2}
    monkeypatch.setattr(app, "ssm_value", lambda _name: json.dumps(marker))
    monkeypatch.setattr(app, "aws_json", lambda *_args: {"status": "SUCCEEDED", "output": json.dumps(
        {"state": "completed", "cache_verified": True, "result_path": "/nix/store/a"})})
    assert app.job_status("j1")["attempts"] == 2


def test_failed_aws_command_reports_its_reason(monkeypatch, capsys):
    def fail(_args):
        raise subprocess.CalledProcessError(255, ["aws", "ssm"], stderr="Renew the Vault window.\n")

    monkeypatch.setattr(cli, "run", fail)
    assert cli.main(["job", "status", "example"]) == 1
    assert "Renew the Vault window." in capsys.readouterr().err


def test_vault_identity_failure_reports_its_reason(tmp_path, monkeypatch):
    app = _job_app(tmp_path, monkeypatch)
    monkeypatch.setenv("NIX_AWS_AUTH_MODE", "vault")

    def fail(*_args):
        raise subprocess.CalledProcessError(255, ["aws", "sts"], stderr="Too little Vault time remains")

    monkeypatch.setattr(app, "aws_json", fail)
    with pytest.raises(NixAwsError, match="Too little Vault time remains"):
        app.require_operator_identity()


@pytest.mark.parametrize(("execution", "worker_state", "expected"), [
    ({"status": "RUNNING"}, "queued", "running"),
    ({"status": "FAILED", "error": "SharedWorkerCancelled"}, "cancelled", "cancelled"),
    ({"status": "FAILED", "error": "SharedWorkerAttemptLimit"}, "failed", "failed"),
])
def test_shared_status_separates_cancellation_from_failure(
    tmp_path, monkeypatch, execution, worker_state, expected,
):
    app = _job_app(tmp_path, monkeypatch)
    monkeypatch.setattr(app, "job_state_for_client", lambda _job: {
        "job_id": "job", "shared_closure": True, "execution_arn": "arn", "execution": execution,
    })
    output = json.dumps({"state": worker_state, "detail": {"cleanup": "released"}})
    monkeypatch.setattr(app, "aws_json", lambda *_args: {
        "events": [{"lambdaFunctionSucceededEventDetails": {"output": output}}],
    })
    status = app.job_status("arn")
    assert (status["state"], status["worker_state"]) == (expected, worker_state)


LEDGER = '{"Item": {"spent_micros": {"N": "5452400"}, "reserved_micros": {"N": "2000000"}}}'


def _spending(monkeypatch, ledger):
    """Serve USD 1.26 of recorded sessions and the given ledger output."""
    monkeypatch.setattr(App, "require_operator_identity", lambda _app: {})
    monkeypatch.setattr(App, "provisioner_config", lambda _app: {"build_lock_table": "locks"})

    def aws(_app, *args, **_kwargs):
        if args[1] == "scan":
            return subprocess.CompletedProcess(args, 0, '{"Items": [{"estimated_cost": {"N": "1.26"}}]}')
        if ledger is None:
            raise subprocess.CalledProcessError(254, args, stderr="AccessDeniedException")
        return subprocess.CompletedProcess(args, 0, ledger)

    monkeypatch.setattr(App, "aws", aws)


# The AWS CLI prints nothing when the month has no ledger record yet.
@pytest.mark.parametrize(("ledger", "recorded", "reserved"), [(LEDGER, 6.71, 2.0), ("", 1.26, 0.0)],
                         ids=["ledger", "new-month"])
def test_cost_status_adds_sessions_and_orchestrated_builds(tmp_path, monkeypatch, capsys, ledger, recorded, reserved):
    _job_app(tmp_path, monkeypatch)
    _spending(monkeypatch, ledger)
    assert run(parser().parse_args(["cost", "status"])) == 0
    report = json.loads(capsys.readouterr().out)
    assert (report["recorded_month_usd"], report["reserved_usd"]) == (recorded, reserved)
    assert report["orchestrator_ledger_read"] is True


def test_cost_status_is_unknown_without_the_ledger(tmp_path, monkeypatch, capsys):
    _job_app(tmp_path, monkeypatch)
    _spending(monkeypatch, None)
    assert run(parser().parse_args(["cost", "status"])) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["recorded_month_usd"] is None
    assert report["orchestrator_ledger_read"] is False
    assert "AccessDeniedException" in report["unknown_reason"]


def test_budget_preflight_counts_the_orchestrator_ledger(tmp_path, monkeypatch, capsys):
    app = _job_app(tmp_path, monkeypatch)
    monkeypatch.setattr(app, "estimate", lambda *_args: (0.1, 0.1))
    # Sessions 1.26, spent 5.45 and reserved 2.00 leave no room for a USD 0.40 session.
    monkeypatch.setenv("NIX_AWS_MONTHLY_BUDGET_USD", "9")
    _spending(monkeypatch, LEDGER)
    with pytest.raises(NixAwsError, match="soft ceiling"):
        app.budget_preflight("locks", "x86_64-linux", "standard", False)
    _spending(monkeypatch, "")
    assert app.budget_preflight("locks", "x86_64-linux", "standard", False) == 0.1

    _spending(monkeypatch, None)
    with pytest.raises(NixAwsError, match="--allow-budget-override"):
        app.budget_preflight("locks", "x86_64-linux", "standard", False)
    assert "AccessDeniedException" in capsys.readouterr().err
    assert app.budget_preflight("locks", "x86_64-linux", "standard", True) == 0.1
    assert "warning" in capsys.readouterr().err


def test_job_submit_stops_when_the_cache_cannot_be_verified(tmp_path, monkeypatch):
    app = _job_app(tmp_path, monkeypatch)
    monkeypatch.setattr(
        app, "resolve_target", lambda _i: ("jhash", "/nix/store/jhash-x.drv", "/nix/store/out-x")
    )
    monkeypatch.setattr(app, "require_operator_identity", dict)
    monkeypatch.setattr(app, "provisioner_config", lambda: {
        "cache_url": "https://cache.example.test", "build_lock_table": "t",
        "build_job_cache_policy": {"trusted_public_keys": ["key"]},
    })
    monkeypatch.setattr(app, "job_existing", lambda _job: None)
    launched = []
    monkeypatch.setattr(app, "budget_preflight", lambda *_args: launched.append("budget"))
    monkeypatch.setattr(app, "lock_acquire", lambda *_args: pytest.fail("a builder was reserved"))

    def slow(command, **_kwargs):
        raise subprocess.TimeoutExpired(command, 600)

    monkeypatch.setattr("nix_aws.cli.subprocess.run", slow)
    with pytest.raises(NixAwsError, match="could not be verified"):
        app.job_submit(".#x", "x86_64-linux", "standard", False)
    assert not launched


def test_direct_job_powers_off_at_its_deadline_without_the_runner(tmp_path, monkeypatch):
    app = _job_app(tmp_path, monkeypatch)
    monkeypatch.setattr(
        app, "resolve_target", lambda _i: ("jhash", "/nix/store/jhash-x.drv", "/nix/store/out-x")
    )
    monkeypatch.setattr(app, "require_operator_identity", dict)
    monkeypatch.setattr(app, "provisioner_config", lambda: {
        "cache_url": "https://cache.example.test", "build_lock_table": "t", "kms_key_id": "k",
        "local_instance_profile_name": "p", "runner_security_group_id": "sg-1",
    })
    monkeypatch.setattr(app, "verified_cache_closure", lambda *_args: False)
    monkeypatch.setattr(app, "job_existing", lambda _job: None)
    monkeypatch.setattr(app, "budget_preflight", lambda *_args: 0.5)
    monkeypatch.setattr(app, "ssm_value", lambda _name: "ami-123")
    monkeypatch.setattr(app, "root_device", lambda _ami: "/dev/xvda")
    monkeypatch.setattr(app, "stage_job_source", lambda *_args: ("github", "ref", ".#x"))
    monkeypatch.setattr(app, "aws", lambda *_args: None)
    deadlines, templates = [], []
    monkeypatch.setattr(app, "lock_acquire", lambda _table, _job, expires: deadlines.append(expires - 900) or "lease")

    def create_template(*arguments):
        templates.append(json.loads(arguments[arguments.index("--launch-template-data") + 1]))
        raise NixAwsError("stop after the template")

    monkeypatch.setattr(app, "aws_json", create_template)
    with pytest.raises(NixAwsError, match="stop after the template"):
        app._job_submit(".#x", "x86_64-linux", "standard", False, orchestrated=False)
    script = base64.b64decode(templates[0]["UserData"]).decode()
    assert f"--on-calendar=@{deadlines[0]} /usr/sbin/shutdown -h now" in script
    assert script.index("--on-calendar") < script.index("systemctl start nix-aws-runner.service")


def test_job_submit_checks_the_image_before_taking_the_lease(tmp_path, monkeypatch):
    app = _job_app(tmp_path, monkeypatch)
    monkeypatch.setattr(
        app, "resolve_target", lambda _i: ("jhash", "/nix/store/jhash-x.drv", "/nix/store/out-x")
    )
    monkeypatch.setattr(app, "require_operator_identity", dict)
    monkeypatch.setattr(app, "provisioner_config", lambda: {
        "cache_url": "https://cache.example.test", "build_lock_table": "t",
    })
    monkeypatch.setattr(app, "verified_cache_closure", lambda *_args: False)
    monkeypatch.setattr(app, "job_existing", lambda _job: None)
    monkeypatch.setattr(app, "budget_preflight", lambda *_args: 0.5)
    monkeypatch.setattr(app, "ssm_value", lambda _name: "ami-123")
    monkeypatch.setattr(app, "lock_acquire", lambda *_args: pytest.fail("the lease was taken"))

    def denied(*_args):
        raise NixAwsError("DescribeImages denied")

    monkeypatch.setattr(app, "aws_json", denied)
    with pytest.raises(NixAwsError, match="DescribeImages denied"):
        app._job_submit(".#x", "x86_64-linux", "standard", False, orchestrated=False)


@pytest.mark.skipif(shutil.which("nix") is None, reason="Nix CLI required for a local cache")
def test_cache_check_separates_a_miss_from_an_unverified_result(tmp_path, monkeypatch):
    app = _job_app(tmp_path, monkeypatch)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache-home"))
    monkeypatch.setenv("NIX_CONFIG", "extra-experimental-features = nix-command")
    store, cache = f"local?root={tmp_path / 'store'}", tmp_path / "cache"

    def nix(*args, **kwargs):
        return subprocess.run(["nix", *args], check=True, capture_output=True, text=True, **kwargs).stdout.strip()

    secret = nix("key", "generate-secret", "--key-name", "fixture")
    public = nix("key", "convert-secret-to-public", input=secret)
    (tmp_path / "secret").write_text(secret)
    path = nix("--store", store, "eval", "--impure", "--raw", "--expr", 'builtins.toFile "result" "test"')
    nix("copy", "--from", store, "--to", f"{cache.as_uri()}?secret-key={tmp_path / 'secret'}", path)
    monkeypatch.setattr(app, "provisioner_config", lambda: {
        "build_job_cache_policy": {"trusted_public_keys": [public]},
    })
    assert app.verified_cache_closure(cache.as_uri(), path) is True
    assert app.verified_cache_closure(cache.as_uri(), "/nix/store/" + "a" * 32 + "-missing") is False
    assert app.verified_cache_closure("http://127.0.0.1:1", path) is None
    next((cache / "nar").iterdir()).write_bytes(b"corrupt")
    assert app.verified_cache_closure(cache.as_uri(), path) is None


def test_command_timeout_is_reported_without_a_traceback(monkeypatch, capsys):
    def slow(_args):
        raise subprocess.TimeoutExpired(["nix", "eval"], 180)

    monkeypatch.setattr(cli, "run", slow)
    assert cli.main(["job", "status", "example"]) == 1
    assert "timed out after 180 seconds" in capsys.readouterr().err


@pytest.mark.skipif(shutil.which("rg") is None, reason="ripgrep required")
def test_portability_check_rejects_private_names_without_printing_them(tmp_path):
    script = pathlib.Path(__file__).resolve().parents[2] / "scripts/check-portability.sh"
    names = tmp_path / "names"
    # Stands for a private name, and occurs in the public documentation.
    names.write_text("\nIDENTITY center\n")
    result = subprocess.run(
        ["bash", str(script)], capture_output=True, text=True, check=False,
        env={**os.environ, "NIX_AWS_PRIVATE_NAMES_FILE": str(names)},
    )
    assert result.returncode == 1
    assert "docs/identity-center.md" in result.stderr
    assert "identity center" not in (result.stdout + result.stderr).lower()


def test_successful_local_build_adds_its_times_to_the_advise_history(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    events = [
        {"action": "start", "id": 1, "type": 105, "fields": ["/nix/store/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-here-1.0.drv", ""]},
        {"action": "start", "id": 2, "type": 105, "fields": ["/nix/store/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-remote-1.0.drv", "ssh-ng://builder"]},
        # The builder reports its own activity inside the outer one.
        {"action": "start", "id": 3, "type": 105, "fields": ["/nix/store/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-remote-1.0.drv", ""]},
        {"action": "stop", "id": 3},
        {"action": "stop", "id": 1},
        {"action": "stop", "id": 2},
    ]
    log = "".join(f"@nix {json.dumps(event)}\n" for event in events).encode()
    status = [0]

    class Process:
        def __init__(self, command, **_kwargs):
            self.stdout = io.BytesIO(log)
            self.stdin = io.BytesIO()
            self.command = command

        def wait(self):
            return status[0] if self.command[0] == "nix" else 0

    clock = itertools.count(0, 100)
    monkeypatch.setattr("nix_aws.cli.subprocess.Popen", Process)
    monkeypatch.setattr("nix_aws.cli.time.monotonic", lambda: next(clock))
    monkeypatch.setattr("nix_aws.cli.os.cpu_count", lambda: 12)
    monkeypatch.setattr("nix_aws.advisor.describe", lambda drvs: {
        drv: {"system": "x86_64-linux", "env": {"src": "/s"}, "outputs": {"out": {}}} for drv in drvs})
    app = App(argparse.Namespace())
    history = app.state_dir / "build-history.jsonl"

    status[0] = 1
    app.run_monitored_build(".#x", [])
    assert not history.exists()
    status[0] = 0
    app.run_monitored_build(".#x", [], remote_vcpus=32)
    entries = [json.loads(line) for line in history.read_text().splitlines()]
    # The clock advances 100 s at each recorded start and stop. The inner activity is not counted.
    assert {(entry["name"], entry["vcpus"], entry["seconds"]) for entry in entries} == {
        ("here", 12, 200), ("remote", 32, 200)}
    # A history that cannot be written does not fail a finished build.
    telemetry = app.state_dir / "build-telemetry.jsonl"
    telemetry.unlink()
    telemetry.mkdir()
    assert app.run_monitored_build(".#x", [], remote_vcpus=32) == 0


def test_completed_job_status_records_worker_times_once(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    app = App(argparse.Namespace())
    metrics = {"system": "aarch64-linux", "vcpus": 32, "seconds": 950, "derivations": {"linux-7.2": 944}}
    marker = {"state": "completed", "attempts": 2, "attempt_metrics": {"2": metrics}, "result_path": "/nix/store/r"}
    monkeypatch.setattr(app, "job_state_for_client", lambda _job: {"job_id": "op-1"})
    monkeypatch.setattr(app, "job_marker", lambda _state: marker)
    app.job_status("op-1")
    app.job_status("op-1")
    history = app.state_dir / "build-history.jsonl"
    assert [json.loads(line) for line in history.read_text().splitlines()] == [
        {"name": "linux", "system": "aarch64-linux", "seconds": 944, "vcpus": 32, "source": "op-1"}]


@pytest.fixture
def check_host(monkeypatch):
    """Fake the Nix commands of --check. Returns the commands and the answers to give."""
    commands: list[list[str]] = []
    host = {"sandbox": True, "plan": "", "status": 0}

    def run_command(command, **_kwargs):
        commands.append(command)
        if "config" in command:
            settings = {"system": {"value": "x86_64-linux"}, "extra-platforms": {"value": []},
                        "sandbox": {"value": host["sandbox"]}}
            return subprocess.CompletedProcess(command, 0, json.dumps(settings), "")
        if "--dry-run" in command:
            return subprocess.CompletedProcess(command, 0, "", host["plan"])
        return subprocess.CompletedProcess(command, host["status"], "", "")

    monkeypatch.setattr("nix_aws.cli.subprocess.run", run_command)
    monkeypatch.setattr("nix_aws.advisor.describe", lambda _drvs: pytest.fail("the probe must not start"))
    return commands, host


STEP, LARGE = "/nix/store/a-step.drv", "/nix/store/b-large.drv"
CACHES = {"substituters": ["https://extra.example"], "trusted_public_keys": ["extra:key"]}


def check(system="x86_64-linux"):
    return cli.check_before_paying([STEP], [LARGE], system, CACHES)


def test_check_uses_the_analysis_caches_and_stops_after_a_failed_step(check_host) -> None:
    commands, host = check_host
    host["status"] = 1
    assert check() == 1
    builds = [command for command in commands if "build" in command]
    assert len(builds) == 2
    assert all("https://extra.example" in command and "extra:key" in command for command in builds)
    assert builds[1][-3:] == ["--option", "timeout", "900"]


def test_check_with_nothing_to_do_succeeds_on_any_system(check_host) -> None:
    commands, _host = check_host
    assert cli.check_before_paying([], [], "aarch64-linux", CACHES) == 0
    assert commands == []


@pytest.mark.parametrize(("change", "system", "message"), [
    ({"plan": f"these 2 derivations will be built:\n  {STEP}\n  {LARGE}\n"}, "x86_64-linux", "also build"),
    ({"sandbox": "relaxed"}, "x86_64-linux", "sandbox = true"),
    ({}, "aarch64-linux", "cannot run aarch64-linux"),
])
def test_check_refuses_before_anything_is_built(check_host, capsys, change, system, message) -> None:
    commands, host = check_host
    host.update(change)
    assert check(system) == 1
    assert message in capsys.readouterr().err
    assert not [command for command in commands if "build" in command and "--dry-run" not in command]
