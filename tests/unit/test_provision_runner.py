import json
import os
import pathlib
import shutil
import subprocess

import pytest

SCRIPT = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "provision-runner.sh"


@pytest.mark.skipif(shutil.which("jq") is None, reason="jq required by the script")
def test_image_without_an_actions_runner_is_refused_before_anything_is_created(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    image = {"Images": [{"RootDeviceName": "/dev/xvda", "Tags": [{"Key": "OperatingSystem", "Value": "NixOS 26.11"}]}]}
    (tmp_path / "image.json").write_text(json.dumps(image))
    fakes = {
        "curl": "echo '{\"token\":\"t\"}'",
        "python3": "echo lease >> \"$CALLS\"",
        "aws": """echo "$1 $2" >> "$CALLS"
case "$*" in
  *config/provisioner*) echo '{"build_lock_table":"locks"}' ;;
  *ami/aarch64-linux*) echo ami-123 ;;
  *describe-images*) cat "$IMAGE" ;;
esac""",
    }
    for name, body in fakes.items():
        path = bin_dir / name
        path.write_text(f"#!/usr/bin/env bash\n{body}\n")
        path.chmod(0o755)
    calls = tmp_path / "calls"
    result = subprocess.run(
        ["bash", str(SCRIPT)], check=False, capture_output=True, text=True,
        env=os.environ | {
            "PATH": f"{bin_dir}:{os.environ['PATH']}", "CALLS": str(calls), "IMAGE": str(tmp_path / "image.json"),
            "GITHUB_APP_TOKEN": "t", "GITHUB_REPOSITORY": "o/r", "GITHUB_RUN_ID": "1",
            "GITHUB_OUTPUT": str(tmp_path / "output"), "RUNNER_PROFILE": "standard-aarch64",
        },
    )
    assert result.returncode == 1
    assert "no GitHub Actions runner" in result.stderr
    assert set(calls.read_text().splitlines()) == {
        "ssm get-parameter", "ec2 describe-images", "ssm delete-parameter",
    }
