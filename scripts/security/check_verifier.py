"""Offline integration check of the actual pinned package, including CLI entry points."""

import json
import re
import subprocess
import sys
from pathlib import Path

def scanner_identity(root):
    sys.path.insert(0, str(root / "scripts/security"))
    import scan
    return scan.verifier(root / "verifier.json")


def check(current, root, revision):
    sys.path.insert(0, str(current))
    import daily
    assert Path(daily.__file__).resolve().parent == current.resolve()
    assert Path(daily.provenance.__file__).resolve().parent == current.resolve()
    assert not (root / ".git").exists()
    arguments, expected = daily.verifier_arguments(root, revision)
    data = subprocess.check_output(
        [sys.executable, "-I", "-B", __file__, "--scanner-identity", root], text=True,
    )
    identity = json.loads(data)
    assert identity["sha"] == revision and identity["dirty"] is False
    assert arguments == ["--verifier-manifest", str(root / "verifier.json")] and expected == identity
    assert "review.py" in identity["scripts"]
    commands = [
        ("scan.py", [], {"--repo", "--base", "--state-dir", "--verifier-manifest"}),
        ("review.py", ["export"], {"--run", "--status-sha256"}),
        ("review.py", ["preview"], {"--repo", "--ledger", "--runs", "--at", "--out"}),
        ("review.py", ["accept"], {"--repo", "--ledger", "--preview", "--plan-sha256", "--at", "--out"}),
    ]
    for script, args, required in commands:
        flags = ["-B"] if script == "scan.py" else ["-I", "-B"]
        help_text = subprocess.check_output(
            [sys.executable, *flags, root / "scripts/security" / script, *args, "--help"], text=True,
        )
        assert required <= set(re.findall(r"--[a-z][a-z0-9-]*", help_text)), "Missing required verifier CLI options"
    print("Current collector and packaged scanner identities and CLI entry points verified.")


if __name__ == "__main__":
    if sys.argv[1] == "--scanner-identity":
        print(json.dumps(scanner_identity(Path(sys.argv[2])), sort_keys=True))
    else:
        check(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3])
