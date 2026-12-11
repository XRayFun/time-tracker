"""System tray: одиночный клик переключает учёт, меню управляет окном."""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtWidgets import QMenu, QSystemTrayIcon

from .i18n import language_manager, tr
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
        self._backend_available = False
        self.icon = QSystemTrayIcon(load_app_icon(), parent=window)
        self.icon.setToolTip(tr("Time Tracker — подключение к backend…"))

        self.menu = QMenu(window)
        self.show_action = self.menu.addAction(tr("Открыть Time Tracker"))
        self.show_action.triggered.connect(self.show_window)
        self.toggle_action = self.menu.addAction(tr("Переключить учёт"))
        self.toggle_action.triggered.connect(self._on_toggle)
        self.settings_action = None
        if on_settings is not None:
            self.settings_action = self.menu.addAction(tr("Настройки…"))
            self.settings_action.triggered.connect(on_settings)
        self.menu.addSeparator()
        self.exit_action = self.menu.addAction(tr("Выход"))
        self.exit_action.triggered.connect(self._on_exit)
        self.icon.setContextMenu(self.menu)
        self.icon.activated.connect(self._on_activated)
        self.set_state(active=False, backend_available=False, enabled=False)
        language_manager().language_changed.connect(self.retranslate)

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

    def retranslate(self) -> None:
        self.show_action.setText(tr("Открыть Time Tracker"))
        if self.settings_action is not None:
            self.settings_action.setText(tr("Настройки…"))
        self.exit_action.setText(tr("Выход"))
        self.toggle_action.setText(tr("Завершить учёт") if self._active else tr("Начать учёт"))
        self.toggle_action.setEnabled(self._enabled)
        if not self._backend_available:
            tooltip = tr("Time Tracker — backend недоступен")
        elif self._active:
            tooltip = tr("Time Tracker — работа идёт; клик — завершить учёт")
        else:
            tooltip = tr("Time Tracker — работа не идёт; клик — начать учёт")
        self.icon.setToolTip(tooltip)

    def set_state(self, *, active: bool, backend_available: bool, enabled: bool) -> None:
        self._active = active
        self._enabled = enabled
        self._backend_available = backend_available
        self.retranslate()

    def _on_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        # Только одиночный левый клик; правая кнопка открывает меню Qt,
        # средняя и двойной клик не должны производить два Start/Stop.
        if reason == QSystemTrayIcon.ActivationReason.Trigger and self._enabled:
            self._on_toggle()
