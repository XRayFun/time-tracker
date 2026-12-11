"""Каталоги, сохранение и фактическое переключение шести языков GUI."""

from __future__ import annotations

import ast
import json
import os
import re
from datetime import date, datetime
from pathlib import Path
from string import Formatter

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from time_tracker.domain.settings import DefaultSchedule
from time_tracker.ui.calendar_dialog import CalendarDialog
from time_tracker.ui.i18n import (
    LANGUAGE_CODES,
    SUPPORTED_LANGUAGES,
    current_language,
    format_date,
    format_minutes,
    install_standard_texts,
    load_saved_language,
    require_language,
    set_language,
    tr,
)
from time_tracker.ui.i18n_catalog import TRANSLATIONS
from time_tracker.ui.interval_dialog import IntervalDialog
from time_tracker.ui.main_window import InlineExecutor, MainWindow
from time_tracker.ui.preferences import UiPreferences
from time_tracker.ui.production_calendar_dialog import ProductionCalendarImportDialog
from time_tracker.ui.settings_dialog import SettingsDialog


class GuiClient:
    def __init__(self):
        self.intervals = []

    def get_default_settings(self):
        return {"version": 1, "schedule": DefaultSchedule.default().to_dict()}

    def state(self):
        return {
            "active_interval": None,
            "today": {"worked_seconds": 0, "norm_seconds": 480 * 60},
        }

    def list_intervals(self, **_kwargs):
        return {"items": list(self.intervals)}

    def calendar_days(self, _month):
        return []

    def calendar_day(self, iso):
        weekday = date.fromisoformat(iso).weekday()
        return {
            "date": iso,
            "kind": "DAY_OFF" if weekday >= 5 else "WORKDAY",
            "norm_minutes": 0 if weekday >= 5 else 480,
            "comment": None,
            "source": "TEMPLATE",
        }


@pytest.fixture(scope="session")
def qapp():
    app = QApplication.instance() or QApplication([])
    install_standard_texts(app)
    yield app
    app.processEvents()


@pytest.fixture(autouse=True)
def russian_after_test(qapp):
    set_language("ru")
    yield
    set_language("ru")
    qapp.processEvents()


@pytest.fixture
def dialogs():
    registry = []

    def register(dialog):
        registry.append(dialog)
        return dialog

    yield register
    for dialog in registry:
        dialog.deleteLater()


def make_main(dialogs) -> tuple[MainWindow, GuiClient]:
    client = GuiClient()
    window = MainWindow(
        client,
        executor=InlineExecutor(),
        clock=lambda: datetime(2026, 12, 11, 10, 0, 0),
    )
    dialogs(window)
    return window, client


def test_supported_language_set_is_exact():
    assert dict(SUPPORTED_LANGUAGES) == {
        "ru": "Русский",
        "en": "English",
        "es": "Español",
        "fr": "Français",
        "zh": "中文（简体）",
        "ja": "日本語",
    }
    assert LANGUAGE_CODES == {"ru", "en", "es", "fr", "zh", "ja"}
    assert require_language(" EN ") == "en"
    with pytest.raises(ValueError):
        require_language("de")


def test_catalogs_have_complete_keys_and_compatible_placeholders():
    reference = set(TRANSLATIONS["en"])
    assert len(reference) >= 207
    for code, catalog in TRANSLATIONS.items():
        assert set(catalog) == reference
        assert all(value.strip() for value in catalog.values())
        for key, text in catalog.items():
            expected = {
                name for _literal, name, _spec, _conversion
                in Formatter().parse(TRANSLATIONS["en"][key]) if name
            }
            actual = {
                name for _literal, name, _spec, _conversion in Formatter().parse(text) if name
            }
            assert actual == expected, (code, key)
            values = {
                name: "X" for _literal, name, _spec, _conversion
                in Formatter().parse(text) if name
            }
            assert tr(key, **values)


def test_every_static_tr_call_has_a_translation_for_every_non_russian_language():
    root = Path(__file__).parents[1] / "src" / "time_tracker" / "ui"
    sources = []
    for path in root.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not node.args:
                continue
            if isinstance(node.func, ast.Name) and node.func.id == "tr":
                if isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                    sources.append(node.args[0].value)
    assert len(sources) >= 150
    for code in ("en", "es", "fr", "zh", "ja"):
        set_language(code)
        missing = sorted({text for text in sources if re.search(r"[А-Яа-яЁё]", text) and tr(text) == text})
        assert not missing, (code, missing)


