"""Host-side observations for admission and resource protection."""

import shutil
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from .worker_vm import ProtectionSample


@dataclass(frozen=True)
class HealthThresholds:
    reserve_memory_bytes: int
    critical_memory_bytes: int
    reserve_disk_bytes: int
    max_swap_pages_per_second: float
    max_sample_age_seconds: float

    def __post_init__(self):
        if not (0 < self.critical_memory_bytes <= self.reserve_memory_bytes
                and self.reserve_disk_bytes > 0 and self.max_swap_pages_per_second >= 0
                and self.max_sample_age_seconds > 0):
            raise ValueError("Invalid host protection thresholds")


def _counter(path: Path, keys: set[str]) -> dict[str, int]:
    result = {}
    with path.open() as raw:
        for line in raw:
            key, *values = line.split()
            if key.rstrip(":") in keys:
                result[key.rstrip(":")] = int(values[0])
    return result


class ProcHostHealth:
    """Use counters available without PSI or elevated privileges.

    Health checks supplied by the operator must impose their own timeouts.
    """

    def __init__(self, workspace: Path, thresholds: HealthThresholds,
                 checks: Iterable[Callable[[], bool]], *, proc: Path = Path("/proc"),
                 clock: Callable[[], float] = time.monotonic):
        self.workspace = workspace
        self.thresholds = thresholds
        self.proc = proc
        self.clock = clock
        self.checks = tuple(checks)
        self.previous: tuple[float, int] | None = None

    def __call__(self) -> ProtectionSample:
        started = self.clock()
        try:
            available = _counter(self.proc / "meminfo", {"MemAvailable"})["MemAvailable"] * 1024
            swap = _counter(self.proc / "vmstat", {"pswpin", "pswpout"})
            pages = swap["pswpin"] + swap["pswpout"]
            previous, self.previous = self.previous, (started, pages)
            rate = 0.0
            current = True
            if previous is not None:
                elapsed = started - previous[0]
                if 0 < elapsed <= self.thresholds.max_sample_age_seconds and pages >= previous[1]:
                    rate = (pages - previous[1]) / elapsed
                else:
                    current = False
            disk = shutil.disk_usage(self.workspace).free
            services_healthy = all(check() for check in self.checks)
            current = current and self.clock() - started <= self.thresholds.max_sample_age_seconds
        except (OSError, ValueError, KeyError, IndexError):
            return ProtectionSample(True, False)
        return ProtectionSample(
            under_pressure=(available < self.thresholds.reserve_memory_bytes
                            or disk < self.thresholds.reserve_disk_bytes
                            or rate > self.thresholds.max_swap_pages_per_second),
            services_healthy=services_healthy and current,
            memory_critical=available < self.thresholds.critical_memory_bytes,
        )
