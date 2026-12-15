from nix_aws.worker_health import HealthThresholds, ProcHostHealth
from nix_aws.worker_vm import ProtectionSample


def test_legacy_counters_detect_swap_and_critical_memory_without_psi(tmp_path):
    tick = [1]
    healthy = [True]
    meminfo = tmp_path / "meminfo"
    vmstat = tmp_path / "vmstat"
    meminfo.write_text("MemAvailable: 10000 kB\n")
    vmstat.write_text("pswpin 5\npswpout 2\n")
    probe = ProcHostHealth(tmp_path, HealthThresholds(
        reserve_memory_bytes=8 * 2**20, critical_memory_bytes=4 * 2**20,
        reserve_disk_bytes=2**20, max_swap_pages_per_second=10, max_sample_age_seconds=5,
    ), (lambda: healthy[0],), proc=tmp_path, clock=lambda: tick[0])

    assert probe() == ProtectionSample(False, True)
    tick[0] += 1
    vmstat.write_text("pswpin 5\npswpout 30\n")
    assert probe() == ProtectionSample(True, True)
    tick[0] += 1
    meminfo.write_text("MemAvailable: 2048 kB\n")
    assert probe() == ProtectionSample(True, True, True)
    healthy[0] = False
    tick[0] += 1
    assert not probe().services_healthy
    meminfo.unlink()
    assert not probe().services_healthy
