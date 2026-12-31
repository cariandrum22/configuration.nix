"""Scan immutable, locally reviewed NixOS revisions with one private data snapshot."""

import argparse
import contextlib
import csv
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import traceback
from pathlib import Path

import snapshot
import provenance
from report import summarize
from snapshot import digest, now, read, write

HERE = Path(__file__).resolve().parent
HOSTS = ("chetter", "virgil", "eto")


def output(*args):
    return subprocess.check_output(args, text=True, stderr=sys.stderr).strip()


def resolve(repo, ref):
    return output("git", "-C", repo, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}")


def tools_for(run, roots):
    file = HERE / "tools.nix"
    config = json.loads(
        output(
            "nix",
            "eval",
            "--json",
            "--file",
            file,
            "--apply",
            "t: { inherit (t) source; packages = builtins.mapAttrs (_: p: p.outPath) t.packages; }",
        )
    )
    paths = config["packages"]
    installed = output(
        "nix",
        "build",
        "--out-link",
        roots / "tools",
        "--print-out-paths",
        "--file",
        file,
        *["packages." + k + "^out" for k in paths],
    )
    if set(installed.splitlines()) != set(paths.values()):
        raise ValueError("Unexpected scanner outputs")
    config["nix"] = output("nix", "--version")
    config["python"] = sys.version
    config["narHashes"] = {k: output("nix-store", "-q", "--hash", p) for k, p in paths.items()}
    write(run / "tools.json", config)
    return paths


def source(repo, sha):
    lock = subprocess.check_output(["git", "-C", repo, "show", sha + ":flake.lock"])
    return {
        "sha": sha,
        "tree": output("git", "-C", repo, "rev-parse", sha + "^{tree}"),
        "lockSha256": hashlib.sha256(lock).hexdigest(),
        "lock": json.loads(lock),
    }


def verifier(manifest=None):
    # The verifier may live in a separate checkout from every scanned input.
    if manifest is not None:
        return provenance.identity(HERE.parents[1], manifest)
    files = sorted([*HERE.glob("*.py"), *HERE.glob("*.nix")])
    return {
        "sha": resolve(HERE, "HEAD"),
        "dirty": bool(output("git", "-C", HERE, "status", "--porcelain", "--untracked-files=all")),
        "scripts": {p.name: digest(p) for p in files},
    }


def refusal(log):
    log = re.sub(r"\x1b\[[0-9;]*m", "", log)
    packages = re.findall(r"(?i)\bpackage [‘'\x60]([^’'\n]+)[’'] [^\n]*?marked as insecure", log)
    return {"status": "insecure" if packages else "unknown", "packages": sorted(set(packages))}


def build(repo, sha, host, run, roots):
    folder = run / sha / host
    folder.mkdir(parents=True)
    ref = f"git+{repo.as_uri()}?rev={sha}"
    args = [
        "nix-instantiate",
        "--pure-eval",
        "--option",
        "accept-flake-config",
        "false",
        "--expr",
        (HERE / "inventory.nix").read_text(),
        "--argstr",
        "ref",
        ref,
        "--argstr",
        "host",
        host,
    ]
    link = roots / (sha + "-" + host)
    drv = link.with_suffix(".drv")

    def evaluate(*flags):
        p = subprocess.run([*args, *flags], text=True, capture_output=True, check=False)
        if p.returncode:
            print(p.stderr, file=sys.stderr)
            failure = refusal(p.stderr)
            write(folder / "evaluation.json", failure)
            write(
                run / "status.json",
                {
                    "state": "incomplete",
                    "reason": "insecure_package"
                    if failure["status"] == "insecure"
                    else "evaluation_failed",
                    "sha": sha,
                    "host": host,
                    "packages": failure["packages"],
                },
            )
            raise ValueError("Nix refused evaluation or evaluation failed")
        return p.stdout.strip()

    inv = json.loads(evaluate("--eval", "--strict", "--json", "-A", "watch"))
    write(folder / "advisories.json", inv)
    evaluate("--add-root", drv, "--indirect", "-A", "toplevel")
    drv_path = str(drv.resolve(strict=True))
    path = output(
        "nix",
        "build",
        "--option",
        "accept-flake-config",
        "false",
        "--out-link",
        link,
        "--print-out-paths",
        drv_path + "^out",
    )
    if (
        not drv_path.endswith(".drv")
        or str(link.resolve(strict=True)) != path
        or not Path(path).is_dir()
    ):
        raise ValueError("Invalid system output")
    write(folder / "inventory.json", {"output": path, "drv": drv_path})
    capture_paths(path, folder)


