from __future__ import annotations

import io
import subprocess
import sys
from pathlib import Path

import pytest

from modal_multi_account_manager.cli import confirm_or_fail, main
from modal_multi_account_manager.core import ModalMultiAccountManager

from .conftest import read_toml


def base_args(tmp_path: Path) -> list[str]:
    return ["--home", str(tmp_path / "store"), "--config-path", str(tmp_path / ".modal.toml")]


def test_cli_add_list_current_switch_never_prints_secrets(tmp_path: Path, capsys):
    args = base_args(tmp_path)
    assert main(args + ["add", "alpha", "--token-id", "ak-alpha", "--token-secret", "as-alpha", "--activate"]) == 0
    assert main(args + ["add", "beta", "--token-id", "ak-beta", "--token-secret", "as-beta"]) == 0
    assert main(args + ["list"]) == 0
    assert main(args + ["switch", "beta"]) == 0
    assert main(args + ["current"]) == 0

    output = capsys.readouterr().out
    assert "as-alpha" not in output
    assert "as-beta" not in output
    assert "ak-alpha" not in output
    assert "ak-beta" not in output
    assert "active profile: beta" in output
    data = read_toml(tmp_path / ".modal.toml")
    assert data["beta"]["active"] is True


def test_cli_backup_and_restore_requires_yes(tmp_path: Path, capsys):
    args = base_args(tmp_path)
    assert main(args + ["add", "alpha", "--token-id", "ak-alpha", "--token-secret", "as-alpha", "--activate"]) == 0
    assert main(args + ["backup", "--reason", "cli test"]) == 0
    backup_line = [line for line in capsys.readouterr().out.splitlines() if line.startswith("backup: ")][-1]
    backup_id = backup_line.removeprefix("backup: ")

    assert main(args + ["restore", backup_id]) == 2
    assert main(args + ["restore", backup_id, "--yes"]) == 0


def test_cli_env_emits_only_profile_metadata(tmp_path: Path, capsys):
    args = base_args(tmp_path)
    assert main(args + ["add", "alpha", "--token-id", "ak-alpha", "--token-secret", "as-alpha", "--activate"]) == 0
    capsys.readouterr()
    assert main(args + ["env", "alpha"]) == 0
    output = capsys.readouterr().out
    assert "MODAL_PROFILE=alpha" in output
    assert "MODAL_CONFIG_PATH=" in output
    assert "unset MODAL_ENVIRONMENT" in output
    assert "unset MODAL_SERVER_URL" in output
    assert "ak-alpha" not in output
    assert "as-alpha" not in output


def test_cli_version(capsys):
    try:
        main(["--version"])
    except SystemExit as exc:
        assert exc.code == 0
    output = capsys.readouterr().out
    assert output.startswith("modal-multi-account-manager ")


def test_cli_transfer_requires_confirmation(tmp_path: Path):
    args = base_args(tmp_path)
    assert main(args + ["transfer", "alpha", "beta", "data"]) == 2


def test_confirmation_prompt_goes_to_stderr(monkeypatch, capsys):
    class TtyInput(io.StringIO):
        def isatty(self):
            return True

    monkeypatch.setattr(sys, "stdin", TtyInput("yes\n"))

    confirm_or_fail("test action", False, "subject")

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "test action" in captured.err


def test_exec_keep_env_after_alias_is_parsed(monkeypatch, tmp_path: Path):
    captured = {}

    def fake_exec(self, alias, command, *, keep_credential_env=False):
        captured.update(alias=alias, command=command, keep_credential_env=keep_credential_env)
        return 0

    monkeypatch.setattr(ModalMultiAccountManager, "exec", fake_exec)
    rc = main(base_args(tmp_path) + ["exec", "alpha", "--keep-env", "--", "modal", "app", "list"])

    assert rc == 0
    assert captured["keep_credential_env"] is True
    assert captured["command"] == ["modal", "app", "list"]


def test_doctor_json_is_machine_readable(tmp_path, capsys):
    import json as json_module

    from modal_multi_account_manager.cli import main

    rc = main(["--home", str(tmp_path / "store"), "--config-path", str(tmp_path / ".modal.toml"), "doctor", "--json"])
    payload = json_module.loads(capsys.readouterr().out)
    assert rc == 0
    assert {"checks", "ok"} <= set(payload)
    assert all({"level", "name", "message"} <= set(item) for item in payload["checks"])


def _cli_env(tmp_path, **extra):
    import os as os_module

    env = {key: value for key, value in os_module.environ.items() if not key.startswith("MODAL_")}
    env.update(HOME=str(tmp_path / "home"), PYTHONPATH=str(Path(__file__).resolve().parents[1]))
    env.update(extra)
    return env


