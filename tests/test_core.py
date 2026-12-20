from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from modal_cockpit.core import ModalCockpit
from modal_cockpit.errors import (
    CockpitError,
    ConfigError,
    CryptoError,
    ExternalCommandError,
    StoreError,
)

from .conftest import read_toml


def test_add_switch_and_encrypted_at_rest(cockpit, tmp_path: Path):
    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    cockpit.add_token_account("beta", profile=None, token_id="ak-beta", token_secret="as-beta")

    data = read_toml(tmp_path / ".modal.toml")
    assert data["alpha"]["active"] is True
    assert "active" not in data["beta"]

    result = cockpit.switch("beta")
    assert result.changed is True
    assert result.backup_id is not None

    data = read_toml(tmp_path / ".modal.toml")
    assert data["beta"]["active"] is True
    assert "active" not in data["alpha"]
    assert data["alpha"]["token_id"] == "ak-alpha"
    assert data["alpha"]["token_secret"] == "as-alpha"

    mode = stat.S_IMODE((tmp_path / ".modal.toml").stat().st_mode)
    assert mode == 0o600

    encrypted_account = cockpit.store.account_path("beta").read_text(encoding="utf-8")
    assert "as-beta" not in encrypted_account
    assert '"ciphertext"' in encrypted_account

    backup_files = list((tmp_path / "store" / "backups").glob("*.mcbackup"))
    assert backup_files
    for path in backup_files:
        content = path.read_text(encoding="utf-8")
        assert '"ciphertext"' in content
        assert "as-alpha" not in content
        assert "as-beta" not in content


def test_capture_and_switch_preserve_comments_and_settings(cockpit, tmp_path: Path):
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

    cockpit.capture("alpha", profile="alpha")
    cockpit.capture("beta", profile="beta")
    cockpit.switch("beta")

    switched = config_path.read_text(encoding="utf-8")
    assert "# top-level comment" in switched
    assert "# inline comment" in switched
    assert "# beta comment" in switched
    data = read_toml(config_path)
    assert data["beta"]["active"] is True
    assert data["beta"]["logs_timeout"] == 30
    assert data["alpha"]["loglevel"] == "DEBUG"
    assert "active" not in data["alpha"]


def test_switch_restores_missing_profile_from_encrypted_snapshot(cockpit, tmp_path: Path):
    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    cockpit.add_token_account("beta", profile=None, token_id="ak-beta", token_secret="as-beta")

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

    result = cockpit.switch("beta")
    assert result.restored_missing_profile is True
    data = read_toml(config_path)
    assert data["beta"]["token_secret"] == "as-beta"
    assert data["beta"]["active"] is True


def test_backup_restore_returns_exact_config_text(cockpit, tmp_path: Path):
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
    backup_id = cockpit.backup_now(reason="test backup")
    assert backup_id

    modified = original + "\n[beta]\ntoken_id = \"ak-beta\"\n"
    config_path.write_text(modified, encoding="utf-8")
    pre_restore = cockpit.restore_backup(backup_id)

    assert pre_restore is not None
    assert config_path.read_text(encoding="utf-8") == original


def test_repeated_backups_have_unique_ids(cockpit, tmp_path: Path):
    config_path = tmp_path / ".modal.toml"
    config_path.write_text('[alpha]\ntoken_id="a"\ntoken_secret="b"\nactive=true\n', encoding="utf-8")
    first = cockpit.backup_now(reason="same")
    second = cockpit.backup_now(reason="same")
    assert first != second


def test_invalid_toml_is_never_overwritten(cockpit, tmp_path: Path):
    config_path = tmp_path / ".modal.toml"
    broken = "[alpha\ntoken_id = "
    config_path.write_text(broken, encoding="utf-8")

    with pytest.raises(ConfigError):
        cockpit.add_token_account("alpha", profile=None, token_id="ak", token_secret="as", activate=True)
    assert config_path.read_text(encoding="utf-8") == broken

    with pytest.raises(ConfigError):
        cockpit.backup_now()
    assert config_path.read_text(encoding="utf-8") == broken


@pytest.mark.parametrize("profile", ["work.prod", "team alpha", "кириллица"])
def test_profile_names_requiring_toml_quotes(cockpit, tmp_path: Path, profile: str):
    cockpit.add_token_account(profile, profile=None, token_id="ak-x", token_secret="as-x", activate=True)
    data = read_toml(tmp_path / ".modal.toml")
    assert profile in data
    assert data[profile]["active"] is True
    assert cockpit.store.load_account(profile)["modal_profile"] == profile


def test_adding_token_replaces_oauth_credentials(cockpit, tmp_path: Path):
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

    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha")
    data = read_toml(config_path)
    assert data["alpha"]["token_id"] == "ak-alpha"
    assert data["alpha"]["server_url"] == "https://example.invalid"
    assert "oauth_refresh_token" not in data["alpha"]
    assert "oauth_client_id" not in data["alpha"]
    assert "oauth_jwt_key" not in data["alpha"]
    assert data["alpha"]["active"] is True


def test_capture_explicit_profiles_and_switch_repairs_multiple_active(cockpit, tmp_path: Path):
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

    cockpit.capture("alpha", profile="alpha")
    cockpit.capture("beta", profile="beta")
    cockpit.switch("beta")

    data = read_toml(config_path)
    assert data["beta"]["active"] is True
    assert "active" not in data["alpha"]


