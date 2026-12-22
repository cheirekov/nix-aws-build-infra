"""Compare where a Nix target could build: here, on an own worker, or on EC2.

Every duration is a range with a named source. Work without a measurement stays
unknown instead of receiving an invented time.
"""

import gzip
import json
import math
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

HYDRA = "https://hydra.nixos.org/job/"
HYDRA_JOBSETS = ("nixpkgs/unstable/{}", "nixos/trunk-combined/nixpkgs.{}", "nixpkgs/staging-next/{}")
SPOT_ADVISOR = "https://spot-bid-advisor.s3.amazonaws.com/spot-advisor-data.json"
EC2_PRICES = ("https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/ec2/USD/current/"
              "ec2-ondemand-without-sec-sel/{}/Linux/index.json")
REGION_NAMES = {"eu-central-1": "EU%20(Frankfurt)", "us-east-1": "US%20East%20(N.%20Virginia)"}
WEEK = 7 * 86400

# Hydra publishes wall time without the number of threads a build could use.
HYDRA_THREADS = (12, 32)
SERIAL_SHARE = 0.1  # Unpacking, configuring and final linking gain little from more cores.
# Memory a build of this kind needs, mostly while linking.
MEMORY_GIB = (("chromium", 32), ("electron", 32), ("qtwebengine", 32), ("firefox", 16), ("thunderbird", 16),
              ("webkitgtk", 16), ("llvm", 16), ("rustc", 16))
DEFAULT_MEMORY_GIB = 8
HEAVY_MINUTES = 15
OVERHEAD_GB_HOUR = 0.10 / 730  # gp3 storage
PUBLIC_IPV4_HOUR = 0.005


@dataclass(frozen=True)
class Option:
    route: str
    vcpus: int
    memory_gib: float
    start_minutes: float
    window_hours: float | None = None
    hourly_usd: tuple[float, float] = (0.0, 0.0)
    features: frozenset[str] = frozenset()
    interruption: str | None = None
    available: bool = True
    note: str = ""


def package_name(drv: str) -> str:
    """Return firefox-unwrapped for /nix/store/HASH-firefox-unwrapped-162.0.drv."""
    name = drv.rsplit("/", 1)[-1].removesuffix(".drv")
    name = re.sub(r"^[a-z0-9]{32}-", "", name)
    return re.sub(r"-\d[^-]*(?:-.*)?$", "", name) or name


def scale(minutes: tuple[float, float], threads: tuple[float, float], vcpus: int) -> tuple[float, float]:
    """Convert a measured range to another number of threads."""
    return tuple(value * (SERIAL_SHARE + (1 - SERIAL_SHARE) * used / vcpus)
                 for value, used in zip(minutes, threads, strict=True))


def _fetch(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "nix-aws"})
    with urllib.request.urlopen(request, timeout=25) as response:
        data = response.read(64 * 2**20)
    return gzip.decompress(data) if data[:2] == b"\x1f\x8b" else data


class PublicData:
    """Public timings and prices, kept for a week in the user's state directory."""

    def __init__(self, directory: Path, fetch=_fetch, clock=time.time):
        self.directory, self.fetch, self.clock = directory, fetch, clock

    def read(self, name: str, url: str, select):
        file = self.directory / f"{re.sub(r'[^A-Za-z0-9._-]', '_', name)}.json"
        try:
            cached = json.loads(file.read_text())
            if self.clock() - cached["at"] < WEEK:
                return cached["value"]
        except (OSError, ValueError, KeyError, TypeError):
            pass
        try:
            value = select(json.loads(self.fetch(url)))
        except urllib.error.HTTPError as error:
            if error.code != 404:
                return None
            value = None  # Hydra has no such job. Remember that too.
        except (OSError, ValueError, KeyError, TypeError):
            return None
        self.directory.mkdir(parents=True, exist_ok=True)
        file.write_text(json.dumps({"at": self.clock(), "value": value}))
        return value

    def hydra_minutes(self, job: str, system: str) -> tuple[float, float] | None:
        """Return the shortest and longest recorded build. A reused result has no time."""
        found = []
        for jobset in HYDRA_JOBSETS:
            path = jobset.format(job)
            minutes = self.read(f"hydra-{path}-{system}", f"{HYDRA}{path}.{system}/latest",
                                lambda build: (build["stoptime"] - build["starttime"]) / 60)
            if minutes and minutes >= 1:
                found.append(minutes)
        return (min(found), max(found)) if found else None

    def on_demand(self, region: str) -> dict[str, float]:
        if region not in REGION_NAMES:
            return {}
        return self.read(f"ec2-{region}", EC2_PRICES.format(REGION_NAMES[region]), lambda data: {
            entry["Instance Type"]: float(entry["price"])
            for entry in next(iter(data["regions"].values())).values()
        }) or {}

    def spot(self, region: str) -> dict[str, dict]:
        """Return the monthly interruption band and average saving by instance type."""
        def select(data):
            bands = {band["index"]: band["label"] for band in data["ranges"]}
            return {kind: {"interruption": bands[entry["r"]], "saving": entry["s"] / 100}
                    for kind, entry in data["spot_advisor"][region]["Linux"].items()}
        return self.read(f"spot-{region}", SPOT_ADVISOR, select) or {}


