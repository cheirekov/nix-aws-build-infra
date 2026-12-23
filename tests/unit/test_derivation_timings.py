import json
import os
import pathlib
import shutil
import subprocess
import time

import pytest

SCRIPT = pathlib.Path(__file__).resolve().parents[2] / "packer" / "runtime" / "derivation-timings.sh"


def log_file(root, name, seconds):
    path = root / name[:2] / f"{name[2:]}.drv.bz2"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"")
    end = time.time() + seconds
    os.utime(path, (end, end))
    return path


@pytest.mark.skipif(shutil.which("jq") is None, reason="jq required by the script")
def test_worker_reports_the_longest_builds_since_the_job_started(tmp_path):
    since = int(time.time()) - 1
    first = log_file(tmp_path, "a" * 32 + "-linux-7.2", 900)
    born = subprocess.run(["stat", "-c", "%W", str(first)], check=True, capture_output=True, text=True).stdout
    if born.strip() == "0":
        pytest.skip("the filesystem does not record birth times")
    for index in range(10):
        log_file(tmp_path, f"{index}" * 32 + f"-step-{index}", 10 + index)
    log_file(tmp_path, "b" * 32 + "-instant", 0)

    # A slow download must not take the place of a build.
    store = tmp_path / "store"
    store.mkdir()
    download = "c" * 32 + "-source.tar.gz"
    log_file(tmp_path, download, 5000)
    (store / f"{download}.drv").write_text('Derive([("out","/nix/store/x","sha256","0d5f")],[],[])')
    (store / ("a" * 32 + "-linux-7.2.drv")).write_text('Derive([("out","/nix/store/y","","")],[],[])')

    def timings(start):
        command = f'source "{SCRIPT}"; derivation_timings {start} 5 "{tmp_path}" "{store}"'
        return json.loads(subprocess.run(["bash", "-euo", "pipefail", "-c", command], check=True,
                                         capture_output=True, text=True).stdout)

    result = timings(since)
    assert len(result) == 8 and "instant" not in result and "source.tar.gz" not in result
    assert 900 <= result["linux-7.2"] <= 902
    # Logs from before the job, such as those left in an image, do not count.
    assert timings(since + 3600) == {}
