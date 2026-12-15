"""Pure simulation of placement on registered workers."""

from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class Resources:
    cpu: int
    memory_gib: int
    disk_gib: int

    def covers(self, required: "Resources") -> bool:
        return (self.cpu >= required.cpu and self.memory_gib >= required.memory_gib
                and self.disk_gib >= required.disk_gib)

    def remaining(self, used: "Resources") -> "Resources":
        return Resources(self.cpu - used.cpu, self.memory_gib - used.memory_gib,
                         self.disk_gib - used.disk_gib)


@dataclass(frozen=True)
class OperatingHours:
    timezone: str
    start: time
    end: time

    def allows(self, now: datetime) -> bool:
        local_time = now.astimezone(ZoneInfo(self.timezone)).time()
        if self.start <= self.end:
            return self.start <= local_time < self.end
        return local_time >= self.start or local_time < self.end


@dataclass(frozen=True)
class Worker:
    id: str
    system: str
    projects: frozenset[str]
    capabilities: frozenset[str]
    limit: Resources
    # Already adjusted for service reserves, parent limits and running jobs.
    available: Resources
    free_slots: int
    mode: Literal["observe", "enabled", "draining", "disabled"]
    observed_at: datetime
    local_block: str | None = None
    hours: OperatingHours | None = None


@dataclass(frozen=True)
class BuildRequest:
    project: str
    system: str
    required: Resources
    capabilities: frozenset[str] = frozenset()
    aws_approved: bool = False
    aws_budget_cents: int = 0


@dataclass(frozen=True)
class Placement:
    worker_id: str | None
    skipped: dict[str, str]
    cloud_allowed: bool


def _rejection(worker: Worker, job: BuildRequest, now: datetime, max_age: timedelta) -> str | None:
    if job.project not in worker.projects:
        return "project_denied"
    if worker.system != job.system:
        return "wrong_system"
    if not job.capabilities <= worker.capabilities:
        return "missing_capabilities"
    if worker.mode != "enabled":
        return worker.mode
    if not timedelta() <= now - worker.observed_at <= max_age:
        return "stale_probe"
    if worker.local_block:
        return worker.local_block
    if worker.hours and not worker.hours.allows(now):
        return "outside_schedule"
    if worker.free_slots <= 0:
        return "no_free_slot"
    if not worker.limit.covers(job.required):
        return "above_worker_limit"
    if not worker.available.covers(job.required):
        return "insufficient_available_resources"
    return None


def simulate_placement(
    workers: list[Worker], jobs: list[BuildRequest], *, now: datetime, max_age: timedelta,
) -> list[Placement]:
    """Evaluate simultaneous arrivals in queue order against a single snapshot.

    Tentative placements consume slots and resources only within the simulation.
    Cloud eligibility is a policy flag. It leaves quoting and placement to later phases.
    """
    available = {worker.id: worker for worker in workers}
    placements = []
    for job in jobs:
        skipped = {}
        selected = None
        for worker in sorted(available.values(), key=lambda candidate: candidate.id):
            rejection = _rejection(worker, job, now, max_age)
            if rejection is not None:
                skipped[worker.id] = rejection
            elif selected is None:
                selected = worker.id
                available[selected] = replace(
                    worker, free_slots=worker.free_slots - 1,
                    available=worker.available.remaining(job.required),
                )
        placements.append(Placement(selected, skipped, job.aws_approved and job.aws_budget_cents > 0))
    return placements
