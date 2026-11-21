"""PySide6 desktop interface."""
from __future__ import annotations

import math
import os
import sys
import threading
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QObject, QRunnable, QSettings, Qt, QThreadPool, QUrl, Signal
from PySide6.QtGui import QAction, QColor, QDesktopServices, QFont, QIcon, QKeySequence, QPixmap, QPainter
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QDoubleSpinBox, QFileDialog, QFormLayout,
    QGroupBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMainWindow, QMessageBox, QPlainTextEdit,
    QProgressBar, QPushButton, QRadioButton, QSplitter, QStyle, QToolBar, QTreeWidget, QTreeWidgetItem,
    QVBoxLayout, QWidget, QButtonGroup, QSizePolicy, QTabWidget,
)

from . import __version__
from .ffmpeg import Cancelled, FFmpegError, ffmpeg_path
from .processing import (
    MODE_BOTH, MODE_LIMIT, MODE_LOUDNESS, MODES, FileJob, Settings, export, fmt_db,
)
from .programs import PAIRING_AUTO, PAIRINGS
from .analysis import peak_events
from .check import export_file, run_check
from .formatcheck import evaluate
from .profiles import DEFAULT_PROFILE_ID, Profile, ProfileSet
from .transcode import is_format_profile
from .graph import GraphData, LoudnessGraph, render_png
from .report import fmt_duration, job_timecode, text_report, write_loudness_log, write_peak_log, write_report

APP_NAME = "BroadcastFileChecker"
DISPLAY_NAME = "Broadcast File Checker"

MEDIA_EXTS = {
    ".wav", ".bwf", ".w64", ".rf64", ".aif", ".aiff", ".aifc", ".flac", ".alac", ".mp3", ".mp2", ".m4a", ".aac",
    ".ogg", ".oga", ".opus", ".wma", ".ac3", ".eac3", ".ec3", ".dts", ".wv", ".caf", ".mka", ".ape",
    ".mp4", ".m4v", ".mov", ".mkv", ".webm", ".avi", ".mxf", ".ts", ".m2ts", ".mts", ".mpg", ".mpeg",
    ".vob", ".wmv", ".flv", ".3gp", ".dv",
}

PRESETS = [
    ("EBU R128 broadcast (−23 LUFS, −3 dBTP)", -23.0, -3.0),
    ("EBU R128 max. peak (−23 LUFS, −1 dBTP)", -23.0, -1.0),
    ("EBU R128 s1 / streaming (−16 LUFS, −1 dBTP)", -16.0, -1.0),
    ("ATSC A/85 (−24 LKFS, −2 dBTP)", -24.0, -2.0),
    ("Podcast / spoken word (−16 LUFS, −1.5 dBTP)", -16.0, -1.5),
    ("Music streaming (−14 LUFS, −1 dBTP)", -14.0, -1.0),
]

(COL_FILE, COL_STATUS, COL_FORMAT, COL_I, COL_LRA, COL_TP, COL_OVERS, COL_SP, COL_MM, COL_MS, COL_OI, COL_OTP,
 COL_DUR, COL_AUDIO) = range(14)
HEADERS = ["File", "Status", "Format", "Integrated", "LRA", "True peak", "Overs", "Sample peak",
           "Max M", "Max S", "Out integrated", "Out true peak", "Duration", "Audio"]
SETTINGS_VERSION = 2  # 2: default true-peak ceiling changed from -1 to -3 dBTP

GOOD = QColor(46, 160, 67)
WARN = QColor(210, 140, 0)
BAD = QColor(215, 58, 73)


def app_icon() -> QIcon:
    pm = QPixmap(64, 64)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.setBrush(QColor("#9333ea"))
    p.setPen(Qt.NoPen)
    p.drawRoundedRect(0, 0, 64, 64, 14, 14)
    p.setPen(QColor("white"))
    f = QFont()
    f.setPixelSize(34)
    f.setBold(True)
    p.setFont(f)
    p.drawText(pm.rect(), Qt.AlignCenter, "L")
    p.end()
    return QIcon(pm)


# --------------------------------------------------------------------------- workers

class WorkerSignals(QObject):
    progress = Signal(int, float, str)
    finished = Signal(int)
    failed = Signal(int, str)


class Task(QRunnable):
    def __init__(self, uid: int, job: FileJob, settings: Settings, kind: str,
                 cancel: threading.Event, signals: WorkerSignals, profile: Optional[Profile] = None,
                 target: Optional[Profile] = None):
        super().__init__()
        self.uid, self.job, self.settings, self.kind, self.profile = uid, job, settings, kind, profile
        self.target = target
        self.cancel, self.signals = cancel, signals
        self.setAutoDelete(True)

    def run(self) -> None:
        if self.cancel.is_set():
            self.signals.failed.emit(self.uid, "Cancelled")
            return
        prog = lambda f, t: self.signals.progress.emit(self.uid, f, t)
        try:
            if self.kind == "analyze":
                run_check(self.job, self.profile, self.settings, prog, self.cancel)
            else:
                export_file(self.job, self.settings, self.target, prog, self.cancel, check_profile=self.profile)
            self.signals.finished.emit(self.uid)
        except Cancelled:
            self.signals.failed.emit(self.uid, "Cancelled")
        except FFmpegError as e:
            self.signals.failed.emit(self.uid, str(e))
        except Exception as e:  # noqa: BLE001 - report anything to the user
            self.signals.failed.emit(self.uid, f"{e}\n{traceback.format_exc()}")


@dataclass
class Entry:
    uid: int
    job: FileJob
    item: QTreeWidgetItem
    state: str = "queued"  # queued, analyzing, ready, exporting, exported, error
    status: str = ""
    analysis_key: tuple = ()


# --------------------------------------------------------------------------- main window