def describe(drvs: list[str]) -> dict[str, dict]:
    """Read the derivations that would build, without building anything."""
    if not drvs:
        return {}
    found = {}
    for start in range(0, len(drvs), 200):
        output = subprocess.run(
            ["nix", "--extra-experimental-features", "nix-command", "derivation", "show", *drvs[start:start + 200]],
            check=True, capture_output=True, text=True, timeout=300,
        ).stdout
        data = json.loads(output)
        found.update(data.get("derivations", data))
    return {f"/nix/store/{path.rsplit('/', 1)[-1]}": value for path, value in found.items()}


def _inputs(derivation: dict) -> set[str]:
    drvs = derivation.get("inputDrvs") or (derivation.get("inputs") or {}).get("drvs") or {}
    return {f"/nix/store/{path.rsplit('/', 1)[-1]}" for path in drvs}


def _environment(derivation: dict) -> dict:
    attributes = derivation.get("structuredAttrs") or {}
    return {**attributes, **(derivation.get("env") or {})}


def classify(derivation: dict) -> str:
    if any("hash" in output for output in derivation.get("outputs", {}).values()):
        return "download"
    env = _environment(derivation)
    if env.get("preferLocalBuild") in (True, "1") or env.get("allowSubstitutes") in (False, ""):
        return "small"
    # Generated files and wrappers have neither a source nor a compiler.
    return "build" if env.get("src") or env.get("srcs") or env.get("unpackPhase") else "small"


def features(derivation: dict) -> set[str]:
    value = _environment(derivation).get("requiredSystemFeatures") or ()
    return set(value.split() if isinstance(value, str) else value)


def memory_need(name: str) -> int:
    return next((amount for prefix, amount in MEMORY_GIB if name.startswith(prefix)), DEFAULT_MEMORY_GIB)


def measure(name: str, system: str, history: list[dict], public: PublicData, similar: dict[str, str]) -> dict | None:
    """Find a duration: own measurements first, then Hydra."""
    own = [entry for entry in history if entry["name"] == name and entry["system"] == system]
    if own:
        times = [entry["seconds"] / 60 for entry in own]
        threads = [entry["vcpus"] for entry in own]
        return {"minutes": (min(times) * 0.8, max(times) * 1.3), "threads": (min(threads), max(threads)),
                "source": f"{len(own)} own build(s)"}
    job = similar.get(name, name)
    minutes = public.hydra_minutes(job, system)
    if minutes is None:
        return None
    source = "Hydra" if job == name else f"Hydra, assumed similar to {job}"
    return {"minutes": minutes, "threads": HYDRA_THREADS, "source": source}


