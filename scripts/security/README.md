# Private NixOS vulnerability review

Use the [review generation workflow](REVIEW_WORKFLOW.md) to freeze a trial projection of pending
baselines and explicitly import verified evidence into a new reviewer-controlled generation.

Run this optional check on a trusted x86_64 Linux builder. It builds the runtime closures of
committed NixOS configurations without activating them. Keep reports private. They contain
inventories, store paths, diagnostics and advisory IDs. CI runs only the synthetic tests. Live scans
remain manual unless the optional collection module is explicitly enabled. Notifications and
deployment remain manual.

## Compare reviewed revisions

Use Python 3.11 or later, Nix with flakes, Git, curl, iproute2 and util-linux. The worker requires
unprivileged user and network namespaces. Allow space for the selected NixOS outputs and several GiB
per database snapshot.

Run the verifier from a separately reviewed checkout. Pass the repository containing the target
revisions via `--repo`. It defaults to the verifier checkout. Resolve and review local commits
before running. Nix evaluates and builds their code. Use a trusted builder without secrets or
publishing credentials, or qualify the dedicated service described below. A manual administrator
scan is functional evidence and does not qualify service isolation. The worker network namespace
covers scanning only. It provides no filesystem isolation.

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
  missing derivation, recovery requires exactly one valid store derivation in the target toplevel's
  derivation graph. It must also appear in the SBOM for that output and declare that output itself.
  Store candidates outside this graph cannot establish attribution. `derivers.json` preserves the
  graph and the store, SBOM and output checks used for recovery. Multiple valid graph members are
  recorded under `ambiguous` and stay unresolved regardless of SBOM row order. A watched output with
  this gap requires review.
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

After updating the verifier, collect a new run. Keep the initial run, its status digest and ledger
entries unchanged. A later scan of the same target commit is a separate observation. Compare
component finding IDs on the same outputs and patches before reusing existing assessments. A newly
attributed component can acquire an ID where none existed previously; attribution alone does not
prove a new vulnerability or resolve a previous occurrence. The scanner does not edit the ledger.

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

## Review repository findings offline

Use `triage.py` to compare an ordered history of saved scan reports for one host with records
supplied by a reviewer. It reads local Git objects and private files. It never runs a scanner or
updates the ledger. The report has no effect on CI, notifications, deployment or approval. Live
machines have a separate history that this tool cannot observe.

### Prepare a private ledger

Use Python 3.11 or later and Git. Run the tool from a separately reviewed checkout. Fetch
`origin/main` in the target repository and verify its history before use. The tool only accepts the
first source of each run, and only if the commit is on the first-parent chain of that local ref. A
merged branch tip can still be a second parent. Use a scan of the merge commit in that case.

Keep the ledger, run directories and output outside Git. Retain the original ledger and each
revision of it under separate access control. A local file cannot prove who approved a record or
prevent the same writer from rewriting history. Keep the reviewer records, trusted script versions
and expected digests beyond the proposal writer's control.

For each accepted baseline, save the SHA-256 of the completed run's `status.json` independently.
Verify that value before adding it to the ledger. It pins the checksum manifest, which pins the
files read for this projection. The tool checks those files, the Git tree and the lock digest.
Retain the full run for a separate audit of raw scanner results. Generating a fresh digest from
untrusted files cannot establish their authenticity.

Start with a ledger like this one. Replace the example host, absolute path and digest. Use one
ledger per host. Add runs in chronological order. A later scan of the same commit is valid.
Overlapping runs, duplicate runs, incomplete scans and backward revision changes are rejected.

```json
{
  "version": 1,
  "host": "example",
  "runs": [{ "path": "/private/run-one", "statusSha256": "<64 hex digits>" }],
  "assessments": [],
  "deferrals": [],
  "resolutions": []
}
```

Choose a report time with an explicit offset at or after the last included event. For an older
report use the corresponding ledger revision. The destination must be a new directory with an
existing parent owned by the current user and inaccessible to group and others (mode 0700). The
following commands assume the ledger is already in place.

```sh
state="$HOME/.local/state/nixos-security"
python3 -B scripts/security/triage.py --repo /path/to/checkout \
  --ledger "$state/ledger.json" --at 2026-01-05T00:00:00Z --out "$state/review-one"
```

