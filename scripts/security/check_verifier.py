"""Offline integration check of the actual pinned package, including CLI entry points."""

import subprocess
import sys
from pathlib import Path

root = Path(sys.argv[1])
revision = sys.argv[2]
sys.path.insert(0, str(root / "scripts/security"))
import daily
import provenance
import scan

assert not (root / ".git").exists()
manifest = root / provenance.MANIFEST
identity = scan.verifier(manifest)
assert identity["sha"] == revision and identity["dirty"] is False
arguments, expected = daily.verifier_arguments(root, revision)
assert arguments == ["--verifier-manifest", str(manifest)] and expected == identity
assert "review.py" in identity["scripts"]
for script, flags in (("scan.py", ["-B"]), ("review.py", ["-I", "-B"])):
    subprocess.run([sys.executable, *flags, root / "scripts/security" / script, "--help"],
                    check=True, stdout=subprocess.DEVNULL)
print("Pinned verifier package identity and CLI entry points verified.")
