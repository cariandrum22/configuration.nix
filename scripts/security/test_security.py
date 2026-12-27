"""Offline regression tests. All inventories and observations are synthetic."""

import csv
import datetime as dt
import gzip
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import report
import scan
import snapshot
import triage
import worker
from snapshot import read, write

WHEN = dt.datetime(2026, 1, 2, tzinfo=dt.timezone.utc)
CVE = "CVE-2000-0000"
PACKAGE = {"name": "demo", "version": "1"}
REF = "/fake.drv"
VULNIX = {**PACKAGE, "pname": "demo", "derivation": REF, "affected_by": [CVE]}


class Inputs(unittest.TestCase):
    def test_vulnix_requires_matching_status_and_data(self):
        worker.check_result("vulnix", 2, [VULNIX])
        worker.check_result("vulnix", 0, [])
        for status, data in [
            (2, []),
            (0, [VULNIX]),
            (2, [{}]),
            (1, []),
            (0, {}),
            (2, [None]),
            (2, [dict(VULNIX, pname=None)]),
            (2, [dict(VULNIX, version=1)]),
        ]:
            with self.assertRaises(ValueError):
                worker.check_result("vulnix", status, data)

    def test_grype_error_is_not_an_empty_scan(self):
        worker.check_result("grype", 0, {"matches": []})
        for code, data in [
            (0, {}),
            (0, {"matches": None}),
            (1, {"matches": []}),
            (0, [{}]),
            (0, {"matches": [None]}),
        ]:
            with self.assertRaises(ValueError):
                worker.check_result("grype", code, data)

    def test_catalog_count_and_ids(self):
        catalog = {"count": 1, "vulnerabilities": [{"cveID": CVE}]}
        self.assertEqual(snapshot.verify_kev(catalog), {CVE})
        for item in [
            dict(catalog, count=2),
            dict(catalog, vulnerabilities=[]),
            dict(catalog, vulnerabilities=catalog["vulnerabilities"] * 2),
        ]:
            with self.assertRaises(ValueError):
                snapshot.verify_kev(item)

    def test_both_clocks_must_be_fresh(self):
        manifest = {
            "year": 2026,
            "captured": WHEN.isoformat(),
            "grype": {"built": WHEN.isoformat()},
        }
        self.assertTrue(snapshot.fresh(manifest, WHEN + dt.timedelta(hours=24)))
        self.assertFalse(snapshot.fresh(manifest, WHEN - dt.timedelta(seconds=1)))
        manifest["captured"] = (WHEN - dt.timedelta(hours=24, seconds=1)).isoformat()
        self.assertFalse(snapshot.fresh(manifest, WHEN))

    def test_delayed_grype_release_has_a_separate_limit(self):
        manifest = {
            "year": 2026,
            "captured": WHEN.isoformat(),
            "grype": {"built": (WHEN - dt.timedelta(hours=48)).isoformat()},
        }
        self.assertTrue(snapshot.fresh(manifest, WHEN))
        self.assertFalse(snapshot.fresh(manifest, WHEN + dt.timedelta(seconds=1), started=WHEN))
        manifest["grype"]["built"] = (WHEN + dt.timedelta(seconds=1)).isoformat()
        self.assertFalse(snapshot.fresh(manifest, WHEN))

    def test_utc_rollover_allows_completion_but_not_a_new_run(self):
        start = WHEN.replace(month=12, day=31, hour=23, minute=55)
        end = start + dt.timedelta(minutes=10)
        m = {"year": 2026, "captured": start.isoformat(), "grype": {"built": start.isoformat()}}
        self.assertTrue(snapshot.fresh(m, end, started=start))
        self.assertFalse(snapshot.fresh(m, end))
        self.assertFalse(snapshot.fresh(m, end + dt.timedelta(days=1), started=start))
        self.assertIn("nvd/nvdcve-2.0-2021.json.gz", snapshot.feeds(2026))
        self.assertNotIn("nvd/nvdcve-2.0-2021.json.gz", snapshot.feeds(2027))

    def test_nvd_new_year_requires_real_empty_array(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "year.gz"
            record = {
                "format": "NVD_CVE",
                "note": "x" * 2048,
                "totalResults": 0,
                "vulnerabilities": [],
            }
            path.write_bytes(gzip.compress(json.dumps(record).encode()))
            self.assertEqual(snapshot.nvd_header(path, True)["totalResults"], 0)
            with self.assertRaises(ValueError):
                snapshot.nvd_header(path, False)
            record["vulnerabilities"] = [{}]
            path.write_bytes(gzip.compress(json.dumps(record).encode()))
            with self.assertRaises(ValueError):
                snapshot.nvd_header(path, True)

    def test_changed_snapshot_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in [*snapshot.feeds(2026), "grype/6/import.json", "grype/6/vulnerability.db"]:
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_bytes(b"one")
            m = {
                "year": 2026,
                "urls": snapshot.feeds(2026),
                "hashes": snapshot.file_hashes(root, 2026),
            }
            write(root / "snapshot.json", m)
            snapshot.verify(root, m)
            (root / "cpes.csv").write_bytes(b"two")
            with self.assertRaises(ValueError):
                snapshot.verify(root, m)

    def test_advisories_survive_toplevel_refusal(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            ok = subprocess.CompletedProcess(
                [], 0, '{"selected":{"demo":{"advisories":["demo"]}}}', ""
            )
            fail = subprocess.CompletedProcess(
                [],
                1,
                "",
                "Package ‘demo-1’ in demo.nix:2 is marked as insecure, refusing to evaluate.",
            )
            with (
                patch("scan.subprocess.run", side_effect=[ok, fail]),
                patch("sys.stderr"),
                self.assertRaises(ValueError),
            ):
                scan.build(path, "abc", "test", path, path)
            folder = path / "abc" / "test"
            self.assertEqual(read(folder / "evaluation.json")["packages"], ["demo-1"])
            self.assertEqual(
                read(path / "status.json"),
                {
                    "state": "incomplete",
                    "reason": "insecure_package",
                    "sha": "abc",
                    "host": "test",
                    "packages": ["demo-1"],
                },
            )
            self.assertEqual(
                read(folder / "advisories.json")["selected"]["demo"]["advisories"], ["demo"]
            )
            diagnostic = "error: Refusing to evaluate package 'demo-1' in path.nix:1 because it is marked as insecure"
            self.assertEqual(
                scan.refusal(diagnostic), {"status": "insecure", "packages": ["demo-1"]}
            )
            self.assertEqual(scan.refusal("unrelated")["status"], "unknown")

    def test_generic_evaluation_error_keeps_diagnostics_private(self):
        failure = subprocess.CompletedProcess([], 1, "", "private diagnostic")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            with (
                patch("scan.subprocess.run", return_value=failure),
                patch("sys.stderr"),
                self.assertRaises(ValueError),
            ):
                scan.build(path, "abc", "test", path, path)
            status = read(path / "status.json")
            self.assertEqual(status["state"], "incomplete")
            self.assertEqual(status["reason"], "evaluation_failed")
            self.assertEqual(status["packages"], [])
            self.assertNotIn(failure.stderr, json.dumps(status))

    def test_watchlist_includes_nondefault_outputs(self):
        pkg = {**PACKAGE, "outputs": ["/bin", "/lib"], "advisories": []}
        self.assertEqual(report.watchlist({"demo": pkg}, {"/lib": {}})["demo"]["present"], ["/lib"])
        self.assertEqual(report.watchlist({"demo": pkg}, {})["demo"]["state"], "not_in_closure")
        pkg["outputs"] = None
        self.assertEqual(report.watchlist({"demo": pkg}, {})["demo"]["state"], "unresolved")


class Results(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.run = Path(temp.name)
        self.folder = self.run / ("a" * 40) / "host"
        self.folder.mkdir(parents=True)
        self.db = {"valid": True, "from": "test", "schemaVersion": "test", "built": "test"}
        write(self.run / "inputs.json", {"hosts": ["host"], "sources": [{"sha": "a" * 40}]})
        write(self.run / "snapshot.json", {"grype": self.db, "captured": "test", "kev": "test"})
        write(self.run / "kev-ids.json", [CVE])
        key = report.finding_id(CVE, "demo", "1")
        self.row = {
            "finding_id": key,
            "package": "demo",
            "version": "1",
            "scanners": ["grype"],
            "severity": "4",
            "vuln_id": CVE,
            "patch_state": "no_component_match",
            "suppressed_by_patch_evidence": False,
        }
        self.component = {
            "finding_id": key,
            "component_id": REF,
            "drv_path": REF,
            "pname": "demo",
            "version": "1",
            "output_paths": ["/out", "/dev-output"],
            "patches": [],
            "suppressed_by_patch_evidence": False,
        }
        self.obs = {
            "finding_id": key,
            "scanner": "grype",
            "vuln_id": CVE,
            "package": "demo",
            "version": "1",
            "observation_id": "one",
            "component_ref": REF,
            "resolution": "exact",
        }
        self.data = {
            "schema_version": 1,
            "observations": [self.obs],
            "components": [self.component],
            "findings": [self.row],
        }
        self.sbom = {"components": [{**PACKAGE, "bom-ref": REF}]}
        self.grype = {
            "descriptor": {"db": {"status": self.db}},
            "matches": [{"artifact": {**PACKAGE, "id": REF}, "vulnerability": {"id": CVE}}],
        }
        self.vulnix = []
        self.watch = {"selected": {}, "beforeOverrides": {}}
        for name, data in {
            "inventory.json": {"output": "/root", "drv": "/root.drv"},
            "paths.json": {"/root": {"narHash": "root"}, "/out": {"narHash": "output"}},
            "derivers.json": {"missingDrv": [], "unknownDeriver": [], "recovered": {}},
            "findings.sarif": {
                "runs": [
                    {
                        "results": [
                            {"ruleId": CVE, "properties": {"package": "demo", "version": "1"}}
                        ]
                    }
                ]
            },
        }.items():
            write(self.folder / name, data)
        self.csv([self.component])

    def csv(self, components):
        with (self.folder / "sbom.csv").open("w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["store_path", "pname", "version", "output_paths_json", "patch_paths_json"])
            for c in components:
                w.writerow(
                    [
                        c["component_id"],
                        c["pname"],
                        c["version"],
                        json.dumps(c["output_paths"]),
                        json.dumps(c["patches"]),
                    ]
                )

    def save(self):
        for name, data in {
            "grype.json": self.grype,
            "vulnix.json": self.vulnix,
            "evidence.json": self.data,
            "sbom.cdx.json": self.sbom,
            "advisories.json": self.watch,
            "grype.status": 0,
            "vulnix.status": 2 if self.vulnix else 0,
        }.items():
            write(self.folder / name, data)

    def observe(self):
        self.save()
        return report.observations(
            self.folder, self.folder, {CVE}, read(self.run / "snapshot.json")
        )

    def test_same_version_changed_outputs_stay_visible(self):
        counts, rows = self.observe()
        self.assertEqual(counts["resolution"]["grype"]["exact"], 1)
        self.assertEqual(rows[0]["outputs"], ["/out"])
        b = dict(rows[0], version="2", outputs=["/other"])
        delta = report.compare([*rows, b], [b, dict(b, package="other")])
        self.assertEqual(len(delta["persistent"]), 1)
        self.assertEqual(len(delta["persistent"][0]["before"]), 2)
        self.assertEqual(len(delta["new"]), 1)
        self.assertEqual(len(report.compare(rows, [])["noLongerDetected"]), 1)

    def test_triage_consumes_generated_reports_including_filtered_rows(self):
        paths = read(self.folder / "paths.json")
        paths["/out"]["deriver"] = REF
        write(self.folder / "paths.json", paths)
        for filtered in (False, True):
            if filtered:
                self.row["suppressed_by_patch_evidence"] = True
                self.component.update(suppressed_by_patch_evidence=True, patches=[CVE + ".patch"])
                self.csv([self.component])
                write(self.folder / "findings.sarif", {"runs": [{"results": []}]})
            self.observe()
            (row,) = triage.components(
                read(self.folder / "candidates.json"),
                read(self.folder / "evidence.json"),
                read(self.folder / "paths.json"),
                read(self.folder / "coverage.json"),
            )
            self.assertTrue(row["findingId"])
            self.assertEqual(row["outputs"], {"/out": "output"})
            self.assertTrue(row["candidate"]["kev"])
            self.assertEqual(row["candidate"]["patchFiltered"], filtered)

    def test_grype_ref_is_derived_without_touching_raw(self):
        raw = json.dumps(self.grype)
        bound = json.loads(worker.bind_grype(raw, self.sbom))
        self.assertEqual(bound["matches"][0]["artifact"]["bom-ref"], REF)
        self.observe()
        self.assertEqual(read(self.folder / "grype.json"), json.loads(raw))
        self.grype["matches"][0]["artifact"]["bom-ref"] = "/wrong"
        with self.assertRaises(ValueError):
            self.observe()

    def test_ambiguous_or_mismatched_bom_ref(self):
        self.sbom["components"] *= 2
        with self.assertRaises(ValueError):
            self.observe()
        self.sbom["components"].pop()
        self.sbom["components"][0]["version"] = "2"
        with self.assertRaises(ValueError):
            self.observe()

    def test_two_derivations_missing_one_observation_or_component(self):
        second = "/two.drv"
        self.sbom["components"].append({**PACKAGE, "bom-ref": second})
        self.grype["matches"].append(
            {"artifact": {**PACKAGE, "id": second}, "vulnerability": {"id": CVE}}
        )
        self.data["observations"].append(dict(self.obs, component_ref=second, observation_id="two"))
        self.data["components"].append(dict(self.component, component_id=second, drv_path=second))
        self.csv(self.data["components"])
        self.assertEqual(self.observe()[0]["resolution"]["grype"]["exact"], 2)
        for key in ["observations", "components"]:
            last = self.data[key].pop()
            with self.assertRaises(ValueError):
                self.observe()
            self.data[key].append(last)
        self.row["package"] = "other"
        with self.assertRaises(ValueError):
            self.observe()

    def test_vulnix_dropped_derivation(self):
        self.vulnix = [VULNIX, dict(VULNIX, derivation="/other.drv")]
        self.row["scanners"].append("vulnix")
        self.data["observations"].extend(
            [
                dict(self.obs, scanner="vulnix", observation_id="two"),
                dict(
                    self.obs,
                    scanner="vulnix",
                    observation_id="three",
                    component_ref="/other.drv",
                    resolution="expanded",
                ),
            ]
        )
        self.assertEqual(self.observe()[0]["resolution"]["vulnix"]["expanded"], 1)
        self.data["observations"].pop()
        with self.assertRaises(ValueError):
            self.observe()

    def capture(self, valid, graph=None, outputs="/out"):
        if graph is None:
            graph = "/root.drv\n" + REF

        def query(*args):
            if args == ("nix-store", "--query", "--requisites", "/root.drv"):
                return graph
            if args == ("nix-store", "--query", "--valid-derivers", "/out"):
                return valid
            if args == ("nix-store", "--query", "--outputs", REF):
                return outputs
            raise AssertionError("Unexpected store query")

        with (
            patch.object(Path, "is_file", return_value=True),
            patch.object(scan, "output", side_effect=query),
        ):
            scan.capture_derivers(self.folder)
        return read(self.folder / "derivers.json")

    def test_recovery_requires_a_unique_valid_derivation_in_the_graph_and_sbom(self):
        for valid, recovered in [
            (REF, {"/out": REF}),
            (REF + "\n" + REF, {"/out": REF}),
            ("", {}),
            ("/other.drv", {}),
            (REF + "\n/other.drv", {"/out": REF}),
        ]:
            with self.subTest(valid=valid):
                self.assertEqual(self.capture(valid)["recovered"], recovered)

    def test_unique_target_deriver_persists_the_recovery_evidence(self):
        saved = self.capture(REF + "\n/other.drv")
        self.assertEqual(saved["derivationGraph"]["root"], "/root.drv")
        self.assertEqual(saved["derivationGraph"]["derivations"], [REF, "/root.drv"])
        self.assertEqual(
            saved["recoveryEvidence"]["/out"],
            {
                "valid": [REF, "/other.drv"],
                "inGraph": [REF],
                "inSbom": [REF],
                "declaredOutputs": {REF: ["/out"]},
            },
        )

    def test_recovery_does_not_use_the_sbom_to_choose_between_graph_members(self):
        saved = self.capture(REF + "\n/other.drv", graph="/root.drv\n" + REF + "\n/other.drv")
        self.assertEqual(saved["recovered"], {})
        self.assertEqual(saved["ambiguous"], {"/out": [REF, "/other.drv"]})

    def test_recovery_rejects_absent_graph_sbom_or_output_evidence(self):
        for valid, graph, outputs in [
            (REF, "/root.drv\n/other.drv", "/out"),
            ("/other.drv", "/root.drv\n/other.drv", "/out"),
            (REF, "/root.drv\n" + REF, "/unrelated-output"),
        ]:
            with self.subTest(valid=valid, graph=graph, outputs=outputs):
                self.assertEqual(self.capture(valid, graph, outputs)["recovered"], {})

    def test_incomplete_target_derivation_graph_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "Incomplete target derivation graph"):
            self.capture(REF, graph=REF)

    def test_existing_bound_identity_survives_graph_based_recovery(self):
        paths = read(self.folder / "paths.json")
        paths["/out"]["deriver"] = REF
        write(self.folder / "paths.json", paths)
        self.observe()

        def finding():
            (row,) = triage.components(
                read(self.folder / "candidates.json"),
                read(self.folder / "evidence.json"),
                read(self.folder / "paths.json"),
                read(self.folder / "coverage.json"),
            )
            return row["findingId"]

        previous = finding()
        self.assertTrue(previous)
        paths["/out"].pop("deriver")
        write(self.folder / "paths.json", paths)
        self.capture(REF + "\n/other.drv")
        self.observe()
        self.assertEqual(finding(), previous)

    def test_ambiguous_derivers_remain_unresolved_in_either_csv_order(self):
        self.watch["selected"]["demo"] = {**PACKAGE, "outputs": ["/out"], "advisories": []}
        other = dict(self.component, component_id="/other.drv", drv_path="/other.drv")
        for components in ([other, self.component], [self.component, other]):
            self.csv(components)
            self.capture("/other.drv\n" + REF, graph="/root.drv\n/other.drv\n" + REF)
            counts, _ = self.observe()
            self.assertEqual(counts["missingWatchEvidence"], ["demo"])
            coverage = read(self.folder / "coverage.json")
            self.assertEqual(coverage["ambiguous"], {"/out": [REF, "/other.drv"]})
            self.assertEqual(coverage["recovered"], {})
            self.assertIn("/out", coverage["unresolved"])
            (row,) = triage.components(
                read(self.folder / "candidates.json"),
                read(self.folder / "evidence.json"),
                read(self.folder / "paths.json"),
                coverage,
            )
            self.assertIsNone(row["findingId"])

    def test_unresolved_watched_package_requests_review(self):
        self.grype["matches"] = []
        self.row["scanners"] = ["vulnix"]
        self.vulnix = [VULNIX]
        self.obs.update(scanner="vulnix", resolution="unresolved")
        self.csv([])
        self.component.update(component_id="", drv_path="", output_paths=[])
        self.watch["selected"]["alias"] = {**PACKAGE, "outputs": ["/out"], "advisories": []}
        self.save()
        self.assertTrue(report.summarize(self.run, self.run))
        coverage = read(self.folder / "coverage.json")
        self.assertEqual(coverage["resolution"]["vulnix"]["unresolved"], 1)
        self.assertEqual(self.observe()[0]["missingWatchEvidence"], ["alias"])

    def test_patch_filter_does_not_hide_kev(self):
        self.row["suppressed_by_patch_evidence"] = True
        self.component.update(suppressed_by_patch_evidence=True, patches=[CVE + ".patch"])
        self.csv([self.component])
        write(self.folder / "findings.sarif", {"runs": [{"results": []}]})
        counts, rows = self.observe()
        self.assertEqual(rows, [])
        self.assertEqual(counts["kev"], [CVE])
        self.assertEqual(counts["patchFiltered"], 1)

    def test_patch_in_unrelated_directory_cannot_hide_a_finding(self):
        self.row["suppressed_by_patch_evidence"] = True
        self.component.update(suppressed_by_patch_evidence=True, patches=[CVE + "/other.patch"])
        self.csv([self.component])
        write(self.folder / "findings.sarif", {"runs": [{"results": []}]})
        with self.assertRaisesRegex(ValueError, "Suppression lacks"):
            self.observe()

    def test_report_rejects_invalid_target_path(self):
        self.save()
        write(self.run / "inputs.json", {"hosts": ["../other"], "sources": [{"sha": "a" * 40}]})
        with self.assertRaisesRegex(ValueError, "Invalid host"):
            report.summarize(self.run, self.run)

    def test_inconsistent_sarif_or_database(self):
        self.db["built"] = "different"
        with self.assertRaises(ValueError):
            self.observe()
        self.db["built"] = "test"
        write(
            self.folder / "findings.sarif",
            {
                "runs": [
                    {
                        "results": [
                            {"ruleId": CVE, "properties": {"package": "other", "version": "1"}}
                        ]
                    }
                ]
            },
        )
        with self.assertRaises(ValueError):
            self.observe()

    def test_no_store_clock_or_subprocess_for_repeated_summary(self):
        self.save()
        a, b = self.run / "first", self.run / "second"
        with (
            patch("subprocess.run", side_effect=AssertionError),
            patch("snapshot.now", side_effect=AssertionError),
            patch("pathlib.Path.is_file", side_effect=AssertionError),
        ):
            report.summarize(self.run, a)
            report.summarize(self.run, b)
        for path in a.rglob("*"):
            if path.is_file():
                self.assertEqual(path.read_bytes(), (b / path.relative_to(a)).read_bytes())
        self.assertFalse((self.folder / "coverage.json").exists())


if __name__ == "__main__":
    unittest.main()
