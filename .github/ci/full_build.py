"""Select and realise pinned NixOS outputs on a disposable GitHub runner."""

import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HOSTS = ("eto", "chetter", "virgil")
WORKFLOW = ".github/workflows/nixos-full-build.yml"
NIX = [
    "--option", "accept-flake-config", "false",
    "--option", "allow-import-from-derivation", "false",
    "--option", "substituters", "https://cache.nixos.org",
    "--option", "post-build-hook", "",
]


class TrialError(Exception):
    """Only constant, public messages belong in the job log."""


def require(condition, message):
    if not condition:
        raise TrialError(message)


def read(*args):
    return subprocess.check_output(args, stderr=subprocess.DEVNULL, text=True).strip()


def check_cache():
    require(read("nix", "config", "show", *NIX, "substituters").split()
            in (["https://cache.nixos.org"], ["https://cache.nixos.org/"]),
            "Unexpected substituter configuration")
    require(not read("nix", "config", "show", *NIX, "post-build-hook"),
            "Unexpected post-build hook")


def verified_base(run_id, repo, head):
    require(re.fullmatch(r"[1-9][0-9]{0,19}", run_id), "Invalid baseline run ID")
    url = f"repos/{repo}/actions/runs/{run_id}"
    run = json.loads(read("gh", "api", url))
    base = run["head_sha"]
    require(
        run["id"] == int(run_id)
        and run["repository"]["full_name"] == run["head_repository"]["full_name"] == repo
        and run["event"] == "workflow_dispatch" and run["path"] == WORKFLOW
        and run["head_branch"] == "main" and run["status"] == "completed"
        and run["conclusion"] == "success" and re.fullmatch("[0-9a-f]{40}", base),
        "Expected a successful main run of this workflow",
    )
    attempt = run["run_attempt"]
    jobs = json.loads(read("gh", "api", f"{url}/attempts/{attempt}/jobs"))
    require(jobs["total_count"] == len(jobs["jobs"]) == 1, "Unexpected baseline jobs")
    job = jobs["jobs"][0]
    passed = {step["name"] for step in job["steps"] if step["conclusion"] == "success"}
    require(
        job["conclusion"] == "success" and job["head_sha"] == base
        and {"Build selected systems", "Confirm complete baseline"} <= passed,
        "Baseline must cover every host without skips",
    )
    try:
        read("git", "merge-base", "--is-ancestor", base, head)
        read("git", "diff", "--quiet", base, head, "--", WORKFLOW, ".github/ci")
    except subprocess.CalledProcessError:
        raise TrialError("History or verifier mismatch. Run an all-host trial.") from None
    return base


def evaluate(rev, *, baseline=False):
    ref = f"git+{Path.cwd().as_uri()}?rev={rev}#nixosConfigurations"
    expr = "builtins.mapAttrs (_: n: let t = n.config.system.build.toplevel; in [ t.drvPath t.outPath ])"
    try:
        systems = json.loads(read("nix", "eval", *NIX, "--no-update-lock-file", "--json",
                                  ref, "--apply", expr))
    except (subprocess.CalledProcessError, ValueError):
        stage = "Baseline" if baseline else "Current commit"
        raise TrialError(f"{stage} Nix evaluation failed. Reproduce privately.") from None
    require(set(systems) == set(HOSTS), "Review the host list before running the trial")
    for drv, out in systems.values():
        require(drv.startswith("/nix/store/") and drv.endswith(".drv")
                and out.startswith("/nix/store/"), "Invalid system paths")
    return systems


def select(current, baseline):
    return {h: current[h] for h in HOSTS if current[h] != baseline.get(h)}


def summary(message):
    print(message, flush=True)
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
        print(message, file=f, end="\n\n")


def plan(path):
    head = os.environ["GITHUB_SHA"]
    require(read("git", "rev-parse", "HEAD") == head, "Checkout mismatch")
    run_id = os.environ.get("BASELINE_RUN", "")
    base = verified_base(run_id, os.environ["GITHUB_REPOSITORY"], head) if run_id else None
    os.environ.pop("GH_TOKEN", None)
    check_cache()
    summary(read("nix", "--version"))
    selected = select(evaluate(head), evaluate(base, baseline=True) if base else {})
    with path.open("x", encoding="utf-8") as f:
        json.dump(selected, f)
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
        print(f"count={len(selected)}", file=f)
    summary(f"Selected hosts — {', '.join(selected) or 'none'}")
    if base:
        summary(f"Compared with all-host run {run_id}. Unchanged hosts were not rebuilt or restored.")


