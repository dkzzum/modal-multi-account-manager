from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from modal_multi_account_manager.core import ModalMultiAccountManager
from modal_multi_account_manager.errors import (
    AccountManagerError,
    ConfigError,
    CryptoError,
    ExternalCommandError,
    StoreError,
)
from modal_multi_account_manager.paths import default_store_home

from .conftest import read_toml


def test_default_store_reuses_existing_installation(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("MODAL_COCKPIT_HOME", raising=False)
    monkeypatch.delenv("MODAL_MULTI_ACCOUNT_MANAGER_HOME", raising=False)
    current = tmp_path / ".modal-multi-account-manager"
    legacy = tmp_path / ".modal-cockpit"
    assert default_store_home() == current

    legacy.mkdir()
    assert default_store_home() == legacy

    current.mkdir()
    assert default_store_home() == current

    monkeypatch.setenv("MODAL_COCKPIT_HOME", str(tmp_path / "old-custom"))
    assert default_store_home() == tmp_path / "old-custom"

    monkeypatch.setenv("MODAL_MULTI_ACCOUNT_MANAGER_HOME", str(tmp_path / "new-custom"))
    assert default_store_home() == tmp_path / "new-custom"


def test_add_switch_and_encrypted_at_rest(manager, tmp_path: Path):
    manager.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    manager.add_token_account("beta", profile=None, token_id="ak-beta", token_secret="as-beta")

    data = read_toml(tmp_path / ".modal.toml")
    assert data["alpha"]["active"] is True
    assert "active" not in data["beta"]

    result = manager.switch("beta")
    assert result.changed is True
    assert result.backup_id is not None

    data = read_toml(tmp_path / ".modal.toml")
    assert data["beta"]["active"] is True
    assert "active" not in data["alpha"]
    assert data["alpha"]["token_id"] == "ak-alpha"
    assert data["alpha"]["token_secret"] == "as-alpha"

    mode = stat.S_IMODE((tmp_path / ".modal.toml").stat().st_mode)
    assert mode == 0o600

    encrypted_account = manager.store.account_path("beta").read_text(encoding="utf-8")
    assert "as-beta" not in encrypted_account
    assert '"ciphertext"' in encrypted_account

    backup_files = list((tmp_path / "store" / "backups").glob("*.mcbackup"))
    assert backup_files
    for path in backup_files:
        content = path.read_text(encoding="utf-8")
        assert '"ciphertext"' in content
        assert "as-alpha" not in content
        assert "as-beta" not in content


def test_capture_and_switch_preserve_comments_and_settings(manager, tmp_path: Path):
    original = textwrap.dedent(
        '''\
        # top-level comment
        [alpha]
        token_id = "ak-alpha" # inline comment
        token_secret = "as-alpha"
        loglevel = "DEBUG"
        active = true

        # beta comment
        [beta]
        token_id = "ak-beta"
        token_secret = "as-beta"
        logs_timeout = 30
        '''
    )
    config_path = tmp_path / ".modal.toml"
    config_path.write_text(original, encoding="utf-8")

    manager.capture("alpha", profile="alpha")
    manager.capture("beta", profile="beta")
    manager.switch("beta")

    switched = config_path.read_text(encoding="utf-8")
    assert "# top-level comment" in switched
    assert "# inline comment" in switched
    assert "# beta comment" in switched
    data = read_toml(config_path)
    assert data["beta"]["active"] is True
    assert data["beta"]["logs_timeout"] == 30
    assert data["alpha"]["loglevel"] == "DEBUG"
    assert "active" not in data["alpha"]


def test_switch_restores_missing_profile_from_encrypted_snapshot(manager, tmp_path: Path):
    manager.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    manager.add_token_account("beta", profile=None, token_id="ak-beta", token_secret="as-beta")

    config_path = tmp_path / ".modal.toml"
    config_path.write_text(
        textwrap.dedent(
            '''\
            [alpha]
            token_id = "ak-alpha"
            token_secret = "as-alpha"
            active = true
            '''
        ),
        encoding="utf-8",
    )

    result = manager.switch("beta")
    assert result.restored_missing_profile is True
    data = read_toml(config_path)
    assert data["beta"]["token_secret"] == "as-beta"
    assert data["beta"]["active"] is True


def test_backup_restore_returns_exact_config_text(manager, tmp_path: Path):
    config_path = tmp_path / ".modal.toml"
    original = textwrap.dedent(
        '''\
        # carefully preserved backup
        [alpha]
        token_id = "ak-alpha"
        token_secret = "as-alpha"
        active = true
        '''
    )
    config_path.write_text(original, encoding="utf-8")
    backup_id = manager.backup_now(reason="test backup")
    assert backup_id

    modified = original + "\n[beta]\ntoken_id = \"ak-beta\"\n"
    config_path.write_text(modified, encoding="utf-8")
    pre_restore = manager.restore_backup(backup_id)

    assert pre_restore is not None
    assert config_path.read_text(encoding="utf-8") == original


def test_repeated_backups_have_unique_ids(manager, tmp_path: Path):
    config_path = tmp_path / ".modal.toml"
    config_path.write_text('[alpha]\ntoken_id="a"\ntoken_secret="b"\nactive=true\n', encoding="utf-8")
    first = manager.backup_now(reason="same")
    second = manager.backup_now(reason="same")
    assert first != second


def test_invalid_toml_is_never_overwritten(manager, tmp_path: Path):
    config_path = tmp_path / ".modal.toml"
    broken = "[alpha\ntoken_id = "
    config_path.write_text(broken, encoding="utf-8")

    with pytest.raises(ConfigError):
        manager.add_token_account("alpha", profile=None, token_id="ak", token_secret="as", activate=True)
    assert config_path.read_text(encoding="utf-8") == broken

    with pytest.raises(ConfigError):
        manager.backup_now()
    assert config_path.read_text(encoding="utf-8") == broken


@pytest.mark.parametrize("profile", ["work.prod", "team alpha", "кириллица"])
def test_profile_names_requiring_toml_quotes(manager, tmp_path: Path, profile: str):
    manager.add_token_account(profile, profile=None, token_id="ak-x", token_secret="as-x", activate=True)
    data = read_toml(tmp_path / ".modal.toml")
    assert profile in data
    assert data[profile]["active"] is True
    assert manager.store.load_account(profile)["modal_profile"] == profile


def test_adding_token_replaces_oauth_credentials(manager, tmp_path: Path):
    config_path = tmp_path / ".modal.toml"
    config_path.write_text(
        textwrap.dedent(
            '''\
            [alpha]
            oauth_refresh_token = "refresh"
            oauth_client_id = "client"
            oauth_jwt_key = "jwt"
            server_url = "https://example.invalid"
            active = true
            '''
        ),
        encoding="utf-8",
    )

    manager.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha")
    data = read_toml(config_path)
    assert data["alpha"]["token_id"] == "ak-alpha"
    assert data["alpha"]["server_url"] == "https://example.invalid"
    assert "oauth_refresh_token" not in data["alpha"]
    assert "oauth_client_id" not in data["alpha"]
    assert "oauth_jwt_key" not in data["alpha"]
    assert data["alpha"]["active"] is True


def test_capture_explicit_profiles_and_switch_repairs_multiple_active(manager, tmp_path: Path):
    config_path = tmp_path / ".modal.toml"
    config_path.write_text(
        textwrap.dedent(
            '''\
            [alpha]
            token_id = "ak-alpha"
            token_secret = "as-alpha"
            active = true

            [beta]
            token_id = "ak-beta"
            token_secret = "as-beta"
            active = true
            '''
        ),
        encoding="utf-8",
    )

    manager.capture("alpha", profile="alpha")
    manager.capture("beta", profile="beta")
    manager.switch("beta")

    data = read_toml(config_path)
    assert data["beta"]["active"] is True
    assert "active" not in data["alpha"]


def test_exec_uses_profile_without_global_switch(manager, tmp_path: Path, monkeypatch):
    manager.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    manager.add_token_account("beta", profile=None, token_id="ak-beta", token_secret="as-beta")
    monkeypatch.setenv("MODAL_TOKEN_ID", "override")
    monkeypatch.setenv("MODAL_TOKEN_SECRET", "override")

    output = tmp_path / "exec-env.txt"
    code = (
        "import os,sys,pathlib;"
        "pathlib.Path(sys.argv[1]).write_text("
        "os.environ.get('MODAL_PROFILE','')+'|'+os.environ.get('MODAL_CONFIG_PATH','')+'|'+os.environ.get('MODAL_TOKEN_ID',''),"
        "encoding='utf-8')"
    )
    rc = manager.exec("beta", [sys.executable, "-c", code, str(output)])

    assert rc == 0
    assert output.read_text(encoding="utf-8") == f"beta|{tmp_path / '.modal.toml'}|"
    data = read_toml(tmp_path / ".modal.toml")
    assert data["alpha"]["active"] is True
    assert "active" not in data["beta"]


def test_login_uses_isolated_temp_config_and_merges_result(manager, tmp_path: Path, monkeypatch):
    config_path = tmp_path / ".modal.toml"
    config_path.write_text(
        textwrap.dedent(
            '''\
            [alpha]
            token_id = "ak-alpha"
            token_secret = "as-alpha"
            server_url = "https://modal.example.invalid"
            active = true
            '''
        ),
        encoding="utf-8",
    )

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    marker = tmp_path / "fake-modal-marker.txt"
    fake_modal = bin_dir / "modal"
    fake_modal.write_text(
        textwrap.dedent(
            '''\
            #!/usr/bin/env python3
            import os, sys
            config = os.environ["MODAL_CONFIG_PATH"]
            with open(os.environ["FAKE_MODAL_MARKER"], "w", encoding="utf-8") as marker_file:
                marker_file.write(config)
            with open(config, "a", encoding="utf-8") as config_file:
                config_file.write('token_id = "ak-login"\\n')
                config_file.write('token_secret = "as-login"\\n')
            sys.exit(0)
            '''
        ),
        encoding="utf-8",
    )
    fake_modal.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("FAKE_MODAL_MARKER", str(marker))

    manager.login_with_modal_cli("beta", activate=True)

    used_temp_config = Path(marker.read_text(encoding="utf-8"))
    assert used_temp_config != config_path
    assert not used_temp_config.exists()

    data = read_toml(config_path)
    assert data["beta"]["token_id"] == "ak-login"
    assert data["beta"]["token_secret"] == "as-login"
    assert data["beta"]["server_url"] == "https://modal.example.invalid"
    assert data["beta"]["active"] is True
    assert "active" not in data["alpha"]
    assert manager.store.load_account("beta")["section"]["token_id"] == "ak-login"


def seed_two_profiles(config_path: Path, beta_token: str, beta_secret: str) -> None:
    config_path.write_text(
        textwrap.dedent(
            f'''\
            [alpha]
            token_id = "ak-alpha"
            token_secret = "as-alpha"
            active = true

            [beta]
            token_id = "{beta_token}"
            token_secret = "{beta_secret}"
            '''
        ),
        encoding="utf-8",
    )


def test_switch_without_force_preserves_newer_live_profile(manager, tmp_path: Path):
    manager.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    manager.add_token_account("beta", profile=None, token_id="ak-beta", token_secret="as-beta")
    seed_two_profiles(tmp_path / ".modal.toml", "ak-live", "as-live")

    manager.switch("beta")

    data = read_toml(tmp_path / ".modal.toml")
    assert data["beta"]["token_id"] == "ak-live"
    assert manager.store.load_account("beta")["section"]["token_id"] == "ak-live"


def test_switch_force_snapshot_restores_saved_credentials(manager, tmp_path: Path):
    manager.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    manager.add_token_account("beta", profile=None, token_id="ak-beta", token_secret="as-beta")
    seed_two_profiles(tmp_path / ".modal.toml", "ak-broken", "as-broken")

    manager.switch("beta", force_snapshot=True)

    data = read_toml(tmp_path / ".modal.toml")
    assert data["beta"]["token_id"] == "ak-beta"
    assert data["beta"]["token_secret"] == "as-beta"
    assert data["beta"]["active"] is True


def test_config_symlink_is_preserved(tmp_path: Path):
    real_config = tmp_path / "dotfiles" / "modal.toml"
    real_config.parent.mkdir()
    linked_config = tmp_path / ".modal.toml"
    linked_config.symlink_to(real_config)
    manager = ModalMultiAccountManager(store_home=tmp_path / "store", config_path=linked_config)

    manager.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)

    assert linked_config.is_symlink()
    assert read_toml(real_config)["alpha"]["active"] is True
    assert manager.config_path == real_config


