"""Private, per-run vulnerability data. Never use the operator's scanner caches."""

import gzip
import hashlib
import json
import re
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path


def now():
    return datetime.now(timezone.utc)


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def read(path):
    return json.loads(path.read_bytes())


def write(path, obj):
    path.write_text(json.dumps(obj, indent=2, sort_keys=True) + "\n")


def feeds(year):
    urls = {
        "kev.json": "https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json",
        "cpes.csv": "https://raw.githubusercontent.com/tiiuae/cpedict/main/data/cpes.csv",
    }
    for y in range(year - 5, year + 1):
        filename = f"nvdcve-2.0-{y}.json.gz"
        urls["nvd/" + filename] = "https://nvd.nist.gov/feeds/json/cve/2.0/" + filename
    return urls


def file_hashes(data, year):
    names = [*feeds(year), "grype/6/vulnerability.db", "grype/6/import.json"]
    return {name: digest(data / name) for name in names}


def verify_kev(catalog):
    entries = catalog["vulnerabilities"]
    ids = {item["cveID"] for item in entries}
    if (
        not ids
        or len(ids) != len(entries)
        or len(ids) != catalog["count"]
        or not all(re.fullmatch(r"CVE-\d{4}-\d{4,}", item) for item in ids)
    ):
        raise ValueError("Invalid KEV catalog")
    return ids


def capture(data, grype, env, log):
    data.mkdir()
    (data / "nvd").mkdir()
    year = now().year
    for name, url in feeds(year).items():
        subprocess.run(
            [
                "curl",
                "-q",
                "--proto",
                "=https",
                "-fsSL",
                "--retry",
                "3",
                "--max-time",
                "180",
                "-o",
                data / name,
                url,
            ],
            check=True,
            stdout=log,
            stderr=log,
        )
    subprocess.run(
        [grype, "db", "update"], check=True, stdout=log, stderr=log, cwd=data, env=env, timeout=1200
    )
    return describe(data, year, grype, env, log)


def nvd_header(path, allow_empty):
    # Only read the prefix for large year archives. An explicitly empty new
    # year is different from a missing file or a truncated download.
    with gzip.open(path) as f:
        header = f.read(65536)
        head, marker, tail = header.partition(b'"vulnerabilities"')
        if (
            not marker
            or not tail.lstrip().startswith(b":")
            or not tail.lstrip()[1:].lstrip().startswith(b"[")
        ):
            raise ValueError("Missing NVD record array")
        info = json.loads(head.rstrip().rstrip(b",") + b"}")
        count = info["totalResults"]
        if info["format"] != "NVD_CVE" or type(count) is not int or count < 0:
            raise ValueError("Invalid NVD feed")
        if count == 0 and (
            not allow_empty or f.read(1) or json.loads(header)["vulnerabilities"] != []
        ):
            raise ValueError("Unexpected empty NVD feed")
        return info


def describe(data, year, grype, env, log):
    status = json.loads(
        subprocess.check_output(
            [grype, "db", "status", "-o", "json"], cwd=data, stderr=log, env=env
        )
    )
    if status["valid"] is not True or Path(status["path"]) != data / "grype/6/vulnerability.db":
        raise ValueError("Invalid Grype database or unexpected cache")
    catalog = json.loads((data / "kev.json").read_bytes())
    verify_kev(catalog)
    nvd = {}
    for name in feeds(year):
        if name.startswith("nvd/"):
            nvd[name] = nvd_header(data / name, name == f"nvd/nvdcve-2.0-{year}.json.gz")
    manifest = {
        "year": year,
        "captured": now().isoformat(),
        "urls": feeds(year),
        "hashes": file_hashes(data, year),
        "grype": status,
        "nvd": nvd,
        "kev": catalog["catalogVersion"],
        "kevReleased": catalog["dateReleased"],
    }
    write(data / "snapshot.json", manifest)
    return manifest


def fresh(manifest, at, *, started=None):
    # Allow one delayed Grype publication without extending reuse of the other feeds.
    for timestamp, hours in ((manifest["captured"], 24), (manifest["grype"]["built"], 48)):
        age = at - datetime.fromisoformat(timestamp)
        if age < timedelta(0) or age > timedelta(hours=hours):
            return False
    return manifest["year"] == (started or at).year


def verify(data, manifest):
    if not 2002 <= manifest["year"] <= 9999:
        raise ValueError("Invalid NVD feed year")
    if (
        json.loads((data / "snapshot.json").read_bytes()) != manifest
        or manifest["urls"] != feeds(manifest["year"])
        or file_hashes(data, manifest["year"]) != manifest["hashes"]
    ):
        raise ValueError("Snapshot changed")
