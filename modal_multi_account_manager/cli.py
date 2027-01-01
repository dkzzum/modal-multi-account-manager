from __future__ import annotations

import argparse
import getpass
import json
import os
import shlex
import signal
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from . import __version__
from .core import ModalMultiAccountManager
from .errors import AccountManagerError, ExternalCommandError
from .i18n import LANGUAGE_ENV, LANGUAGES, resolve_language, set_language, tr
from .isolation import CREDENTIAL_ENV_VARS, ISOLATION_ENV_VARS
from .modal_sdk import worker_count
from .paths import coerce_path, default_modal_config_path, default_store_home
from .transfer import format_size
from .volume_paths import PathSelection


def build_manager(args: argparse.Namespace) -> ModalMultiAccountManager:
    store_home = coerce_path(getattr(args, "home", None), default_store_home())
    config_path = coerce_path(getattr(args, "config_path", None), default_modal_config_path())
    return ModalMultiAccountManager(store_home=store_home, config_path=config_path)


def print_json(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True))


def read_secret(value: str | None, prompt: str) -> str:
    if value == "-":
        return sys.stdin.readline().rstrip("\r\n")
    if value is not None:
        return value
    try:
        return getpass.getpass(prompt)
    except (EOFError, OSError) as exc:
        raise AccountManagerError(tr("failed to read the secret interactively; use '-' for stdin: {exc}", exc=exc)) from exc


def confirm_or_fail(action: str, yes: bool, subject: str) -> None:
    if yes:
        return
    if not sys.stdin.isatty():
        raise AccountManagerError(tr("{action} requires confirmation; repeat with --yes", action=action))
    prompt = tr("{action}: {subject}. Type 'yes' to confirm: ", action=action, subject=subject)
    print(prompt, end="", file=sys.stderr, flush=True)
    answer = sys.stdin.readline()
    if answer.rstrip("\r\n") != "yes":
        raise AccountManagerError(tr("operation cancelled"))


def cmd_init(args: argparse.Namespace) -> int:
    manager = build_manager(args)
    manager.store.ensure_layout()
    print(tr("store: {path}", path=manager.store.root))
    print(tr("modal config: {path}", path=manager.config_path))
    return 0


def cmd_capture(args: argparse.Namespace) -> int:
    manager = build_manager(args)
    meta = manager.capture(args.alias, profile=args.profile, force=args.force)
    print(
        tr(
            "captured: {alias} (profile: {profile}, auth: {auth})",
            alias=args.alias or meta["modal_profile"],
            profile=meta["modal_profile"],
            auth=meta["auth_type"],
        )
    )
    return 0


def cmd_add(args: argparse.Namespace) -> int:
    manager = build_manager(args)
    token_id = read_secret(args.token_id, "Token ID: ")
    token_secret = read_secret(args.token_secret, "Token secret: ")
    meta = manager.add_token_account(
        args.alias,
        profile=args.profile,
        token_id=token_id,
        token_secret=token_secret,
        activate=args.activate,
    )
    state = tr("active") if meta.get("active") else tr("inactive")
    print(tr("added: {alias} (profile: {profile}, {state})", alias=args.alias, profile=meta["modal_profile"], state=state))
    if meta.get("backup_id"):
        print(tr("backup: {backup_id}", backup_id=meta["backup_id"]))
    return 0


def cmd_login(args: argparse.Namespace) -> int:
    manager = build_manager(args)
    meta = manager.login_with_modal_cli(
        args.alias,
        profile=args.profile,
        activate=args.activate,
        expires_in=args.expires_in,
    )
    print(tr("login captured: {alias} (profile: {profile})", alias=args.alias, profile=meta["modal_profile"]))
    if args.activate:
        print(tr("active profile: {profile}", profile=meta["modal_profile"]))
    return 0


