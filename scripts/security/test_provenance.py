"""Synthetic source identities; no Nix, network, credentials or real inventories."""

import json
import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import daily
import provenance
import scan

REVISION = "a" * 40
NAR = "sha256-" + "A" * 43 + "="


class ProvenanceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.cleanup)
        self.store = Path(self.temp.name)
        self.root = self.store / "package"
        self.folder = self.root / "scripts/security"
        self.folder.mkdir(parents=True)
        (self.folder / "scan.py").write_text("# reviewed fixture\n")
        (self.folder / "tools.nix").write_text("{}\n")
        (self.folder / "policy.json").write_text("{}\n")
        provenance.create(self.root, REVISION, NAR)
        self.manifest = self.root / provenance.MANIFEST
        self.seal()

    def cleanup(self):
        for path in [self.root, *self.root.rglob("*")]:
            if not path.is_symlink():
                path.chmod(0o700 if path.is_dir() else 0o600)
        self.temp.cleanup()

    def seal(self):
        for path in [self.root, *self.root.rglob("*")]:
            if not path.is_symlink():
                path.chmod(0o555 if path.is_dir() else 0o444)

    def identity(self):
        return provenance.identity(self.root, self.manifest, store=self.store)

    def change(self, name, value):
        path = self.folder / name
        path.chmod(0o644)
        path.write_text(value)
        path.chmod(0o444)

    def test_archive_without_git_records_revision_and_script_binding(self):
        value = self.identity()
        self.assertEqual(value["sha"], REVISION)
        self.assertFalse(value["dirty"])
        self.assertEqual(set(value["scripts"]), {"scan.py", "tools.nix"})
        self.assertEqual(value["provenance"]["sourceNarHash"], NAR)
        self.assertFalse((self.root / ".git").exists())

    def test_changed_script_and_policy_are_rejected(self):
        for name in ("scan.py", "policy.json"):
            with self.subTest(name=name):
                original = (self.folder / name).read_text()
                self.change(name, "changed\n")
                with self.assertRaises(ValueError):
                    self.identity()
                self.change(name, original)

    def test_unlisted_or_missing_file_is_rejected(self):
        self.folder.chmod(0o755)
        extra = self.folder / "extra.py"
        extra.write_text("extra\n")
        self.seal()
        with self.assertRaises(ValueError):
            self.identity()
        self.folder.chmod(0o755)
        extra.unlink()
        (self.folder / "tools.nix").unlink()
        self.seal()
        with self.assertRaises(ValueError):
            self.identity()

    def test_writable_code_manifest_or_package_is_rejected(self):
        for path in (self.root, self.folder / "scan.py", self.manifest):
            with self.subTest(path=path.name):
                path.chmod(0o755 if path.is_dir() else 0o644)
                with self.assertRaises(ValueError):
                    self.identity()
                self.seal()

    def test_manifest_and_script_symlinks_are_rejected(self):
        for path in (self.manifest, self.folder / "scan.py"):
            with self.subTest(path=path.name):
                original = path.read_bytes()
                path.parent.chmod(0o755)
                path.unlink()
                path.symlink_to(self.store / "untrusted")
                with self.assertRaises((ValueError, OSError)):
                    self.identity()
                path.unlink()
                path.write_bytes(original)
                self.seal()

    def test_external_manifest_or_non_store_package_is_rejected(self):
        with self.assertRaises(ValueError):
            provenance.identity(self.root, self.store / "manifest.json", store=self.store)
        with self.assertRaises(ValueError):
            provenance.identity(self.root, self.manifest)

    def test_bad_metadata_duplicate_keys_and_traversal_are_rejected(self):
        original = self.manifest.read_bytes()
        value = json.loads(original)
        bad = [
            dict(value, schema=True), dict(value, revision="bad"),
            dict(value, sourceNarHash="bad"), dict(value, files={"../scan.py": "0" * 64}),
        ]
        payloads = [json.dumps(v).encode() for v in bad]
        payloads.append(original.replace(b'"schema": 1', b'"schema": 1, "schema": 1'))
        for payload in payloads:
            with self.subTest(payload=payload[:30]):
                self.manifest.chmod(0o644)
                self.manifest.write_bytes(payload)
                self.seal()
                with self.assertRaises(ValueError):
                    self.identity()

    def test_collector_passes_manifest_and_expected_identity_to_the_scanner(self):
        identity = self.identity()
        with patch.object(provenance, "identity", return_value=identity):
            arguments, expected = daily.verifier_arguments(self.root, REVISION)
            self.assertEqual(arguments, ["--verifier-manifest", str(self.manifest)])
            self.assertEqual(expected, identity)
            with self.assertRaises(daily.CollectionError):
                daily.verifier_arguments(self.root, "b" * 40)
        with patch.object(provenance, "identity", return_value=identity) as checked:
            self.assertEqual(scan.verifier(self.manifest), identity)
            checked.assert_called_once_with(scan.HERE.parents[1], self.manifest)

    def test_invalid_manifest_never_falls_back_to_git(self):
        with patch.object(provenance, "identity", side_effect=ValueError), \
                patch.object(daily, "git") as git:
            with self.assertRaises(ValueError):
                daily.verifier_arguments(self.root, REVISION)
            git.assert_not_called()

    def test_collector_rejects_a_consistent_run_with_different_verifier_identity(self):
        expected = self.identity()
        root = self.store / "run"
        root.mkdir()
        source = "b" * 40

        def evidence(identity):
            data = {"sources": [{"sha": source}], "verifier": identity}
            (root / "inputs.json").write_text(json.dumps(data))
            manifest = {"inputs.json": hashlib.sha256((root / "inputs.json").read_bytes()).hexdigest()}
            (root / "checksums.json").write_text(json.dumps(manifest))
            (root / "status.json").write_text(json.dumps({
                "state": "observed", "checksums": hashlib.sha256((root / "checksums.json").read_bytes()).hexdigest(),
            }))

        evidence(expected)
        self.assertEqual(daily.verify_run(root, source, REVISION, expected)["state"], "observed")
        changed = json.loads(json.dumps(expected))
        changed["provenance"]["manifestSha256"] = "0" * 64
        evidence(changed)
        with self.assertRaises(daily.CollectionError):
            daily.verify_run(root, source, REVISION, expected)


if __name__ == "__main__":
    unittest.main()
