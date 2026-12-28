"""Private review snapshots and explicit registration using disposable synthetic evidence."""

import argparse
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import review
import triage
from snapshot import digest, write
from test_triage import COVERAGE, END, REVIEW, ledger, sample


class Workflow(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.env = {"HOME": str(self.root), "GIT_CONFIG_NOSYSTEM": "1", "PATH": os.environ["PATH"]}
        self.git("init", "--quiet", "-b", "main")
        write(self.repo / "flake.lock", {})
        self.git("add", "flake.lock")
        tree = self.git("write-tree")
        self.base = self.git("commit-tree", tree, "-m", "base")
        self.tip = self.git("commit-tree", tree, "-p", self.base, "-m", "next")
        self.git("update-ref", "refs/remotes/origin/main", self.tip)
        self.private = self.root / "reviewer"
        self.private.mkdir(mode=0o700)
        self.ledger = self.private / "ledger.json"
        self.requests = self.private / "pending.json"
        self.original = ledger()
        self.first = self.make_run("first", self.base, 1)
        self.second = self.make_run("second", self.tip, 2)
        self.original["runs"] = [self.entry(self.first)]
        self.pending = {"host": "alpha", "runs": [self.entry(self.second)]}
        self.save_controls()

    def git(self, *args):
        return subprocess.check_output([
            "git", "-c", "user.email=fixture@example.invalid", "-c", "user.name=fixture",
            "-c", "commit.gpgsign=false", *args,
        ], cwd=self.repo, env=self.env, text=True).strip()

    def save_controls(self):
        write(self.ledger, self.original)
        write(self.requests, self.pending)
        self.ledger.chmod(0o600)
        self.requests.chmod(0o600)

    def make_run(self, name, commit, day, *, empty=False, state="observed"):
        root = self.root / name
        folder = root / commit / "alpha"
        folder.mkdir(parents=True)
        candidates, evidence, paths = sample()
        if empty:
            candidates = []
            evidence = {"schema_version": 1, "observations": [], "components": []}
            paths = {"/new": {"narHash": "fixture", "deriver": "/new.drv"}}
        for key, value in {
            "candidates": candidates, "evidence": evidence, "paths": paths,
            "coverage": COVERAGE, "inventory": {"output": next(iter(paths))},
        }.items():
            write(folder / (key + ".json"), value)
        write(root / "inputs.json", {
            "sources": [{"sha": commit, "tree": self.git("rev-parse", commit + "^{tree}"),
                          "lockSha256": digest(self.repo / "flake.lock")}],
            "hosts": ["alpha"], "started": f"2026-01-0{day}T00:00:00Z",
            "verifier": {"dirty": False},
        })
        write(root / "tools.json", {})
        write(root / "snapshot.json", {})
        (root / "data").mkdir()
        (root / "data/feed").write_text("must not copy")
        self.repin(root, day=day, state=state)
        return root

    def repin(self, root, day=2, state="observed"):
        write(root / "checksums.json", {
            str(p.relative_to(root)): digest(p) for p in root.rglob("*.json")
            if p.name not in ("status.json", "checksums.json")
        })
        write(root / "status.json", {"state": state, "finished": f"2026-01-0{day}T00:01:00Z",
                                    "checksums": digest(root / "checksums.json")})

    def entry(self, root):
        return {"path": str(root), "statusSha256": digest(root / "status.json")}

    def args(self, command="preview", out="preview", **changes):
        values = dict(command=command, repo=self.repo, ledger=self.ledger, runs=self.requests,
                      at=END, out=self.private / out, stale_hours=36,
                      preview=self.private / "preview", plan_sha256="")
        values.update(changes)
        return argparse.Namespace(**values)

    def prepare(self):
        return review.build(self.args())

    def read(self, path):
        return json.loads(path.read_bytes())

    def test_preview_preserves_controls_and_registration_seals_a_new_generation(self):
        previous = {p: p.read_bytes() for p in (self.ledger, self.requests)}
        old = {p: p.read_bytes() for root in (self.first, self.second) for p in root.rglob("*") if p.is_file()}
        pin = self.prepare()
        preview = self.private / "preview"
        report = self.read(preview / "report.json")
        self.assertEqual(report["scope"], "repository")
        self.assertEqual(report["runtimeGeneration"], "unobserved")
        self.assertFalse(report["sourceLedgerModified"])
        self.assertFalse(report["automaticDecisions"])
        self.assertEqual(report["registeredRunCount"], 1)
        self.assertEqual(report["pendingRunDigests"], [self.entry(self.second)["statusSha256"]])
        self.assertEqual(report["freshness"], "stale")
        self.assertTrue(report["reviewQueue"]["kevCandidates"])
        self.assertEqual(report["reviewQueue"]["newOccurrences"], [])
        self.assertEqual(pin, digest(preview / "plan.json"))
        self.assertFalse(any(preview.rglob("feed")))
        result = review.build(self.args("accept", "registered", plan_sha256=pin))
        registered = self.private / "registered"
        self.assertEqual(result, pin)
        self.assertEqual(self.read(registered / "receipt.json")["kind"], "registered")
        self.assertEqual((registered / "report.json").read_bytes(), (preview / "report.json").read_bytes())
        self.assertEqual(registered.stat().st_mode & 0o777, 0o500)
        self.assertTrue(all(p.stat().st_mode & 0o777 == 0o400 for p in registered.rglob("*") if p.is_file()))
        for entry in self.read(registered / "ledger.json")["runs"]:
            self.assertTrue(Path(entry["path"]).is_relative_to(registered))
        self.assertTrue(all(p.read_bytes() == data for p, data in previous.items()))
        self.assertTrue(all(p.read_bytes() == data for p, data in old.items()))

    def test_frozen_evidence_survives_source_removal_and_supports_new_projection(self):
        pin = self.prepare()
        shutil.rmtree(self.first)
        shutil.rmtree(self.second)
        review.build(self.args("accept", "registered", plan_sha256=pin))
        archive = self.private / "registered"
        shutil.rmtree(self.private / "preview")
        report = triage.report(self.read(archive / "ledger.json"), self.repo, END)
        self.assertEqual(report["counts"]["observed"], 1)
        # A subsequent preview reads the previous generation without changing it.
        write(self.requests, {"host": "alpha", "runs": []})
        review.build(self.args(out="next", ledger=archive / "ledger.json"))
        self.assertEqual(self.read(self.private / "next/report.json")["registeredRunCount"], 2)

    def test_same_inputs_produce_the_same_plan_and_projection_at_another_destination(self):
        first = self.prepare()
        second = review.build(self.args(out="repeat"))
        self.assertEqual(first, second)
        for name in ("plan.json", "report.json"):
            self.assertEqual((self.private / "preview" / name).read_bytes(),
                              (self.private / "repeat" / name).read_bytes())

    def test_report_time_cannot_precede_completion_and_staleness_has_an_exact_boundary(self):
        previous = self.ledger.read_bytes()
        with self.assertRaisesRegex(ValueError, r"runs\[2\] Invalid baseline order"):
            review.build(self.args(at="2026-01-02T00:00:59Z"))
        self.assertFalse((self.private / "preview").exists())
        for name, at, expected in (
            ("complete", "2026-01-02T00:01:00Z", "fresh"),
            ("before-expiry", "2026-01-03T12:00:59Z", "fresh"),
            ("expired", "2026-01-03T12:01:00Z", "stale"),
        ):
            review.build(self.args(out=name, at=at))
            self.assertEqual(self.read(self.private / name / "report.json")["freshness"], expected)
        self.assertEqual(self.ledger.read_bytes(), previous)

    def test_unbound_kev_and_coverage_gaps_remain_visible(self):
        folder = self.second / self.tip / "alpha"
        evidence = self.read(folder / "evidence.json")
        evidence["observations"][0]["resolution"] = "expanded"
        write(folder / "evidence.json", evidence)
        self.repin(self.second, state="review_required")
        self.pending["runs"] = [self.entry(self.second)]
        self.save_controls()
        self.prepare()
        report = self.read(self.private / "preview/report.json")
        self.assertTrue(report["reviewQueue"]["coverageReviewRequired"])
        self.assertEqual(report["reviewQueue"]["kevUnbound"], [1])
        self.assertEqual(report["reviewQueue"]["resolutionCandidates"], [])
        self.assertEqual(report["counts"], {"not_detected": 1, "unbound": 1})

    def test_expired_reviews_and_resolution_candidates_are_only_suggestions(self):
        folder = self.first / self.base / "alpha"
        rows = triage.components(self.read(folder / "candidates.json"), self.read(folder / "evidence.json"),
                                  self.read(folder / "paths.json"), COVERAGE)
        oid = triage.identifier("repository-v1", "alpha", rows[0]["findingId"], self.entry(self.first)["statusSha256"])
        self.original["assessments"] = [dict(REVIEW, findingId=rows[0]["findingId"], status="affected", expires=END)]
        self.original["deferrals"] = [dict(REVIEW, occurrenceId=oid, due=END, expires=END)]
        shutil.rmtree(self.second)
        self.second = self.make_run("second", self.tip, 2, empty=True)
        self.pending["runs"] = [self.entry(self.second)]
        self.save_controls()
        self.prepare()
        r = self.read(self.private / "preview/report.json")
        for key in ("expiredAssessments", "expiredDeferrals", "resolutionCandidates"):
            self.assertEqual(r["reviewQueue"][key], [oid])
        self.assertEqual(r["counts"], {"not_detected": 1, "unbound": 0})
        self.assertEqual(self.read(self.private / "preview/ledger.json")["resolutions"], [])

    def test_duplicate_runs_wrong_host_and_backwards_history_are_rejected(self):
        for pending in ({"host": "other", "runs": []},
                        {"host": "alpha", "runs": [self.entry(self.first)]}):
            write(self.requests, pending)
            with self.assertRaises(ValueError):
                self.prepare()
            self.assertFalse((self.private / "preview").exists())
        self.original["runs"] = [self.entry(self.second)]
        self.pending["runs"] = [self.entry(self.first)]
        self.save_controls()
        with self.assertRaises(ValueError):
            self.prepare()

    def test_dirty_incomplete_candidate_and_non_main_runs_are_rejected(self):
        original_inputs = (self.second / "inputs.json").read_bytes()
        for broken in ("dirty", "incomplete", "candidate", "non_main"):
            (self.second / "inputs.json").write_bytes(original_inputs)
            inputs = self.read(self.second / "inputs.json")
            if broken == "dirty":
                inputs["verifier"]["dirty"] = True
            elif broken == "candidate":
                inputs["sources"].append(inputs["sources"][0])
            elif broken == "non_main":
                side = self.git("commit-tree", self.git("write-tree"), "-m", "unmerged")
                inputs["sources"][0]["sha"] = side
            write(self.second / "inputs.json", inputs)
            self.repin(self.second, state="incomplete" if broken == "incomplete" else "observed")
            self.pending["runs"] = [self.entry(self.second)]
            self.save_controls()
            with self.subTest(broken=broken), self.assertRaises((ValueError, OSError)):
                self.prepare()
            self.assertFalse((self.private / "preview").exists())

    def test_tampered_unreferenced_raw_evidence_is_checked(self):
        raw = self.second / "raw.txt"
        raw.write_text("original")
        manifest = self.read(self.second / "checksums.json")
        manifest["raw.txt"] = digest(raw)
        write(self.second / "checksums.json", manifest)
        status = self.read(self.second / "status.json")
        status["checksums"] = digest(self.second / "checksums.json")
        write(self.second / "status.json", status)
        self.pending["runs"] = [self.entry(self.second)]
        self.save_controls()
        raw.write_text("changed")
        with self.assertRaisesRegex(ValueError, "Evidence digest mismatch"):
            self.prepare()
        self.assertFalse((self.private / "preview").exists())

    def test_symlink_intermediate_path_and_manifest_traversal_are_rejected(self):
        path = self.second / self.tip / "alpha/paths.json"
        target = self.root / "external.json"
        target.write_bytes(path.read_bytes())
        path.unlink()
        path.symlink_to(target)
        with self.assertRaises(ValueError):
            self.prepare()
        path.unlink()
        path.write_bytes(target.read_bytes())
        folder = path.parent
        moved = folder.with_name("moved")
        folder.rename(moved)
        folder.symlink_to(moved, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.prepare()
        folder.unlink()
        moved.rename(folder)
        for name in ("../external.json", "/external.json", "data/feed", "nested//file"):
            manifest = self.read(self.second / "checksums.json")
            manifest[name] = digest(target)
            write(self.second / "checksums.json", manifest)
            status = self.read(self.second / "status.json")
            status["checksums"] = digest(self.second / "checksums.json")
            write(self.second / "status.json", status)
            self.pending["runs"] = [self.entry(self.second)]
            self.save_controls()
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.prepare()
            del manifest[name]
            write(self.second / "checksums.json", manifest)

    def test_accept_rejects_changed_plan_ledger_report_code_and_main(self):
        pin = self.prepare()
        preview = self.private / "preview"
        for name in ("plan.json", "ledger.json", "report.json"):
            path = preview / name
            before = path.read_bytes()
            path.write_bytes(before + b" ")
            with self.subTest(name=name), self.assertRaises(ValueError):
                review.build(self.args("accept", "registered", plan_sha256=pin))
            path.write_bytes(before)
        before = self.ledger.read_bytes()
        self.ledger.write_bytes(before + b" ")
        with self.assertRaisesRegex(ValueError, "Review inputs changed"):
            review.build(self.args("accept", "registered", plan_sha256=pin))
        self.ledger.write_bytes(before)
        with patch.object(review, "code_identity", return_value={}):
            with self.assertRaisesRegex(ValueError, "Verifier changed"):
                review.build(self.args("accept", "registered", plan_sha256=pin))
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        with self.assertRaisesRegex(ValueError, "Review inputs changed"):
            review.build(self.args("accept", "registered", plan_sha256=pin))
        self.assertFalse((self.private / "registered").exists())

    def test_output_is_never_replaced_and_failed_publish_can_retry(self):
        with patch.object(review, "no_replace", side_effect=OSError):
            with self.assertRaises(OSError):
                self.prepare()
        self.assertFalse((self.private / "preview").exists())
        self.assertEqual(list(self.private.glob(".review-*")), [])
        pin = self.prepare()
        destination = self.private / "registered"
        destination.mkdir()
        with self.assertRaises(ValueError):
            review.build(self.args("accept", "registered", plan_sha256=pin))
        # The atomic primitive also refuses an empty destination created during publication.
        fd = review.open_dir(self.private)
        try:
            with self.assertRaises(OSError):
                review.no_replace(self.private / "preview", destination, fd)
        finally:
            os.close(fd)
        self.assertTrue((self.private / "preview/plan.json").is_file())

    def test_shared_control_parent_git_output_and_small_budget_fail_safely(self):
        for mode in (0o755, 0o777):
            self.private.chmod(mode)
            with self.assertRaises(ValueError):
                self.prepare()
        self.private.chmod(0o700)
        with self.assertRaises(ValueError):
            review.build(self.args(out=self.repo / "out"))
        with patch.object(review, "MAX_BUNDLE", 1):
            with self.assertRaisesRegex(ValueError, "size limit"):
                self.prepare()
        self.assertFalse((self.private / "preview").exists())

    def test_cli_reports_no_private_values_and_requires_explicit_registration(self):
        command = [sys.executable, "-I", "-B", str(review.HERE), "preview", "--repo", str(self.repo),
                    "--ledger", str(self.ledger), "--runs", str(self.requests), "--at", END,
                    "--out", str(self.private / "cli")]
        evil = self.root / "untrusted-python"
        evil.mkdir()
        marker = self.root / "unexpected-import"
        (evil / "json.py").write_text(f"open({str(marker)!r}, 'w').write('unexpected')\nraise RuntimeError('private marker')")
        environment = dict(self.env, PYTHONPATH=str(evil))
        result = subprocess.run(command, env=environment, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertRegex(result.stdout.decode(), r"^Preview plan SHA-256: [0-9a-f]{64}\n$")
        self.assertEqual(self.read(self.private / "cli/receipt.json")["kind"], "preview")
        self.assertFalse(marker.exists())
        unsafe = subprocess.run([arg for arg in command if arg != "-I"], env=self.env, capture_output=True)
        self.assertEqual(unsafe.returncode, 2)
        self.assertIn("Use isolated Python", unsafe.stderr.decode())
        self.requests.write_text('{"host":"private marker","host":"alpha","runs":[]}')
        command[-1] = str(self.private / "bad-cli")
        bad = subprocess.run(command, env=self.env, capture_output=True)
        self.assertEqual(bad.returncode, 2)
        self.assertIn("Duplicate JSON field", bad.stderr.decode())
        self.assertNotIn("private marker", bad.stderr.decode())
        self.assertFalse((self.private / "bad-cli").exists())

    def test_collection_account_and_root_cannot_register(self):
        with patch.object(review.os, "geteuid", return_value=0):
            with self.assertRaisesRegex(ValueError, "independent unprivileged reviewer"):
                self.prepare()
        with patch.object(review.pwd, "getpwuid") as user:
            user.return_value.pw_name = "nixos-security"
            with self.assertRaisesRegex(ValueError, "independent unprivileged reviewer"):
                self.prepare()

    def test_ledger_change_during_preparation_stops_publication(self):
        project = review.projection

        def changing(*args):
            result = project(*args)
            self.ledger.write_bytes(self.ledger.read_bytes() + b" ")
            return result

        with patch.object(review, "projection", side_effect=changing):
            with self.assertRaisesRegex(ValueError, "Ledger changed during"):
                self.prepare()
        self.assertFalse((self.private / "preview").exists())

    def test_owner_export_and_reviewer_import_verify_all_framed_bytes(self):
        stream = io.BytesIO()
        pin = self.entry(self.second)["statusSha256"]
        review.export_run(self.second, pin, stream)
        packed = self.private / "incoming.evidence"
        packed.write_bytes(stream.getvalue())
        self.pending["runs"] = [{"path": str(packed), "statusSha256": pin}]
        self.save_controls()
        self.prepare()
        self.assertFalse(any((self.private / "preview").rglob("feed")))
        with tempfile.TemporaryDirectory(dir=self.private) as tmp:
            root = Path(tmp)
            for number, payload in enumerate((stream.getvalue()[:-1], stream.getvalue() + b"extra", b"other")):
                packed.write_bytes(payload)
                with self.assertRaises(ValueError):
                    review.copy_run(packed, root / str(number), pin)
        # CLI export produces bytes only, never appending a status line to the stream.
        result = subprocess.run([sys.executable, "-I", "-B", str(review.HERE), "export", "--run", str(self.first),
                                  "--status-sha256", self.entry(self.first)["statusSha256"]],
                                capture_output=True, env=self.env)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        packed.write_bytes(result.stdout)
        review.copy_run(packed, self.private / "exported-first", self.entry(self.first)["statusSha256"])

    def test_failure_after_publication_leaves_complete_generation_for_readback(self):
        pin = self.prepare()
        fsync = os.fsync
        output = self.private / "registered"

        def late_failure(fd):
            if output.exists():
                raise OSError("fixture")
            return fsync(fd)

        with patch.object(review.os, "fsync", side_effect=late_failure):
            with self.assertRaises(OSError):
                review.build(self.args("accept", "registered", plan_sha256=pin))
        self.assertEqual(self.read(output / "receipt.json")["kind"], "registered")
        self.assertEqual(digest(output / "plan.json"), pin)
        self.assertEqual(len(self.read(output / "ledger.json")["runs"]), 2)


if __name__ == "__main__":
    unittest.main()