def test_exec_missing_command_is_expected_error(manager):
    manager.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    with pytest.raises(ExternalCommandError):
        manager.exec("alpha", ["definitely-not-a-real-modal-multi-account-manager-test-command"])


def test_current_status_distinguishes_file_and_env_profile(manager, monkeypatch):
    manager.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    manager.add_token_account("beta", profile=None, token_id="ak-beta", token_secret="as-beta")
    monkeypatch.setenv("MODAL_PROFILE", "beta")

    status = manager.current_status()

    assert status["file_active_profile"] == "alpha"
    assert status["active_profile"] == "beta"
    assert status["env_profile_override"] == "beta"


def test_concurrent_cli_adds_are_serialized(tmp_path: Path):
    store = tmp_path / "store"
    config = tmp_path / ".modal.toml"
    commands = [
        [
            sys.executable,
            "-m",
            "modal_multi_account_manager",
            "--home",
            str(store),
            "--config-path",
            str(config),
            "add",
            f"acc{index}",
            "--token-id",
            f"ak-{index}",
            "--token-secret",
            f"as-{index}",
        ]
        for index in range(4)
    ]
    processes = [subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE) for command in commands]
    failures = []
    for process in processes:
        stdout, stderr = process.communicate(timeout=20)
        if process.returncode != 0:
            failures.append(stderr.decode("utf-8", errors="replace") or stdout.decode("utf-8", errors="replace"))

    assert failures == []
    data = read_toml(config)
    assert sorted(data) == ["acc0", "acc1", "acc2", "acc3"]
    index_data = (store / "accounts-index.json").read_text(encoding="utf-8")
    for index in range(4):
        assert f"acc{index}" in index_data


