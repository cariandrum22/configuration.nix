"""Project private repository observations and operator records at an explicit time."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from report import finding_id
from snapshot import digest, write

HERE = Path(__file__).resolve()
REPO = HERE.parents[2]
REVIEW = {"at", "reviewer", "reason", "evidence"}
ASSESSMENTS = {"affected", "not_affected", "under_investigation", "fixed"}
INPUT_ERRORS = (
    OSError,
    ValueError,
    TypeError,
    AttributeError,
    LookupError,
    OverflowError,
    subprocess.SubprocessError,
)


class InvalidRecord(ValueError):
    """Diagnostics that never include the operator's private values."""


@contextmanager
def record_context(section, number):
    try:
        yield
    except InvalidRecord as exc:
        raise InvalidRecord(f"{section}[{number}] {exc}") from None
    except INPUT_ERRORS as exc:
        raise InvalidRecord(f"{section}[{number}] {type(exc).__name__}") from None


def require(condition, message):
    if not condition:
        raise InvalidRecord(message)


def identifier(*parts):
    data = json.dumps(parts, sort_keys=True, separators=(",", ":")).encode()
    return "sha256:" + hashlib.sha256(data).hexdigest()


def timestamp(value):
    t = datetime.fromisoformat(value)
    require(t.tzinfo is not None, "Missing time zone")
    return t.astimezone(timezone.utc)


def strings(row, keys):
    require(isinstance(row, dict) and set(row) == keys, "Unexpected record fields")
    require(all(isinstance(v, str) and v.strip() for v in row.values()), "Missing record value")


def unique(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs), "Duplicate JSON field")
    return obj


def checked(path, expected):
    data = path.read_bytes()
    require(hashlib.sha256(data).hexdigest() == expected, "Evidence digest mismatch")
    return json.loads(data, object_pairs_hook=unique)


def components(candidates, evidence, paths, coverage):
    """Keep one row per component. Only a direct, mapped observation can carry a review."""
    require(evidence["schema_version"] == 1, "Unknown evidence schema")
    require(isinstance(candidates, list), "Missing candidate list")
    gaps = set(coverage["unresolved"]) | set(coverage.get("ambiguous", {}))
    index = defaultdict(list)
    exact = set()
    observed = set()
    for obs in evidence["observations"]:
        observed.add(obs["finding_id"])
        resolution = obs["resolution"]
        require(resolution in ("exact", "expanded", "unresolved"), "Unknown attribution")
        if resolution == "exact":
            exact.add((obs["finding_id"], obs["component_ref"]))
    for component in evidence["components"]:
        index[component["finding_id"]].append(component)

    require(observed == index.keys(), "Missing component or observation")
    rows = []
    for candidate in candidates:
        advisory, package, version = (candidate[k] for k in ("id", "package", "version"))
        require(
            all(isinstance(v, str) and v.strip() for v in (advisory, package, version)),
            "Missing candidate identity",
        )
        key = finding_id(advisory, package, version)
        require(key == candidate["finding"] and key in index, "Unmatched candidate")
        members = index.pop(key)
        seen = set()
        bound_outputs = set()
        for member in members:
            ref = member["component_id"]
            require(ref not in seen, "Duplicate component")
            seen.add(ref)
            for field in ("output_paths", "patches"):
                require(
                    isinstance(member[field], list)
                    and all(isinstance(v, str) and v.strip() for v in member[field]),
                    "Malformed component paths",
                )
            outputs = sorted(set(member["output_paths"]).intersection(paths))
            patches = sorted(set(member["patches"]))
            bound_outputs.update(outputs)
            # Store metadata can name another derivation of the same output.
            # Do not infer identity from the scanner's package name alone.
            reasons = []
            if not ref or not outputs:
                reasons.append("missing_output")
            if (member["pname"], member["version"]) != (package, version):
                reasons.append("package_mismatch")
            if ref and (
                ref != member["drv_path"]
                or not ref.endswith(".drv")
                or gaps.intersection(outputs)
                or any(
                    ref != coverage["recovered"].get(out, paths[out].get("deriver"))
                    for out in outputs
                )
            ):
                reasons.append("unverified_deriver")
            direct = not reasons and (key, ref) in exact
            reference = identifier("reference-v1", advisory, package, version, patches)
            content = {out: paths[out]["narHash"] for out in outputs}
            finding = identifier("finding-v1", reference, ref, content) if direct else None
            rows.append(
                {
                    "candidate": candidate,
                    "derivation": ref,
                    "outputs": content,
                    "patches": patches,
                    "attribution": "unresolved" if reasons else "exact" if direct else "expanded",
                    "gaps": reasons,
                    "referenceKey": reference,
                    "findingId": finding,
                }
            )
        require(bound_outputs == set(candidate["outputs"]), "Unexpected candidate outputs")
    require(not index, "Evidence has additional components")
    return sorted(rows, key=lambda r: (r["candidate"]["finding"], r["derivation"]))