def test_exec_uses_profile_without_global_switch(cockpit, tmp_path: Path, monkeypatch):
    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    cockpit.add_token_account("beta", profile=None, token_id="ak-beta", token_secret="as-beta")
    monkeypatch.setenv("MODAL_TOKEN_ID", "override")
    monkeypatch.setenv("MODAL_TOKEN_SECRET", "override")

    output = tmp_path / "exec-env.txt"
    code = (
        "import os,sys,pathlib;"
        "pathlib.Path(sys.argv[1]).write_text("
        "os.environ.get('MODAL_PROFILE','')+'|'+os.environ.get('MODAL_CONFIG_PATH','')+'|'+os.environ.get('MODAL_TOKEN_ID',''),"
        "encoding='utf-8')"
    )
    rc = cockpit.exec("beta", [sys.executable, "-c", code, str(output)])

    assert rc == 0
    assert output.read_text(encoding="utf-8") == f"beta|{tmp_path / '.modal.toml'}|"
    data = read_toml(tmp_path / ".modal.toml")
    assert data["alpha"]["active"] is True
    assert "active" not in data["beta"]


def test_login_uses_isolated_temp_config_and_merges_result(cockpit, tmp_path: Path, monkeypatch):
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

    cockpit.login_with_modal_cli("beta", activate=True)

    used_temp_config = Path(marker.read_text(encoding="utf-8"))
    assert used_temp_config != config_path
    assert not used_temp_config.exists()

    data = read_toml(config_path)
    assert data["beta"]["token_id"] == "ak-login"
    assert data["beta"]["token_secret"] == "as-login"
    assert data["beta"]["server_url"] == "https://modal.example.invalid"
    assert data["beta"]["active"] is True
    assert "active" not in data["alpha"]
    assert cockpit.store.load_account("beta")["section"]["token_id"] == "ak-login"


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


def test_switch_without_force_preserves_newer_live_profile(cockpit, tmp_path: Path):
    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    cockpit.add_token_account("beta", profile=None, token_id="ak-beta", token_secret="as-beta")
    seed_two_profiles(tmp_path / ".modal.toml", "ak-live", "as-live")

    cockpit.switch("beta")

    data = read_toml(tmp_path / ".modal.toml")
    assert data["beta"]["token_id"] == "ak-live"
    assert cockpit.store.load_account("beta")["section"]["token_id"] == "ak-live"


def test_switch_force_snapshot_restores_saved_credentials(cockpit, tmp_path: Path):
    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    cockpit.add_token_account("beta", profile=None, token_id="ak-beta", token_secret="as-beta")
    seed_two_profiles(tmp_path / ".modal.toml", "ak-broken", "as-broken")

    cockpit.switch("beta", force_snapshot=True)

    data = read_toml(tmp_path / ".modal.toml")
    assert data["beta"]["token_id"] == "ak-beta"
    assert data["beta"]["token_secret"] == "as-beta"
    assert data["beta"]["active"] is True


def test_config_symlink_is_preserved(tmp_path: Path):
    real_config = tmp_path / "dotfiles" / "modal.toml"
    real_config.parent.mkdir()
    linked_config = tmp_path / ".modal.toml"
    linked_config.symlink_to(real_config)
    cockpit = ModalCockpit(store_home=tmp_path / "store", config_path=linked_config)

    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)

    assert linked_config.is_symlink()
    assert read_toml(real_config)["alpha"]["active"] is True
    assert cockpit.config_path == real_config


def test_exec_missing_command_is_expected_error(cockpit):
    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    with pytest.raises(ExternalCommandError):
        cockpit.exec("alpha", ["definitely-not-a-real-modal-cockpit-test-command"])


def test_current_status_distinguishes_file_and_env_profile(cockpit, monkeypatch):
    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    cockpit.add_token_account("beta", profile=None, token_id="ak-beta", token_secret="as-beta")
    monkeypatch.setenv("MODAL_PROFILE", "beta")

    status = cockpit.current_status()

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
            "modal_cockpit",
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