def test_capture_honors_modal_profile_override(manager, monkeypatch):
    manager.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    manager.config_path.write_text(
        manager.config_path.read_text(encoding="utf-8").replace("[alpha]", "[alpha]").replace(
            "active = true", "active = true", 1
        )
        + '\n[gamma]\ntoken_id = "ak-gamma"\ntoken_secret = "as-gamma"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("MODAL_PROFILE", "gamma")

    meta = manager.capture("captured")

    assert meta["modal_profile"] == "gamma"
    assert manager.store.load_account("captured")["section"]["token_id"] == "ak-gamma"


def test_build_exec_environment_scrubbed_transport_overrides(manager, monkeypatch):
    manager.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    for name in ("MODAL_ENVIRONMENT", "MODAL_SERVER_URL", "MODAL_STREAMS_URL", "MODAL_OVERRIDE_HEADERS", "MODAL_DISABLE_API_PROXY"):
        monkeypatch.setenv(name, "unsafe-override")

    env = manager.build_exec_environment("alpha")

    for name in ("MODAL_ENVIRONMENT", "MODAL_SERVER_URL", "MODAL_STREAMS_URL", "MODAL_OVERRIDE_HEADERS", "MODAL_DISABLE_API_PROXY"):
        assert name not in env


def test_access_oidc_and_extra_ca_overrides_are_not_inherited(manager, monkeypatch):
    manager.add_token_account("alpha", profile=None, token_id="id", token_secret="secret")
    credentials = {"MODAL_ACCESS_TOKEN", "MODAL_OIDC_TOKEN_FILE", "MODAL_OIDC_TRUST_ID"}
    transport = {"MODAL_EXTRA_CA_CERT_FILE", "MODAL_EXTRA_CA_CERT_DIR"}
    for name in credentials | transport:
        monkeypatch.setenv(name, "test-override")
    inherited = set(manager.build_exec_environment("alpha"))
    assert not (credentials | transport) & inherited
    kept = set(manager.build_exec_environment("alpha", keep_credential_env=True))
    assert credentials <= kept and not transport & kept
    assert manager.current_status()["env_credentials_override"]


@pytest.mark.parametrize(("kind", "credentials"), [
    ("access-token", {"access_token": "sample-short-lived-value"}),
    ("oidc", {"oidc_token_file": "/test/identity", "oidc_trust_id": "sample-trust"}),
])
def test_new_modal_credentials_are_recovered_redacted_and_replaced_as_a_group(manager, kind, credentials):
    saved = manager.import_profile_section("alpha", profile=None, section={**credentials, "environment": "dev"}, reason="test")
    assert saved["auth_type"] == kind
    assert all(value not in manager.modal.redact_for_alias(str(credentials), "alpha") for value in credentials.values())
    manager.config_path.write_text('[alpha]\noidc_token_file = "orphan"\nenvironment = "new"\n')
    manager.switch("alpha")
    assert read_toml(manager.config_path)["alpha"] == {**credentials, "environment": "new", "active": True}
    manager.add_token_account("alpha", profile=None, token_id="id", token_secret="secret")
    assert not credentials.keys() & read_toml(manager.config_path)["alpha"].keys()


@pytest.mark.parametrize("credentials", [
    {"oidc_token_file": "missing-trust"},
    {"oidc_trust_id": "missing-file"},
    {"access_token": ""},
    {"access_token": "test-value", "token_id": "id", "token_secret": "secret"},
])
def test_new_modal_credentials_reject_incomplete_or_mixed_imports(manager, credentials):
    with pytest.raises(StoreError):
        manager.import_profile_section("alpha", profile=None, section=credentials, reason="test")
    assert not manager.config_path.exists()


def test_remove_account_does_not_require_decrypting_corrupted_snapshot(manager):
    manager.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    account_path = manager.store.account_path("alpha")
    account_path.write_text("corrupted", encoding="utf-8")

    result = manager.remove_account("alpha")

    assert result["alias"] == "alpha"
    assert "alpha" not in manager.store.load_index()["accounts"]


def test_list_accounts_survives_broken_modal_config(manager):
    manager.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    manager.config_path.write_text("broken = [", encoding="utf-8")

    data = manager.list_accounts()

    assert data["active_error"] is not None
    assert data["accounts"][0]["alias"] == "alpha"
    assert data["accounts"][0]["present_in_config"] is False


def test_login_environment_scrubs_credential_and_transport_overrides(manager, tmp_path: Path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    marker = tmp_path / "login-env.json"
    fake_modal = bin_dir / "modal"
    fake_modal.write_text(
        textwrap.dedent(
            '''\
            #!/usr/bin/env python3
            import json, os, sys
            names = [
                "MODAL_TOKEN_ID", "MODAL_TOKEN_SECRET", "MODAL_ENVIRONMENT",
                "MODAL_SERVER_URL", "MODAL_STREAMS_URL", "MODAL_OVERRIDE_HEADERS", "MODAL_DISABLE_API_PROXY",
            ]
            with open(os.environ["FAKE_MODAL_ENV_MARKER"], "w", encoding="utf-8") as marker_file:
                json.dump({name: bool(os.environ.get(name)) for name in names}, marker_file)
            with open(os.environ["MODAL_CONFIG_PATH"], "a", encoding="utf-8") as config_file:
                config_file.write('token_id = "ak-login"\\n')
                config_file.write('token_secret = "as-login"\\n')
            sys.exit(0)
            '''
        ),
        encoding="utf-8",
    )
    fake_modal.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("FAKE_MODAL_ENV_MARKER", str(marker))
    monkeypatch.setenv("MODAL_TOKEN_ID", "ak-env")
    monkeypatch.setenv("MODAL_TOKEN_SECRET", "as-env")
    monkeypatch.setenv("MODAL_ENVIRONMENT", "wrong-env")
    monkeypatch.setenv("MODAL_SERVER_URL", "https://wrong.example")

    manager.login_with_modal_cli("beta")

    env_flags = json.loads(marker.read_text(encoding="utf-8"))
    assert not any(env_flags.values())


def test_toml_datetime_values_round_trip_through_encrypted_snapshot(manager, tmp_path: Path):
    manager.config_path.write_text(
        textwrap.dedent(
            '''\
            [alpha]
            token_id = "ak-alpha"
            token_secret = "as-alpha"
            custom_time = 2024-01-01T00:00:00Z
            custom_date = 2024-01-02
            active = true
            '''
        ),
        encoding="utf-8",
    )
    manager.capture("alpha")
    manager.add_token_account("beta", profile=None, token_id="ak-beta", token_secret="as-beta", activate=True)
    manager.config_path.write_text(
        manager.config_path.read_text(encoding="utf-8").replace('custom_time = 2024-01-01T00:00:00Z\n', ''),
        encoding="utf-8",
    )

    result = manager.switch("alpha", force_snapshot=True)

    assert result.changed is True
    data = read_toml(tmp_path / ".modal.toml")
    assert data["alpha"]["custom_time"].isoformat() == "2024-01-01T00:00:00+00:00"
    assert data["alpha"]["custom_date"].isoformat() == "2024-01-02"


def test_corrupted_backup_is_reported_without_crashing_backup_listing(manager):
    manager.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    backup_id = manager.backup_now()
    backup_path = manager.store.backups_dir / backup_id
    envelope = json.loads(backup_path.read_text(encoding="utf-8"))
    envelope["ciphertext"] = envelope["ciphertext"][:-8] + "AAAA"
    backup_path.write_text(json.dumps(envelope), encoding="utf-8")

    backups = manager.store.list_backups()

    assert backups[0]["id"] == backup_id
    assert "error" in backups[0]


def test_corrupted_account_fails_switch_but_can_be_removed(manager):
    manager.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    manager.store.account_path("alpha").write_text("not-json", encoding="utf-8")

    with pytest.raises(AccountManagerError):
        manager.switch("alpha")

    manager.remove_account("alpha")
    assert manager.store.load_index()["accounts"] == {}


def test_corrupted_index_fails_closed(manager):
    manager.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    manager.store.index_path.write_text("not-json", encoding="utf-8")

    with pytest.raises(StoreError):
        manager.list_accounts()


def test_doctor_reports_stale_plaintext_transfer_directories(manager):
    manager.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    stale = manager.store.root / "tmp" / "volume-transfer-stale"
    stale.mkdir(parents=True)
    (stale / "plain.txt").write_text("plaintext", encoding="utf-8")

    checks = manager.doctor()

    temporary = [item for item in checks if item["name"] == "temporary-files"]
    assert temporary and temporary[0]["level"] == "warn"


def test_package_version_matches_project_metadata():
    import tomllib

    import modal_multi_account_manager

    project = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text(encoding="utf-8"))

    assert modal_multi_account_manager.__version__ == project["project"]["version"]


def test_duplicate_profile_binding_is_rejected_before_config_mutation(manager):
    manager.add_token_account("alpha", profile="shared", token_id="ak-alpha", token_secret="as-alpha", activate=True)
    before = manager.config_path.read_text(encoding="utf-8")

    with pytest.raises(StoreError):
        manager.add_token_account("beta", profile="shared", token_id="ak-beta", token_secret="as-beta")

    assert manager.config_path.read_text(encoding="utf-8") == before
    assert "beta" not in manager.store.load_index()["accounts"]


def test_corrupt_key_is_rejected_before_first_plaintext_config_write(manager):
    manager.store.ensure_layout()
    manager.store.key_path.write_text("not-valid-base64\n", encoding="utf-8")

    with pytest.raises(CryptoError):
        manager.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)

    assert not manager.config_path.exists()
    assert "alpha" not in manager.store.load_index()["accounts"]