def cmd_switch(args: argparse.Namespace) -> int:
    manager = build_manager(args)
    result = manager.switch(args.alias, force_snapshot=args.force_snapshot, verify=args.verify)
    if result.changed:
        print(tr("active profile: {profile} (account: {alias})", profile=result.modal_profile, alias=result.alias))
    else:
        print(tr("already active: {profile} (account: {alias})", profile=result.modal_profile, alias=result.alias))
    if result.restored_missing_profile:
        print(tr("profile was missing in Modal config and restored from encrypted snapshot"))
    if result.backup_id:
        print(tr("backup: {backup_id}", backup_id=result.backup_id))
    if os.environ.get("MODAL_PROFILE"):
        print(
            tr(
                "warning: MODAL_PROFILE={profile!r} overrides the switched file profile in this shell",
                profile=os.environ["MODAL_PROFILE"],
            ),
            file=sys.stderr,
        )
    if result.verification:
        print(tr("verify: Modal accepts the credentials (workspace: {workspace})", workspace=result.verification.workspace))
    return 0


def cmd_sync(args: argparse.Namespace) -> int:
    manager = build_manager(args)
    synced = manager.sync()
    print(tr("synced accounts: {accounts}", accounts=", ".join(synced) if synced else tr("(none)")))
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    manager = build_manager(args)
    data = manager.list_accounts()
    if args.json:
        print_json(data)
        return 0
    if data["active_error"]:
        print(tr("active-error: {error}", error=data["active_error"]))
    print(tr("config: {path}", path=data["config_path"]))
    print(tr("store:  {path}", path=data["store_home"]))
    if not data["accounts"]:
        print(tr("accounts: (none)"))
        return 0
    print(tr("accounts:"))
    for item in data["accounts"]:
        marker = "*" if item["active"] else " "
        missing = " missing-in-config" if not item["present_in_config"] else ""
        fp = item.get("token_id_sha256") or ""
        fp_text = f" token-sha256:{fp[:12]}…" if fp else ""
        if item.get("workspace"):
            fp_text += f" workspace={item['workspace']}"
        print(
            f" {marker} {item['alias']}  profile={item['modal_profile']}  "
            f"auth={item['auth_type']}{fp_text}{missing}"
        )
    return 0


def cmd_current(args: argparse.Namespace) -> int:
    manager = build_manager(args)
    try:
        data = manager.current_status()
    except AccountManagerError as exc:
        if not args.json:
            raise
        print_json({"config_path": str(manager.config_path), "error": str(exc)})
        return 2
    if args.json:
        print_json(data)
        return 0
    if data["active_profile"] and data["account_alias"]:
        print(
            tr(
                "active profile: {profile} (account: {alias})",
                profile=data["active_profile"],
                alias=data["account_alias"],
            )
        )
    elif data["active_profile"]:
        print(tr("active profile: {profile}", profile=data["active_profile"]))
    else:
        print(tr("active profile: (none)"))
    if data["env_profile_override"]:
        print(
            tr(
                "note: MODAL_PROFILE={env_profile!r} overrides file profile {file_profile!r}",
                env_profile=data["env_profile_override"],
                file_profile=data["file_active_profile"],
            ),
            file=sys.stderr,
        )
    if data["env_credentials_override"]:
        print(tr("warning: MODAL_* credential environment variables override the config"), file=sys.stderr)
    return 0


def cmd_exec(args: argparse.Namespace) -> int:
    manager = build_manager(args)
    command = list(args.command)
    keep_env = args.keep_env
    if command and command[0] == "--keep-env":
        keep_env = True
        command = command[1:]
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        raise AccountManagerError(tr("usage: modal-multi-account-manager exec ACCOUNT -- COMMAND [ARGS...]"))
    return manager.exec(args.alias, command, keep_credential_env=keep_env)


def shell_quote(value: str) -> str:
    return shlex.quote(value)


def cmd_env(args: argparse.Namespace) -> int:
    manager = build_manager(args)
    manager.ensure_profile_present(args.alias)
    env = manager.build_exec_environment(args.alias, keep_credential_env=args.keep_env)
    print(f"export MODAL_PROFILE={shell_quote(env['MODAL_PROFILE'])}")
    print(f"export MODAL_CONFIG_PATH={shell_quote(env['MODAL_CONFIG_PATH'])}")
    for name in ISOLATION_ENV_VARS:
        print(f"unset {name}")
    if not args.keep_env:
        for name in CREDENTIAL_ENV_VARS:
            print(f"unset {name}")
    return 0