Exit 0 means a report was written. Exit 2 means the projection failed. Inspect `report.json` in the
new directory. Match `history` against the expected baselines before relying on the result. The tool
cannot detect a missing run outside the supplied ledger. A `review_required` scan retains its
coverage warning for the whole run, including gaps on another host. Neither a successful projection
nor a lower count resolves that warning. Older scans may lack the list of ambiguous derivations.
Recheck recovered derivations in those scans before using their findings for review.

Run and record numbers in diagnostics start at one. If a write fails, correct the error before
retrying. A hard interruption can leave a temporary directory or an empty destination. Inspect it
and choose a new destination if the original name is taken.

### Read the report

- `dirtyVerifierRuns` lists runs collected with uncommitted verifier changes. These runs remain
  available for comparison and trigger a warning. Verify the actual code independently before using
  the results. A clean checkout alone cannot establish approval.
- Each entry in `history` includes `changes`. The first baseline counts all bound findings as
  `opened`. Later baselines count only new occurrences, including returns after verified closure.
  `noLongerDetected` counts exact findings absent since the preceding baseline. A coverage gap or
  rebuild can cause this change without a verified fix. `unbound` counts ambiguous rows for that
  run.
- `counts` counts occurrences and unbound component rows. A single scanner finding may span several
  derivations. `observedAssessments` and `observedDeferrals` describe currently observed
  occurrences. Patch-filtered rows and KEV flags stay visible in `observation.candidate`.
- `observation.findingId` binds the advisory, package, version, sorted patch paths, derivation and
  in-closure outputs with their NAR hashes. It survives unrelated system updates and rescoring. The
  scanner's aggregate `candidate.finding` alone is insufficient for review.
- `referenceOnly` points to other reviewed findings sharing the advisory, name, version and patch
  paths. Compare the old and new builds before recording another assessment. These references never
  carry a decision. A patch path alone cannot prove the effect of a patch.
- `unbound` contains the latest ambiguous or unattributed rows. Only a direct component reference
  with a matching package identity and verified derivation for every selected output receives a
  finding ID. Investigate missing or contradictory metadata separately.
- An `occurrenceId` binds the host, exact finding and first observation in the supplied history.
  `first` and `last` identify the corresponding run digests. A missing match leaves the occurrence
  open as `not_detected` and retains its last observation. Only explicit verification can close it.
  A return after closure starts a new occurrence.

### Record a review

Copy identifiers from the report into a new revision of the private ledger. Example array entries
below illustrate three distinct actions. Use real evidence references and the actual review time.
Include one record per key in each array. A second conflicting record, unknown identifier, extra
field or invalid interval stops the projection.

```json
{
  "assessments": [
    {
      "findingId": "<observation.findingId>",
      "status": "affected",
      "at": "2026-01-02T10:00:00Z",
      "expires": "2026-02-02T10:00:00Z",
      "reviewer": "example-reviewer",
      "reason": "Reviewed the build and its patch set",
      "evidence": "private/build-review"
    }
  ],
  "deferrals": [
    {
      "occurrenceId": "<occurrenceId>",
      "due": "2026-01-03T10:00:00Z",
      "at": "2026-01-02T11:00:00Z",
      "expires": "2026-01-05T10:00:00Z",
      "reviewer": "example-reviewer",
      "reason": "Wait for a scheduled maintenance window",
      "evidence": "private/decision"
    }
  ],
  "resolutions": [
    {
      "occurrenceId": "<occurrenceId>",
      "statusSha256": "<digest of a later complete baseline>",
      "at": "2026-01-04T10:00:00Z",
      "reviewer": "example-reviewer",
      "reason": "Verified removal of the old outputs in the new configuration",
      "evidence": "private/removal-review"
    }
  ]
}
```

An assessment records a technical conclusion about an exact build. Use `affected`, `not_affected`,
`under_investigation` or `fixed`. The same assessment can be referenced by another host ledger with
the same finding. Include only assessments for exact findings in that host's history. An unrelated
assessment causes the projection to fail. Keep exposure and operational decisions host-specific.

A deferral records a human decision for one occurrence. It preserves the original `due` time. Both
kinds of record are current for `at <= report time < expires`. Expiry requires no new scan. A
deferral ends on closure and never transfers to a recurrence. Neither type of record changes
observations or authorizes execution.

The original deadline is independent of the review interval. A reviewer can record a decision after
that deadline. `originalDueReached` is true at or after the original deadline, even during an active
deferral. For closed occurrences this comparison uses the recorded resolution time.

