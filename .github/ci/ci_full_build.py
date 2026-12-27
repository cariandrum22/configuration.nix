"""Reuse direct build evidence from successful CI runs, one host at a time."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import full_build as trial

WORKFLOW = ".github/workflows/ci.yml"
JOB = "Build NixOS systems"
VERIFIER_FILES = (WORKFLOW, trial.WORKFLOW, ".github/ci")
SHA = re.compile(r"[0-9a-f]{40}")


def api(endpoint):
    return json.loads(trial.read("gh", "api", endpoint))


def commit(rev):
    trial.require(isinstance(rev, str) and SHA.fullmatch(rev), "Invalid commit identity")
    try:
        trial.read("git", "cat-file", "-e", rev + "^{commit}")
    except subprocess.CalledProcessError:
        trial.read("git", "fetch", "--no-tags", "--quiet", "origin", rev)
    return rev


def ancestor(base, head):
    try:
        trial.read("git", "merge-base", "--is-ancestor", base, head)
        return True
    except subprocess.CalledProcessError:
        return False


def same_verifier(base, head):
    try:
        trial.read("git", "diff", "--quiet", base, head, "--", *VERIFIER_FILES)
        return True
    except subprocess.CalledProcessError:
        return False


def receipt(log):
    # Match actual timestamped output, excluding shell source and Nix diagnostics.
    lines = [line.split("Z ", 1)[1] for line in log.splitlines()
              if re.match(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d+Z ", line)]
    values = {}
    for key in ("receipt", "target", "verifier"):
        found = [line.removeprefix(f"CI {key} — ") for line in lines
                  if line.startswith(f"CI {key} — ")]
        trial.require(len(found) == 1, "Incomplete CI receipt")
        values[key] = found[0]
    trial.require(values["receipt"] == "1", "Unknown CI receipt")
    built = [line.removeprefix("CI built host — ") for line in lines
              if line.startswith("CI built host — ")]
    trial.require(built and len(built) == len(set(built))
                  and set(built) <= set(trial.HOSTS), "Invalid built host receipt")
    return values["target"], values["verifier"], built


def evidence(run, repo, head, authority):
    trial.require(
        run["repository"]["full_name"] == run["head_repository"]["full_name"] == repo
        and run["path"] == WORKFLOW and run["status"] == "completed"
        and run["conclusion"] == "success" and run["event"] in ("push", "pull_request")
        and isinstance(run["id"], int) and run["id"] > 0
        and isinstance(run["run_attempt"], int) and run["run_attempt"] > 0,
        "Unexpected CI run",
    )
    source = commit(run["head_sha"])
    trial.require(ancestor(source, head), "CI source is outside candidate history")
    endpoint = f"repos/{repo}/actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs?per_page=100"
    jobs = api(endpoint)
    trial.require(jobs["total_count"] == len(jobs["jobs"]), "Incomplete CI jobs")
    matched = [job for job in jobs["jobs"] if job["name"] == JOB]
    trial.require(len(matched) == 1, "Missing CI build job")
    job = matched[0]
    passed = {s["name"] for s in job["steps"] if s["conclusion"] == "success"}
    trial.require(
        job["conclusion"] == "success" and job["head_sha"] == source
        and {"Select hosts from verified build history", "Build selected systems"} <= passed
        and isinstance(job["id"], int) and job["id"] > 0,
        "Expected a successful actual build",
    )
    target, verifier, built = receipt(trial.read(
        "gh", "api", f"repos/{repo}/actions/jobs/{job['id']}/logs"
    ))
    commit(target)
    commit(verifier)
    if run["event"] == "push":
        trial.require(run["head_branch"] == "main" and target == source == verifier,
                      "Unexpected main receipt")
    else:
        parents = trial.read("git", "rev-list", "--parents", "-n", "1", target).split()
        trial.require(parents == [target, verifier, source] and ancestor(verifier, head),
                      "Unexpected PR merge receipt")
    trial.require(same_verifier(verifier, target) and same_verifier(verifier, authority),
                  "Verifier changed")
    return {"run": run["id"], "target": target, "hosts": built}


def history(repo, head, authority):
    try:
        runs = api(f"repos/{repo}/actions/workflows/ci.yml/runs?status=success&per_page=20")
    except (ValueError, subprocess.CalledProcessError):
        trial.summary("CI history unavailable — building all hosts")
        return []
    verified = []
    for run in runs["workflow_runs"]:
        try:
            verified.append(evidence(run, repo, head, authority))
        except (trial.TrialError, KeyError, TypeError, ValueError, subprocess.CalledProcessError):
            # Missing logs or inaccessible merge commits cannot authorize a skip.
            continue
    return verified


def choose(current, records, evaluate):
    selected = current.copy()
    reused = {}
    for record in records:
        if not set(record["hosts"]) & selected.keys():
            continue
        try:
            previous = evaluate(record["target"], baseline=True)
        except (trial.TrialError, OSError, subprocess.SubprocessError):
            continue
        for host in record["hosts"]:
            if host in selected and previous[host] == current[host]:
                del selected[host]
                reused[host] = record["run"]
    return selected, reused


def plan(path):
    head = commit(os.environ["GITHUB_SHA"])
    authority = commit(os.environ["CI_VERIFIER_SHA"])
    trial.require(trial.read("git", "rev-parse", "HEAD") == head, "Checkout mismatch")
    verifier_dir = Path(__file__).resolve().parents[2]
    trial.require(trial.read("git", "-C", str(verifier_dir), "rev-parse", "HEAD") == authority,
                  "Verifier checkout mismatch")
    trial.require(ancestor(authority, head), "Verifier is outside candidate history")
    records = []
    if same_verifier(authority, head):
        records = history(os.environ["GITHUB_REPOSITORY"], head, authority)
    else:
        trial.summary("Verifier changed — building all hosts")
    os.environ.pop("GH_TOKEN", None)
    trial.check_cache()
    current = trial.evaluate(head)
    selected, reused = choose(current, records, trial.evaluate)
    with path.open("x", encoding="utf-8") as f:
        json.dump(selected, f)
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
        print(f"count={len(selected)}", file=f)
    for host, run in sorted(reused.items()):
        trial.summary(f"CI reused host — {host} from run {run}")
    trial.summary(f"Selected hosts — {', '.join(selected) or 'none'}")
    trial.summary("CI receipt — 1")
    trial.summary(f"CI target — {head}")
    trial.summary(f"CI verifier — {authority}")


def build(path):
    selected = json.loads(path.read_text(encoding="utf-8"))
    trial.build(path)
    for host in sorted(selected):
        trial.summary(f"CI built host — {host}")


if __name__ == "__main__":
    os.umask(0o077)
    try:
        {"plan": plan, "build": build}[sys.argv[1]](Path(os.environ["RUNNER_TEMP"]) / "systems.json")
    except trial.TrialError as error:
        sys.exit(str(error))
    except (OSError, KeyError, ValueError, TypeError, subprocess.SubprocessError):
        sys.exit("CI build failed. Reproduce privately at the run commit.")