def test_valid_json_but_semantically_corrupt_index_fails_closed(manager):
    manager.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    manager.store.index_path.write_text('{"version":1,"current_account":null,"accounts":{"alpha":"bad"}}\n', encoding="utf-8")

    with pytest.raises(StoreError):
        manager.list_accounts()


def test_restore_multiple_active_backup_and_protects_newer_snapshot(manager):
    manager.add_token_account("alpha", profile=None, token_id="ak-old", token_secret="as-old", activate=True)
    backup_id = manager.backup_now()
    text = manager.config_path.read_text(encoding="utf-8").replace("ak-old", "ak-new").replace("as-old", "as-new")
    manager.config_path.write_text(text, encoding="utf-8")
    manager.sync()
    manager.restore_backup(backup_id)
    manager.ensure_profile_present("alpha")
    assert manager.store.load_account("alpha")["section"]["token_id"] == "ak-new"
    manager.sync()
    assert manager.store.load_account("alpha")["section"]["token_id"] == "ak-new"


def test_restore_backup_of_multiple_active_state(manager, tmp_path: Path):
    original = '[a]\nactive = true\n\n[b]\nactive = true\n'
    manager.config_path.write_text(original, encoding="utf-8")
    backup_id = manager.backup_now()
    manager.config_path.write_text('[x]\nactive = true\n', encoding="utf-8")
    manager.restore_backup(backup_id)
    assert manager.config_path.read_text(encoding="utf-8") == original


