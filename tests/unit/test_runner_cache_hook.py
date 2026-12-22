import os
import shlex
import subprocess
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parents[2] / "packer/runtime/post-build-hook.sh"


@pytest.mark.parametrize("exit_code", [0, 1])
def test_hook_distinguishes_derivation_from_upload(tmp_path, exit_code):
    log = tmp_path / "outputs"
    config = tmp_path / "cache.env"
    config.write_text(
        f"NIX_AWS_BUILT_PATHS_FILE={shlex.quote(str(log))}\n"
        "NIX_CACHE_STORE_URL=https://cache.example.test\n"
    )
    fake_nix = tmp_path / "nix"
    fake_nix.write_text(f"#!/bin/sh\nexit {exit_code}\n")
    fake_nix.chmod(0o700)
    hook = HOOK.read_text().replace("/etc/nix-aws-runner/cache.env", shlex.quote(str(config)))
    hook = hook.replace("/nix/var/nix/profiles/default/bin/nix", shlex.quote(str(fake_nix)))
    result = subprocess.run(
        ["bash", "-c", hook], text=True, capture_output=True, check=False,
        env={**os.environ, "DRV_PATH": "/nix/store/example.drv", "OUT_PATHS": "/nix/store/result"},
    )
    assert result.returncode == 0
    assert "derivation_completed" in result.stderr
    assert ("cache_upload_succeeded" in result.stderr) == (exit_code == 0)
    assert ("cache_upload_failed" in result.stderr) == (exit_code != 0)
    assert log.read_text() == "/nix/store/result\n"
