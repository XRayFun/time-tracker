"""Тесты автозапуска: fake-стор вместо реестра, без Windows-специфики."""

from __future__ import annotations

import pytest

from time_tracker.ui import autostart
from time_tracker.ui.autostart import (
    START_ARG,
    VALUE_NAME,
    AutostartController,
    resolve_command,
)


class FakeStore:
    """Реестр в памяти; delete отсутствующего значения молча успешен."""

    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    def get(self, name: str) -> str | None:
        return self.values.get(name)

    def set(self, name: str, value: str) -> None:
        self.values[name] = value

    def delete(self, name: str) -> None:
        self.values.pop(name, None)


@pytest.fixture()
def store() -> FakeStore:
    return FakeStore()


@pytest.fixture()
def controller(store: FakeStore) -> AutostartController:
    return AutostartController(store, command="C:\\tt\\ui.exe --start-minimized")


def test_initially_disabled(controller: AutostartController) -> None:
    assert controller.is_enabled() is False


def test_set_enabled_roundtrip_with_readback(controller: AutostartController, store: FakeStore) -> None:
    assert controller.set_enabled(True) is True
    assert store.values[VALUE_NAME] == "C:\\tt\\ui.exe --start-minimized"
    assert controller.is_enabled() is True
    assert controller.set_enabled(False) is True
    assert VALUE_NAME not in store.values
    assert controller.is_enabled() is False


def test_is_enabled_requires_exact_command(controller: AutostartController, store: FakeStore) -> None:
    store.set(VALUE_NAME, '"C:\\other\\ui.exe" --start-minimized')
    assert controller.is_enabled() is False
    store.set(VALUE_NAME, "C:\\tt\\ui.exe --start-minimized ")
    assert controller.is_enabled() is False


def test_resolve_command_contains_start_flag() -> None:
    command = resolve_command()
    assert command.endswith(START_ARG)
    assert "ui.exe" in command or "time_tracker.ui.__main__" in command


def test_resolve_command_prefers_dist_exe(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    exe = tmp_path / "dist" / "ui" / "ui.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    monkeypatch.setattr(autostart, "__file__", str(tmp_path / "src" / "time_tracker" / "ui" / "autostart.py"))
    command = resolve_command()
    assert command.startswith(f'"{exe}"')
    assert command.endswith(START_ARG)


def test_non_windows_without_store_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(autostart.sys, "platform", "linux")
    with pytest.raises(RuntimeError, match="только на Windows"):
        AutostartController()


def test_default_controller_uses_resolved_command(store: FakeStore) -> None:
    controller = AutostartController(store)
    assert controller.command == resolve_command()
    controller.set_enabled(True)
    assert controller.is_enabled() is True