def cmd_transfer(args: argparse.Namespace) -> int:
    manager = build_manager(args)
    volumes = list(dict.fromkeys(args.volume))
    if args.all_volumes and volumes:
        raise AccountManagerError(tr("pass either volume names or --all-volumes, not both"))
    if not args.all_volumes and not volumes:
        raise AccountManagerError(tr("pass a volume or --all-volumes"))
    if args.destination_volume and (args.all_volumes or len(volumes) != 1):
        raise AccountManagerError(tr("--dest-volume can only be used when transferring one volume"))

    if args.source_account == args.destination_account:
        raise AccountManagerError(
            tr("source and destination accounts are the same; transfer copies between different accounts only")
        )
    if args.destination_volume:
        manager.validate_destination_volume_name(args.destination_volume)
    selection = PathSelection(args.include, args.exclude)
    workers = worker_count(args.workers, remote=args.remote)
    if not args.dry_run:
        if args.all_volumes:
            target = "all volumes"
        elif args.destination_volume:
            target = f"volume {volumes[0]} -> {args.destination_volume}"
        else:
            target = "volumes " + ", ".join(volumes)
        if selection:
            target += f", include={selection.include!r}, exclude={selection.exclude!r}"
        if args.remote:
            action = tr(
                "copy Modal volume data inside Modal; the token of the source account is sent to a container "
                "of the destination account for the time of the copy"
            )
        elif args.force:
            action = tr("copy Modal volume data into another account and overwrite existing destination files")
        else:
            action = tr("copy Modal volume data into another account")
        source_env = args.source_env or "default"
        dest_env = args.dest_env or "default"
        confirm_or_fail(
            action,
            args.yes,
            f"{args.source_account}(env {source_env}) -> {args.destination_account}(env {dest_env}), {target}, "
            f"force={args.force}",
        )
    options = {
        "force": args.force,
        "staging_parent": Path(args.staging_dir).expanduser() if args.staging_dir else None,
        "source_environment": args.source_env,
        "destination_environment": args.dest_env,
        "verify": args.verify or args.verify_full,
        "verify_full": args.verify_full,
        "remote": args.remote,
        "resume": not args.no_resume,
        "dry_run": args.dry_run,
        "include": selection.include,
        "exclude": selection.exclude,
        "workers": workers,
    }
    if len(volumes) == 1:
        results = [
            manager.transfer_volume(
                args.source_account,
                args.destination_account,
                volumes[0],
                destination_volume=args.destination_volume,
                **options,
            )
        ]
    else:
        results = manager.transfer_volumes(
            args.source_account, args.destination_account, volumes=volumes or None, **options
        )
    total_files = sum(item["files"] for item in results)
    total_bytes = sum(item["bytes"] for item in results)
    # A dry run ends with 2 when the real run would be refused for lack of --force.
    blocked = args.dry_run and not args.force and any(item["needs_force"] for item in results)
    if args.json:
        work = "copy" if args.dry_run else "copied"
        print_json(
            {
                "source_account": args.source_account,
                "destination_account": args.destination_account,
                "dry_run": args.dry_run,
                "volumes": results,
                "total_volumes": len(results),
                "total_files": total_files,
                "total_bytes": total_bytes,
                f"total_{work}_files": sum(item[f"{work}_files"] for item in results),
                f"total_{work}_bytes": sum(item[f"{work}_bytes"] for item in results),
                "total_skipped_bytes": sum(item["skipped_bytes"] for item in results),
                "total_filtered_bytes": sum(item.get("filtered_bytes", 0) for item in results),
                "workers": workers,
            }
        )
        return 2 if blocked else 0
    if not results:
        print(tr("no volumes found in source account"))
        return 0
    if args.dry_run:
        for item in results:
            print_plan(item)
        print(tr("dry run: nothing was changed"))
        return 2 if blocked else 0
    for item in results:
        created = tr(", created destination volume") if item["created_volume"] else ""
        verified = tr(", verified") if item.get("verified") else ""
        print(
            tr(
                "transferred: {source} -> {destination} ({files} files, {size}; copied {copied}, already there "
                "{skipped}{created}{verified})",
                source=item["source_volume"],
                destination=item["destination_volume"],
                files=item["files"],
                size=format_size(item["bytes"]),
                copied=item["copied_files"],
                skipped=item["skipped_files"],
                created=created,
                verified=verified,
            )
        )
        print_scope(item)
    print(
        tr(
            "transfer complete: {volumes} volumes, {files} files, {size}",
            volumes=len(results),
            files=total_files,
            size=format_size(total_bytes),
        )
    )
    print(tr("source volumes were not modified or deleted"))
    return 0