def test_preferences_persist_and_recover_after_invalid_json(tmp_path):
    path = tmp_path / "ui-preferences.json"
    preferences = UiPreferences(path)
    assert load_saved_language(preferences) == "ru"
    client = GuiClient()
    settings = SettingsDialog(client, InlineExecutor(), preferences=preferences)
    try:
        settings.language_combo.setCurrentIndex(settings.language_combo.findData("en"))
        assert current_language() == "en"
        assert settings.windowTitle() == "Settings"
        assert json.loads(path.read_text(encoding="utf-8"))["language"] == "en"
        settings.language_combo.setCurrentIndex(settings.language_combo.findData("ja"))
        assert current_language() == "ja"
        assert settings.windowTitle() == "設定"
        assert load_saved_language(preferences) == "ja"
    finally:
        settings.deleteLater()
    path.write_text("{broken", encoding="utf-8")
    assert load_saved_language(preferences) == "ru"


def test_settings_load_error_is_also_retranslated(dialogs):
    class OfflineClient:
        @staticmethod
        def get_default_settings():
            raise RuntimeError("offline")

    dialog = dialogs(SettingsDialog(OfflineClient(), InlineExecutor()))
    assert "Не удалось загрузить настройки" in dialog.error_label.text()
    set_language("en")
    assert dialog.error_label.text() == "Failed to load settings: offline"
    set_language("fr")
    assert dialog.error_label.text() == tr("Не удалось загрузить настройки: {message}", message="offline")


def test_main_window_and_tray_retranslate_without_changing_comment_or_month(dialogs):
    window, client = make_main(dialogs)
    comment = "Note / Comentario / 作業 / コメント"
    client.intervals = [{
        "id": 1,
        "start_at": "2026-12-03T09:00:00+03:00",
        "end_at": "2026-12-03T10:00:00+03:00",
        "duration_seconds": 3600,
        "active": False,
        "version": 1,
        "deleted_at": None,
        "comment": comment,
    }]
    window.refresh()
    selected_month = window.month_key()
    for code in ("en", "es", "fr", "zh", "ja"):
        set_language(code)
        assert window.windowTitle() == tr("Учёт рабочего времени")
        assert window.month_key() == selected_month
        assert window.journal.item(0, 4).text() == comment
        assert window.journal.horizontalHeaderItem(4).text() == tr("Комментарий")
        assert window._tray.show_action.text() == tr("Открыть Time Tracker")
        assert window._tray.exit_action.text() == tr("Выход")
    set_language("en")
    assert window.toggle_button.text() == "Start work"
    assert window._tray.show_action.text() == "Open Time Tracker"


def test_interval_comment_is_preserved_and_only_placeholders_are_translated(dialogs):
    dialog = dialogs(IntervalDialog(start_at=datetime(2026, 12, 11, 9), end_at=datetime(2026, 12, 11, 10)))
    comment = "Личный комментарий / Personal note / 私のメモ"
    dialog.comment.setText(comment)
    for code in ("en", "es", "fr", "zh", "ja"):
        set_language(code)
        assert dialog.comment.text() == comment
        assert dialog.comment.placeholderText() == tr("Например, задача или результат работы")
        assert dialog.comment_label.text() == tr("Комментарий (необязательно):")
        assert dialog.start_date.displayFormat()
        assert dialog.start_iso() == "2026-12-11T09:00:00+03:00"


def test_import_button_is_russian_only_and_dialog_closes_after_language_change(dialogs, monkeypatch):
    dialog = dialogs(CalendarDialog(GuiClient(), 2025, 11))
    assert not dialog.btn_import_production.isHidden()
    dialog.comment_edit.setText("Personal note / メモ")
    for code in ("en", "es", "fr", "zh", "ja"):
        set_language(code)
        assert dialog.btn_import_production.isHidden()
        assert dialog.comment_edit.text() == "Personal note / メモ"
        called = []
        monkeypatch.setattr(
            "time_tracker.ui.production_calendar_dialog.ProductionCalendarImportDialog",
            lambda *args: called.append(args),
        )
        dialog._open_production_import()
        assert not called
    set_language("ru")
    assert not dialog.btn_import_production.isHidden()

    imported = dialogs(ProductionCalendarImportDialog(GuiClient(), 2027))
    set_language("en")
    assert imported.result() == QDialog.Rejected


def test_qt_standard_yes_no_buttons_and_localized_date_formats(qapp):
    box = QMessageBox(QMessageBox.Question, "Title", "Text", QMessageBox.Yes | QMessageBox.No)
    try:
        set_language("en")
        install_standard_texts(qapp)
        assert box.button(QMessageBox.Yes).text() == "Yes"
        assert box.button(QMessageBox.No).text() == "No"
        set_language("ja")
        install_standard_texts(qapp)
        assert box.button(QMessageBox.Yes).text() == "はい"
        assert box.button(QMessageBox.No).text() == "いいえ"
    finally:
        box.deleteLater()
    value = date(2027, 12, 31)
    set_language("ru")
    assert format_date(value) == "31.12.2027"
    assert format_minutes(405) == "6 ч 45 мин"
    set_language("en")
    assert format_date(value) == "12/31/2027"
    assert format_minutes(405) == "6 h 45 min"
    set_language("zh")
    assert format_date(value) == "2027/12/31"
    assert format_minutes(405) == "6 小时 45 分"