def analyse(derivations: dict[str, dict], system: str, history: list[dict], public: PublicData,
            similar: dict[str, str]) -> dict:
    kinds = {drv: classify(value) for drv, value in derivations.items()}
    builds = [drv for drv, kind in kinds.items() if kind == "build"]
    names = sorted({package_name(drv) for drv in builds})
    with ThreadPoolExecutor(max_workers=8) as pool:
        measured = dict(zip(names, pool.map(
            lambda name: measure(name, system, history, public, similar), names), strict=True))
    known, unknown = [], []
    for drv in builds:
        name = package_name(drv)
        if measured[name]:
            known.append({"drv": drv, "name": name, **measured[name]})
        else:
            unknown.append(name)
    heavy = {item["drv"] for item in known if item["minutes"][1] >= HEAVY_MINUTES}
    # Everything that can build before the first heavy derivation starts.
    after = set(heavy)
    changed = True
    while changed:
        changed = False
        for drv, value in derivations.items():
            if drv not in after and _inputs(value) & after:
                after.add(drv)
                changed = True
    needed = set().union(*(features(value) for value in derivations.values())) if derivations else set()
    return {
        "known": known, "unknown": sorted(set(unknown)), "heavy": heavy,
        "early": sorted(set(derivations) - after),
        "downloads": sorted(package_name(drv) for drv, kind in kinds.items() if kind == "download"),
        "features": needed,
        "memory_gib": max((memory_need(item["name"]) for item in known if item["drv"] in heavy),
                          default=max((memory_need(name) for name in unknown), default=2)),
    }


def duration(work: dict, option: Option) -> tuple[float, float] | None:
    """Return minutes to a finished build. None means there is nothing to base it on."""
    if not work["known"]:
        return None if work["unknown"] else (option.start_minutes, option.start_minutes + 5)
    ranges = [scale(item["minutes"], item["threads"], option.vcpus) for item in work["known"]]
    # Independent derivations may overlap. The upper bound assumes that none do.
    return (option.start_minutes + max(low for low, _ in ranges),
            option.start_minutes + sum(high for _, high in ranges))


def evaluate(work: dict, option: Option) -> dict:
    minutes = duration(work, option)
    problems = []
    if missing := work["features"] - option.features:
        problems.append(f"needs {', '.join(sorted(missing))}")
    if option.memory_gib < work["memory_gib"]:
        problems.append(f"needs about {work['memory_gib']} GiB RAM, has {option.memory_gib:g}")
    if minutes and option.window_hours and minutes[1] > option.window_hours * 60:
        problems.append(f"may exceed the {option.window_hours:g} h window")
    if not option.available:
        problems.append(option.note or "not available yet")
    cost = None
    if option.hourly_usd == (0.0, 0.0):
        cost = (0.0, 0.0)
    elif minutes:
        cost = tuple(round(price * value / 60, 2) for price, value in zip(option.hourly_usd, minutes, strict=True))
    return {
        "route": option.route, "vcpus": option.vcpus, "memory_gib": option.memory_gib,
        "hours": [round(value / 60, 1) for value in minutes] if minutes else None,
        "extra_cost_usd": list(cost) if cost else None,
        "spot_interruption_band": option.interruption, "problems": problems,
        "note": option.note if option.available else "",
    }


def recommend(work: dict, results: list[dict], prefer: str, local_hours: float) -> dict:
    usable = [entry for entry in results if not entry["problems"]]
    if not work["known"] and not work["unknown"]:
        return {"route": "local", "reason": "only small steps and downloads remain"}
    if not usable:
        return {"route": None, "reason": "no route meets the requirements"}
    if work["unknown"] and not work["known"]:
        return {"route": None, "reason": "no measured time for the remaining builds; choose after a small trial"}
    local = next((entry for entry in usable if entry["route"] == "local"), None)
    if prefer == "time":
        best = min(usable, key=lambda entry: (entry["hours"][1], entry["extra_cost_usd"][1]))
        return {"route": best["route"], "reason": "shortest upper estimate"}
    if local and local["hours"][1] <= local_hours:
        return {"route": "local", "reason": f"fits the {local_hours:g} h local limit at no extra cost"}
    best = min(usable, key=lambda entry: (entry["extra_cost_usd"][1], entry["hours"][1]) if entry is not local
               else (math.inf, math.inf))
    return {"route": best["route"], "reason": "lowest extra cost outside this computer"
            if best is not local else "only this computer meets the requirements"}


