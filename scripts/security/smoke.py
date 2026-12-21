"""Opt-in, private integration check of the pinned tools on GNU hello."""

import argparse
import contextlib
import os
import tempfile
from pathlib import Path

import scan
import snapshot
from snapshot import now, read, write


def smoke(run, data):
    roots = run / "roots"
    roots.mkdir()
    packages = scan.tools_for(run, roots)
    manifest = read(data / "snapshot.json")
    snapshot.verify(data, manifest)
    started = now()
    if not snapshot.fresh(manifest, started):
        raise ValueError("Use a fresh snapshot")
    write(run / "snapshot.json", manifest)
    scan.output(
        "nix-instantiate",
        "--add-root",
        roots / "hello.drv",
        "--indirect",
        scan.HERE / "tools.nix",
        "-A",
        "smoke",
    )
    target = scan.output(
        "nix",
        "build",
        "--out-link",
        roots / "hello",
        "--print-out-paths",
        str((roots / "hello.drv").resolve(strict=True)) + "^out",
    )
    scan.capture_paths(target, run)
    home = run / "home"
    home.mkdir()
    scan.worker(run, data, home, run, packages, "prepare", data)
    scan.worker(run, data, home, run, packages, "scan", target)
    scan.capture_derivers(run)
    snapshot.verify(data, manifest)
    if not snapshot.fresh(manifest, now(), started=started):
        raise ValueError("Expired during test")
    if target not in read(run / "paths.json") or not read(run / "sbom.cdx.json")["components"]:
        raise ValueError("Missing fixture")
    from report import reconcile

    reconcile(run)
    print("Real-tool smoke test passed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", required=True, type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    with tempfile.TemporaryDirectory() as tmp:
        run = Path(tmp)
        with (run / "log").open("w") as log, contextlib.redirect_stderr(log):
            smoke(run, args.snapshot.resolve())
