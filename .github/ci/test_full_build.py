import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import full_build as trial


class SelectionTests(unittest.TestCase):
    def setUp(self):
        self.current = {h: [h + ".drv", h + "-out"] for h in trial.HOSTS}

    def test_first_build_and_unchanged(self):
        self.assertEqual(trial.select(self.current, {}), self.current)
        self.assertEqual(trial.select(self.current, self.current), {})

    def test_each_host_and_each_identity_field(self):
        for host in trial.HOSTS:
            for index in (0, 1):
                prior = {k: v.copy() for k, v in self.current.items()}
                prior[host][index] += "-old"
                self.assertEqual(list(trial.select(self.current, prior)), [host])

    def test_incomplete_or_extra_host_list(self):
        for data in ({}, dict(self.current, extra=[])):
            with patch.object(trial, "read", return_value=json.dumps(data)):
                with self.assertRaises(trial.TrialError):
                    trial.evaluate("a" * 40)

    def test_evaluation_failures_identify_only_the_stage(self):
        for baseline, stage in ((False, "Current commit"), (True, "Baseline")):
            error = subprocess.CalledProcessError(1, "private command", stderr="private diagnostic")
            with patch.object(trial, "read", side_effect=error):
                with self.assertRaises(trial.TrialError) as result:
                    trial.evaluate("a" * 40, baseline=baseline)
                expected = f"{stage} Nix evaluation failed. Reproduce privately."
                self.assertEqual(str(result.exception), expected)


class BaselineTests(unittest.TestCase):
    def setUp(self):
        self.repo = "owner/repo"
        self.base, self.head = "a" * 40, "b" * 40
        self.run = dict(id=123, repository=dict(full_name=self.repo),
                        head_repository=dict(full_name=self.repo), path=trial.WORKFLOW,
                        head_branch="main", head_sha=self.base, status="completed",
                        conclusion="success", event="workflow_dispatch", run_attempt=2)
        self.job = dict(head_sha=self.base, conclusion="success", steps=[
            dict(name="Build selected systems", conclusion="success"),
            dict(name="Confirm complete baseline", conclusion="success"),
        ])

    def check(self, git=("", "")):
        responses = [json.dumps(self.run), json.dumps(dict(total_count=1, jobs=[self.job]))]
        with patch.object(trial, "read", side_effect=[*responses, *git]) as read:
            value = trial.verified_base("123", self.repo, self.head)
            self.assertIn("/attempts/2/jobs", read.call_args_list[1].args[-1])
            parent_check = ("git", "merge-base", "--is-ancestor", self.base, self.head)
            self.assertEqual(read.call_args_list[2].args, parent_check)
            self.assertIn(trial.WORKFLOW, read.call_args_list[3].args)
            self.assertIn(".github/ci", read.call_args_list[3].args)
            self.assertEqual(value, self.base)

    def test_complete_baseline(self):
        self.check()

    def test_bad_id_is_rejected_before_api_request(self):
        with patch.object(trial, "read") as read:
            for bad in ("0", "12/34", "1\n", "-1", " 123", "1" * 21):
                with self.assertRaises(trial.TrialError):
                    trial.verified_base(bad, self.repo, self.head)
            read.assert_not_called()

    def test_run_provenance_and_status(self):
        for field, value in (
            ("id", 321), ("repository", dict(full_name="another/repo")),
            ("head_repository", dict(full_name="fork/repo")), ("path", "ci.yml"),
            ("head_branch", "other"), ("head_sha", "short"), ("status", "in_progress"),
            ("conclusion", "failure"), ("conclusion", "cancelled"), ("event", "pull_request"),
        ):
            with self.subTest(field=field), patch.dict(self.run, {field: value}):
                with self.assertRaises(trial.TrialError):
                    self.check()

    def test_skipped_partial_and_mismatched_jobs(self):
        for step in self.job["steps"]:
            with patch.dict(step, conclusion="skipped"), self.assertRaises(trial.TrialError):
                self.check()
        for key, value in (("conclusion", "failure"), ("head_sha", self.head), ("steps", [])):
            with patch.dict(self.job, {key: value}), self.assertRaises(trial.TrialError):
                self.check()

    def test_git_rejects_divergence_or_verifier_changes(self):
        error = subprocess.CalledProcessError(1, "git")
        for git in ((error,), ("", error)):
            with self.assertRaises(trial.TrialError):
                self.check(git)