A resolution needs a later `observed` baseline in the ledger with the finding absent and all its old
outputs gone from the closure. Record the verification after that scan finishes and before the next
one starts. A `fixed` assessment, candidate, evidence gap or disappearance alone cannot close an
occurrence. Closure applies only to repository history. Verify each running system separately.

When reviewing several scans together, use the latest completed baseline before the review. Verify
that it still meets the resolution conditions. Keep the actual review time. If the old outputs
returned or coverage is incomplete, leave the occurrence open.

Stop using the command to roll back this workflow. Retain private evidence and review history
according to your retention requirements.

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

## Scheduled private collection

The common `modules.services.securityCollection` module defaults to disabled. The checked-in chetter
configuration enables the service with `lo` and its public `ens5` uplink, with its timer explicitly
disabled. Other hosts keep the module disabled. Applying this configuration is a separate operation;
an enabled setting is not evidence of live qualification. Enable scheduling only after manual
collection, resource measurements and restart tests succeed. Follow the
[manual qualification checklist](COLLECTION_QUALIFICATION.md) before host application.

**Enabling the service also restricts the shared Nix daemon and its builders.** Both the collector
and `nix-daemon.service` deny private, link-local and unique-local IP ranges and allow only
explicitly listed uplinks plus loopback. Their private mount namespaces expose a `resolv.conf` with
public DNS resolvers for direct DNS lookups, including sandboxed fixed-output builds. Processes that
can access the host's nscd socket may still resolve through the host's DNS configuration; the
resolver mount does not isolate that path. Qualify both resolution paths on the actual host. This
can break private fixed-output fetches in other Nix builds. Host VPN services and host DNS are
unchanged. Do not remove the daemon restrictions to make collection pass. Use a separately qualified
builder if this shared policy is unsuitable.

The dedicated `nixos-security` user has no supplementary groups. The module preserves
`allowed-users`, including its default `*`. If an operator restricts that list, explicitly include
`nixos-security` or `@nixos-security`; otherwise enabling the module fails evaluation. The user must
never appear in `trusted-users`, directly, through its group or through a wildcard. The daemon must
use sandboxing without extra host paths or an upload hook. Memory and scheduling restrictions on the
collector do not bound daemon builders. Client calls request one build job and two cores; measure
actual host CPU, memory, disk and elapsed time before scheduling.

A fixed privileged preflight reads the effective cgroup filters for the collector and daemon. It
fails before collection when required filters, policies or user restrictions are absent. Its Python
interpreter runs in isolated mode and its subprocesses discard user configuration. The preflight has
root privileges to inspect eBPF; it does not fetch feeds or write collector state. Filter presence
is necessary, and packet-level tests are still required. Loopback remains allowed for the offline
NVD mirror; this service is not a complete isolation boundary for arbitrary hostile code.

Run the synthetic VM qualification locally. Ordinary CI evaluates this check but does not boot the
VM. Evaluation checks preserve default and explicit daemon access policies and reject a restricted
policy that excludes the collector. The VM also checks ordinary untrusted user access. It tests file
access denial, private-address and VPN-interface denial for the unprivileged process and an actual
daemon fixed-output build, and `unshare -Urn` with its loopback mirror. It uses only synthetic peers
and files and does not activate any host configuration. The VM replaces the service's collection
command with a probe. It does not qualify the real launch wrapper, feed access or scanner execution
under the service; those require the host checks below.

```sh
nix build --no-link --print-build-logs .#checks.x86_64-linux.security-collector-isolation
```

After reviewing those results, choose the actual public uplink interface from the host inventory.
The following is an example, not a checked-in host setting. Adding it requires a host change and
restarts the shared daemon with the new restrictions.

```nix
modules.services.securityCollection = {
  enable = true;
  allowedInterfaces = [ "lo" "eth0" ];
  timer.enable = false;
};
```

Verify denial of real host secret paths, agents, IMDS and VPN routes, public fetching and a complete
three-host scan under the service. Confirm that ordinary VPN traffic outside these units still
works. VM success does not qualify a particular host's kernel, network or daemon configuration.
Revert the module setting if qualification fails; preserve completed and incomplete evidence. No
host application, reboot or timer activation is performed by the scanner.

```sh
sudo systemctl start nixos-security-scan.service
sudo -u nixos-security nixos-security-status
```