def test_partial_auth_import_and_corrupt_snapshot_fail_before_config_write(manager):
    manager.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    before = manager.config_path.read_text(encoding="utf-8")
    with pytest.raises(StoreError):
        manager.import_profile_section("alpha", profile="alpha", section={"oauth_client_secret": "x"}, reason="t")
    manager.store.account_path("alpha").write_text("corrupted", encoding="utf-8")
    with pytest.raises(CryptoError):
        manager.add_token_account("alpha", profile=None, token_id="ak-new", token_secret="as-new")
    assert manager.config_path.read_text(encoding="utf-8") == before


def test_settings_only_or_damaged_live_auth_does_not_erase_credentialed_snapshot(manager):
    manager.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    original = manager.config_path.read_text(encoding="utf-8")
    damaged = original.replace('token_secret = "as-alpha"\n', '')
    manager.config_path.write_text(damaged, encoding="utf-8")
    manager.ensure_profile_present("alpha")
    assert manager.store.load_account("alpha")["section"]["token_secret"] == "as-alpha"
    manager.config_path.write_text(original.replace('token_id = "ak-alpha"\n', '').replace('token_secret = "as-alpha"\n', ''), encoding="utf-8")
    manager.ensure_profile_present("alpha")
    assert manager.store.load_account("alpha")["section"]["token_id"] == "ak-alpha"


def test_reserved_type_tag_shaped_user_table_survives_snapshot(manager):
    manager.config_path.write_text(
        '[alpha]\ntoken_id="ak"\ntoken_secret="as"\nactive=true\n[alpha.metadata]\n__modal_cockpit_toml_type__="date"\nvalue="2024-01-01"\n',
        encoding="utf-8",
    )
    manager.capture("alpha")
    assert isinstance(manager.store.load_account("alpha")["section"]["metadata"], dict)


def test_inline_table_profile_can_switch(manager):
    manager.config_path.write_text('alpha = { token_id = "ak", token_secret = "as", active = true }\n', encoding="utf-8")
    manager.capture("alpha")
    result = manager.switch("alpha")
    assert result.modal_profile == "alpha"


def test_streaming_modal_output_redacts_token_like_and_exact_secret(manager, tmp_path: Path, monkeypatch, capfd):
    manager.add_token_account("alpha", profile=None, token_id="ak-alpha-secret", token_secret="as-alpha-secret", activate=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    modal = bin_dir / "modal"
    modal.write_text('#!/bin/sh\necho "ak-alpha-secret as-alpha-secret" >&2\nexit 3\n', encoding="utf-8")
    modal.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])

    with pytest.raises(ExternalCommandError):
        manager.modal.run("alpha", ["volume", "get"])

    captured = capfd.readouterr()
    assert "ak-alpha-secret" not in captured.err
    assert "as-alpha-secret" not in captured.err
    assert "[redacted]" in captured.err


def test_doctor_detects_orphaned_transfer_journal(manager, tmp_path: Path):
    parent = tmp_path / "staging"
    parent.mkdir()
    (parent / "volume-transfer-leftover").mkdir()
    journal = {
        "schema_version": 1,
        "phase": "transfer",
        "volume": "vol1",
        "staging_parent": str(parent),
        "pid": 99999999,
        "created_at": "2024-01-01T00:00:00Z",
    }
    tmp_dir = manager.store.root / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    (tmp_dir / "transfer-journal-99999999-deadbeef.json").write_text(json.dumps(journal), encoding="utf-8")

    checks = manager.doctor()
    journal_checks = [c for c in checks if c["name"] == "transfer-journal"]
    assert journal_checks
    assert journal_checks[0]["level"] == "warn"
    assert "volume-transfer-leftover" in journal_checks[0]["message"]


TWO_ACCOUNTS = (
    '[alpha]\ntoken_id = "ak-alpha"\ntoken_secret = "as-alpha"\nactive = true\n\n'
    '[beta]\ntoken_id = "ak-beta"\ntoken_secret = "as-beta"\n'
)


def seed_alpha_beta(manager):
    manager.config_path.write_text(TWO_ACCOUNTS, encoding="utf-8")
    manager.capture("alpha", profile="alpha")
    manager.capture("beta", profile="beta")


def test_switch_repairs_damaged_live_section_instead_of_erasing_snapshot(manager):
    seed_alpha_beta(manager)
    manager.config_path.write_text(TWO_ACCOUNTS.replace('token_secret = "as-beta"\n', ""), encoding="utf-8")

    manager.switch("beta")

    assert manager.store.load_account("beta")["section"]["token_secret"] == "as-beta"
    assert read_toml(manager.config_path)["beta"]["token_secret"] == "as-beta"


def test_failed_sync_keeps_restore_protection(manager):
    seed_alpha_beta(manager)
    backup_id = manager.backup_now()
    manager.config_path.write_text(TWO_ACCOUNTS.replace("as-beta", "as-beta-new"), encoding="utf-8")
    manager.sync()
    manager.restore_backup(backup_id)
    assert manager.store.load_index()["restore_protection"].keys() == {"beta"}

    restored = manager.config_path.read_text(encoding="utf-8")
    manager.config_path.write_text("[[broken", encoding="utf-8")
    with pytest.raises(ConfigError):
        manager.sync()
    assert manager.store.load_index().get("restore_protection")

    manager.config_path.write_text(restored, encoding="utf-8")
    manager.switch("alpha")
    assert manager.store.load_account("beta")["section"]["token_secret"] == "as-beta-new"


def test_restore_protection_survives_switch_and_keeps_post_restore_rotation(manager):
    seed_alpha_beta(manager)
    backup_id = manager.backup_now()
    manager.config_path.write_text(TWO_ACCOUNTS.replace("as-beta", "as-beta-new"), encoding="utf-8")
    manager.sync()
    manager.restore_backup(backup_id)

    manager.switch("beta")
    assert manager.store.load_account("beta")["section"]["token_secret"] == "as-beta-new"
    assert read_toml(manager.config_path)["beta"]["token_secret"] == "as-beta-new"
    assert not manager.store.load_index().get("restore_protection")

    manager.restore_backup(backup_id)
    rotated = manager.config_path.read_text(encoding="utf-8").replace('"as-beta"', '"as-beta-rotated"')
    manager.config_path.write_text(rotated, encoding="utf-8")
    manager.ensure_profile_present("beta")
    assert manager.store.load_account("beta")["section"]["token_secret"] == "as-beta-rotated"
    assert read_toml(manager.config_path)["beta"]["token_secret"] == "as-beta-rotated"