class OutputTests(unittest.TestCase):
    def test_official_cache_only_and_no_hook(self):
        official = "https://cache.nixos.org"
        with patch.object(trial, "read", side_effect=[official + "/", ""]):
            trial.check_cache()
        for values in ([official + " https://example.invalid"], [official, "hook"]):
            with patch.object(trial, "read", side_effect=values), self.assertRaises(trial.TrialError):
                trial.check_cache()

    def test_missing_duplicate_wrong_or_absent_outputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            selected = {"eto": ["a", tmp], "virgil": ["b", tmp]}
            a, b = (dict(drvPath=drv, outputs={"out": tmp}) for drv in ("a", "b"))
            trial.verify_results(selected, [b, a])
            for results in ([a], [a, a], [a, b, a], [a, dict(b, outputs={"out": tmp + "x"})]):
                with self.assertRaises(trial.TrialError):
                    trial.verify_results(selected, results)
        self.assertFalse(Path(tmp).exists())
        with self.assertRaises(trial.TrialError):
            trial.verify_results(selected, [a, b])


class ProgressTests(unittest.TestCase):
    def test_partial_and_unterminated_lines_preserve_writer_position(self):
        log = trial.NixLog()
        with tempfile.TemporaryFile(buffering=0) as errors:
            errors.write(b"building '/nix/store/example.drv'...\ncopying pa")
            offset = errors.tell()
            log.update(errors)
            log.update(errors)
            self.assertEqual(errors.tell(), offset)
            self.assertEqual((log.built, log.fetched), (1, 0))
            errors.write(b"th '/nix/store/example' from 'example'...\nNo space left")
            log.update(errors)
            errors.write(b" on device")
            log.update(errors, final=True)
            self.assertEqual((log.built, log.fetched, log.disk_full), (1, 1, True))

    def test_periodic_output_is_flushed_before_interruption(self):
        proc = Mock()
        free = {"/nix/store": 100, "/tmp": 40}
        with tempfile.TemporaryFile() as errors, patch("builtins.print") as output:
            def wait(timeout):
                self.assertEqual(timeout, 2)
                if proc.wait.call_count == 3:
                    raise KeyboardInterrupt
                os.write(errors.fileno(), b"private diagnostic\nbuilding '/nix/store/private'\n")
                raise subprocess.TimeoutExpired("nix", timeout)

            proc.wait.side_effect = wait
            with patch.object(trial.time, "monotonic", side_effect=[10, 69, 70]), \
                    patch.object(trial, "free_mib", side_effect=[100, 40, 50, 20, 80, 30]), \
                    self.assertRaises(KeyboardInterrupt):
                trial.monitor(proc, errors, 10, free)
        self.assertEqual(output.call_count, 2)
        first, last = output.call_args_list
        self.assertIn("0s |", first.args[0])
        self.assertTrue(first.kwargs["flush"])
        self.assertEqual(
            last.args[0],
            "Build progress 60s | free/min MiB /nix/store=80/50 /tmp=30/20 | building=2 copying=0",
        )
        self.assertTrue(last.kwargs["flush"])

    def test_final_counts_include_bytes_after_last_report(self):
        with tempfile.TemporaryFile() as errors, patch("builtins.print") as output:
            proc = Mock()
            proc.wait.side_effect = lambda timeout: os.write(
                errors.fileno(), b"copying path '/nix/store/private'"
            )
            log = trial.monitor(proc, errors, trial.time.monotonic(), {})
        self.assertEqual(output.call_count, 1)
        self.assertEqual((log.built, log.fetched), (0, 1))