def print_scope(item: dict[str, Any]) -> None:
    if "filtered_files" in item:
        print(tr("  filtered out:   {files} files, {size}", files=item["filtered_files"], size=format_size(item["filtered_bytes"])))
    if item.get("fs_mismatch"):
        print(tr(
            "  VolumeFS v{source} -> v{destination}: the existing destination keeps its version",
            source=item["fs_version"], destination=item["destination_fs_version"],
        ))


def print_plan(item: dict[str, Any]) -> None:
    print(
        tr(
            "plan: {source} -> {destination} ({mode})",
            source=item["source_volume"],
            destination=item["destination_volume"],
            mode=tr("inside Modal") if item["mode"] == "remote" else tr("through this computer"),
        )
    )
    print(tr("  to copy:        {files} files, {size}", files=item["copy_files"], size=format_size(item["copy_bytes"])))
    if item["check_files"]:
        print(tr("  of these, {count} require a content check before replacement", count=item["check_files"]))
    print(
        tr("  already copied: {files} files, {size}", files=item["skipped_files"], size=format_size(item["skipped_bytes"]))
    )
    print_scope(item)
    if item["create_volume"]:
        print(tr("  destination:    the volume will be created"))
    else:
        print(tr("  destination:    the volume exists"))
    if item["mode"] == "local" and item["copy_files"]:
        print(tr("  local staging:  up to {size} at a time", size=format_size(item["staging_bytes"])))
    if item["needs_force"]:
        print(
            tr(
                "  blocked:        the destination has {count} files that modal-multi-account-manager did not copy; --force "
                "would overwrite {conflicts} of them and keep the rest",
                count=item["conflicting_files"] + item["foreign_files"],
                conflicts=item["conflicting_files"],
            )
        )