def test_capture_honors_modal_profile_override(cockpit, monkeypatch):
    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    cockpit.config_path.write_text(
        cockpit.config_path.read_text(encoding="utf-8").replace("[alpha]", "[alpha]").replace(
            "active = true", "active = true", 1
        )
        + '\n[gamma]\ntoken_id = "ak-gamma"\ntoken_secret = "as-gamma"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("MODAL_PROFILE", "gamma")

    meta = cockpit.capture("captured")

    assert meta["modal_profile"] == "gamma"
    assert cockpit.store.load_account("captured")["section"]["token_id"] == "ak-gamma"


def test_build_exec_environment_scrubbed_transport_overrides(cockpit, monkeypatch):
    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    for name in ("MODAL_ENVIRONMENT", "MODAL_SERVER_URL", "MODAL_STREAMS_URL", "MODAL_OVERRIDE_HEADERS", "MODAL_DISABLE_API_PROXY"):
        monkeypatch.setenv(name, "unsafe-override")

    env = cockpit.build_exec_environment("alpha")

    for name in ("MODAL_ENVIRONMENT", "MODAL_SERVER_URL", "MODAL_STREAMS_URL", "MODAL_OVERRIDE_HEADERS", "MODAL_DISABLE_API_PROXY"):
        assert name not in env


def test_access_oidc_and_extra_ca_overrides_are_not_inherited(cockpit, monkeypatch):
    cockpit.add_token_account("alpha", profile=None, token_id="id", token_secret="secret")
    credentials = {"MODAL_ACCESS_TOKEN", "MODAL_OIDC_TOKEN_FILE", "MODAL_OIDC_TRUST_ID"}
    transport = {"MODAL_EXTRA_CA_CERT_FILE", "MODAL_EXTRA_CA_CERT_DIR"}
    for name in credentials | transport:
        monkeypatch.setenv(name, "test-override")
    inherited = set(cockpit.build_exec_environment("alpha"))
    assert not (credentials | transport) & inherited
    kept = set(cockpit.build_exec_environment("alpha", keep_credential_env=True))
    assert credentials <= kept and not transport & kept
    assert cockpit.current_status()["env_credentials_override"]


@pytest.mark.parametrize(("kind", "credentials"), [
    ("access-token", {"access_token": "sample-short-lived-value"}),
    ("oidc", {"oidc_token_file": "/test/identity", "oidc_trust_id": "sample-trust"}),
])
def test_new_modal_credentials_are_recovered_redacted_and_replaced_as_a_group(cockpit, kind, credentials):
    saved = cockpit.import_profile_section("alpha", profile=None, section={**credentials, "environment": "dev"}, reason="test")
    assert saved["auth_type"] == kind
    assert all(value not in cockpit.modal.redact_for_alias(str(credentials), "alpha") for value in credentials.values())
    cockpit.config_path.write_text('[alpha]\noidc_token_file = "orphan"\nenvironment = "new"\n')
    cockpit.switch("alpha")
    assert read_toml(cockpit.config_path)["alpha"] == {**credentials, "environment": "new", "active": True}
    cockpit.add_token_account("alpha", profile=None, token_id="id", token_secret="secret")
    assert not credentials.keys() & read_toml(cockpit.config_path)["alpha"].keys()


@pytest.mark.parametrize("credentials", [
    {"oidc_token_file": "missing-trust"},
    {"oidc_trust_id": "missing-file"},
    {"access_token": ""},
    {"access_token": "test-value", "token_id": "id", "token_secret": "secret"},
])
def test_new_modal_credentials_reject_incomplete_or_mixed_imports(cockpit, credentials):
    with pytest.raises(StoreError):
        cockpit.import_profile_section("alpha", profile=None, section=credentials, reason="test")
    assert not cockpit.config_path.exists()


def test_remove_account_does_not_require_decrypting_corrupted_snapshot(cockpit):
    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    account_path = cockpit.store.account_path("alpha")
    account_path.write_text("corrupted", encoding="utf-8")

    result = cockpit.remove_account("alpha")

    assert result["alias"] == "alpha"
    assert "alpha" not in cockpit.store.load_index()["accounts"]


def test_list_accounts_survives_broken_modal_config(cockpit):
    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    cockpit.config_path.write_text("broken = [", encoding="utf-8")

    data = cockpit.list_accounts()

    assert data["active_error"] is not None
    assert data["accounts"][0]["alias"] == "alpha"
    assert data["accounts"][0]["present_in_config"] is False


def test_login_environment_scrubs_credential_and_transport_overrides(cockpit, tmp_path: Path, monkeypatch):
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

    cockpit.login_with_modal_cli("beta")

    env_flags = json.loads(marker.read_text(encoding="utf-8"))
    assert not any(env_flags.values())


def test_toml_datetime_values_round_trip_through_encrypted_snapshot(cockpit, tmp_path: Path):
    cockpit.config_path.write_text(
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
    cockpit.capture("alpha")
    cockpit.add_token_account("beta", profile=None, token_id="ak-beta", token_secret="as-beta", activate=True)
    cockpit.config_path.write_text(
        cockpit.config_path.read_text(encoding="utf-8").replace('custom_time = 2024-01-01T00:00:00Z\n', ''),
        encoding="utf-8",
    )

    result = cockpit.switch("alpha", force_snapshot=True)

    assert result.changed is True
    data = read_toml(tmp_path / ".modal.toml")
    assert data["alpha"]["custom_time"].isoformat() == "2024-01-01T00:00:00+00:00"
    assert data["alpha"]["custom_date"].isoformat() == "2024-01-02"


def test_corrupted_backup_is_reported_without_crashing_backup_listing(cockpit):
    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    backup_id = cockpit.backup_now()
    backup_path = cockpit.store.backups_dir / backup_id
    envelope = json.loads(backup_path.read_text(encoding="utf-8"))
    envelope["ciphertext"] = envelope["ciphertext"][:-8] + "AAAA"
    backup_path.write_text(json.dumps(envelope), encoding="utf-8")

    backups = cockpit.store.list_backups()

    assert backups[0]["id"] == backup_id
    assert "error" in backups[0]


def test_corrupted_account_fails_switch_but_can_be_removed(cockpit):
    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    cockpit.store.account_path("alpha").write_text("not-json", encoding="utf-8")

    with pytest.raises(CockpitError):
        cockpit.switch("alpha")

    cockpit.remove_account("alpha")
    assert cockpit.store.load_index()["accounts"] == {}


def test_corrupted_index_fails_closed(cockpit):
    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    cockpit.store.index_path.write_text("not-json", encoding="utf-8")

    with pytest.raises(StoreError):
        cockpit.list_accounts()


def test_doctor_reports_stale_plaintext_transfer_directories(cockpit):
    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    stale = cockpit.store.root / "tmp" / "volume-transfer-stale"
    stale.mkdir(parents=True)
    (stale / "plain.txt").write_text("plaintext", encoding="utf-8")

    checks = cockpit.doctor()

    temporary = [item for item in checks if item["name"] == "temporary-files"]
    assert temporary and temporary[0]["level"] == "warn"


def test_package_version_matches_project_metadata():
    import tomllib

    import modal_cockpit

    project = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text(encoding="utf-8"))

    assert modal_cockpit.__version__ == project["project"]["version"]


def test_duplicate_profile_binding_is_rejected_before_config_mutation(cockpit):
    cockpit.add_token_account("alpha", profile="shared", token_id="ak-alpha", token_secret="as-alpha", activate=True)
    before = cockpit.config_path.read_text(encoding="utf-8")

    with pytest.raises(StoreError):
        cockpit.add_token_account("beta", profile="shared", token_id="ak-beta", token_secret="as-beta")

    assert cockpit.config_path.read_text(encoding="utf-8") == before
    assert "beta" not in cockpit.store.load_index()["accounts"]


def test_corrupt_key_is_rejected_before_first_plaintext_config_write(cockpit):
    cockpit.store.ensure_layout()
    cockpit.store.key_path.write_text("not-valid-base64\n", encoding="utf-8")

    with pytest.raises(CryptoError):
        cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)

    assert not cockpit.config_path.exists()
    assert "alpha" not in cockpit.store.load_index()["accounts"]


