# Security policy

`modal-multi-account-manager` handles authentication tokens. Please do not open public issues
that contain token values, encrypted account payloads, encryption keys, or full
`~/.modal.toml` files.

## Reporting a vulnerability

After this repository is published on GitHub, report vulnerabilities through
GitHub Security Advisories for the repository. Do not include real credentials
in the report. Redact all `ak-*` and `as-*` values before sharing logs.

If private reporting is not available yet, open a minimal public issue saying
that you found a security issue, without details or secrets, and ask the
maintainer to provide a private contact channel.

## Threat model

The encrypted store protects against accidental disclosure when backups or
account files are copied elsewhere. It does not protect against malicious
software running as the same OS user: the local encryption key is stored in the account store,
and Modal itself requires plaintext credentials in
`~/.modal.toml` while they are in use.

The tool is designed to avoid printing secrets, use restrictive permissions,
serialize writes, create encrypted backups, and write configuration files
atomically.

`switch --verify`, `compare` and `transfer --dry-run` use a separate temporary
config per account. Each CLI and SDK process gets a `0600` file containing only
its selected profile, inside a `0700` directory. The directory is removed on
normal exit and handled errors. After an unclean shutdown, `doctor` reports leftover
`profile-check-*` directories in the account store.

Volume operations reuse an SDK process only within one command and one account.
An OIDC profile stores a path and trust ID, not a backup of the identity file.
`compare --checksum` streams both sides through this computer but does not
stage files, write volumes or update transfer records. Its report may include
example paths of files with different contents.

Local volume transfer can stage the next portion during an upload. Both
portions share a 1 GiB limit, with a single larger file processed alone.
The private plaintext directory is removed after a normal exit and on
Ctrl-C, SIGTERM and SIGHUP, but plaintext remnants can remain after SIGKILL or a
power loss. Choose `--staging-dir` carefully and remove stale `volume-transfer-*`
directories if `doctor` reports them.

`transfer --remote` copies inside Modal instead. For that it sends the token of the
source account to Modal as a secret of a temporary app in the destination account;
whoever can manage the destination workspace can read it while the app exists. It
is never the default: use it between accounts you own and replace the source token
afterwards if the destination workspace is shared.
The function stages plaintext in the container's temporary directory before
publishing a batch. Stop writers on both volumes: Modal does not provide an
atomic compare-and-replace across the inventory, content check and write.

The record of copied files (in the account store’s `transfers/` directory) holds file paths, sizes
and SHA-256 hashes of your volumes. It is encrypted with the local key like the
account snapshots.
