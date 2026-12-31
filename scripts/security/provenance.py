"""Record an explicitly selected, immutable verifier without a Git working tree."""

import hashlib
import json
import re
import stat
import sys
from pathlib import Path

MANIFEST = "verifier.json"
REVISION = re.compile(r"[0-9a-f]{40}")
HASH = re.compile(r"[0-9a-f]{64}")
NAR = re.compile(r"sha256-[A-Za-z0-9+/]{43}=")


def require(condition):
    if not condition:
        raise ValueError("Invalid immutable verifier provenance")


def unique(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs))
    return result


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def files(root, *, has_manifest=False):
    expected = {"scripts", MANIFEST} if has_manifest else {"scripts"}
    require({p.name for p in root.iterdir()} == expected)
    scripts = root / "scripts"
    require(stat.S_ISDIR(scripts.lstat().st_mode))
    require({p.name for p in scripts.iterdir()} == {"security"})
    folder = root / "scripts/security"
    require(stat.S_ISDIR(folder.lstat().st_mode))
    entries = sorted(folder.iterdir())
    require(entries and all(stat.S_ISREG(p.lstat().st_mode) for p in entries))
    return {str(p.relative_to(root)): p for p in entries}


def create(root, revision, nar_hash):
    """Build-time only: the Nix expression supplies the fixed source identity."""
    require(REVISION.fullmatch(revision) and NAR.fullmatch(nar_hash))
    value = {
        "schema": 1, "revision": revision, "sourceNarHash": nar_hash,
        "files": {name: digest(path) for name, path in files(root).items()},
    }
    with (root / MANIFEST).open("x") as stream:
        json.dump(value, stream, indent=2, sort_keys=True)
        stream.write("\n")


def identity(root, manifest, *, store=Path("/nix/store")):
    """Validate the caller-selected package, not an arbitrary claimed revision."""
    require(root.is_absolute() and root.parent == store and root.resolve(strict=True) == root)
    require(manifest == root / MANIFEST)
    entries = files(root, has_manifest=True)
    for path in [root, root / "scripts", root / "scripts/security", manifest, *entries.values()]:
        info = path.lstat()
        require(not stat.S_ISLNK(info.st_mode) and not info.st_mode & 0o222)
    require(stat.S_ISREG(manifest.lstat().st_mode) and manifest.stat().st_size <= 256 * 1024)
    data = manifest.read_bytes()
    try:
        value = json.loads(data, object_pairs_hook=unique)
    except RecursionError:
        raise ValueError("Invalid immutable verifier provenance") from None
    require(isinstance(value, dict) and set(value) == {"schema", "revision", "sourceNarHash", "files"})
    require(type(value["schema"]) is int and value["schema"] == 1)
    require(isinstance(value["revision"], str) and REVISION.fullmatch(value["revision"]))
    require(isinstance(value["sourceNarHash"], str) and NAR.fullmatch(value["sourceNarHash"]))
    require(isinstance(value["files"], dict) and value["files"].keys() == entries.keys())
    for name, path in entries.items():
        expected = value["files"][name]
        require(isinstance(expected, str) and HASH.fullmatch(expected) and digest(path) == expected)
    return {
        "sha": value["revision"], "dirty": False,
        "scripts": {path.name: value["files"][name] for name, path in entries.items()
                    if path.suffix in (".py", ".nix")},
        "provenance": {
            "mode": "store-manifest", "package": str(root),
            "sourceNarHash": value["sourceNarHash"],
            "manifestSha256": hashlib.sha256(data).hexdigest(),
        },
    }


if __name__ == "__main__":
    create(Path(sys.argv[1]), sys.argv[2], sys.argv[3])
