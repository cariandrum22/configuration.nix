"""Synthetic collector contracts; no real repository, credentials or network requests."""

import datetime as dt
import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import collector_preflight
import daily

WHEN = dt.datetime(2026, 1, 5, tzinfo=dt.timezone.utc)
SHA = "a" * 40
VERIFIER = "b" * 40


def save(path, value):
    path.write_text(json.dumps(value))


class HealthTests(unittest.TestCase):
    def test_failed_unit_is_visible_even_when_last_data_are_fresh(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            save(root / "journal.json", {"lastComplete": {"finished": WHEN.isoformat(), "source": SHA}})
            save(root / "config.json", {"state": str(root), "staleHours": 36})
            argv = ["daily", "status", "--config", str(root / "config.json"), "--at", WHEN.isoformat()]
            with patch("sys.argv", argv), patch("builtins.print") as printed, \
                    patch.object(daily.subprocess, "check_output", return_value="ActiveState=failed\nResult=exit-code\n"):
                self.assertEqual(daily.main(), 2)
            output = json.loads(printed.call_args.args[0])
            self.assertEqual(output["freshness"], "fresh")
            self.assertEqual(output["unit"]["Result"], "exit-code")

    def test_missing_fresh_boundary_stale_and_future(self):
        self.assertEqual(daily.health({}, WHEN, 36)["freshness"], "never")
        journal = {"lastComplete": {"finished": WHEN.isoformat(), "source": SHA}}
        for hours, state in ((-1, "invalid"), (0, "fresh"), (35, "fresh"), (36, "stale")):
            report = daily.health(journal, WHEN + dt.timedelta(hours=hours), 36)
            self.assertEqual(report["freshness"], state)
            self.assertEqual(report["lastComplete"]["source"], SHA)
            self.assertEqual(report["runtimeGeneration"], "unobserved")
            self.assertFalse(report["reviewerLedgerUpdated"])

    def test_failed_attempt_keeps_last_complete_and_coverage_warning(self):
        journal = {"lastComplete": {"finished": WHEN.isoformat(), "state": "review_required"},
                    "lastAttempt": {"state": "failed"}}
        report = daily.health(journal, WHEN, 36)
        self.assertEqual(report["lastComplete"]["state"], "review_required")
        self.assertEqual(report["lastAttempt"]["state"], "failed")

    def test_atomic_write_failure_preserves_previous_journal(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "journal.json"
            path.write_text("previous")
            with patch.object(os, "replace", side_effect=OSError), self.assertRaises(OSError):
                daily.atomic(path, {"next": True})
            self.assertEqual(path.read_text(), "previous")
            self.assertEqual(list(path.parent.iterdir()), [path])


class MainTests(unittest.TestCase):
    def checks(self):
        rows = [{"name": n, "app": {"id": 15368}, "conclusion": "success"} for n in daily.CHECKS]
        return {"total_count": len(rows), "check_runs": rows}

    def test_protection_and_every_expected_provider_check_are_required(self):
        branch = {"protected": True, "commit": {"sha": SHA}}
        checks = self.checks()
        with patch.object(daily, "github", side_effect=[branch, checks]):
            self.assertEqual(daily.approved_main("owner/repo"), SHA)
        for mutation in ("missing", "provider", "pending", "skipped", "truncated"):
            bad = self.checks()
            if mutation == "missing":
                bad["check_runs"].pop()
                bad["total_count"] -= 1
            elif mutation == "provider":
                bad["check_runs"][0]["app"]["id"] = 1
            elif mutation == "truncated":
                bad["total_count"] += 1
            else:
                bad["check_runs"][0]["conclusion"] = None if mutation == "pending" else "skipped"
            with self.subTest(mutation=mutation), patch.object(daily, "github", side_effect=[branch, bad]):
                with self.assertRaises(daily.CollectionError):
                    daily.approved_main("owner/repo")
        with patch.object(daily, "github", return_value={**branch, "protected": False}):
            with self.assertRaises(daily.CollectionError):
                daily.approved_main("owner/repo")


class RetentionTests(unittest.TestCase):
    def test_only_old_completed_unpinned_data_is_removed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for n in range(5):
                run = root / str(n)
                run.mkdir()
                (run / "data").mkdir()
                (run / "data/feed").write_text("database")
                (run / "evidence.json").write_text("retained")
                save(run / "status.json", {"state": "observed", "finished": (WHEN + dt.timedelta(days=n)).isoformat()})
            (root / "1/.retain-db").touch()
            save(root / "2/status.json", {"state": "incomplete"})
            original = {p: p.read_bytes() for p in root.glob("*/*.json")}
            self.assertEqual(daily.prune(root, 2), ["0"])
            self.assertFalse((root / "0/data").exists())
            for n in (1, 2, 3, 4):
                self.assertTrue((root / str(n) / "data/feed").is_file())
            self.assertTrue(all(p.read_bytes() == value for p, value in original.items()))

    def test_data_symlink_cannot_delete_an_external_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            external = root / "external"
            external.mkdir()
            secret = external / "keep"
            secret.write_text("fixture")
            runs = root / "runs"
            runs.mkdir()
            for n in range(3):
                run = runs / str(n)
                run.mkdir()
                save(run / "status.json", {"state": "observed", "finished": (WHEN + dt.timedelta(days=n)).isoformat()})
            (runs / "0/data").symlink_to(external, target_is_directory=True)
            with self.assertRaises(daily.CollectionError):
                daily.prune(runs, 2)
            self.assertEqual(secret.read_text(), "fixture")


class CollectionTests(unittest.TestCase):
    def test_collection_checks_evidence_and_never_changes_reviewer_records(self):
        for code, state in ((0, "observed"), (3, "review_required"), (2, "incomplete")):
            with self.subTest(code=code), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                ledger = root / "ledger.json"
                ledger.write_text("reviewer fixture")
                work = root / "collector"
                work.mkdir(mode=0o700)
                cfg = {"state": str(work), "bootDelaySeconds": 1, "minFreeGiB": 1,
                        "verifier": str(root / "verifier"), "verifierRevision": VERIFIER,
                        "repository": "owner/repo", "keepSnapshots": 2}

                def git(folder, *args):
                    if args == ("rev-parse", "HEAD"):
                        return VERIFIER
                    if args == ("rev-parse", "origin/main"):
                        return SHA
                    return ""

                def scan(args, **kwargs):
                    run = work / "runs/fixture"
                    run.mkdir()
                    inputs = {"sources": [{"sha": SHA}], "verifier": {"sha": VERIFIER, "dirty": False}}
                    save(run / "inputs.json", inputs)
                    save(run / "checksums.json", {"inputs.json": hashlib.sha256((run / "inputs.json").read_bytes()).hexdigest()})
                    save(run / "status.json", {"state": state, "finished": WHEN.isoformat(),
                          "checksums": hashlib.sha256((run / "checksums.json").read_bytes()).hexdigest()})
                    kwargs["stdout"].write("Private report directory: " + str(run) + "\n")
                    return subprocess.CompletedProcess(args, code)

                with patch.object(daily, "git", side_effect=git), \
                        patch.object(daily, "untrusted_daemon"), \
                        patch.object(daily, "approved_main", return_value=SHA), \
                        patch.object(daily.subprocess, "run", side_effect=scan), \
                        patch.object(daily.time, "clock_gettime", return_value=100), \
                        patch.object(daily.shutil, "disk_usage") as disk, patch.object(daily, "now", return_value=WHEN):
                    disk.return_value.free = 10**12
                    self.assertEqual(daily.collect(cfg), code)
                journal = daily.read(work / "journal.json")
                self.assertEqual(journal["lastAttempt"]["collector"]["provenanceCodeSha256"],
                                  hashlib.sha256(Path(daily.provenance.__file__).read_bytes()).hexdigest())
                self.assertEqual(journal["lastAttempt"]["state"], "failed" if code == 2 else state)
                self.assertEqual("lastComplete" in journal, code in (0, 3))
                self.assertEqual(ledger.read_text(), "reviewer fixture")

    def test_low_disk_does_not_fetch_or_erase_last_complete(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            previous = {"finished": WHEN.isoformat(), "source": SHA}
            save(root / "journal.json", {"lastComplete": previous})
            cfg = {"state": str(root), "bootDelaySeconds": 1, "minFreeGiB": 1}
            with patch.object(daily.shutil, "disk_usage") as disk, patch.object(daily, "approved_main") as fetch, \
                    patch.object(daily, "untrusted_daemon"):
                disk.return_value.free = 0
                self.assertEqual(daily.collect(cfg), 2)
            fetch.assert_not_called()
            self.assertEqual(daily.read(root / "journal.json")["lastComplete"], previous)

    def test_invalid_manifest_has_a_stable_private_diagnostic(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            verifier = root / "verifier"
            verifier.mkdir()
            (verifier / "verifier.json").write_text("fixture")
            cfg = {"state": str(root), "bootDelaySeconds": 1, "minFreeGiB": 1,
                    "verifier": str(verifier), "verifierRevision": VERIFIER}
            with patch.object(daily, "untrusted_daemon"), \
                    patch.object(daily.time, "clock_gettime", return_value=100), \
                    patch.object(daily.shutil, "disk_usage") as disk, \
                    patch.object(daily.provenance, "identity", side_effect=ValueError("private fixture detail")), \
                    patch.object(daily, "approved_main") as fetch:
                disk.return_value.free = 10**12
                self.assertEqual(daily.collect(cfg), 2)
            journal = daily.read(root / "journal.json")
            self.assertEqual(journal["lastAttempt"]["reason"], "invalid_verifier_manifest")
            self.assertNotIn("private fixture detail", (root / "journal.json").read_text())
            fetch.assert_not_called()

    def test_parser_recursion_records_failure_and_preserves_last_complete(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            previous = {"finished": WHEN.isoformat(), "source": SHA}
            save(root / "journal.json", {"lastComplete": previous})
            verifier = root / "verifier"
            verifier.mkdir()
            (verifier / "verifier.json").write_text("fixture")
            cfg = {"state": str(root), "bootDelaySeconds": 1, "minFreeGiB": 1,
                    "verifier": str(verifier), "verifierRevision": VERIFIER}
            with patch.object(daily, "untrusted_daemon"), \
                    patch.object(daily.time, "clock_gettime", return_value=100), \
                    patch.object(daily.shutil, "disk_usage") as disk, \
                    patch.object(daily.provenance, "identity", side_effect=RecursionError("private parser detail")), \
                    patch.object(daily, "approved_main") as fetch:
                disk.return_value.free = 10**12
                self.assertEqual(daily.collect(cfg), 2)
            journal = daily.read(root / "journal.json")
            self.assertEqual(journal["lastAttempt"]["state"], "failed")
            self.assertEqual(journal["lastAttempt"]["reason"], "invalid_verifier_manifest")
            self.assertEqual(journal["lastComplete"], previous)
            self.assertNotIn("private parser detail", (root / "journal.json").read_text())
            fetch.assert_not_called()

    def test_journal_distinguishes_changed_collector_validator_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            helper = root / "validator.py"
            cfg = {"state": str(root), "bootDelaySeconds": 1, "minFreeGiB": 1}
            identities = []
            for value in (b"first validator", b"second validator"):
                helper.write_bytes(value)
                with patch.object(daily, "untrusted_daemon"), \
                        patch.object(daily.time, "clock_gettime", return_value=100), \
                        patch.object(daily.provenance, "__file__", str(helper)), \
                        patch.object(daily.shutil, "disk_usage") as disk:
                    disk.return_value.free = 0
                    self.assertEqual(daily.collect(cfg), 2)
                identity = daily.read(root / "journal.json")["lastAttempt"]["collector"]
                self.assertEqual(identity["provenanceCodeSha256"], hashlib.sha256(value).hexdigest())
                identities.append(identity)
            self.assertEqual(identities[0]["codeSha256"], identities[1]["codeSha256"])
            self.assertNotEqual(identities[0]["provenanceCodeSha256"], identities[1]["provenanceCodeSha256"])


class PreflightTests(unittest.TestCase):
    def test_the_daemon_must_report_an_untrusted_peer(self):
        for value, succeeds in (({"url": "daemon", "trusted": False}, True),
                                ({"url": "daemon", "trusted": True}, False),
                                ({"url": "local", "trusted": False}, False), ({}, False)):
            with patch.object(daily.subprocess, "check_output", return_value=json.dumps(value)):
                if succeeds:
                    daily.untrusted_daemon()
                else:
                    with self.assertRaises(daily.CollectionError):
                        daily.untrusted_daemon()

    def reader(self, *args):
        if args[0] == "systemctl":
            prop = args[2]
            unit = args[-1]
            return {
                "--property=IPAddressAllow": "",
                "--property=ControlGroup": "/system.slice/" + unit,
                "--property=IPAddressDeny": " ".join(collector_preflight.POLICY["deniedNetworks"]),
                "--property=RestrictNetworkInterfaces": "lo eth0",
            }[prop]
        if args[0] == "bpftool":
            return json.dumps([{"attach_type": "cgroup_inet_ingress"}, {"attach_type": "cgroup_inet_egress"}])
        if args[0] == "id":
            return "123" if args[1] == "-u" else "nixos-security"
        return {"trusted-users": "root", "sandbox": "true", "post-build-hook": "",
                "sandbox-paths": "/bin/sh=/nix/store/fixture/bin/sh"}[args[-1]]

    def test_daemon_and_collector_filters_are_both_required(self):
        collector_preflight.check({"allowedInterfaces": ["lo", "eth0"]}, self.reader)
        for broken in ("daemon", "collector", "allow", "trusted", "sandbox", "paths", "hook"):
            def read(*args):
                if args[0] == "bpftool" and broken in ("daemon", "collector"):
                    name = "nix-daemon" if broken == "daemon" else "nixos-security-scan"
                    if name in args[-2]:
                        return "[]"
                if broken == "allow" and args[0] == "systemctl" and args[2] == "--property=IPAddressAllow":
                    return "0.0.0.0/0"
                if args[0] == "nix":
                    if broken == "trusted" and args[-1] == "trusted-users":
                        return "root @nixos-security"
                    if broken == "sandbox" and args[-1] == "sandbox":
                        return "false"
                    if broken == "paths" and args[-1] == "sandbox-paths":
                        return "/host=/run/secrets"
                    if broken == "hook" and args[-1] == "post-build-hook":
                        return "/fixture-hook"
                return self.reader(*args)
            with self.subTest(broken=broken), self.assertRaises(ValueError):
                collector_preflight.check({"allowedInterfaces": ["lo", "eth0"]}, read)


if __name__ == "__main__":
    unittest.main()
