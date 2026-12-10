from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from modal_cockpit import i18n
from modal_cockpit.core import ModalCockpit


@pytest.fixture(autouse=True)
def default_language(monkeypatch):
    """Every test starts in English, whatever the developer's shell or an earlier test selected."""

    monkeypatch.delenv(i18n.LANGUAGE_ENV, raising=False)
    i18n.set_language(i18n.DEFAULT_LANGUAGE)
    yield
    i18n.set_language(i18n.DEFAULT_LANGUAGE)


@pytest.fixture
def cockpit(tmp_path: Path) -> ModalCockpit:
    return ModalCockpit(store_home=tmp_path / "store", config_path=tmp_path / ".modal.toml")


def read_toml(path: Path) -> dict:
    with path.open("rb") as handle:
        return tomllib.load(handle)
