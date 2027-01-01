"""Contract with the real Modal CLI, checked offline.

These tests run the installed ``modal`` binary against a temporary config file and never contact
Modal. They fail when a Modal release changes something modal-multi-account-manager relies on: the config file
format, the meaning of ``active``, the environment variables that select or override an account,
or the commands and flags used for volume transfer and login.

They are skipped when ``modal`` is not installed, unless ``MODAL_MULTI_ACCOUNT_MANAGER_REQUIRE_MODAL=1``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from modal_multi_account_manager.core import ModalMultiAccountManager
from modal_multi_account_manager.isolation import (
    CREDENTIAL_ENV_VARS,
    ISOLATION_ENV_VARS,
    TRANSPORT_ENV_VARS,
)
from modal_multi_account_manager.modal_cli import MINIMUM_VERSION, ModalCli
from modal_multi_account_manager.modal_sdk import SCRIPTS

from .conftest import read_toml

pytestmark = pytest.mark.contract

MODAL = shutil.which("modal")
ALPHA = ("ak-contractAAAA1111", "as-contractBBBB2222")
BETA = ("ak-contractCCCC3333", "as-contractDDDD4444")

# Settings printed by `modal config show` that neither select an account nor redirect its traffic.
# A setting Modal adds later is not in any list, which fails the classification test below on purpose.
ACCOUNT_NEUTRAL_SETTINGS = {
    "allow_pickle",  # Modal 1.7
    "async_warnings",
    "build_validation",
    "default_cloud",
    "dev_suffix",
    "force_build",
    "ignore_cache",
    "image_builder_version",
    "log_format",
    "log_pattern",
    "loglevel",
    "logs_timeout",
    "max_throttle_wait",
    "payload_format",
    "sandbox_channel_idle_timeout",
    "sandbox_v2",
    "serve_timeout",
    "traceback",
    "volume_block_read_timeout",
}


@pytest.fixture(autouse=True)
def real_modal(monkeypatch, tmp_path: Path) -> str:
    if MODAL is None:
        if os.environ.get("MODAL_MULTI_ACCOUNT_MANAGER_REQUIRE_MODAL") == "1":
            pytest.fail("MODAL_MULTI_ACCOUNT_MANAGER_REQUIRE_MODAL=1 but the modal CLI is not installed")
        pytest.skip("the modal CLI is not installed")
    for name in (*CREDENTIAL_ENV_VARS, *ISOLATION_ENV_VARS, "MODAL_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("MODAL_CONFIG_PATH", str(tmp_path / ".modal.toml"))
    monkeypatch.setenv("HOME", str(tmp_path))
    return MODAL


def modal(*args: str, env: dict[str, str] | None = None) -> str:
    assert MODAL is not None
    completed = subprocess.run(
        [MODAL, *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout
    return completed.stdout


def modal_settings(env: dict[str, str] | None = None) -> dict:
    return json.loads(modal("config", "show", env=env))


def modal_sets_token(profile: str, token: tuple[str, str], *, activate: bool) -> None:
    modal(
        "token",
        "set",
        "--token-id",
        token[0],
        "--token-secret",
        token[1],
        "--profile",
        profile,
        "--no-verify",
        "--activate" if activate else "--no-activate",
    )


def test_version_output_is_parsed():
    version = ModalCli.read_version(MODAL)
    assert version is not None and version >= MINIMUM_VERSION


def test_config_written_by_modal_is_captured(manager: ModalMultiAccountManager):
    modal_sets_token("alpha", ALPHA, activate=True)
    modal_sets_token("beta", BETA, activate=False)

    assert read_toml(manager.config_path) == {
        "alpha": {"token_id": ALPHA[0], "token_secret": ALPHA[1], "active": True},
        "beta": {"token_id": BETA[0], "token_secret": BETA[1]},
    }
    manager.capture("alpha", profile="alpha")
    manager.capture("beta", profile="beta")
    assert manager.current_status()["active_profile"] == "alpha" == modal("profile", "current").strip()
    assert manager.store.load_account("beta")["section"] == {"token_id": BETA[0], "token_secret": BETA[1]}


def test_modal_follows_a_manager_switch_and_manager_follows_modal(manager: ModalMultiAccountManager):
    manager.add_token_account("alpha", profile=None, token_id=ALPHA[0], token_secret=ALPHA[1], activate=True)
    manager.add_token_account("beta", profile=None, token_id=BETA[0], token_secret=BETA[1])
    assert modal("profile", "current").strip() == "alpha"
    assert modal_settings()["token_id"] == ALPHA[0]

    manager.switch("beta")
    assert modal("profile", "current").strip() == "beta"
    assert modal_settings()["token_id"] == BETA[0]

    modal("profile", "activate", "alpha")
    assert manager.current_status()["active_profile"] == "alpha"
    assert manager.switch("alpha").changed is False
    checks = {check["name"]: check for check in manager.doctor()}
    assert checks["active-profile"] == {"level": "ok", "name": "active-profile", "message": "active profile: alpha"}
    assert checks["modal-sdk"]["level"] == "ok"


def test_exec_environment_pins_the_account_against_inherited_overrides(manager: ModalMultiAccountManager, monkeypatch):
    manager.add_token_account("alpha", profile=None, token_id=ALPHA[0], token_secret=ALPHA[1], activate=True)
    manager.add_token_account("beta", profile=None, token_id=BETA[0], token_secret=BETA[1])
    defaults = modal_settings()

    hostile = {
        "MODAL_PROFILE": "beta",
        "MODAL_TOKEN_ID": "ak-hostile",
        "MODAL_TOKEN_SECRET": "as-hostile",
        "MODAL_ENVIRONMENT": "hostile-environment",
        "MODAL_SERVER_URL": "https://hostile.example",
        "MODAL_ACCESS_TOKEN": "unrelated-access",
        "MODAL_OIDC_TOKEN_FILE": "/unrelated/identity",
        "MODAL_OIDC_TRUST_ID": "unrelated-trust",
        "MODAL_EXTRA_CA_CERT_FILE": "/unrelated/cert",
        "MODAL_EXTRA_CA_CERT_DIR": "/unrelated/directory",
    }
    for name, value in hostile.items():
        monkeypatch.setenv(name, value)
    unprotected = modal_settings()
    assert unprotected["token_id"] == "ak-hostile" and unprotected["server_url"] == "https://hostile.example"

    pinned = modal_settings(env=manager.build_exec_environment("alpha"))
    assert pinned["token_id"] == ALPHA[0]
    assert pinned["server_url"] == defaults["server_url"]
    assert pinned["environment"] is None
    for key in ("access_token", "oidc_token_file", "oidc_trust_id", "extra_ca_cert_file", "extra_ca_cert_dir"):
        assert pinned.get(key) == defaults.get(key)

    assert modal_settings(env=manager.build_exec_environment("beta"))["token_id"] == BETA[0]


def test_every_modal_setting_is_classified():
    settings = set(modal_settings())
    credentials = {name.removeprefix("MODAL_").lower() for name in CREDENTIAL_ENV_VARS}
    transport = {name.removeprefix("MODAL_").lower() for name in TRANSPORT_ENV_VARS}

    # Modal 1.7 dropped oauth_client_secret; the settings every supported release has must stay.
    assert {"token_id", "token_secret", "oauth_refresh_token", "oauth_client_id"} <= settings & credentials
    assert {"environment", "server_url"} <= settings & transport
    unknown = settings - credentials - transport - ACCOUNT_NEUTRAL_SETTINGS
    assert unknown == set(), (
        "Modal has settings modal-multi-account-manager does not know. Decide for each whether `exec` must strip its "
        "MODAL_* variable (isolation.py) or whether it is account-neutral (this test)."
    )


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        (("token", "new"), ("--no-activate", "--expires-in")),
        (("token", "info"), ()),
        (("secret", "list"), ("--json", "-e, --env")),
        (("app", "list"), ("--json", "-e, --env")),
        (("environment", "list"), ("--json",)),
    ],
)
def test_commands_and_flags_used_by_modal_multi_account_manager_exist(command, expected):
    usage = modal(*command, "--help")
    assert [flag for flag in expected if flag not in usage] == []


SDK_SURFACE = """
import inspect, json, modal
from modal.volume import FileEntry, FileEntryType

