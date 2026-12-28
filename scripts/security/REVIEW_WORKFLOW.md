# Private review generations

`review.py` prepares a trial projection of unregistered repository baselines and explicitly
registers a new reviewer-controlled generation. It does not modify its input ledger, generate
assessments, grant deferrals, close occurrences, send notifications or activate systems. Existing
`triage.py` commands remain available. Running-system generations remain unobserved.

## Storage and authority

Run preview and registration as the unprivileged reviewer on Linux with Python 3.11 or later and
Git. CLI commands require isolated Python (`-I`), excluding user packages and `PYTHONPATH`. Those
commands reject root and the dedicated `nixos-security` collection account. The separate `export`
command may run as the collection account and only writes to stdout. This is a local file workflow,
not an authentication or human-approval service. The operator is responsible for who may invoke it
and which verifier, source revisions and review expectations are approved.

Use a private, reviewer-owned directory outside Git and outside `/var/lib/nixos-security`. The
collection account must have no access to it. The collection module hides reviewer homes and
`/var/lib/nixos-security-review`; it does not create the reviewer storage. No real directory or
service is provisioned by this workflow. A legacy scan collected by the reviewer has the same Unix
owner as the archive and does not demonstrate separation between two principals.

Registered files use mode 0400 and directories 0500. The tool never overwrites a generation. These
permissions restrict the collector; they are not immutability against the owner or root. Protect
reviewed digests and backups separately. Checksum consistency establishes copied bytes, not the
truth of a scanner result or who approved its code.

## Prepare a preview

Fetch and verify the intended `origin/main` in the target checkout before starting. The workflow
uses that local first-parent history, without network access or Nix evaluation. It freezes the main
SHA and checks it again before publishing. An unmerged revision, backwards observation, overlapping
scan, duplicate run, dirty verifier or incomplete run stops preparation. Use scans with one base
source and no candidate revisions. `review_required` runs retain their warning and cannot establish
verified resolution.