def capture_paths(path, folder):
    closure = json.loads(
        output("nix", "path-info", "--json", "--json-format", "1", "--recursive", path)
    )
    if path not in closure or not all(row["narHash"] for row in closure.values()):
        raise ValueError("Incomplete runtime closure")
    write(folder / "paths.json", closure)


def capture_derivers(folder):
    """Persist store queries while the output and derivation are still rooted."""
    paths = read(folder / "paths.json")
    missing = sorted(p for p, v in paths.items() if not v.get("deriver"))
    absent = sorted(
        p for p, v in paths.items() if v.get("deriver") and not Path(v["deriver"]).is_file()
    )
    gaps = set(missing + absent)
    candidates = {}
    with (folder / "sbom.csv").open(newline="") as handle:
        for row in csv.DictReader(handle):
            drv = row["store_path"]
            if not drv.endswith(".drv") or not Path(drv).is_file():
                continue
            for path in gaps.intersection(json.loads(row["output_paths_json"])):
                candidates.setdefault(path, set()).add(drv)
    recovered = {}
    ambiguous = {}
    root = read(folder / "inventory.json")["drv"]
    graph = (
        set(output("nix-store", "--query", "--requisites", root).splitlines())
        if candidates
        else set()
    )
    if candidates and root not in graph:
        raise ValueError("Incomplete target derivation graph")
    evidence = {}
    for path in sorted(candidates):
        valid = set(output("nix-store", "--query", "--valid-derivers", path).splitlines())
        selected = valid.intersection(graph)
        row = {
            "valid": sorted(valid),
            "inGraph": sorted(selected),
            "inSbom": sorted(candidates[path]),
            "declaredOutputs": {},
        }
        evidence[path] = row
        if len(selected) > 1:
            ambiguous[path] = sorted(selected)
        elif len(selected) == 1 and selected <= candidates[path]:
            drv = next(iter(selected))
            outputs = output("nix-store", "--query", "--outputs", drv).splitlines()
            row["declaredOutputs"][drv] = sorted(set(outputs))
            if path in outputs:
                recovered[path] = drv
    write(
        folder / "derivers.json",
        {
            "unknownDeriver": missing,
            "missingDrv": absent,
            "recovered": recovered,
            "ambiguous": ambiguous,
            "derivationGraph": {
                "root": root,
                "derivations": sorted(p for p in graph if p.endswith(".drv")),
            },
            "recoveryEvidence": evidence,
        },
    )


def worker(run, data, home, cwd, packages, mode, argument):
    env = {
        "HOME": str(home),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "TMPDIR": str(home),
        "PATH": os.environ["PATH"],
        "LC_ALL": "C.UTF-8",
        "TZ": "UTC",
        "GRYPE_DB_CACHE_DIR": str(data / "grype"),
        "GRYPE_DB_AUTO_UPDATE": "false",
        "GRYPE_CHECK_FOR_APP_UPDATE": "false",
    }
    cli = Path(packages["sbomnix"]) / "bin/.vulnxscan-wrapped"
    interpreter = cli.read_text().splitlines()[0].removeprefix("#!")
    with (cwd / "worker.log").open("w") as log:
        subprocess.run(
            [
                "unshare",
                "-Urn",
                "--",
                interpreter,
                "-I",
                HERE / "worker.py",
                run / "tools.json",
                mode,
                argument,
            ],
            env=env,
            cwd=cwd,
            stdout=log,
            stderr=subprocess.STDOUT,
            check=True,
            timeout=1800,
        )


