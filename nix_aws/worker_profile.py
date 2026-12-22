"""Size one attempt from the approved job inside the host operator's profile.

The host supervisor runs this file with the system Python, which can be 3.6.
"""

import json
import sys
from pathlib import Path

GIB = 2**30


def attempt_profile(profile, resources):
    """Return a profile that takes what the job requested and never more than the host allows."""
    limits = dict(profile["limits"])
    output = dict(profile["output"])
    allowed = {"guest_cpus": limits["cpus"], "guest_memory_mib": profile["guest_memory_mib"],
               "guest_disk_bytes": profile["guest_disk_bytes"], "result_disk_bytes": output["max_bytes"]}
    if set(resources) != set(allowed) or any(
            type(value) is not int or not 0 < value <= allowed[field] for field, value in resources.items()):
        raise ValueError("The job resources do not fit the worker profile")
    memory, disk, result = (resources[field] for field in ("guest_memory_mib", "guest_disk_bytes", "result_disk_bytes"))
    # QEMU needs room outside the guest memory. A small guest needs less of it.
    overhead = min(limits["memory_mib"] - profile["guest_memory_mib"], max(2048, memory // 6))
    limits.update(cpus=resources["guest_cpus"], memory_mib=memory + overhead)
    # The file limit covers the disk overlay with its metadata, and a compiler
    # cache volume of up to 64 GiB for a job with a small guest disk.
    limits["disk_bytes"] = min(limits["disk_bytes"], max(disk + disk // 16, 64 * GIB) + 2 * result + GIB)
    output["max_bytes"] = result
    return dict(profile, guest_memory_mib=memory, guest_disk_bytes=disk, output=output, limits=limits)


if __name__ == "__main__":
    base, request = (json.loads(Path(name).read_text()) for name in sys.argv[1:3])
    print(json.dumps(attempt_profile(base, request)))
