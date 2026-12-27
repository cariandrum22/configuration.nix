import copy
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from email.message import Message
from urllib.request import HTTPSHandler, ProxyHandler, build_opener
from urllib.response import addinfourl

import ci_full_build as ci
import full_build as trial


def log_line(text):
    return f"2020-01-01T00:00:00.000Z {text}\n"


def log(target, verifier, hosts):
    return "".join(log_line(text) for text in [
        "CI receipt — 1", f"CI target — {target}", f"CI verifier — {verifier}",
        *(f"CI built host — {host}" for host in hosts),
    ])


class LogDownloadTests(unittest.TestCase):
    def download(self, replies, calls):
        class FixtureHTTPS(HTTPSHandler):
            def https_open(self, request):
                calls.append(request)
                status, headers, body = replies.pop(0)
                message = Message()
                for name, value in headers.items():
                    message[name] = value
                response = addinfourl(io.BytesIO(body), message, request.full_url, status)
                response.msg = "Fixture"
                return response

        opener = build_opener(ci.NoRedirect, ProxyHandler({}), FixtureHTTPS())
        with patch.dict(os.environ, GH_TOKEN="fixture-token"), \
                patch.object(ci, "build_opener", return_value=opener):
            return ci.download_log("owner/repo", 123)

    def test_cross_host_redirect_preserves_ansi_and_drops_authorization(self):
        body = b"\x1b[32mcolored log\x1b[0m\n" + log("a" * 40, "b" * 40, ["eto"]).encode()
        calls = []
        result = self.download([
            (302, {"Location": "https://storage.example.invalid/log?sig=fixture"}, b""),
            (200, {}, body),
        ], calls)
        self.assertEqual(result.encode(), body)
        self.assertEqual(calls[0].get_header("Authorization"), "Bearer fixture-token")
        self.assertIsNone(calls[1].get_header("Authorization"))
        self.assertEqual(ci.receipt(result), ("a" * 40, "b" * 40, ["eto"]))

    def test_credentials_are_absent_on_every_additional_redirect(self):
        calls = []
        self.assertEqual(self.download([
            (302, {"Location": "/temporary"}, b""),
            (307, {"Location": "https://storage.example.invalid/log"}, b""),
            (200, {}, b"log"),
        ], calls), "log")
        self.assertEqual(len(calls), 3)
        self.assertTrue(all(r.get_header("Authorization") is None for r in calls[1:]))

    def test_missing_location_downgrade_credentials_and_fragment_are_rejected(self):
        for location in (None, "http://storage.example.invalid/log", "file:///private",
                          "https://user:password@storage.example.invalid/log",
                          "https://storage.example.invalid/log#fragment"):
            calls = []
            headers = {"Location": location} if location else {}
            with self.subTest(location=location), self.assertRaises(ci.trial.TrialError):
                self.download([(302, headers, b"")], calls)
            self.assertEqual(len(calls), 1)

    def test_unauthorized_missing_oversize_and_redirect_loop_are_not_evidence(self):
        for status in (401, 403, 404, 500):
            with self.subTest(status=status), self.assertRaises(ci.trial.TrialError) as error:
                self.download([(status, {}, b"private response")], [])
            self.assertNotIn("private", str(error.exception))
            self.assertNotIn("fixture-token", str(error.exception))
        with patch.object(ci, "MAX_LOG_BYTES", 4), self.assertRaises(ci.trial.TrialError):
            self.download([(200, {}, b"12345")], [])
        calls = []
        with self.assertRaises(ci.trial.TrialError):
            self.download([(302, {"Location": "/loop"}, b"")] * 6, calls)
        self.assertEqual(len(calls), 6)

    def test_timeout_diagnostics_and_signed_urls_are_private(self):
        with patch.dict(os.environ, GH_TOKEN="fixture-token"), \
                patch.object(ci, "build_opener") as opener:
            opener.return_value.open.side_effect = TimeoutError("https://private.invalid?sig=private")
            with self.assertRaises(trial.TrialError) as error:
                ci.download_log("owner/repo", 123)
        self.assertEqual(str(error.exception), "CI log download unavailable")