def cmd_compare(args: argparse.Namespace) -> int:
    manager = build_manager(args)
    report = manager.compare(
        args.source_account,
        args.destination_account,
        source_environment=args.source_env,
        destination_environment=args.dest_env,
        volumes=args.volume,
        destination_volume=args.destination_volume,
        volumes_only=args.volumes_only,
        checksum=args.checksum,
        workers=args.workers,
        include=args.include,
        exclude=args.exclude,
    )
    if args.json:
        print_json(report)
        return 0 if report["ready"] else 1
    source, destination = report["source_account"], report["destination_account"]
    volumes = report["volumes"]

    def described(name: str) -> str:
        size = volumes["source"][name]
        label = f"{name} -> {args.destination_volume}" if args.destination_volume else name
        return tr("{name} ({files} files, {size})", name=label, files=size["files"], size=format_size(size["bytes"]))

    print(tr("volumes:"))
    for name in volumes["missing"]:
        print(tr("  missing in {destination}: {item}", destination=destination, item=described(name)))
    for item in volumes["different"]:
        if item["missing_files"] or item["different_files"]:
            print(
                tr(
                    "  incomplete in {destination}: {item}; {missing} files missing, {different} files of another size",
                    destination=destination,
                    item=described(item["name"]),
                    missing=item["missing_files"],
                    different=item["different_files"],
                )
            )
        if item.get("checksum_mismatches"):
            check = volumes["checksums"][item["name"]]
            print(tr(
                "  {item}: {count} SHA-256 mismatch(es); examples: {paths}",
                item=described(item["name"]), count=check["mismatches"],
                paths=", ".join(repr(path) for path in check["examples"]),
            ))
    for name in volumes["same"]:
        print(tr("  same in both: {item}", item=described(name)))
    for name in volumes["fs_mismatch"]:
        versions = volumes["fs_versions"][name]
        print(tr(
            "  {name}: VolumeFS v{source} -> v{destination}; use a new destination volume to preserve the version",
            name=name, **versions,
        ))
    if not volumes["source"]:
        print(tr("  nothing in {source}", source=source))
    unfinished = [*volumes["missing"], *(item["name"] for item in volumes["different"] if item["name"] not in volumes["fs_mismatch"])]
    if unfinished:
        options = []
        for flag, value in (("--source-env", args.source_env), ("--dest-env", args.dest_env), ("--dest-volume", args.destination_volume)):
            if value is not None:
                options.extend([flag, value])
        for flag, patterns in (("--include", args.include), ("--exclude", args.exclude)):
            for pattern in patterns:
                options.extend([flag, pattern])
        options.append("--verify-full" if args.checksum else "--verify")
        print(
            tr(
                "  copy them with: modal-multi-account-manager transfer {source} {destination} {names}",
                source=shlex.quote(source),
                destination=shlex.quote(destination),
                names=shlex.join([*unfinished, *options]),
            )
        )
    if report["scope"] == "volumes":
        if report["ready"]:
            print(tr("all selected volumes and files match; other resources were not checked"))
            return 0
        print(tr("the selected volumes differ; other resources were not checked"))
        return 1
    hints = {
        "secrets": tr("Modal does not reveal secret values: create them again in {destination}", destination=destination),
        "apps": tr("deploy them from their source code to {destination}", destination=destination),
        "environments": tr("create them in {destination}", destination=destination),
    }
    titles = {"secrets": tr("secrets:"), "apps": tr("deployed apps:"), "environments": tr("environments:")}
    for kind in ("secrets", "apps", "environments"):
        print(titles[kind])
        if report[kind]["missing"]:
            print(
                tr(
                    "  missing in {destination}: {names}",
                    destination=destination,
                    names=", ".join(report[kind]["missing"]),
                )
            )
            print("  " + hints[kind])
        if report[kind]["same"]:
            print(tr("  in both: {names}", names=", ".join(report[kind]["same"])))
        if not report[kind]["missing"] and not report[kind]["same"]:
            print(tr("  nothing in {source}", source=source))
    if report["ready"]:
        print(tr("{destination} has everything {source} has", destination=destination, source=source))
        return 0
    print(tr("{destination} does not have everything {source} has yet", destination=destination, source=source))
    return 1


def cmd_backup(args: argparse.Namespace) -> int:
    manager = build_manager(args)
    backup_id = manager.backup_now(reason=args.reason)
    print(tr("backup: {backup_id}", backup_id=backup_id))
    return 0


def cmd_backups(args: argparse.Namespace) -> int:
    manager = build_manager(args)
    if args.prune:
        if args.keep is None:
            raise AccountManagerError(tr("--prune requires --keep N: how many of the newest backups to keep"))
        confirm_or_fail(tr("delete old encrypted config backups"), args.yes, tr("keep newest {keep}", keep=args.keep))
        with manager.store.lock():
            removed = manager.store.prune_backups(args.keep)
        if args.json:
            print_json({"removed": removed, "kept": args.keep})
        else:
            print(tr("removed backups: {count}", count=len(removed)))
        return 0
    if args.keep is not None:
        raise AccountManagerError(tr("--keep is only used together with --prune"))
    backups = manager.store.list_backups()
    if args.json:
        print_json(backups)
        return 0
    if not backups:
        print(tr("backups: (none)"))
        return 0
    print(tr("backups:"))
    for item in backups:
        if "error" in item:
            print(f"  {item['id']}  ERROR: {item['error']}")
        else:
            print(f"  {item['id']}  {item.get('created_at')}  {item.get('reason')}")
    return 0