Set up private working inputs. Copy an existing ledger without changing its historical references or
decisions, or create an empty ledger using the schema in the
[triage guide](README.md#prepare-a-private-ledger). Both the ledger and pending request must be
reviewer-owned, private regular files in private directories. A pending request binds one host and
the full status digests of explicitly selected runs:

```json
{
  "host": "chetter",
  "runs": [
    {
      "path": "/absolute/private/path/to/completed-run",
      "statusSha256": "<64 hexadecimal characters recorded from status.json>"
    }
  ]
}
```

List observations in chronological, forward main order. Already registered runs are rejected. An
empty `runs` array is allowed when the input ledger already has observations, for example to
recompute expiry at a later explicit time. Never substitute a candidate PR for a main baseline.

For the dedicated service, raw runs are private to the collection account. Do not weaken their
permissions or give that account access to reviewer storage. Instead, the reviewer explicitly
invokes a read/export operation as the source owner and redirects its stdout into private storage.
Use an immutable, publicly readable snapshot of the reviewed source for `review_source`, for example
the source path from `nix flake archive` for its exact reviewed commit. The older scanner package
pinned by the collection module does not contain this new command.

```sh
umask 077
review_root="$HOME/.local/state/nixos-security-review"
mkdir -p "$review_root"
review_source='/nix/store/<reviewed-source-snapshot>'
review_python='/nix/store/<reviewed-python>/bin/python3'

(
  set -C
  sudo -u nixos-security -- "$review_python" -I -B \
    "$review_source/scripts/security/review.py" export \
    --run '/var/lib/nixos-security/runs/<selected-run>' \
    --status-sha256 '<independently recorded full status digest>' \
    > "$review_root/incoming-001.evidence"
)
```

The redirection is performed by the reviewer, not by the export process. Export never runs as root
and never opens reviewer output paths. It writes a bounded, uncompressed length-framed stream of the
same verified files, with no archive links or permissions. Use the received file's absolute path in
the pending request. Preview verifies its frames, digests, paths and file sizes again. A truncated
or modified transfer is rejected. Export refuses a terminal; the example also prevents replacing a
received file. Partial transfers must not be used. Direct directory input remains available for
readable legacy runs.

```sh
umask 077
review_root="$HOME/.local/state/nixos-security-review"
mkdir -p "$review_root"

python3 -I -B scripts/security/review.py preview \
  --repo /path/to/target \
  --ledger "$review_root/ledger-input.json" \
  --runs "$review_root/pending.json" \
  --at '<review time with timezone>' \
  --out "$review_root/preview-001"
```

The new directory contains `plan.json`, a proposed `ledger.json`, `report.json`, `receipt.json` and
frozen `evidence/`. Preview receipts have `kind: preview`; they are not formal registration. All
files from every selected run's checksum manifest are copied and verified, including raw scanner
output and other hosts from that invocation. The reviewer must be authorized for the whole run. Use
separate scans and storage if a narrower disclosure boundary is needed.

DB `data/` is never copied. Keep separately protected DB snapshots if full scanner re-execution is
required. Saved JSON and raw evidence support offline projection after source removal and GC. Retain
the target Git objects and verified main history, reviewed verifier code and Python environment
separately; they are not copied into the generation. Symlinks, special files, traversal and
malformed digests are rejected. Limits are 128 runs, 4096 manifest entries per run, 256 MiB per
file, 1 GiB per run, 2 GiB per generation and 4 MiB per control document (ledger, plan and report).
Generations are self-contained copies; this initial implementation trades disk usage for independent
replay. Exceeding a limit stops the operation rather than pruning evidence or sharing mutable
references.

## Read and record the expectation

Review the proposed ledger and report privately. All existing decisions must remain unchanged.
`registeredRunCount` separates old observations from pending references. `reviewQueue` lists new
occurrences, expired assessments and deferrals, KEV matches including patch-filtered candidates, and
possible resolution investigations. `kevUnbound` uses one-based positions in `unbound`. Resolution
candidates are suggestions only; no disappearance or rebuild closes an occurrence.

The report always states `scope: repository`, `runtimeGeneration: unobserved` and
`automaticDecisions: false`. `lastComplete` includes the latest source, completion time and coverage
state. It becomes stale at 36 hours by default; `--stale-hours` sets the explicit limit for that
preview. Freshness is relative to `asOf`, not the time a reader later opens the file. Run a new
preview to evaluate a later time. Keep coverage gaps and unresolved attribution visible.

Record the full plan digest printed by the command only after inspecting the contents. Store that
expectation under reviewer control. Do not pipe an automatically computed digest directly into
registration. A digest supplied by the producer alone is not approval. External advisory text and
package metadata are untrusted data and must not be executed as review instructions.

## Explicit registration

```sh
python3 -I -B scripts/security/review.py accept \
  --repo /path/to/target \
  --ledger "$review_root/ledger-input.json" \
  --preview "$review_root/preview-001" \
  --plan-sha256 '<full plan digest recorded after review>' \
  --at '<registration time with timezone>' \
  --out "$review_root/registered-001"
```

Registration revalidates the plan, original ledger, frozen evidence, verifier file hashes,
interpreter identity and main SHA. It independently reproduces the projection before publishing one
complete, write-restricted generation with `kind: registered`. The accepted report preserves the
reviewed `asOf`; the receipt separately records `registeredAt`. Neither is a new impact or deferral
decision. A changed input ledger, changed verifier or advanced main requires a new preview. Changes
to the original collection after preview do not change the frozen evidence being registered.

The original ledger and previous generations remain untouched. Adopt the new generation's
`ledger.json` explicitly as the input for subsequent work. No mutable `current` pointer is updated.
If human decisions need editing, edit a separate private working copy, validate it with `triage.py`,
and prepare another generation. Never edit a protected historical generation.

Publishing uses Linux `renameat2(RENAME_NOREPLACE)` and flushes files and directories. An existing
destination, even empty, is never replaced. A failed preparation can be retried with the same unused
name. After interruption or a late I/O error, inspect any completed destination and hidden
`.review-*` staging directory; do not automatically retry, delete, register or notify. A failure
after publication can leave a complete generation whose outcome needs explicit readback.

Withdrawing this workflow means stopping invocation. Keep existing ledgers, registered generations
and protected expectations according to retention requirements. It needs no host activation,
rollback, timer or change to the shared Nix daemon.

## Validation

Synthetic workflow tests run with the existing offline test check:

```sh
python3 -B -m unittest discover -s scripts/security
nix build --no-link .#checks.x86_64-linux.security-offline-tests
```

They exercise explicit registration, expiry and coverage display, source removal, tampering,
traversal, links, changed inputs and code, failure retry and destination collisions. Real private
evidence can additionally be tested in a disposable reviewer directory. Such a rehearsal does not
register a canonical ledger or establish live collection isolation.
