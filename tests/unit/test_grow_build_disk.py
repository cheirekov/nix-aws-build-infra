import subprocess
from pathlib import Path

import pytest

GROW = Path(__file__).resolve().parents[2] / "packer/runtime/grow-build-disk.sh"
GIB = 2**30


@pytest.mark.parametrize(("disk_gib", "resize_expected"), [(150, False), (200, True)])
def test_boot_partitions_before_root_are_not_growth_space(disk_gib, resize_expected):
    # Sizes from an Ubuntu 24.04 worker with a 150 GiB root volume.
    start, part_bytes = 2099200, 312473567 * 512
    output = subprocess.run(
        ["bash", "-c", 'source "$1"; unclaimed_tail_bytes "$2" "$3" "$4"', "_", str(GROW),
         str(disk_gib * GIB), str(start), str(part_bytes)],
        check=True, capture_output=True, text=True,
    ).stdout
    assert disk_gib * GIB - part_bytes > GIB
    assert (int(output) > GIB) is resize_expected
