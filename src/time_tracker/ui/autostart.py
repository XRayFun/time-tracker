"""Автозапуск приложения: элемент Run в HKCU (только Windows).

Каноника: раздел ``HKEY_CURRENT_USER\\Software\\Microsoft\\Windows\\CurrentVersion\\Run``,
значение ``TimeTracker`` с командой запуска свёрнутого приложения:
``dist\\ui\\ui.exe --start-minimized`` либо (без сборки) venv-интерпретатор
``pythonw -m time_tracker.ui.__main__ --start-minimized``.

Доступ к реестру инжектируется (AutostartStore) — тесты подменяют стор
в памяти и никогда не трогают настоящий реестр.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Protocol

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE_NAME = "TimeTracker"
START_ARG = "--start-minimized"


class AutostartStore(Protocol):
    """Минимальный контракт доступа к строковым значениям реестра."""

    def get(self, name: str) -> str | None: ...

    def set(self, name: str, value: str) -> None: ...

    def delete(self, name: str) -> None: ...


class WinRegStore:
    """Реальный HKCU-стор через winreg (только Windows, без повышенных прав)."""

    def __init__(self) -> None:
        import winreg  # noqa: PLC0415 - доступен только на Windows

        self._winreg = winreg

    def get(self, name: str) -> str | None:
        try:
            with self._winreg.OpenKey(self._winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
                value, _type = self._winreg.QueryValueEx(key, name)
        except FileNotFoundError:
            return None
        except OSError:
            return None
        return str(value)

    def set(self, name: str, value: str) -> None:
        with self._winreg.CreateKey(self._winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            self._winreg.SetValueEx(key, name, 0, self._winreg.REG_SZ, value)

    def delete(self, name: str) -> None:
        try:
            with self._winreg.OpenKey(
                self._winreg.HKEY_CURRENT_USER, RUN_KEY, 0, self._winreg.KEY_SET_VALUE
            ) as key:
                self._winreg.DeleteValue(key, name)
        except FileNotFoundError:
            return


def resolve_command(minimized: bool = True) -> str:
    """Команда запуска EXE/pythonw с независимым флагом сворачивания."""
    if not isinstance(minimized, bool):
        raise ValueError("minimized должен быть Boolean")
    suffix = f" {START_ARG}" if minimized else ""
    if getattr(sys, "frozen", False):
        # В PyInstaller __file__ указывает внутри _internal, а не на проект:
        # sys.executable — фактический текущий gui.exe даже после переноса dist.
        executable = Path(sys.executable).resolve()
        return f'"{executable}"{suffix}'
    root = Path(__file__).resolve().parents[3]
    exe = root / "dist" / "ui" / "ui.exe"
    if exe.is_file():
        return f'"{exe}"{suffix}'
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    interpreter = pythonw if pythonw.is_file() else Path(sys.executable)
    return f'"{interpreter}" -m time_tracker.ui.__main__{suffix}'


class AutostartController:
    """Включение/проверка автозапуска через Run-элемент HKCU.

    ``is_enabled`` истинно только при точном совпадении сохранённой команды
    с ожидаемой; ``set_enabled`` переписывает значение и проверяет запись
    обратным чтением. На не-Windows платформах (без инжектированного стора)
    конструктор бросает ``RuntimeError`` с понятным сообщением.
    """

    def __init__(
        self,
        store: AutostartStore | None = None,
        *,
        command: str | None = None,
        start_minimized: bool = True,
    ) -> None:
        if store is None:
            if sys.platform != "win32":
                raise RuntimeError(
                    "Автозапуск поддерживается только на Windows "
                    "(HKCU\\...\\CurrentVersion\\Run)."
                )
            store = WinRegStore()
        self._store = store
        self._command = command or resolve_command(start_minimized)

    @property
    def command(self) -> str:
        return self._command

    def is_enabled(self) -> bool:
        return self._store.get(VALUE_NAME) == self._command

    def configure_start_minimized(self, minimized: bool) -> None:
        """Обновить только ожидаемую команду, НЕ меняя реестр/видимость сейчас."""
        self._command = resolve_command(minimized)

    def set_enabled(self, enabled: bool, *, minimized: bool | None = None) -> bool:
        """Независимо применить регистрацию и режим сворачивания с readback."""
        if enabled:
            if minimized is not None:
                self._command = resolve_command(minimized)
            self._store.set(VALUE_NAME, self._command)
        else:
            self._store.delete(VALUE_NAME)
        if self.is_enabled() != enabled:
            raise RuntimeError(
                "Не удалось применить автозапуск: значение в реестре "
                "не совпало с ожидаемым после записи."
            )
        return True
