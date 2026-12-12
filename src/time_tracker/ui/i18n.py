"""Runtime-локализация GUI: шесть языков, QLocale и живая смена языка."""

from __future__ import annotations

from datetime import date
from typing import Iterator

from PySide6.QtCore import QDate, QEvent, QLocale, QObject, Signal
from PySide6.QtWidgets import QApplication, QDialogButtonBox, QMessageBox

from .i18n_catalog import TRANSLATIONS
from .i18n_storage import STORAGE_TRANSLATIONS
from .preferences import UiPreferences

LANGUAGE_RU = "ru"
DEFAULT_LANGUAGE = LANGUAGE_RU
SUPPORTED_LANGUAGES = (
    ("ru", "Русский"),
    ("en", "English"),
    ("es", "Español"),
    ("fr", "Français"),
    ("zh", "中文（简体）"),
    ("ja", "日本語"),
)
LANGUAGE_CODES = frozenset(code for code, _name in SUPPORTED_LANGUAGES)

_LOCALES = {
    "ru": QLocale(QLocale.Russian, QLocale.Russia),
    "en": QLocale(QLocale.English, QLocale.UnitedStates),
    "es": QLocale(QLocale.Spanish, QLocale.Spain),
    "fr": QLocale(QLocale.French, QLocale.France),
    "zh": QLocale(QLocale.Chinese, QLocale.China),
    "ja": QLocale(QLocale.Japanese, QLocale.Japan),
}
_DATE_FORMATS = {
    "ru": "dd.MM.yyyy",
    "en": "MM/dd/yyyy",
    "es": "dd/MM/yyyy",
    "fr": "dd/MM/yyyy",
    "zh": "yyyy/MM/dd",
    "ja": "yyyy/MM/dd",
}
_LANGUAGE_SETTINGS = {
    "en": {
        "Интерфейс": "Interface",
        "Да": "Yes",
        "Нет": "No",
        "ОК": "OK",
        "Язык:": "Language:",
        "Выбор языка применяется сразу.": "The language selection is applied immediately.",
        "Не удалось сохранить язык: {message}": "Failed to save the language: {message}",
    },
    "es": {
        "Интерфейс": "Interfaz",
        "Да": "Sí",
        "Нет": "No",
        "ОК": "Aceptar",
        "Язык:": "Idioma:",
        "Выбор языка применяется сразу.": "La selección del idioma se aplica inmediatamente.",
        "Не удалось сохранить язык: {message}": "No se pudo guardar el idioma: {message}",
    },
    "fr": {
        "Интерфейс": "Interface",
        "Да": "Oui",
        "Нет": "Non",
        "ОК": "OK",
        "Язык:": "Langue :",
        "Выбор языка применяется сразу.": "Le choix de la langue est appliqué immédiatement.",
        "Не удалось сохранить язык: {message}": "Impossible d'enregistrer la langue : {message}",
    },
    "zh": {
        "Интерфейс": "界面",
        "Да": "是",
        "Нет": "否",
        "ОК": "确定",
        "Язык:": "语言：",
        "Выбор языка применяется сразу.": "语言选择会立即生效。",
        "Не удалось сохранить язык: {message}": "无法保存语言：{message}",
    },
    "ja": {
        "Интерфейс": "インターフェース",
        "Да": "はい",
        "Нет": "いいえ",
        "ОК": "OK",
        "Язык:": "言語：",
        "Выбор языка применяется сразу.": "言語の選択はすぐに反映されます。",
        "Не удалось сохранить язык: {message}": "言語を保存できませんでした：{message}",
    },
}


def require_language(code: str) -> str:
    normalized = str(code).strip().lower()
    if normalized not in LANGUAGE_CODES:
        raise ValueError(f"Unsupported language: {code!r}")
    return normalized


class LanguageManager(QObject):
    language_changed = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self.language = DEFAULT_LANGUAGE

    def set_language(self, code: str) -> None:
        code = require_language(code)
        if code == self.language:
            return
        self.language = code
        self.language_changed.emit(code)


_manager = LanguageManager()
for _language_code, _catalog in STORAGE_TRANSLATIONS.items():
    TRANSLATIONS.setdefault(_language_code, {}).update(_catalog)


def language_manager() -> LanguageManager:
    return _manager


def current_language() -> str:
    return _manager.language


def qt_locale() -> QLocale:
    return _LOCALES[current_language()]


