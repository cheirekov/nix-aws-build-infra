import json
import os
import pathlib
import shutil
import subprocess

import pytest

SCRIPT = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "deploy.sh"


@pytest.mark.skipif(shutil.which("jq") is None, reason="jq required by the script")
def test_build_amis_selects_each_architecture_from_the_packer_manifest(tmp_path):
    for name in ("scripts", "infra", "packer", ".deployment", "bin"):
        (tmp_path / name).mkdir()
    shutil.copy(SCRIPT, tmp_path / "scripts" / "deploy.sh")
    (tmp_path / "infra" / "backend.hcl").write_text("")
    (tmp_path / ".deployment" / "terraform.tfvars.json").write_text(json.dumps({
        "aws_region": "eu-central-1", "project_name": "p", "github_owner": "o", "infra_repository_name": "r",
    }))
    for key in ("cache-public-key.txt", "cache-local-public-key.txt"):
        (tmp_path / ".deployment" / key).write_text("key:abc\n")
    # Packer gives every dynamic NixOS source the same name.
    manifest = json.dumps({"builds": [
        {"name": "nixos", "artifact_id": "eu-central-1:ami-0aaa", "custom_data": {"system": "x86_64-linux"}},
        {"name": "nixos", "artifact_id": "eu-central-1:ami-0bbb", "custom_data": {"system": "aarch64-linux"}},
    ]})
    fakes = {
        "git": "echo abc123",
        "packer": f"[ \"$1\" != build ] || echo '{manifest}' > manifest.json",
        "tofu": """case "$*" in
  *builder_ami_parameters) echo '{"x86_64-linux":"/p/ami/x86_64-linux","aarch64-linux":"/p/ami/aarch64-linux"}' ;;
  *builder_ami_parameter) echo /p/ami/current ;;
esac""",
        "aws": 'echo "$*" >> "$CALLS"',
    }
    for name, body in fakes.items():
        path = tmp_path / "bin" / name
        path.write_text(f"#!/usr/bin/env bash\n{body}\n")
        path.chmod(0o755)
    calls = tmp_path / "calls"
    subprocess.run(
        ["bash", str(tmp_path / "scripts" / "deploy.sh"), "build-amis"], check=True,
        env=os.environ | {
            "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}", "CALLS": str(calls),
            "NIX_AWS_INFRA_PROFILE": "admin",
        },
    )
    written = {
        words[words.index("--name") + 1]: words[words.index("--value") + 1]
        for words in (line.split() for line in calls.read_text().splitlines())
    }
    assert written == {
        "/p/ami/x86_64-linux": "ami-0aaa", "/p/ami/current": "ami-0aaa", "/p/ami/aarch64-linux": "ami-0bbb",
    }