def test_valid_json_but_semantically_corrupt_index_fails_closed(cockpit):
    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    cockpit.store.index_path.write_text('{"version":1,"current_account":null,"accounts":{"alpha":"bad"}}\n', encoding="utf-8")

    with pytest.raises(StoreError):
        cockpit.list_accounts()


def test_restore_multiple_active_backup_and_protects_newer_snapshot(cockpit):
    cockpit.add_token_account("alpha", profile=None, token_id="ak-old", token_secret="as-old", activate=True)
    backup_id = cockpit.backup_now()
    text = cockpit.config_path.read_text(encoding="utf-8").replace("ak-old", "ak-new").replace("as-old", "as-new")
    cockpit.config_path.write_text(text, encoding="utf-8")
    cockpit.sync()
    cockpit.restore_backup(backup_id)
    cockpit.ensure_profile_present("alpha")
    assert cockpit.store.load_account("alpha")["section"]["token_id"] == "ak-new"
    cockpit.sync()
    assert cockpit.store.load_account("alpha")["section"]["token_id"] == "ak-new"


def test_restore_backup_of_multiple_active_state(cockpit, tmp_path: Path):
    original = '[a]\nactive = true\n\n[b]\nactive = true\n'
    cockpit.config_path.write_text(original, encoding="utf-8")
    backup_id = cockpit.backup_now()
    cockpit.config_path.write_text('[x]\nactive = true\n', encoding="utf-8")
    cockpit.restore_backup(backup_id)
    assert cockpit.config_path.read_text(encoding="utf-8") == original


def test_partial_auth_import_and_corrupt_snapshot_fail_before_config_write(cockpit):
    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    before = cockpit.config_path.read_text(encoding="utf-8")
    with pytest.raises(StoreError):
        cockpit.import_profile_section("alpha", profile="alpha", section={"oauth_client_secret": "x"}, reason="t")
    cockpit.store.account_path("alpha").write_text("corrupted", encoding="utf-8")
    with pytest.raises(CryptoError):
        cockpit.add_token_account("alpha", profile=None, token_id="ak-new", token_secret="as-new")
    assert cockpit.config_path.read_text(encoding="utf-8") == before


def test_settings_only_or_damaged_live_auth_does_not_erase_credentialed_snapshot(cockpit):
    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    original = cockpit.config_path.read_text(encoding="utf-8")
    damaged = original.replace('token_secret = "as-alpha"\n', '')
    cockpit.config_path.write_text(damaged, encoding="utf-8")
    cockpit.ensure_profile_present("alpha")
    assert cockpit.store.load_account("alpha")["section"]["token_secret"] == "as-alpha"
    cockpit.config_path.write_text(original.replace('token_id = "ak-alpha"\n', '').replace('token_secret = "as-alpha"\n', ''), encoding="utf-8")
    cockpit.ensure_profile_present("alpha")
    assert cockpit.store.load_account("alpha")["section"]["token_id"] == "ak-alpha"


def test_reserved_type_tag_shaped_user_table_survives_snapshot(cockpit):
    cockpit.config_path.write_text(
        '[alpha]\ntoken_id="ak"\ntoken_secret="as"\nactive=true\n[alpha.metadata]\n__modal_cockpit_toml_type__="date"\nvalue="2024-01-01"\n',
        encoding="utf-8",
    )
    cockpit.capture("alpha")
    assert isinstance(cockpit.store.load_account("alpha")["section"]["metadata"], dict)


def test_inline_table_profile_can_switch(cockpit):
    cockpit.config_path.write_text('alpha = { token_id = "ak", token_secret = "as", active = true }\n', encoding="utf-8")
    cockpit.capture("alpha")
    result = cockpit.switch("alpha")
    assert result.modal_profile == "alpha"


def test_streaming_modal_output_redacts_token_like_and_exact_secret(cockpit, tmp_path: Path, monkeypatch, capfd):
    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha-secret", token_secret="as-alpha-secret", activate=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    modal = bin_dir / "modal"
    modal.write_text('#!/bin/sh\necho "ak-alpha-secret as-alpha-secret" >&2\nexit 3\n', encoding="utf-8")
    modal.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])

    with pytest.raises(ExternalCommandError):
        cockpit.modal.run("alpha", ["volume", "get"])

    captured = capfd.readouterr()
    assert "ak-alpha-secret" not in captured.err
    assert "as-alpha-secret" not in captured.err
    assert "[redacted]" in captured.err


