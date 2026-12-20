"""Summarize saved evidence without reading a live store, network or clock."""

import csv
import hashlib
import json
import re
from collections import Counter, defaultdict
from pathlib import PurePath

from snapshot import read, write
from worker import bind_grype, check_result


def watchlist(selected, closure):
    result = {}
    for name, pkg in selected.items():
        present = sorted(set(pkg["outputs"] or []).intersection(closure))
        state = "unresolved" if not pkg["outputs"] else "present" if present else "not_in_closure"
        result[name] = {**pkg, "state": state, "present": present}
    return result


def finding_id(cve, package, version):
    # Identifier of a vulnxscan v1 aggregate, shared across scanner observations.
    payload = json.dumps([cve, package, version], ensure_ascii=False, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(payload.encode()).hexdigest()


def reconcile(folder):
    """Raw matches are a multiset. A finding can link to many component rows."""
    e = read(folder / "evidence.json")
    if e["schema_version"] != 1:
        raise ValueError("Unknown evidence schema")
    grype = read(folder / "grype.json")
    vulnix = read(folder / "vulnix.json")
    for name, result in (("grype", grype), ("vulnix", vulnix)):
        check_result(name, int((folder / (name + ".status")).read_text()), result)
    bind_grype(json.dumps(grype), read(folder / "sbom.cdx.json"))
    raw = Counter(
        ("grype", m["vulnerability"]["id"], a["name"], a["version"], a["id"])
        for m in grype["matches"]
        for a in [m["artifact"]]
    )
    raw.update(
        ("vulnix", cve, v["pname"], v["version"], v["derivation"])
        for v in vulnix
        for cve in v["affected_by"]
    )
    actual = Counter(
        (o["scanner"], o["vuln_id"], o["package"], o["version"], o["component_ref"])
        for o in e["observations"]
    )
    if raw != actual or len({o["observation_id"] for o in e["observations"]}) != len(
        e["observations"]
    ):
        raise ValueError("Raw and combined observations disagree")

    by_name = defaultdict(set)
    index = {}
    with (folder / "sbom.csv").open(newline="") as source:
        for item in csv.DictReader(source):
            ref = item["store_path"]
            if not ref or ref in index:
                raise ValueError("Ambiguous CSV component")
            index[ref] = item
            by_name[item["pname"], item["version"]].add(ref)

    scanners = defaultdict(set)
    advisory = {}
    expected = defaultdict(set)
    for o in e["observations"]:
        key = finding_id(o["vuln_id"], o["package"], o["version"])
        if o["finding_id"] != key:
            raise ValueError("Observation linked to wrong finding")
        scanners[key].add(o["scanner"])
        advisory[key] = o["vuln_id"]
        ref = o["component_ref"]
        if ref in index:
            resolution, refs = "exact", {ref}
        else:
            refs = by_name[o["package"], o["version"]]
            resolution = "expanded" if refs else "unresolved"
        if o["resolution"] != resolution or (o["scanner"] == "grype" and resolution != "exact"):
            raise ValueError("Unexpected component resolution")
        expected[key].update(refs or {""})

    components = defaultdict(list)
    for c in e["components"]:
        key, ref = c["finding_id"], c["component_id"]
        if ref not in expected.get(key, ()):
            raise ValueError("Duplicate or unexpected component")
        expected[key].remove(ref)
        if ref:
            source = index[ref]
            if (
                c["drv_path"] != ref
                or c["pname"] != source["pname"]
                or c["version"] != source["version"]
                or sorted(c["output_paths"]) != sorted(json.loads(source["output_paths_json"]))
                or sorted(c["patches"]) != sorted(json.loads(source["patch_paths_json"]))
            ):
                raise ValueError("Component does not match the SBOM")
        elif c["output_paths"] or c["patches"] or c["suppressed_by_patch_evidence"]:
            raise ValueError("Unexpected evidence for unresolved component")
        if c["suppressed_by_patch_evidence"]:
            token = re.compile(
                rf"(?<![A-Za-z0-9]){re.escape(advisory[key])}(?![A-Za-z0-9])", re.IGNORECASE
            )
            if not any(token.search(PurePath(path).name) for path in c["patches"]):
                raise ValueError("Suppression lacks matching patch filename")
        components[key].append(c)

    for f in e["findings"]:
        key = finding_id(f["vuln_id"], f["package"], f["version"])
        if (
            f["finding_id"] != key
            or set(f["scanners"]) != scanners.pop(key, None)
            or not components[key]
            or f["suppressed_by_patch_evidence"]
            is not all(c["suppressed_by_patch_evidence"] for c in components[key])
        ):
            raise ValueError("Inconsistent or duplicate finding")
    if scanners or any(expected.values()):
        raise ValueError("Missing findings or components")
    return e, components, grype["descriptor"]["db"]["status"]


def observations(folder, dest, kev, snapshot):
    inv, paths = read(folder / "inventory.json"), read(folder / "paths.json")
    advisories = read(folder / "advisories.json")
    e, components, grype_db = reconcile(folder)
    if grype_db["valid"] is not True or any(
        grype_db[k] != snapshot["grype"][k] for k in ("built", "from", "schemaVersion")
    ):
        raise ValueError("Wrong Grype database")
    derivs = read(folder / "derivers.json")
    gaps = set(derivs["unknownDeriver"] + derivs["missingDrv"]) - derivs["recovered"].keys()
    watched = watchlist(advisories["selected"], paths)
    root = inv["output"]
    rows = []
    for item in e["findings"]:
        key = item["finding_id"]
        outputs = sorted({p for c in components[key] for p in c["output_paths"] if p in paths})
        cve = item["vuln_id"]
        rows.append(
            {
                "id": cve,
                "package": item["package"],
                "version": item["version"],
                "kev": cve in kev,
                "sources": sorted(item["scanners"]),
                "score": item["severity"],
                "outputs": outputs,
                "patch": item["patch_state"],
                "finding": key,
                "patchFiltered": item["suppressed_by_patch_evidence"],
            }
        )

    active = [r for r in rows if not r["patchFiltered"]]
    sarif = read(folder / "findings.sarif")["runs"]
    if len(sarif) != 1 or Counter((r["id"], r["package"], r["version"]) for r in active) != Counter(
        (r["ruleId"], r["properties"]["package"], r["properties"]["version"])
        for r in sarif[0]["results"]
    ):
        raise ValueError("Inconsistent combined findings")

    resolution = {
        engine: Counter(o["resolution"] for o in e["observations"] if o["scanner"] == engine)
        for engine in ("vulnix", "grype")
    }
    unresolved = [o for o in e["observations"] if o["resolution"] == "unresolved"]
    missing_watch = []
    for key, pkg in watched.items():
        if (
            pkg["state"] == "unresolved"
            or pkg["advisories"] is None
            or not pkg["name"]
            or gaps.intersection(pkg["present"])
            or any(o["package"] in {key, pkg["name"]} for o in unresolved)
        ):
            missing_watch.append(key)
    write(dest / "candidates.json", rows)
    write(
        dest / "coverage.json",
        {
            **derivs,
            "watchlist": watched,
            "unresolved": sorted(gaps),
            "resolution": resolution,
            "unresolvedObservations": unresolved,
        },
    )
    kernel = sum(r["package"] == "linux" for r in active)
    summary = {
        "output": root,
        "narHash": paths[root]["narHash"],
        "paths": len(paths),
        "unresolvedPaths": len(gaps),
        "unmappedFindings": sum(not r["outputs"] for r in active),
        "resolution": resolution,
        "kernel": kernel,
        "other": len(active) - kernel,
        "total": len(active),
        "patchFiltered": len(rows) - len(active),
        "kev": sorted({r["id"] for r in rows if r["kev"]}),
        "priorityReview": [r for r in rows if r["kev"]],
        "advisories": {k: v for k, v in watched.items() if v["advisories"]},
        "beforeOverrides": {
            k: v for k, v in advisories["beforeOverrides"].items() if v["advisories"]
        },
        "missingWatchEvidence": sorted(missing_watch),
    }
    return summary, active


def compare(base, candidate):
    """Group by advisory and package. Keep each version and output in the evidence."""

    def index(rows):
        result = defaultdict(list)
        for row in rows:
            result[(row["id"], row["package"])].append(row)
        return result

    left, right = index(base), index(candidate)
    changes = {"new": [], "persistent": [], "noLongerDetected": []}
    for key in sorted(left.keys() | right.keys()):
        kind = (
            "new" if key not in left else "noLongerDetected" if key not in right else "persistent"
        )
        changes[kind].append(
            {"id": key[0], "package": key[1], "before": left[key], "after": right[key]}
        )
    return changes


def summarize(run, dest):
    """Write derived reports, optionally to a new directory for offline checks."""
    inputs, data = read(run / "inputs.json"), read(run / "snapshot.json")
    kev = set(read(run / "kev-ids.json"))
    totals = {}
    summary, results = {}, {}
    lines = [
        "# Private NixOS scan",
        "",
        "Review candidates only. Deployment and exploitability are unknown.",
        "KEV includes patch-filtered candidates. Coverage gaps require manual review.",
        "",
        f"Grype {data['grype']['built']} · KEV {data['kev']} · collected {data['captured']}",
        "",
        "| Commit | Host | Kernel | Other | Total | KEV IDs | Patch filtered | Unresolved paths | Unmapped rows |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for source in inputs["sources"]:
        sha = source["sha"]
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha):
            raise ValueError("Invalid revision identifier")
        summary[sha] = {}
        for host in inputs["hosts"]:
            if not re.fullmatch(r"[a-zA-Z0-9_-]+", host):
                raise ValueError("Invalid host identifier")
            target = dest / sha / host
            target.mkdir(mode=0o700, parents=True, exist_ok=True)
            counts, rows = observations(run / sha / host, target, kev, data)
            summary[sha][host] = counts
            results[sha, host] = rows
            lines.append(
                f"| {sha[:12]} | {host} | {counts['kernel']} | {counts['other']} | "
                f"{counts['total']} | {len(counts['kev'])} | {counts['patchFiltered']} | "
                f"{counts['unresolvedPaths']} | {counts['unmappedFindings']} |"
            )

    base = inputs["sources"][0]["sha"]
    for target in inputs["sources"][1:]:
        sha = target["sha"]
        totals[sha] = {}
        lines.extend(
            [
                "",
                f"## {base[:12]} to {sha[:12]}",
                "",
                "Counts group by advisory and package. Disappearance requires verification.",
                "",
            ]
        )
        for host in inputs["hosts"]:
            delta = compare(results[base, host], results[sha, host])
            before, after = (
                summary[rev][host]["resolution"]["vulnix"]["unresolved"] for rev in (base, sha)
            )
            counts = {k: len(v) for k, v in delta.items()}
            counts["unresolvedVulnixDelta"] = after - before
            totals[sha][host] = counts
            write(
                dest / sha / host / "changes.json",
                {**delta, "unresolvedVulnixDelta": after - before},
            )
            lines.append(
                f"- {host} · new {len(delta['new'])}, persistent {len(delta['persistent'])}, "
                f"no longer detected {len(delta['noLongerDetected'])}, unresolved vulnix {after - before:+d}"
            )
    lines.extend(["", "## Review queue", ""])
    for sha, hosts in summary.items():
        for host, item in hosts.items():
            for label, values in [
                ("KEV", item["kev"]),
                ("selected attribute advisory", item["advisories"]),
                ("stable attribute advisory", item["beforeOverrides"]),
                ("missing watch evidence", item["missingWatchEvidence"]),
            ]:
                if values:
                    lines.append(f"- {sha[:12]} {host} · {label} · {', '.join(values)}")
    lines.extend(
        [
            "",
            "See per-host candidates.json, coverage.json and changes.json for exact outputs.",
            "Check upstream fixes, Nix patches and the actual running generation before closure.",
        ]
    )
    write(dest / "summary.json", {"observed": summary, "changes": totals})
    (dest / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return any(row["missingWatchEvidence"] for hosts in summary.values() for row in hosts.values())