def git(repo, *args):
    return subprocess.check_output(
        ["git", "--no-replace-objects", "-C", repo, *args], stderr=subprocess.DEVNULL
    )


def load_run(entry, host, repo, main):
    """Only consume the pinned base of a completed scan. Never read candidate directories."""
    strings(entry, {"path", "statusSha256"})
    require(Path(entry["path"]).is_absolute(), "Use an absolute run path")
    run = Path(entry["path"]).resolve(strict=True)
    pin = entry["statusSha256"]
    status = checked(run / "status.json", pin)
    require(status["state"] in ("observed", "review_required"), "Incomplete evidence")
    manifest = checked(run / "checksums.json", status["checksums"])

    def load(name):
        return checked(run / name, manifest[name])

    inputs = load("inputs.json")
    source = inputs["sources"][0]
    sha = source["sha"]
    require(host in inputs["hosts"] and sha in main, "Not a main baseline for this host")
    require(
        git(repo, "rev-parse", sha + "^{tree}").decode().strip() == source["tree"], "Wrong tree"
    )
    lock = git(repo, "show", sha + ":flake.lock")
    require(hashlib.sha256(lock).hexdigest() == source["lockSha256"], "Wrong lock")

    def local(name):
        return load(f"{sha}/{host}/{name}.json")

    paths = local("paths")
    root = local("inventory")["output"]
    require(
        root in paths
        and all(isinstance(p["narHash"], str) and p["narHash"].strip() for p in paths.values()),
        "Incomplete closure",
    )
    rows = components(local("candidates"), local("evidence"), paths, local("coverage"))
    meta = {
        "statusSha256": pin,
        "checksums": status["checksums"],
        "state": status["state"],
        "sha": sha,
        "tree": source["tree"],
        "lockSha256": source["lockSha256"],
        "started": inputs["started"],
        "finished": status["finished"],
        "output": root,
        "narHash": paths[root]["narHash"],
        "verifier": inputs["verifier"],
        "snapshotSha256": manifest["snapshot.json"],
        "toolsSha256": manifest["tools.json"],
    }
    return meta, main[sha], paths.keys(), rows


def records(ledger, section, fields, key, as_of):
    result = {}
    for number, entry in enumerate(ledger[section], 1):
        with record_context(section, number):
            strings(entry, REVIEW | fields | {key})
            require(entry[key] not in result, "Duplicate review")
            when = timestamp(entry["at"])
            require(when <= as_of, "Review after report time")
            if "expires" in fields:
                require(when < timestamp(entry["expires"]), "Empty review interval")
            if "status" in fields:
                require(entry["status"] in ASSESSMENTS, "Invalid assessment")
            if "due" in fields:
                timestamp(entry["due"])
            result[entry[key]] = entry
    return result