def test_doctor_detects_orphaned_transfer_journal(cockpit, tmp_path: Path):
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
    tmp_dir = cockpit.store.root / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    (tmp_dir / "transfer-journal-99999999-deadbeef.json").write_text(json.dumps(journal), encoding="utf-8")

    checks = cockpit.doctor()
    journal_checks = [c for c in checks if c["name"] == "transfer-journal"]
    assert journal_checks
    assert journal_checks[0]["level"] == "warn"
    assert "volume-transfer-leftover" in journal_checks[0]["message"]


TWO_ACCOUNTS = (
    '[alpha]\ntoken_id = "ak-alpha"\ntoken_secret = "as-alpha"\nactive = true\n\n'
    '[beta]\ntoken_id = "ak-beta"\ntoken_secret = "as-beta"\n'
)


def seed_alpha_beta(cockpit):
    cockpit.config_path.write_text(TWO_ACCOUNTS, encoding="utf-8")
    cockpit.capture("alpha", profile="alpha")
    cockpit.capture("beta", profile="beta")


def test_switch_repairs_damaged_live_section_instead_of_erasing_snapshot(cockpit):
    seed_alpha_beta(cockpit)
    cockpit.config_path.write_text(TWO_ACCOUNTS.replace('token_secret = "as-beta"\n', ""), encoding="utf-8")

    cockpit.switch("beta")

    assert cockpit.store.load_account("beta")["section"]["token_secret"] == "as-beta"
    assert read_toml(cockpit.config_path)["beta"]["token_secret"] == "as-beta"


def test_failed_sync_keeps_restore_protection(cockpit):
    seed_alpha_beta(cockpit)
    backup_id = cockpit.backup_now()
    cockpit.config_path.write_text(TWO_ACCOUNTS.replace("as-beta", "as-beta-new"), encoding="utf-8")
    cockpit.sync()
    cockpit.restore_backup(backup_id)
    assert cockpit.store.load_index()["restore_protection"].keys() == {"beta"}

    restored = cockpit.config_path.read_text(encoding="utf-8")
    cockpit.config_path.write_text("[[broken", encoding="utf-8")
    with pytest.raises(ConfigError):
        cockpit.sync()
    assert cockpit.store.load_index().get("restore_protection")

    cockpit.config_path.write_text(restored, encoding="utf-8")
    cockpit.switch("alpha")
    assert cockpit.store.load_account("beta")["section"]["token_secret"] == "as-beta-new"


def test_restore_protection_survives_switch_and_keeps_post_restore_rotation(cockpit):
    seed_alpha_beta(cockpit)
    backup_id = cockpit.backup_now()
    cockpit.config_path.write_text(TWO_ACCOUNTS.replace("as-beta", "as-beta-new"), encoding="utf-8")
    cockpit.sync()
    cockpit.restore_backup(backup_id)

    cockpit.switch("beta")
    assert cockpit.store.load_account("beta")["section"]["token_secret"] == "as-beta-new"
    assert read_toml(cockpit.config_path)["beta"]["token_secret"] == "as-beta-new"
    assert not cockpit.store.load_index().get("restore_protection")

    cockpit.restore_backup(backup_id)
    rotated = cockpit.config_path.read_text(encoding="utf-8").replace('"as-beta"', '"as-beta-rotated"')
    cockpit.config_path.write_text(rotated, encoding="utf-8")
    cockpit.ensure_profile_present("beta")
    assert cockpit.store.load_account("beta")["section"]["token_secret"] == "as-beta-rotated"
    assert read_toml(cockpit.config_path)["beta"]["token_secret"] == "as-beta-rotated"


def test_corrupt_snapshot_of_other_account_does_not_block_switch(cockpit):
    seed_alpha_beta(cockpit)
    cockpit.store.account_path("beta").write_text("garbage", encoding="utf-8")
    result = cockpit.switch("alpha")
    assert result.modal_profile == "alpha"


def test_restore_rejects_foreign_config_backup_without_side_effects(cockpit, tmp_path: Path):
    seed_alpha_beta(cockpit)
    backup_id = cockpit.backup_now()
    other = ModalCockpit(store_home=cockpit.store.root, config_path=tmp_path / "other.toml")
    (tmp_path / "other.toml").write_text('[x]\nactive = true\n', encoding="utf-8")
    before = sorted(cockpit.store.backups_dir.glob("*.mcbackup"))

    with pytest.raises(ConfigError):
        other.restore_backup(backup_id)

    assert sorted(cockpit.store.backups_dir.glob("*.mcbackup")) == before
    assert (tmp_path / "other.toml").read_text(encoding="utf-8") == '[x]\nactive = true\n'
    assert not cockpit.store.load_index().get("restore_protection")


def test_backup_with_valid_envelope_but_wrong_digest_is_rejected(cockpit):
    from modal_cockpit.store import BACKUP_KIND, canonical_json_bytes

    seed_alpha_beta(cockpit)
    backup_id = cockpit.backup_now()
    payload = cockpit.store.read_backup(backup_id)
    payload["text"] = payload["text"].replace("as-alpha", "as-evil")
    path = cockpit.store.backups_dir / backup_id
    path.write_text(cockpit.store.cipher.encrypt(BACKUP_KIND, canonical_json_bytes(payload)), encoding="utf-8")

    with pytest.raises(StoreError):
        cockpit.store.read_backup(backup_id)
    with pytest.raises(StoreError, match="invalid backup identifier"):
        cockpit.store.read_backup("../backups/" + backup_id)


