"""Collect private main baselines without editing reviewer records or activating systems."""

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.request import HTTPRedirectHandler, Request, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parent))
import provenance

POLICY = json.loads(Path(__file__).with_name("collector-policy.json").read_bytes())
CHECKS = set(POLICY["checks"])


class CollectionError(ValueError):
    """Only fixed diagnostic codes belong in service logs."""


def require(condition, code):
    if not condition:
        raise CollectionError(code)


def unique(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), "duplicate_json_field")
    return result


def read(path):
    return json.loads(path.read_bytes(), object_pairs_hook=unique)


def now():
    return datetime.now(timezone.utc)


def timestamp(value):
    result = datetime.fromisoformat(value)
    require(result.tzinfo is not None, "missing_timezone")
    return result.astimezone(timezone.utc)


def atomic(path, value):
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".journal-")
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(value, stream, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def health(journal, at, stale_hours):
    require(stale_hours > 0, "invalid_freshness_limit")
    complete = journal.get("lastComplete")
    age = at - timestamp(complete["finished"]) if complete else None
    freshness = (
        "never" if age is None else "invalid" if age < timedelta(0)
        else "stale" if age >= timedelta(hours=stale_hours) else "fresh"
    )
    return {
        "scope": "repository", "runtimeGeneration": "unobserved", "asOf": at.isoformat(),
        "freshness": freshness, "staleAfterHours": stale_hours,
        "lastComplete": complete, "lastAttempt": journal.get("lastAttempt"),
        "reviewerLedgerUpdated": False,
    }


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def github(repo, endpoint):
    request = Request(f"https://api.github.com/repos/{repo}/{endpoint}", headers={
        "Accept": "application/vnd.github+json", "User-Agent": "nixos-security-collector",
    })
    for attempt in range(3):
        try:
            with build_opener(NoRedirect).open(request, timeout=30) as response:
                require(response.status == 200, "upstream_status")
                data = response.read(4 * 1024 * 1024 + 1)
                require(len(data) <= 4 * 1024 * 1024, "upstream_size")
                return json.loads(data, object_pairs_hook=unique)
        except OSError:
            if attempt == 2:
                raise CollectionError("upstream_unavailable") from None
            time.sleep((2, 8)[attempt])


def approved_main(repo):
    require(re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo), "invalid_repository")
    branch = github(repo, "branches/main")
    require(branch["protected"] is True, "main_unprotected")
    sha = branch["commit"]["sha"]
    require(re.fullmatch(r"[0-9a-f]{40}", sha), "invalid_revision")
    checks = github(repo, f"commits/{sha}/check-runs?filter=latest&per_page=100")
    require(checks["total_count"] == len(checks["check_runs"]), "incomplete_checks")
    for name in CHECKS:
        matches = [c for c in checks["check_runs"] if c["name"] == name]
        require(matches and all(c["app"]["id"] == POLICY["appId"] and c["conclusion"] == "success"
                                for c in matches), "main_ci_not_successful")
    return sha


def git(folder, *args):
    return subprocess.check_output(
        ["git", "-c", "credential.helper=", "-c", "core.hooksPath=/dev/null",
          "-c", "core.fsmonitor=false", "-C", str(folder), *args],
        text=True, stderr=subprocess.DEVNULL,
    ).strip()


def untrusted_daemon():
    result = json.loads(subprocess.check_output(
        ["nix", "store", "info", "--json"], text=True, stderr=subprocess.DEVNULL,
    ))
    require(result.get("url") == "daemon" and result.get("trusted") is False,
            "collector_requires_untrusted_daemon_access")


def verifier_arguments(root, revision):
    manifest = root / provenance.MANIFEST
    if manifest.exists() or manifest.is_symlink():
        try:
            identity = provenance.identity(root, manifest)
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            raise CollectionError("invalid_verifier_manifest") from None
        require(identity["sha"] == revision, "unreviewed_verifier")
        return ["--verifier-manifest", str(manifest)], identity
    require(git(root, "rev-parse", "HEAD") == revision
            and not git(root, "status", "--porcelain", "--untracked-files=all"), "unreviewed_verifier")
    return [], None


