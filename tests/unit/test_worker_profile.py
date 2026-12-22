import pytest

from nix_aws.worker_profile import attempt_profile

GIB = 2**30
HOST = {
    "guest_memory_mib": 49152, "minimum_available_mib": 24576, "guest_disk_bytes": 240 * GIB,
    "output": {"nar": "/work/closure.export", "max_bytes": 8 * GIB},
    "limits": {"cpus": 8, "memory_mib": 57344, "disk_bytes": 320 * GIB, "max_tasks": 512},
}


def test_small_job_does_not_take_the_whole_host_profile():
    job = {"guest_cpus": 2, "guest_memory_mib": 4096, "guest_disk_bytes": 16 * GIB, "result_disk_bytes": 4 * GIB}
    sized = attempt_profile(HOST, job)
    assert sized["guest_memory_mib"] == 4096
    assert sized["limits"] == {"cpus": 2, "memory_mib": 6144, "disk_bytes": 73 * GIB, "max_tasks": 512}
    assert sized["output"] == {"nar": "/work/closure.export", "max_bytes": 4 * GIB}
    assert sized["minimum_available_mib"] == 24576
    assert HOST["limits"]["cpus"] == 8


def test_heavy_job_keeps_the_measured_host_envelope():
    job = {"guest_cpus": 8, "guest_memory_mib": 49152, "guest_disk_bytes": 240 * GIB, "result_disk_bytes": 8 * GIB}
    assert attempt_profile(HOST, job) == HOST | {"limits": HOST["limits"] | {"disk_bytes": 272 * GIB}}


@pytest.mark.parametrize("change", [{"guest_cpus": 9}, {"guest_memory_mib": 0}, {"result_disk_bytes": 9 * GIB},
                                    {"guest_cpus": True}, {"extra": 1}])
def test_job_cannot_exceed_or_extend_the_host_profile(change):
    job = {"guest_cpus": 2, "guest_memory_mib": 4096, "guest_disk_bytes": 16 * GIB, "result_disk_bytes": 4 * GIB}
    with pytest.raises(ValueError, match="do not fit"):
        attempt_profile(HOST, job | change)