def test_config_changed_during_operation_is_not_overwritten(cockpit, monkeypatch):
    import modal_cockpit.core as core_module

    seed_alpha_beta(cockpit)
    original_render = core_module.render_toml

    def racing_render(doc):
        cockpit.config_path.write_text(TWO_ACCOUNTS + "\n[gamma]\nserver_url = 'x'\n", encoding="utf-8")
        return original_render(doc)

    monkeypatch.setattr(core_module, "render_toml", racing_render)
    with pytest.raises(ConfigError):
        cockpit.switch("beta")
    assert "gamma" in read_toml(cockpit.config_path)


def test_exec_environment_strips_terminal_forcing_variables(cockpit, monkeypatch):
    seed_alpha_beta(cockpit)
    for name in ("FORCE_COLOR", "FORCE_TERMINAL", "TTY_COMPATIBLE"):
        monkeypatch.setenv(name, "1")
    env = cockpit.build_exec_environment("alpha")
    assert not {"FORCE_COLOR", "FORCE_TERMINAL", "TTY_COMPATIBLE"} & set(env)


def test_names_with_unencodable_characters_are_rejected():
    from modal_cockpit.store import validate_name

    with pytest.raises(StoreError, match="UTF-8"):
        validate_name("\ud800", label="account name")


def test_streaming_redaction_never_splits_a_secret_across_chunks(cockpit, tmp_path: Path, capfd):
    seed_alpha_beta(cockpit)
    script = tmp_path / "emit.py"
    leaked = []
    for pad in range(7880, 7960, 3):
        script.write_text(
            f"import sys\nsys.stdout.write('x' * {pad} + ' as-beta-not-alias as-alpha ' + 'y' * 5000)\n",
            encoding="utf-8",
        )
        cockpit.modal.run_streaming_redacted([sys.executable, str(script)], dict(os.environ), "alpha")
        err = capfd.readouterr().err
        if "beta-not-alias" in err or "alpha " in err.replace("[redacted]", ""):
            leaked.append(pad)
    assert leaked == []


def test_restoring_current_state_drops_stale_protection(cockpit):
    seed_alpha_beta(cockpit)
    current_backup = cockpit.backup_now()
    cockpit.config_path.write_text(TWO_ACCOUNTS.replace("as-beta", "as-beta-new"), encoding="utf-8")
    cockpit.sync()
    newer_backup = cockpit.backup_now()
    cockpit.restore_backup(current_backup)
    assert cockpit.store.load_index().get("restore_protection")
    cockpit.restore_backup(newer_backup)
    assert not cockpit.store.load_index().get("restore_protection")


def test_failed_restore_never_marks_current_live_credentials_as_stale(cockpit, monkeypatch):
    seed_alpha_beta(cockpit)
    cockpit.config_path.write_text(TWO_ACCOUNTS.replace("as-beta", "as-beta-new"), encoding="utf-8")
    backup_id = cockpit.backup_now()

    def concurrent_change(*args, **kwargs):
        raise ConfigError("simulated concurrent modification")

    monkeypatch.setattr(cockpit, "_write_config_transaction", concurrent_change)
    with pytest.raises(ConfigError):
        cockpit.restore_backup(backup_id)
    monkeypatch.undo()

    cockpit.ensure_profile_present("beta")
    assert read_toml(cockpit.config_path)["beta"]["token_secret"] == "as-beta-new"
    assert cockpit.store.load_account("beta")["section"]["token_secret"] == "as-beta-new"


def test_explicit_sync_reports_unreadable_snapshot(cockpit):
    seed_alpha_beta(cockpit)
    cockpit.store.account_path("beta").write_text("garbage", encoding="utf-8")
    with pytest.raises(CryptoError):
        cockpit.sync()


def test_switch_reports_only_really_synced_accounts(cockpit):
    seed_alpha_beta(cockpit)
    assert "beta" not in cockpit.switch("beta", force_snapshot=True).synced_accounts
    assert "alpha" in cockpit.switch("alpha").synced_accounts


def test_remove_drops_restore_protection_entry(cockpit):
    seed_alpha_beta(cockpit)
    backup_id = cockpit.backup_now()
    cockpit.config_path.write_text(TWO_ACCOUNTS.replace("as-beta", "as-beta-new"), encoding="utf-8")
    cockpit.sync()
    cockpit.restore_backup(backup_id)
    cockpit.remove_account("beta")
    assert "beta" not in (cockpit.store.load_index().get("restore_protection") or {})


def test_second_restore_of_same_old_section_keeps_protection(cockpit):
    seed_alpha_beta(cockpit)
    first = cockpit.backup_now()
    second = cockpit.backup_now()
    cockpit.config_path.write_text(TWO_ACCOUNTS.replace("as-beta", "as-beta-new"), encoding="utf-8")
    cockpit.sync()
    cockpit.restore_backup(first)
    cockpit.restore_backup(second)
    cockpit.ensure_profile_present("beta")
    assert cockpit.store.load_account("beta")["section"]["token_secret"] == "as-beta-new"


def test_repair_keeps_newer_complete_live_token_and_drops_conflicting_oauth(cockpit):
    seed_alpha_beta(cockpit)
    damaged = TWO_ACCOUNTS.replace('token_secret = "as-beta"\n', 'token_secret = "as-beta-new"\noauth_refresh_token = "x"\n')
    cockpit.config_path.write_text(damaged, encoding="utf-8")

    cockpit.ensure_profile_present("beta")

    beta = read_toml(cockpit.config_path)["beta"]
    assert beta["token_secret"] == "as-beta-new"
    assert "oauth_refresh_token" not in beta
    assert cockpit.store.load_account("beta")["section"]["token_secret"] == "as-beta-new"


