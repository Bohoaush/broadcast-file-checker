"""Loudness-over-time graph: momentary, short-term and integrated loudness plus a true-peak strip.

The same painting code drives the interactive widget in the GUI and PNG export (GUI and CLI).
"""
from __future__ import annotations

import bisect
import math
from dataclasses import dataclass, field
from typing import Callable, Optional

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QImage, QPainter, QPainterPath, QPalette, QPen
from PySide6.QtWidgets import QWidget

from .analysis import LoudnessResult, peak_events
from .timecode import Timecode

# Series colours, chosen to read on both light and dark backgrounds.
C_M = QColor(96, 165, 250)  # momentary - light blue
C_S = QColor(245, 158, 11)  # short-term - amber
C_I = QColor(147, 51, 234)  # integrated - brand purple
C_TARGET = QColor(34, 160, 80)
C_CEIL = QColor(220, 50, 60)
C_PEAK = QColor(120, 130, 150)

TIME_STEPS = [0.5, 1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200]


@dataclass
class GraphData:
    result: LoudnessResult
    title: str = ""
    target: float = -23.0
    tolerance: float = 0.5
    ceiling: float = -3.0
    timecode: Optional[Timecode] = None
    channel_name: Callable[[int], str] = field(default=lambda ch: f"ch{ch + 1}")

    @property
    def duration(self) -> float:
        t = self.result.frame_times
        return max(t[-1] if len(t) else 0.0, self.result.duration, 0.1)


def fmt_clock(sec: float, step: float = 1.0) -> str:
    sec = max(0.0, sec)
    h, rem = divmod(int(round(sec * 10)) / 10, 3600)
    m, s = divmod(rem, 60)
    sfmt = f"{s:04.1f}" if step < 1 else f"{int(s):02d}"
    return f"{int(h)}:{int(m):02d}:{sfmt}" if h else f"{int(m)}:{sfmt}"


def _nice_step(span: float, target_ticks: float, steps: list[float]) -> float:
    raw = span / max(1.0, target_ticks)
    for s in steps:
        if s >= raw:
            return s
    return steps[-1] * math.ceil(raw / steps[-1])


@dataclass
class _Col:
    lo: float
    hi: float
    last: float
    gap: bool = False  # undefined values precede this column -> start a new line segment


def _columns(times, values, t0: float, t1: float, width: int) -> dict[int, _Col]:
    """Per-pixel-column min/max/last of a series within [t0, t1] (envelope for long files)."""
    cols: dict[int, _Col] = {}
    if t1 <= t0 or width <= 0:
        return cols
    i0 = max(0, bisect.bisect_left(times, t0) - 1)
    i1 = min(len(times), bisect.bisect_right(times, t1) + 1)
    scale = width / (t1 - t0)
    gap = True
    for i in range(i0, i1):
        v = values[i]
        if not math.isfinite(v):
            gap = True
            continue
        x = int((times[i] - t0) * scale)
        c = cols.get(x)
        if c is None:
            cols[x] = _Col(v, v, v, gap)
            gap = False
        else:
            if v < c.lo:
                c.lo = v
            if v > c.hi:
                c.hi = v
            c.last = v
    return cols


def _series_path(cols: dict[int, _Col], x0: float, ymap, envelope: bool) -> QPainterPath:
    path = QPainterPath()
    for x in sorted(cols):
        c = cols[x]
        px = x0 + x + 0.5
        if c.gap:
            path.moveTo(px, ymap(c.hi if envelope else c.last))
        else:
            path.lineTo(px, ymap(c.hi if envelope else c.last))
        if envelope and c.lo != c.hi:
            path.lineTo(px, ymap(c.lo))
    return path


