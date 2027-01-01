# Modal Multi-Account Manager

Manage multiple [Modal](https://modal.com/) CLI accounts, run commands under different accounts in parallel, back up and restore profiles, and copy Modal Volumes between accounts. The command is `modal-multi-account-manager`.

It uses Modal's native multi-profile configuration and adds one-command switching, encrypted account snapshots, encrypted whole-config backups, atomic writes, cross-process locking, profile restoration, isolated execution under different accounts, and copy-first transfer of Modal Volumes between accounts.

Русская версия документации: [README.ru.md](README.ru.md).

> **Scope:** `modal-multi-account-manager` manages Modal CLI/API credentials in `~/.modal.toml`. It does **not** manage browser cookies or dashboard sessions for modal.com.

## Instructions for coding agents

See [AGENTS.md](AGENTS.md) for copy-pasteable instructions that tell coding agents to run account-bound Modal commands through `modal-multi-account-manager exec` instead of bare `modal`, avoid manual credential handling, and follow strict safety rules for volume transfer. Copy that file into repositories where agents should use Modal through `modal-multi-account-manager`, or merge the relevant sections into an existing `AGENTS.md`.

## Why not just `modal profile activate`?

Modal already supports multiple profiles in one TOML file. `modal-multi-account-manager` keeps that native model instead of replacing it, and adds the missing operational safety layer:

- encrypted snapshot for every managed profile;
- encrypted backup of the whole `~/.modal.toml` before each mutation;
- restoration of a missing profile section from its encrypted snapshot;
- synchronization of rotated or changed credentials from the live config before switching;
- atomic writes through temporary-file + rename rather than direct truncation;
- `0600` permissions for secret-bearing files and `0700` for store directories;
- detection of external file changes during a write operation;
- `exec`/`env` helpers for parallel work under different accounts without globally switching;
- `doctor` diagnostics for broken TOML, multiple active profiles, unsafe permissions, and environment overrides.

By default, the live `~/.modal.toml` is considered newer than the encrypted snapshot. This prevents a token rotation from being silently rolled back during switching. If a live profile section is damaged and you intentionally want to restore the saved snapshot, use `switch --force-snapshot`.

## Installation

Requirements: Python 3.11 or newer on Linux or macOS, and the Modal CLI (`modal`) for `login`, `transfer`, `compare` and the online checks. Switching accounts and `exec` work without it.

Install the command for your user with [uv](https://docs.astral.sh/uv/) or `pipx`. It gets its own environment and lands on `PATH`:

```bash
uv tool install git+https://github.com/dkzzum/modal-multi-account-manager
# or
pipx install git+https://github.com/dkzzum/modal-multi-account-manager
```

Check it and, later, update it:

```bash
modal-multi-account-manager --version
modal-multi-account-manager doctor
uv tool upgrade modal-multi-account-manager      # or: pipx upgrade modal-multi-account-manager
```

`doctor` tells you whether `modal-multi-account-manager` is on `PATH` and warns when the one on `PATH` is a different version from the one you are running.

For development, use a source checkout (see [Development](#development)):

```bash
git clone https://github.com/dkzzum/modal-multi-account-manager.git
cd modal-multi-account-manager
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/modal-multi-account-manager --help
```

### Upgrading from `modal-cockpit`

Install the new package and update scripts to call `modal-multi-account-manager`. The new command opens the existing `~/.modal-cockpit` store if it exists and the new default store has yet to be created. Profiles, encrypted backups and transfer history are available in place. The existing `MODAL_COCKPIT_HOME`, `MODAL_COCKPIT_LANG`, `MODAL_COCKPIT_BACKUP_KEEP` and `MODAL_COCKPIT_MODAL_PYTHON` settings still work. The corresponding `MODAL_MULTI_ACCOUNT_MANAGER_*` settings take precedence.

## Quick start

### 1. Capture an existing Modal profile

If you have already authenticated with `modal token new` or `modal token set`:

```bash
modal-multi-account-manager capture personal
```

If no alias is supplied, the active Modal profile name is used:

```bash
modal-multi-account-manager capture
```

Capture a specific non-active profile:

```bash
modal-multi-account-manager capture work --profile my-workspace
```

### 2. Add another account through Modal browser login

```bash
modal-multi-account-manager login work --activate
```

This runs `modal token new --no-activate` inside a temporary isolated config copy, then atomically merges the resulting profile into the real `~/.modal.toml`. The real config is not directly exposed to the non-atomic write performed during interactive login.

A token TTL can be forwarded to Modal:

```bash
modal-multi-account-manager login work --expires-in 7d --activate
```

### 3. Add token credentials manually

Hidden interactive input:

```bash
modal-multi-account-manager add work
```

Or through stdin without putting secret literals into shell arguments:

```bash
printf '%s\n%s\n' "$TOKEN_ID" "$TOKEN_SECRET" \
  | modal-multi-account-manager add work --token-id - --token-secret -
unset TOKEN_ID TOKEN_SECRET
```

Passing secrets directly as `--token-id/--token-secret` arguments is supported but discouraged because they may appear in shell history or process listings.

### 4. Switch in one action

```bash
modal-multi-account-manager switch work
# or:
modal-multi-account-manager use work
```

Internally, switching performs the following steps:

1. acquires the cross-process store lock;
2. resolves the target profile, using its encrypted snapshot if missing;
3. with `--verify`, checks that candidate in a private temporary config before changing the active profile;
4. synchronizes encrypted snapshots from live managed profiles;
5. backs up the current config if a change is needed;
6. verifies that the file was not externally modified during the operation;
7. atomically replaces the config and updates account metadata.

Check the result:

```bash
modal-multi-account-manager current
modal-multi-account-manager list
```

Optionally check the target with Modal first. If the check fails, the workspace ID is unavailable or it differs from the recorded ID, the previous profile remains active:

```bash
modal-multi-account-manager switch work --verify
```

### 5. Run commands in parallel without switching globally

With Modal 1.7.1, profiles may also use an access token or an OIDC token file and trust ID. These are separate authentication methods, not settings to carry over when replacing a token. The OIDC file itself is **not** backed up. `exec` strips inherited `MODAL_ACCESS_TOKEN`, `MODAL_OIDC_TOKEN_FILE` and `MODAL_OIDC_TRUST_ID` by default. It always removes `MODAL_EXTRA_CA_CERT_FILE` and `MODAL_EXTRA_CA_CERT_DIR`, even with `--keep-env`; configure extra trust roots in the intended profile.

`exec` sets `MODAL_PROFILE` and the managed `MODAL_CONFIG_PATH` only for one child process. By default it also removes credential overrides plus transport overrides such as `MODAL_ENVIRONMENT`, `MODAL_SERVER_URL`, `MODAL_STREAMS_URL`, `MODAL_OVERRIDE_HEADERS` and `MODAL_DISABLE_API_PROXY`, so inherited shell state cannot silently redirect the command to another account or endpoint. Modal container runtime variables (`MODAL_IS_REMOTE`, `MODAL_TASK_ID`, `MODAL_SYNC_ENTRYPOINT` and similar) are removed too, so `exec` behaves like a local CLI even inside a Modal container. Other optional Modal feature flags are intentionally inherited; use `--keep-env` only when credential variables are also needed. The child's exit code is returned unchanged (`127` if the command is not found, `126` if it is not executable, `128+N` if it died from signal `N`). Stop signals reach the command exactly once: Ctrl-C and other signals sent to the whole process group are left to the command itself, so Modal can stop its app gracefully, while `SIGINT`/`SIGTERM`/`SIGHUP` sent to modal-multi-account-manager alone (a supervisor, `kill PID`) are forwarded to it. The `env` command emits matching `unset` commands:

```bash
modal-multi-account-manager exec personal -- modal app list
modal-multi-account-manager exec work -- modal volume ls
```

This allows commands for different workspaces/accounts to run at the same time without changing the globally active profile.

For the current shell:

```bash
eval "$(modal-multi-account-manager env work)"
```

Return to the file-backed active profile:

```bash
unset MODAL_PROFILE
```

`MODAL_PROFILE` takes precedence over `active = true` in the TOML file. `modal-multi-account-manager current` and `doctor` explicitly show this override.

## Copying volumes between accounts

`transfer` copies Modal Volumes from one managed account to another. It is meant for moving to another account, for example when the source account is running out of credits. The source is never modified or deleted.

First see what would happen. This reads both accounts, changes nothing, and exits with `2` if the real run would be refused without `--force`:

```bash
modal-multi-account-manager transfer personal work my-volume --dry-run
```

Copy one volume, several, or all of them:

```bash
modal-multi-account-manager transfer personal work my-volume --verify --yes
modal-multi-account-manager transfer personal work datasets checkpoints --verify --yes
modal-multi-account-manager transfer personal work --all-volumes --verify --yes
```

Resume an interrupted transfer with the same command. Completed writes and unfinished attempts are recorded separately. The next run checks uncertain writes by SHA-256 even without `--verify`. If ownership cannot be confirmed, inspect the conflict instead of automatically adding `--force`. A dry run estimates work from metadata only: a content check can still stop the actual transfer.

### Start with only the files you need

For example, get the latest model and its configuration across first, without caches:

```bash
modal-multi-account-manager transfer personal work training --include checkpoints/latest --include config.json --exclude '*.tmp' --dry-run
modal-multi-account-manager transfer personal work training --include checkpoints/latest --include config.json --exclude '*.tmp' --verify --yes
modal-multi-account-manager compare personal work training --include checkpoints/latest --include config.json --exclude '*.tmp' --checksum
```

- Quote shell globs. Patterns match case-sensitive paths relative to the volume root, including dotfiles. `*` can cross `/`; a directory match covers its entire subtree. Multiple `--include` patterns form a union; `--exclude` wins. An empty match in a requested volume stops the operation.
- The plan, conflict checks, copy and final verification cover the selection. Files outside it are not overwritten, even with `--force`. Unsafe paths, unsupported entries and file/directory conflicts are still rejected before copying.
- A later unfiltered run reuses the same journal. You can copy the remaining files without resending confirmed ones. Stop writers before resuming. With filters, `--no-resume` ignores only the selected records, so the existing journal must be readable.
- `--dry-run --json` distinguishes `total_copy_bytes` (possible work), `total_skipped_bytes` (already copied) and `total_filtered_bytes` (outside the selection). The actual run reports `total_copied_bytes` instead of the estimate.

### Two ways to copy

By default data goes **through this computer**. Downloads can overlap the previous upload and verification. Together the staged portions occupy at most 1 GiB, or one larger file alone. Only source reads run ahead; writes and journal updates stay ordered. Each copied byte uses both your download and upload bandwidth, plus a readback with `--verify`. No credentials are shared between accounts.

`--workers N` controls parallel file reads (1–32 per account, default 8 locally and 16 inside Modal). Use `--workers 1` for serial file reads without prefetch. The SDK still controls block transfers and batch uploads. Increasing the limit can help with many small files but can also increase memory use and throttling. The speed and remaining time on stderr are estimates based on the amount processed, including checks, not a network benchmark.

One command reuses an isolated SDK process per account and lists volume names once per account. File inventories are still read again after copying. Remote apps use separate one-shot processes and send results in pages rather than one message per file.

`--remote` copies **inside Modal**:

```bash
modal-multi-account-manager transfer personal work my-volume --remote --verify --yes
```

A function in the destination account stages each batch on the container's temporary disk (up to 8 GiB or one larger file) before writing to the destination volume. No volume contents pass through this computer. The trade-offs:

- the token of the source account is sent to Modal as a secret of a temporary app in the destination account. Use `--remote` between accounts you own, and create a new source token afterwards (`modal-multi-account-manager login <alias>`) if anyone else can manage the destination workspace;
- the function uses a few CPU-minutes of the destination account;
- the source account must use a Modal token ID and secret, not OAuth, OIDC or an access token.

### Other options

```bash
modal-multi-account-manager transfer personal work my-volume --dest-volume rescued-volume --yes
modal-multi-account-manager transfer personal work my-volume --staging-dir /path/to/large/disk --yes
modal-multi-account-manager transfer personal work my-volume --source-env main --dest-env main --yes
modal-multi-account-manager transfer personal work my-volume --force --yes       # merge into a volume that already has other data
modal-multi-account-manager transfer personal work my-volume --no-resume --force --yes   # forget earlier runs and copy everything again
modal-multi-account-manager transfer personal work my-volume --dry-run --json
modal-multi-account-manager transfer personal work my-volume --verify-full --yes
```

### What to know

- A new destination volume inherits the source VolumeFS version when known. An existing destination keeps its version; `--dry-run` and the result flag a known mismatch.
- Without `--force` the destination within the selection must be empty or hold only files that modal-multi-account-manager copied there. `--force` overwrites files at the same paths and keeps every other destination file: it merges, it does not mirror.
- Encrypted records in `~/.modal-multi-account-manager/transfers/` are keyed by both accounts, profiles, environments and volume names. Versions 0.6 and 0.7 read 0.5 records; 0.5 cannot resume a journal saved in the new format.
- `--verify` reads copied files back and compares SHA-256. For earlier verified copies it trusts source size and modification time plus destination size. `--verify-full` instead rereads both sides, including apparently unchanged files. This costs extra I/O; identical files count as skipped. A changed source can update a confirmed copy, but unknown destination edits block replacement without `--force`.
- When the copy ends, the destination is listed once more: a missing file or a wrong size is an error even without `--verify`.
- Only regular files and directories are copied. Symlinks, FIFOs, sockets and unsafe paths (absolute, `..`) stop the transfer before anything is copied. Timestamps and permission bits are not preserved. Empty directories are recreated only by `--remote`.
- Stop writers on **both** volumes first. Checks and writes are not one atomic operation. A transfer is not a snapshot and does not roll back earlier writes on failure.
- Local staging holds plaintext while a portion is being copied. It is removed on exit, Ctrl-C, `SIGTERM` and `SIGHUP`; after `SIGKILL` or a power loss `doctor` reports what is left. Free disk space is checked before the copy starts.
- `transfer` and `compare` need the Modal CLI: they run small helper scripts with its Python interpreter, which is read from the `modal` executable. Set `MODAL_MULTI_ACCOUNT_MANAGER_MODAL_PYTHON` to another Python that can import `modal` if it cannot be found. Offline contracts tested against Modal 1.6.0, 1.6.4 and 1.7.1.
- The source account must still be able to read the volume: transfer cannot bypass Modal billing or access restrictions. Legacy `modal.NetworkFileSystem` objects are not supported.

## What else the old account has

Volumes are not everything an account holds. `compare` lists what the source account has and the destination lacks:

```bash
modal-multi-account-manager compare personal work
modal-multi-account-manager compare personal work --volumes-only
modal-multi-account-manager compare personal work datasets checkpoints --checksum
modal-multi-account-manager compare personal work training --dest-volume restored --checksum --json
```

Volume names, path filters or `--volumes-only` restrict the check to volumes and skip listing secrets, apps and environments. In JSON, `scope` is `volumes` or `account`, and `check` is `metadata` or `sha256`. The comparison is directional: extra destination files are allowed; empty directories and permissions are not compared.

`--checksum` reads both copies of each same-size file **through this computer**, without staging, writing or adopting files into the transfer journal. It can consume twice the selected data size in download traffic, even after a remote transfer. Missing and different-size files need no readback. Stop writers first. `volumes.checksums` reports pairs checked, bytes per side, mismatch counts and up to five example paths per volume. A difference exits with `1`; an unreadable file or incomplete check is an error (`2`).

It compares volumes (paths, sizes and VolumeFS versions when available), secrets, deployed apps and environments. Missing resources or a known version mismatch give exit code `1`. Copying into an existing volume cannot change its version. `compare` and `transfer --dry-run` use a separate temporary config for each account and do not repair or sync local profiles. Modal does not reveal secret values, so secrets have to be created again by hand, and apps have to be deployed from their source code:

```bash
modal-multi-account-manager exec work -- modal secret create my-secret KEY=value
modal-multi-account-manager exec work -- modal deploy app.py
```

## Platform support

`modal-multi-account-manager` currently supports POSIX systems (Linux and macOS). On non-POSIX platforms it fails closed rather than silently disabling file locking and permission checks. On macOS Intel, installing the pinned `cryptography` dependency may require a Rust/native build toolchain because current upstream wheels are Apple-Silicon-only.

## Backups and recovery

Create a manual encrypted backup:

```bash
modal-multi-account-manager backup --reason before-rotation
```

List backups:

```bash
modal-multi-account-manager backups
```

Every backup keeps the credentials that were in the config at that moment, decryptable with the local key. So their number is limited: modal-multi-account-manager makes a backup before each change of the config and keeps the newest 20 of these automatic backups, deleting older ones. Set `MODAL_MULTI_ACCOUNT_MANAGER_BACKUP_KEEP` to another number, or to `all` to keep everything. Manual backups (`modal-multi-account-manager backup`) are never deleted automatically. After rotating or revoking tokens, delete old backups explicitly:

```bash
modal-multi-account-manager backups --prune --keep 20 --yes
```

Restore the whole Modal config:

```bash
modal-multi-account-manager restore <backup-id> --yes
```

A fresh backup of the current state is created before restore.

Backups contain the Modal config, but restore intentionally does not roll back the encrypted account snapshots in `accounts/`. This avoids losing newer credentials that may have been captured after the backup was created.

After a restore, the credentials of every managed profile that the restore actually changed are remembered by digest, provided the encrypted snapshot was updated after the backup was taken: such restored credentials are older, and routine operations (`switch`, `exec`, `transfer`) must not silently copy them back over the newer snapshot. While the restored credentials are unchanged, operations put the snapshot credentials back into the config and keep the restored non-credential settings. As soon as you change the credentials after the restore (for example `modal token new`), the live section is treated as newer again and is synchronized as usual.

A damaged live section (for example `token_secret` missing, or token and OAuth mixed) never overwrites a credentialed snapshot: `switch` and `exec` repair its credentials from the snapshot and keep the other live settings. If you deliberately want to accept the restored live credentials into the encrypted snapshots, run:

```bash
modal-multi-account-manager sync
```

Explicit snapshot-writing commands (`capture`, `add`, `login`) always write snapshots because they represent deliberate user intent.

If a managed profile section was deleted from the config, a normal `switch` restores it from the encrypted snapshot. If the section exists but is damaged or stale and you intentionally want the snapshot to win:

```bash
modal-multi-account-manager switch work --force-snapshot
```

This is destructive for the current live section, so an encrypted backup is always created first.

## Diagnostics

```bash
modal-multi-account-manager doctor
```

Strict mode returns a non-zero exit code on warnings or errors:

```bash
modal-multi-account-manager doctor --strict
```

Fix permissions of the Modal config to `0600`:

```bash
modal-multi-account-manager doctor --fix-permissions
```

Ask Modal as well. `--online` checks, for every account, that Modal accepts the credentials and that they still belong to the same workspace:

```bash
modal-multi-account-manager doctor --online
```

The first online check records the workspace of each account (`list` shows it). If a later check finds credentials of another workspace under the same account, for example after `modal token new` was run in the wrong browser session, it is reported as an error. If the change is intended, accept it with `modal-multi-account-manager capture <alias> --profile <profile>`. `switch <alias> --verify` runs the same check for one account. When a token has an expiry date, it is recorded too, and `doctor` warns during its last seven days, also without `--online`.

`doctor` checks:

- whether `modal` is available in `PATH`;
- whether the TOML config exists and parses;
- whether exactly one profile is active;
- config file permissions;
- readability of encrypted account snapshots;
- `MODAL_PROFILE` and credential environment overrides;
- whether `modal-multi-account-manager` itself is on `PATH`, and in the same version;
- how many backups and transfer records are kept;
- a token that is about to expire, if an online check has recorded its expiry;
- stale plaintext temporary directories left by interrupted transfers or logins. They are reported, not deleted automatically.

## Message language

Messages are in English by default. Russian is available:

```bash
modal-multi-account-manager --lang ru doctor      # one command
export MODAL_MULTI_ACCOUNT_MANAGER_LANG=ru        # every command in this shell
```

`--lang` goes before the command name and wins over `MODAL_MULTI_ACCOUNT_MANAGER_LANG`. The language changes messages, `--help` and the `message` text in `doctor --json`. JSON keys, check names, `env` output and exit codes stay the same, so scripts should rely on those and not on message text. Usage lines and argument errors printed by the argument parser itself stay in English.

## Command reference

| Command | Purpose |
|---|---|
| `init` | create store directories and show paths |
| `capture [alias]` | capture an existing profile from `~/.modal.toml` |
| `login <alias>` | browser-login through `modal token new`, then capture/merge |
| `add <alias>` | add token credentials without plaintext account storage |
| `switch/use <alias>` | switch the active Modal profile in one action |
| `sync` | refresh encrypted snapshots from live managed profiles |
| `list` | list accounts without printing secrets |
| `current` | show the active profile, including `MODAL_PROFILE` override |
| `exec <alias> -- cmd ...` | run one command as an account without global switching |
| `env <alias>` | print shell commands for `eval` |
| `transfer` | resume copying volumes or selected paths, locally or inside Modal |
| `compare` | compare account resources or selected volumes; optional read-only SHA-256 check |
| `backup` / `backups` / `restore` | manage encrypted whole-config backups |
| `remove` | remove an account snapshot; optionally remove an inactive profile |
| `doctor` | validate configuration, store, permissions, and env overrides |

Global options are placed before the command:

```bash
modal-multi-account-manager --home ~/.modal-multi-account-manager --config-path ~/.modal.toml list
```

Environment overrides:

- `MODAL_MULTI_ACCOUNT_MANAGER_HOME` — modal-multi-account-manager store directory;
- `MODAL_CONFIG_PATH` — Modal config path, same as in Modal itself.

## Storage and security model

Default store layout for new installations:

```text
~/.modal-multi-account-manager/
├── accounts/              # encrypted profile snapshots
├── backups/               # encrypted whole-config backups
├── transfers/             # encrypted records of copied volume files, for resuming
├── accounts-index.json    # metadata only, no token values
├── encryption.key         # local AES key, mode 0600
└── modal-cockpit.lock
```

Encryption format: AES-256-GCM envelope encryption. Account snapshots contain the complete TOML profile section, including token or OAuth fields and non-secret profile settings such as `server_url`, `loglevel`, or `logs_timeout`.

Important limitations:

- Modal requires plaintext credentials in `~/.modal.toml`, so the active working config cannot be fully encrypted at rest;
- `encryption.key` is stored locally next to the encrypted data. This protects against accidental copying or backup leakage, but not against malicious software running as the same OS user;
- the CLI never intentionally prints token values in `list`, `current`, or `switch` output;
- shell history and process listings can expose secrets if they are passed directly as command-line arguments;
- the lock serializes `modal-multi-account-manager` operations, but cannot prevent Modal CLI or another process from writing the file. The additional external-change check exists for that reason;
- a profile written with dotted keys (`name.token_id = ...`) or split tables can be activated, but its section cannot be rewritten (restore from snapshot, `add`, `login`, `--force-snapshot`): the command stops with a clear error and changes nothing;
- on `SIGTERM`/`SIGHUP`/Ctrl-C `transfer` stops its helper process and removes plaintext staging; after `SIGKILL` or a power loss `doctor` reports the leftovers.

## Development

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/pytest
.venv/bin/ruff check modal_multi_account_manager tests
```

The test suite does not use real `~/.modal.toml` files or real tokens. Browser-login integration is tested with a fake `modal` executable.

Code layout:

| Module | Responsibility |
|---|---|
| `core.py` | accounts, Modal config, switch, sync, backups and restore |
| `modal_cli.py` | every call to the Modal CLI and every assumption about its commands and output |
| `transfer.py` | transfer plan, resume state, local and remote copy, verification |
| `modal_sdk.py`, `sdk_process.py`, `sdk/` | account-scoped workers and scripts run by the Modal CLI's Python interpreter |
| `volume_paths.py` | volume path validation and selection for transfer and compare |
| `compare.py` | what one account has that another lacks |
| `doctor.py` | diagnostics |
| `isolation.py`, `signals.py` | environment of child processes, signal delivery for `exec` |
| `store.py`, `crypto.py`, `atomic.py`, `toml_config.py` | encrypted store, atomic writes, TOML editing |
| `i18n.py`, `messages_ru.py` | message language |

A message is written in English as `tr("...")`. `tests/test_i18n.py` fails until its Russian text is added to `messages_ru.py`.

Two more test groups check the real Modal CLI:

- `pytest -m contract` runs the installed `modal` against a temporary config, offline. It checks the config format, the meaning of `active`, the environment variables that select or override an account, the commands and flags modal-multi-account-manager uses, and the parts of the Python SDK the transfer helpers call. It is skipped when `modal` is not installed. CI runs it against Modal 1.6.0, 1.6.4 and the newest release, on every push and weekly.
- `MODAL_MULTI_ACCOUNT_MANAGER_LIVE_SOURCE=<alias> MODAL_MULTI_ACCOUNT_MANAGER_LIVE_DEST=<alias> pytest -m live` runs on two real managed accounts in different workspaces. It creates volumes named `mam-live-<random>`, copies them both through this computer (with a simulated interruption) and inside Modal, checks the copies independently, runs a small Modal function in the destination account that reads the files, and deletes the volumes and their transfer state. It does not change the active account and is never run in CI.

## License

This project is distributed under the [PolyForm Noncommercial License 1.0.0](LICENSE).

That means the source is available and may be used, changed, and distributed for noncommercial purposes. Because it restricts commercial use, it is a source-available noncommercial license rather than an OSI-approved open-source license.
