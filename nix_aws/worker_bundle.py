"""Prepare immutable input closures for the offline worker."""

import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path

STORE_PATH = re.compile(r"/nix/store/[0123456789abcdfghijklmnpqrsvwxyz]{32}-[A-Za-z0-9+._?=-]{1,211}")
ATTRIBUTE = re.compile(r"[A-Za-z0-9_+-]+(?:\.[A-Za-z0-9_+-]+)*")
CHUNK_SIZE = 1024**2
MAX_BUNDLE_BYTES = 4 * 1024**3
MAX_INPUT_PATHS = 4096


def nix_lines(*args: str) -> list[str]:
    return subprocess.check_output(args, text=True, timeout=180).splitlines()


def prepare_inputs(repo: Path, commit: str, attribute: str, system: str, destination: Path,
                   max_bytes: int, *, cache_probe: Callable[[str], bool] | None = None) -> dict:
    """Evaluate one Git commit and export its .drv and locally available inputs."""
    if not re.fullmatch(r"[a-f0-9]{40}", commit) or not ATTRIBUTE.fullmatch(attribute) or len(attribute) > 160:
        raise ValueError("An exact Git SHA and a simple flake attribute are required")
    if system not in ("x86_64-linux", "aarch64-linux") or not 1 <= max_bytes <= MAX_BUNDLE_BYTES:
        raise ValueError("Invalid system or input bundle size limit")
    source = f"git+{repo.resolve(strict=True).as_uri()}?rev={commit}"
    options = (
        "--extra-experimental-features", "nix-command flakes", "--option", "accept-flake-config", "false",
        "--option", "allow-import-from-derivation", "false", "--option", "builders", "",
        "--option", "post-build-hook", "", "--no-update-lock-file", "--no-write-lock-file",
    )
    metadata = json.loads("\n".join(nix_lines("nix", "flake", "metadata", "--json", *options, source)))
    if metadata.get("locked", {}).get("rev") != commit:
        raise ValueError("The evaluator did not lock the requested commit")
    evaluated = json.loads("\n".join(nix_lines(
        "nix", "eval", "--json", *options, f"{source}#{attribute}", "--apply",
        "pkg: { drvPath = pkg.drvPath; storePath = pkg.outPath; inherit (pkg) system; }",
    )))
    drv = evaluated["drvPath"]
    output = evaluated["storePath"]
    if (evaluated["system"] != system or not STORE_PATH.fullmatch(drv)
            or not drv.endswith(".drv") or not STORE_PATH.fullmatch(output)):
        raise ValueError("The target must have one static out path for the requested system")
    derivations = json.loads("\n".join(nix_lines(
        "nix", "--extra-experimental-features", "nix-command", "derivation", "show", drv,
    )))
    if "derivations" in derivations:
        derivation = derivations["derivations"][Path(drv).name]
    else:
        derivation = derivations[drv]
    outputs = derivation["outputs"]
    resolved = outputs.get("out", {}).get("path")
    if (derivation["system"] != system or set(outputs) != {"out"}
            or resolved not in (output, Path(output).name)):
        raise ValueError("The target must have one static out path for the requested system")
    plan = {"protocol": "offline-closure-v1", "commit": commit, "attribute": attribute,
            "system": system, "source_nar_hash": metadata["locked"]["narHash"],
            "drv_path": drv, "store_path": output}
    if cache_probe is not None and cache_probe(output):
        return plan | {"state": "cache-hit"}
    available = set(nix_lines("nix-store", "--query", "--requisites", "--include-outputs", drv))
    # A previous build may be present in the evaluator's store. Its result is
    # never included, so the guest can distinguish computation from a cache hit.
    available.discard(output)
    if drv not in available or len(available) > MAX_INPUT_PATHS or any(not STORE_PATH.fullmatch(p) for p in available):
        raise ValueError("Input closure is empty, oversized, or contains an invalid path")
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".worker-inputs-") as temporary:
        directory = Path(temporary)
        archive = directory / "inputs.export"
        with (archive.open("xb") as stream,
              subprocess.Popen(["nix-store", "--export", *sorted(available)], stdout=subprocess.PIPE) as export):
            try:
                plan["input_bytes"], plan["input_sha256"] = copy_and_hash(export.stdout, stream, max_bytes)
                if export.wait() != 0:
                    raise ValueError("Nix could not export the input closure")
            finally:
                if export.poll() is None:
                    export.kill()
        validate_plan(plan)
        (directory / "plan.json").write_text(json.dumps(plan, sort_keys=True) + "\n")
        destination.mkdir(mode=0o700)
        try:
            archive.rename(destination / archive.name)
            (directory / "plan.json").rename(destination / "plan.json")
        except OSError:
            (destination / archive.name).unlink(missing_ok=True)
            destination.rmdir()
            raise
    return plan


def validate_plan(plan: dict) -> None:
    if (plan.get("protocol") != "offline-closure-v1"
            or not re.fullmatch(r"[a-f0-9]{40}", plan["commit"])
            or not ATTRIBUTE.fullmatch(plan["attribute"]) or len(plan["attribute"]) > 160
            or plan["system"] not in ("x86_64-linux", "aarch64-linux")
            or not re.fullmatch(r"sha256-[A-Za-z0-9+/]{43}=", plan["source_nar_hash"])
            or not STORE_PATH.fullmatch(plan["drv_path"]) or not plan["drv_path"].endswith(".drv")
            or not STORE_PATH.fullmatch(plan["store_path"])
            or type(plan["input_bytes"]) is not int or not 1 <= plan["input_bytes"] <= MAX_BUNDLE_BYTES
            or not re.fullmatch(r"[a-f0-9]{64}", plan["input_sha256"])):
        raise ValueError("Invalid approved input closure plan")


def copy_and_hash(source, destination, limit: int) -> tuple[int, str]:
    digest = hashlib.sha256()
    length = 0
    while chunk := source.read(CHUNK_SIZE):
        length += len(chunk)
        if length > limit:
            raise ValueError("Input closure exceeds the approved size")
        destination.write(chunk)
        digest.update(chunk)
    if not length:
        raise ValueError("Empty input closure")
    return length, digest.hexdigest()


def prepare_input_disk(plan: dict, archive: Path, disk: Path) -> None:
    """Snapshot verified bytes to a sector-aligned, read-only guest device."""
    with os.fdopen(os.open(archive, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise ValueError("Input archive must be a regular file")
        with disk.open("xb") as out:
            size, digest = copy_and_hash(source, out, plan["input_bytes"])
            if (size, digest) != (plan["input_bytes"], plan["input_sha256"]):
                raise ValueError("Input archive disagrees with the approved digest or length")
            out.write(bytes(-size % 512))
