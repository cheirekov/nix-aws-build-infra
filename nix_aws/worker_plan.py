"""Replay a sanitized worker snapshot without accessing a live registry."""

import json
from dataclasses import fields
from datetime import datetime, time, timedelta
from pathlib import Path

from .worker_selection import BuildRequest, OperatingHours, Resources, Worker, simulate_placement


def _timestamp(value: str) -> datetime:
    timestamp = datetime.fromisoformat(value)
    if timestamp.utcoffset() is None:
        raise ValueError("Worker snapshot timestamps require a timezone")
    return timestamp


def _resources(value: dict) -> Resources:
    if set(value) != {field.name for field in fields(Resources)} or any(
        type(amount) is not int or amount < 0 for amount in value.values()
    ):
        raise ValueError("CPU, memory_gib and disk_gib must be non-negative integers")
    return Resources(**value)


def _nonnegative(value: int) -> int:
    if type(value) is not int or value < 0:
        raise ValueError("Worker snapshot counts and costs must be non-negative integers")
    return value


def plan_snapshot(path: Path, system: str) -> dict:
    data = json.loads(path.read_text())
    request = data["request"]
    approved = request.get("aws_approved", False)
    if type(approved) is not bool:
        raise ValueError("aws_approved must be a boolean")
    job = BuildRequest(request["project"], system, _resources(request["required"]),
                       frozenset(request.get("capabilities", [])), approved,
                       _nonnegative(request.get("aws_budget_cents", 0)))
    workers = []
    quotes = {}
    seen = set()
    for item in sorted(data["workers"], key=lambda item: item["id"]):
        alias = f"worker-{len(workers) + 1:04d}"
        if item["id"] in seen:
            raise ValueError("Duplicate worker ID in snapshot")
        seen.add(item["id"])
        quote = item.get("completion_seconds")
        if quote is not None and (len(quote) != 2 or _nonnegative(quote[0]) > _nonnegative(quote[1])):
            raise ValueError("completion_seconds must be an ascending pair of non-negative integers")
        cost = item.get("incremental_cost_cents")
        workers.append(Worker(
            id=alias, system=item["system"], projects=frozenset(item["projects"]),
            capabilities=frozenset(item["capabilities"]), limit=_resources(item["limit"]),
            available=_resources(item["available"]), free_slots=_nonnegative(item["free_slots"]),
            mode=item["mode"], observed_at=_timestamp(item["observed_at"]),
            local_block="local_block" if item.get("local_block") else None,
            hours=OperatingHours(item["hours"]["timezone"], time.fromisoformat(item["hours"]["start"]),
                                 time.fromisoformat(item["hours"]["end"])) if item.get("hours") else None,
        ))
        quotes[alias] = {
            "completion_seconds": quote,
            "incremental_cost_cents": None if cost is None else _nonnegative(cost),
        }
    choice, = simulate_placement(workers, [job], now=_timestamp(data["evaluated_at"]),
                                 max_age=timedelta(seconds=_nonnegative(data["max_age_seconds"])))
    return {
        "mode": "simulation", "selected_worker": choice.worker_id,
        "cloud_allowed": choice.cloud_allowed,
        "workers": [{
            "worker": worker.id,
            "reason": choice.skipped.get(worker.id, "selected" if worker.id == choice.worker_id
                                         else "eligible_alternative"),
            **(quotes[worker.id] if worker.id not in choice.skipped else {
                "completion_seconds": None, "incremental_cost_cents": None,
            }),
        } for worker in workers],
    }