def _cli(tmp_path, *args):
    import sys as sys_module

    return [
        sys_module.executable, "-m", "modal_multi_account_manager",
        "--home", str(tmp_path / "store"), "--config-path", str(tmp_path / ".modal.toml"), *args,
    ]


def _seed_cli_account(tmp_path):
    import subprocess as subprocess_module

    (tmp_path / "home").mkdir(exist_ok=True)
    subprocess_module.run(
        _cli(tmp_path, "add", "alpha", "--token-id", "ak-alpha-secret", "--token-secret", "-", "--activate"),
        input="as-alpha-secret\n", text=True, env=_cli_env(tmp_path), check=True, capture_output=True,
    )


def test_exec_exit_codes_for_missing_and_non_executable_commands(tmp_path):
    import subprocess as subprocess_module

    _seed_cli_account(tmp_path)
    missing = subprocess_module.run(
        _cli(tmp_path, "exec", "alpha", "--", "definitely-not-a-command-xyz"),
        env=_cli_env(tmp_path), capture_output=True, text=True, check=False,
    )
    script = tmp_path / "not-executable.sh"
    script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    script.chmod(0o644)
    denied = subprocess_module.run(
        _cli(tmp_path, "exec", "alpha", "--", str(script)), env=_cli_env(tmp_path), capture_output=True, text=True, check=False
    )
    assert (missing.returncode, denied.returncode) == (127, 126)
    assert "Traceback" not in missing.stderr + denied.stderr


def _start_trapping_child(tmp_path, signum_name, exit_code):
    import subprocess as subprocess_module
    import sys as sys_module

    child = tmp_path / "child.py"
    child.write_text(
        "import signal, sys, time\n"
        f"signal.signal(signal.{signum_name}, lambda *a: sys.exit({exit_code}))\n"
        "print('ready', flush=True)\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    process = subprocess_module.Popen(
        _cli(tmp_path, "exec", "alpha", "--", sys_module.executable, str(child)),
        env=_cli_env(tmp_path), stdout=subprocess_module.PIPE, stderr=subprocess_module.PIPE, text=True,
        start_new_session=True,
    )
    assert process.stdout.readline().strip() == "ready"
    return process


def test_exec_ctrl_c_lets_child_shut_down_gracefully(tmp_path):
    import os as os_module
    import signal as signal_module

    _seed_cli_account(tmp_path)
    process = _start_trapping_child(tmp_path, "SIGINT", 42)
    os_module.killpg(process.pid, signal_module.SIGINT)
    assert process.wait(timeout=20) == 42


def test_exec_forwards_sigterm_sent_only_to_manager(tmp_path):
    import signal as signal_module

    _seed_cli_account(tmp_path)
    process = _start_trapping_child(tmp_path, "SIGTERM", 43)
    process.send_signal(signal_module.SIGTERM)
    assert process.wait(timeout=20) == 43


def test_exec_and_env_strip_modal_container_runtime_variables(tmp_path):
    import subprocess as subprocess_module
    import sys as sys_module

    _seed_cli_account(tmp_path)
    runtime = {"MODAL_TASK_ID": "ta-1", "MODAL_SYNC_ENTRYPOINT": "x", "MODAL_WORKER_ID": "w"}
    result = subprocess_module.run(
        _cli(tmp_path, "exec", "alpha", "--", sys_module.executable, "-c",
             "import os; print(sorted(k for k in os.environ if k in ('MODAL_TASK_ID','MODAL_SYNC_ENTRYPOINT','MODAL_WORKER_ID')))"),
        env=_cli_env(tmp_path, **runtime), capture_output=True, text=True, check=True,
    )
    shell = subprocess_module.run(
        _cli(tmp_path, "env", "alpha"), env=_cli_env(tmp_path), capture_output=True, text=True, check=True
    )
    assert result.stdout.strip() == "[]"
    assert {"unset MODAL_TASK_ID", "unset MODAL_SYNC_ENTRYPOINT"} <= set(shell.stdout.splitlines())


def test_current_json_reports_broken_config_as_json(tmp_path):
    import json as json_module
    import subprocess as subprocess_module

    (tmp_path / "home").mkdir()
    (tmp_path / ".modal.toml").write_text("[[[broken", encoding="utf-8")
    result = subprocess_module.run(_cli(tmp_path, "current", "--json"), env=_cli_env(tmp_path), capture_output=True, text=True, check=False
    )
    assert result.returncode == 2
    assert "error" in json_module.loads(result.stdout)


def test_closed_stdout_pipe_does_not_print_traceback(tmp_path):
    import subprocess as subprocess_module

    _seed_cli_account(tmp_path)
    process = subprocess_module.Popen(
        _cli(tmp_path, "list"), env=_cli_env(tmp_path), stdout=subprocess_module.PIPE, stderr=subprocess_module.PIPE
    )
    process.stdout.close()
    stderr = process.stderr.read().decode()
    process.wait(timeout=20)
    assert "Traceback" not in stderr


