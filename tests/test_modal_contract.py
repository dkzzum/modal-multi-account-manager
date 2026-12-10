"""Contract with the real Modal CLI, checked offline.

These tests run the installed ``modal`` binary against a temporary config file and never contact
Modal. They fail when a Modal release changes something modal-cockpit relies on: the config file
format, the meaning of ``active``, the environment variables that select or override an account,
or the commands and flags used for volume transfer and login.

They are skipped when ``modal`` is not installed, unless ``MODAL_COCKPIT_REQUIRE_MODAL=1``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from modal_cockpit.core import ModalCockpit
from modal_cockpit.isolation import (
    CREDENTIAL_ENV_VARS,
    ISOLATION_ENV_VARS,
    TRANSPORT_ENV_VARS,
)
from modal_cockpit.modal_cli import MINIMUM_VERSION, ModalCli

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
        if os.environ.get("MODAL_COCKPIT_REQUIRE_MODAL") == "1":
            pytest.fail("MODAL_COCKPIT_REQUIRE_MODAL=1 but the modal CLI is not installed")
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


def test_config_written_by_modal_is_captured(cockpit: ModalCockpit):
    modal_sets_token("alpha", ALPHA, activate=True)
    modal_sets_token("beta", BETA, activate=False)

    assert read_toml(cockpit.config_path) == {
        "alpha": {"token_id": ALPHA[0], "token_secret": ALPHA[1], "active": True},
        "beta": {"token_id": BETA[0], "token_secret": BETA[1]},
    }
    cockpit.capture("alpha", profile="alpha")
    cockpit.capture("beta", profile="beta")
    assert cockpit.current_status()["active_profile"] == "alpha" == modal("profile", "current").strip()
    assert cockpit.store.load_account("beta")["section"] == {"token_id": BETA[0], "token_secret": BETA[1]}


def test_modal_follows_a_cockpit_switch_and_cockpit_follows_modal(cockpit: ModalCockpit):
    cockpit.add_token_account("alpha", profile=None, token_id=ALPHA[0], token_secret=ALPHA[1], activate=True)
    cockpit.add_token_account("beta", profile=None, token_id=BETA[0], token_secret=BETA[1])
    assert modal("profile", "current").strip() == "alpha"
    assert modal_settings()["token_id"] == ALPHA[0]

    cockpit.switch("beta")
    assert modal("profile", "current").strip() == "beta"
    assert modal_settings()["token_id"] == BETA[0]

    modal("profile", "activate", "alpha")
    assert cockpit.current_status()["active_profile"] == "alpha"
    assert cockpit.switch("alpha").changed is False
    assert cockpit.doctor()[3] == {"level": "ok", "name": "active-profile", "message": "active profile: alpha"}


def test_exec_environment_pins_the_account_against_inherited_overrides(cockpit: ModalCockpit, monkeypatch):
    cockpit.add_token_account("alpha", profile=None, token_id=ALPHA[0], token_secret=ALPHA[1], activate=True)
    cockpit.add_token_account("beta", profile=None, token_id=BETA[0], token_secret=BETA[1])
    defaults = modal_settings()

    hostile = {
        "MODAL_PROFILE": "beta",
        "MODAL_TOKEN_ID": "ak-hostile",
        "MODAL_TOKEN_SECRET": "as-hostile",
        "MODAL_ENVIRONMENT": "hostile-environment",
        "MODAL_SERVER_URL": "https://hostile.example",
    }
    for name, value in hostile.items():
        monkeypatch.setenv(name, value)
    unprotected = modal_settings()
    assert unprotected["token_id"] == "ak-hostile" and unprotected["server_url"] == "https://hostile.example"

    pinned = modal_settings(env=cockpit.build_exec_environment("alpha"))
    assert pinned["token_id"] == ALPHA[0]
    assert pinned["server_url"] == defaults["server_url"]
    assert pinned["environment"] is None

    assert modal_settings(env=cockpit.build_exec_environment("beta"))["token_id"] == BETA[0]


def test_every_modal_setting_is_classified():
    settings = set(modal_settings())
    credentials = {name.removeprefix("MODAL_").lower() for name in CREDENTIAL_ENV_VARS}
    transport = {name.removeprefix("MODAL_").lower() for name in TRANSPORT_ENV_VARS}

    # Modal 1.7 dropped oauth_client_secret; the settings every supported release has must stay.
    assert {"token_id", "token_secret", "oauth_refresh_token", "oauth_client_id"} <= settings & credentials
    assert {"environment", "server_url"} <= settings & transport
    unknown = settings - credentials - transport - ACCOUNT_NEUTRAL_SETTINGS
    assert unknown == set(), (
        "Modal has settings modal-cockpit does not know. Decide for each whether `exec` must strip its "
        "MODAL_* variable (isolation.py) or whether it is account-neutral (this test)."
    )


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        (("volume", "list"), ("--json", "-e, --env")),
        (("volume", "ls"), ("--json", "-e, --env", "VOLUME_NAME", "[PATH]")),
        (("volume", "get"), ("-e, --env", "VOLUME_NAME", "REMOTE_PATH", "[LOCAL_DESTINATION]")),
        (("volume", "put"), ("-f, --force", "-e, --env", "VOLUME_NAME", "LOCAL_PATH", "[REMOTE_PATH]")),
        (("volume", "create"), ("-e, --env", "NAME")),
        (("token", "new"), ("--no-activate", "--expires-in")),
        (("token", "info"), ()),
    ],
)
def test_commands_and_flags_used_by_modal_cockpit_exist(command, expected):
    usage = modal(*command, "--help")
    assert [flag for flag in expected if flag not in usage] == []
