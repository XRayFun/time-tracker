from __future__ import annotations

from pathlib import Path

from time_tracker.ui import autostart


def test_frozen_autostart_uses_actual_gui_executable_not_internal_path(
    monkeypatch, tmp_path: Path
) -> None:
    executable = tmp_path / "relocated" / "ui.exe"
    monkeypatch.setattr(autostart.sys, "frozen", True, raising=False)
    monkeypatch.setattr(autostart.sys, "executable", str(executable))
    # Такое размещение было бы ошибочным источником пути до исправления.
    monkeypatch.setattr(
        autostart,
        "__file__",
        str(tmp_path / "relocated" / "_internal" / "time_tracker" / "ui" / "autostart.py"),
    )
    command = autostart.resolve_command()
    assert command == f'"{executable.resolve()}" --start-minimized'
    assert "_internal" not in command
    assert "-m time_tracker.ui.__main__" not in command