def collect(args, run, log, roots):
    repo = args.repo.resolve()
    refs = [args.base, *args.candidate]
    revisions = {ref: resolve(repo, ref) for ref in refs}
    commits = list(dict.fromkeys(revisions.values()))
    for sha in commits[1:]:
        subprocess.run(
            ["git", "-C", repo, "merge-base", "--is-ancestor", commits[0], sha],
            check=True,
            stderr=log,
        )
    hosts = list(dict.fromkeys(args.host or HOSTS))
    sources = [source(repo, sha) for sha in commits]
    recorded = verifier(args.verifier_manifest)
    write(
        run / "inputs.json",
        {
            "revisions": revisions,
            "sources": sources,
            "hosts": hosts,
            "verifier": recorded,
            "started": now().isoformat(),
        },
    )
    packages = tools_for(run, roots)
    data = (args.snapshot or run / "data").resolve()
    if args.snapshot:
        manifest = read(data / "snapshot.json")
        snapshot.verify(data, manifest)
    else:
        env = dict(
            os.environ,
            GRYPE_DB_CACHE_DIR=str(data / "grype"),
            GRYPE_CHECK_FOR_APP_UPDATE="false",
            HOME=str(run),
            XDG_CONFIG_HOME=str(run),
        )
        manifest = snapshot.capture(data, packages["grype"] + "/bin/grype", env, log)
    write(run / "snapshot.json", manifest)
    started = now()
    if not snapshot.fresh(manifest, started):
        raise ValueError("Snapshot or Grype database is stale")
    kev = snapshot.verify_kev(read(data / "kev.json"))
    write(run / "kev-ids.json", sorted(kev))
    for sha in commits:
        for host in hosts:
            print("build", sha, host, file=log, flush=True)
            build(repo, sha, host, run, roots)
    with tempfile.TemporaryDirectory(dir=run) as tmp:
        seed = Path(tmp) / "seed"
        seed.mkdir()
        worker(run, data, seed, run, packages, "prepare", data)
        for host in hosts:
            for sha in commits:
                folder = run / sha / host
                target = read(folder / "inventory.json")["output"]
                print("scan", sha, host, now().isoformat(), file=log, flush=True)
                with tempfile.TemporaryDirectory(dir=tmp) as home:
                    shutil.copytree(seed, home, dirs_exist_ok=True)
                    worker(run, data, Path(home), folder, packages, "scan", target)
                    capture_derivers(folder)

    snapshot.verify(data, manifest)
    if not snapshot.fresh(manifest, now(), started=started):
        raise ValueError("Data expired while scanning")
    if any(resolve(repo, ref) != sha for ref, sha in revisions.items()):
        raise ValueError("Local ref moved while scanning")
    if verifier(args.verifier_manifest) != recorded:
        raise ValueError("Verifier changed during scan")
    if kev != snapshot.verify_kev(read(data / "kev.json")):
        raise ValueError("KEV changed during scan")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=HERE.parents[1])
    parser.add_argument("--base", required=True, help="local Git revision")
    parser.add_argument(
        "--candidate", action="append", default=[], help="reviewed descendant of base"
    )
    parser.add_argument("--host", action="append", choices=HOSTS)
    parser.add_argument("--verifier-manifest", type=Path,
                        help="identity manifest in an explicitly trusted immutable verifier package")
    parser.add_argument("--snapshot", type=Path, help="reuse a fresh private data directory")
    parser.add_argument(
        "--state-dir", type=Path, default=Path.home() / ".local/state/nixos-security"
    )
    args = parser.parse_args()
    os.umask(0o077)
    state = args.state_dir.resolve()
    if any(state.is_relative_to(path) for path in (HERE.parents[1], args.repo.resolve())):
        parser.error("Use a private directory outside the repository")
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    run = Path(tempfile.mkdtemp(dir=state, prefix=now().strftime("%Y%m%dT%H%M%SZ-")))
    print(f"Private report directory: {run}", flush=True)
    write(run / "status.json", {"state": "incomplete"})
    with (run / "run.log").open("w") as log, contextlib.redirect_stderr(log):
        try:
            with tempfile.TemporaryDirectory(dir=run) as tmp:
                collect(args, run, log, Path(tmp))
            gaps = summarize(run, run)
            state = "review_required" if gaps else "observed"
            checksums = {
                str(f.relative_to(run)): digest(f)
                for f in sorted(run.rglob("*"))
                if f.is_file()
                and f.name not in ("status.json", "run.log")
                and not f.is_relative_to(run / "data")
            }
            write(run / "checksums.json", checksums)
            write(
                run / "status.json",
                {
                    "state": state,
                    "finished": now().isoformat(),
                    "checksums": digest(run / "checksums.json"),
                },
            )
        except (
            OSError,
            ValueError,
            TypeError,
            LookupError,
            AttributeError,
            csv.Error,
            subprocess.SubprocessError,
        ):
            traceback.print_exc(file=log)
            return 2
    return 3 if gaps else 0


if __name__ == "__main__":
    sys.exit(main())