def test_restore_keeps_restored_settings_but_never_regresses_credentials(cockpit):
    seed_alpha_beta(cockpit)
    with_setting = TWO_ACCOUNTS.replace('[beta]\n', '[beta]\nenvironment = "restored-env"\n')
    cockpit.config_path.write_text(with_setting, encoding="utf-8")
    cockpit.sync()
    backup_id = cockpit.backup_now()
    cockpit.config_path.write_text(TWO_ACCOUNTS.replace("as-beta", "as-beta-new"), encoding="utf-8")
    cockpit.sync()
    cockpit.restore_backup(backup_id)

    edited = cockpit.config_path.read_text(encoding="utf-8").replace('"restored-env"', '"edited-after-restore"')
    cockpit.config_path.write_text(edited, encoding="utf-8")
    cockpit.switch("beta")

    beta = read_toml(cockpit.config_path)["beta"]
    assert beta["token_secret"] == "as-beta-new"
    assert beta["environment"] == "edited-after-restore"
    assert cockpit.store.load_account("beta")["section"]["token_secret"] == "as-beta-new"


def test_restore_does_not_protect_snapshot_older_than_backup(cockpit, monkeypatch):
    import modal_cockpit.store as store_module

    clock = iter(f"2026-01-01T00:00:{second:02d}Z" for second in range(60))
    monkeypatch.setattr(store_module, "utc_now", lambda: next(clock))
    seed_alpha_beta(cockpit)
    old_backup = cockpit.backup_now()
    cockpit.config_path.write_text(TWO_ACCOUNTS.replace("as-beta", "as-beta-unsynced"), encoding="utf-8")
    newer_backup = cockpit.backup_now()
    cockpit.restore_backup(old_backup)
    cockpit.restore_backup(newer_backup)

    cockpit.ensure_profile_present("beta")
    assert read_toml(cockpit.config_path)["beta"]["token_secret"] == "as-beta-unsynced"


