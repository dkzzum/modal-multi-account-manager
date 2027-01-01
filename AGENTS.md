# Agent instructions for Modal Multi-Account Manager

These instructions are for coding agents working on behalf of a user who manages
multiple Modal accounts with `modal-multi-account-manager`. Copy this file into the root of any
repository where an agent should use Modal, or merge the relevant sections into
that repository's existing `AGENTS.md`.

## Core rule

For every account-bound Modal CLI operation, prefer `modal-multi-account-manager exec` over
running bare `modal`:

```bash
modal-multi-account-manager exec ACCOUNT -- modal app list
```

`modal-multi-account-manager exec` pins the correct Modal profile and config path for that one
subprocess. This avoids accidental use of the wrong account when several agents,
terminals or jobs are active at the same time.

Do not run account-bound commands as bare `modal ...` unless the user explicitly
asks for that. Generic help/version inspection such as `modal --help` may be run
directly because it does not depend on the selected account.

## Discovering accounts

Before choosing an account, inspect the managed account list:

```bash
modal-multi-account-manager list --json
modal-multi-account-manager current --json
modal-multi-account-manager doctor --strict --json
```

`modal-multi-account-manager doctor --online --strict --json` also asks Modal whether each account's
credentials are accepted and still belong to the workspace recorded for that account.
Run it before a migration, or when a command fails with an authentication error.

Use the exact account alias from `modal-multi-account-manager list`; do not guess aliases. If
no suitable managed account exists, stop and ask the user which account to use or
ask them to configure one. Do not create, capture or login an account on your own
initiative.

If `modal-multi-account-manager` is not on `PATH`, do not assume that bare `modal` is an
acceptable fallback. Ask the user how it is installed, or use the installation
method they approve. In a source checkout it may be available as
`.venv/bin/modal-multi-account-manager` or as `python -m modal_multi_account_manager` with the checkout on
`PYTHONPATH`.

## Command pattern

Examples:

```bash
modal-multi-account-manager exec ACCOUNT -- modal app list
modal-multi-account-manager exec ACCOUNT -- modal volume list
modal-multi-account-manager exec ACCOUNT -- modal deploy path/to/app.py
modal-multi-account-manager exec ACCOUNT -- modal run path/to/job.py
```

For shell pipelines or redirection, use an explicit shell inside `exec` and be
careful with quoting:

```bash
modal-multi-account-manager exec ACCOUNT -- sh -c 'modal app list | head'
```

Prefer several short `exec` commands over changing global account state. This is
especially important when multiple agents or user terminals may be working in
parallel.

## Do not manage credentials manually

Never print, copy, commit or paste Modal tokens. Treat strings matching `ak-*`
and `as-*` as secrets and redact them from logs and bug reports.

Do not manually edit `~/.modal.toml` or files in the local account store.

Do not set credential overrides yourself:

- `MODAL_TOKEN_ID`
- `MODAL_TOKEN_SECRET`
- `MODAL_ACCESS_TOKEN`, `MODAL_OIDC_TOKEN_FILE`, `MODAL_OIDC_TRUST_ID`
- Modal OAuth token environment variables

Do not pass `--keep-env` to `modal-multi-account-manager exec` unless the user explicitly asks
for it. The default behavior intentionally strips credential overrides plus
transport overrides (`MODAL_ENVIRONMENT`, `MODAL_SERVER_URL`, `MODAL_STREAMS_URL`,
`MODAL_OVERRIDE_HEADERS`, `MODAL_DISABLE_API_PROXY`, `MODAL_IS_REMOTE`,
`MODAL_EXTRA_CA_CERT_FILE`, `MODAL_EXTRA_CA_CERT_DIR`), Modal
container runtime variables (`MODAL_TASK_ID`, `MODAL_SYNC_ENTRYPOINT` and similar)
and terminal-forcing variables that can corrupt machine-readable output. Use explicit
Modal command options or profile settings instead of relying on inherited values.
Do not use a login shell such as `sh -lc` inside `exec`; shell startup files can
reintroduce the overrides that modal-multi-account-manager just removed.

Do not set `MODAL_PROFILE` or `MODAL_CONFIG_PATH` manually for normal Modal
operations; `modal-multi-account-manager exec` sets the correct values for the subprocess.

## Global switching

Avoid global switching. Use per-command isolation instead:

```bash
modal-multi-account-manager exec ACCOUNT -- modal app list
```

Use `modal-multi-account-manager switch ACCOUNT` only when the user explicitly asks to change
the persistent active account. If a task genuinely requires a temporary global
switch, first record the current account, perform the minimum necessary work,
restore the original account in a finally-style cleanup step, and verify with
`modal-multi-account-manager current --json`.

Never use global switching as a convenience substitute for `exec` in automated
agent workflows.

## Volume transfer safety

`modal-multi-account-manager transfer` copies Modal Volume data between accounts. It can be slow,
it can cost money, and with `--force` it overwrites destination files. Treat it as a
production data migration, not as a routine test command.