def cmd_restore(args: argparse.Namespace) -> int:
    manager = build_manager(args)
    confirm_or_fail(tr("restore encrypted backup over Modal config"), args.yes, args.backup_id)
    pre = manager.restore_backup(args.backup_id)
    print(tr("restored: {backup_id}", backup_id=args.backup_id))
    if pre:
        print(tr("pre-restore backup: {backup_id}", backup_id=pre))
    return 0


def cmd_remove(args: argparse.Namespace) -> int:
    manager = build_manager(args)
    action = tr("remove account snapshot and Modal profile") if args.delete_profile else tr("remove account snapshot")
    confirm_or_fail(action, args.yes, args.alias)
    result = manager.remove_account(args.alias, delete_profile=args.delete_profile)
    print(tr("removed account: {alias} (profile: {profile})", alias=result["alias"], profile=result["modal_profile"]))
    if result["removed_profile"]:
        print(tr("profile removed from Modal config"))
    if result.get("backup_id"):
        print(tr("backup: {backup_id}", backup_id=result["backup_id"]))
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    manager = build_manager(args)
    checks = manager.doctor(fix_permissions=args.fix_permissions, online=args.online)
    worst = 0
    for item in checks:
        if not args.json:
            level = item["level"].upper()
            print(f"{level:5} {item['name']}: {item['message']}")
        if item["level"] == "error":
            worst = 2
        elif item["level"] == "warn" and worst == 0:
            worst = 1
    if args.json:
        print_json({"checks": checks, "ok": worst == 0})
    return worst if args.strict else 0


def add_file_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--include", action="append", default=[], metavar="GLOB",
                        help=tr("select paths or directory trees relative to the volume root (repeatable)"))
    parser.add_argument("--exclude", action="append", default=[], metavar="GLOB",
                        help=tr("exclude matching paths or directory trees; overrides --include (repeatable)"))
    parser.add_argument("--workers", type=int, metavar="N",
                        help=tr("parallel file reads per account, 1-32 (default: 8 local, 16 remote); 1 disables prefetch"))