def test_streaming_output_is_shown_promptly_not_buffered(cockpit, tmp_path: Path):
    import select
    import threading

    seed_alpha_beta(cockpit)
    script = tmp_path / "slow.py"
    script.write_text("import sys, time\nprint('open this URL', flush=True)\ntime.sleep(5)\n", encoding="utf-8")
    read_fd, write_fd = os.pipe()
    saved = os.dup(2)
    os.dup2(write_fd, 2)
    try:
        worker = threading.Thread(
            target=cockpit.modal.run_streaming_redacted, args=([sys.executable, str(script)], dict(os.environ), "alpha")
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


def test_login_output_is_redacted(cockpit, tmp_path: Path, monkeypatch, capfd):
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

    cockpit.login_with_modal_cli("beta", activate=True)

    captured = capfd.readouterr()
    assert "leakedsecret456" not in captured.out + captured.err
    assert "leakedtoken123" not in captured.out + captured.err


def test_switch_without_changes_does_not_create_backup(cockpit):
    seed_alpha_beta(cockpit)
    cockpit.switch("beta")
    before = sorted(cockpit.store.backups_dir.glob("*.mcbackup"))

    result = cockpit.switch("beta")

    assert result.changed is False
    assert result.backup_id is None
    assert sorted(cockpit.store.backups_dir.glob("*.mcbackup")) == before


@pytest.mark.parametrize(
    "config",
    [
        'alpha.token_id = "ak-alpha"\nalpha.token_secret = "as-alpha"\n\n[beta]\ntoken_id = "ak-beta"\ntoken_secret = "as-beta"\nactive = true\n',
        '[alpha]\ntoken_id = "ak-alpha"\ntoken_secret = "as-alpha"\n\n[beta]\ntoken_id = "ak-beta"\ntoken_secret = "as-beta"\nactive = true\n\n[alpha.extra]\nkey = 1\n',
    ],
)
def test_switch_supports_dotted_and_out_of_order_profile_tables(cockpit, config):
    cockpit.config_path.write_text(config, encoding="utf-8")
    cockpit.capture("alpha", profile="alpha")
    cockpit.capture("beta", profile="beta")
    before = read_toml(cockpit.config_path)

    cockpit.switch("alpha")

    after = read_toml(cockpit.config_path)
    assert after["alpha"].pop("active") is True
    assert before["beta"].pop("active") is True
    assert after == before
    with pytest.raises(ConfigError, match="one regular"):
        cockpit.switch("alpha", force_snapshot=True)
    assert read_toml(cockpit.config_path)["alpha"]["active"] is True


def test_lock_files_are_private_even_with_permissive_umask(cockpit):
    previous = os.umask(0)
    try:
        seed_alpha_beta(cockpit)
        cockpit.switch("beta")
    finally:
        os.umask(previous)
    for path in cockpit.store.root.rglob("*"):
        assert stat.S_IMODE(path.lstat().st_mode) & 0o077 == 0, path


def test_doctor_reports_interrupted_config_write_leftovers(cockpit):
    seed_alpha_beta(cockpit)
    leftover = cockpit.config_path.parent / f".{cockpit.config_path.name}.123.abc.tmp"
    leftover.write_text("token_secret = 'as-alpha'\n", encoding="utf-8")
    checks = {item["name"]: item for item in cockpit.doctor()}
    assert checks["config-temp-files"]["level"] == "warn"
    assert "as-alpha" not in checks["config-temp-files"]["message"]


def test_interrupted_atomic_write_removes_its_temp_file(tmp_path: Path, monkeypatch):
    import modal_cockpit.atomic as atomic_module

    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(atomic_module.os, "replace", interrupted)
    target = tmp_path / "secret.toml"
    with pytest.raises(KeyboardInterrupt):
        atomic_module.write_text_atomic(target, "token_secret = 'x'\n")
    assert list(tmp_path.iterdir()) == []


def automatic_and_manual(cockpit) -> tuple[list[str], list[str]]:
    from modal_cockpit.store import is_automatic_backup

    names = sorted(path.name for path in cockpit.store.backups_dir.glob("*.mcbackup"))
    return [name for name in names if is_automatic_backup(name)], [name for name in names if not is_automatic_backup(name)]


def test_automatic_backups_are_limited_and_manual_ones_are_kept(cockpit, monkeypatch):
    monkeypatch.setenv("MODAL_COCKPIT_BACKUP_KEEP", "3")
    seed_alpha_beta(cockpit)
    cockpit.capture("alpha", profile="alpha")
    cockpit.capture("beta", profile="beta")
    manual = [cockpit.backup_now(), cockpit.backup_now(reason="before-upgrade")]

    created = [cockpit.switch(alias).backup_id for alias in ("beta", "alpha", "beta", "alpha", "beta")]

    automatic, kept_manual = automatic_and_manual(cockpit)
    assert automatic == created[-3:], "the newest three automatic backups remain"
    assert kept_manual == sorted(manual), "manual backups are never deleted automatically"
    assert "manual-before-upgrade" in manual[1]
    restored = cockpit.restore_backup(manual[0])
    assert restored in automatic_and_manual(cockpit)[0]
    assert read_toml(cockpit.config_path)["alpha"]["active"] is True


def test_backup_limit_setting(cockpit, monkeypatch):
    from modal_cockpit.store import automatic_backup_limit, is_automatic_backup

    assert automatic_backup_limit() == 20
    monkeypatch.setenv("MODAL_COCKPIT_BACKUP_KEEP", "all")
    assert automatic_backup_limit() is None
    seed_alpha_beta(cockpit)
    cockpit.capture("alpha", profile="alpha")
    cockpit.capture("beta", profile="beta")
    for alias in ("beta", "alpha") * 12:
        cockpit.switch(alias)
    assert len(automatic_and_manual(cockpit)[0]) == 24

    assert is_automatic_backup("20261125T121633123456Z-abcdef123456-before-switch-dk52.mcbackup")
    assert is_automatic_backup("20261125T121633123456Z-abcdef123456-before-restore.mcbackup")
    assert not is_automatic_backup("20261125T121633123456Z-abcdef123456-manual.mcbackup")
    assert not is_automatic_backup("20261125T121633123456Z-abcdef123456-my-before-note.mcbackup")


@pytest.mark.parametrize("value", ["0", "-1", "many", "1.5"])
def test_invalid_backup_limit_stops_before_the_config_changes(cockpit, monkeypatch, value):
    seed_alpha_beta(cockpit)
    cockpit.capture("alpha", profile="alpha")
    cockpit.capture("beta", profile="beta")
    before = cockpit.config_path.read_text(encoding="utf-8")
    monkeypatch.setenv("MODAL_COCKPIT_BACKUP_KEEP", value)

    with pytest.raises(StoreError, match="MODAL_COCKPIT_BACKUP_KEEP must be a positive number or 'all'"):
        cockpit.switch("beta")

    assert cockpit.config_path.read_text(encoding="utf-8") == before
    assert list(cockpit.store.backups_dir.glob("*.mcbackup")) == []
    manual = cockpit.backup_now()
    assert automatic_and_manual(cockpit) == ([], [manual]), "a manual backup does not depend on the limit"


def test_doctor_counts_automatic_and_manual_backups(cockpit, monkeypatch):
    seed_alpha_beta(cockpit)
    cockpit.capture("alpha", profile="alpha")
    cockpit.capture("beta", profile="beta")
    cockpit.backup_now()
    cockpit.switch("beta")
    cockpit.switch("alpha")

    (check,) = [item for item in cockpit.doctor() if item["name"] == "backups"]
    assert check["level"] == "ok"
    assert "2 automatic (the newest 20 are kept), 1 manual" in check["message"]

    monkeypatch.setenv("MODAL_COCKPIT_BACKUP_KEEP", "nonsense")
    (check,) = [item for item in cockpit.doctor() if item["name"] == "backups"]
    assert check["level"] == "error"


def command_check(cockpit) -> dict:
    (check,) = [item for item in cockpit.doctor() if item["name"] == "command"]
    return check


def test_doctor_says_whether_the_command_is_on_path_and_in_which_version(cockpit, tmp_path: Path, monkeypatch):
    import modal_cockpit

    bin_dir = tmp_path / "user-bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin")

    missing = command_check(cockpit)
    assert missing["level"] == "ok", "running from a checkout is not a fault"
    assert "is not on PATH" in missing["message"] and "uv tool install git+https://github.com/dkzzum/modal-cockpit" in missing["message"]

    installed = bin_dir / "modal-cockpit"
    installed.write_text(f"#!/bin/sh\necho 'modal-cockpit {modal_cockpit.__version__}'\n", encoding="utf-8")
    installed.chmod(0o755)
    same = command_check(cockpit)
    assert same["level"] == "ok" and str(installed) in same["message"]

    installed.write_text("#!/bin/sh\necho 'modal-cockpit 0.2.2'\n", encoding="utf-8")
    other = command_check(cockpit)
    assert other["level"] == "warn"
    assert "is version 0.2.2, but this one is " + modal_cockpit.__version__ in other["message"]

    installed.write_text("#!/bin/sh\nexit 3\n", encoding="utf-8")
    assert command_check(cockpit)["level"] == "ok", "a command that cannot be asked is not reported as another version"
