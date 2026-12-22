"""Prepare immutable input closures for the offline worker."""

import base64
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
SHARED_INPUT_BYTES = 512 * 1024**2
GIT_PROTOCOL = "public-git-v1"
PUBLIC_REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}")
PUBLIC_INSTALLABLE = re.compile(r"github:([^#]+)/([a-f0-9]{40})#([^#]+)")
PUBLIC_RESULT_LIMIT = 8 * 1024**3
PUBLIC_RESULT_PART_BYTES = 256 * 1024**2
PUBLIC_RESULT_SEGMENT_THRESHOLD = 1024**3
PUBLISHER_RESERVE_BYTES = 1024**3
PUBLISHER_LAMBDA_WORKSPACE_BYTES = 10 * 1024**3
PUBLIC_GIT_TTL_LIMIT = 24 * 3600


def result_parts(size):
    for index, offset in enumerate(range(0, size, PUBLIC_RESULT_PART_BYTES)):
        yield index, offset, min(PUBLIC_RESULT_PART_BYTES, size - offset)


def publisher_workspace_bytes(result_bytes, largest_nar_bytes=None):
    """Budget the imported store, one signed NAR and filesystem overhead."""
    largest = result_bytes if largest_nar_bytes is None else largest_nar_bytes
    return result_bytes + largest + largest // 100 + PUBLISHER_RESERVE_BYTES