_COUNTING_CHILD = (
    "import pathlib, signal, sys, time\n"
    "count = 0\n"
    "def handler(*args):\n"
    "    global count\n"
    "    count += 1\n"
    "signal.signal(signal.SIGINT, handler)\n"
    "print('ready', flush=True)\n"
    "deadline = time.time() + 30\n"
    "while count == 0 and time.time() < deadline:\n"
    "    time.sleep(0.02)\n"
    "time.sleep(1.5)\n"
    "pathlib.Path(sys.argv[1]).write_text(str(count))\n"
    "sys.exit(42)\n"
)


def _counting_command(tmp_path, counter):
    import sys as sys_module

    child = tmp_path / "counting_child.py"
    child.write_text(_COUNTING_CHILD, encoding="utf-8")
    return _cli(tmp_path, "exec", "alpha", "--", sys_module.executable, str(child), str(counter))


@pytest.mark.parametrize("target", ["process", "group"])
def test_exec_delivers_sigint_exactly_once_without_terminal(tmp_path, target):
    import os as os_module
    import signal as signal_module
    import subprocess as subprocess_module

    _seed_cli_account(tmp_path)
    counter = tmp_path / "count.txt"
    process = subprocess_module.Popen(
        _counting_command(tmp_path, counter), env=_cli_env(tmp_path), stdout=subprocess_module.PIPE, start_new_session=True
    )
    assert process.stdout.readline().strip() == b"ready"
    if target == "group":
        os_module.killpg(process.pid, signal_module.SIGINT)
    else:
        process.send_signal(signal_module.SIGINT)
    assert process.wait(timeout=30) == 42
    assert counter.read_text() == "1"


@pytest.mark.parametrize("target", ["process", "group"])
def test_signal_while_popen_has_not_returned_yet(tmp_path, target):
    """The command may already be handling signals before the parent gets its Popen object."""

    _seed_cli_account(tmp_path)
    counter = tmp_path / "count.txt"
    args = _counting_command(tmp_path, counter)[3:]
    launcher = """
import os, signal, subprocess, sys
from modal_multi_account_manager.cli import main
spawn = subprocess.Popen
def start(command, **kwargs):
    if command[-1] != sys.argv[-1]:
        return spawn(command, **kwargs)
    proc = spawn(command, stdout=subprocess.PIPE, **kwargs)
    try:
        assert proc.stdout.readline() == b'ready\\n'
        send = os.killpg if sys.argv[1] == 'group' else os.kill
        send(os.getpid(), signal.SIGINT)
        return proc
    except BaseException:
        proc.terminate()
        proc.wait()
        raise
subprocess.Popen = start
sys.exit(main(sys.argv[2:]))
"""
    result = subprocess.run(
        [sys.executable, "-c", launcher, target, *args], start_new_session=True,
        env=_cli_env(tmp_path), capture_output=True, timeout=15, check=False,
    )
    assert result.returncode == 42
    assert counter.read_text() == "1"


def test_exec_delivers_terminal_ctrl_c_exactly_once(tmp_path):
    import os as os_module
    import pty
    import select

    _seed_cli_account(tmp_path)
    counter = tmp_path / "count.txt"
    command = _counting_command(tmp_path, counter)
    pid, master = pty.fork()
    if pid == 0:
        os_module.execve(command[0], command, _cli_env(tmp_path))
    output = b""
    while b"ready" not in output and select.select([master], [], [], 20)[0]:
        output += os_module.read(master, 1024)
    os_module.write(master, b"\x03")
    _, status = os_module.waitpid(pid, 0)
    os_module.close(master)
    assert os_module.waitstatus_to_exitcode(status) == 42
    assert counter.read_text() == "1"


def test_backups_prune_keeps_newest_and_requires_confirmation(tmp_path, capsys):
    from modal_multi_account_manager.cli import main

    base = ["--home", str(tmp_path / "store"), "--config-path", str(tmp_path / ".modal.toml")]
    (tmp_path / ".modal.toml").write_text('[alpha]\ntoken_id = "ak-a"\ntoken_secret = "as-a"\nactive = true\n', encoding="utf-8")
    for _ in range(5):
        assert main(base + ["backup"]) == 0
    backups_dir = tmp_path / "store" / "backups"
    newest = sorted(path.name for path in backups_dir.glob("*.mcbackup"))[-2:]

    assert main(base + ["backups", "--prune"]) == 2
    assert main(base + ["backups", "--prune", "--keep", "2"]) == 2
    assert len(list(backups_dir.glob("*.mcbackup"))) == 5
    assert main(base + ["backups", "--prune", "--keep", "2", "--yes"]) == 0
    assert sorted(path.name for path in backups_dir.glob("*.mcbackup")) == newest
    capsys.readouterr()
