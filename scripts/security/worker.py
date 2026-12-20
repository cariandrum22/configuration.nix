"""Offline worker for the pinned Nixpkgs packages. Run via scan.py in a new netns."""

import functools
import http.server
import json
import runpy
import subprocess
import sys
import threading
from pathlib import Path


def preload(data, tools, year):
    # vulnix refreshes on demand. Populate a new cache from six captured feeds,
    # using only loopback in the disposable network namespace.
    subprocess.run(["ip", "link", "set", "lo", "up"], check=True)
    runpy.run_path(tools["vulnix"] + "/bin/.vulnix-wrapped")
    from vulnix.nvd import NVD

    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=data / "nvd")
    with http.server.HTTPServer(("127.0.0.1", 0), handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        with NVD(mirror=f"http://127.0.0.1:{server.server_port}/") as db:
            db.available_archives = list(range(year - 5, year + 1))
            if list(db.relevant_archives()) != db.available_archives:
                raise ValueError("Expected empty vulnix cache")
            db.update()
            if not db._root["advisory"]:
                raise ValueError("Empty NVD index")
            print(
                json.dumps({"years": db.available_archives, "records": len(db._root["advisory"])})
            )

    runpy.run_path(tools["sbomnix"] + "/bin/.sbomnix-wrapped")
    from sbomnix.cpe import (
        _CPE_CSV_CACHE_TTL,
        _CPE_CSV_URL,
        LockedDfCache,
        df_from_csv_file,
    )

    frame = df_from_csv_file(str(data / "cpes.csv"), exit_on_error=False)
    if frame.empty or not {"vendor", "product"} <= set(frame.columns):
        raise ValueError("Incomplete CPE dictionary")
    LockedDfCache().set(_CPE_CSV_URL, frame, ttl=_CPE_CSV_CACHE_TTL)


def fields(row, names):
    return isinstance(row, dict) and all(
        isinstance(row.get(k), str) and row[k].strip() for k in names
    )


def check_result(name, status, result):
    if name == "vulnix":
        # Both findings and certain failures exit 2. Require consistent JSON.
        if (
            not isinstance(result, list)
            or status != (2 if result else 0)
            or any(
                not fields(row, ("name", "pname", "version", "derivation"))
                or not isinstance(row.get("affected_by"), list)
                or not row["affected_by"]
                or not all(isinstance(cve, str) and cve.strip() for cve in row["affected_by"])
                for row in result
            )
        ):
            raise ValueError("Invalid vulnix result")
    elif (
        name != "grype"
        or status
        or not isinstance(result, dict)
        or not isinstance(result.get("matches"), list)
        or any(
            not isinstance(match, dict)
            or not fields(match.get("vulnerability"), ("id",))
            or not fields(match.get("artifact"), ("id", "name", "version"))
            for match in result["matches"]
        )
    ):
        raise ValueError("Invalid Grype result")


def bind_grype(raw, sbom):
    """Make a parser input from raw JSON. Never rewrite the captured scan."""
    components = {}
    for c in sbom["components"]:
        ref = c["bom-ref"]
        if not ref or ref in components:
            raise ValueError("Ambiguous SBOM reference")
        components[ref] = (c["name"], c.get("version"))
    data = json.loads(raw)
    for match in data["matches"]:
        a = match["artifact"]
        ref = a["id"]
        if components.get(ref) != (a["name"], a["version"]):
            raise ValueError("Grype artifact does not identify the claimed SBOM component")
        for key in ("component_ref", "componentRef", "bomRef", "bom-ref"):
            if a.get(key) and a[key] != ref:
                raise ValueError("Conflicting Grype references")
        a["bom-ref"] = ref
    return json.dumps(data)


def scan(target, tools):
    # Use the same builder and parsers as vulnxscan 1.10.0. Keep each raw
    # result and validate it before combining. No OSV or Repology requests.
    runpy.run_path(tools["sbomnix"] + "/bin/.vulnxscan-wrapped")
    from sbomnix.builder import SbomBuilder
    from vulnxscan.vulnscan import VulnScan
    from vulnxscan.vulnxscan_cli import getargs

    sbom = SbomBuilder(target, False, include_meta=False, require_cpe_dictionary=True)
    sbom.to_cdx(Path("sbom.cdx.json"), printinfo=False)
    sbom.to_csv(Path("sbom.csv"))
    cdx = json.loads(Path("sbom.cdx.json").read_text())
    if not cdx.get("components"):
        raise ValueError("Empty SBOM")

    commands = {
        "vulnix": [target, "-C", "--json"],
        "grype": ["sbom:sbom.cdx.json", "--add-cpes-if-none", "--output", "json"],
    }
    results = {}
    for name, args in commands.items():
        command = [tools[name] + "/bin/" + name, *args]
        with open(name + ".stderr", "wb") as err, open(name + ".json", "wb") as out:
            rc = subprocess.run(
                command, stdout=out, stderr=err, timeout=900, check=False
            ).returncode
        Path(name + ".status").write_text(str(rc) + "\n")
        raw = Path(name + ".json").read_text()
        check_result(name, rc, json.loads(raw))
        results[name] = raw

    combined = VulnScan()
    combined._parse_vulnix(results["vulnix"])
    combined._parse_grype(bind_grype(results["grype"], cdx))
    args = getargs(
        [
            target,
            "--skip-osv",
            "--require-cpe-dictionary",
            "--format",
            "sarif",
            "--out",
            "findings.sarif",
            "--evidence-out",
            "evidence.json",
        ]
    )
    combined.report(args, Path("sbom.csv"))


if __name__ == "__main__":
    _, config, mode, argument = sys.argv
    packages = json.loads(Path(config).read_text())["packages"]
    if mode == "prepare":
        preload(
            Path(argument),
            packages,
            json.loads((Path(config).parent / "snapshot.json").read_bytes())["year"],
        )
    elif mode == "scan":
        scan(argument, packages)
    else:
        sys.exit("Unknown worker mode")
