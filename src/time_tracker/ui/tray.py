"""System tray: одиночный клик переключает учёт, меню управляет окном."""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtWidgets import QMenu, QSystemTrayIcon

from .icons import load_app_icon


class TrayController:
    def __init__(
        self,
        window,
        *,
        on_toggle: Callable[[], None],
        on_exit: Callable[[], None],
        on_settings: Callable[[], None] | None = None,
    ) -> None:
        self._window = window
        self._on_toggle = on_toggle
        self._on_exit = on_exit
        self._on_settings = on_settings
        self._enabled = False
        self._active = False
        self.icon = QSystemTrayIcon(load_app_icon(), parent=window)
        self.icon.setToolTip("Time Tracker — подключение к backend…")

        self.menu = QMenu(window)
        self.show_action = self.menu.addAction("Открыть Time Tracker")
        self.show_action.triggered.connect(self.show_window)
        self.toggle_action = self.menu.addAction("Переключить учёт")
        self.toggle_action.triggered.connect(self._on_toggle)
        self.settings_action = None
        if on_settings is not None:
            self.settings_action = self.menu.addAction("Настройки…")
            self.settings_action.triggered.connect(on_settings)
        self.menu.addSeparator()
        self.exit_action = self.menu.addAction("Выход")
        self.exit_action.triggered.connect(self._on_exit)
        self.icon.setContextMenu(self.menu)
        self.icon.activated.connect(self._on_activated)
        self.set_state(active=False, backend_available=False, enabled=False)

    @staticmethod
    def available() -> bool:
        return QSystemTrayIcon.isSystemTrayAvailable()

    def show(self) -> None:
        self.icon.show()

    def hide(self) -> None:
        self.icon.hide()

    def show_window(self) -> None:
        self._window.showNormal()
        self._window.show()
        self._window.raise_()
        self._window.activateWindow()

    def set_state(self, *, active: bool, backend_available: bool, enabled: bool) -> None:
        self._active = active
        self._enabled = enabled
        self.toggle_action.setText("Завершить учёт" if active else "Начать учёт")
        self.toggle_action.setEnabled(enabled)
        if not backend_available:
            tooltip = "Time Tracker — backend недоступен"
        elif active:
            tooltip = "Time Tracker — работа идёт; клик — завершить учёт"
        else:
            tooltip = "Time Tracker — работа не идёт; клик — начать учёт"
        self.icon.setToolTip(tooltip)

    def _on_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        # Только одиночный левый клик; правая кнопка открывает меню Qt,
        # средняя и двойной клик не должны производить два Start/Stop.
        if reason == QSystemTrayIcon.ActivationReason.Trigger and self._enabled:
            self._on_toggle()
