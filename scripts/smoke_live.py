"""Live smoke: real GUI ApiClient + offscreen MainWindow against 127.0.0.1:8765.

Starts one explicitly timed interval, stops it through the real main window,
then soft-deletes only that newly created test record. An existing active
interval is never touched. No token is printed.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QSystemTrayIcon

from time_tracker.domain.time import MOSCOW_TZ, format_moscow, moscow_now
from time_tracker.ui.api_client import ApiClient
from time_tracker.ui.main_window import BTN_START, BTN_STOP, InlineExecutor, MainWindow


def main() -> int:
    client = ApiClient()
    health = client.health()
    assert health["status"] == "ok"
    assert health["timezone"] == "Europe/Moscow"
    if client.state()["active_interval"] is not None:
        raise RuntimeError("Live smoke refused: an existing active interval must not be changed")

    started = client.start(format_moscow(moscow_now() - timedelta(seconds=5)))
    interval_id = int(started["id"])
    application = QApplication.instance() or QApplication([])
    window = None
    try:
        window = MainWindow(
            client,
            executor=InlineExecutor(),
            clock=lambda: datetime.now(MOSCOW_TZ).replace(tzinfo=None, microsecond=0),
        )
        assert window.toggle_button.text() == BTN_STOP
        assert window.toggle_button.isEnabled()
        window._tray._on_activated(QSystemTrayIcon.ActivationReason.Trigger)
        assert window.toggle_button.text() == BTN_START

        state = client.state()
        assert state["active_interval"] is None
        journal = client.list_intervals(limit=100)
        record = next(item for item in journal["items"] if item["id"] == interval_id)
        assert record["end_at"] is not None
        assert record["active"] is False
        assert record["duration_seconds"] >= 4
        client.delete_interval(interval_id)
        assert all(item["id"] != interval_id for item in client.list_intervals()["items"])
    finally:
        try:
            state = client.state()
            active = state["active_interval"]
            if active is not None and int(active["id"]) == interval_id:
                client.stop()
        finally:
            try:
                client.delete_interval(interval_id)
            except Exception:
                pass
            if window is not None:
                window.poll_timer.stop()
                window.tick_timer.stop()
                window.close()
                window.deleteLater()
            application.processEvents()

    print("LIVE_SMOKE_OK: health, ApiClient, tray click Stop, journal cleanup")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