def make_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="modal-multi-account-manager",
        description=tr("Manage Modal CLI accounts, run commands per account, and copy volumes between accounts."),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--lang",
        choices=LANGUAGES,
        help=tr("message language (default: en, or the {env} environment variable)", env=LANGUAGE_ENV),
    )
    parser.add_argument("--home", help=tr("override the account store directory"))
    parser.add_argument("--config-path", help=tr("override Modal config path (default: MODAL_CONFIG_PATH or ~/.modal.toml)"))
    sub = parser.add_subparsers(dest="command_name", required=True)

    p = sub.add_parser("init", help=tr("create store directories and show paths"))
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("capture", help=tr("capture an existing Modal profile into the encrypted account store"))
    p.add_argument("alias", nargs="?", help=tr("local account alias (default: profile name)"))
    p.add_argument("--profile", help=tr("Modal profile to capture (default: active profile)"))
    p.add_argument("--force", action="store_true", help=tr("rebind an existing alias to another Modal profile"))
    p.set_defaults(func=cmd_capture)

    p = sub.add_parser("add", help=tr("add token credentials without printing or storing them in plaintext"))
    p.add_argument("alias")
    p.add_argument("--profile", help=tr("Modal profile name (default: alias)"))
    p.add_argument("--token-id", help=tr("token id; use '-' for stdin, omit for hidden prompt"))
    p.add_argument("--token-secret", help=tr("token secret; use '-' for stdin, omit for hidden prompt"))
    p.add_argument("--activate", action="store_true", help=tr("activate the profile after writing"))
    p.set_defaults(func=cmd_add)

    p = sub.add_parser("login", help=tr("run modal token new for a named profile, then capture it"))
    p.add_argument("alias")
    p.add_argument("--profile", help=tr("Modal profile name (default: alias)"))
    p.add_argument("--activate", action="store_true", help=tr("switch to the account after successful login"))
    p.add_argument("--expires-in", help=tr("token lifetime passed to modal token new, e.g. 12h/7d/90d"))
    p.set_defaults(func=cmd_login)

    for name in ("switch", "use"):
        p = sub.add_parser(name, help=tr("switch the active Modal profile in one action"))
        p.add_argument("alias")
        p.add_argument("--verify", action="store_true", help=tr("verify the target workspace before switching"))
        p.add_argument(
            "--force-snapshot",
            action="store_true",
            help=tr("overwrite the live profile section from the encrypted snapshot before activating it"),
        )
        p.set_defaults(func=cmd_switch)

    p = sub.add_parser("sync", help=tr("refresh encrypted snapshots from live managed profiles"))
    p.set_defaults(func=cmd_sync)

    p = sub.add_parser("list", help=tr("list managed accounts without secrets"))
    p.add_argument("--json", action="store_true", help=tr("machine-readable output"))
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("current", help=tr("show the active Modal profile"))
    p.add_argument("--json", action="store_true", help=tr("machine-readable output"))
    p.set_defaults(func=cmd_current)

    p = sub.add_parser("exec", help=tr("run a command as an account without globally switching"))
    p.add_argument("alias")
    p.add_argument("--keep-env", action="store_true", help=tr("keep Modal credential overrides (tokens, OAuth, OIDC)"))
    p.add_argument("command", nargs=argparse.REMAINDER)
    p.set_defaults(func=cmd_exec)

    p = sub.add_parser("env", help=tr("print shell commands that select an account in the current shell"))
    p.add_argument("alias")
    p.add_argument("--keep-env", action="store_true", help=tr("do not emit unset commands for credential overrides"))
    p.set_defaults(func=cmd_env)

    p = sub.add_parser("transfer", help=tr("copy Modal volumes or selected files between managed accounts"))
    p.add_argument("source_account", help=tr("managed source account alias"))
    p.add_argument("destination_account", help=tr("managed destination account alias"))
    p.add_argument("volume", nargs="*", help=tr("volumes to copy; omit when using --all-volumes"))
    p.add_argument("--all-volumes", action="store_true", help=tr("copy every volume visible in the source account"))
    p.add_argument("--dest-volume", "--destination-volume", dest="destination_volume", help=tr("destination volume name"))
    add_file_options(p)
    p.add_argument("--force", action="store_true", help=tr("overwrite existing destination files"))
    p.add_argument("--yes", action="store_true", help=tr("confirm remote writes without an interactive prompt"))
    p.add_argument("--json", action="store_true", help=tr("print machine-readable transfer summary"))
    p.add_argument("--verify", action="store_true", help=tr("read copied files back from the destination and compare SHA-256"))
    p.add_argument("--verify-full", action="store_true", help=tr("recheck SHA-256 on both sides, including earlier copies"))
    p.add_argument("--staging-dir", help=tr("directory used as the parent for temporary local transfer data"))
    p.add_argument("--dry-run", action="store_true", help=tr("show what would be copied and change nothing"))
    p.add_argument(
        "--remote",
        action="store_true",
        help=tr("copy inside Modal instead of through this computer; sends the source token to the destination account"),
    )
    p.add_argument(
        "--no-resume",
        action="store_true",
        help=tr("ignore what earlier runs copied and treat every existing destination file as foreign"),
    )
    p.add_argument("--source-env", help=tr("Modal environment in the source account"))
    p.add_argument("--dest-env", "--destination-env", dest="dest_env", help=tr("Modal environment in the destination account"))
    p.set_defaults(func=cmd_transfer)

    p = sub.add_parser("compare", help=tr("show what the source account has that the destination lacks"))
    p.add_argument("source_account", help=tr("managed source account alias"))
    p.add_argument("destination_account", help=tr("managed destination account alias"))
    p.add_argument("volume", nargs="*", help=tr("compare only these volumes; omit to check the whole account"))
    p.add_argument("--dest-volume", "--destination-volume", dest="destination_volume", help=tr("destination volume name"))
    p.add_argument("--volumes-only", action="store_true", help=tr("skip secrets, deployed apps and environments"))
    p.add_argument("--checksum", action="store_true", help=tr("read equal-size files on both sides through this computer and compare SHA-256"))
    add_file_options(p)
    p.add_argument("--json", action="store_true", help=tr("machine-readable output"))
    p.add_argument("--source-env", help=tr("Modal environment in the source account"))
    p.add_argument("--dest-env", "--destination-env", dest="dest_env", help=tr("Modal environment in the destination account"))
    p.set_defaults(func=cmd_compare)

    p = sub.add_parser("backup", help=tr("create an encrypted backup of the whole Modal config"))
    p.add_argument("--reason", default="manual", help=tr("backup reason label"))
    p.set_defaults(func=cmd_backup)

    p = sub.add_parser("backups", help=tr("list or prune encrypted config backups"))
    p.add_argument("--json", action="store_true", help=tr("machine-readable output"))
    p.add_argument("--prune", action="store_true", help=tr("delete the oldest backups (requires --keep)"))
    p.add_argument("--keep", type=int, help=tr("how many newest backups to keep when pruning"))
    p.add_argument("--yes", action="store_true", help=tr("do not ask for confirmation"))
    p.set_defaults(func=cmd_backups)

    p = sub.add_parser("restore", help=tr("restore an encrypted whole-config backup"))
    p.add_argument("backup_id")
    p.add_argument("--yes", action="store_true", help=tr("confirm overwrite"))
    p.set_defaults(func=cmd_restore)

    p = sub.add_parser("remove", help=tr("remove a managed account snapshot"))
    p.add_argument("alias")
    p.add_argument("--delete-profile", action="store_true", help=tr("also remove the inactive profile from Modal config"))
    p.add_argument("--yes", action="store_true", help=tr("confirm deletion"))
    p.set_defaults(func=cmd_remove)

    p = sub.add_parser("doctor", help=tr("validate config/store state and permissions"))
    p.add_argument("--fix-permissions", action="store_true", help=tr("chmod Modal config to 0600 if needed"))
    p.add_argument("--strict", action="store_true", help=tr("return non-zero on warnings/errors"))
    p.add_argument(
        "--online",
        action="store_true",
        help=tr("also ask Modal whether each account's credentials work and which workspace they belong to"),
    )
    p.add_argument("--json", action="store_true", help=tr("machine-readable output"))
    p.set_defaults(func=cmd_doctor)

    return parser


