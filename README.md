# configuration.nix

[![CI](https://github.com/cariandrum22/configuration.nix/actions/workflows/ci.yml/badge.svg)][ci]

[ci]: https://github.com/cariandrum22/configuration.nix/actions/workflows/ci.yml

A NixOS configuration managed with Nix Flakes.

## System Requirements

- NixOS with flakes enabled
- Git for version control

## Installation

Clone the repository and build the system configuration:

```shell
git clone https://github.com/cariandrum22/configuration.nix
cd configuration.nix
sudo nixos-rebuild switch --flake .#<hostname>
```

Replace `<hostname>` with `eto`, `chetter`, or `virgil`.

The checked-in hardware configurations allow pure evaluation; `--impure` is not needed for these
hosts. Review the hardware configuration before deploying to a different machine.

## Local vulnerability review

See the [private scan guide](scripts/security/README.md) for comparing NixOS runtime closures across
reviewed commits. Use the
[offline review guide](scripts/security/README.md#review-repository-findings-offline) to track
findings and time-limited deferrals. Keep inventories, findings and decisions outside the
repository.

The [scheduled collection guide](scripts/security/README.md#scheduled-private-collection) describes
an optional service and a separately enabled timer. All checked-in hosts leave both disabled.

The [private review workflow](scripts/security/REVIEW_WORKFLOW.md) prepares trial reports and
explicitly registers new evidence generations without overwriting the input ledger.

## Development

### Setting Up Development Environment

Enter the development shell to access all necessary tools:

```shell
nix develop
```

This provides:

- nil (Nix Language Server for IDE integration)
- Pre-commit hooks for code quality

The shell and CI use the same locked pre-commit runner. The hooks follow the stable Nixpkgs input,
so an update to the unstable input cannot independently change their Python dependencies. Re-enter
`nix develop` after updating `flake.lock` or hook configuration to refresh the installed Git hooks.

### Pre-commit Hooks

This project uses pre-commit hooks to maintain code quality. File checks run before commits;
Commitizen runs separately at the `commit-msg` stage.

**Nix files:**

- nixfmt: Formats Nix code using the standard formatter (formerly `nixfmt-rfc-style`)
- deadnix: Detects unused bindings and imports
- statix: Identifies anti-patterns and suggests improvements

**Markdown files:**

- markdownlint: Enforces consistent style
- prettier: Formats Markdown files

**YAML files:**

- yamllint: Validates YAML syntax and style
- prettier: Formats YAML files

**GitHub Actions:**

- actionlint: Validates workflow syntax, detects type errors, and security issues

**Commit messages:**

- commitizen: Enforces Conventional Commits format

### Commit Message Format

All commits must follow the Conventional Commits specification:

```text
<type>(<scope>): <subject>

[optional body]

[optional footer(s)]
```

Common types: `feat`, `fix`, `docs`, `style`, `refactor`, `test`, `chore`

Example:

```text
feat: add Nordic theme support

- Configure GTK and Qt themes
- Add theme toggle script
```

### Manual Checks

Run all checks manually:

```shell
nix develop -c pre-commit run --all-files
```

Evaluate every supported system and build the native x86_64 checks used by CI.

```shell
nix flake check --all-systems --no-build --no-update-lock-file
nix build --no-link --no-update-lock-file --print-build-logs \
  .#checks.x86_64-linux.security-offline-tests \
  .#checks.x86_64-linux.ci-build-tests
nix build --keep-going --no-link --no-update-lock-file --print-build-logs \
  .#checks.x86_64-linux.pre-commit-check \
  .#checks.x86_64-linux.chetter-sops-manifest
```

The SOPS manifest check validates secret key paths in the encrypted files without private keys or
decryption. It does not test whether the target host can decrypt the secrets.

The flake check job also compares the standalone SOPS helper with the package selected by the host.
Run this check after updating either input or changing how the host selects the helper.

```shell
helper=$(nix eval --raw --file .github/ci/flakehub-sops.nix drvPath)
selected=$(nix eval --raw --no-update-lock-file \
  .#nixosConfigurations.chetter.config.sops.package.drvPath)
test -n "$helper" && test "$helper" = "$selected"
```

Plan a host build, then do a full build before deploying:

```shell
nix build --dry-run --no-update-lock-file .#nixosConfigurations.chetter.config.system.build.toplevel
nixos-rebuild build --flake .#chetter
```

### Testing GitHub Actions Locally

Test GitHub Actions workflows locally using act:

```shell
nix develop -c act -l  # List available workflows
nix develop -c act     # Run default push event workflows
nix develop -c act -j check-flake  # Run specific job
```

## Continuous Integration

This repository uses GitHub Actions for automated testing:

- **Flake Check**: Pure evaluation of all hosts and both supported Linux architectures' flake
  outputs
- **Lint and Secret Validation** runs the security and CI build tests in a separate step. After Nix
  installation, lint and SOPS manifest validation still run if the tests fail, unless the job is
  cancelled. Any failed check fails the job.
- **Build Plans** evaluate all three hosts, including pull requests from forks.
- **Build NixOS systems** evaluates all three systems and realizes the selected hosts together on
  one disposable runner. This runs on main and same-repository pull requests. Fork pull requests
  keep build plans only.

All checks run on pull requests and pushes to the main branch. New PR pushes cancel superseded runs;
running main-branch checks are not canceled. Full builds use only the official binary cache, with
read-only contents and Actions permissions. Boot and hardware operation require separate tests.
Commit message validation runs through the local `commit-msg` hook.

The `main-reviewed-ci` ruleset requires a pull request and the six CI checks from GitHub Actions,
with the branch up to date. It blocks force pushes and deletion, has no bypass actors and requires
no additional approving reviewer. Main accepts merge commits only so build evidence from a merged PR
can be reused. Fork PRs retain the documented build-plan scope; a skipped full-build job does not
prove that their systems built.

When renaming a required CI check, keep the old and new checks running during the transition and
update the ruleset before removing the old name. Confirm that automated lock update PRs start the
full required set as well.

### Automatic build selection

The full-build job uses verification code from the PR's base commit. Main uses its own committed
verifier. The candidate is the checked-out commit, including GitHub's merge commit for a PR. Changes
to verification files require a full build. On first adoption, if the PR base has only the manual
verifier, it builds all hosts and supplies no automatic reuse records.

The planner examines the latest 20 successful CI runs. For each host it requires a successful actual
build, matching derivation and output paths, matching verifier files, and related Git history. A
prior PR build also needs its original merge commit with the expected base and head. This allows a
merged PR's build to be reused by main. Merely comparing with main's configuration without
successful build evidence cannot authorize a skip.

Skipped hosts never produce new build evidence. Each reuse points directly to the run that built
that host, so a one-host change can reuse the other hosts independently. No chain of skipped runs is
followed. Missing or expired logs, inaccessible commits, missing permissions and an empty history
cause the affected hosts to be built again. The bounded history may eventually cause a refresh build
even when the configuration is unchanged.

Historical Nix evaluation is limited to three distinct target commits per plan, including failed
attempts. Records for the same target share an evaluation, while each host still needs its own
direct build evidence. After the limit, unmatched hosts are built; a known target can still supply
evidence from another run. This limits evaluation attempts, not elapsed time. Flake input downloads
can vary in duration.

Job logs are fetched as data over HTTPS so terminal control characters cannot make the CLI reject an
otherwise valid log. Only the initial GitHub API request carries authentication. Redirected log
downloads carry no Authorization header, and signed download URLs stay out of diagnostics.

The job records commit IDs, selected host names, source run IDs and aggregate measurements.
Derivations, inventories and raw Nix diagnostics stay on the disposable runner. History access
finishes and the API token is removed before Nix evaluation. No artifact or binary cache is
uploaded. A skipped host reuses a past successful build and does not test current cache
availability. Evaluation, flake input downloads and runner setup still take time.

### Manual NixOS full build trial

Run **NixOS full build trial** on `main` in the original repository. This optional workflow uses one
disposable Ubuntu runner. This workflow remains available for explicit all-host measurements and
manual baseline comparisons independently of automatic CI selection.

- Leave `baseline_run` empty for the first run. This evaluates and builds all three systems.
- For a later comparison, enter the numeric run ID of a successful all-host trial. The workflow
  checks the repository, event, branch, successful build steps, ancestry and verifier files. A
  failed, skipped or differential run cannot serve as the baseline. If validation fails, leave the
  input empty to establish a new baseline.
- Compare the job summaries. The trial selects a host when its top-level derivation or output path
  differs from the baseline. If nothing changed, it skips disk cleanup and the build. This reuses a
  past build result without checking current cache availability. Use an empty input to retest.

The trial builds all selected outputs together with `cache.nixos.org` as the only substituter. It
checks the returned derivations, paths and output directories. It has no FlakeHub login, OIDC
permission, cache writer, activation or boot step. Keep private scans and inventories outside this
workflow.

When less than 50 GiB is free on the store filesystem, the runner removes unused Android, .NET and
GHC SDK directories on that filesystem until it reaches the target or exhausts the list. This target
is an experiment. The summary records free space before and after cleanup. The build samples free
space every two seconds. At startup and roughly every minute it flushes elapsed time, current and
minimum free space, and cumulative Nix build and copy message counts to the job log. If the runner
stops before the summary is written, use the last visible sample. Short peaks can be missed and
message counts cannot establish billed traffic.

For a failure, check out the run's exact commit in a private workspace. Run the following command
with the selected hosts to inspect Nix diagnostics locally. The workflow keeps raw build logs and
output paths off the job summary and does not upload artifacts.

```shell
nix build --no-link --no-update-lock-file --keep-going --max-jobs 2 --cores 2 \
  --option accept-flake-config false --option allow-import-from-derivation false \
  --option substituters https://cache.nixos.org --option post-build-hook "" \
  .#nixosConfigurations.eto.config.system.build.toplevel \
  .#nixosConfigurations.chetter.config.system.build.toplevel \
  .#nixosConfigurations.virgil.config.system.build.toplevel
```

### Manual FlakeHub reader login check

After the workflow is on the default branch, confirm that the `flakehub-cache-reader` environment
still allows only the `main` branch. In Actions, run **Check FlakeHub reader login** on `main` in
the original repository. Pull requests do not run this check.

The installer attempts login on a fresh runner. The next step reads `determinate-nixd status` once.
A failed command, missing login or unrecognized status fails the job. For a rejection, check the
installer's **Logging in to FlakeHub** group for the original diagnostic. The status check prints
only the outcome and, when available, an HTTP error code. Keep debug logging off.

Success confirms login for this reader environment. Writer login, cache permissions, visibility and
retention still need separate verification. The workflow does not check out the repository, build a
package or run a cache action.

### Dependency Updates

**Nix flake inputs** are automatically updated daily via automated PR workflow.

To manually update flake dependencies:

```shell
nix flake update
```

Update only one input with `nix flake update nixpkgs`. CI uses `--no-update-lock-file` to reject
unlocked input changes instead of silently resolving new dependencies.

### Manual FlakeHub cache trial

The trial covers the public upstream SOPS helper and its build dependencies. Normal CI compares the
helper derivations and builds the SOPS manifest alongside lint. It uses the Cachix Nix installer
without requesting an OIDC token. The manual workflow uses Determinate Nix and checks out just the
lock and the standalone Nix expression. Keep host builds, secret material and private reports out of
both trial jobs.

Before dispatch, configure the `flakehub-cache-writer` and `flakehub-cache-reader` GitHub
environments. Restrict deployments to main and require approval for writes. Confirm cache
visibility, retention, cost and provider permissions. Both jobs request OIDC tokens. Environment
names alone do not enforce read-only access at FlakeHub. Verify the effective access for each
identity before running the trial. Leave the trial disabled if the access boundary cannot be
confirmed.

Run `FlakeHub helper trial` manually on `main` in the original repository. Keep pull request jobs
outside the trial environments.

- For an approved upload, enable `populate`. The writer builds the helper. A fresh reader compares
  the expected output path and NAR hash against a direct FlakeHub read and a restore with local
  builds disabled.
- Repeat on the same commit with `populate` off (the default). Only the reader runs. It rejects a
  configured post-build hook or an already present output, and retries the direct read briefly. A
  missing cache entry fails the check. Compare the path, hash and timings across runs.

The writer sets `use-gha-cache: disabled` to keep Nix store paths out of the GitHub Actions cache.
The actions can still cache their own binaries there, including the Nix installer and
`magic-nix-cache`.

Check the writer's post-job log for each output. A `deduplicated` result does not tell you how many
bytes were uploaded or who can read the output. A successful direct read verifies the remote bytes.
Check the reader's `copying path` lines separately to identify the substituter used for each path.
FlakeHub can also serve public dependencies. Use provider usage data to measure billed traffic. Stop
dispatching to end the trial. Review cache retention and revoke trial access separately.
