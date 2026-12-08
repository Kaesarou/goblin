# Autonomous DEMO research log publication — initial host setup

The deployment helper atomically rotates stopped runtime logs into
`/opt/goblin/data/.research-archive/` and
`/opt/goblin-alpaca/data/.research-archive/`. Both stores stay separate.
Runtime databases, environment files, and broker credentials are not inputs
to the publisher. A source tree with links or special files is refused.

Run the host publisher with the two Python modules
`publish_research_logs.py` and `publish_research_remote.py` in the same
directory. There is **no Git clone or local object cache**. The GitHub Git
Data API stores blocks directly in the private repository. A dedicated
fine-grained token restricted to `Kaesarou/goblin-logs` with Contents
read/write and Metadata read permission is required. Store it as a root-owned
0600 file `/etc/goblin-log-publisher/github-token`; systemd exposes it
only as a service credential. Never put it in source, shell arguments,
the broker .env, or logs. The publisher checks repository privacy before
writes and rejects redirects, unexpected Git blob digests and divergent
branch updates. Blocks are committed in bounded batches; a failed network
request cannot delete source data. Partial progress can be resumed.

The service account requires read-only ACLs to both log trees and archive
spools, not access to SQLite or broker credentials. Use the reviewed
systemd unit and manual validation before enabling its timer.
The service is limited to 512 MiB memory and 50% of one CPU.

`research/v1/<broker>/sealed/<generation>/manifest.json` is final,
`research/v1/<broker>/active/manifest.json` is provisional (or absent).
Each file is an ordered list of SHA-256-addressed binary chunks of at most
8 MiB in `research/v1/objects/<first-two-hex>/<sha256>.bin`.
Check each chunk hash, concatenated length and whole-file hash before
research use. A provisional gzip/JSONL prefix may end in an incomplete
member/record; incomplete tails must be discarded by the research reader.
Never use an active manifest as an immutable holdout. The active source
identity is useful for detecting rotation, not a durable runtime run ID.

The publisher deliberately does **not** delete source archives or
remote objects. Direct API publication eliminates accumulating local Git
objects, but the archive spool still needs a separately validated retention
protocol. Do not enable unattended publishing until end-to-end remote
readback, disk usage and retention are reviewed. A failed request never
triggers deletion, force push or a local history reset.

## Restore and integrity verification

From a clean checkout of the private log repository:

```bash
python3 restore_research_snapshot.py \
  --store /path/to/goblin-logs/research/v1 \
  --manifest /path/to/goblin-logs/research/v1/etoro_demo/sealed/GENERATION/manifest.json \
  --output /path/to/new-restored-generation
```

The output must not already exist. Restore verifies every chunk, file length
and whole-file digest before exposing the output directory. Provisional
snapshots require an explicit `--allow-provisional` flag; this does not repair
or validate incomplete gzip or JSONL tails.

## VPS permissions and activation gates

The example unit is deliberately **not** installed by the deployment workflow.
On the VPS, provision the dedicated service account and its scoped GitHub API credential, and grant
read/traverse ACLs only to the two log directories and their archive spools
(including defaults for newly created logs), plus access to traverse their
parents. The archive spool itself is created with mode 0700 unless already
provisioned; the service account must receive explicit read/traverse rights.
Do not pre-create a spool in a fresh uninitialized Alpaca data directory.
Rotation preserves the previous logs directory's permissions, owner and
supported extended attributes. Verify permissions with a real service-account
read before activation. Never grant the publisher access to broker .env or
SQLite files. No service-account configuration, API credential, or retention policy
is assumed to have been installed by this PR.

## Streaming remote readback and manual sealed retention

Install `verify_research_remote.py` alongside the two publisher modules.
The read-only verification command fetches each referenced Git blob,
validates its Git object SHA, SHA-256, chunk length and whole-file digest,
without writing a restored copy on the host.

```bash
python3 verify_research_remote.py --credential-file /etc/goblin-log-publisher/github-token --broker etoro_demo --active
```

The optional `--generation GENERATION` selects a sealed manifest instead.
`--apply` is an explicit root-only operation for one sealed generation;
it is not enabled by the publisher timer or any deployment. It requires
full remote readback and exact local identity and file hashes under the
host deployment lock. No active logs or runtime state are eligible.
An interrupted removal leaves a root-private tombstone; retry must
re-verify the remote data and all surviving files. A changed remote main
during verification, network failure or missing data prevents deletion.
The request budget can prevent verification of very large generations;
in that case retain the source and report the failure. No automatic
retention or absolute disk-pressure guarantee is claimed yet. Before
activation, test real publication/readback and define handling for
sustained remote outages and growing active journals.

## Isolated log mounts (replaces parent-directory traversal ACLs)

Do not grant the service account traversal of either original data root.
A named execute ACL on the root would expose world-readable SQLite,
WAL/SHM and runtime metadata. Remove any such ACLs. The systemd unit
bind-mounts only the two active log directories and optional sealed spools
read-only at fixed private runtime paths. The original source parents
remain inaccessible through normal DAC. The publisher requires the active
paths to be actual read-only mounts and rejects nested mounts.

The underlying log files still require read/traverse ACLs, including
inheritance for newly created logs. On initialized broker data roots only,
the host administrator may provision the archive spool with read/traverse
ACL for the service account. Never grant the service account write rights
on these trees or access to the data root, SQLite files or broker .env.
Before publication use a transient systemd unit with identical read-only
mounts and verify both source readability and original-path denial.
A host integration test remains required; CI uses simulated mounts.


## Bounded host maintenance (manual validation only)

