"""Run probes of real stdenv packages. A compile phase that runs fails the build."""

import json
import pathlib
import shutil
import subprocess

import pytest

from nix_aws import advisor
from nix_aws.cli import planned_builds

REPO = pathlib.Path(__file__).resolve().parents[2]
NIX = ["nix", "--extra-experimental-features", "nix-command flakes"]
pytestmark = pytest.mark.skipif(shutil.which("nix-build") is None, reason="needs a Nix installation")


def package(attributes):
    nixpkgs = f'(builtins.getFlake "path:{REPO}").inputs.nixpkgs'
    expression = (f'({nixpkgs}.legacyPackages.${{builtins.currentSystem}}.stdenv.mkDerivation '
                  f'({{ name = "nix-aws-probe-test"; dontUnpack = true; }} // {attributes}))')
    drv = subprocess.run([*NIX, "eval", "--impure", "--raw", "--expr", f"{expression}.drvPath"],
                         check=True, capture_output=True, text=True).stdout
    return advisor.probe_spec(advisor.describe([drv])[drv])


@pytest.mark.parametrize("attributes", [
    '{ buildPhase = "exit 1"; installPhase = "exit 1"; }',
    '{ buildPhase = "exit 1"; outputs = [ "out" "dev" ]; }',
    '{ buildPhase = "exit 1"; outputs = [ "out" "dev" ]; __structuredAttrs = true; }',
    '{ preBuildPhases = [ "compile" ]; compile = "exit 1"; }',
    '{ preConfigure = "buildPhase=\'exit 1\'; preBuild="; }',
    '{ preConfigure = "buildPhase=\'exit 1\'; preBuild="; __structuredAttrs = true; }',
    '{ exitHook = "exit 1"; requiredSystemFeatures = [ "no-such-feature" ]; }',
])
def test_probe_stops_before_every_compile_step(attributes):
    assert advisor.probe(package(attributes), [], planned_builds) == 0


def test_probe_reports_a_failing_configure_step():
    spec = package('{ configurePhase = "echo broken; exit 3"; succeedOnFailure = "1"; }')
    assert advisor.probe(spec, [], planned_builds) != 0


def test_probe_refuses_to_build_a_missing_dependency():
    # A new value gives an input that no store or cache has.
    token = json.dumps(str(pathlib.Path.cwd()) + str(shutil.disk_usage("/").used))
    spec = package('{ buildInputs = [ (derivation { name = "nix-aws-unbuilt"; system = builtins.currentSystem; '
                   f'builder = "/bin/sh"; args = [ "-c" "echo > $out" ]; token = {token}; }}) ]; }}')
    assert advisor.probe(spec, [], planned_builds) != 0