def trace_occurrences(host, runs, resolutions, as_of):
    """Only the supplied main observations and explicit resolutions change this history."""
    history = []
    occurrences = []
    opened = {}
    previous = -1
    last_finish = last_resolution = None
    previous_keys = set()
    unbound = []
    for number, (meta, position, paths, rows) in enumerate(runs, 1):
        with record_context("runs", number):
            started, finished = timestamp(meta["started"]), timestamp(meta["finished"])
            require(position >= previous and started <= finished <= as_of, "Invalid baseline order")
            require(last_finish is None or last_finish < started, "Overlapping or replayed run")
            require(
                last_resolution is None or last_resolution < started,
                "Previous resolution must precede this run",
            )
        previous, last_finish, last_resolution = position, finished, None
        current_keys = {r["findingId"] for r in rows if r["findingId"]}
        changes = {
            "opened": len(current_keys - opened.keys()),
            "noLongerDetected": len(previous_keys - current_keys),
            "unbound": sum(r["findingId"] is None for r in rows),
        }
        history.append(dict(meta, changes=changes))
        previous_keys = current_keys
        pin = meta["statusSha256"]
        unbound = []
        for row in rows:
            key = row["findingId"]
            if not key:
                unbound.append(row)
                continue
            if key not in opened:
                occurrence = {
                    "occurrenceId": identifier("repository-v1", host, key, pin),
                    "first": pin,
                    "firstSeen": meta["finished"],
                }
                occurrences.append(occurrence)
                opened[key] = occurrence
            opened[key].update(last=pin, observation=row)

        for key, occurrence in list(opened.items()):
            oid = occurrence["occurrenceId"]
            present = occurrence["last"] == pin
            occurrence["state"] = "observed" if present else "not_detected"
            resolution = resolutions.get(oid)
            if resolution and resolution["statusSha256"] == pin:
                # Absence of a scanner match alone cannot verify a correction.
                require(
                    meta["state"] == "observed"
                    and not present
                    and paths.isdisjoint(occurrence["observation"]["outputs"])
                    and finished <= timestamp(resolution["at"]),
                    "Resolution requires a later complete baseline without the old outputs",
                )
                occurrence.update(state="closed", resolution=resolutions.pop(oid))
                del opened[key]
                last_resolution = max(last_resolution or finished, timestamp(resolution["at"]))

    require(history and not resolutions, "Missing baseline or unmatched resolution")
    return history, occurrences, unbound


def project(ledger, runs, as_of):
    """Fold the supplied baseline history without persisting transitions or reading a clock."""
    host = ledger["host"]
    assessments = records(ledger, "assessments", {"status", "expires"}, "findingId", as_of)
    deferrals = records(ledger, "deferrals", {"due", "expires"}, "occurrenceId", as_of)
    resolutions = records(ledger, "resolutions", {"statusSha256"}, "occurrenceId", as_of)

    history, occurrences, unbound = trace_occurrences(host, runs, resolutions, as_of)
    # A component can be reviewed on another host before its first local observation.
    subjects = {item["observation"]["findingId"] for item in occurrences}
    require(assessments.keys() <= subjects, "Unmatched assessment")
    references = defaultdict(set)
    for item in occurrences:
        row = item["observation"]
        if row["findingId"] in assessments:
            references[row["referenceKey"]].add(row["findingId"])

    for occurrence in occurrences:
        row = occurrence["observation"]
        key = row["findingId"]
        review = assessments.get(key)
        if review:
            state = "current" if as_of < timestamp(review["expires"]) else "expired"
            occurrence["assessment"] = dict(review, state=state)
        occurrence["referenceOnly"] = sorted(references[row["referenceKey"]] - {key})
        decision = deferrals.pop(occurrence["occurrenceId"], None)
        if decision:
            when = timestamp(decision["at"])
            require(timestamp(occurrence["firstSeen"]) <= when, "Deferral predates observation")
            state = "current" if as_of < timestamp(decision["expires"]) else "expired"
            if "resolution" in occurrence:
                require(when < timestamp(occurrence["resolution"]["at"]), "Deferral after closure")
                state = "ended"
            observation_time = (
                timestamp(occurrence["resolution"]["at"]) if state == "ended" else as_of
            )
            occurrence["deferral"] = dict(
                decision,
                state=state,
                originalDueReached=observation_time >= timestamp(decision["due"]),
            )
    require(not deferrals, "Unmatched deferral")
    dispositions = Counter()
    delays = Counter()
    for item in occurrences:
        if item["state"] != "observed":
            continue
        assessment = item.get("assessment", {})
        if assessment.get("state") == "current":
            dispositions[assessment["status"]] += 1
        else:
            dispositions[assessment.get("state", "unreviewed")] += 1
        if "deferral" in item:
            delays[item["deferral"]["state"]] += 1
    return {
        "schema": 1,
        "scope": "repository",
        "host": host,
        "asOf": as_of.isoformat(),
        "history": history,
        "occurrences": occurrences,
        "unbound": unbound,
        "counts": dict(Counter(o["state"] for o in occurrences), unbound=len(unbound)),
        "observedAssessments": dict(dispositions),
        "observedDeferrals": dict(delays),
    }


