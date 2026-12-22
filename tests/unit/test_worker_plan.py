import json

from nix_aws.cli import parser, run


def test_snapshot_plan_same_in_cli_and_ci_without_initializing_app(tmp_path, monkeypatch, capsys):
    resources = {"cpu": 2, "memory_gib": 8, "disk_gib": 50}
    now = "2026-12-14T20:00:00+02:00"
    worker = {
        "id": "private-host-a", "system": "x86_64-linux", "projects": ["office"],
        "capabilities": ["vm"], "limit": resources, "available": resources,
        "mode": "enabled", "free_slots": 1, "observed_at": now,
        "completion_seconds": [120, 240], "incremental_cost_cents": 2,
    }
    data = {
        "evaluated_at": now, "max_age_seconds": 120,
        "request": {"project": "office", "required": resources, "capabilities": ["vm"]},
        "workers": [worker, worker | {"id": "private-host-b", "local_block": "sensitive-detail"}],
    }
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(json.dumps(data))
    args = parser().parse_args(["plan", "--worker-snapshot", str(snapshot), ".#fixture"])

    def forbidden(*args, **kwargs):
        raise AssertionError("snapshot simulation must stay independent of App, Nix and AWS")

    monkeypatch.setattr("nix_aws.cli.App", forbidden)
    assert run(args) == 0
    cli = capsys.readouterr().out
    monkeypatch.setenv("CI", "true")
    assert run(args) == 0
    assert capsys.readouterr().out == cli
    assert "private-host" not in cli and "sensitive-detail" not in cli
    result = json.loads(cli)
    assert result["selected_worker"] == "worker-0001"
    assert not result["cloud_allowed"]
    assert result["workers"] == [
        {"worker": "worker-0001", "reason": "selected",
         "completion_seconds": [120, 240], "incremental_cost_cents": 2},
        {"worker": "worker-0002", "reason": "local_block",
         "completion_seconds": None, "incremental_cost_cents": None},
    ]
