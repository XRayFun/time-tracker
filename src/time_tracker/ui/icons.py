"""Единая иконка панели задач и system tray для source и PyInstaller."""

from __future__ import annotations

import sys
from pathlib import Path

from PySide6.QtGui import QIcon

from time_tracker.paths import project_root


def icon_path() -> Path:
    candidates: list[Path] = []
    bundle = getattr(sys, "_MEIPASS", None)
    if bundle:
        candidates.append(Path(bundle) / "assets" / "time-tracker.ico")
    # В source-режиме ассеты принадлежат коду, а не настраиваемому runtime root.
    candidates.append(Path(__file__).resolve().parents[3] / "assets" / "time-tracker.ico")
    # При обычной установке wheel ресурсы находятся внутри самого пакета.
    candidates.append(Path(__file__).resolve().parent.parent / "assets" / "time-tracker.ico")
    candidates.append(project_root() / "assets" / "time-tracker.ico")
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise FileNotFoundError("Не найден assets/time-tracker.ico; выполните scripts/generate_icons.py")


def load_app_icon() -> QIcon:
    icon = QIcon(str(icon_path()))
    if icon.isNull():
        raise RuntimeError(f"Не удалось загрузить иконку: {icon_path()}")
    return icon


def set_windows_app_id() -> None:
    """Группирует окна и задаёт иконку на панели задач Windows."""
    if sys.platform != "win32":
        return
    import ctypes

    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("XRayFun.TimeTracker")
    except (AttributeError, OSError):
        # QWindow и файл EXE всё равно содержат иконку как запасной путь.
        pass