def ec2_options(profiles: dict, system: str, region: str, public: PublicData) -> list[Option]:
    """Quote each managed profile from public prices. The live Spot price may differ."""
    prices, spot = public.on_demand(region), public.spot(region)
    options = []
    order = ("<5%", "5-10%", "10-15%", "15-20%", ">20%")
    for (arch, name), profile in profiles.items():
        if arch != system:
            continue
        types = [kind for kind in profile.instance_types if kind in prices]
        overhead = profile.volume_gb * OVERHEAD_GB_HOUR + PUBLIC_IPV4_HOUR
        quotes = {kind: prices[kind] * (1 - spot[kind]["saving"]) for kind in types if kind in spot}
        common = {"vcpus": profile.vcpus, "memory_gib": profile.memory_gib, "start_minutes": 5,
                  "features": frozenset({"big-parallel", "benchmark"})}
        within = {kind: price for kind, price in quotes.items() if price <= profile.job_spot_hourly_cap}
        if quotes:
            offered = within or quotes
            bands = sorted({spot[kind]["interruption"] for kind in offered}, key=order.index)
            options.append(Option(
                f"spot-{name}", **common, window_hours=profile.ttl_hours,
                hourly_usd=(min(offered.values()) + overhead, max(offered.values()) + overhead),
                interruption=" to ".join(dict.fromkeys((bands[0], bands[-1]))), available=bool(within),
                note="" if within else f"average prices exceed the ${profile.job_spot_hourly_cap:.2f}/h limit",
            ))
        if types:
            options.append(Option(
                f"on-demand-{name}", **common, window_hours=profile.ttl_hours,
                hourly_usd=(min(prices[kind] for kind in types) + overhead,
                            max(prices[kind] for kind in types) + overhead),
                available=False, note="comparison only; the service does not start On-Demand machines",
            ))
    return options


def local_option(system: str) -> Option | None:
    settings = json.loads(subprocess.run(
        ["nix", "--extra-experimental-features", "nix-command", "config", "show", "--json"],
        check=True, capture_output=True, text=True, timeout=30,
    ).stdout)
    native = settings["system"]["value"] == system
    if not native and system not in settings["extra-platforms"]["value"]:
        return None
    memory = {line.split(":")[0]: int(line.split()[1]) / 2**20
              for line in Path("/proc/meminfo").read_text().splitlines() if line.startswith(("MemTotal", "MemAvail"))}
    return Option("local", os.cpu_count() or 1, round(memory["MemTotal"], 1), 0,
                  features=frozenset(settings["system-features"]["value"]),
                  available=native, note=f"{memory['MemAvailable']:.0f} GiB RAM is free now" if native
                  else "runs this architecture only through slow emulation")


def worker_options(file: Path, system: str) -> list[Option]:
    """Read own workers from a private file. Their names never enter the repository."""
    if not file.is_file():
        return []
    return [Option(
        f"worker:{item['name']}", int(item["vcpus"]), float(item["memory_gib"]), 3,
        window_hours=float(item.get("window_hours", 24)),
        features=frozenset(item.get("features", ["big-parallel", "benchmark"])), note=item.get("note", ""),
    ) for item in json.loads(file.read_text())["workers"] if item["system"] == system]


def load_history(file: Path) -> list[dict]:
    if not file.is_file():
        return []
    entries = []
    for line in file.read_text(encoding="utf-8").splitlines():
        try:
            entry = json.loads(line)
            if entry["seconds"] > 0 and entry["vcpus"] > 0 and entry["name"] and entry["system"]:
                entries.append(entry)
        except (ValueError, KeyError, TypeError):
            continue
    return entries