def size_result(store_path: str, store: str, *, reference: bool = False) -> dict:
    """Measure an existing closure without realizing outputs or substituting paths."""
    if not STORE_PATH.fullmatch(store_path) or store_path.endswith(".drv"):
        raise ValueError("A realized output store path is required")
    command = ["nix", "--extra-experimental-features", "nix-command", "path-info",
               "--store", store, "--json", "--recursive", store_path]
    try:
        query = subprocess.run(command, capture_output=True, text=True, timeout=180, check=False)
    except subprocess.TimeoutExpired:
        query = None
    if query is None or query.returncode:
        return {"source": "unknown", "store_path": store_path,
                "publisher_limit_bytes": PUBLIC_RESULT_LIMIT,
                "note": "The closure is absent or unreadable from the selected store"}
    paths = json.loads(query.stdout)
    if not isinstance(paths, dict) or store_path not in paths:
        raise ValueError("Nix path-info did not return the requested closure")
    nar_sizes = []
    for path, metadata in paths.items():
        if not STORE_PATH.fullmatch(path) or type(metadata.get("narSize")) is not int or metadata["narSize"] < 1:
            raise ValueError("Incomplete NAR size metadata")
        nar_sizes.append(metadata["narSize"])
    nar_bytes, largest = sum(nar_sizes), max(nar_sizes)
    # Include framing and headroom. A similar build is only a capacity estimate.
    margin = max(64 * 2**20, (nar_bytes + 3) // 4) if reference else 64 * 2**20
    # Apply the same growth assumption to the largest object's own size.
    # A filesystem holding one compressed NAR does not need the total
    # closure's growth allowance for that single object as well.
    largest_margin = (largest * margin + nar_bytes - 1) // nar_bytes if reference else 0
    result_disk = ((nar_bytes + margin + 16 + 511) // 512) * 512
    workspace = publisher_workspace_bytes(result_disk - 16, largest + largest_margin)
    return {
        "source": "comparable_closure" if reference else "measured_nar_metadata",
        "store_path": store_path, "closure_paths": len(paths), "nar_bytes": nar_bytes, "largest_nar_bytes": largest,
        "suggested_result_disk_bytes": result_disk, "result_exchange_host_bytes": 2 * result_disk,
        "publisher_workspace_bytes": workspace,
        "publisher_workspace_limit_bytes": PUBLISHER_LAMBDA_WORKSPACE_BYTES,
        "publisher_limit_bytes": PUBLIC_RESULT_LIMIT,
        "fits_current_publisher": (
            result_disk <= PUBLIC_RESULT_LIMIT and workspace <= PUBLISHER_LAMBDA_WORKSPACE_BYTES
        ),
    }


def nix_lines(*args: str) -> list[str]:
    return subprocess.check_output(args, text=True, timeout=180).splitlines()


def evaluate_offline_target(repo: Path, commit: str, attribute: str, system: str) -> dict:
    source = f"git+{repo.resolve(strict=True).as_uri()}?rev={commit}"
    return evaluate_target(source, commit, attribute, system)


def evaluate_target(source: str, commit: str, attribute: str, system: str) -> dict:
    if not re.fullmatch(r"[a-f0-9]{40}", commit) or not ATTRIBUTE.fullmatch(attribute) or len(attribute) > 160:
        raise ValueError("An exact Git SHA and a simple flake attribute are required")
    if system not in ("x86_64-linux", "aarch64-linux"):
        raise ValueError("Invalid system for an offline input bundle")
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
    return {"protocol": "offline-closure-v1", "commit": commit, "attribute": attribute,
            "system": system, "source_nar_hash": metadata["locked"]["narHash"],
            "drv_path": drv, "store_path": output}


def evaluate_public_git(repository: str, commit: str, attribute: str, system: str) -> dict:
    if not PUBLIC_REPOSITORY.fullmatch(repository):
        raise ValueError("A public GitHub owner/repository is required")
    plan = evaluate_target(f"github:{repository}/{commit}", commit, attribute, system)
    plan.update(protocol=GIT_PROTOCOL, repository=repository)
    validate_git_plan(plan)
    return plan


def prepare_public_git(repository: str, commit: str, attribute: str, system: str, destination: Path) -> dict:
    plan = evaluate_public_git(repository, commit, attribute, system)
    with destination.open("x", encoding="utf-8") as file:
        file.write(json.dumps(plan, sort_keys=True) + "\n")
    return plan


def validate_git_plan(plan: dict) -> None:
    if (set(plan) != {"protocol", "repository", "commit", "attribute", "system", "source_nar_hash",
                     "drv_path", "store_path"} or plan["protocol"] != GIT_PROTOCOL
            or any(not isinstance(value, str) for value in plan.values())
            or not PUBLIC_REPOSITORY.fullmatch(plan["repository"])
            or not re.fullmatch(r"[a-f0-9]{40}", plan["commit"])
            or not ATTRIBUTE.fullmatch(plan["attribute"]) or len(plan["attribute"]) > 160
            or plan["system"] != "x86_64-linux"
            or not re.fullmatch(r"sha256-[A-Za-z0-9+/]{43}=", plan["source_nar_hash"])
            or not STORE_PATH.fullmatch(plan["drv_path"]) or not plan["drv_path"].endswith(".drv")
            or not STORE_PATH.fullmatch(plan["store_path"])):
        raise ValueError("Invalid public Git worker plan")


def git_plan_bytes(wire: dict) -> bytes:
    plan = {key: value for key, value in wire.items() if key not in {"expression_sha256", "trusted_hosts"}}
    validate_git_plan(plan)
    raw = (json.dumps(plan, sort_keys=True) + "\n").encode()
    if "expression_sha256" in wire and hashlib.sha256(raw).hexdigest() != wire["expression_sha256"]:
        raise ValueError("Public Git plan digest does not match the approval")
    return raw


def available_offline_paths(plan: dict) -> list[str]:
    available = set(nix_lines("nix-store", "--query", "--requisites", "--include-outputs", plan["drv_path"]))
    # A previous build may be present in the evaluator's store. Its result is
    # never included, so the guest can distinguish computation from a cache hit.
    available.discard(plan["store_path"])
    if plan["drv_path"] not in available or any(not STORE_PATH.fullmatch(path) for path in available):
        raise ValueError("Input closure is empty or contains an invalid path")
    return sorted(available)


def inspect_offline_inputs(repo: Path, commit: str, attribute: str, system: str) -> dict:
    """Report pilot limits before exporting or uploading the input closure."""
    plan = evaluate_offline_target(repo, commit, attribute, system)
    available = available_offline_paths(plan)
    result = subprocess.run(
        ["nix", "--extra-experimental-features", "nix-command", "path-info", "--json", "--stdin"],
        input="\n".join(available) + "\n", text=True, capture_output=True, check=True, timeout=180,
    )
    details = json.loads(result.stdout)
    if isinstance(details, list):
        details = {entry["path"]: entry for entry in details}
    if not isinstance(details, dict) or set(details) != set(available):
        raise ValueError("Nix path metadata does not match the offline input set")
    sizes = [item.get("narSize") if isinstance(item, dict) else None for item in details.values()]
    if any(type(size) is not int or size <= 0 for size in sizes):
        raise ValueError("Nix returned incomplete NAR size metadata")
    blockers = []
    if system != "x86_64-linux":
        blockers.append("unsupported_shared_architecture")
    if len(available) > MAX_INPUT_PATHS:
        blockers.append("input_path_limit")
    nar_bytes = sum(sizes)
    if nar_bytes > SHARED_INPUT_BYTES:
        blockers.append("input_byte_limit")
    return plan | {
        "input_paths": len(available), "max_input_paths": MAX_INPUT_PATHS,
        "input_nar_bytes": nar_bytes, "max_input_bytes": SHARED_INPUT_BYTES,
        "blockers": blockers,
    }


def prepare_inputs(repo: Path, commit: str, attribute: str, system: str, destination: Path,
                   max_bytes: int, *, cache_probe: Callable[[str], bool] | None = None) -> dict:
    """Evaluate one Git commit and export its .drv and locally available inputs."""
    if not 1 <= max_bytes <= MAX_BUNDLE_BYTES:
        raise ValueError("Invalid input bundle size limit")
    plan = evaluate_offline_target(repo, commit, attribute, system)
    output = plan["store_path"]
    if cache_probe is not None and cache_probe(output):
        return plan | {"state": "cache-hit"}
    available = available_offline_paths(plan)
    if len(available) > MAX_INPUT_PATHS:
        raise ValueError(f"Offline input closure has {len(available)} paths; the limit is {MAX_INPUT_PATHS}")
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".worker-inputs-") as temporary:
        directory = Path(temporary)
        archive = directory / "inputs.export"
        with (archive.open("xb") as stream,
              subprocess.Popen(["nix-store", "--export", *available], stdout=subprocess.PIPE) as export):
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


def stage_approved_inputs(bundle: Path, repository_id: str, profile: str, workload: str,
                          bucket: str, account: str, region: str) -> str:
    """Publish the evaluator's immutable approval after both input objects are present."""
    if (not re.fullmatch(r"[1-9][0-9]{0,19}", repository_id) or not re.fullmatch(r"[0-9]{12}", account)
            or profile not in ("standard", "large") or workload not in ("throughput", "memory-heavy")
            or (workload == "memory-heavy" and profile != "large") or not bucket):
        raise ValueError("Invalid approval authority, repository, or worker profile")
    aws = ("aws", "--region", region, "--no-cli-pager", "--output", "json")
    identity = json.loads("\n".join(nix_lines(*aws, "sts", "get-caller-identity")))
    if identity["Account"] != account:
        raise ValueError("Evaluator credentials do not belong to the approved AWS account")

    plan_file = bundle / "plan.json"
    with plan_file.open("rb") as file:
        raw = file.read(8193)
    if not 1 <= len(raw) <= 8192:
        raise ValueError("Offline closure plan exceeds the staging limit")
    plan = json.loads(raw)
    public_git = plan.get("protocol") == GIT_PROTOCOL
    if public_git:
        raw = git_plan_bytes(plan)
        fields = tuple(plan)
    else:
        validate_plan(plan)
        if plan["system"] != "x86_64-linux" or plan["input_bytes"] > SHARED_INPUT_BYTES:
            raise ValueError("The staged route requires an x86_64 plan with at most 512 MiB of inputs")
        fields = ("protocol", "commit", "attribute", "store_path", "input_sha256", "input_bytes")
    expression = hashlib.sha256(raw).hexdigest()
    approval = {field: plan[field] for field in ("commit", "system", "attribute")}
    approval.update(repository_id=repository_id, profile=profile, workload=workload,
                    worker_plan={field: plan[field] for field in fields} | {"expression_sha256": expression})
    prefix = "prepared-git" if public_git else "prepared"
    key = prefix + "/{repository_id}/{commit}/{system}/{profile}/{workload}/{attribute}.json".format(**approval)

    def put(path, object_key, size, digest):
        checksum = base64.b64encode(bytes.fromhex(digest)).decode()
        target = ("--bucket", bucket, "--expected-bucket-owner", account, "--key", object_key)
        request = subprocess.run(
            [*aws, "s3api", "put-object", *target, "--body", str(path), "--content-length", str(size),
             "--checksum-sha256", checksum, "--if-none-match", "*"],
            capture_output=True, text=True, timeout=600, check=False,
        )
        if request.returncode:
            # A replay is valid only when S3 confirms that the immutable bytes match.
            head = subprocess.run([*aws, "s3api", "head-object", *target, "--checksum-mode", "ENABLED"],
                                  capture_output=True, text=True, timeout=30, check=False)
            if head.returncode:
                raise ValueError(f"Evaluator staging failed for {object_key}: {request.stderr.strip()}")
            observed = json.loads(head.stdout)
            if observed.get("ChecksumSHA256") != checksum or observed.get("ContentLength") != size:
                raise ValueError(f"Evaluator staging conflicts with existing bytes at {object_key}")

    with tempfile.TemporaryDirectory(prefix="nix-evaluator-approval-") as temporary:
        plan_snapshot = Path(temporary) / "plan.json"
        plan_snapshot.write_bytes(raw)
        approval_file = Path(temporary) / "approval.json"
        data = (json.dumps(approval, sort_keys=True) + "\n").encode()
        approval_file.write_bytes(data)
        if not public_git:
            put(bundle / "inputs.export", f"closure-inputs/{plan['input_sha256']}.export",
                plan["input_bytes"], plan["input_sha256"])
            put(plan_snapshot, f"closure-inputs/{expression}.json", len(raw), expression)
        put(approval_file, key, len(data), hashlib.sha256(data).hexdigest())
    return key