The status is private. It always labels the scope `repository` and the runtime generation
`unobserved`, displays the last completed time and target commit, and marks it stale at 36 hours. A
failed attempt does not erase the previous completion. Inspect `systemctl status` and the journal
for preflight failures, which occur before the collector can record an attempt. The status command
also reports the current unit result, with its own observation time, so a failed preflight remains
visible even when the last collection is fresh. Registered reviewer history is separate from this
collection journal and is never updated by the service.

The collector checks that public GitHub metadata reports protected main and successful checks from
the expected GitHub Actions App. This is not an authenticated audit of bypass actors; maintain the
main Ruleset separately. It freezes the SHA before evaluation, requires fetch agreement and
first-parent forward progress from the last completion, and refuses pending CI. It uses no GitHub,
AWS or publishing credentials. Remote data are inputs, not approval instructions.

`verifier-source.json` pins a reviewed source revision and archive NAR hash independently of the
target. `verifier.nix` packages its security tools without `.git`, including the review/export CLI,
and creates `verifier.json` with the source identity and every packaged file's SHA-256. The module's
`verifierRevision` default comes from the selected package, so the revision is defined once.

The collector passes `--verifier-manifest` to the scanner. Both validate the explicitly selected
read-only Nix store package, exact file set and file hashes; the collector also compares the
complete recorded verifier identity after scanning. Writable files, links, mismatched revisions and
invalid manifests stop collection. An invalid manifest never falls back to Git. Manually reviewed
Git checkouts remain supported when no manifest is requested.

The package layout is restricted to `verifier.json` and `scripts/security/`, with no additional
entries at the root or under `scripts/`. Every entry under `scripts/security/` must be a regular,
hashed file. Parser recursion errors use the same private diagnostic as other invalid manifests.

The manifest records the Nix expression's pinned source assertion. It is not a signature or an
independent approval mechanism: select the reviewed package under separate control. A different
package can make different assertions. `inputs.json` retains the package path, archive hash,
manifest digest, source revision and script hashes. The operational journal also records collector
code, its separate provenance validator, policy and configuration provenance; it is not a trusted
reviewer ledger. Invalid manifest validation has the stable diagnostic `invalid_verifier_manifest`;
diagnostics do not include package contents or parser details.

To update the pin, first commit the scanner/provenance implementation that the package needs, then
record that full revision and the archive NAR hash in `verifier-source.json`. Keep that source
commit reachable in the reviewed PR history. This avoids a self-referential pin in the final commit.
Run the offline check, which builds the actual package and compares the current collector with the
packaged scanner in separate interpreters. It also verifies the required scanner options and review
export/preview/accept subcommands, and each host's revision against its own selected package.
Packages without revision metadata can use an explicit revision. CI does not check the Git HEAD of
such an override; the collector checks its revision and clean checkout before fetching the target or
scanning. Requalify live collection separately before enabling a service or timer. Archive contents,
rather than Git database serialization, determine the source hash.

Runs and logs live under `/var/lib/nixos-security`, mode 0700. Every successful invocation creates a
new observation; exits 0 and 3 retain their distinct coverage states. The collector never registers
runs, writes assessments, deferrals or resolutions, sends notifications or activates a system. Copy
and verify selected evidence into reviewer-controlled storage before formal registration. The
collector cannot access `/var/lib/nixos-security-review` or operator homes.

Automatic retention removes only `data/` from older completed, unpinned runs. It retains the newest
two unpinned DB generations, every `.retain-db` marked run, all incomplete runs and all evidence
JSON. Do not place database pins under the collector's adversarial control when full replay is
required; copy pinned snapshots into reviewer-controlled storage. After pruning, report regeneration
remains possible, while a full rescan requires a retained DB snapshot. Cleanup warnings are kept in
the journal. Low free space stops collection rather than deleting additional evidence or system
rollback generations.

When manually qualified, set `timer.enable = true`. The daily timer has persistence and up to thirty
minutes of jitter. The collector also waits for at least fifteen minutes of host uptime, including
missed-calendar catch-up, before any network fetch. Network-online ordering is followed by bounded
request retries; it is not assumed to establish external connectivity. Verify timer stop/start,
catch-up, overlap rejection, failure visibility, namespace operation and an actual reboot before
considering deployment qualification complete. Disable the timer first to withdraw scheduling.
