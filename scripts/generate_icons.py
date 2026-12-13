"""Rasterize the project SVG into taskbar/tray PNG and multi-size Windows ICO.

Run in an isolated environment after installing ``.[dev,build]``; no global
package installation is required. QtSvg performs vector antialiasing and
Pillow writes the native Windows icon container.
"""

from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image
from PySide6.QtCore import QRectF
from PySide6.QtGui import QGuiApplication, QImage, QPainter
from PySide6.QtSvg import QSvgRenderer

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "assets"
PACKAGE_ASSETS = ROOT / "src" / "time_tracker" / "assets"
SVG = ASSETS / "time-tracker.svg"
PNG = ASSETS / "time-tracker.png"
ICO = ASSETS / "time-tracker.ico"
ICON_SIZES = [(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]


def main() -> int:
    application = QGuiApplication.instance() or QGuiApplication([])
    image = QImage(1024, 1024, QImage.Format_ARGB32_Premultiplied)
    image.fill(0)
    renderer = QSvgRenderer(str(SVG))
    if not renderer.isValid():
        raise RuntimeError(f"Invalid SVG: {SVG}")
    painter = QPainter(image)
    try:
        renderer.render(painter, QRectF(0, 0, image.width(), image.height()))
    finally:
        painter.end()
    if not image.save(str(PNG), "PNG"):
        raise RuntimeError(f"Failed to save PNG: {PNG}")

    with Image.open(PNG) as source:
        source.convert("RGBA").save(ICO, format="ICO", sizes=ICON_SIZES)
    with Image.open(ICO) as icon:
        assert icon.format == "ICO"
        assert set(ICON_SIZES).issubset(icon.ico.sizes())
    PACKAGE_ASSETS.mkdir(parents=True, exist_ok=True)
    for asset in (PNG, ICO):
        (PACKAGE_ASSETS / asset.name).write_bytes(asset.read_bytes())
    assert application is not None
    print(f"Generated {PNG.name} (1024px) and {ICO.name} ({len(ICON_SIZES)} sizes); synced package assets")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