def render(report: dict) -> str:
    lines = [f"Target: {report['installable']}"]
    work = report["work"]
    lines.append(f"To build: {work['derivations']} derivations, {work['heavy_count']} heavy. "
                 f"To download from caches: {work['cached_paths']} paths.")
    for item in work["measured"][:8]:
        low, high = item["minutes"]
        lines.append(f"  {item['name']}: {low:.0f}-{high:.0f} min measured ({item['source']})")
    if work["unknown"]:
        shown = ", ".join(work["unknown"][:8])
        lines.append(f"  No timing for {len(work['unknown'])}: {shown}{' ...' if len(work['unknown']) > 8 else ''}")
    lines.append("")
    rows = [("Route", "vCPU", "RAM", "Hours", "Extra cost", "Spot interruptions", "Remarks")]
    for entry in report["options"]:
        hours = "unknown" if entry["hours"] is None else "{:g}-{:g}".format(*entry["hours"])
        cost = "unknown" if entry["extra_cost_usd"] is None else (
            "none" if entry["extra_cost_usd"][1] == 0 else "${:.2f}-${:.2f}".format(*entry["extra_cost_usd"]))
        rows.append((entry["route"], str(entry["vcpus"]), f"{entry['memory_gib']:g}", hours, cost,
                     entry["spot_interruption_band"] or "-", "; ".join(entry["problems"]) or entry["note"]))
    widths = [max(len(row[index]) for row in rows) for index in range(len(rows[0]) - 1)]
    lines += ["  ".join([*(cell.ljust(width) for cell, width in zip(row, widths, strict=False)), row[-1]]).rstrip()
              for row in rows]
    choice = report["recommendation"]
    lines += ["", f"Suggested: {choice['route'] or 'no automatic choice'} ({choice['reason']})."]
    lines += [f"- {remark}" for remark in report["remarks"]]
    return "\n".join(lines)


def advise(installable: str, system: str, *, state: Path, workers: Path, profiles: dict, region: str,
           caches: dict, parse_dry_run, similar: dict[str, str], prefer: str, local_hours: float) -> dict:
    """Evaluate the target and compare every known route. Nothing is built or submitted."""
    dry = subprocess.run(
        ["nix", "--extra-experimental-features", "nix-command flakes", "build", "--dry-run", "--no-link",
         "--no-accept-flake-config", installable,
         "--option", "extra-substituters", " ".join(caches["substituters"]),
         "--option", "extra-trusted-public-keys", " ".join(caches["trusted_public_keys"])],
        check=False, text=True, capture_output=True, stdin=subprocess.DEVNULL,
    )
    if dry.returncode:
        raise ValueError(f"The target does not evaluate, so no route can build it:\n{dry.stderr.strip()[-1500:]}")
    drvs, cached = parse_dry_run(dry.stdout + dry.stderr)
    derivations = describe(drvs)
    public = PublicData(state / "public-data")
    work = analyse(derivations, system, load_history(state / "build-history.jsonl"), public, similar)
    options = [option for option in (local_option(system),) if option]
    options += worker_options(workers, system) + ec2_options(profiles, system, region, public)
    results = [evaluate(work, option) for option in options]

    remarks = []
    if work["early"] and work["heavy"]:
        remarks.append(f"{len(work['early'])} small steps can build before the heavy ones. "
                       "Run again with --check to find errors in them first.")
    plain = [item["name"] for item in work["known"] if item["drv"] in work["heavy"]
             and "ccache" not in json.dumps(derivations[item["drv"]])]
    if plain:
        remarks.append(f"No compiler cache found in {', '.join(plain)}. An interrupted build starts it again.")
    if not re.match(r"github:[^/]+/[^/]+/[0-9a-f]{40}#", installable):
        remarks.append("An own worker needs an exact public commit: github:OWNER/REPO/COMMIT#TARGET.")
    if work["unknown"]:
        remarks.append("Builds without a timing are not included in the hours or the cost.")
    remarks.append("EC2 costs use public average prices. Interruption bands are monthly rates by machine type.")
    return {
        "installable": installable, "system": system,
        "work": {
            "derivations": len(drvs), "cached_paths": len(cached), "heavy_count": len(work["heavy"]),
            "measured": [{key: item[key] for key in ("name", "minutes", "threads", "source")}
                         for item in sorted(work["known"], key=lambda item: -item["minutes"][1])],
            "unknown": work["unknown"], "downloads": work["downloads"], "check_first": work["early"],
            "required_memory_gib": work["memory_gib"], "required_features": sorted(work["features"]),
        },
        "options": results, "recommendation": recommend(work, results, prefer, local_hours), "remarks": remarks,
    }