def report(ledger, repo, at):
    require(
        isinstance(ledger, dict)
        and set(ledger) == {"version", "host", "runs", "assessments", "deferrals", "resolutions"}
        and type(ledger["version"]) is int
        and ledger["version"] == 1,
        "Invalid ledger schema",
    )
    require(
        all(
            isinstance(ledger[k], list) for k in ("runs", "assessments", "deferrals", "resolutions")
        ),
        "Expected record arrays",
    )
    require(re.fullmatch(r"[a-zA-Z0-9_-]+", ledger["host"]), "Invalid host")
    main = git(repo, "rev-list", "--first-parent", "--reverse", "refs/remotes/origin/main")
    positions = {sha: i for i, sha in enumerate(main.decode().splitlines())}

    def runs():
        for number, entry in enumerate(ledger["runs"], 1):
            with record_context("runs", number):
                run = load_run(entry, ledger["host"], repo, positions)
                dirty = run[0]["verifier"].get("dirty")
                require(type(dirty) is bool, "Missing or invalid verifier dirty flag")
            yield run

    result = project(ledger, runs(), timestamp(at))
    result["dirtyVerifierRuns"] = [
        n for n, meta in enumerate(result["history"], 1) if meta["verifier"]["dirty"]
    ]
    return result


def publish(output, result):
    parent = output.parent.stat()
    require(
        parent.st_uid == os.geteuid() and not parent.st_mode & 0o077,
        "Output parent must be private and owned by the current user",
    )
    # Finish writing before reserving the requested name. Never reuse an existing directory.
    with tempfile.TemporaryDirectory(dir=output.parent) as staging:
        pending = Path(staging) / "report.json"
        write(pending, result)
        output.mkdir(mode=0o700)
        try:
            pending.rename(output / "report.json")
        except OSError:
            output.rmdir()
            raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=REPO)
    parser.add_argument("--ledger", required=True, type=Path)
    parser.add_argument("--at", required=True, help="report time with UTC offset")
    parser.add_argument("--out", required=True, type=Path, help="new private directory")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        repo = args.repo.resolve(strict=True)
        root = Path(git(repo, "rev-parse", "--show-toplevel").decode().strip()).resolve()
        output = args.out.resolve()
        ledger_path = args.ledger.resolve(strict=True)
        for path in (ledger_path, output):
            require(
                not any(path.is_relative_to(r) for r in (root, REPO)),
                "Keep private files outside Git checkouts",
            )
        data = ledger_path.read_bytes()
        ledger = json.loads(data, object_pairs_hook=unique)
        result = report(ledger, root, args.at)
        for entry in ledger["runs"]:
            require(
                not output.is_relative_to(Path(entry["path"]).resolve()),
                "Do not write into an evidence run",
            )
        result["ledgerSha256"] = hashlib.sha256(data).hexdigest()
        result["scripts"] = {
            name: digest(HERE.with_name(name))
            for name in ("triage.py", "report.py", "snapshot.py", "worker.py")
        }
        result["python"] = sys.version
        if result["dirtyVerifierRuns"]:
            print(
                "Warning: uncommitted verifier changes in runs",
                result["dirtyVerifierRuns"],
                file=sys.stderr,
            )
        publish(output, result)
    except InvalidRecord as exc:
        print(f"Triage failed. {exc}.", file=sys.stderr)
        return 2
    except INPUT_ERRORS as exc:
        print(
            f"Triage failed ({type(exc).__name__}). Check the private inputs and output path.",
            file=sys.stderr,
        )
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
