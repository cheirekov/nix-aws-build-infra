import json
import urllib.error

import pytest

from nix_aws import advisor
from nix_aws.advisor import Option, PublicData
from nix_aws.cli import PROFILES

SYSTEM = "x86_64-linux"
HASH = "a" * 32


def drv(name):
    return f"/nix/store/{HASH}-{name}.drv"


def source_build(*inputs, **env):
    return {"env": {"src": "/nix/store/src", **env}, "outputs": {"out": {}}, "inputDrvs": {item: {} for item in inputs}}


class Timings:
    def __init__(self, **minutes):
        self.minutes = minutes

    def hydra_minutes(self, job, _system):
        return self.minutes.get(job)


BIG = frozenset({"big-parallel"})
LOCAL = Option("local", 16, 30, 0, features=BIG)
WORKER = Option("worker:own", 8, 48, 3, window_hours=24, features=BIG)
SPOT = Option("spot-large", 32, 64, 5, window_hours=10, hourly_usd=(0.6, 0.8), features=BIG)


def analyse(derivations, public=None, history=(), similar=None):
    return advisor.analyse(derivations, SYSTEM, list(history), public or Timings(), similar or {})


@pytest.mark.parametrize(("name", "expected"), [
    ("firefox-unwrapped-153.9.0esr", "firefox-unwrapped"),
    ("webkitgtk-2.54.3+abi=6.0", "webkitgtk"),
    ("nixos-system-host-26.05.19800101.dirty", "nixos-system-host"),
    ("etc", "etc"),
])
def test_package_name_drops_the_version(name, expected):
    assert advisor.package_name(drv(name)) == expected


def test_heavy_build_is_compared_across_routes():
    work = analyse({drv("firefox-unwrapped-162.0"): source_build(requiredSystemFeatures="big-parallel")},
                   Timings(**{"firefox-unwrapped": (78, 95)}))
    local, worker, spot = (advisor.evaluate(work, option) for option in (LOCAL, WORKER, SPOT))
    assert spot["hours"][1] < local["hours"][1] < worker["hours"][1]
    assert local["extra_cost_usd"] == worker["extra_cost_usd"] == [0, 0]
    assert 0 < spot["extra_cost_usd"][0] < spot["extra_cost_usd"][1]
    results = [local, worker, spot]
    assert advisor.recommend(work, results, "cost", 2)["route"] == "worker:own"
    assert advisor.recommend(work, results, "cost", 4)["route"] == "local"
    assert advisor.recommend(work, results, "time", 2)["route"] == "spot-large"


def test_unmeasured_build_stays_unknown():
    work = analyse({drv("custom-tool-1.0"): source_build()})
    result = advisor.evaluate(work, SPOT)
    assert work["unknown"] == ["custom-tool"]
    assert result["hours"] is None and result["extra_cost_usd"] is None
    assert advisor.recommend(work, [result], "cost", 2)["route"] is None


def test_own_measurement_and_explicit_similarity_replace_the_public_guess():
    derivations = {drv("own-browser-1.0"): source_build()}
    public = Timings(chromium=(300, 360))
    guessed = analyse(derivations, public, similar={"own-browser": "chromium"})["known"][0]
    assert guessed["minutes"] == (300, 360) and "chromium" in guessed["source"]
    own = [{"name": "own-browser", "system": SYSTEM, "seconds": 6000, "vcpus": 8}]
    measured = analyse(derivations, public, own, {"own-browser": "chromium"})["known"][0]
    assert measured["minutes"] == pytest.approx((80, 130)) and measured["threads"] == (8, 8)


def test_requirements_exclude_a_route():
    work = analyse({drv("chromium-159.0"): source_build(requiredSystemFeatures="kvm")}, Timings(chromium=(300, 600)))
    problems = " ".join(advisor.evaluate(work, SPOT)["problems"])
    assert "kvm" in problems and "10 h window" in problems
    assert "32 GiB" in " ".join(advisor.evaluate(work, LOCAL)["problems"])


def test_only_steps_before_the_heavy_build_are_checked_first():
    patch, browser, wrapper, tool = drv("fix.patch"), drv("firefox-162.0"), drv("wrapper"), drv("tool-1.0")
    work = analyse({
        patch: {"env": {}, "outputs": {"out": {"hash": "sha256-x"}}},
        browser: source_build(patch), wrapper: {"env": {}, "outputs": {"out": {}}, "inputDrvs": {browser: {}}},
        tool: source_build(),
    }, Timings(firefox=(78, 95)))
    assert work["heavy"] == {browser}
    assert work["early"] == sorted([patch, tool])
    assert work["downloads"] == ["fix.patch"]


def test_spot_types_above_the_price_limit_are_not_offered():
    class Prices:
        def on_demand(self, _region):
            return {"c7i.4xlarge": 0.8148, "m7i.4xlarge": 0.966}

        def spot(self, _region):
            return {"c7i.4xlarge": {"interruption": ">20%", "saving": 0.5},
                    "m7i.4xlarge": {"interruption": "<5%", "saving": 0.4}}

    options = {option.route: option for option in advisor.ec2_options(PROFILES, SYSTEM, "eu-central-1", Prices())}
    assert options["spot-standard"].interruption == ">20%"
    assert options["spot-standard"].hourly_usd[1] < 0.45 + 0.05
    assert not options["on-demand-standard"].available