def test_corrupt_snapshot_of_other_account_does_not_block_switch(manager):
    seed_alpha_beta(manager)
    manager.store.account_path("beta").write_text("garbage", encoding="utf-8")
    result = manager.switch("alpha")
    assert result.modal_profile == "alpha"


def test_restore_rejects_foreign_config_backup_without_side_effects(manager, tmp_path: Path):
    seed_alpha_beta(manager)
    backup_id = manager.backup_now()
    other = ModalMultiAccountManager(store_home=manager.store.root, config_path=tmp_path / "other.toml")
    (tmp_path / "other.toml").write_text('[x]\nactive = true\n', encoding="utf-8")
    before = sorted(manager.store.backups_dir.glob("*.mcbackup"))

    with pytest.raises(ConfigError):
        other.restore_backup(backup_id)

    assert sorted(manager.store.backups_dir.glob("*.mcbackup")) == before
    assert (tmp_path / "other.toml").read_text(encoding="utf-8") == '[x]\nactive = true\n'
    assert not manager.store.load_index().get("restore_protection")


def test_backup_with_valid_envelope_but_wrong_digest_is_rejected(manager):
    from modal_multi_account_manager.store import BACKUP_KIND, canonical_json_bytes

    seed_alpha_beta(manager)
    backup_id = manager.backup_now()
    payload = manager.store.read_backup(backup_id)
    payload["text"] = payload["text"].replace("as-alpha", "as-evil")
    path = manager.store.backups_dir / backup_id
    path.write_text(manager.store.cipher.encrypt(BACKUP_KIND, canonical_json_bytes(payload)), encoding="utf-8")

    with pytest.raises(StoreError):
        manager.store.read_backup(backup_id)
    with pytest.raises(StoreError, match="invalid backup identifier"):
        manager.store.read_backup("../backups/" + backup_id)


def test_config_changed_during_operation_is_not_overwritten(manager, monkeypatch):
    import modal_multi_account_manager.core as core_module

    seed_alpha_beta(manager)
    original_render = core_module.render_toml

    def racing_render(doc):
        manager.config_path.write_text(TWO_ACCOUNTS + "\n[gamma]\nserver_url = 'x'\n", encoding="utf-8")
        return original_render(doc)

    monkeypatch.setattr(core_module, "render_toml", racing_render)
    with pytest.raises(ConfigError):
        manager.switch("beta")
    assert "gamma" in read_toml(manager.config_path)


def test_exec_environment_strips_terminal_forcing_variables(manager, monkeypatch):
    seed_alpha_beta(manager)
    for name in ("FORCE_COLOR", "FORCE_TERMINAL", "TTY_COMPATIBLE"):
        monkeypatch.setenv(name, "1")
    env = manager.build_exec_environment("alpha")
    assert not {"FORCE_COLOR", "FORCE_TERMINAL", "TTY_COMPATIBLE"} & set(env)


def test_names_with_unencodable_characters_are_rejected():
    from modal_multi_account_manager.store import validate_name

    with pytest.raises(StoreError, match="UTF-8"):
        validate_name("\ud800", label="account name")


def test_streaming_redaction_never_splits_a_secret_across_chunks(manager, tmp_path: Path, capfd):
    seed_alpha_beta(manager)
    script = tmp_path / "emit.py"
    leaked = []
    for pad in range(7880, 7960, 3):
        script.write_text(
            f"import sys\nsys.stdout.write('x' * {pad} + ' as-beta-not-alias as-alpha ' + 'y' * 5000)\n",
            encoding="utf-8",
        )
        manager.modal.run_streaming_redacted([sys.executable, str(script)], dict(os.environ), "alpha")
        err = capfd.readouterr().err
        if "beta-not-alias" in err or "alpha " in err.replace("[redacted]", ""):
            leaked.append(pad)
    assert leaked == []


def test_restoring_current_state_drops_stale_protection(manager):
    seed_alpha_beta(manager)
    current_backup = manager.backup_now()
    manager.config_path.write_text(TWO_ACCOUNTS.replace("as-beta", "as-beta-new"), encoding="utf-8")
    manager.sync()
    newer_backup = manager.backup_now()
    manager.restore_backup(current_backup)
    assert manager.store.load_index().get("restore_protection")
    manager.restore_backup(newer_backup)
    assert not manager.store.load_index().get("restore_protection")


def test_failed_restore_never_marks_current_live_credentials_as_stale(manager, monkeypatch):
    seed_alpha_beta(manager)
    manager.config_path.write_text(TWO_ACCOUNTS.replace("as-beta", "as-beta-new"), encoding="utf-8")
    backup_id = manager.backup_now()

    def concurrent_change(*args, **kwargs):
        raise ConfigError("simulated concurrent modification")

    monkeypatch.setattr(manager, "_write_config_transaction", concurrent_change)
    with pytest.raises(ConfigError):
        manager.restore_backup(backup_id)
    monkeypatch.undo()

    manager.ensure_profile_present("beta")
    assert read_toml(manager.config_path)["beta"]["token_secret"] == "as-beta-new"
    assert manager.store.load_account("beta")["section"]["token_secret"] == "as-beta-new"


def test_explicit_sync_reports_unreadable_snapshot(manager):
    seed_alpha_beta(manager)
    manager.store.account_path("beta").write_text("garbage", encoding="utf-8")
    with pytest.raises(CryptoError):
        manager.sync()


def test_switch_reports_only_really_synced_accounts(manager):
    seed_alpha_beta(manager)
    assert "beta" not in manager.switch("beta", force_snapshot=True).synced_accounts
    assert "alpha" in manager.switch("alpha").synced_accounts


def test_remove_drops_restore_protection_entry(manager):
    seed_alpha_beta(manager)
    backup_id = manager.backup_now()
    manager.config_path.write_text(TWO_ACCOUNTS.replace("as-beta", "as-beta-new"), encoding="utf-8")
    manager.sync()
    manager.restore_backup(backup_id)
    manager.remove_account("beta")
    assert "beta" not in (manager.store.load_index().get("restore_protection") or {})


