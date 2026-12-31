# Manual collector qualification

The checked-in chetter setting enables manual collection and leaves its timer disabled. This changes
the shared Nix daemon's network policy as well as the collector's sandbox. It does not demonstrate
that the running host has applied or passed the configuration.

Keep observations, diagnostic output and qualification receipts private. Do not publish secret
paths, inventories, store-path lists or scan findings in CI logs or PR descriptions. Collection
never updates the reviewer ledger or creates vulnerability decisions.

## Before application

- Use the reviewed, merged revision. Keep unrelated local configuration changes outside the PR.
  Compare the running system, booted system and selected system profile with the intended target. If
  application includes an OS migration or locally modified services, reconcile those changes before
  proceeding; collector qualification does not authorize discarding them.
- Identify the existing public uplink and VPN interfaces from the host inventory and live routes.
  Confirm that only loopback and the public uplink are in `allowedInterfaces`.
- Measure free space on the state, reviewer and Nix-store filesystems. Respect the collector's
  minimum and the reviewer registration buffer. Preserve existing evidence and recovery roots.
- Inspect current Nix daemon activity and private fetch dependencies. Its new policy applies to
  every daemon build. Preserve the existing configuration if those dependencies are incompatible.
- Prepare independent rollback protection using reviewed, versioned operational tooling. Retain the
  previous active and booted systems. A changed boot configuration requires a separately planned
  guarded boot; do not reboot merely to test a service-only change.

Reading state does not change it:

```sh
readlink -f /run/current-system
readlink -f /run/booted-system
readlink -f /nix/var/nix/profiles/system
df -BG /nix/store /var/lib
systemctl show nix-daemon.service -p ActiveState -p MainPID -p ControlGroup
```

## Qualification with the timer disabled

Apply only after the application and rollback plan is reviewed. Keep the existing VPN services and
credentials available. Do not weaken daemon restrictions to make a collection succeed.

Record the following checks and their actual results in a private receipt:

- Scheduling: no enabled or active collection timer; service runs only when explicitly started.
- Dedicated account: only the collector group; no wheel, Docker or trusted-Nix membership.
- Effective isolation: privileged preflight passes for both collector and shared daemon.
- Packet-level isolation: private routes, IMDS and VPN interfaces denied in both execution contexts.
- Filesystem isolation: host secrets, forwarded agents and reviewer storage inaccessible to
  collection.
- Public access: actual wrapper can fetch feeds; sandboxed builds can resolve and fetch public
  inputs.
- Namespace operation: scanner's user/network namespaces and loopback NVD mirror work under the
  unit.
- Shared services: ordinary user builds work; existing VPN and other services retain their behavior.
- Collection: one full three-host run completes with its real coverage status recorded.
- Resources: elapsed time, daemon/collector CPU and memory, minimum and final free space recorded.
- Evidence transfer: pinned package's `review.py export` works across UIDs using the review
  workflow.
- Repeat behavior: explicit service restart works; overlap rejection and failure visibility
  verified.

After isolation qualification, the normal manual entry points are:

```sh
sudo systemctl start nixos-security-scan.service
sudo -u nixos-security nixos-security-status
```

The status must retain `scope: repository` and `runtimeGeneration: unobserved`. Record the last
completed timestamp and target revision as well as any failed attempt. A coverage-review exit is not
an assertion that all findings have been assessed. Synthetic VM results support the module contract
but do not replace these host checks or prove that the actual wrapper succeeded.

On failure, stop manual collection, restore the prior reviewed configuration and preserve both
completed and incomplete evidence. Verify the restored shared daemon and existing host services. Do
not retry a failed activation blindly or enable a timer to work around an incomplete test.

## Scheduling is a later change

Keep `timer.enable = false` throughout this phase. Only after the private qualification receipt is
reviewed should a separate change enable scheduling. Timer stop/start, persistent catch-up and
behavior after an actual guarded reboot remain additional qualification requirements; a manual scan
alone does not establish them. Do not register additional review generations automatically.