class ReceiptTests(unittest.TestCase):
    def test_untrusted_source_duplicate_partial_and_skip_receipts(self):
        valid = log("a" * 40, "b" * 40, ["eto"])
        self.assertEqual(ci.receipt(valid), ("a" * 40, "b" * 40, ["eto"]))
        for bad in (valid.replace("Z ", " "), valid + log_line("CI target — " + "c" * 40),
                    valid.replace("CI receipt — 1", "CI receipt — 2"),
                    log("a" * 40, "b" * 40, []),
                    log("a" * 40, "b" * 40, ["eto", "eto"]),
                    log("a" * 40, "b" * 40, ["extra"])):
            with self.subTest(bad=bad), self.assertRaises(trial.TrialError):
                ci.receipt(bad)


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.sha = "a" * 40
        self.run = dict(id=123, run_attempt=2, head_sha=self.sha, head_branch="main",
                        repository=dict(full_name="owner/repo"),
                        head_repository=dict(full_name="owner/repo"), path=ci.WORKFLOW,
                        status="completed", conclusion="success", event="push")
        self.job = dict(id=321, name=ci.JOB, head_sha=self.sha, conclusion="success", steps=[
            dict(name="Select hosts from verified build history", conclusion="success"),
            dict(name="Build selected systems", conclusion="success"),
        ])

    def check(self, run=None, job=None, count=1):
        jobs = dict(total_count=count, jobs=[job or self.job])
        with patch.object(ci, "api", return_value=jobs) as api, \
                patch.object(ci, "commit", side_effect=lambda sha: sha), \
                patch.object(ci, "ancestor", return_value=True), \
                patch.object(ci, "same_verifier", return_value=True), \
                patch.object(ci, "download_log", return_value=log(self.sha, self.sha, ["eto"])):
            result = ci.evidence(run or self.run, "owner/repo", self.sha, self.sha)
            self.assertIn("/attempts/2/jobs", api.call_args.args[0])
            return result

    def test_direct_successful_host_and_specific_attempt(self):
        self.assertEqual(self.check(), dict(run=123, target=self.sha, hosts=["eto"]))

    def test_fork_failed_cancelled_wrong_workflow_or_branch(self):
        for field, value in (
            ("head_repository", dict(full_name="fork/repo")),
            ("repository", dict(full_name="another/repo")),
            ("conclusion", "failure"), ("conclusion", "cancelled"),
            ("status", "in_progress"), ("path", trial.WORKFLOW),
            ("event", "workflow_dispatch"), ("head_branch", "other"),
            ("run_attempt", 0), ("id", -1),
        ):
            run = dict(self.run, **{field: value})
            with self.subTest(field=field), self.assertRaises(trial.TrialError):
                self.check(run=run)

    def test_skipped_build_failed_job_wrong_head_and_incomplete_jobs(self):
        for field, value in (("head_sha", "b" * 40), ("conclusion", "failure"), ("name", "other")):
            with self.subTest(field=field), self.assertRaises(trial.TrialError):
                self.check(job=dict(self.job, **{field: value}))
        job = copy.deepcopy(self.job)
        job["steps"][1]["conclusion"] = "skipped"
        with self.assertRaises(trial.TrialError):
            self.check(job=job)
        with self.assertRaises(trial.TrialError):
            self.check(count=2)

    def test_api_failure_means_full_build_without_diagnostic(self):
        error = subprocess.CalledProcessError(1, "private", stderr="private diagnostic")
        with patch.object(ci, "api", side_effect=error), patch.object(trial, "summary") as summary:
            self.assertEqual(ci.history("owner/repo", self.sha, self.sha), [])
        self.assertEqual(summary.call_args.args[0], "CI history unavailable — building all hosts")