def verify_run(run, sha, verifier, expected_identity=None):
    status = read(run / "status.json")
    require(status["state"] in ("observed", "review_required"), "incomplete_scan")
    manifest = run / "checksums.json"
    require(hashlib.sha256(manifest.read_bytes()).hexdigest() == status["checksums"], "checksum_mismatch")
    for name, expected in read(manifest).items():
        relative = Path(name)
        require(not relative.is_absolute() and ".." not in relative.parts, "invalid_evidence_path")
        path = run / relative
        require(not path.is_symlink() and path.resolve().is_relative_to(run), "invalid_evidence_path")
        with path.open("rb") as stream:
            require(hashlib.file_digest(stream, "sha256").hexdigest() == expected, "checksum_mismatch")
    inputs = read(run / "inputs.json")
    require(inputs["sources"][0]["sha"] == sha and len(inputs["sources"]) == 1, "unexpected_source")
    require(inputs["verifier"]["sha"] == verifier and inputs["verifier"]["dirty"] is False,
            "unexpected_verifier")
    if expected_identity is not None:
        require(inputs["verifier"] == expected_identity, "unexpected_verifier")
    return status


def prune(runs, keep):
    require(keep >= 2 and shutil.rmtree.avoids_symlink_attacks, "unsafe_retention")
    root = os.open(runs, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    eligible = []
    removed = []
    try:
        for name in os.listdir(root):
            fd = None
            try:
                info = os.stat(name, dir_fd=root, follow_symlinks=False)
                if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
                    continue
                fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root)
                try:
                    os.stat(".retain-db", dir_fd=fd, follow_symlinks=False)
                    continue
                except FileNotFoundError:
                    pass
                source = os.open("status.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
                with os.fdopen(source) as stream:
                    require(stat.S_ISREG(os.fstat(stream.fileno()).st_mode), "unsafe_retention")
                    status = json.load(stream, object_pairs_hook=unique)
                if status["state"] in ("observed", "review_required"):
                    eligible.append((timestamp(status["finished"]), name, info.st_dev, info.st_ino))
            except (OSError, ValueError, KeyError, TypeError):
                continue
            finally:
                if fd is not None:
                    os.close(fd)
        for _, name, device, inode in sorted(eligible, reverse=True)[keep:]:
            fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root)
            try:
                actual = os.fstat(fd)
                require((actual.st_dev, actual.st_ino) == (device, inode), "unsafe_retention")
                try:
                    os.stat(".retain-db", dir_fd=fd, follow_symlinks=False)
                    continue
                except FileNotFoundError:
                    pass
                try:
                    info = os.stat("data", dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
                        and info.st_dev == device, "unsafe_retention")
                shutil.rmtree("data", dir_fd=fd)
                removed.append(name)
            finally:
                os.close(fd)
    finally:
        os.close(root)
    return removed