class FileTree(QTreeWidget):
    files_dropped = Signal(list)

    def __init__(self):
        super().__init__()
        self.setAcceptDrops(True)
        self.setDragDropMode(QAbstractItemView.DropOnly)

    def dragEnterEvent(self, e):
        if e.mimeData().hasUrls():
            e.acceptProposedAction()
        else:
            super().dragEnterEvent(e)

    def dragMoveEvent(self, e):
        if e.mimeData().hasUrls():
            e.acceptProposedAction()
        else:
            super().dragMoveEvent(e)

    def dropEvent(self, e):
        if e.mimeData().hasUrls():
            self.files_dropped.emit([u.toLocalFile() for u in e.mimeData().urls() if u.isLocalFile()])
            e.acceptProposedAction()
        else:
            super().dropEvent(e)


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"{DISPLAY_NAME} – format, time code and EBU R128 loudness QC")
        self.setWindowIcon(app_icon())
        self.resize(1360, 780)
        self.qs = QSettings(APP_NAME, APP_NAME)
        # user profiles: profiles.json next to the settings file
        self.profiles = ProfileSet(Path(self.qs.fileName()).parent / "profiles.json")
        self.entries: dict[int, Entry] = {}
        self.next_uid = 1
        self.pool = QThreadPool()
        self.pool.setMaxThreadCount(max(1, min(4, (os.cpu_count() or 2) // 2)))
        self.cancel = threading.Event()
        self.signals = WorkerSignals()
        self.signals.progress.connect(self._on_progress)
        self.signals.finished.connect(self._on_finished)
        self.signals.failed.connect(self._on_failed)
        self._build_ui()
        self._load_settings()
        self._update_actions()

    # ---- UI construction
    def _build_ui(self) -> None:
        st = self.style()
        tb = QToolBar("Main")
        tb.setMovable(False)
        tb.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.addToolBar(tb)

        def act(text, icon, slot, shortcut=None, tip=None):
            a = QAction(st.standardIcon(icon), text, self)
            a.triggered.connect(slot)
            if shortcut:
                a.setShortcut(shortcut)
            if tip:
                a.setToolTip(tip)
            tb.addAction(a)
            return a

        self.a_add = act("Add files…", QStyle.SP_FileIcon, self.add_files_dialog, QKeySequence.Open)
        self.a_add_dir = act("Add folder…", QStyle.SP_DirIcon, self.add_folder_dialog)
        self.a_remove = act("Remove", QStyle.SP_TrashIcon, self.remove_selected, QKeySequence.Delete)
        self.a_clear = act("Clear", QStyle.SP_DialogResetButton, self.clear_all)
        tb.addSeparator()
        self.a_analyze = act("Re-analyze", QStyle.SP_BrowserReload, self.reanalyze_selected,
                             tip="Measure the selected files again (all files if none selected)")
        self.a_export = act("Export conformed", QStyle.SP_DialogSaveButton, self.export_selected,
                            QKeySequence("Ctrl+E"),
                            tip="Write conformed copies of the selected files (all files if none selected)")
        self.a_cancel = act("Cancel", QStyle.SP_BrowserStop, self.cancel_all)
        tb.addSeparator()
        self.a_report = act("Save report…", QStyle.SP_FileDialogDetailedView, self.save_report, QKeySequence.Save)
        self.a_open_out = act("Open output folder", QStyle.SP_DirOpenIcon, self.open_output_folder)
        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        tb.addWidget(spacer)
        a_about = QAction("About", self)
        a_about.triggered.connect(self.about)
        tb.addAction(a_about)

        # file list
        self.tree = FileTree()
        self.tree.setColumnCount(len(HEADERS))
        self.tree.setHeaderLabels(HEADERS)
        self.tree.setRootIsDecorated(True)
        self.tree.setAlternatingRowColors(True)
        self.tree.setUniformRowHeights(True)
        self.tree.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.tree.files_dropped.connect(self.add_paths)
        self.tree.itemSelectionChanged.connect(self._on_selection)
        self.tree.itemDoubleClicked.connect(lambda *_: self._on_selection())
        hdr = self.tree.header()
        hdr.setSectionResizeMode(QHeaderView.Interactive)
        hdr.setStretchLastSection(True)
        widths = {COL_FILE: 220, COL_DUR: 80, COL_AUDIO: 200, COL_STATUS: 150, COL_FORMAT: 110}
        for c in range(len(HEADERS)):
            self.tree.setColumnWidth(c, widths.get(c, 80))
        tips = {
            COL_FORMAT: "Result of the format check against the selected profile (details below)",
            COL_I: "Integrated (programme) loudness, LUFS",
            COL_LRA: "Loudness range, LU",
            COL_TP: "Maximum true peak (4× oversampled), dBTP",
            COL_OVERS: "Passages whose true peak exceeds the ceiling (details in the report / peak log)",
            COL_SP: "Maximum sample peak, dBFS",
            COL_MM: "Maximum momentary loudness (400 ms), LUFS",
            COL_MS: "Maximum short-term loudness (3 s), LUFS",
        }
        for c, t in tips.items():
            self.tree.headerItem().setToolTip(c, t)

        self.placeholder = QLabel("Drop audio or video files here, or use “Add files…”")
        self.placeholder.setAlignment(Qt.AlignCenter)
        self.placeholder.setStyleSheet("color: palette(mid); font-size: 15px;")

        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        mono = QFont("monospace")
        mono.setStyleHint(QFont.Monospace)
        self.details.setFont(mono)
        self.details.setPlaceholderText("Select a file to see its full loudness report.")

        left = QWidget()
        lv = QVBoxLayout(left)
        lv.setContentsMargins(0, 0, 0, 0)
        lv.addWidget(self.tree)
        lv.addWidget(self.placeholder)
        vsplit = QSplitter(Qt.Vertical)
        vsplit.addWidget(left)
        self.bottom_tabs = QTabWidget()
        self.bottom_tabs.addTab(self._build_graph_panel(), "Loudness graph")
        self.bottom_tabs.addTab(self.details, "Report && peak log")
        vsplit.addWidget(self.bottom_tabs)
        vsplit.setStretchFactor(0, 2)
        vsplit.setStretchFactor(1, 3)

        hsplit = QSplitter(Qt.Horizontal)
        hsplit.addWidget(vsplit)
        hsplit.addWidget(self._build_settings_panel())
        hsplit.setStretchFactor(0, 1)
        hsplit.setStretchFactor(1, 0)
        hsplit.setSizes([930, 350])
        self.setCentralWidget(hsplit)

        self.progress = QProgressBar()
        self.progress.setMaximumWidth(260)
        self.progress.setTextVisible(True)
        self.progress.hide()
        self.status_label = QLabel()
        self.statusBar().addWidget(self.status_label, 1)
        self.statusBar().addPermanentWidget(self.progress)
        self._refresh_placeholder()

    def _build_graph_panel(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(4, 4, 4, 4)
        row = QHBoxLayout()
        row.addWidget(QLabel("Programme:"))
        self.graph_prog = QComboBox()
        self.graph_prog.setMinimumContentsLength(14)
        row.addWidget(self.graph_prog)
        self.graph_stage = QComboBox()
        self.graph_stage.addItem("Source", "source")
        self.graph_stage.addItem("Output", "output")
        row.addWidget(self.graph_stage)
        hint = QLabel("Hover for values · wheel: zoom · drag or sideways scroll: pan · double-click: whole file")
        hint.setStyleSheet("color: palette(mid);")
        row.addWidget(hint, 1)
        self.graph_save = QPushButton("Save PNG…")
        self.graph_save.clicked.connect(self.save_graph)
        row.addWidget(self.graph_save)
        v.addLayout(row)
        self.graph = LoudnessGraph()
        v.addWidget(self.graph, 1)
        self.graph_prog.currentIndexChanged.connect(lambda *_: self._update_graph(keep_view=False))
        self.graph_stage.currentIndexChanged.connect(lambda *_: self._update_graph(keep_view=False))
        self._graph_entry: Optional[Entry] = None
        return w

    def _graph_selection(self):
        e = self._graph_entry
        if e is None or e.uid not in self.entries:
            return None
        key = self.graph_prog.currentData()
        stage = self.graph_stage.currentData()
        res = (e.job.after if stage == "output" else e.job.before).get(key)
        prog = next((p for p in e.job.programs if p.key == key), None)
        return e, prog, stage, res

    def _update_graph(self, keep_view: bool = True) -> None:
        sel = self._graph_selection()
        if sel is None or sel[3] is None or sel[1] is None:
            self.graph.set_data(None)
            self.graph_save.setEnabled(False)
            return
        e, prog, stage, res = sel
        s = self.settings()
        title = f"{Path(e.job.path).name} – {prog.label} – {'output' if stage == 'output' else 'source'}"
        if not res.is_silent:
            title += f"   I {res.integrated:.1f} LUFS · LRA {res.lra:.1f} LU · TP {res.true_peak:.1f} dBTP"
        else:
            title += "   (silent)"
        self.graph.set_data(GraphData(res, title, s.target_lufs, s.tolerance_lu, s.true_peak,
                                      job_timecode(e.job), prog.channel_label), keep_view=keep_view)
        self.graph_save.setEnabled(True)

    def _refresh_graph_choices(self, e: Optional[Entry]) -> None:
        """Fill the programme / stage pickers for entry *e* (keeping the choice when possible)."""
        prev_key = self.graph_prog.currentData() if e is self._graph_entry else None
        prev_stage = self.graph_stage.currentData()
        self._graph_entry = e
        for c in (self.graph_prog, self.graph_stage):
            c.blockSignals(True)
        self.graph_prog.clear()
        if e is not None:
            first_audible = None
            for p in e.job.programs:
                b = e.job.before.get(p.key)
                silent = b is not None and b.is_silent
                self.graph_prog.addItem(p.label + (" (silent)" if silent else ""), p.key)
                if first_audible is None and b is not None and not silent:
                    first_audible = p.key
            want = prev_key if prev_key is not None else first_audible
            idx = self.graph_prog.findData(want) if want is not None else 0
            self.graph_prog.setCurrentIndex(max(0, idx))
            has_out = bool(e.job.after)
            self.graph_stage.model().item(1).setEnabled(has_out)
            self.graph_stage.setCurrentIndex(1 if (has_out and prev_stage == "output") else 0)
        for c in (self.graph_prog, self.graph_stage):
            c.blockSignals(False)
        self._update_graph(keep_view=prev_key is not None)

    def save_graph(self):
        sel = self._graph_selection()
        if sel is None or sel[3] is None or self.graph.data is None:
            return
        e, prog, stage, _ = sel
        name = f"{Path(e.job.path).stem}_{prog.label.replace('+', '-').replace(' ', '_')}_{stage}_loudness.png"
        path, _ = QFileDialog.getSaveFileName(self, "Save loudness graph", str(Path(self.last_dir) / name),
                                              "PNG image (*.png)")
        if not path:
            return
        if not path.lower().endswith(".png"):
            path += ".png"
        try:
            render_png(self.graph.data, path)
            self.statusBar().showMessage(f"Graph saved to {path}", 6000)
        except OSError as ex:
            QMessageBox.critical(self, DISPLAY_NAME, str(ex))

    def _build_settings_panel(self) -> QWidget:
        panel = QWidget()
        panel.setMinimumWidth(320)
        panel.setMaximumWidth(440)
        v = QVBoxLayout(panel)
        v.setContentsMargins(6, 0, 0, 0)

        g_prof = QGroupBox("Format profile")
        pv = QVBoxLayout(g_prof)
        self.profile_combo = QComboBox()
        for pr in self.profiles.all():
            self.profile_combo.addItem(pr.name, pr.id)
        self.profile_combo.addItem("None – loudness only", "")
        self.profile_combo.currentIndexChanged.connect(self._on_profile_changed)
        pv.addWidget(self.profile_combo)
        self.profile_desc = QLabel()
        self.profile_desc.setWordWrap(True)
        self.profile_desc.setStyleSheet("color: palette(mid);")
        pv.addWidget(self.profile_desc)
        if self.profiles.error:
            err = QLabel(f"Profiles file error: {self.profiles.error}")
            err.setWordWrap(True)
            err.setStyleSheet("color: #d73a49;")
            pv.addWidget(err)
        v.addWidget(g_prof)

        g_target = QGroupBox("Loudness target")
        f = QFormLayout(g_target)
        self.preset = QComboBox()
        for name, _, _ in PRESETS:
            self.preset.addItem(name)
        self.preset.addItem("Custom")
        self.preset.currentIndexChanged.connect(self._on_preset)
        f.addRow("Preset:", self.preset)
        self.target = QDoubleSpinBox()
        self.target.setRange(-60.0, -5.0)
        self.target.setDecimals(1)
        self.target.setSingleStep(0.5)
        self.target.setSuffix(" LUFS")
        f.addRow("Integrated loudness:", self.target)
        self.ceiling = QDoubleSpinBox()
        self.ceiling.setRange(-20.0, 0.0)
        self.ceiling.setDecimals(1)
        self.ceiling.setSingleStep(0.5)
        self.ceiling.setSuffix(" dBTP")
        f.addRow("True-peak ceiling:", self.ceiling)
        self.tolerance = QDoubleSpinBox()
        self.tolerance.setRange(0.1, 2.0)
        self.tolerance.setDecimals(1)
        self.tolerance.setSingleStep(0.1)
        self.tolerance.setPrefix("± ")
        self.tolerance.setSuffix(" LU")
        f.addRow("Loudness tolerance:", self.tolerance)
        self.dual_mono = QCheckBox("Measure mono as dual-mono (+3 dB)")
        self.dual_mono.setToolTip("Treat a mono signal as if it were played on both stereo speakers (EBU Tech 3343).")
        f.addRow(self.dual_mono)
        self.pairing = QComboBox()
        for key, label in PAIRINGS.items():
            self.pairing.addItem(label, key)
        self.pairing.setToolTip(
            "How audio tracks are grouped into programmes that are measured and processed together.\n"
            "Automatic: consecutive mono tracks become stereo pairs (A1+A2, A3+A4 …, as in XDCAM/broadcast MXF),\n"
            "and multichannel streams without a speaker layout (AES 8-channel) are split into channel pairs.\n"
            "Silent programmes (e.g. unused tracks 3–8) are ignored when judging conformance.")
        f.addRow("Audio tracks:", self.pairing)
        self.pairing.currentIndexChanged.connect(self._on_target_changed)
        for w in (self.target, self.ceiling, self.tolerance):
            w.valueChanged.connect(self._on_target_changed)
        self.dual_mono.toggled.connect(self._on_target_changed)
        v.addWidget(g_target)

        g_mode = QGroupBox("Processing")
        mv = QVBoxLayout(g_mode)
        self.mode_group = QButtonGroup(self)
        self.mode_buttons: dict[str, QRadioButton] = {}
        tips = {
            MODE_BOTH: "Apply gain to reach the target loudness, then limit true peaks to the ceiling.",
            MODE_LOUDNESS: "Only apply a constant gain to reach the target loudness. Peaks are not limited.",
            MODE_LIMIT: "Keep the loudness, only limit true peaks to the ceiling.",
        }
        for mode in (MODE_BOTH, MODE_LOUDNESS, MODE_LIMIT):
            rb = QRadioButton(MODES[mode])
            rb.setToolTip(tips[mode])
            self.mode_group.addButton(rb)
            self.mode_buttons[mode] = rb
            mv.addWidget(rb)
            rb.toggled.connect(self._on_mode_changed)
        self.clip = QCheckBox("Hard-clip when necessary")
        self.clip.setToolTip(
            "Limiter modes: hard-clip anything the limiter lets through at the ceiling.\n"
            "Loudness only: hard-clip at 0 dBFS when the gain would push samples above full scale."
        )
        mv.addWidget(self.clip)
        lim = QFormLayout()
        self.attack = QDoubleSpinBox()
        self.attack.setRange(0.1, 80.0)
        self.attack.setDecimals(1)
        self.attack.setSuffix(" ms")
        self.attack.setToolTip("Limiter look-ahead / attack time")
        self.release = QDoubleSpinBox()
        self.release.setRange(1.0, 8000.0)
        self.release.setDecimals(0)
        self.release.setSingleStep(10)
        self.release.setSuffix(" ms")
        lim.addRow("Limiter attack:", self.attack)
        lim.addRow("Limiter release:", self.release)
        mv.addLayout(lim)
        v.addWidget(g_mode)

        g_out = QGroupBox("Output")
        of = QFormLayout(g_out)
        row = QHBoxLayout()
        self.out_dir = QLineEdit()
        self.out_dir.setPlaceholderText("Same folder as source")
        b = QPushButton("…")
        b.setFixedWidth(32)
        b.clicked.connect(self._choose_out_dir)
        row.addWidget(self.out_dir)
        row.addWidget(b)
        of.addRow("Folder:", row)
        self.out_format = QComboBox()
        self.out_format.addItem("Same as source", "")
        for pr in self.profiles.all():
            if is_format_profile(pr):
                self.out_format.addItem(pr.name, pr.id)
        self.out_format.setToolTip(
            "Format of the exported files.\nSame as source: only the audio is processed, everything else is copied.\n"
            "A profile: the file is written in that format (container, video, audio tracks); video that already\n"
            "matches is copied, otherwise it is converted. The output is then checked against the profile.")
        of.addRow("Format:", self.out_format)
        self.suffix = QLineEdit()
        of.addRow("File name suffix:", self.suffix)
        self.overwrite = QCheckBox("Overwrite existing output files")
        of.addRow(self.overwrite)
        note = QLabel("“Same as source” keeps the container, codecs and layout and copies the video. "
                      "With a profile, the file is converted to that format where needed.")
        note.setWordWrap(True)
        note.setStyleSheet("color: palette(mid);")
        of.addRow(note)
        v.addWidget(g_out)

        btn = QPushButton(self.style().standardIcon(QStyle.SP_DialogSaveButton), "  Export conformed files")
        btn.setMinimumHeight(36)
        btn.clicked.connect(self.export_selected)
        self.export_btn = btn
        v.addWidget(btn)
        v.addStretch(1)
        return panel

    # ---- settings
    def settings(self) -> Settings:
        mode = next((m for m, rb in self.mode_buttons.items() if rb.isChecked()), MODE_BOTH)
        return Settings(
            mode=mode,
            target_lufs=self.target.value(),
            true_peak=self.ceiling.value(),
            tolerance_lu=self.tolerance.value(),
            attack_ms=self.attack.value(),
            release_ms=self.release.value(),
            clip=self.clip.isChecked(),
            dual_mono=self.dual_mono.isChecked(),
            pairing=self.pairing.currentData() or PAIRING_AUTO,
            output_dir=self.out_dir.text().strip(),
            suffix=self.suffix.text(),
            overwrite=self.overwrite.isChecked(),
        )

    def _load_settings(self) -> None:
        q = self.qs
        d = Settings()
        self._loading = True
        self.target.setValue(float(q.value("target", d.target_lufs)))
        if int(q.value("settings_version", 0) or 0) < 2:
            q.remove("ceiling")  # adopt the new -3 dBTP default
        self.ceiling.setValue(float(q.value("ceiling", d.true_peak)))
        self.tolerance.setValue(float(q.value("tolerance", d.tolerance_lu)))
        self.attack.setValue(float(q.value("attack", d.attack_ms)))
        self.release.setValue(float(q.value("release", d.release_ms)))
        self.clip.setChecked(q.value("clip", d.clip) in (True, "true", "1"))
        self.dual_mono.setChecked(q.value("dual_mono", d.dual_mono) in (True, "true", "1"))
        idx = self.pairing.findData(str(q.value("pairing", d.pairing)))
        self.pairing.setCurrentIndex(max(0, idx))
        self.out_dir.setText(str(q.value("out_dir", "")))
        self.suffix.setText(str(q.value("suffix", d.suffix)))
        self.overwrite.setChecked(q.value("overwrite", False) in (True, "true", "1"))
        self.mode_buttons.get(str(q.value("mode", d.mode)), self.mode_buttons[MODE_BOTH]).setChecked(True)
        idx = self.out_format.findData(str(q.value("out_format", "")))
        self.out_format.setCurrentIndex(max(0, idx))
        idx = self.profile_combo.findData(str(q.value("profile", DEFAULT_PROFILE_ID)))
        self.profile_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self._show_profile_desc()
        self.last_dir = str(q.value("last_dir", str(Path.home())))
        cols = q.value("columns")
        if cols is not None:
            self.tree.header().restoreState(cols)
        geo = q.value("geometry")
        if geo is not None:
            self.restoreGeometry(geo)
        self._loading = False
        self._sync_preset()
        self._on_mode_changed()

    def _save_settings(self) -> None:
        s = self.settings()
        q = self.qs
        for k, v in (("target", s.target_lufs), ("ceiling", s.true_peak), ("tolerance", s.tolerance_lu),
                     ("attack", s.attack_ms), ("release", s.release_ms), ("clip", s.clip),
                     ("dual_mono", s.dual_mono), ("pairing", s.pairing), ("out_dir", s.output_dir), ("suffix", s.suffix),
                     ("overwrite", s.overwrite), ("mode", s.mode), ("last_dir", self.last_dir),
                     ("profile", self.profile_combo.currentData() or ""),
                     ("out_format", self.out_format.currentData() or "")):
            q.setValue(k, v)
        q.setValue("geometry", self.saveGeometry())
        q.setValue("settings_version", SETTINGS_VERSION)
        q.setValue("columns", self.tree.header().saveState())

    def current_profile(self) -> Optional[Profile]:
        return self.profiles.get(self.profile_combo.currentData())

    def _show_profile_desc(self) -> None:
        pr = self.current_profile()
        self.profile_desc.setText(pr.description if pr else "Only loudness is measured; the format is not checked.")

    def _on_profile_changed(self, *_):
        self._show_profile_desc()
        if getattr(self, "_loading", False):
            return
        pr = self.current_profile()
        if pr is not None and pr.loudness.enabled:
            lo = pr.loudness
            self._loading = True
            self.target.setValue(lo.target_lufs)
            self.ceiling.setValue(lo.true_peak)
            self.tolerance.setValue(lo.tolerance_lu)
            self.dual_mono.setChecked(lo.dual_mono)
            idx = self.pairing.findData(lo.pairing)
            if idx >= 0:
                self.pairing.setCurrentIndex(idx)
            self._loading = False
        self._on_target_changed()

    def _on_preset(self, idx: int) -> None:
        if getattr(self, "_loading", False) or idx >= len(PRESETS):
            return
        _, t, c = PRESETS[idx]
        self._loading = True
        self.target.setValue(t)
        self.ceiling.setValue(c)
        self._loading = False
        self._on_target_changed()

    def _sync_preset(self) -> None:
        idx = len(PRESETS)
        for i, (_, t, c) in enumerate(PRESETS):
            if abs(self.target.value() - t) < 1e-6 and abs(self.ceiling.value() - c) < 1e-6:
                idx = i
                break
        was = self._loading
        self._loading = True
        self.preset.setCurrentIndex(idx)
        self._loading = was

    def _on_target_changed(self, *_):
        if getattr(self, "_loading", False):
            return
        self._sync_preset()
        for e in self.entries.values():
            self._render_entry(e)
        # dual-mono changes the measurement itself
        stale = [e for e in self.entries.values() if e.state in ("ready", "exported") and e.analysis_key != self._analysis_key()]
        if stale:
            self._start(stale, "analyze")
        self._on_selection()

    def _on_mode_changed(self, *_):
        mode = self.settings().mode
        limiter = mode != MODE_LOUDNESS
        self.attack.setEnabled(limiter)
        self.release.setEnabled(limiter)
        self.clip.setText("Hard-clip residual overs at the ceiling" if limiter
                          else "Hard-clip at 0 dBFS when gain overloads")

    def _analysis_key(self) -> tuple:
        pr = self.current_profile()
        # a profile with video requirements needs the video bitstream scan
        return (self.dual_mono.isChecked(), self.pairing.currentData(), bool(pr is not None and pr.video is not None))

    def _choose_out_dir(self):
        d = QFileDialog.getExistingDirectory(self, "Output folder", self.out_dir.text() or self.last_dir)
        if d:
            self.out_dir.setText(d)

    # ---- adding files
    def add_files_dialog(self):
        exts = " ".join(f"*{e}" for e in sorted(MEDIA_EXTS))
        files, _ = QFileDialog.getOpenFileNames(
            self, "Add audio / video files", self.last_dir, f"Media files ({exts});;All files (*)")
        if files:
            self.last_dir = str(Path(files[0]).parent)
            self.add_paths(files)

    def add_folder_dialog(self):
        d = QFileDialog.getExistingDirectory(self, "Add folder", self.last_dir)
        if d:
            self.last_dir = d
            self.add_paths([d])

    def add_paths(self, paths: list[str]) -> None:
        files: list[str] = []
        for p in paths:
            pp = Path(p)
            if pp.is_dir():
                files += sorted(str(f) for f in pp.rglob("*") if f.is_file() and f.suffix.lower() in MEDIA_EXTS)
            elif pp.is_file():
                files.append(str(pp))
        known = {e.job.path for e in self.entries.values()}
        new = []
        for f in files:
            if f in known:
                continue
            known.add(f)
            item = QTreeWidgetItem(self.tree)
            item.setText(COL_FILE, Path(f).name)
            item.setToolTip(COL_FILE, f)
            e = Entry(self.next_uid, FileJob(f), item)
            item.setData(0, Qt.UserRole, e.uid)
            self.entries[e.uid] = e
            self.next_uid += 1
            new.append(e)
            self._render_entry(e)
        self._refresh_placeholder()
        if new:
            self._start(new, "analyze")

    # ---- task management
    def _busy(self) -> list[Entry]:
        return [e for e in self.entries.values() if e.state in ("analyzing", "exporting", "queued")]

    def _start(self, entries: list[Entry], kind: str) -> None:
        if not self._busy():
            self.cancel = threading.Event()
        try:
            ffmpeg_path()
        except FFmpegError as ex:
            QMessageBox.critical(self, DISPLAY_NAME, str(ex))
            return
        settings = self.settings()
        profile = self.current_profile()
        target = self.profiles.get(self.out_format.currentData()) if kind == "export" else None
        for e in entries:
            if e.state in ("analyzing", "exporting") or (e.state == "queued" and e.status):
                continue
            e.state = "queued"
            e.status = "Queued"
            e.job.error = ""
            if kind == "analyze":
                e.analysis_key = self._analysis_key()
            self._render_entry(e)
            self.pool.start(Task(e.uid, e.job, settings, kind, self.cancel, self.signals, profile, target))
        self._update_actions()

    def _on_progress(self, uid: int, frac: float, text: str) -> None:
        e = self.entries.get(uid)
        if not e:
            return
        e.state = "exporting" if text.split()[0] in ("Calibrating", "Exporting", "Verifying") or e.state == "exporting" else "analyzing"
        e.status = f"{text} {frac * 100:.0f}%"
        e.item.setText(COL_STATUS, e.status)
        self._update_overall()

    def _on_finished(self, uid: int) -> None:
        e = self.entries.get(uid)
        if not e:
            return
        e.state = "exported" if e.job.after else "ready"
        e.status = ""
        self._render_entry(e)
        self._task_done(e)

    def _on_failed(self, uid: int, msg: str) -> None:
        e = self.entries.get(uid)
        if not e:
            return
        if msg == "Cancelled":
            e.state = "ready" if e.job.before else "error"
            e.status = "Cancelled"
            if not e.job.before:
                e.job.error = "Cancelled"
        else:
            e.state = "error"
            e.job.error = msg.strip()
            e.status = ""
        self._render_entry(e)
        self._task_done(e)

    def _task_done(self, e: Entry) -> None:
        self._update_actions()
        self._update_overall()
        sel = self._selected_entries()
        if sel and e in sel:
            self._on_selection()

    def cancel_all(self):
        self.cancel.set()
        self.pool.clear()
        for e in self.entries.values():
            if e.state == "queued":
                self._on_failed(e.uid, "Cancelled")

    # ---- rendering
    def _render_entry(self, e: Entry) -> None:
        s = self.settings()
        it = e.item
        job = e.job
        info = job.info
        it.setText(COL_DUR, fmt_duration(info.duration) if info else "")
        # format check: re-evaluated on every render, so profile and target changes apply at once
        pr = self.current_profile()
        if pr is None:
            job.format_report = None
        elif info is not None and e.state in ("ready", "exported"):
            job.format_report = evaluate(job, pr, s)
        fr = job.format_report
        if fr is not None and e.state in ("ready", "exported"):
            n = len([i for i in fr.items if i.status == "fail"])
            text = {"pass": "OK", "warn": "OK (warnings)"}.get(fr.verdict, f"{n} problem{'s' if n != 1 else ''}")
            it.setText(COL_FORMAT, text)
            it.setForeground(COL_FORMAT, GOOD if fr.verdict == "pass" else WARN if fr.verdict == "warn" else BAD)
            it.setToolTip(COL_FORMAT, f"{fr.profile_name}: {fr.summary()}")
        else:
            it.setText(COL_FORMAT, "")
            it.setToolTip(COL_FORMAT, "")
        audio = {st.type_index: st for st in info.audio_streams} if info else {}
        progs = job.programs
        if len(progs) == 1:
            it.setText(COL_AUDIO, progs[0].describe(audio))
        elif progs:
            audible = sum(1 for p in progs if p.key in job.before and not job.before[p.key].is_silent)
            text = f"{len(progs)} programmes"
            if job.before:
                text += f" ({audible} with sound)"
            it.setText(COL_AUDIO, text)
        # children for files with several programmes (e.g. 4 stereo pairs of an 8-track MXF)
        # Reuse existing programme rows when the programmes are unchanged, so the selection survives
        # re-rendering (e.g. when the target or ceiling is edited).
        existing = [it.child(i) for i in range(it.childCount())]
        reuse = len(progs) > 1 and [c.data(0, Qt.UserRole + 1) for c in existing] == [p.key for p in progs]
        if not reuse:
            it.takeChildren()
        rows: list[tuple[QTreeWidgetItem, int]] = []
        if len(progs) > 1:
            for n, p in enumerate(progs):
                ch = existing[n] if reuse else QTreeWidgetItem(it)
                st = audio.get(p.sources[0].stream)
                extra = f" [{st.language}]" if st and st.language and st.language != "und" else ""
                extra += f" {st.title}" if st and st.title else ""
                ch.setText(COL_FILE, f"{p.label}{extra}")
                ch.setText(COL_AUDIO, p.describe(audio))
                ch.setData(0, Qt.UserRole, e.uid)
                ch.setData(0, Qt.UserRole + 1, p.key)
                rows.append((ch, p.key))
            it.setExpanded(True)
            for c in (COL_I, COL_LRA, COL_TP, COL_OVERS, COL_SP, COL_MM, COL_MS, COL_OI, COL_OTP):
                it.setText(c, "")
        elif progs:
            rows.append((it, progs[0].key))
        muted = self.tree.palette().placeholderText().color()
        for row, k in rows:
            b = job.before.get(k)
            a = job.after.get(k)
            if b is not None and b.is_silent:
                for c in (COL_I, COL_LRA, COL_TP, COL_OVERS, COL_SP, COL_MM, COL_MS, COL_OI, COL_OTP):
                    row.setText(c, "")
                if row is not it:
                    row.setText(COL_STATUS, "Silent – ignored")
                    row.setForeground(COL_STATUS, muted)
                    for c in range(len(HEADERS)):
                        row.setForeground(c, muted)
                continue
            if row is not it and b is not None:
                r = a if a is not None else b
                okp = s.goals_met(r) if a is not None else s.conforms(r)
                row.setText(COL_STATUS, "OK" if okp else ("Off target" if a is None else "Check"))
                row.setForeground(COL_STATUS, GOOD if okp else WARN)
            self._set_val(row, COL_I, b.integrated if b else None, "LUFS", s.loudness_ok(b) if b else None)
            self._set_val(row, COL_LRA, b.lra if b else None, "LU")
            self._set_val(row, COL_TP, b.true_peak if b else None, "dBTP", s.peak_ok(b) if b else None)
            if b is not None:
                n_over = len(peak_events(b, s.true_peak))
                row.setText(COL_OVERS, str(n_over))
                row.setTextAlignment(COL_OVERS, Qt.AlignRight | Qt.AlignVCenter)
                row.setForeground(COL_OVERS, GOOD if n_over == 0 else BAD)
            else:
                row.setText(COL_OVERS, "")
            self._set_val(row, COL_SP, b.sample_peak if b else None, "dBFS")
            self._set_val(row, COL_MM, b.max_momentary if b else None, "LUFS")
            self._set_val(row, COL_MS, b.max_short_term if b else None, "LUFS")
            self._set_val(row, COL_OI, a.integrated if a else None, "LUFS", s.loudness_ok(a) if a else None)
            self._set_val(row, COL_OTP, a.true_peak if a else None, "dBTP", s.peak_ok(a) if a else None)
        # status
        if e.state == "error":
            first = (job.error.splitlines() or ["Error"])[0]
            it.setText(COL_STATUS, "Error: " + first[:80])
            it.setForeground(COL_STATUS, BAD)
            it.setToolTip(COL_STATUS, job.error)
        elif e.state in ("ready", "exported"):
            results = job.after if e.state == "exported" else job.before
            if e.state == "exported":
                ok = s.file_goals_met(results)
                full = s.file_conforms(results)
                text = ("Exported ✓" if full else "Exported ✓ (mode goal met)") if ok else "Exported – check notes"
                orep = job.output_report
                if orep is not None and any(i.status == "fail" and i.category != "loudness" for i in orep.items):
                    ok, text = False, "Exported – output format check failed"
            else:
                ok = s.file_conforms(results)
                if results and all(r.is_silent for r in results.values()):
                    text = "Silent – no programme"
                else:
                    text = "Conforms" if ok else "Does not conform"
            if e.status == "Cancelled":
                text += " (export cancelled)"
            it.setText(COL_STATUS, text)
            it.setForeground(COL_STATUS, GOOD if ok else WARN)
            it.setToolTip(COL_STATUS, job.output_path if e.state == "exported" else "")
        else:
            it.setText(COL_STATUS, e.status)
            it.setForeground(COL_STATUS, self.tree.palette().text().color())

    @staticmethod
    def _set_val(item: QTreeWidgetItem, col: int, v: Optional[float], unit: str, ok: Optional[bool] = None) -> None:
        if v is None:
            item.setText(col, "")
            return
        item.setText(col, fmt_db(v, unit) if math.isfinite(v) or v == float("-inf") else "–")
        item.setTextAlignment(col, Qt.AlignRight | Qt.AlignVCenter)
        if ok is not None:
            item.setForeground(col, GOOD if ok else BAD)

    def _refresh_placeholder(self) -> None:
        empty = not self.entries
        self.placeholder.setVisible(empty)
        self.tree.setVisible(True)
        self.tree.setMaximumHeight(16777215)
        if empty:
            self.tree.setMinimumHeight(60)

    def _update_overall(self) -> None:
        busy = self._busy()
        if not busy:
            self.progress.hide()
            n = len(self.entries)
            conf = sum(1 for e in self.entries.values() if e.state in ("ready", "exported")
                       and self.settings().file_conforms(e.job.after or e.job.before))
            err = sum(1 for e in self.entries.values() if e.state == "error")
            self.status_label.setText(f"{n} file{'s' if n != 1 else ''} · {conf} conform" + (f" · {err} error(s)" if err else ""))
            return
        self.progress.show()
        total = len([e for e in self.entries.values() if e.state != "error"]) or 1
        done = 0.0
        for e in self.entries.values():
            if e in busy:
                txt = e.status
                try:
                    done += float(txt.rsplit(" ", 1)[1].rstrip("%")) / 100
                except (IndexError, ValueError):
                    pass
            elif e.state != "error":
                done += 1
        self.progress.setValue(int(100 * done / total))
        self.status_label.setText(f"Working… {len(busy)} file(s) remaining")

    def _update_actions(self) -> None:
        busy = bool(self._busy())
        has = bool(self.entries)
        self.a_cancel.setEnabled(busy)
        self.a_export.setEnabled(has)
        self.export_btn.setEnabled(has)
        self.a_analyze.setEnabled(has)
        self.a_report.setEnabled(any(e.job.before for e in self.entries.values()))
        self.a_clear.setEnabled(has and not busy)
        self.a_remove.setEnabled(has)
        self._update_overall()

    # ---- selection / details
    def _selected_entries(self) -> list[Entry]:
        seen, out = set(), []
        for it in self.tree.selectedItems():
            uid = it.data(0, Qt.UserRole)
            if uid in self.entries and uid not in seen:
                seen.add(uid)
                out.append(self.entries[uid])
        return out

    def _targets(self) -> list[Entry]:
        return self._selected_entries() or list(self.entries.values())

    def _on_selection(self) -> None:
        sel = self._selected_entries()
        if not sel:
            self.details.clear()
            self._refresh_graph_choices(None)
            return
        s = self.settings()
        self.details.setPlainText("\n\n".join(text_report(e.job, s) for e in sel))
        # graph: the selected programme row, else the first selected file
        cur = self.tree.currentItem()
        entry = self.entries.get(cur.data(0, Qt.UserRole)) if cur is not None else None
        entry = entry if entry in sel else sel[0]
        if entry is not self._graph_entry or self.graph_prog.count() != len(entry.job.programs) \
                or (entry.job.after and not self.graph_stage.model().item(1).isEnabled()):
            self._refresh_graph_choices(entry)
        else:
            self._update_graph()
        if cur is not None and cur.parent() is not None:  # a programme row: show that programme
            idx = self.graph_prog.findData(cur.data(0, Qt.UserRole + 1))
            if idx >= 0 and idx != self.graph_prog.currentIndex():
                self.graph_prog.setCurrentIndex(idx)

    # ---- actions
    def remove_selected(self):
        for e in self._selected_entries():
            if e.state in ("analyzing", "exporting"):
                continue
            idx = self.tree.indexOfTopLevelItem(e.item)
            if idx >= 0:
                self.tree.takeTopLevelItem(idx)
            self.entries.pop(e.uid, None)
        self._refresh_placeholder()
        self._update_actions()

    def clear_all(self):
        if self._busy():
            return
        self.tree.clear()
        self.entries.clear()
        self.details.clear()
        self._refresh_graph_choices(None)
        self._refresh_placeholder()
        self._update_actions()

    def reanalyze_selected(self):
        self._start([e for e in self._targets() if e.state not in ("analyzing", "exporting")], "analyze")

    def export_selected(self):
        targets = [e for e in self._targets() if e.state in ("ready", "exported")]
        if not targets:
            QMessageBox.information(self, DISPLAY_NAME, "Nothing to export yet - wait for the analysis to finish.")
            return
        s = self.settings()
        if s.output_dir and not Path(s.output_dir).is_dir():
            try:
                Path(s.output_dir).mkdir(parents=True, exist_ok=True)
            except OSError as ex:
                QMessageBox.critical(self, DISPLAY_NAME, f"Cannot create output folder:\n{ex}")
                return
        if not s.suffix and not s.output_dir:
            QMessageBox.warning(self, DISPLAY_NAME, "Set a file name suffix or a different output folder, "
                                                "otherwise the source files would be overwritten.")
            return
        for e in targets:
            e.job.after = {}
        self._start(targets, "export")

    def save_report(self):
        jobs = [e.job for e in self._targets() if e.job.before or e.job.error]
        if not jobs:
            return
        path, flt = QFileDialog.getSaveFileName(
            self, "Save loudness report", str(Path(self.last_dir) / "loudness-report.txt"),
            "Text report incl. peak log (*.txt);;CSV summary (*.csv);;JSON, everything (*.json);;"
            "Peak log – passages over the ceiling (*.csv);;Loudness log – every 100 ms (*.csv)")
        if not path:
            return
        if not Path(path).suffix:
            path += ".csv" if "CSV" in flt or "log –" in flt else ".json" if "JSON" in flt else ".txt"
        try:
            if flt.startswith("Peak log"):
                n = write_peak_log(jobs, self.settings(), path)
                self.statusBar().showMessage(f"Peak log ({n} passages) saved to {path}", 6000)
                return
            if flt.startswith("Loudness log"):
                n = write_loudness_log(jobs, path)
                self.statusBar().showMessage(f"Loudness log ({n} rows) saved to {path}", 6000)
                return
            write_report(jobs, self.settings(), path)
            self.statusBar().showMessage(f"Report saved to {path}", 6000)
        except OSError as ex:
            QMessageBox.critical(self, DISPLAY_NAME, f"Cannot write report:\n{ex}")

    def open_output_folder(self):
        sel = self._selected_entries()
        d = self.out_dir.text().strip()
        if not d and sel:
            d = str(Path(sel[0].job.output_path or sel[0].job.path).parent)
        if not d:
            d = self.last_dir
        QDesktopServices.openUrl(QUrl.fromLocalFile(d))

    def about(self):
        try:
            ff = ffmpeg_path()
        except FFmpegError:
            ff = "not found"
        QMessageBox.about(
            self, f"About {DISPLAY_NAME}",
            f"<b>{DISPLAY_NAME} {__version__}</b><br>"
            "Checks broadcast files against a format profile (container, video, audio, time code)<br>"
            "and measures / normalises EBU R128 / ITU-R BS.1770-4 loudness and true peak.<br><br>"
            "Measurement and processing use FFmpeg (ebur128, alimiter filters).<br>"
            f"<small>FFmpeg: {ff}</small><br><br>"
            "FFmpeg is licensed under the GNU GPL; see https://ffmpeg.org/legal.html",
        )

    def closeEvent(self, ev):
        if self._busy():
            r = QMessageBox.question(self, DISPLAY_NAME, "Processing is still running. Cancel it and quit?")
            if r != QMessageBox.Yes:
                ev.ignore()
                return
            self.cancel_all()
            self.pool.waitForDone(5000)
        self._save_settings()
        super().closeEvent(ev)


def main(argv: Optional[list[str]] = None) -> int:
    app = QApplication(sys.argv if argv is None else argv)
    app.setApplicationName(APP_NAME)
    app.setOrganizationName(APP_NAME)
    app.setWindowIcon(app_icon())
    w = MainWindow()
    w.show()
    files = [a for a in (argv if argv is not None else sys.argv)[1:] if Path(a).exists()]
    if files:
        w.add_paths(files)
    return app.exec()