class SelectionTests(unittest.TestCase):
    def setUp(self):
        self.current = {host: [host + ".drv", host + "-output"] for host in trial.HOSTS}

    def test_each_host_requires_direct_success_and_both_identities(self):
        records = [dict(run=123, target="base", hosts=["eto", "virgil"])]
        with patch.object(trial, "evaluate", return_value=self.current):
            selected, reused = ci.choose(self.current, records, trial.evaluate)
        self.assertEqual(set(selected), {"chetter"})
        self.assertEqual(reused, dict(eto=123, virgil=123))
        for field in (0, 1):
            old = copy.deepcopy(self.current)
            old["eto"][field] += "-different"
            with patch.object(trial, "evaluate", return_value=old):
                selected, reused = ci.choose(self.current, records, trial.evaluate)
            self.assertEqual(set(selected), {"eto", "chetter"})
            self.assertEqual(reused, dict(virgil=123))

    def test_one_changed_host_and_multiple_direct_records(self):
        old = copy.deepcopy(self.current)
        old["eto"][0] += "-old"
        records = [dict(run=123, target="old", hosts=list(trial.HOSTS)),
                    dict(run=124, target="new", hosts=["eto"])]
        with patch.object(trial, "evaluate", side_effect=[old, self.current]):
            selected, reused = ci.choose(self.current, records, trial.evaluate)
        self.assertEqual(selected, {})
        self.assertEqual(reused, dict(eto=124, chetter=123, virgil=123))

    def test_missing_or_unusable_evidence_does_not_skip(self):
        self.assertEqual(ci.choose(self.current, [], trial.evaluate), (self.current, {}))
        records = [dict(run=123, target="base", hosts=list(trial.HOSTS))]
        with patch.object(trial, "evaluate", side_effect=trial.TrialError("Unavailable")):
            self.assertEqual(ci.choose(self.current, records, trial.evaluate), (self.current, {}))

    def test_many_mismatches_have_a_fixed_evaluation_budget(self):
        records = [dict(run=n + 1, target=str(n), hosts=list(trial.HOSTS)) for n in range(20)]
        other = {h: [h + "-different.drv", h + "-different-output"] for h in trial.HOSTS}
        with patch.object(trial, "evaluate", return_value=other) as evaluate:
            self.assertEqual(ci.choose(self.current, records, evaluate), (self.current, {}))
        self.assertEqual(evaluate.call_count, 3)
        self.assertEqual([c.args[0] for c in evaluate.call_args_list], ["0", "1", "2"])

    def test_failed_and_duplicate_targets_cannot_exceed_the_budget(self):
        records = [dict(run=n + 1, target=str(n // 3), hosts=list(trial.HOSTS))
                    for n in range(20)]
        with patch.object(trial, "evaluate", side_effect=trial.TrialError("Unavailable")) as evaluate:
            self.assertEqual(ci.choose(self.current, records, evaluate), (self.current, {}))
        self.assertEqual(evaluate.call_count, 3)
        self.assertEqual([c.args[0] for c in evaluate.call_args_list], ["0", "1", "2"])

    def test_shared_evaluation_keeps_each_records_built_host_scope(self):
        records = [dict(run=123, target="shared", hosts=["eto"]),
                    dict(run=124, target="shared", hosts=["chetter"])]
        with patch.object(trial, "evaluate", return_value=self.current) as evaluate:
            selected, reused = ci.choose(self.current, records, evaluate)
        evaluate.assert_called_once_with("shared", baseline=True)
        self.assertEqual(selected, {"virgil": self.current["virgil"]})
        self.assertEqual(reused, dict(eto=123, chetter=124))

    def test_cached_target_can_supply_another_hosts_evidence_after_the_limit(self):
        previous = copy.deepcopy(self.current)
        previous["eto"][0] += "-old"
        records = [dict(run=n + 1, target=str(n), hosts=["eto"])
                    for n in range(3)]
        records.extend([dict(run=4, target="not-evaluated", hosts=list(trial.HOSTS)),
                        dict(run=5, target="0", hosts=["chetter"])])
        with patch.object(trial, "evaluate", return_value=previous) as evaluate:
            selected, reused = ci.choose(self.current, records, evaluate)
        self.assertEqual(evaluate.call_count, 3)
        self.assertEqual(set(selected), {"eto", "virgil"})
        self.assertEqual(reused, dict(chetter=5))


class ExecutionTests(unittest.TestCase):
    def test_plan_removes_token_before_nix_and_checks_verifier_checkout(self):
        head, authority = "a" * 40, "b" * 40
        current = {h: [h + ".drv", h + "-out"] for h in trial.HOSTS}

        def evaluate(*args):
            self.assertNotIn("GH_TOKEN", os.environ)
            return current

        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "output"
            env = dict(GITHUB_SHA=head, CI_VERIFIER_SHA=authority, GH_TOKEN="fixture-token",
                        GITHUB_OUTPUT=str(output))
            with patch.dict(os.environ, env), \
                    patch.object(ci, "commit", side_effect=lambda sha: sha), \
                    patch.object(ci, "ancestor", return_value=True), \
                    patch.object(ci, "same_verifier", return_value=False), \
                    patch.object(trial, "read", side_effect=[head, authority]), \
                    patch.object(trial, "check_cache"), patch.object(trial, "summary"), \
                    patch.object(trial, "evaluate", side_effect=evaluate):
                ci.plan(Path(tmp) / "systems.json")
                self.assertEqual(json.loads((Path(tmp) / "systems.json").read_text()), current)
                self.assertEqual(output.read_text(), "count=3\n")
            with patch.dict(os.environ, env), \
                    patch.object(ci, "commit", side_effect=lambda sha: sha), \
                    patch.object(trial, "read", side_effect=[head, "c" * 40]), \
                    patch.object(trial, "evaluate") as nix, \
                    self.assertRaises(trial.TrialError):
                ci.plan(Path(tmp) / "unused.json")
            nix.assert_not_called()

    def test_failed_build_never_emits_direct_build_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "systems.json"
            path.write_text(json.dumps(dict(eto=["example.drv", "example-output"])))
            with patch.object(trial, "build", side_effect=trial.TrialError("Build failed")), \
                    patch.object(trial, "summary") as summary, \
                    self.assertRaises(trial.TrialError):
                ci.build(path)
            summary.assert_not_called()


class GitProvenanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.git("init", "-b", "main")
        self.git("config", "user.email", "fixture@example.invalid")
        self.git("config", "user.name", "Fixture")
        for path in (ci.WORKFLOW, trial.WORKFLOW, ".github/ci/ci_full_build.py"):
            f = self.root / path
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("fixture\n")
        self.base = self.save("base")
        self.git("checkout", "-b", "feature")
        (self.root / "configuration").write_text("changed\n")
        self.source = self.save("source")
        self.git("checkout", "-b", "merge-ref", self.base)
        self.git("merge", "--no-ff", "-m", "PR merge", self.source)
        self.target = self.git("rev-parse", "HEAD")
        self.git("checkout", "main")
        self.git("merge", "--no-ff", "-m", "main merge", self.source)
        self.head = self.git("rev-parse", "HEAD")

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-c", "commit.gpgsign=false", *args], cwd=self.root,
            stderr=subprocess.DEVNULL, text=True,
        ).strip()

    def save(self, message):
        self.git("add", ".")
        self.git("commit", "-m", message)
        return self.git("rev-parse", "HEAD")

    def evidence(self, target=None):
        run = dict(id=123, run_attempt=1, head_sha=self.source, head_branch="feature",
                    repository=dict(full_name="owner/repo"),
                    head_repository=dict(full_name="owner/repo"), path=ci.WORKFLOW,
                    status="completed", conclusion="success", event="pull_request")
        job = dict(id=321, name=ci.JOB, head_sha=self.source, conclusion="success", steps=[
            dict(name="Select hosts from verified build history", conclusion="success"),
            dict(name="Build selected systems", conclusion="success"),
        ])

        def read(*args):
            if args[0] == "git":
                return self.git(*args[1:])
            return log(target or self.target, self.base, ["eto"])

        with patch.object(ci, "api", return_value=dict(total_count=1, jobs=[job])), \
                patch.object(ci, "download_log", return_value=log(target or self.target, self.base, ["eto"])), \
                patch.object(trial, "read", side_effect=read):
            return ci.evidence(run, "owner/repo", self.head, self.head)

    def test_pr_merge_evidence_is_reusable_after_merge_to_main(self):
        self.assertNotEqual(self.target, self.head)
        self.assertEqual(self.evidence(), dict(run=123, target=self.target, hosts=["eto"]))

    def test_wrong_merge_target_or_changed_verifier_cannot_seed_main(self):
        with self.assertRaises(trial.TrialError):
            self.evidence(target=self.source)
        (self.root / ci.WORKFLOW).write_text("changed verifier\n")
        self.head = self.save("changed verifier")
        with self.assertRaises(trial.TrialError):
            self.evidence()