def test_public_data_is_cached_and_a_reused_result_has_no_time(tmp_path):
    calls = []

    def fetch(url):
        calls.append(url)
        if "staging" in url:
            raise urllib.error.HTTPError(url, 404, "missing", {}, None)
        return json.dumps({"starttime": 0, "stoptime": 4680 if "unstable" in url else 6}).encode()

    now = [1000]
    public = PublicData(tmp_path, fetch, lambda: now[0])
    assert public.hydra_minutes("firefox", SYSTEM) == (78, 78)
    assert public.hydra_minutes("firefox", SYSTEM) == (78, 78)
    assert len(calls) == 3
    now[0] += advisor.WEEK
    public.hydra_minutes("firefox", SYSTEM)
    assert len(calls) == 6


def test_offline_data_stays_unknown_and_is_not_cached(tmp_path):
    def fetch(_url):
        raise OSError("offline")

    public = PublicData(tmp_path / "data", fetch)
    assert public.hydra_minutes("firefox", SYSTEM) is None
    assert public.spot("eu-central-1") == {}
    assert not (tmp_path / "data").exists()


def test_unmeasured_big_parallel_build_is_probed_before_it_is_built():
    patch = drv("fix.patch")
    kernel, modules = drv("own-kernel-7.2"), drv("own-modules-1.0")
    work = analyse({
        patch: {"env": {}, "outputs": {"out": {"hash": "sha256-x"}}},
        kernel: source_build(patch, requiredSystemFeatures="big-parallel"),
        modules: source_build(kernel, requiredSystemFeatures="big-parallel"),
    })
    # The second large build needs the first one, so only the first can be probed now.
    assert work["early"] == [patch]
    assert work["probe"] == [kernel]
    assert work["large"] == {kernel, modules}


def stdenv_derivation(**extra):
    return {
        "name": "x-1", "system": SYSTEM, "builder": "/nix/store/b-bash/bin/bash",
        "args": ["-e", "/nix/store/s-source-stdenv.sh", "/nix/store/d-default-builder.sh"],
        "outputs": {"out": {"path": "/nix/store/o-x"}, "dev": {"path": "/nix/store/o-x-dev"}},
        "inputDrvs": {"/nix/store/i-dep.drv": {"outputs": ["out"], "dynamicOutputs": {}}},
        "inputSrcs": ["/nix/store/src-patch"], **extra,
    }


def test_probe_keeps_the_inputs_and_stops_before_the_compiler():
    env = {"stdenv": "/nix/store/stdenv", "out": "/nix/store/o-x", "dev": "/nix/store/o-x-dev", "dontBuild": "1",
           "requiredSystemFeatures": "big-parallel", "name": "x-1", "system": SYSTEM, "builder": "/b"}
    spec = advisor.probe_spec(stdenv_derivation(env=env))
    stop = advisor.PROBE_STOP
    assert spec["attrs"] == {"stdenv": "/nix/store/stdenv", "dontBuild": "", "preBuildPhases": "nixAwsStopPhase",
                             "nixAwsStopPhase": stop, "buildPhase": stop, "preBuild": stop}
    assert spec["outputs"] == ["out", "dev"] and not spec["structured"]
    assert spec["context"] == {"/nix/store/i-dep.drv": {"outputs": ["out"]},
                               "/nix/store/src-patch": {"path": True}}
    attrs = {"stdenv": "/nix/store/stdenv", "outputs": ["out", "dev"], "env": {"A": "1"}}
    structured = advisor.probe_spec(stdenv_derivation(env={"out": "/o"}, structuredAttrs=attrs))
    assert structured["structured"] and structured["attrs"]["dontBuild"] is False
    assert structured["attrs"]["env"] == {"A": "1"} and "outputs" not in structured["attrs"]


@pytest.mark.parametrize("change", [
    {"env": {"stdenv": "/s", "buildCommand": "make"}},
    {"env": {"stdenv": "/s", "phases": "installPhase"}},
    {"env": {"stdenv": "/s"}, "args": ["/nix/store/custom-builder.sh"]},
    {"env": {}},
])
def test_probe_refuses_a_build_whose_phases_it_cannot_replace(change):
    assert advisor.probe_spec(stdenv_derivation(**change)) is None


def test_history_keeps_the_longest_time_per_package_once_per_source(tmp_path):
    file = tmp_path / "state" / "history.jsonl"
    measured = {"linux-7.2": (SYSTEM, 900.4), "linux-7.2-modules": (SYSTEM, 6), "quick-1.0": (SYSTEM, 0.2)}
    advisor.record_history(file, measured, 32, "job-1")
    advisor.record_history(file, measured, 32, "job-1")
    assert advisor.load_history(file) == [
        {"name": "linux", "system": SYSTEM, "seconds": 900, "vcpus": 32, "source": "job-1"}]


def test_estimates_use_only_recent_own_builds():
    own = [{"name": "tool", "system": SYSTEM, "seconds": seconds, "vcpus": 8}
           for seconds in (9000, 600, 600, 600, 600, 600)]
    measured = analyse({drv("tool-2.0"): source_build()}, history=own)["known"][0]
    assert measured["minutes"] == pytest.approx((8, 13))


def test_times_from_a_bigger_machine_are_scaled_before_a_build_counts_as_small():
    browser = drv("own-browser-1.0")
    own = [{"name": "own-browser", "system": SYSTEM, "seconds": 600, "vcpus": 32}]
    derivations = {browser: source_build()}
    assert analyse(derivations, history=own)["early"] == [browser]
    work = advisor.analyse(derivations, SYSTEM, own, Timings(), {}, 8)
    assert work["early"] == [] and work["probe"] == [browser]
    marked = advisor.analyse({browser: source_build(requiredSystemFeatures="big-parallel")}, SYSTEM, own,
                             Timings(), {}, 128)
    assert marked["probe"] == [browser]