def parameters(function):
    return sorted(inspect.signature(function).parameters)

print(json.dumps({
    "version": modal.__version__,
    "from_name": parameters(modal.Volume.from_name),
    "listdir": parameters(modal.Volume.listdir),
    "read_file": parameters(modal.Volume.read_file),
    "read_file_into_fileobj": parameters(modal.Volume.read_file_into_fileobj),
    "batch_upload": parameters(modal.Volume.batch_upload),
    "commit": callable(modal.Volume.commit),
    "create": parameters(modal.Volume.objects.create),
    "list": parameters(modal.Volume.objects.list),
    "from_credentials": parameters(modal.Client.from_credentials),
    "from_dict": callable(modal.Secret.from_dict),
    "is_local": modal.is_local(),
    "enable_output": callable(modal.enable_output),
    "function": parameters(modal.App.function),
    "run": parameters(modal.App.run),
    "entry_fields": sorted(FileEntry.__dataclass_fields__),
    "entry_types": sorted(member.name for member in FileEntryType),
}))
"""


def test_sdk_has_everything_the_volume_helpers_call(manager: ModalMultiAccountManager):
    python = manager.sdk.python()
    completed = subprocess.run([python, "-c", SDK_SURFACE], capture_output=True, text=True, timeout=120, check=False)
    assert completed.returncode == 0, completed.stderr[-2000:]
    surface = json.loads(completed.stdout.strip().splitlines()[-1])

    assert ModalCli.read_version(MODAL) == tuple(int(part) for part in surface["version"].split(".")[:3])
    assert {"name", "environment_name", "client"} <= set(surface["from_name"])
    assert {"path", "recursive"} <= set(surface["listdir"])
    assert "path" in surface["read_file"]
    assert {"path", "fileobj", "progress_cb"} <= set(surface["read_file_into_fileobj"])
    assert "force" in surface["batch_upload"]
    assert {"name", "version", "environment_name"} <= set(surface["create"])
    assert "environment_name" in surface["list"]
    assert {"token_id", "token_secret"} <= set(surface["from_credentials"])
    assert {"volumes", "secrets", "timeout", "cpu", "memory"} <= set(surface["function"])
    assert "environment_name" in surface["run"]
    assert surface["entry_fields"] == ["mtime", "path", "size", "type"]
    assert {"FILE", "DIRECTORY", "SYMLINK", "FIFO", "SOCKET"} <= set(surface["entry_types"])
    assert surface["commit"] and surface["from_dict"] and surface["enable_output"] and surface["is_local"] is True


def test_helper_answers_under_the_interpreter_of_the_modal_cli(manager: ModalMultiAccountManager):
    manager.add_token_account("alpha", profile=None, token_id=ALPHA[0], token_secret=ALPHA[1], activate=True)

    info = manager.sdk.info("alpha")

    assert info["protocol"] == 1
    assert ModalCli.read_version(MODAL) == tuple(int(part) for part in info["modal_version"].split(".")[:3])
    with manager.sdk.session():
        assert manager.sdk.info("alpha") == info
        assert manager.sdk.info("alpha") == info


def test_remote_copy_function_is_accepted_by_the_sdk(manager: ModalMultiAccountManager):
    """The container side of remote_copy.py: importing it must define the app and its function."""

    code = (
        "import runpy, sys; module = runpy.run_path(sys.argv[1], run_name='remote_copy');"
        "function = module['copy_files']; print(type(function).__name__, hasattr(function, 'remote_gen'))"
    )
    completed = subprocess.run(
        [manager.sdk.python(), "-c", code, str(SCRIPTS / "remote_copy.py")],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr[-2000:]
    assert completed.stdout.split() == ["Function", "True"]
