"""Freeze private review projections and explicitly register new evidence generations."""

import argparse
import copy
import ctypes
import hashlib
import json
import os
import pwd
import re
import stat
import sys
import tempfile
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parent))
import triage

HERE = Path(__file__).resolve()
SHA = re.compile(r"[0-9a-f]{64}")
MAX_CONTROL = 4 * 1024**2
MAX_FILE = 256 * 1024**2
MAX_RUN = 1024**3
MAX_BUNDLE = 2 * 1024**3
MAGIC = b"NIXOS-SECURITY-EVIDENCE-1\n"
CODE = ("review.py", "triage.py", "report.py", "snapshot.py", "worker.py")
require = triage.require


def encode(value):
    return (json.dumps(value, indent=2, sort_keys=True) + "\n").encode()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def decode(data):
    return json.loads(data, object_pairs_hook=triage.unique)


def open_dir(path, *, readable=False):
    """Walk from / without following any symlink, including intermediate components."""
    require(path.is_absolute() and ".." not in path.parts, "Use absolute paths without traversal")
    fd = os.open("/", os.O_PATH | os.O_DIRECTORY)
    try:
        for part in path.parts[1:]:
            next_fd = os.open(part, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        if readable:
            next_fd = os.open(".", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        return fd
    except BaseException:
        os.close(fd)
        raise


def regular(fd, name, maximum, *, private=False):
    file_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    try:
        info = os.fstat(file_fd)
        require(stat.S_ISREG(info.st_mode) and info.st_size <= maximum, "Invalid evidence file")
        if private:
            require(info.st_uid == os.geteuid() and not info.st_mode & 0o077,
                    "Control files must be private and reviewer-owned")
        return os.fdopen(file_fd, "rb")
    except BaseException:
        os.close(file_fd)
        raise


def control(path):
    outside_git(path)
    fd = open_dir(path.parent)
    try:
        info = os.fstat(fd)
        require(info.st_uid == os.geteuid() and not info.st_mode & 0o077,
                "Control parent must be private and reviewer-owned")
        with regular(fd, path.name, MAX_CONTROL, private=True) as stream:
            data = stream.read(MAX_CONTROL + 1)
        require(len(data) <= MAX_CONTROL, "Control file too large")
        return data
    finally:
        os.close(fd)


def outside_git(path, *, reviewer=True):
    require(path.is_absolute() and ".." not in path.parts, "Use absolute private paths")
    require(not reviewer or not path.is_relative_to(Path("/var/lib/nixos-security")), "Use reviewer-controlled storage")
    require(not any((p / ".git").exists() for p in (path, *path.parents)),
            "Keep review data outside Git checkouts")


def code_identity():
    return {name: sha(HERE.with_name(name).read_bytes()) for name in CODE}


def interpreter_identity():
    return {"version": sys.version, "executable": str(Path(sys.executable).resolve())}


def relative(name):
    require(isinstance(name, str) and name, "Invalid evidence path")
    path = PurePosixPath(name)
    require(path.parts and not path.is_absolute() and str(path) == name and ".." not in path.parts
            and path.parts[0] != "data", "Invalid evidence path")
    return path


def copy_directory(source, destination, pin):
    """Copy only pinned, regular evidence files. Never follow links or copy DB data."""
    require(isinstance(pin, str) and SHA.fullmatch(pin), "Invalid status digest")
    source_fd = open_dir(source)
    try:
        with regular(source_fd, "status.json", MAX_CONTROL) as stream:
            status_data = stream.read(MAX_CONTROL + 1)
        require(len(status_data) <= MAX_CONTROL, "Status size limit")
        require(sha(status_data) == pin, "Status digest mismatch")
        status = decode(status_data)
        require(status["state"] in ("observed", "review_required"), "Incomplete run")
        with regular(source_fd, "checksums.json", MAX_CONTROL) as stream:
            manifest_data = stream.read(MAX_CONTROL + 1)
        require(len(manifest_data) <= MAX_CONTROL, "Manifest size limit")
        require(sha(manifest_data) == status["checksums"], "Manifest digest mismatch")
        manifest = decode(manifest_data)
        require(isinstance(manifest, dict) and 0 < len(manifest) <= 4096,
                "Invalid evidence manifest")
        require(not {"status.json", "checksums.json"}.intersection(manifest), "Recursive manifest")
        destination.mkdir(mode=0o700)
        (destination / "status.json").write_bytes(status_data)
        (destination / "checksums.json").write_bytes(manifest_data)
        total = len(status_data) + len(manifest_data)
        for name, expected in manifest.items():
            path = relative(name)
            require(isinstance(expected, str) and SHA.fullmatch(expected), "Invalid file digest")
            parent = os.dup(source_fd)
            try:
                for part in path.parts[:-1]:
                    next_fd = os.open(part, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                    os.close(parent)
                    parent = next_fd
                target = destination.joinpath(*path.parts)
                target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                digest = hashlib.sha256()
                size = 0
                with regular(parent, path.name, MAX_FILE) as incoming, target.open("xb") as outgoing:
                    while chunk := incoming.read(1024**2):
                        size += len(chunk)
                        total += len(chunk)
                        require(size <= MAX_FILE and total <= MAX_RUN, "Evidence size limit")
                        digest.update(chunk)
                        outgoing.write(chunk)
                require(digest.hexdigest() == expected, "Evidence digest mismatch")
            finally:
                os.close(parent)
        inputs = decode((destination / "inputs.json").read_bytes())
        require(len(inputs["sources"]) == 1, "Use a baseline scan without candidate revisions")
        require(inputs["verifier"]["dirty"] is False, "Use a clean reviewed verifier")
        return os.fstat(source_fd).st_uid, total
    finally:
        os.close(source_fd)


def frame(stream, maximum):
    size = stream.read(8)
    require(len(size) == 8, "Truncated evidence frame")
    length = int.from_bytes(size, "big")
    require(length <= maximum, "Evidence frame size limit")
    return length


def copy_archive(stream, destination, pin):
    """Read a bounded, uncompressed frame stream, with no archive extraction semantics."""
    require(SHA.fullmatch(pin), "Invalid status digest")
    require(stream.read(len(MAGIC)) == MAGIC, "Unknown evidence stream")
    length = frame(stream, MAX_CONTROL)
    status_data = stream.read(length)
    require(len(status_data) == length and sha(status_data) == pin, "Status digest mismatch")
    status = decode(status_data)
    require(status["state"] in ("observed", "review_required"), "Incomplete run")
    length = frame(stream, MAX_CONTROL)
    manifest_data = stream.read(length)
    require(len(manifest_data) == length and sha(manifest_data) == status["checksums"], "Manifest digest mismatch")
    manifest = decode(manifest_data)
    require(isinstance(manifest, dict) and 0 < len(manifest) <= 4096, "Invalid evidence manifest")
    require(not {"status.json", "checksums.json"}.intersection(manifest), "Recursive manifest")
    destination.mkdir(mode=0o700)
    (destination / "status.json").write_bytes(status_data)
    (destination / "checksums.json").write_bytes(manifest_data)
    total = len(status_data) + len(manifest_data)
    for name, expected in sorted(manifest.items()):
        path = relative(name)
        require(isinstance(expected, str) and SHA.fullmatch(expected), "Invalid file digest")
        length = frame(stream, MAX_FILE)
        total += length
        require(total <= MAX_RUN, "Evidence size limit")
        target = destination.joinpath(*path.parts)
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        digest = hashlib.sha256()
        with target.open("xb") as outgoing:
            while length:
                chunk = stream.read(min(length, 1024**2))
                require(chunk, "Truncated evidence payload")
                length -= len(chunk)
                digest.update(chunk)
                outgoing.write(chunk)
        require(digest.hexdigest() == expected, "Evidence digest mismatch")
    require(not stream.read(1), "Trailing evidence payload")
    inputs = decode((destination / "inputs.json").read_bytes())
    require(len(inputs["sources"]) == 1, "Use a baseline scan without candidate revisions")
    require(inputs["verifier"]["dirty"] is False, "Use a clean reviewed verifier")
    return total


def copy_run(source, destination, pin):
    outside_git(source, reviewer=False)
    parent = open_dir(source.parent)
    try:
        info = os.stat(source.name, dir_fd=parent, follow_symlinks=False)
        if stat.S_ISREG(info.st_mode):
            with regular(parent, source.name, MAX_RUN + 2 * MAX_CONTROL + 128 * 1024, private=True) as stream:
                owner = os.fstat(stream.fileno()).st_uid
                return owner, copy_archive(stream, destination, pin)
        require(stat.S_ISDIR(info.st_mode), "Invalid evidence source")
    finally:
        os.close(parent)
    return copy_directory(source, destination, pin)


def export_run(source, pin, outgoing):
    """May run as the collector: stdout only, with no access to reviewer storage."""
    os.umask(0o077)
    require(os.geteuid() != 0, "Export as the source owner, not root")
    with tempfile.TemporaryDirectory(prefix="security-export-") as temporary:
        root = Path(temporary) / "run"
        copy_run(source, root, pin)
        outgoing.write(MAGIC)
        manifest = decode((root / "checksums.json").read_bytes())
        for name in ("status.json", "checksums.json", *sorted(manifest)):
            path = root / name
            size = path.stat().st_size
            outgoing.write(size.to_bytes(8, "big"))
            with path.open("rb") as stream:
                while chunk := stream.read(1024**2):
                    outgoing.write(chunk)


def materialize(logical, root):
    result = copy.deepcopy(logical)
    for entry in result["runs"]:
        pin = entry["statusSha256"]
        require(SHA.fullmatch(pin) and entry["path"] == "evidence/" + pin, "Invalid archived reference")
        entry["path"] = str(root / entry["path"])
    return result


def projection(logical, root, repo, at, registered, stale_hours):
    ledger = materialize(logical, root)
    result = triage.report(ledger, repo, at)
    last = result["history"][-1]
    result.update(runtimeGeneration="unobserved", sourceLedgerModified=False,
                  automaticDecisions=False, registeredRunCount=registered,
                  pendingRunDigests=[r["statusSha256"] for r in logical["runs"][registered:]],
                  lastComplete={"finished": last["finished"], "source": last["sha"], "state": last["state"]},
                  staleAfterHours=stale_hours,
                  freshness="stale" if (triage.timestamp(at) - triage.timestamp(last["finished"])).total_seconds()
                  >= stale_hours * 3600 else "fresh")
    latest = Path(ledger["runs"][-1]["path"])
    paths = decode((latest / last["sha"] / ledger["host"] / "paths.json").read_bytes())
    pending = set(result["pendingRunDigests"])
    occurrences = result["occurrences"]
    result["reviewQueue"] = {
        "newOccurrences": [o["occurrenceId"] for o in occurrences if o["first"] in pending],
        "expiredAssessments": [o["occurrenceId"] for o in occurrences if o["state"] != "closed" and o.get("assessment", {}).get("state") == "expired"],
        "expiredDeferrals": [o["occurrenceId"] for o in occurrences if o.get("deferral", {}).get("state") == "expired"],
        "kevCandidates": [o["occurrenceId"] for o in occurrences if o["state"] == "observed" and o["observation"]["candidate"]["kev"]],
        "kevUnbound": [n for n, row in enumerate(result["unbound"], 1) if row["candidate"]["kev"]],
        "resolutionCandidates": [o["occurrenceId"] for o in occurrences if o["state"] == "not_detected"
                                  and last["state"] == "observed" and not set(paths).intersection(o["observation"]["outputs"])],
        "coverageReviewRequired": last["state"] == "review_required",
    }
    return result


def no_replace(source, target, parent):
    """Publish one complete directory atomically; never replace even an empty destination."""
    libc = ctypes.CDLL(None, use_errno=True)
    rename = libc.renameat2
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(parent, os.fsencode(source.name), parent, os.fsencode(target.name), 1):
        raise OSError(ctypes.get_errno(), "Cannot publish review generation")


def seal(root, *, readonly=True):
    for path in sorted(root.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        if readonly:
            path.chmod(0o500 if path.is_dir() else 0o400)
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    if readonly:
        root.chmod(0o500)
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def build(args):
    os.umask(0o077)
    require(os.geteuid() != 0 and pwd.getpwuid(os.geteuid()).pw_name != "nixos-security",
            "Run as the independent unprivileged reviewer")
    output = args.out
    outside_git(output)
    parent = open_dir(output.parent, readable=True)
    try:
        info = os.fstat(parent)
        require(info.st_uid == os.geteuid() and not info.st_mode & 0o077,
                "Output parent must be private and reviewer-owned")
        require(not output.exists() and not output.is_symlink(), "Output already exists")
        repo = args.repo.resolve(strict=True)
        main = triage.git(repo, "rev-parse", "refs/remotes/origin/main").decode().strip()
        ledger_bytes = control(args.ledger)
        original = decode(ledger_bytes)
        require(isinstance(original, dict) and isinstance(original.get("runs"), list), "Invalid ledger")
        if args.command == "preview":
            requests_bytes = control(args.runs)
            requests = decode(requests_bytes)
            require(set(requests) == {"host", "runs"} and requests["host"] == original["host"], "Wrong request scope")
            require(isinstance(requests["runs"], list), "Invalid pending runs")
            entries = original["runs"] + requests["runs"]
            plan = {"schema": 1, "host": original["host"], "asOf": triage.timestamp(args.at).isoformat(),
                    "main": main, "scripts": code_identity(), "python": interpreter_identity(),
                    "ledgerSha256": sha(ledger_bytes), "requestsSha256": sha(requests_bytes),
                    "registeredRunCount": len(original["runs"]), "staleHours": args.stale_hours}
        else:
            plan_bytes = control(args.preview / "plan.json")
            require(SHA.fullmatch(args.plan_sha256) and sha(plan_bytes) == args.plan_sha256, "Plan digest mismatch")
            plan = decode(plan_bytes)
            require(set(plan) == {"schema", "host", "asOf", "main", "scripts", "python", "ledgerSha256",
                                  "requestsSha256", "registeredRunCount", "staleHours", "ledger",
                                  "sourceOwners", "reportSha256"} and encode(plan) == plan_bytes,
                    "Invalid preview plan")
            require(plan["schema"] == 1 and plan["scripts"] == code_identity() and plan["python"] == interpreter_identity(),
                    "Verifier changed; prepare a new preview")
            require(plan["main"] == main and plan["ledgerSha256"] == sha(ledger_bytes), "Review inputs changed")
            require(triage.timestamp(args.at) >= triage.timestamp(plan["asOf"]), "Registration predates preview")
            require(plan["host"] == original["host"] and plan["registeredRunCount"] == len(original["runs"]), "Wrong ledger scope")
            for key in ("assessments", "deferrals", "resolutions"):
                require(plan["ledger"][key] == original[key], "Reviewer decisions changed")
            require([r["statusSha256"] for r in plan["ledger"]["runs"][:len(original["runs"])]]
                    == [r["statusSha256"] for r in original["runs"]], "Registered history changed")
            require(control(args.preview / "ledger.json") == encode(materialize(plan["ledger"], args.preview)), "Preview ledger changed")
            require(sha(control(args.preview / "report.json")) == plan["reportSha256"], "Preview report changed")
            entries = materialize(plan["ledger"], args.preview)["runs"]
        require(0 < len(entries) <= 128, "Invalid run count")
        require(type(plan["staleHours"]) is int and plan["staleHours"] > 0, "Invalid freshness limit")
        logical = copy.deepcopy(original)
        logical["runs"] = []
        with tempfile.TemporaryDirectory(prefix=".review-", dir=output.parent) as temporary:
            staging = Path(temporary)
            (staging / "evidence").mkdir(mode=0o700)
            owners = []
            copied = 0
            for number, entry in enumerate(entries, 1):
                with triage.record_context("runs", number):
                    triage.strings(entry, {"path", "statusSha256"})
                    pin = entry["statusSha256"]
                    require(pin not in {r["statusSha256"] for r in logical["runs"]}, "Duplicate run")
                    source = Path(entry["path"])
                    require(not output.is_relative_to(source), "Do not write into incoming evidence")
                    owner, size = copy_run(source, staging / "evidence" / pin, pin)
                    owners.append(owner)
                    copied += size
                    require(copied <= MAX_BUNDLE, "Review bundle size limit")
                    logical["runs"].append({"path": "evidence/" + pin, "statusSha256": pin})
            result = projection(logical, staging, repo, plan["asOf"], plan["registeredRunCount"], plan["staleHours"])
            report_bytes = encode(result)
            if args.command == "preview":
                plan.update(ledger=logical, sourceOwners=owners, reportSha256=sha(report_bytes))
            else:
                require(logical == plan["ledger"] and sha(report_bytes) == plan["reportSha256"], "Projection changed")
            require(control(args.ledger) == ledger_bytes, "Ledger changed during operation")
            require(triage.git(repo, "rev-parse", "refs/remotes/origin/main").decode().strip() == main, "Main changed during operation")
            (staging / "plan.json").write_bytes(encode(plan))
            ledger_output = encode(materialize(logical, output))
            require(max(len(encode(plan)), len(ledger_output), len(report_bytes)) <= MAX_CONTROL,
                    "Review control size limit")
            (staging / "ledger.json").write_bytes(ledger_output)
            (staging / "report.json").write_bytes(report_bytes)
            (staging / "receipt.json").write_bytes(encode({
                "kind": "preview" if args.command == "preview" else "registered",
                "planSha256": sha(encode(plan)), "ledgerSha256": sha(ledger_output),
                "reportSha256": sha(report_bytes), "operatorUid": os.geteuid(),
                "registeredAt": triage.timestamp(args.at).isoformat() if args.command == "accept" else None,
                "sourceLedgerModified": False, "automaticDecisions": False,
                "databaseSnapshotsCopied": False,
            }))
            seal(staging, readonly=args.command == "accept")
            no_replace(staging, output, parent)
            os.fsync(parent)
        return sha(encode(plan))
    finally:
        os.close(parent)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    export = sub.add_parser("export", help="write a verified evidence stream; no reviewer writes")
    export.add_argument("--run", type=Path, required=True)
    export.add_argument("--status-sha256", required=True)
    for name in ("preview", "accept"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--repo", type=Path, default=triage.REPO)
        cmd.add_argument("--ledger", type=Path, required=True)
        cmd.add_argument("--at", required=True, help="explicit time including timezone")
        cmd.add_argument("--out", type=Path, required=True, help="new private directory; never overwritten")
        if name == "preview":
            cmd.add_argument("--runs", type=Path, required=True, help="reviewer-owned pending run request JSON")
            cmd.add_argument("--stale-hours", type=int, default=36)
        else:
            cmd.add_argument("--preview", type=Path, required=True)
            cmd.add_argument("--plan-sha256", required=True, help="digest independently recorded after review")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        require(sys.flags.isolated, "Use isolated Python (-I)")
        if args.command == "export":
            require(not sys.stdout.isatty(), "Redirect evidence into private reviewer storage")
            export_run(args.run, args.status_sha256, sys.stdout.buffer)
            return 0
        pin = build(args)
        print("Preview plan SHA-256: " + pin if args.command == "preview" else "New reviewer generation registered.")
        return 0
    except triage.INPUT_ERRORS as error:
        message = str(error) if isinstance(error, triage.InvalidRecord) else type(error).__name__
        print("Review workflow failed: " + message, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
