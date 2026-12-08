# Autonomous DEMO research log publication — initial host setup

The deployment helper atomically rotates stopped runtime logs into
`/opt/goblin/data/.research-archive/` and
`/opt/goblin-alpaca/data/.research-archive/`. Both stores stay separate.
Runtime databases, environment files, and broker credentials are not inputs
to the publisher. A source tree with links or special files is refused.

Run the standalone standard-library publisher on the host, not in either
trading container. It requires a dedicated clone of the **private**
`Kaesarou/goblin-logs` repository on `main`, authenticated noninteractively.
Never use a clone of the public Goblin runtime repo for logs. Configure a
dedicated, repository-scoped write deploy key, verified SSH host keys, and
the Git commit identity outside the code. Do not copy secrets into Git.
The service account must be able to read both runtime log trees and write
the dedicated clone. Do not grant the publisher a broker credential.

Example once the account/permissions/key are configured:

```bash
git clone --depth 1 git@github.com:Kaesarou/goblin-logs.git /opt/goblin-log-publisher/repo
git -C /opt/goblin-log-publisher/repo config user.name "Goblin log publisher"
git -C /opt/goblin-log-publisher/repo config user.email "goblin-log-publisher@users.noreply.github.com"
python3 /opt/goblin-log-publisher/publish_research_logs.py --repo /opt/goblin-log-publisher/repo
```

Install the publisher from the reviewed immutable Goblin commit, and use
the provided systemd example with a dedicated account that has the required
filesystem rights. Verify one manual run and the private remote manifest
before enabling the timer. The service is independent of deployments and
does not require either broker container to be running.

`research/v1/<broker>/sealed/<generation>/manifest.json` is final,
`research/v1/<broker>/active/manifest.json` is provisional (or absent).
Each file is an ordered list of SHA-256-addressed binary chunks of at most
8 MiB in `research/v1/objects/<first-two-hex>/<sha256>.bin`.
Check each chunk hash, concatenated length and whole-file hash before
research use. A provisional gzip/JSONL prefix may end in an incomplete
member/record; incomplete tails must be discarded by the research reader.
Never use an active manifest as an immutable holdout. The active source
identity is useful for detecting rotation, not a durable runtime run ID.

The first version deliberately does **not** delete source archives or
remote objects. This is safe against push failure and retry, but is not
yet a long-term disk retention solution. Monitor free space on the VPS and
repository growth. Do not enable unattended publishing until end-to-end
readback, disk usage, and a retention protocol are reviewed.

If a push fails, the local commit remains; subsequent runs can retry.
Concurrent writers/divergent history fail closed without force push.
Use a dedicated clone; do not make manual changes inside its worktree.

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
On the VPS, provision the dedicated service account and its SSH key, and grant
read/traverse ACLs only to the two log directories and their archive spools
(including defaults for newly created logs), plus access to traverse their
parents. The archive spool itself is created with mode 0700 unless already
provisioned; the service account must receive explicit read/traverse rights.
Do not pre-create a spool in a fresh uninitialized Alpaca data directory.
Rotation preserves the previous logs directory's permissions, owner and
supported extended attributes. Verify permissions with a real service-account
read before activation. Never grant the publisher access to broker .env or
SQLite files. No service-account configuration, SSH key, or retention policy
is assumed to have been installed by this PR.
