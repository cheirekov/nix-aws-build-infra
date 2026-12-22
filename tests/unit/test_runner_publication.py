import subprocess
from pathlib import Path

import pytest

PUBLISH = Path(__file__).resolve().parents[2] / "packer/runtime/publish-result.sh"


@pytest.mark.parametrize(
    ("copy_statuses", "verify_statuses", "deadline", "expected", "operations"),
    [
        ("0", "0", 1200, 0, ["copy", "verify"]),
        ("1", "0", 1200, 0, ["copy", "verify"]),
        ("1 0", "1 0", 1200, 0, ["copy", "verify", "copy", "verify"]),
        ("0", "1 1 0", 1200, 0, ["copy", "verify", "verify", "verify"]),
        ("0", "1 1 1", 1200, 1, ["copy", "verify", "verify", "verify"]),
        ("1 1 1", "1 1", 1200, 1, ["copy", "verify", "copy", "verify", "copy"]),
        ("0", "0", 1005, 75, []),
    ],
)
def test_spot_publishes_verified_result_without_rebuilding(
    copy_statuses, verify_statuses, deadline, expected, operations
):
    script = """
        source "$1"
        read -r -a copies <<<"$2"
        read -r -a verifies <<<"$3"
        copy=0 verify=0 now=1000 budget_deadline=$4
        date() { echo "$now"; }
        sleep() { now=$((now + $1)); }
        timeout() {
            [[ "$1 $2" == '-k 5s' && "${3%s}" -gt 0 &&
                $((now + ${3%s} + 5)) -le "$budget_deadline" ]] || return 99
            shift 3
            if [[ "$2" == copy ]]; then
                [[ "$TMPDIR" == /worker/scratch &&
                    "$*" == 'nix copy --option narinfo-cache-negative-ttl 0 --to signed-cache /nix/store/result' ]] ||
                    return 99
                echo copy
                local rc="${copies[copy]:?unexpected copy}"
                copy=$((copy + 1))
            else
                [[ "$*" == 'nix store verify --store public-cache --sigs-needed 1 --option narinfo-cache-negative-ttl 0 --recursive /nix/store/result' ]] ||
                    return 99
                echo verify
                local rc="${verifies[verify]:?unexpected verify}"
                verify=$((verify + 1))
            fi
            return "$rc"
        }
        publish_result "$4" nix signed-cache public-cache /worker/scratch /nix/store/result
    """
    result = subprocess.run(
        ["bash", "-c", script, "publication-test", str(PUBLISH), copy_statuses,
         verify_statuses, str(deadline)],
        check=False, capture_output=True, text=True, timeout=5,
    )
    assert result.returncode == expected, result.stderr
    assert result.stdout.splitlines() == operations