Install `research_archive_maintenance.py` with the publisher modules. The
default maintenance invocation is a non-destructive full remote and local
verification under the deployment lock. It processes at most the oldest
sealed generation (including interrupted retention tombstones) per broker
per invocation, with a fresh remote request budget for each generation.
No active log is eligible. The optional `--apply` permits immediate removal
only after successful verification; it is NOT enabled by a unit or timer.
A missing remote archive, changed local data, lock contention, private repo
failure or exhausted API budget is reported and preserves that generation.

```bash
python3 research_archive_maintenance.py --check-disk
python3 research_archive_maintenance.py --credential-file /etc/goblin-log-publisher/github-token
```

Disk pressure is reported at 70% usage, and blocked at 85% or less than 5 GiB
available. Disk-pressure blocking concerns new deployments, never a request
to kill either running bot; maintenance can still perform verified cleanup.
A sealed generation older than 24h is a conservative backlog warning, not
proof that remote verification took place 24h ago. The target is removal
within 24h after verification; failures, API limits and a sustained outage
override the target and must be investigated without deleting unverified
evidence. The bounded maintenance cycle is not a hard storage guarantee.
Do not enable unattended publication or automatic retention until a real
sealed readback, retention preview, isolation and operational recovery have
been validated. No automated timer is activated by this change.


## Fail-closed deployment archival preflight

The reviewed publisher unit uses `--require-complete`: a bounded partial
batch returns 75 instead of reporting successful completion, and an active
snapshot with omitted unstable files fails. A later manual or timer cycle
can resume committed blocks. Before either broker's existing service is
stopped, its deployment script requires the reviewed unit, starts the
publisher synchronously, then starts the broker-specific
`goblin-log-verify-active@.service` for full remote readback. The latter
checks zero omissions, the current local log-root identity, the pre-existing
same-filesystem archive spool, repository privacy and an unchanged remote
head. No credential is passed through the deployment shell. A missing unit,
authorization failure, partial batch, readback failure or insufficient disk
prevents stopping the old service. A preflight is provisional evidence, not
a seal of the final bytes written before stop; atomic local rotation retains
those final bytes for later sealed publication.

Before promotion, install the exact reviewed Python modules and both service
units on the VPS, provision the two initialized archive spools with the
publisher's read/traverse ACLs, verify the SSH deployment account can start
the units without exposing the token, and exercise the real preflight.
A missing spool is deliberately a deployment blocker on this initialized
dual-broker host. No automatic root retention unit or timer is installed.
This guard does not retroactively protect already-deployed release scripts.


## Independent scheduled maintenance and opt-in retention

The example `goblin-log-maintenance.service` is separate from the
unprivileged publisher. It is root because local retention needs the
deployment lock and ownership checks, but its systemd writable paths are
limited to the two archive spools. It cannot write active logs, SQLite or
runtime state. Broker .env files are inaccessible in the unit. Tombstones
now live inside each spool at `.research-archive/.research-verified-trash`
so atomic rename does not cross two systemd bind mounts. Both publishers
skip only a root-owned 0700 tombstone directory. A pre-existing legacy
sibling tombstone directory blocks maintenance: preserve it for explicit
operator recovery, never automatically move or delete it.

The example maintenance timer is offset 15 minutes from publication, and
its service defaults to non-destructive preview. Scheduled removal remains
disabled unless the administrator explicitly creates a regular root-owned
0600 file at `/etc/goblin-log-publisher/enable-verified-retention` containing
exactly `GOBLIN_ENABLE_VERIFIED_RETENTION_V1` followed by a newline.
Invalid markers fail closed. Manual `--apply` still requires root.
Do not create that file or enable either timer during initial validation.
First verify a real sealed snapshot, run the maintenance unit in preview,
then validate removal of one reviewed generation and inspect disk usage.
Install and exercise the service's actual systemd mount namespace before
activating retention. The journal warning is not yet a delivered external
alert. During a prolonged remote outage, continue attempting publication
and retain unverified data; new deployments are blocked. A running bot
can still grow active journals, so a sustained outage needs operator
intervention rather than a claim of unlimited autonomous storage.


## Non-interactive deployment authorization

The SSH deployment account must not rely on an interactive polkit agent.
Install the reviewed `scripts/sudoers/goblin-research-deploy` as root at
`/etc/sudoers.d/goblin-research-deploy`, mode 0440, after validating with
`visudo -cf`. Both release scripts use `sudo -n /usr/bin/systemctl start`
only for the publisher and the respective broker-specific readback service.
The policy permits exactly the three listed start invocations and grants
no wildcard, arbitrary service management, retention invocation or shell.
Ensure the unit files, publisher modules and their parent directories are
not writable by the deployment account. Test the exact invocations under
that account before promoting either PR; a denied or failed start blocks
deployment before the runtime is stopped. This is a narrow additional
sudo grant, not a claim that existing Docker access is unprivileged.


## Read-after-write resilience

A successful GitHub ref PATCH is followed by a bounded read-only
confirmation (immediate, then 1/2/4/8 second delays). The previous ref
or a temporarily missing/mismatched expected tree entry may be retried.
Any unrelated head, privacy failure, request-budget exhaustion or
persistent mismatch remains a publication failure. No second PATCH,
force push, weakened digest check or local deletion is introduced.
Fixed diagnostic codes distinguish HEAD_NOT_VISIBLE,
OBJECT_NOT_VISIBLE, PATCH_HEAD_MISMATCH and UNEXPECTED_REMOTE_HEAD
without printing a token, path or response payload.