def _language_option(arguments: Sequence[str]) -> str | None:
    """Value of the global ``--lang`` option, read before the parser is built so that help is translated too."""

    takes_value = ("--lang", "--home", "--config-path")
    value: str | None = None
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        if argument == "--" or not argument.startswith("-"):
            break
        name, separator, inline = argument.partition("=")
        if name == "--lang":
            value = inline if separator else (arguments[index + 1] if index + 1 < len(arguments) else None)
        index += 1 if separator or name not in takes_value else 2
    return value if value in LANGUAGES else None


def main(argv: Sequence[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    try:
        set_language(resolve_language(_language_option(arguments)))
    except AccountManagerError as exc:
        print(tr("modal-multi-account-manager: error: {message}", message=exc), file=sys.stderr)
        return 2
    if os.name != "posix":
        print(tr("modal-multi-account-manager: error: {message}", message=tr("currently supported only on POSIX systems")), file=sys.stderr)
        return 2
    parser = make_parser()
    args = parser.parse_args(arguments)

    def terminate(signum: int, _frame: Any) -> None:
        raise SystemExit(128 + signum)

    previous: dict[int, Any] = {}
    try:
        for signum in (signal.SIGTERM, signal.SIGHUP):
            previous[signum] = signal.signal(signum, terminate)
    except ValueError:
        pass
    try:
        return _run(args)
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def _run(args: argparse.Namespace) -> int:
    try:
        return int(args.func(args) or 0)
    except ExternalCommandError as exc:
        print(tr("modal-multi-account-manager: error: {message}", message=exc), file=sys.stderr)
        return exc.exit_code
    except AccountManagerError as exc:
        print(tr("modal-multi-account-manager: error: {message}", message=exc), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print(tr("modal-multi-account-manager: interrupted"), file=sys.stderr)
        return 130
    except BrokenPipeError:
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
        return 141


if __name__ == "__main__":
    raise SystemExit(main())