def tr(text: str, **arguments: object) -> str:
    """Перевести русский ключ; неизвестный текст оставить без искажения."""
    translated = _LANGUAGE_SETTINGS.get(current_language(), {}).get(text)
    if translated is None:
        translated = TRANSLATIONS.get(current_language(), {}).get(text, text)
    if current_language() == DEFAULT_LANGUAGE and translated == "duration_hm":
        translated = "{hours} ч {minutes} мин"
    return translated.format(**arguments) if arguments else translated


def translate_label(labels: dict[str, str], value: object, fallback: str = "—") -> str:
    key = str(value or "")
    return tr(labels[key]) if key in labels else (key or fallback)


def set_language(code: str) -> None:
    """Применить язык к новым и существующим виджетам без записи на диск."""
    code = require_language(code)
    _manager.set_language(code)
    QLocale.setDefault(qt_locale())
    try:
        from PySide6.QtWidgets import QApplication

        application = QApplication.instance()
        if application is not None:
            application.setApplicationDisplayName(tr("Учёт рабочего времени"))
            install_standard_texts(application)
    except ImportError:  # pragma: no cover - PySide6 входит в runtime
        pass


def load_saved_language(preferences: UiPreferences | None = None) -> str:
    preferences = preferences or UiPreferences()
    saved = preferences.read().get("language", DEFAULT_LANGUAGE)
    try:
        code = require_language(saved)
    except ValueError:
        code = DEFAULT_LANGUAGE
    set_language(code)
    return code


def select_language(code: str, preferences: UiPreferences | None = None) -> None:
    """Применить и атомарно сохранить выбор пользователя в проекте."""
    code = require_language(code)
    set_language(code)
    preferences = preferences or UiPreferences()
    values = preferences.read()
    values["language"] = code
    preferences.write(values)


def available_languages() -> Iterator[tuple[str, str]]:
    return iter(SUPPORTED_LANGUAGES)


class _StandardTextFilter(QObject):
    """Перевод стандартных кнопок Qt без внешних qm-файлов."""

    _BUTTONS = (
        (QDialogButtonBox.Yes, "Да"),
        (QDialogButtonBox.No, "Нет"),
        (QDialogButtonBox.Ok, "ОК"),
        (QDialogButtonBox.Cancel, "Отмена"),
        (QDialogButtonBox.Save, "Сохранить"),
        (QDialogButtonBox.Close, "Закрыть"),
    )

    def __init__(self, application: QApplication) -> None:
        super().__init__(application)
        self.application = application

    @classmethod
    def apply(cls, widget: QObject) -> None:
        if not isinstance(widget, (QDialogButtonBox, QMessageBox)):
            return
        for button in widget.buttons():
            standard = widget.standardButton(button)
            for expected, key in cls._BUTTONS:
                if standard == expected:
                    button.setText(tr(key))
                    break

    def apply_all(self) -> None:
        for widget in self.application.allWidgets():
            self.apply(widget)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt API
        if event.type() in (QEvent.Polish, QEvent.Show):
            self.apply(watched)
        return super().eventFilter(watched, event)


def install_standard_texts(application: QApplication) -> None:
    """Установить фильтр один раз на QApplication и обработать живые окна."""
    translated = getattr(application, "_time_tracker_standard_text_filter", None)
    if translated is None:
        translated = _StandardTextFilter(application)
        application.installEventFilter(translated)
        setattr(application, "_time_tracker_standard_text_filter", translated)
    translated.apply_all()


def date_format() -> str:
    return _DATE_FORMATS[current_language()]


def _first_upper(text: str) -> str:
    return text[:1].upper() + text[1:] if text else text


def month_label(year: int, month: int) -> str:
    name = _first_upper(qt_locale().standaloneMonthName(month))
    return f"{name} {year}"


def weekday_names() -> list[str]:
    return [_first_upper(qt_locale().dayName(day)) for day in range(1, 8)]


def weekday_short(value: date) -> str:
    return qt_locale().dayName(value.weekday() + 1, QLocale.ShortFormat)


def format_date(value: date | QDate) -> str:
    qdate = value if isinstance(value, QDate) else QDate(value.year, value.month, value.day)
    return qt_locale().toString(qdate, date_format())


def human_date(iso: str) -> str:
    year, month, day = (int(part) for part in iso.split("-"))
    value = date(year, month, day)
    return f"{format_date(value)} ({weekday_short(value)})"


def format_minutes(minutes: int) -> str:
    minutes = max(int(minutes), 0)
    return tr(
        "duration_hm",
        hours=minutes // 60,
        minutes=f"{minutes % 60:02d}",
    )


def configure_date_widget(widget) -> None:
    widget.setLocale(qt_locale())
    widget.setDisplayFormat(date_format())