def collect(config):
    os.umask(0o077)
    require(os.geteuid() != 0, "collector_must_be_unprivileged")
    state = Path(config["state"])
    info = state.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
            and not info.st_mode & 0o077, "unsafe_state_directory")
    fd = os.open(state / "collector.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return locked_collect(config, state)


def locked_collect(config, state):
    remaining = config["bootDelaySeconds"] - time.clock_gettime(time.CLOCK_BOOTTIME)
    if remaining > 0:
        time.sleep(remaining)
    journal_path = state / "journal.json"
    journal = read(journal_path) if journal_path.exists() else {}
    attempt = {"started": now().isoformat(), "state": "running"}
    attempt["collector"] = {
        "config": config,
        "codeSha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "provenanceCodeSha256": hashlib.sha256(Path(provenance.__file__).read_bytes()).hexdigest(),
        "policySha256": hashlib.sha256(Path(__file__).with_name("collector-policy.json").read_bytes()).hexdigest(),
        "pythonExecutable": sys.executable,
        "pythonVersion": sys.version,
    }
    journal["lastAttempt"] = attempt
    atomic(journal_path, journal)
    try:
        untrusted_daemon()
        for location in (state, Path("/nix/store")):
            require(shutil.disk_usage(location).free >= config["minFreeGiB"] * 1024**3, "low_disk_space")
        verifier = Path(config["verifier"])
        provenance_args, verifier_identity = verifier_arguments(verifier, config["verifierRevision"])
        sha = approved_main(config["repository"])
        attempt["source"] = sha
        repo = state / "target"
        repo.mkdir(mode=0o700, exist_ok=True)
        if not (repo / ".git").exists():
            git(repo, "init", "--initial-branch=main")
        git(repo, "fetch", "--no-tags", "--no-recurse-submodules",
            f"https://github.com/{config['repository']}.git",
            "+refs/heads/main:refs/remotes/origin/main")
        require(git(repo, "rev-parse", "origin/main") == sha, "main_moved_during_fetch")
        previous = journal.get("lastComplete")
        if previous:
            require(previous["source"] in git(repo, "rev-list", "--first-parent", sha).splitlines(),
                    "main_history_rewritten")
        git(repo, "checkout", "--detach", "--force", sha)
        runs = state / "runs"
        runs.mkdir(mode=0o700, exist_ok=True)
        logs = state / "attempts"
        logs.mkdir(mode=0o700, exist_ok=True)
        fd, name = tempfile.mkstemp(dir=logs, prefix=now().strftime("%Y%m%dT%H%M%SZ-"))
        with os.fdopen(fd, "w+") as log:
            result = subprocess.run(
                [sys.executable, "-B", verifier / "scripts/security/scan.py", "--repo", repo,
                  "--base", sha, "--state-dir", runs, *provenance_args], stdout=log, stderr=log, check=False,
            )
            log.seek(0)
            paths = [line.removeprefix("Private report directory: ").strip()
                      for line in log if line.startswith("Private report directory: ")]
        require(result.returncode in (0, 3) and len(paths) == 1, "scan_failed")
        run = Path(paths[0])
        require(run.parent == runs and not run.is_symlink(), "invalid_run_path")
        status = verify_run(run, sha, config["verifierRevision"], verifier_identity)
        require(result.returncode == (3 if status["state"] == "review_required" else 0), "scan_status_mismatch")
        complete = {"finished": status["finished"], "source": sha, "verifier": config["verifierRevision"],
                    "state": status["state"], "path": str(run),
                    "collector": attempt["collector"],
                    "statusSha256": hashlib.sha256((run / "status.json").read_bytes()).hexdigest()}
        journal["lastComplete"] = complete
        attempt.update(state=status["state"], finished=now().isoformat())
        atomic(journal_path, journal)
        try:
            journal["prunedDatabaseSnapshots"] = prune(runs, config["keepSnapshots"])
            journal.pop("retentionWarning", None)
        except (OSError, ValueError):
            journal["retentionWarning"] = True
        atomic(journal_path, journal)
        return result.returncode
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        attempt.update(state="failed", finished=now().isoformat(),
                        reason=str(error) if isinstance(error, CollectionError) else type(error).__name__)
        atomic(journal_path, journal)
        return 2


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("collect", "status"))
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--at", help="explicit report time with timezone")
    args = parser.parse_args()
    try:
        config = read(args.config)
        if args.command == "collect":
            code = collect(config)
            print("Collection completed." if code in (0, 3) else "Collection failed; inspect private state.")
            return code
        journal = Path(config["state"]) / "journal.json"
        result = health(read(journal) if journal.exists() else {},
                        timestamp(args.at) if args.at else now(), config["staleHours"])
        try:
            properties = subprocess.check_output(
                ["systemctl", "show", "--property=ActiveState", "--property=Result", "--",
                  "nixos-security-scan.service"], text=True, stderr=subprocess.DEVNULL,
            )
            unit = dict(line.split("=", 1) for line in properties.splitlines() if "=" in line)
            require(set(unit) == {"ActiveState", "Result"}, "incomplete_unit_status")
            result["unit"] = dict(unit, observedAt=now().isoformat())
        except (OSError, ValueError, subprocess.SubprocessError):
            result["unit"] = {"ActiveState": "unknown", "Result": "unknown", "observedAt": now().isoformat()}
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0 if result["freshness"] == "fresh" and result["unit"]["Result"] == "success" else 2
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        print("Collector operation failed; inspect private state.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
