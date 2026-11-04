#!/usr/bin/env python3
"""Render assets/icon.svg to assets/icon.png and assets/icon.ico (needs PySide6)."""
import sys
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QGuiApplication, QImage, QPainter
from PySide6.QtSvg import QSvgRenderer

root = Path(__file__).resolve().parent.parent / "assets"
app = QGuiApplication(sys.argv)
r = QSvgRenderer(str(root / "icon.svg"))
img = QImage(256, 256, QImage.Format_ARGB32)
img.fill(Qt.transparent)
p = QPainter(img)
p.setRenderHint(QPainter.Antialiasing)
r.render(p)
p.end()
assert img.save(str(root / "icon.png"))
assert img.save(str(root / "icon.ico"))
print("wrote icon.png, icon.ico")
