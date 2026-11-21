#!/usr/bin/env python3
"""Generate the desktop icon files and web SVG from assets/icon.svg (needs PySide6)."""
import struct
import sys
from pathlib import Path
from xml.etree import ElementTree

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, Qt
from PySide6.QtGui import QGuiApplication, QImage, QPainter
from PySide6.QtSvg import QSvgRenderer


SIZES = (16, 20, 24, 32, 40, 48, 64, 128, 256)


def render_png(renderer: QSvgRenderer, size: int) -> bytes:
    # Supersample to preserve the edges of the waveform and badge on small icons.
    image = QImage(size * 4, size * 4, QImage.Format_ARGB32_Premultiplied)
    image.fill(Qt.transparent)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.Antialiasing)
    renderer.render(painter)
    painter.end()
    image = image.scaled(size, size, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
    buffer = QBuffer()
    buffer.open(QIODevice.WriteOnly)
    if not image.save(buffer, "PNG"):
        raise RuntimeError(f"Could not encode the {size} px icon")
    return bytes(buffer.data())


def write_ico(path: Path, frames: dict[int, bytes]) -> None:
    # The directory points to one PNG for each Windows icon size.
    header = struct.pack("<HHH", 0, 1, len(frames))
    offset = len(header) + 16 * len(frames)
    entries = []
    for size, png in frames.items():
        dimension = size % 256  # ICO represents 256 with a zero dimension byte.
        entries.append(struct.pack("<BBBBHHII", dimension, dimension, 0, 0, 1, 32, len(png), offset))
        offset += len(png)
    path.write_bytes(header + b"".join(entries) + b"".join(frames.values()))


def main() -> None:
    root = Path(__file__).resolve().parent.parent
    assets = root / "assets"
    source = assets / "icon.svg"
    app = QGuiApplication(sys.argv)
    svg = source.read_bytes()
    # The smaller frames use fewer, wider peaks so they survive downsampling.
    ElementTree.register_namespace("", "http://www.w3.org/2000/svg")
    small_svg = ElementTree.fromstring(svg)
    small_svg.find(".//*[@id='waveform']").set("display", "none")
    small_svg.find(".//*[@id='waveform-small']").set("display", "inline")
    renderer = QSvgRenderer(QByteArray(svg))
    small_renderer = QSvgRenderer(QByteArray(ElementTree.tostring(small_svg)))
    if not renderer.isValid() or not small_renderer.isValid():
        raise RuntimeError(f"Could not load {source}")
    frames = {size: render_png(small_renderer if size <= 24 else renderer, size) for size in SIZES}
    (assets / "icon.png").write_bytes(frames[256])
    write_ico(assets / "icon.ico", frames)
    (root / "broadcastchecker" / "server" / "static" / "icon.svg").write_bytes(svg)
    print("wrote the desktop PNG, Windows ICO, and web SVG")


if __name__ == "__main__":
    main()
