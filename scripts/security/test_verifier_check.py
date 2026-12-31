"""Check current collector versus packaged scanner using isolated synthetic interpreters."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import check_verifier


class PackageCheckTests(unittest.TestCase):
    def check(self, *, disagree, missing=None):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            current = root / "current"
            current.mkdir()
            package = root / "package"
            scripts = package / "scripts/security"
            scripts.mkdir(parents=True)
            revision = "a" * 40
            identity = {"sha": revision, "dirty": False, "scripts": {"review.py": "0" * 64}}
            changed = dict(identity, sha="b" * 40) if disagree else identity
            (current / "provenance.py").write_text("# current validator fixture\n")

            def collector(value):
                return ("import provenance\n"
                        "def verifier_arguments(root, revision):\n"
                        "    return ['--verifier-manifest', str(root / 'verifier.json')], " + repr(value) + "\n")

            (current / "daily.py").write_text(collector(changed))
            # The package's collector agrees with its scanner, even when the deployed one differs.
            (scripts / "daily.py").write_text(collector(identity))
            (scripts / "provenance.py").write_text("# packaged validator fixture\n")
            flags = "--repo --base --state-dir --verifier-manifest"
            if missing == "scanner-option":
                flags = flags.replace("--verifier-manifest", "--verifier-manifest-other")
            (scripts / "scan.py").write_text(
                "def verifier(manifest):\n    return " + repr(identity)
                + "\nif __name__ == '__main__':\n    print(" + repr(flags) + ")\n"
            )
            commands = {"export", "preview", "accept"}
            if missing == "export-command":
                commands.remove("export")
            (scripts / "review.py").write_text(
                "import sys\nif sys.argv[1] not in " + repr(commands) + ":\n    sys.exit(2)\n"
                "print('--run --status-sha256 --repo --ledger --runs --at --out --preview --plan-sha256')\n"
            )
            return subprocess.run(
                [sys.executable, "-I", "-B", check_verifier.__file__, current, package, revision],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )

    def test_current_collector_and_packaged_scanner_can_agree(self):
        result = self.check(disagree=False)
        self.assertEqual(result.returncode, 0, result.stderr.decode())

    def test_packaged_collector_cannot_mask_a_changed_current_collector(self):
        result = self.check(disagree=True)
        self.assertNotEqual(result.returncode, 0)

    def test_successful_help_with_missing_scanner_option_is_rejected(self):
        self.assertNotEqual(self.check(disagree=False, missing="scanner-option").returncode, 0)

    def test_missing_reviewer_export_command_is_rejected(self):
        self.assertNotEqual(self.check(disagree=False, missing="export-command").returncode, 0)
