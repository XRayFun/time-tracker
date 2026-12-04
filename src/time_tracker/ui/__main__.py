"""Точка запуска desktop GUI: backend, значок приложения и режим system tray."""

from __future__ import annotations

import sys
from collections.abc import Sequence

from PySide6.QtWidgets import QApplication

from time_tracker.ui.api_client import DEFAULT_BASE_URL, ApiClient
from time_tracker.ui.backend_process import BackendProcess
from time_tracker.ui.icons import load_app_icon, set_windows_app_id
from time_tracker.ui.main_window import MainWindow


def minimized_start_requested(arguments: Sequence[str] | None = None) -> bool:
    args = sys.argv[1:] if arguments is None else list(arguments)
    return "--start-minimized" in args


def main() -> int:
    set_windows_app_id()
    app = QApplication(sys.argv)
    app.setApplicationName("Time Tracker")
    app.setApplicationDisplayName("Учёт рабочего времени")
    app.setOrganizationName("XRayFun")
    app.setWindowIcon(load_app_icon())
    app.setQuitOnLastWindowClosed(False)

    backend = BackendProcess(DEFAULT_BASE_URL)
    if not backend.ensure_running():
        from PySide6.QtWidgets import QMessageBox

        QMessageBox.critical(
            None,
            "Учёт рабочего времени",
            "Не удалось запустить backend. Проверьте журналы в data/logs.",
        )
        return 1
    window = MainWindow(ApiClient(DEFAULT_BASE_URL))
    if minimized_start_requested():
        window.minimize_to_tray()
    else:
        window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