Look before you copy. These commands read both accounts and change nothing:

```bash
modal-multi-account-manager compare SOURCE DESTINATION --json
modal-multi-account-manager transfer SOURCE DESTINATION VOLUME --dry-run --json
```

For a partial transfer keep the same quoted `--include` and `--exclude`
patterns in the plan, run and retries. A filtered result covers only the
selection, not the entire account. `compare SOURCE DESTINATION VOLUME` checks
only that volume; add `--dest-volume NAME` for a renamed copy. `compare
--checksum` reads both copies through this computer, even after `--remote`.
Confirm the extra traffic before using it. It does not repair files or modify
the resume journal.

Before running a transfer, all of the following must be explicit in the current
user request or confirmation:

1. source account alias;
2. destination account alias;
3. volume names, or explicit approval for `--all-volumes`;
4. destination volume name if it differs;
5. whether overwrite/merge with `--force` is allowed;
6. whether to copy through this computer (the default) or inside Modal with
   `--remote`;
7. confirmation that the traffic, local disk use and Modal costs are acceptable.

Default to verification:

```bash
modal-multi-account-manager transfer SOURCE DESTINATION VOLUME --verify --yes
modal-multi-account-manager transfer SOURCE DESTINATION VOLUME_A VOLUME_B --verify --yes
```

Use `--all-volumes` only when the user explicitly asks to copy every volume.

Use `--remote` only when the user asks for it in the current conversation. It sends
the token of the source account to Modal as a secret of a temporary app in the
destination account. Never choose it on your own to make a transfer faster.

Do not use `--force` or `--no-resume` unless the user explicitly authorizes
overwriting or merging destination files in the current conversation. If a transfer
stops because the destination has data that modal-multi-account-manager did not copy, do not retry
with `--force` on your own; report it and ask what to do.

After an interruption, retry the same command. An uncertain write is checked
against its recorded content. If the check reports a conflict, stop and ask the
user. Keep the destination and the files in the account store's `transfers/` directory.

A transfer copies, it does not mirror or delete:

- source volumes are never modified or deleted by the command;
- destination-only files remain after a `--force` merge;
- an interrupted copy leaves a partial destination volume, which the next run
  completes;
- `--verify` compares SHA-256 for newly copied and previously unverified files;
  `--verify-full` rereads even previously verified files on both sides. Confirm
  the extra traffic and compute cost before a full recheck;
- symlinks, FIFOs, sockets and unsafe paths stop the transfer before anything is
  copied; only regular files and directories are accepted;
- timestamps and permission bits are not preserved; empty directories are recreated
  only by `--remote`;
- a live volume is not a snapshot: stop writers on both sides first.

Never delete the source volume or otherwise "clean up" the source account after a
transfer. Even after successful verification, deletion is a separate destructive
operation requiring explicit user approval.

Without `--remote`, up to 1 GiB (or one larger file) is staged on local disk at a
time, including any prefetched data. `--workers 1` disables prefetch. If that
does not fit, ask where temporary staging should live:

```bash
modal-multi-account-manager transfer SOURCE DESTINATION VOLUME \
  --staging-dir /path/to/large/disk \
  --verify \
  --yes
```

Volumes are not the whole account. After a transfer, `modal-multi-account-manager compare SOURCE
DESTINATION` shows the secrets, deployed apps and environments the destination still
lacks. Secret values cannot be read from Modal: ask the user for them, never guess.

## Account setup and authentication

If authentication or account setup is required, prefer asking the user to run
the interactive setup command themselves. Do not ask the user to paste token
values into chat. Suitable user-side commands are:

```bash
modal-multi-account-manager login ACCOUNT --activate
modal-multi-account-manager add ACCOUNT
modal-multi-account-manager capture ACCOUNT
```

After setup, verify state without printing secrets:

```bash
modal-multi-account-manager list
modal-multi-account-manager doctor --strict
```

## Health checks and troubleshooting

When Modal behavior looks wrong, check the account selection before retrying:

```bash
modal-multi-account-manager current --json
modal-multi-account-manager list --json
modal-multi-account-manager doctor --strict
```

If a command fails, do not retry repeatedly in a loop. Inspect the error, verify
that the correct account was used, and report the failing command with secrets
redacted. Do not weaken safety flags, bypass confirmations or change permissions
unless the user asks for that specific remediation.

## Message language

Messages are in English unless `--lang ru` or `MODAL_MULTI_ACCOUNT_MANAGER_LANG=ru` selects Russian. Do not parse
message text: use `--json` output, check names and exit codes, which are the same in both languages.

## Output hygiene

`modal-multi-account-manager list`, `current` and `doctor` are designed not to print tokens.
External Modal commands may still include sensitive values in errors or object
metadata. Review output before forwarding it, redact credentials and never paste
full config files into chat, commits, tests or issues.