def test_second_restore_of_same_old_section_keeps_protection(manager):
    seed_alpha_beta(manager)
    first = manager.backup_now()
    second = manager.backup_now()
    manager.config_path.write_text(TWO_ACCOUNTS.replace("as-beta", "as-beta-new"), encoding="utf-8")
    manager.sync()
    manager.restore_backup(first)
    manager.restore_backup(second)
    manager.ensure_profile_present("beta")
    assert manager.store.load_account("beta")["section"]["token_secret"] == "as-beta-new"


def test_repair_keeps_newer_complete_live_token_and_drops_conflicting_oauth(manager):
    seed_alpha_beta(manager)
    damaged = TWO_ACCOUNTS.replace('token_secret = "as-beta"\n', 'token_secret = "as-beta-new"\noauth_refresh_token = "x"\n')
    manager.config_path.write_text(damaged, encoding="utf-8")

    manager.ensure_profile_present("beta")

    beta = read_toml(manager.config_path)["beta"]
    assert beta["token_secret"] == "as-beta-new"
    assert "oauth_refresh_token" not in beta
    assert manager.store.load_account("beta")["section"]["token_secret"] == "as-beta-new"


def test_restore_keeps_restored_settings_but_never_regresses_credentials(manager):
    seed_alpha_beta(manager)
    with_setting = TWO_ACCOUNTS.replace('[beta]\n', '[beta]\nenvironment = "restored-env"\n')
    manager.config_path.write_text(with_setting, encoding="utf-8")
    manager.sync()
    backup_id = manager.backup_now()
    manager.config_path.write_text(TWO_ACCOUNTS.replace("as-beta", "as-beta-new"), encoding="utf-8")
    manager.sync()
    manager.restore_backup(backup_id)

    edited = manager.config_path.read_text(encoding="utf-8").replace('"restored-env"', '"edited-after-restore"')
    manager.config_path.write_text(edited, encoding="utf-8")
    manager.switch("beta")

    beta = read_toml(manager.config_path)["beta"]
    assert beta["token_secret"] == "as-beta-new"
    assert beta["environment"] == "edited-after-restore"
    assert manager.store.load_account("beta")["section"]["token_secret"] == "as-beta-new"


def test_restore_does_not_protect_snapshot_older_than_backup(manager, monkeypatch):
    import modal_multi_account_manager.store as store_module

    clock = iter(f"2026-01-01T00:00:{second:02d}Z" for second in range(60))
    monkeypatch.setattr(store_module, "utc_now", lambda: next(clock))
    seed_alpha_beta(manager)
    old_backup = manager.backup_now()
    manager.config_path.write_text(TWO_ACCOUNTS.replace("as-beta", "as-beta-unsynced"), encoding="utf-8")
    newer_backup = manager.backup_now()
    manager.restore_backup(old_backup)
    manager.restore_backup(newer_backup)

    manager.ensure_profile_present("beta")
    assert read_toml(manager.config_path)["beta"]["token_secret"] == "as-beta-unsynced"


def test_streaming_output_is_shown_promptly_not_buffered(manager, tmp_path: Path):
    import select
    import threading

    seed_alpha_beta(manager)
    script = tmp_path / "slow.py"
    script.write_text("import sys, time\nprint('open this URL', flush=True)\ntime.sleep(5)\n", encoding="utf-8")
    read_fd, write_fd = os.pipe()
    saved = os.dup(2)
    os.dup2(write_fd, 2)
    try:
        worker = threading.Thread(
            target=manager.modal.run_streaming_redacted, args=([sys.executable, str(script)], dict(os.environ), "alpha")
        )
        worker.start()
        ready, _, _ = select.select([read_fd], [], [], 3)
        early = os.read(read_fd, 4096) if ready else b""
        worker.join()
    finally:
        os.dup2(saved, 2)
        os.close(write_fd)
        os.close(read_fd)
    assert b"open this URL" in early


def test_login_output_is_redacted(manager, tmp_path: Path, monkeypatch, capfd):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_modal = bin_dir / "modal"
    fake_modal.write_text(
        "#!/usr/bin/env python3\n"
        "import os\n"
        "print('created token ak-leakedtoken123 as-leakedsecret456', flush=True)\n"
        "with open(os.environ['MODAL_CONFIG_PATH'], 'a', encoding='utf-8') as f:\n"
        "    f.write('token_id = \"ak-login\"\\ntoken_secret = \"as-login\"\\n')\n",
        encoding="utf-8",
    )
    fake_modal.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

    manager.login_with_modal_cli("beta", activate=True)

    captured = capfd.readouterr()
    assert "leakedsecret456" not in captured.out + captured.err
    assert "leakedtoken123" not in captured.out + captured.err


def test_switch_without_changes_does_not_create_backup(manager):
    seed_alpha_beta(manager)
    manager.switch("beta")
    before = sorted(manager.store.backups_dir.glob("*.mcbackup"))

    result = manager.switch("beta")

    assert result.changed is False
    assert result.backup_id is None
    assert sorted(manager.store.backups_dir.glob("*.mcbackup")) == before


@pytest.mark.parametrize(
    "config",
    [
        'alpha.token_id = "ak-alpha"\nalpha.token_secret = "as-alpha"\n\n[beta]\ntoken_id = "ak-beta"\ntoken_secret = "as-beta"\nactive = true\n',
        '[alpha]\ntoken_id = "ak-alpha"\ntoken_secret = "as-alpha"\n\n[beta]\ntoken_id = "ak-beta"\ntoken_secret = "as-beta"\nactive = true\n\n[alpha.extra]\nkey = 1\n',
    ],
)
def test_switch_supports_dotted_and_out_of_order_profile_tables(manager, config):
    manager.config_path.write_text(config, encoding="utf-8")
    manager.capture("alpha", profile="alpha")
    manager.capture("beta", profile="beta")
    before = read_toml(manager.config_path)

    manager.switch("alpha")

    after = read_toml(manager.config_path)
    assert after["alpha"].pop("active") is True
    assert before["beta"].pop("active") is True
    assert after == before
    with pytest.raises(ConfigError, match="one regular"):
        manager.switch("alpha", force_snapshot=True)
    assert read_toml(manager.config_path)["alpha"]["active"] is True


def test_lock_files_are_private_even_with_permissive_umask(manager):
    previous = os.umask(0)
    try:
        seed_alpha_beta(manager)
        manager.switch("beta")
    finally:
        os.umask(previous)
    for path in manager.store.root.rglob("*"):
        assert stat.S_IMODE(path.lstat().st_mode) & 0o077 == 0, path