def free_mib(directory):
    info = os.statvfs(directory)
    return info.f_bavail * info.f_frsize // (1024 * 1024)


class NixLog:
    """Read new stderr bytes without moving the child process's file offset."""

    def __init__(self):
        self.offset = self.built = self.fetched = 0
        self.disk_full = False
        self.partial = b""

    def count(self, line):
        self.built += line.startswith(b"building '/nix/store/")
        self.fetched += line.startswith(b"copying path '/nix/store/")
        self.disk_full |= b"No space left on device" in line

    def update(self, stream, *, final=False):
        fd = stream.fileno()
        end = os.fstat(fd).st_size
        while self.offset < end:
            chunk = os.pread(fd, min(65536, end - self.offset), self.offset)
            if not chunk:
                break
            self.offset += len(chunk)
            lines = (self.partial + chunk).split(b"\n")
            self.partial = lines.pop()
            for line in lines:
                self.count(line)
        if final:
            self.count(self.partial)
            self.partial = b""


def monitor(proc, errors, start, lowest):
    log = NixLog()
    next_report = start
    while True:
        now = time.monotonic()
        current = {p: free_mib(p) for p in lowest}
        for p in lowest:
            lowest[p] = min(lowest[p], current[p])
        if now >= next_report:
            log.update(errors)
            space = " ".join(f"{p}={current[p]}/{lowest[p]}" for p in lowest)
            print(f"Build progress {now - start:.0f}s | free/min MiB {space} | "
                  f"building={log.built} copying={log.fetched}", flush=True)
            next_report = now + 60
        try:
            proc.wait(timeout=2)
            log.update(errors, final=True)
            return log
        except subprocess.TimeoutExpired:
            continue


def verify_results(selected, results):
    actual = [(item["drvPath"], item["outputs"]["out"]) for item in results]
    expected = [(drv, out) for drv, out in selected.values()]
    require(sorted(actual) == sorted(expected), "Build result differs from the plan")
    require(all(Path(out).is_dir() for _, out in expected), "System output unavailable")


def build(path):
    check_cache()
    selected = json.loads(path.read_text(encoding="utf-8"))
    require(selected and set(selected) <= set(HOSTS), "Invalid build plan")
    targets = [drv + "^out" for drv, _ in selected.values()]
    cmd = [
        "nix", "build", *NIX, "--no-link", "--json", "--keep-going",
        "--max-jobs", "2", "--cores", "2", *targets,
    ]
    initial = {p: free_mib(p) for p in ("/nix/store", "/tmp")}
    lowest = initial.copy()
    start = time.monotonic()
    try:
        # Paths, build logs and JSON stay on the runner, including on failure.
        with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
            with subprocess.Popen(cmd, stdout=output, stderr=errors) as proc:
                log = monitor(proc, errors, start, lowest)
            summary(f"Nix log events (building / copying) — {log.built} / {log.fetched}")
            if proc.returncode:
                if log.disk_full:
                    raise TrialError("Build ran out of disk space")
                if proc.returncode < 0:
                    raise TrialError(f"Nix build stopped by signal {-proc.returncode}")
                raise TrialError("Nix build failed. Reproduce privately at the run commit.")
            output.seek(0)
            verify_results(selected, json.load(output))
    finally:
        summary(f"Build elapsed — {time.monotonic() - start:.1f} seconds")
        for p, before in initial.items():
            after = free_mib(p)
            low = min(lowest[p], after)
            summary(f"{p} free MiB (start / sampled minimum / end) — {before} / {low} / {after}")
    summary(f"Verified {len(selected)} selected system outputs.")


if __name__ == "__main__":
    os.umask(0o077)
    try:
        {"plan": plan, "build": build}[sys.argv[1]](Path(os.environ["RUNNER_TEMP"]) / "systems.json")
    except TrialError as error:
        sys.exit(str(error))
    except (OSError, KeyError, ValueError, TypeError, subprocess.SubprocessError):
        sys.exit("Trial failed. Check baseline eligibility and reproduce privately at the run commit.")
