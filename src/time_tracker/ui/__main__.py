"""Точка запуска desktop GUI: backend, значок приложения и режим system tray."""

from __future__ import annotations

import sys
from collections.abc import Sequence
from typing import Any

from PySide6.QtWidgets import QApplication

from time_tracker.storage.config import LOCAL_MODE, apply_environment, load_connection
from time_tracker.storage.identity import resolve_installation_id
from time_tracker.ui.api_client import ApiClient
from time_tracker.ui.backend_process import BackendProcess
from time_tracker.ui.i18n import install_standard_texts, load_saved_language, tr
from time_tracker.ui.icons import load_app_icon, set_windows_app_id
from time_tracker.ui.main_window import MainWindow


def minimized_start_requested(arguments: Sequence[str] | None = None) -> bool:
    args = sys.argv[1:] if arguments is None else list(arguments)
    return "--start-minimized" in args


def start_minimized_from_settings(settings: Any) -> bool:
    """Профиль определяет только будущий режим окна; default для старых данных — tray."""
    if not isinstance(settings, dict) or not isinstance(settings.get("schedule"), dict):
        return True
    return bool(settings["schedule"].get("start_minimized", True))


def main() -> int:
    set_windows_app_id()
    connection = load_connection()
    apply_environment(connection)
    load_saved_language()
    app = QApplication(sys.argv)
    app.setApplicationName("Time Tracker")
    app.setApplicationDisplayName(tr("Учёт рабочего времени"))
    app.setOrganizationName("XRayFun")
    app.setWindowIcon(load_app_icon())
    app.setQuitOnLastWindowClosed(False)
    install_standard_texts(app)

    backend = BackendProcess(
        connection.backend_url,
        start_local=connection.mode == LOCAL_MODE,
    )
    if not backend.ensure_running():
        from PySide6.QtWidgets import QMessageBox

        QMessageBox.critical(
            None,
            tr("Учёт рабочего времени"),
            tr("Не удалось запустить backend. Проверьте журналы в data/logs."),
        )
        return 1
    installation_id = resolve_installation_id(
        connection.runtime_directory / "data" / "installation-id"
    )
    client = ApiClient(connection.backend_url, installation_id=installation_id)
    try:
        minimized = start_minimized_from_settings(client.get_default_settings())
    except Exception:
        # Backend health достаточна для работы: при сбое чтения профиля — старое окно в tray.
        minimized = True
    minimized = minimized_start_requested() or minimized
    window = MainWindow(client, start_minimized=minimized)
    if minimized:
        window.minimize_to_tray()
    else:
        window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
