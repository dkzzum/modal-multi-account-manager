from __future__ import annotations

import json
import os
import sys
import tomllib
from pathlib import Path

import pytest

from modal_multi_account_manager import i18n
from modal_multi_account_manager.core import ModalMultiAccountManager


@pytest.fixture(autouse=True)
def default_language(monkeypatch):
    """Every test starts in English, whatever the developer's shell or an earlier test selected."""

    monkeypatch.delenv(i18n.LANGUAGE_ENV, raising=False)
    i18n.set_language(i18n.DEFAULT_LANGUAGE)
    yield
    i18n.set_language(i18n.DEFAULT_LANGUAGE)


@pytest.fixture
def manager(tmp_path: Path) -> ModalMultiAccountManager:
    return ModalMultiAccountManager(store_home=tmp_path / "store", config_path=tmp_path / ".modal.toml")


class FakeModal:
    """The fake ``modal`` package from ``tests/fake_modal``, wired in as the SDK that modal-multi-account-manager drives."""

    def __init__(self, tmp_path: Path, monkeypatch):
        self.state_path = tmp_path / "fake-modal-state.json"
        self.log_path = tmp_path / "fake-modal-log.jsonl"
        package = str(Path(__file__).parent / "fake_modal")
        monkeypatch.setenv("MODAL_MULTI_ACCOUNT_MANAGER_MODAL_PYTHON", sys.executable)
        monkeypatch.setenv("PYTHONPATH", package + os.pathsep + os.environ.get("PYTHONPATH", ""))
        monkeypatch.setenv("FAKE_MODAL_STATE", str(self.state_path))
        monkeypatch.setenv("FAKE_MODAL_LOG", str(self.log_path))
        self.write({"profiles": {}})

    def write(self, state: dict) -> None:
        state.setdefault("tokens", {"ak-alpha": "alpha", "ak-beta": "beta"})
        self.state_path.write_text(json.dumps(state), encoding="utf-8")

    def read(self) -> dict:
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def change(self, **changes) -> None:
        self.write({**self.read(), **changes})

    def volumes(self, profile: str) -> dict:
        return self.read()["profiles"][profile]["volumes"]

    def set_file(self, profile: str, volume: str, path: str, content) -> None:
        state = self.read()
        state["profiles"][profile]["volumes"][volume][path] = content
        self.write(state)

    def log(self, *ops: str) -> list[dict]:
        if not self.log_path.exists():
            return []
        records = [json.loads(line) for line in self.log_path.read_text(encoding="utf-8").splitlines()]
        return [record for record in records if not ops or record["op"] in ops]

    def clear_log(self) -> None:
        self.log_path.unlink(missing_ok=True)


@pytest.fixture
def fake_modal(tmp_path: Path, monkeypatch) -> FakeModal:
    return FakeModal(tmp_path, monkeypatch)


def read_toml(path: Path) -> dict:
    with path.open("rb") as handle:
        return tomllib.load(handle)
