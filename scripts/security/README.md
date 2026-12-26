# Private NixOS vulnerability review

Run this optional check on a trusted x86_64 Linux builder. It builds the runtime closures of
committed NixOS configurations without activating them. Keep reports private. They contain
inventories, store paths, diagnostics and advisory IDs. CI runs only the synthetic tests. Live
scans, notifications and deployment remain manual.

## Compare reviewed revisions

Use Python 3.11 or later, Nix with flakes, Git, curl, iproute2 and util-linux. The worker requires
unprivileged user and network namespaces. Allow space for the selected NixOS outputs and several GiB
per database snapshot.

Run the verifier from a separately reviewed checkout. Pass the repository containing the target
revisions via `--repo`. It defaults to the verifier checkout. Resolve and review local commits
before running. Nix evaluates and builds their code. Use a trusted builder without secrets or
publishing credentials. The worker network namespace covers scanning only. It provides no filesystem
isolation.

```sh
python3 -B scripts/security/scan.py --base origin/main

python3 -B scripts/security/scan.py --repo /path/to/target --base origin/main \
  --candidate origin/chore/update-flake-lock --host chetter
```

For each daily lock update PR, fetch both branches in the target checkout, verify the PR head and
review the lock diff. Pass the reviewed `origin/chore/update-flake-lock` to `--candidate` as above.
A newer pin can mark a previously selected version insecure even if the base pin has no advisory.
Inspect both revisions' `advisories.json` files, including the stable attributes before overrides.
The scanner only evaluates the supplied revisions. It does not query the latest channel.

Repeat `--host` or `--candidate` for additional targets. Each candidate must contain the base
commit. Use a reviewed merge result for a diverged branch. The scanner checks local refs again at
the end. It does not fetch remote refs or edit lock files. During collection, temporary GC roots
retain the tool outputs, each toplevel derivation and system output. After a hard interruption
inspect leftover links in the incomplete run before cleanup.

## Read the result

Each invocation prints a private directory under `~/.local/state/nixos-security`. Set `--state-dir`
to change the parent outside both repositories. Start with `status.json`.

| Exit | Meaning                                                    |
| ---- | ---------------------------------------------------------- |
| 0    | Collection and reporting completed. Review the findings.   |
| 2    | Invalid arguments or incomplete run. Inspect private logs. |
| 3    | Results available with a gap affecting the watchlist.      |

When Nix evaluation fails, `status.json` stays `incomplete` and includes the failing `sha`, `host`,
and `packages`. The `reason` is `insecure_package` for a recognized refusal or `evaluation_failed`
otherwise. See the private log for the full diagnostic.

A stopped process can leave an incomplete run. Finding counts and KEV matches are independent of
exit status. No result grants approval. Use `report.md` and `summary.json` for counts.

- `inputs.json` records the verifier commit, dirty flag and script hashes separately from each
  target SHA, tree and lock. `tools.json` and `snapshot.json` identify the scanner and database
  inputs. Keep trusted verifier versions and integrity records under separate control. Local
  checksums alone cannot establish who approved the code or protect against a writer replacing both
  files.
- `advisories.json` records `meta.knownVulnerabilities` for selected attributes and their stable
  counterparts before the toplevel is instantiated. The list is partial. If evaluation fails, check
  `evaluation.json` and `run.log`. Package extraction from Nix refusal messages is best effort. The
  scanner leaves the insecure-package policy in place.
- `paths.json`, `inventory.json`, `derivers.json` and `coverage.json` cover output membership, NAR
  hashes, missing derivations and verified alternatives. All outputs of watched packages are
  considered. An attribute alone cannot establish that a package was selected or deployed. For a
  missing derivation, recovery requires one valid store derivation that also appears in the SBOM for
  that output. Multiple valid derivations are recorded under `ambiguous` and stay unresolved
  regardless of SBOM row order. A watched output with this gap requires review.
- `sbom.cdx.json`, `sbom.csv`, `grype.json`, `vulnix.json`, return codes and stderr are raw inputs.
  For the derived `evidence.json` and `findings.sarif`, a copy of each Grype artifact receives its
  SBOM reference only after checking unique ID, name and version. Reconciliation verifies raw
  multiplicities, component links and aggregate findings.
- `coverage.json` distinguishes direct references (`exact`), name and version matches (`expanded`)
  and missing attribution (`unresolved`). Unresolved matches for watched names require review.
  `changes.json` records the change in unresolved vulnix observations and groups findings by
  advisory ID and package, retaining versions and output paths on both sides.
- `candidates.json` includes patch-filtered findings. Verify patch content, exposure and upstream
  fixes separately. Review KEV matches including filtered records. A disappearing match can also
  reflect removal, renaming or a change of detection criteria.

## Reproducibility

The scanner captures the Grype DB, six annual NVD feeds, CPE dictionary and CISA KEV. Workers use
isolated copies of a prepared cache with external networking disabled. The NVD loader uses loopback.
The archive range is fixed at the snapshot year in UTC. Missing annual feeds stop collection, while
a published empty current-year array is allowed. A run that crosses New Year keeps its original
range. For another scan, pass `--snapshot /path/to/first-run/data`. The snapshot must be at most 24
hours old. The Grype DB can be up to 48 hours old to allow for a delayed publication. Both limits
apply at the start and end of the scan. Check upstream publication times separately.

To check an old report, use the matching verifier on trusted private evidence. Verify the retained
checksums against a separately held copy first. This example recomputes the summaries and per-host
reports from recorded files. It needs neither a live Nix store nor a fresh DB and performs no new
scan. Use a fresh destination and compare the generated files to the originals.

```sh
umask 077
python3 -B - /path/to/private/run "$(mktemp -d)" <<'PY'
import sys
from pathlib import Path
sys.path.insert(0, "scripts/security")
from report import summarize

source, dest = map(Path, sys.argv[1:])
summarize(source, dest)
for file in dest.rglob("*"):
    if file.is_file() and file.read_bytes() != (source / file.relative_to(dest)).read_bytes():
        raise SystemExit(f"Mismatch in {file.name}")
print(dest)
PY
```

## Tests and pin updates

Run offline tests with `python3 -B -m unittest discover -s scripts/security` or use the CI check
`nix build --no-link .#checks.x86_64-linux.security-offline-tests`. For a private integration test,
supply a fresh snapshot. The test builds GNU hello, runs the pinned workers and verifies their
output in a temporary directory.

```sh
python3 -B scripts/security/smoke.py --snapshot /path/to/first-run/data
```

When updating `tools.nix`, pin a reviewed nixpkgs revision and its NAR hash together. Check the
Python wrappers, private parser APIs, cache layout and evidence schema. Run both tests, then compare
a fixed system before and after the tool change using the same database where compatible.
Investigate changes to coverage, attribution and patch filtering. Keep verifier changes separate
from the inputs being evaluated.

## Scope and removal

Boot state, live processes, guest and container contents, Windows and user profiles are outside
scope. Coverage is incomplete. KEV matching uses exact CVE IDs. Embedded dependencies, aliases and
vendor notices may need separate investigation. No per-package advisory requests are made. Stop
invoking the scanner and remove private runs and snapshots when retention allows.