def test_doctor_reports_interrupted_config_write_leftovers(manager):
    seed_alpha_beta(manager)
    leftover = manager.config_path.parent / f".{manager.config_path.name}.123.abc.tmp"
    leftover.write_text("token_secret = 'as-alpha'\n", encoding="utf-8")
    checks = {item["name"]: item for item in manager.doctor()}
    assert checks["config-temp-files"]["level"] == "warn"
    assert "as-alpha" not in checks["config-temp-files"]["message"]


def test_interrupted_atomic_write_removes_its_temp_file(tmp_path: Path, monkeypatch):
    import modal_multi_account_manager.atomic as atomic_module

    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(atomic_module.os, "replace", interrupted)
    target = tmp_path / "secret.toml"
    with pytest.raises(KeyboardInterrupt):
        atomic_module.write_text_atomic(target, "token_secret = 'x'\n")
    assert list(tmp_path.iterdir()) == []


def automatic_and_manual(manager) -> tuple[list[str], list[str]]:
    from modal_multi_account_manager.store import is_automatic_backup

    names = sorted(path.name for path in manager.store.backups_dir.glob("*.mcbackup"))
    return [name for name in names if is_automatic_backup(name)], [name for name in names if not is_automatic_backup(name)]


def test_automatic_backups_are_limited_and_manual_ones_are_kept(manager, monkeypatch):
    monkeypatch.setenv("MODAL_MULTI_ACCOUNT_MANAGER_BACKUP_KEEP", "3")
    seed_alpha_beta(manager)
    manager.capture("alpha", profile="alpha")
    manager.capture("beta", profile="beta")
    manual = [manager.backup_now(), manager.backup_now(reason="before-upgrade")]

    created = [manager.switch(alias).backup_id for alias in ("beta", "alpha", "beta", "alpha", "beta")]

    automatic, kept_manual = automatic_and_manual(manager)
    assert automatic == created[-3:], "the newest three automatic backups remain"
    assert kept_manual == sorted(manual), "manual backups are never deleted automatically"
    assert "manual-before-upgrade" in manual[1]
    restored = manager.restore_backup(manual[0])
    assert restored in automatic_and_manual(manager)[0]
    assert read_toml(manager.config_path)["alpha"]["active"] is True


def test_backup_limit_setting(manager, monkeypatch):
    from modal_multi_account_manager.store import (
        automatic_backup_limit,
        is_automatic_backup,
    )

    assert automatic_backup_limit() == 20
    monkeypatch.setenv("MODAL_MULTI_ACCOUNT_MANAGER_BACKUP_KEEP", "all")
    assert automatic_backup_limit() is None
    seed_alpha_beta(manager)
    manager.capture("alpha", profile="alpha")
    manager.capture("beta", profile="beta")
    for alias in ("beta", "alpha") * 12:
        manager.switch(alias)
    assert len(automatic_and_manual(manager)[0]) == 24

    assert is_automatic_backup("20261125T121633123456Z-abcdef123456-before-switch-dk52.mcbackup")
    assert is_automatic_backup("20261125T121633123456Z-abcdef123456-before-restore.mcbackup")
    assert not is_automatic_backup("20261125T121633123456Z-abcdef123456-manual.mcbackup")
    assert not is_automatic_backup("20261125T121633123456Z-abcdef123456-my-before-note.mcbackup")


@pytest.mark.parametrize("value", ["0", "-1", "many", "1.5"])
def test_invalid_backup_limit_stops_before_the_config_changes(manager, monkeypatch, value):
    seed_alpha_beta(manager)
    manager.capture("alpha", profile="alpha")
    manager.capture("beta", profile="beta")
    before = manager.config_path.read_text(encoding="utf-8")
    monkeypatch.setenv("MODAL_MULTI_ACCOUNT_MANAGER_BACKUP_KEEP", value)

    with pytest.raises(StoreError, match="MODAL_MULTI_ACCOUNT_MANAGER_BACKUP_KEEP must be a positive number or 'all'"):
        manager.switch("beta")

    assert manager.config_path.read_text(encoding="utf-8") == before
    assert list(manager.store.backups_dir.glob("*.mcbackup")) == []
    manual = manager.backup_now()
    assert automatic_and_manual(manager) == ([], [manual]), "a manual backup does not depend on the limit"


def test_doctor_counts_automatic_and_manual_backups(manager, monkeypatch):
    seed_alpha_beta(manager)
    manager.capture("alpha", profile="alpha")
    manager.capture("beta", profile="beta")
    manager.backup_now()
    manager.switch("beta")
    manager.switch("alpha")

    (check,) = [item for item in manager.doctor() if item["name"] == "backups"]
    assert check["level"] == "ok"
    assert "2 automatic (the newest 20 are kept), 1 manual" in check["message"]

    monkeypatch.setenv("MODAL_MULTI_ACCOUNT_MANAGER_BACKUP_KEEP", "nonsense")
    (check,) = [item for item in manager.doctor() if item["name"] == "backups"]
    assert check["level"] == "error"


def command_check(manager) -> dict:
    (check,) = [item for item in manager.doctor() if item["name"] == "command"]
    return check


def test_doctor_says_whether_the_command_is_on_path_and_in_which_version(manager, tmp_path: Path, monkeypatch):
    import modal_multi_account_manager

    bin_dir = tmp_path / "user-bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin")

    missing = command_check(manager)
    assert missing["level"] == "ok", "running from a checkout is not a fault"
    assert "is not on PATH" in missing["message"] and "uv tool install git+https://github.com/dkzzum/modal-multi-account-manager" in missing["message"]

    installed = bin_dir / "modal-multi-account-manager"
    installed.write_text(f"#!/bin/sh\necho 'modal-multi-account-manager {modal_multi_account_manager.__version__}'\n", encoding="utf-8")
    installed.chmod(0o755)
    same = command_check(manager)
    assert same["level"] == "ok" and str(installed) in same["message"]

    installed.write_text("#!/bin/sh\necho 'modal-multi-account-manager 0.2.2'\n", encoding="utf-8")
    other = command_check(manager)
    assert other["level"] == "warn"
    assert "is version 0.2.2, but this one is " + modal_multi_account_manager.__version__ in other["message"]

    installed.write_text("#!/bin/sh\nexit 3\n", encoding="utf-8")
    assert command_check(manager)["level"] == "ok", "a command that cannot be asked is not reported as another version"