def paint_graph(p: QPainter, rect: QRectF, g: GraphData, pal: QPalette,
                view: Optional[tuple[float, float]] = None, cursor_t: Optional[float] = None) -> QRectF:
    """Paint the graph into *rect*. Returns the plot area (for mouse mapping)."""
    r = g.result
    fg = pal.color(QPalette.WindowText)
    grid = QColor(fg)
    grid.setAlpha(40)
    muted = QColor(fg)
    muted.setAlpha(150)
    p.fillRect(rect, pal.color(QPalette.Base))
    font = QFont(p.font())
    font.setPointSizeF(max(7.5, font.pointSizeF() * 0.9))
    p.setFont(font)
    fm = QFontMetricsF(font)
    lh = fm.height()

    t0, t1 = view if view else (0.0, g.duration)
    left = rect.left() + fm.horizontalAdvance("-60 LUFS") + 10
    right = rect.right() - 12
    top = rect.top() + lh * 1.6 + 6
    bottom = rect.bottom() - lh - 10
    strip_h = max(40.0, (bottom - top) * 0.22)
    main = QRectF(left, top, right - left, bottom - top - strip_h - 8)
    strip = QRectF(left, main.bottom() + 8, main.width(), strip_h)
    if main.height() < 30 or main.width() < 60:
        return main

    # ---- value ranges
    finite = lambda arr: [v for v in arr if math.isfinite(v)]
    ms = finite(r.frame_m)
    ss = finite(r.frame_s)
    y_hi = max([g.target + 6] + ([max(ms) + 2] if ms else []))
    y_hi = min(0.0, math.ceil(y_hi / 5) * 5)
    if ss:
        srt = sorted(ss)
        low = srt[int(len(srt) * 0.02)] - 6
    else:
        low = g.target - 20
    y_lo = math.floor(min(g.target - 15, low) / 5) * 5
    y_lo = max(y_lo, -70.0)
    if y_hi - y_lo < 15:
        y_lo = y_hi - 15
    ymap = lambda v: main.bottom() - (v - y_lo) / (y_hi - y_lo) * main.height()
    peaks = finite(r.frame_peaks)
    p_hi = max(0.0, math.ceil(max(peaks) + 1) if peaks else 0.0)
    p_lo = min(g.ceiling - 12, -24.0)
    if peaks:
        p_lo = max(p_lo, math.floor(min(peaks)) - 3) if min(peaks) > p_lo else p_lo
    pmap = lambda v: strip.bottom() - (min(max(v, p_lo), p_hi) - p_lo) / (p_hi - p_lo) * strip.height()
    xmap = lambda t: main.left() + (t - t0) / (t1 - t0) * main.width()

    # ---- title and legend
    p.setPen(fg)
    bold = QFont(font)
    bold.setBold(True)
    p.setFont(bold)
    p.drawText(QPointF(left, rect.top() + lh), g.title)
    p.setFont(font)
    x = right
    for label, color, width in (("Integrated", C_I, 3), ("Short-term (3 s)", C_S, 2), ("Momentary (400 ms)", C_M, 1)):
        w = fm.horizontalAdvance(label)
        x -= w
        p.setPen(fg)
        p.drawText(QPointF(x, rect.top() + lh), label)
        x -= 22
        p.setPen(QPen(color, width))
        p.drawLine(QPointF(x, rect.top() + lh * 0.65), QPointF(x + 16, rect.top() + lh * 0.65))
        x -= 16

    # ---- grids and axes
    p.setPen(QPen(grid, 1))
    step_db = 5 if (y_hi - y_lo) <= 40 else 10
    v = math.ceil(y_lo / step_db) * step_db
    while v <= y_hi + 1e-9:
        y = ymap(v)
        p.setPen(QPen(grid, 1))
        p.drawLine(QPointF(main.left(), y), QPointF(main.right(), y))
        p.setPen(muted)
        txt = f"{v:g}" if y > main.top() + lh * 0.4 or v == y_hi else ""
        p.drawText(QRectF(rect.left(), y - lh / 2, left - rect.left() - 6, lh), Qt.AlignRight | Qt.AlignVCenter, txt)
        v += step_db
    for v in (g.ceiling, p_lo):
        y = min(pmap(v), strip.bottom() - lh / 2)
        p.drawText(QRectF(rect.left(), y - lh / 2, left - rect.left() - 6, lh),
                   Qt.AlignRight | Qt.AlignVCenter, f"{v:g}")

    tstep = _nice_step(t1 - t0, main.width() / 110, TIME_STEPS)
    t = math.ceil(t0 / tstep) * tstep
    while t <= t1 + 1e-9:
        xx = xmap(t)
        p.setPen(QPen(grid, 1))
        p.drawLine(QPointF(xx, main.top()), QPointF(xx, strip.bottom()))
        p.setPen(muted)
        label = g.timecode.at(t)[:8] if g.timecode and tstep >= 1 else fmt_clock(t, tstep)
        w = fm.horizontalAdvance(label)
        p.drawText(QPointF(min(max(xx - w / 2, main.left()), main.right() - w), bottom + lh), label)
        t += tstep

    p.save()
    p.setClipRect(main.adjusted(0, -1, 0, 1))
    # target and tolerance band
    band = QColor(C_TARGET)
    band.setAlpha(38)
    p.fillRect(QRectF(main.left(), ymap(g.target + g.tolerance), main.width(),
                      ymap(g.target - g.tolerance) - ymap(g.target + g.tolerance)), band)
    p.setPen(QPen(C_TARGET, 1.2, Qt.DashLine))
    p.drawLine(QPointF(main.left(), ymap(g.target)), QPointF(main.right(), ymap(g.target)))
    # series
    width = int(main.width())
    times = r.frame_times
    p.setRenderHint(QPainter.Antialiasing, True)
    mc = QColor(C_M)
    mc.setAlpha(170)
    for values, color, pen_w, env in ((r.frame_m, mc, 1.0, True), (r.frame_s, C_S, 1.6, True),
                                      (r.frame_i, C_I, 2.6, False)):
        cols = _columns(times, values, t0, t1, width)
        p.setPen(QPen(color, pen_w, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.drawPath(_series_path(cols, main.left(), ymap, env))
    p.restore()

    # true-peak strip
    p.save()
    p.setClipRect(strip)
    p.setRenderHint(QPainter.Antialiasing, False)
    cols = _columns(times, r.frame_peaks, t0, t1, width)
    peak_c = QColor(C_PEAK)
    peak_c.setAlpha(170)
    base = strip.bottom()
    # each bar covers its 100 ms frame (frame_times are frame ends)
    frame_px = r.frame_length / (t1 - t0) * strip.width()
    for xcol, c in cols.items():
        color = C_CEIL if c.hi > g.ceiling + 1e-9 else peak_c
        if frame_px >= 2:
            x_end = strip.left() + xcol
            p.fillRect(QRectF(x_end - frame_px + 0.5, pmap(c.hi), max(1.0, frame_px - 1), base - pmap(c.hi)), color)
        else:
            xx = strip.left() + xcol + 0.5
            p.setPen(QPen(color, 1))
            p.drawLine(QPointF(xx, base), QPointF(xx, pmap(c.hi)))
    p.setPen(QPen(C_CEIL, 1.6, Qt.DashLine))
    p.drawLine(QPointF(strip.left(), pmap(g.ceiling)), QPointF(strip.right(), pmap(g.ceiling)))
    p.restore()
    # passages over the ceiling, marked across the main plot as well
    over = QColor(C_CEIL)
    over.setAlpha(45)
    for e in peak_events(r, g.ceiling):
        if e.end < t0 or e.start > t1:
            continue
        xa, xb = max(xmap(e.start), main.left()), min(xmap(e.end), main.right())
        p.fillRect(QRectF(xa, main.top(), max(1.5, xb - xa), main.height()), over)

    p.setPen(QPen(grid, 1))
    p.setBrush(Qt.NoBrush)
    p.drawRect(main)
    p.drawRect(strip)
    for area, label in ((main, "Loudness (LUFS)"), (strip, "True peak (dBTP)")):
        box = QRectF(area.left() + 1, area.top() + 1, fm.horizontalAdvance(label) + 10, lh + 2)
        bg = QColor(pal.color(QPalette.Base))
        bg.setAlpha(215)
        p.fillRect(box, bg)
        p.setPen(muted)
        p.drawText(box, Qt.AlignCenter, label)

    if cursor_t is not None and t0 <= cursor_t <= t1 and len(times):
        _paint_cursor(p, g, main, strip, xmap, cursor_t, fm, fg)
    return main


def _value_at(r: LoudnessResult, t: float) -> int:
    i = bisect.bisect_left(r.frame_times, t)
    return min(max(i, 0), len(r.frame_times) - 1)


def _paint_cursor(p: QPainter, g: GraphData, main: QRectF, strip: QRectF, xmap, t: float,
                  fm: QFontMetricsF, fg: QColor) -> None:
    r = g.result
    i = _value_at(r, t)
    xx = xmap(t)
    p.setPen(QPen(fg, 1, Qt.DotLine))
    p.drawLine(QPointF(xx, main.top()), QPointF(xx, strip.bottom()))
    f = lambda v, u: f"{v:.1f} {u}" if math.isfinite(v) else "–"
    lines = [fmt_clock(t, 0.1) + (f"   TC {g.timecode.at(t)}" if g.timecode else ""),
             f"Momentary   {f(r.frame_m[i], 'LUFS')}",
             f"Short-term  {f(r.frame_s[i], 'LUFS')}",
             f"Integrated  {f(r.frame_i[i], 'LUFS')}",
             f"True peak   {f(r.frame_peaks[i], 'dBTP')}"
             + (f" ({g.channel_name(r.frame_channels[i])})" if math.isfinite(r.frame_peaks[i]) else "")]
    w = max(fm.horizontalAdvance(l) for l in lines) + 16
    h = fm.height() * len(lines) + 10
    bx = xx + 12 if xx + 12 + w < main.right() else xx - 12 - w
    box = QRectF(bx, main.top() + 8, w, h)
    bg = QColor(fg)
    bg.setAlpha(225)
    p.setPen(Qt.NoPen)
    p.setBrush(QColor(255 - fg.red(), 255 - fg.green(), 255 - fg.blue(), 235))
    p.drawRoundedRect(box, 5, 5)
    p.setPen(QPen(bg, 1))
    p.setBrush(Qt.NoBrush)
    p.drawRoundedRect(box, 5, 5)
    p.setPen(fg)
    for n, l in enumerate(lines):
        p.drawText(QPointF(box.left() + 8, box.top() + 5 + fm.ascent() + n * fm.height()), l)


def render_png(g: GraphData, path: str, width: int = 1600, height: int = 700) -> None:
    """Write the graph as a PNG (light theme)."""
    img = QImage(width, height, QImage.Format_ARGB32)
    pal = QPalette()
    pal.setColor(QPalette.Base, QColor("white"))
    pal.setColor(QPalette.WindowText, QColor(30, 30, 35))
    p = QPainter(img)
    p.setRenderHint(QPainter.TextAntialiasing, True)
    font = QFont()
    font.setPointSizeF(11)
    p.setFont(font)
    paint_graph(p, QRectF(0, 0, width, height), g, pal)
    p.end()
    if not img.save(path):
        raise OSError(f"cannot write {path}")


class LoudnessGraph(QWidget):
    """Interactive graph: hover for values, wheel to zoom, drag or scroll sideways to pan, double-click to reset."""

    viewChanged = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.data: Optional[GraphData] = None
        self.view: Optional[tuple[float, float]] = None
        self.cursor_t: Optional[float] = None
        self._plot = QRectF()
        self._drag: Optional[tuple[float, tuple[float, float]]] = None
        self.setMouseTracking(True)
        self.setMinimumHeight(220)

    def set_data(self, data: Optional[GraphData], keep_view: bool = False) -> None:
        self.data = data
        if not keep_view:
            self.view = None
        self.cursor_t = None
        self.update()

    def _full(self) -> tuple[float, float]:
        return (0.0, self.data.duration) if self.data else (0.0, 1.0)

    def _t_at(self, x: float) -> float:
        t0, t1 = self.view or self._full()
        if self._plot.width() <= 0:
            return t0
        return t0 + (x - self._plot.left()) / self._plot.width() * (t1 - t0)

    def paintEvent(self, _ev):
        p = QPainter(self)
        p.setRenderHint(QPainter.TextAntialiasing, True)
        if self.data is None or not len(self.data.result.frame_times):
            p.fillRect(self.rect(), self.palette().color(QPalette.Base))
            p.setPen(self.palette().color(QPalette.PlaceholderText))
            p.drawText(self.rect(), Qt.AlignCenter, "Select an analysed file to see its loudness over time.")
            return
        self._plot = paint_graph(p, QRectF(self.rect()), self.data, self.palette(), self.view, self.cursor_t)

    def mouseMoveEvent(self, ev):
        if self.data is None:
            return
        x = ev.position().x()
        if self._drag is not None:
            x_start, (a, b) = self._drag
            dt = (x - x_start) / max(1.0, self._plot.width()) * (b - a)
            full0, full1 = self._full()
            span = b - a
            a2 = min(max(full0, a - dt), full1 - span)
            self.view = (a2, a2 + span)
        self.cursor_t = self._t_at(x) if self._plot.left() <= x <= self._plot.right() else None
        self.update()

    def leaveEvent(self, _ev):
        self.cursor_t = None
        self.update()

    def mousePressEvent(self, ev):
        if ev.button() == Qt.LeftButton and self.view:
            self._drag = (ev.position().x(), self.view)

    def mouseReleaseEvent(self, _ev):
        self._drag = None

    def mouseDoubleClickEvent(self, _ev):
        self.view = None
        self.update()

    def wheelEvent(self, ev):
        if self.data is None:
            return
        full0, full1 = self._full()
        a, b = self.view or (full0, full1)
        dx, dy = ev.angleDelta().x(), ev.angleDelta().y()
        if abs(dx) > abs(dy):
            # Horizontal scroll (tilt wheel, touchpad swipe) pans a zoomed view.
            if self.view is not None:
                span = b - a
                px = ev.pixelDelta().x()
                if px:
                    dt = -px / max(1.0, self._plot.width()) * span
                else:
                    dt = -dx / 120 * span * 0.1
                a2 = min(max(full0, a + dt), full1 - span)
                self.view = (a2, a2 + span)
                self.cursor_t = self._t_at(ev.position().x())
                self.update()
            ev.accept()
            return
        if dy == 0:
            return
        center = self._t_at(ev.position().x())
        factor = 0.8 if dy > 0 else 1.25
        span = min(full1 - full0, max(2.0, (b - a) * factor))
        frac = (center - a) / (b - a) if b > a else 0.5
        a2 = min(max(full0, center - frac * span), full1 - span)
        self.view = None if span >= full1 - full0 - 1e-6 else (a2, a2 + span)
        self.update()
