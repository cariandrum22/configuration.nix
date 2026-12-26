"""Private review projection tests using only synthetic observations and a disposable Git repo."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import triage
from report import finding_id
from snapshot import digest, write

KEY = finding_id("TEST-1", "demo", "1")
END = "2026-01-05T00:00:00Z"
DUE = "2026-01-03T00:00:00Z"
REVIEW = {
    "reviewer": "tester",
    "reason": "example",
    "evidence": "fixture",
    "at": "2026-01-01T12:00:00Z",
}
COVERAGE = {"unresolved": [], "recovered": {}}


def ledger(host="alpha"):
    return {
        "version": 1,
        "host": host,
        "runs": [],
        "assessments": [],
        "deferrals": [],
        "resolutions": [],
    }


def sample(drv="/one.drv", outputs=("/bin", "/lib"), patches=("foo", "bar")):
    candidate = {
        "finding": KEY,
        "id": "TEST-1",
        "package": "demo",
        "version": "1",
        "outputs": list(outputs),
        "score": "1",
        "kev": True,
        "patchFiltered": True,
    }
    obs = {"finding_id": KEY, "resolution": "exact", "component_ref": drv}
    component = {
        "finding_id": KEY,
        "component_id": drv,
        "drv_path": drv,
        "pname": "demo",
        "version": "1",
        "output_paths": list(outputs),
        "patches": list(patches),
    }
    paths = {p: {"narHash": "hash-" + p, "deriver": drv} for p in outputs}
    return (
        [candidate],
        {"schema_version": 1, "observations": [obs], "components": [component]},
        paths,
    )


def rows(*args, **kwargs):
    return triage.components(*sample(*args, **kwargs), COVERAGE)


def baseline(day, items, paths=(), *, gap=False, position=None):
    meta = {
        "started": f"2026-01-0{day}T01:00:00Z",
        "finished": f"2026-01-0{day}T02:00:00Z",
        "statusSha256": f"status-{day}",
        "checksums": f"manifest-{day}",
        "output": f"root-{day}",
        "state": "review_required" if gap else "observed",
    }
    return meta, day if position is None else position, set(paths), items


class Attribution(unittest.TestCase):
    def test_component_identity_ignores_order_score_and_aggregate_filter(self):
        expected = rows()[0]
        args = sample(outputs=("/lib", "/bin"), patches=("bar", "foo"))
        args[0][0].update(score="9", patchFiltered=False, kev=False)
        self.assertEqual(triage.components(*args, COVERAGE)[0]["findingId"], expected["findingId"])
        args[2]["/bin"]["narHash"] = "different"
        changed = triage.components(*args, COVERAGE)[0]
        self.assertNotEqual(changed["findingId"], expected["findingId"])
        self.assertEqual(changed["referenceKey"], expected["referenceKey"])

    def test_multiple_derivations_and_inexact_mappings(self):
        candidates, evidence, paths = sample()
        _, other, more = sample("/two.drv", ("/dev",))
        paths.update(more)
        candidates[0]["outputs"].append("/dev")
        evidence["components"].extend(other["components"])
        evidence["observations"].extend(other["observations"])
        both = triage.components(candidates, evidence, paths, COVERAGE)
        self.assertEqual(len({r["findingId"] for r in both}), 2)
        evidence["observations"][1]["resolution"] = "expanded"
        direct, expanded = triage.components(candidates, evidence, paths, COVERAGE)
        self.assertTrue(direct["findingId"])
        self.assertIsNone(expanded["findingId"])
        self.assertEqual(expanded["attribution"], "expanded")
        evidence["components"].append(other["components"][0])
        with self.assertRaises(ValueError):
            triage.components(candidates, evidence, paths, COVERAGE)

    def test_recovery_cannot_verify_an_old_or_ambiguous_derivation(self):
        other = dict(COVERAGE, recovered={"/bin": "/other.drv"})
        ambiguous = dict(COVERAGE, ambiguous={"/bin": ["/one.drv", "/other.drv"]})
        for coverage in (other, ambiguous):
            row = triage.components(*sample(), coverage)[0]
            self.assertIsNone(row["findingId"])
            self.assertIn("unverified_deriver", row["gaps"])

    def test_derivation_and_package_uncertainty(self):
        args = sample()
        args[2]["/bin"]["deriver"] = "/other.drv"
        self.assertIsNone(triage.components(*args, COVERAGE)[0]["findingId"])
        recovered = dict(COVERAGE, recovered={"/bin": "/one.drv"})
        self.assertEqual(
            triage.components(*args, recovered)[0]["findingId"], rows()[0]["findingId"]
        )
        args[1]["components"][0]["version"] = ""
        self.assertIsNone(triage.components(*args, recovered)[0]["findingId"])
        self.assertIsNone(rows("", ())[0]["findingId"])
        self.assertIsNone(
            triage.components(*sample(), dict(COVERAGE, unresolved=["/bin"]))[0]["findingId"]
        )


class History(unittest.TestCase):
    def setUp(self):
        self.ledger = ledger()
        self.a = baseline(1, rows())
        self.first = self.project(self.a)["occurrences"][0]
        self.finding = self.first["observation"]["findingId"]
        self.oid = self.first["occurrenceId"]
        self.ledger["assessments"] = [
            dict(REVIEW, findingId=self.finding, status="affected", expires=END)
        ]
        self.ledger["deferrals"] = [dict(REVIEW, occurrenceId=self.oid, due=DUE, expires=END)]

    def project(self, *runs, at=END):
        return triage.project(self.ledger, runs, triage.timestamp(at))

    def test_expiry_changes_only_the_review(self):
        for at, state in [
            (REVIEW["at"], "current"),
            ("2026-01-04T23:59:59Z", "current"),
            ("2026-01-05T09:00:00+09:00", "expired"),
        ]:
            result = self.project(self.a, at=at)
            item = result["occurrences"][0]
            self.assertEqual(result["observedDeferrals"], {state: 1})
            self.assertEqual(
                result["observedAssessments"], {"affected" if state == "current" else "expired": 1}
            )
            self.assertEqual(item["state"], "observed")
            self.assertEqual(item["deferral"]["state"], state)
            self.assertEqual(item["deferral"]["due"], DUE)
            self.assertEqual(item["assessment"]["state"], state)
            self.assertEqual(item["assessment"]["status"], "affected")
            self.assertEqual(item["assessment"]["reviewer"], "tester")
            self.assertTrue(item["observation"]["candidate"]["patchFiltered"])

    def test_repeat_same_main_and_unrelated_revision(self):
        runs = (self.a, baseline(2, rows(), position=1), baseline(3, rows()))
        result = self.project(*runs)
        self.assertEqual(result, self.project(*runs))
        self.assertEqual([o["occurrenceId"] for o in result["occurrences"]], [self.oid])
        self.assertEqual(result["occurrences"][0]["last"], "status-3")
        self.assertEqual([r["changes"]["opened"] for r in result["history"]], [1, 0, 0])

    def test_original_deadline_is_independent_of_deferral(self):
        for at, reached in [("2026-01-02T23:59:59Z", False), (DUE, True)]:
            decision = self.project(self.a, at=at)["occurrences"][0]["deferral"]
            self.assertEqual(decision["originalDueReached"], reached)
            self.assertEqual(decision["state"], "current")
        self.ledger["deferrals"][0]["at"] = "2026-01-04T00:00:00Z"
        self.assertTrue(self.project(self.a)["occurrences"][0]["deferral"]["originalDueReached"])

    def test_same_component_another_host_does_not_inherit_deferral(self):
        self.ledger["host"] = "beta"
        with self.assertRaises(ValueError):
            self.project(self.a)
        self.ledger["deferrals"] = []
        item = self.project(self.a)["occurrences"][0]
        self.assertNotEqual(item["occurrenceId"], self.oid)
        self.assertEqual(item["assessment"]["findingId"], self.finding)
        self.assertNotIn("deferral", item)

    def test_earlier_component_assessment_is_valid_on_a_later_host(self):
        self.ledger["host"] = "beta"
        self.ledger["deferrals"] = []
        item = self.project(baseline(2, rows()), at=DUE)["occurrences"][0]
        self.assertEqual(item["assessment"]["state"], "current")
        self.assertNotIn("deferral", item)

    def test_rebuild_reference_only_and_patch_change(self):
        for items, refs in [(rows("/rebuild.drv"), [self.finding]), (rows(patches=("new",)), [])]:
            _, other = self.project(self.a, baseline(2, items))["occurrences"]
            self.assertNotIn("assessment", other)
            self.assertNotIn("deferral", other)
            self.assertEqual(other["referenceOnly"], refs)

    def test_gap_disappearance_and_fixed_assessment_never_close(self):
        self.ledger["assessments"][0]["status"] = "fixed"
        gap = baseline(2, rows("", ()), gap=True)
        missing = self.project(self.a, gap)
        self.assertEqual(missing["counts"], {"not_detected": 1, "unbound": 1})
        self.assertNotIn("deferral", missing["unbound"][0])
        back = self.project(self.a, gap, baseline(3, []), baseline(4, rows()))
        self.assertEqual(
            back["history"][1]["changes"], {"opened": 0, "noLongerDetected": 1, "unbound": 1}
        )
        self.assertEqual(back["history"][-1]["changes"]["opened"], 0)
        self.assertEqual(len(back["occurrences"]), 1)
        self.assertEqual(back["occurrences"][0]["occurrenceId"], self.oid)

    def test_verified_resolution_and_recurrence(self):
        resolution = dict(
            REVIEW, at="2026-01-02T12:00:00Z", occurrenceId=self.oid, statusSha256="status-2"
        )
        self.ledger["resolutions"] = [resolution]
        for invalid in [baseline(2, rows()), baseline(2, [], gap=True), baseline(2, [], ["/lib"])]:
            with self.assertRaises(ValueError):
                self.project(self.a, invalid)
        old, new = self.project(
            self.a, baseline(2, []), baseline(3, rows()), at="2026-01-03T12:00:00Z"
        )["occurrences"]
        self.assertEqual(old["state"], "closed")
        self.assertEqual(old["deferral"]["state"], "ended")
        self.assertFalse(old["deferral"]["originalDueReached"])
        self.assertNotEqual(new["occurrenceId"], self.oid)
        self.assertNotIn("deferral", new)
        resolution["at"] = "2026-01-03T13:00:00Z"
        with self.assertRaisesRegex(ValueError, r"runs\[3\] Previous resolution"):
            self.project(self.a, baseline(2, []), baseline(3, rows()))

    def test_unbound_components_cannot_reuse_assessments(self):
        uncertain = baseline(1, rows("", ()))
        self.ledger["deferrals"] = []
        with self.assertRaisesRegex(ValueError, "Unmatched assessment"):
            self.project(uncertain)

    def test_foreign_and_conflicting_reviews(self):
        review = self.ledger["assessments"][0]
        for records in [
            [dict(review, status="accepted")],
            [dict(review, reason=" ")],
            [review, dict(review, status="not_affected")],
        ]:
            self.ledger["assessments"] = records
            with self.assertRaises(ValueError):
                self.project(self.a)

    def test_invalid_order_and_records(self):
        for next_run in [self.a, baseline(2, [], position=0), baseline(6, [])]:
            with self.assertRaises(ValueError):
                self.project(self.a, next_run)
        d = self.ledger["deferrals"][0]
        for entries in [
            [d, d],
            [dict(d, reason=None)],
            [dict(d, at="2025-12-31T10:00:00Z")],
            [dict(d, expires=d["at"])],
            [dict(d, due="2026-01-01")],
            [dict(d, action="deploy")],
        ]:
            self.ledger["deferrals"] = entries
            with self.assertRaises(ValueError):
                self.project(self.a)


class PrivateCLI(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d = Path(tmp.name).resolve()
        self.repo = self.d / "repo"
        self.repo.mkdir()
        self.env = {"HOME": str(self.d), "GIT_CONFIG_NOSYSTEM": "1", "PATH": os.environ["PATH"]}

        def git(*args):
            return subprocess.check_output(
                [
                    "git",
                    "-c",
                    "user.email=test@example.invalid",
                    "-c",
                    "user.name=fixture",
                    "-c",
                    "commit.gpgsign=false",
                    *args,
                ],
                cwd=self.repo,
                env=self.env,
                text=True,
            ).strip()

        git("init", "--quiet", "-b", "main")
        write(self.repo / "flake.lock", {})
        git("add", "flake.lock")
        tree = git("write-tree")
        base = git("commit-tree", tree, "-m", "base")
        side = git("commit-tree", tree, "-p", base, "-m", "side")
        tip = git("commit-tree", tree, "-p", base, "-p", side, "-m", "merge")
        git("update-ref", "refs/remotes/origin/main", tip)
        self.run_dir = self.d / "evidence"
        self.folder = self.run_dir / base / "alpha"
        self.folder.mkdir(parents=True)
        sources = [
            {"sha": s, "tree": tree, "lockSha256": digest(self.repo / "flake.lock")}
            for s in (base, side)
        ]
        self.inputs = {
            "sources": sources,
            "hosts": ["alpha"],
            "started": "2026-01-01T00:00:00Z",
            "verifier": {"dirty": False},
        }
        candidates, evidence, paths = sample()
        for k, v in {
            "paths": paths,
            "candidates": candidates,
            "evidence": evidence,
            "coverage": COVERAGE,
            "inventory": {"output": "/bin"},
        }.items():
            write(self.folder / (k + ".json"), v)
        for k in ("tools", "snapshot"):
            write(self.run_dir / (k + ".json"), {})
        self.pin()

    def pin(self, state="observed"):
        r = self.run_dir
        write(r / "inputs.json", self.inputs)
        write(
            r / "checksums.json",
            {
                str(p.relative_to(r)): digest(p)
                for p in r.rglob("*.json")
                if p.name not in ("status.json", "checksums.json")
            },
        )
        write(
            r / "status.json",
            {
                "state": state,
                "finished": "2026-01-01T00:01:00Z",
                "checksums": digest(r / "checksums.json"),
            },
        )
        self.ledger = ledger()
        self.ledger["runs"].append({"path": str(r), "statusSha256": digest(r / "status.json")})
        write(self.d / "ledger.json", self.ledger)

    def invoke(self, out="out", code=2):
        dest = self.d / out
        p = subprocess.run(
            [
                sys.executable,
                "-B",
                triage.HERE,
                "--ledger",
                self.d / "ledger.json",
                "--repo",
                self.repo,
                "--out",
                dest,
                "--at",
                END,
            ],
            env=self.env,
            capture_output=True,
            check=False,
        )
        self.assertEqual(p.returncode, code)
        self.diagnostic = p.stderr.decode()
        if not code:
            self.assertEqual(dest.stat().st_mode & 0o777, 0o700)
            return (dest / "report.json").read_bytes()

    def test_base_only_read_only_and_reproducible(self):
        # The second source has no directory. It must never be read.
        original = self.invoke(code=0)
        self.assertEqual(original, self.invoke("repeat", 0))
        self.invoke()
        self.assertEqual((self.d / "out/report.json").read_bytes(), original)
        self.assertEqual(len(json.loads(original)["history"]), 1)
        for path in ("repo/out", "evidence/out"):
            self.invoke(path)
            self.assertFalse((self.d / path).exists())

    def test_dirty_verifier_visible_without_losing_history(self):
        self.inputs["verifier"]["dirty"] = True
        self.pin()
        result = json.loads(self.invoke(code=0))
        self.assertEqual(result["dirtyVerifierRuns"], [1])
        self.assertIn("uncommitted verifier", self.diagnostic)
        self.assertEqual(result["counts"]["observed"], 1)
        self.inputs["verifier"]["dirty"] = "false"
        self.pin()
        self.invoke("bad")
        self.assertIn("runs[1]", self.diagnostic)

    def test_error_location_keeps_private_values_out_of_diagnostics(self):
        self.ledger["deferrals"] = [
            dict(REVIEW, occurrenceId="first", due=DUE, expires=END),
            dict(REVIEW, occurrenceId="second", due="private invalid value", expires=END),
        ]
        write(self.d / "ledger.json", self.ledger)
        self.invoke()
        self.assertIn("deferrals[2]", self.diagnostic)
        self.assertNotIn("private invalid value", self.diagnostic)

    def test_output_parent_must_be_private(self):
        parent = self.d / "shared"
        parent.mkdir()
        parent.chmod(0o755)
        self.invoke("shared/out")
        self.assertIn("private", self.diagnostic)
        self.assertFalse((parent / "out").exists())

    def test_failed_publication_allows_retry(self):
        dest = self.d / "retry"
        before = set(self.d.iterdir())
        for fail in (
            patch.object(triage, "write", side_effect=OSError),
            patch.object(Path, "rename", side_effect=OSError),
        ):
            with fail, self.assertRaises(OSError):
                triage.publish(dest, {})
            self.assertEqual(set(self.d.iterdir()), before)
        self.invoke("retry", 0)

    def test_status_pin_manifest_and_content_tampering(self):
        for path in [
            self.run_dir / "status.json",
            self.run_dir / "checksums.json",
            self.folder / "candidates.json",
        ]:
            contents = path.read_bytes()
            path.write_bytes(contents + b" ")
            with self.assertRaisesRegex(ValueError, "Evidence digest mismatch"):
                triage.report(self.ledger, self.repo, END)
            self.invoke()
            self.assertFalse((self.d / "out").exists())
            path.write_bytes(contents)

    def test_only_completed_main_history_is_accepted(self):
        self.pin("review_required")
        result = triage.report(self.ledger, self.repo, END)
        self.assertEqual(result["history"][0]["state"], "review_required")
        self.pin("incomplete")
        with self.assertRaisesRegex(ValueError, "Incomplete evidence"):
            triage.report(self.ledger, self.repo, END)
        self.inputs["sources"].reverse()
        self.pin()
        with self.assertRaisesRegex(ValueError, "main baseline"):
            triage.report(self.ledger, self.repo, END)

    def test_duplicate_json_and_inconsistent_lock(self):
        original = (self.d / "ledger.json").read_text()
        (self.d / "ledger.json").write_text('{"version":1,' + original[1:])
        self.invoke()
        self.inputs["sources"][0]["lockSha256"] = "wrong"
        self.pin()
        with self.assertRaisesRegex(ValueError, "Wrong lock"):
            triage.report(self.ledger, self.repo, END)
