"""The watch-folder service: finds files, checks them in the background, keeps the results.

Design rules (users keep working with the files while they are checked):

- Files are only ever *read*. Nothing is locked, moved or written next to them.
- A file is checked once it has stopped changing (size and time stamp unchanged for
  ``stable_seconds``) - so files that are still being copied are left alone.
- Renaming or moving a file (within the watch folders) is recognised by its identity
  (inode, size, time stamp). A check that is running is restarted under the new name;
  a finished result simply follows the file.
- A file that changes while it is checked is cancelled and checked again later; a file
  that disappears is cancelled.
- Each check can be cancelled. *Pause* suspends all running checks at once (their
  ffmpeg processes stop reading, which frees the network) and starts no new ones until
  *resume*; suspended checks continue where they stopped.
"""
from __future__ import annotations

import fnmatch
import gzip
import json
import logging
import math
import os
import threading
import time
import traceback
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from .. import __version__
from ..check import export_file, run_check
from ..ffmpeg import Cancelled, FFmpegError, ProcessControl
from ..processing import MODE_BOTH, FileJob
from ..profiles import ProfileSet
from ..report import job_dict, text_report
from ..transcode import is_format_profile
from .config import ServiceConfig, WatchFolder, load_config, save_config
from .store import (CANCELLED, DONE, ERROR, MISSING, QUEUED, RUNNING, WAITING, Record, Store)

log = logging.getLogger("broadcastchecker.service")

CURVE_FIELDS = ("frame_times", "frame_m", "frame_s", "frame_i", "frame_peaks")


@dataclass
class Run:
    """A check in progress."""
    record_id: int
    cancel: threading.Event = field(default_factory=threading.Event)
    control: ProcessControl = field(default_factory=ProcessControl)
    reason: str = ""  # why it was cancelled: user, renamed, modified, missing, paused, shutdown, removed
    last_tick: float = 0.0


@dataclass
class FileStat:
    path: str
    size: int
    mtime_ns: int
    dev: int
    ino: int
    folder: WatchFolder


class Service:
    def __init__(self, config_dir: str | Path, data_dir: str | Path):
        self.config_dir = Path(config_dir)
        self.data_dir = Path(data_dir)
        self.config_path = self.config_dir / "config.json"
        self.profiles = ProfileSet(self.config_dir / "profiles.json")
        self.config = load_config(self.config_path)
        if not self.config_path.exists():
            save_config(self.config_path, self.config)
        self.store = Store(self.data_dir / "state.db")
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self.records: dict[int, Record] = {}
        self.active: dict[int, Run] = {}
        self.paused: bool = bool(self.store.get_meta("paused", False))
        self.folder_status: dict[str, dict] = {}
        self.events: deque[dict] = deque(maxlen=300)
        self.version = 0  # bumped on every change, so clients can tell whether anything moved
        self._next_id = self.store.next_id()
        self._stop = threading.Event()
        self._wake_scan = threading.Event()
        self._threads: list[threading.Thread] = []
        self.last_scan = 0.0
        for r in self.store.load():
            if r.status == RUNNING:  # interrupted by a restart
                r.status, r.stage, r.progress = QUEUED, "", 0.0
            self.records[r.id] = r

    # ---- lifecycle -----------------------------------------------------------------------------

    def start(self) -> None:
        t = threading.Thread(target=self._scan_loop, name="scanner", daemon=True)
        t.start()
        self._threads.append(t)
        for i in range(16):  # the configured number of them take work
            t = threading.Thread(target=self._worker_loop, args=(i,), name=f"worker-{i}", daemon=True)
            t.start()
            self._threads.append(t)
        self._event("info", f"Service started ({len(self.config.folders)} watch folder(s))"
                    + (" - processing is paused" if self.paused else ""))

    def stop(self, timeout: float = 10.0) -> None:
        self._stop.set()
        self._wake_scan.set()
        with self.cond:
            for rid in list(self.active):
                self._cancel_run(rid, "shutdown")
                if rid in self.records:
                    self.store.save(self.records[rid])
            self.cond.notify_all()
        end = time.monotonic() + timeout
        for t in self._threads:
            t.join(max(0.0, end - time.monotonic()))
        self.store.close()

    # ---- helpers -------------------------------------------------------------------------------

    def _changed(self) -> None:
        self.version += 1
        self.cond.notify_all()

    def _event(self, level: str, text: str, record: Optional[Record] = None) -> None:
        with self.lock:
            self.events.appendleft({"time": time.time(), "level": level, "text": text,
                                    "file": record.id if record else None})
            self._changed()
        getattr(log, "warning" if level in ("warn", "error") else "info")(text)

    def _save(self, r: Record) -> None:
        self.store.save(r)
        self._changed()

    def _ignored(self, name: str) -> bool:
        if not any(name.lower().endswith(e) for e in self.config.extensions):
            return True
        return any(fnmatch.fnmatch(name, pat) for pat in self.config.ignore)

    # ---- scanning ------------------------------------------------------------------------------

    def scan_now(self) -> None:
        self._wake_scan.set()

    def _scan_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.scan_once()
            except Exception:  # noqa: BLE001 - the scanner must keep running
                log.exception("scan failed")
            self._wake_scan.wait(self.config.scan_interval)
            self._wake_scan.clear()

    def _walk(self, wf: WatchFolder) -> list[FileStat]:
        out: list[FileStat] = []
        root = wf.path
        if not os.path.isdir(root):
            raise OSError(f"folder not found: {root}")
        stack = [root]
        while stack:
            d = stack.pop()
            try:
                it = os.scandir(d)
            except OSError:
                if d == root:
                    raise
                continue  # unreadable sub-folder: skip it, don't fail the whole scan
            with it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            if wf.recursive and not e.name.startswith("."):
                                stack.append(e.path)
                            continue
                        if not e.is_file() or self._ignored(e.name):
                            continue
                        st = e.stat()
                    except OSError:
                        continue
                    out.append(FileStat(os.path.normpath(e.path), st.st_size, st.st_mtime_ns,
                                        st.st_dev, st.st_ino, wf))
        return out

    def scan_once(self) -> None:
        cfg = self.config
        listing: dict[str, FileStat] = {}
        scanned: set[str] = set()
        status: dict[str, dict] = {}
        for wf in cfg.folders:
            if not wf.enabled:
                status[wf.path] = {"ok": True, "files": 0, "error": "", "disabled": True}
                continue
            try:
                files = self._walk(wf)
            except OSError as e:
                status[wf.path] = {"ok": False, "files": 0, "error": str(e)}
                continue
            scanned.add(wf.path)
            status[wf.path] = {"ok": True, "files": len(files), "error": ""}
            for f in files:
                listing.setdefault(f.path, f)  # nested watch folders: the first one wins
        now = time.time()
        with self.cond:
            prev = self.folder_status
            self.folder_status = status
            for path, st in status.items():
                if not st["ok"] and prev.get(path, {}).get("ok", True):
                    self._event("error", f"Cannot read watch folder {path}: {st['error']}")
            configured = {wf.path for wf in cfg.folders}
            for r in list(self.records.values()):
                if r.folder not in configured:  # folder removed from the configuration
                    self._forget(r, "removed")
            present = {r.path: r for r in self.records.values() if r.status != MISSING}
            vanished = [r for p, r in present.items() if r.folder in scanned and p not in listing]
            missing = [r for r in self.records.values() if r.status == MISSING]
            for path in sorted(p for p in listing if p not in present):
                st = listing[path]
                r = self._match(st, vanished, missing)
                if r is not None:
                    (vanished if r in vanished else missing).remove(r)
                    self._moved(r, st, now)
                else:
                    self._new(st, now)
            for r in vanished:
                self._vanished(r, now)
            for path, r in present.items():
                st = listing.get(path)
                if st is not None and (st.size != r.size or st.mtime_ns != r.mtime_ns):
                    self._modified(r, st, now)
                elif st is not None and st.ino and st.ino != r.ino:
                    r.dev, r.ino = st.dev, st.ino  # replaced by an identical copy (or a remount)
            self._promote_stable(now, listing)
            keep = cfg.forget_missing_hours * 3600
            for r in [r for r in self.records.values() if r.status == MISSING and now - r.missing_since > keep]:
                self._forget(r, "forgotten")
            self.last_scan = now
            self._changed()

    @staticmethod
    def _match(st: FileStat, vanished: list[Record], missing: list[Record]) -> Optional[Record]:
        """The record a newly seen path belongs to, if it is a known file under a new name."""
        same = lambda r: r.size == st.size and r.mtime_ns == st.mtime_ns  # noqa: E731
        for r in vanished + missing:
            if st.ino and r.ino and st.ino == r.ino and same(r):
                return r
        # file systems without stable inode numbers: same size and time stamp
        for r in vanished:
            if same(r):
                return r
        name = os.path.basename(st.path)
        for r in missing:
            if same(r) and os.path.basename(r.path) == name:
                return r
        return None

    def _new(self, st: FileStat, now: float) -> None:
        r = Record(id=self._next_id, path=st.path, folder=st.folder.path, profile=st.folder.profile,
                   size=st.size, mtime_ns=st.mtime_ns, dev=st.dev, ino=st.ino, status=WAITING,
                   first_seen=now, changed_at=now, stage="Waiting until the file stops changing")
        self._next_id += 1
        self.records[r.id] = r
        self._save(r)

    def _moved(self, r: Record, st: FileStat, now: float) -> None:
        old = r.path
        r.path, r.folder, r.dev, r.ino = st.path, st.folder.path, st.dev, st.ino
        profile_changed = r.profile != st.folder.profile
        r.profile = st.folder.profile
        came_back = r.status == MISSING
        r.missing_since = 0.0
        if r.id in self.active:
            self._cancel_run(r.id, "renamed")
            self._event("info", f"Renamed while checking: {os.path.basename(old)} → {r.name} - check restarted", r)
        else:
            if came_back:
                r.status = r.prev_status or WAITING
                r.prev_status = ""
                if r.status == RUNNING:
                    r.status = QUEUED
            if profile_changed and r.status in (DONE, ERROR):
                self._queue(r, front=False)
            elif r.status == DONE:
                self._move_reports(r)
            what = "Reappeared" if came_back else "Renamed"
            self._event("info", f"{what}: {old} → {r.path}", r)
        self._save(r)

    def _vanished(self, r: Record, now: float) -> None:
        if r.id in self.active:
            self._cancel_run(r.id, "missing")
            self._event("warn", f"Disappeared while checking: {r.path} - check cancelled", r)
        else:
            r.prev_status = r.status
            r.status = MISSING
        r.missing_since = now
        self._save(r)

    def _modified(self, r: Record, st: FileStat, now: float) -> None:
        r.size, r.mtime_ns, r.dev, r.ino = st.size, st.mtime_ns, st.dev, st.ino
        r.changed_at = now
        if r.id in self.active:
            self._cancel_run(r.id, "modified")
            self._event("warn", f"Changed while checking: {r.name} - will be checked again", r)
        elif r.status != WAITING:
            if r.status in (DONE, ERROR, CANCELLED):
                self._event("info", f"Changed: {r.name} - will be checked again", r)
            self._reset(r, WAITING)
        r.stage = "Waiting until the file stops changing"
        self._save(r)

    def _promote_stable(self, now: float, listing: dict[str, FileStat]) -> None:
        stable = self.config.stable_seconds
        for r in self.records.values():
            if r.status != WAITING or r.path not in listing:
                continue
            # judged by our own observation, not the file's time stamp (clocks of file servers differ)
            if now - r.changed_at < stable:
                continue
            if not _readable(r.path):  # e.g. still held exclusively by the copying program
                continue
            self._queue(r, front=False)
            self._save(r)

    # ---- state changes -------------------------------------------------------------------------

    @staticmethod
    def _reset(r: Record, status: str) -> None:
        r.status = status
        r.stage, r.progress, r.error = "", 0.0, ""
        r.verdict = r.summary = r.loudness = ""
        r.export_status = r.output_verdict = r.output_summary = r.export_error = ""
        r.result = None
        r.checked_size = r.checked_mtime_ns = -1

    def _queue(self, r: Record, front: bool) -> None:
        r.status = QUEUED
        r.stage, r.progress, r.error = "", 0.0, ""
        r.queued_at = 0.0 if front else time.time()

    def _cancel_run(self, rid: int, reason: str) -> None:
        """Cancel a running check and put its record in the state that follows *reason*."""
        run = self.active.get(rid)
        r = self.records.get(rid)
        if run is None:
            return
        run.reason = reason
        run.cancel.set()
        if r is None:
            return
        if reason == "user":
            r.status, r.stage = CANCELLED, "Cancelled"
        elif reason in ("renamed", "paused", "shutdown"):
            self._queue(r, front=True)
            r.stage = "Restarting under the new name" if reason == "renamed" else ""
        elif reason == "modified":
            self._reset(r, WAITING)
        elif reason == "missing":
            r.prev_status = QUEUED
            r.status = MISSING
        r.progress = 0.0 if r.status != CANCELLED else r.progress

    def _forget(self, r: Record, reason: str) -> None:
        if r.id in self.active:
            self._cancel_run(r.id, "removed")
        self.records.pop(r.id, None)
        self.store.delete(r.id)
        _unlink(self._curve_path(r.id))
        self._changed()

    # ---- user actions --------------------------------------------------------------------------

    def cancel(self, rid: int) -> bool:
        with self.cond:
            r = self.records.get(rid)
            if r is None:
                return False
            if rid in self.active:
                self._cancel_run(rid, "user")
            elif r.status in (WAITING, QUEUED):
                r.status, r.stage = CANCELLED, "Cancelled"
            else:
                return False
            self._save(r)
        self._event("info", f"Cancelled: {r.name}", r)
        return True

    def recheck(self, rid: int, front: bool = True) -> bool:
        with self.cond:
            r = self.records.get(rid)
            if r is None or r.status == MISSING or rid in self.active:
                return False
            self._queue(r, front=front)
            self._save(r)
        self._event("info", f"Queued again: {r.name}", r)
        return True

    def request_export(self, rid: int) -> bool:
        """Check the file again and write a conformed copy (with its folder's export settings)."""
        with self.cond:
            r = self.records.get(rid)
            if r is None or r.status == MISSING or rid in self.active:
                return False
            wf = self._folder(r.folder)
            if wf is None or not wf.export_dir:
                raise ValueError("set an export folder for this watch folder first (Settings)")
            r.export_requested = True
            self._queue(r, front=True)
            self._save(r)
        self._event("info", f"Export requested: {r.name}", r)
        return True

    def _folder(self, path: str) -> Optional[WatchFolder]:
        return next((f for f in self.config.folders if f.path == path), None)

    def forget(self, rid: int) -> bool:
        with self.cond:
            r = self.records.get(rid)
            if r is None:
                return False
            self._forget(r, "user")
        return True

    def pause(self) -> None:
        with self.cond:
            if self.paused:
                return
            self.paused = True
            self.store.set_meta("paused", True)
            for rid, run in list(self.active.items()):
                if not run.control.pause():  # cannot suspend here (Windows): restart later
                    self._cancel_run(rid, "paused")
                    if rid in self.records:
                        self.store.save(self.records[rid])
            self._changed()
        self._event("info", "Processing paused")

    def resume(self) -> None:
        with self.cond:
            if not self.paused:
                return
            self.paused = False
            self.store.set_meta("paused", False)
            for run in self.active.values():
                run.last_tick = time.monotonic()  # the pause does not count as processing time
                run.control.resume()
            self._changed()
        self._event("info", "Processing resumed")

    def update_config(self, data: Any) -> ServiceConfig:
        c = ServiceConfig.from_dict(data)
        unknown = [f.profile for f in c.folders if self.profiles.get(f.profile) is None]
        unknown += [f.export_format for f in c.folders if f.export_format and self.profiles.get(f.export_format) is None]
        if unknown:
            raise ValueError(f"unknown profile(s): {', '.join(sorted(set(unknown)))}")
        with self.cond:
            save_config(self.config_path, c)
            # a changed profile applies to files that haven't been checked yet (and to new files);
            # finished files keep their result, running checks finish with the profile they started with
            new_profiles = {f.path: f.profile for f in c.folders}
            self.config = c
            pending = (WAITING, QUEUED)
            for r in self.records.values():
                p = new_profiles.get(r.folder)
                if p is None or p == r.profile or r.id in self.active:
                    continue
                if r.status in pending or (r.status == MISSING and r.prev_status in pending + (RUNNING,)):
                    r.profile = p
                    self.store.save(r)
            self._changed()
        self._event("info", "Settings saved")
        self.scan_now()
        return c

    def update_profiles(self, text: str) -> None:
        with self.cond:
            self.profiles.save_user(text)
            self._changed()
        self._event("info", "Profiles saved")

    # ---- processing ----------------------------------------------------------------------------

    def _next_record(self, idx: int) -> Optional[Record]:
        if self.paused or self._stop.is_set() or idx >= self.config.workers or len(self.active) >= self.config.workers:
            return None
        queued = [r for r in self.records.values() if r.status == QUEUED and r.id not in self.active]
        if not queued:
            return None
        return min(queued, key=lambda r: (r.queued_at, r.id))

    def _worker_loop(self, idx: int) -> None:
        while not self._stop.is_set():
            with self.cond:
                r = self._next_record(idx)
                while r is None:
                    if self._stop.is_set():
                        return
                    self.cond.wait(1.0)
                    r = self._next_record(idx)
                run = Run(r.id, last_tick=time.monotonic())
                self.active[r.id] = run
                r.status, r.stage, r.progress, r.error = RUNNING, "Starting", 0.0, ""
                r.started_at, r.finished_at, r.active_seconds = time.time(), 0.0, 0.0
                wf = self._folder(r.folder)
                if wf is not None:
                    r.profile = wf.profile  # a check always uses the folder's current settings
                path, profile_id, sig = r.path, r.profile, (r.size, r.mtime_ns)
                export_rule = (wf.export, wf.export_format, wf.export_dir, wf.path) if wf else ("off", "", "", "")
                requested = r.export_requested
                self._save(r)
            self._process(r.id, run, path, profile_id, sig, export_rule, requested)

    def _progress(self, rid: int, run: Run, frac: float, text: str) -> None:
        with self.lock:
            r = self.records.get(rid)
            if r is None or r.status != RUNNING or self.active.get(rid) is not run:
                return
            now = time.monotonic()
            dt = now - run.last_tick
            run.last_tick = now
            if dt < 5:  # a longer gap is a pause
                r.active_seconds += dt
            r.progress = max(0.0, min(1.0, frac))
            r.stage = text
            self.version += 1  # progress is not persisted, only shown

    def _process(self, rid: int, run: Run, path: str, profile_id: str, sig: tuple[int, int],
                 export_rule: tuple[str, str, str, str] = ("off", "", "", ""), requested: bool = False) -> None:
        profile = self.profiles.get(profile_id)
        job = FileJob(path)
        error = export_error = ""
        exported = False
        ok = False
        try:
            if profile is None:
                raise FFmpegError(f"unknown profile '{profile_id}' - check the watch folder settings")
            settings = profile.settings()
            run_check(job, profile, settings, progress=lambda f, t: self._progress(rid, run, f, t),
                      cancel=run.cancel, control=run.control, read_limit_mbps=self.config.read_limit_mbps)
            mode, fmt, out_dir, folder = export_rule
            verdict = job.format_report.verdict if job.format_report is not None else "pass"
            if out_dir and (requested or mode == "always" or (mode == "failed" and verdict == "fail")):
                try:
                    self._export(job, run, rid, profile, fmt, out_dir, folder)
                    exported = True
                except FFmpegError as e:
                    export_error = str(e)
            ok = True
        except Cancelled:
            ok = False
        except FFmpegError as e:
            error = str(e)
        except Exception as e:  # noqa: BLE001 - keep the worker alive, show the problem
            error = f"{e}\n{traceback.format_exc()}"
        result = None
        if ok and profile is not None:
            try:
                result = self._result(job, profile, settings)
            except Exception as e:  # noqa: BLE001
                ok, error = False, f"cannot write the report: {e}"
        with self.cond:
            self.active.pop(rid, None)
            r = self.records.get(rid)
            if r is None:
                self._changed()
                return
            now = time.time()
            if r.status == RUNNING or (ok and run.reason == "renamed"):
                # finished normally - or renamed at the very end (same content, result still valid)
                r.finished_at = now
                if ok and result is not None:
                    self._apply_result(r, job, result, sig)
                    r.status, r.stage, r.progress = DONE, "", 1.0
                    r.export_requested = False
                    r.export_error = export_error.strip()
                    r.export_status = "done" if exported else ("error" if export_error else "")
                    r.output_path = job.output_path if exported else ""
                    orep = job.output_report
                    r.output_verdict = orep.verdict if exported and orep is not None else ""
                    r.output_summary = orep.summary() if exported and orep is not None else ""
                elif error:
                    if not os.path.exists(r.path) and run.reason == "":
                        # the file went away mid-read; the next scan sorts out a rename
                        r.prev_status, r.status, r.missing_since = QUEUED, MISSING, now
                    else:
                        r.status, r.stage, r.error = ERROR, "", error.strip()
                elif r.status == RUNNING:
                    r.status, r.stage = QUEUED, ""
            self._save(r)
        if ok and result is not None and (r.status == DONE):
            self._event("fail" if r.verdict == "fail" else "info",
                        f"Checked: {r.name} - {_VERDICT.get(r.verdict, r.verdict)}"
                        + (f" ({r.summary})" if r.verdict != "pass" else ""), r)
            if exported:
                self._event("fail" if r.output_verdict == "fail" else "info",
                            f"Exported: {r.output_path} - output {_VERDICT.get(r.output_verdict, 'written')}"
                            + (f" ({r.output_summary})" if r.output_verdict not in ("pass", "") else ""), r)
            elif export_error:
                self._event("error", f"Export failed: {r.name} - {export_error.splitlines()[0][:200]}", r)
        elif error and r.status == ERROR:
            self._event("error", f"Error: {r.name} - {error.splitlines()[0][:200]}", r)

    def _export(self, job: FileJob, run: Run, rid: int, profile, fmt: str, out_dir: str, folder: str) -> None:
        target = self.profiles.get(fmt) if fmt else None
        if fmt and target is None:
            raise FFmpegError(f"unknown export format '{fmt}' - check the watch folder settings")
        s = (target or profile).settings()
        s.mode = MODE_BOTH
        try:
            rel = os.path.relpath(os.path.dirname(job.path), folder)
        except ValueError:
            rel = "."
        s.output_dir = os.path.normpath(os.path.join(out_dir, rel)) if not rel.startswith("..") else out_dir
        s.suffix, s.overwrite = "", True
        export_file(job, s, target, progress=lambda f, t: self._progress(rid, run, f, t),
                    cancel=run.cancel, control=run.control, check_profile=profile)

    def _result(self, job: FileJob, profile, settings) -> dict:
        d = _clean(job_dict(job, settings))
        d["profile"] = {"id": profile.id, "name": profile.name}
        d["settings"] = {"target_lufs": settings.target_lufs, "tolerance_lu": settings.tolerance_lu,
                         "true_peak": settings.true_peak}
        d["generator"] = f"Broadcast File Checker {__version__}"
        d["text_report"] = text_report(job, settings)
        return d

    def _apply_result(self, r: Record, job: FileJob, result: dict, sig: tuple[int, int]) -> None:
        fr = job.format_report
        r.result = result
        r.checked_size, r.checked_mtime_ns = sig
        r.verdict = fr.verdict if fr is not None else ""
        r.summary = fr.summary() if fr is not None else ""
        r.duration = job.info.duration if job.info else None
        r.media = _media_line(job)
        audible = [p for p in job.programs if p.key in job.before and not job.before[p.key].is_silent]
        if audible:
            b = job.before[audible[0].key]
            r.loudness = f"{b.integrated:.1f} LUFS · {b.true_peak:.1f} dBTP" + \
                (f" ({audible[0].label})" if len(job.programs) > 1 else "")
        else:
            r.loudness = "silent" if job.programs else ""
        self._write_curves(r.id, job)
        self._write_reports(r)

    # ---- reports and curves --------------------------------------------------------------------

    def reports_root(self) -> Path:
        return Path(self.config.reports_dir) if self.config.reports_dir else self.data_dir / "reports"

    def _report_base(self, r: Record) -> Path:
        try:
            rel = Path(os.path.relpath(r.path, r.folder))
        except ValueError:
            rel = Path(r.name)
        folder = Path(r.folder).name or "root"
        return self.reports_root() / folder / rel

    def _write_reports(self, r: Record) -> None:
        if r.result is None:
            return
        base = self._report_base(r)
        base.parent.mkdir(parents=True, exist_ok=True)
        txt = base.with_name(base.name + ".qc.txt")
        js = base.with_name(base.name + ".qc.json")
        header = f"Broadcast File Checker {__version__} - QC report\n" \
                 f"Profile: {r.result.get('profile', {}).get('name', r.profile)}\n" \
                 f"Checked: {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(r.finished_at or time.time()))}\n\n"
        _atomic_write(txt, header + r.result.get("text_report", "") + "\n")
        data = {k: v for k, v in r.result.items() if k != "text_report"}
        _atomic_write(js, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        r.report = str(txt)

    def _move_reports(self, r: Record) -> None:
        """Re-issue the reports of a finished file under its new name."""
        if r.result is None:
            return
        old = r.report
        if r.result.get("file") is not None:
            r.result["file"] = r.path
            if "text_report" in r.result:
                lines = r.result["text_report"].split("\n", 1)
                r.result["text_report"] = r.path + ("\n" + lines[1] if len(lines) > 1 else "")
        try:
            self._write_reports(r)
        except OSError as e:
            log.warning("cannot write reports for %s: %s", r.path, e)
            return
        if old and old != r.report:
            _unlink(Path(old))
            _unlink(Path(old[: -len(".qc.txt")] + ".qc.json") if old.endswith(".qc.txt") else None)

    def _curve_path(self, rid: int) -> Path:
        return self.data_dir / "curves" / f"{rid}.json.gz"

    def _write_curves(self, rid: int, job: FileJob) -> None:
        progs = []
        for p in job.programs:
            res = job.before.get(p.key)
            if res is None or res.is_silent:
                continue
            progs.append({
                "key": p.key, "label": p.label,
                "t": [round(x, 2) for x in res.frame_times],
                "m": _r1(res.frame_m), "s": _r1(res.frame_s), "i": _r1(res.frame_i), "tp": _r1(res.frame_peaks),
                "channels": [p.channel_label(c) for c in range(max(1, p.channels))],
                "chi": list(res.frame_channels),
            })
        path = self._curve_path(rid)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        with gzip.open(tmp, "wt", encoding="utf-8") as f:
            json.dump({"programmes": progs}, f, separators=(",", ":"))
        tmp.replace(path)

    def curves(self, rid: int, key: Optional[int], points: int = 2400) -> Optional[dict]:
        path = self._curve_path(rid)
        if not path.is_file():
            return None
        with gzip.open(path, "rt", encoding="utf-8") as f:
            data = json.load(f)
        progs = data.get("programmes", [])
        if not progs:
            return {"programmes": [], "curve": None}
        prog = next((p for p in progs if p["key"] == key), progs[0])
        return {"programmes": [{"key": p["key"], "label": p["label"]} for p in progs],
                "curve": _downsample(prog, points)}

    # ---- views ---------------------------------------------------------------------------------

    def state(self) -> dict:
        with self.lock:
            files = [r.summary_dict() for r in self.records.values()]
            counts: dict[str, int] = {}
            for r in self.records.values():
                counts[r.status] = counts.get(r.status, 0) + 1
            for f in files:
                f["paused"] = self.paused and f["status"] == RUNNING
                f["eta"] = _eta(f)
            return {
                "version": self.version, "paused": self.paused, "app_version": __version__,
                "workers": self.config.workers, "read_limit_mbps": self.config.read_limit_mbps,
                "last_scan": self.last_scan, "counts": counts, "files": files,
                "folders": [{"path": wf.path, "profile": wf.profile, "enabled": wf.enabled,
                             "export": wf.export, "export_format": wf.export_format, "export_dir": wf.export_dir,
                             **self.folder_status.get(wf.path, {"ok": True, "files": 0, "error": ""})}
                            for wf in self.config.folders],
                "events": list(self.events)[:100],
                "profile_names": {p.id: p.name for p in self.profiles.all()},
                "format_profiles": [p.id for p in self.profiles.all() if is_format_profile(p)],
                "profiles_error": self.profiles.error,
            }

    def detail(self, rid: int) -> Optional[dict]:
        with self.lock:
            r = self.records.get(rid)
            if r is None:
                return None
            d = r.summary_dict()
            d["paused"] = self.paused and r.status == RUNNING
            d["eta"] = _eta(d)
            d["result"] = {k: v for k, v in (r.result or {}).items() if k != "text_report"} if r.result else None
            d["has_curves"] = self._curve_path(rid).is_file()
            return d

    def report_text(self, rid: int) -> Optional[str]:
        with self.lock:
            r = self.records.get(rid)
            return r.result.get("text_report") if r is not None and r.result else None

    def report_json(self, rid: int) -> Optional[dict]:
        with self.lock:
            r = self.records.get(rid)
            if r is None or not r.result:
                return None
            return {k: v for k, v in r.result.items() if k != "text_report"}


_VERDICT = {"pass": "passed", "warn": "passed with warnings", "fail": "FAILED"}


def _eta(f: dict) -> Optional[float]:
    p, t = f.get("progress") or 0.0, f.get("active_seconds") or 0.0
    if f.get("status") != RUNNING or p < 0.02 or t < 2:
        return None
    return t * (1 - p) / p


def _media_line(job: FileJob) -> str:
    info = job.info
    if info is None:
        return ""
    bits = [(info.format_name or "").split(",")[0].upper()]
    v = info.main_video
    if v is not None:
        fps = ""
        try:
            n, d = (v.frame_rate or "0/1").split("/")
            fps = f" {int(n) / int(d):g}"
        except (ValueError, ZeroDivisionError):
            pass
        order = {"tt": "i", "bb": "i", "tb": "i", "bt": "i", "progressive": "p"}.get(v.field_order, "")
        bits.append(f"{v.codec_name} {v.width}×{v.height}{order}{fps}")
    a = info.audio_streams
    if a:
        bits.append(f"{len(a)}× {a[0].codec_name}" if len(a) > 1 else a[0].codec_name)
    return ", ".join(b for b in bits if b)


def _readable(path: str) -> bool:
    try:
        with open(path, "rb"):
            return True
    except OSError:
        return False


def _unlink(p: Optional[Path]) -> None:
    if p is None:
        return
    try:
        p.unlink()
    except OSError:
        pass


def _atomic_write(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def _r1(values) -> list:
    return [round(v, 1) if math.isfinite(v) else None for v in values]


def _clean(o: Any) -> Any:
    """JSON-safe copy: NaN / infinity become None."""
    if isinstance(o, float):
        return o if math.isfinite(o) else None
    if isinstance(o, dict):
        return {k: _clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_clean(v) for v in o]
    return o


def _downsample(prog: dict, points: int) -> dict:
    """Reduce a curve to about *points* columns, keeping each column's extremes."""
    t = prog["t"]
    n = len(t)
    out = {"key": prog["key"], "label": prog["label"], "channels": prog.get("channels", [])}
    if n <= points:
        out.update({k: prog[k] for k in ("t", "m", "s", "i", "tp")})
        out["chi"] = prog.get("chi", [])
        return out
    step = n / points
    cols = {k: [] for k in ("t", "m", "s", "i", "tp", "m_lo", "chi")}
    for c in range(points):
        a, b = int(c * step), max(int((c + 1) * step), int(c * step) + 1)
        cols["t"].append(t[min(b, n) - 1])
        for k in ("s", "i"):
            seg = [v for v in prog[k][a:b] if v is not None]
            cols[k].append(seg[-1] if seg else None)
        seg = [v for v in prog["m"][a:b] if v is not None]
        cols["m"].append(max(seg) if seg else None)
        cols["m_lo"].append(min(seg) if seg else None)
        tp = prog["tp"][a:b]
        best = None
        for j, v in enumerate(tp):
            if v is not None and (best is None or v > tp[best]):
                best = j
        cols["tp"].append(tp[best] if best is not None else None)
        chi = prog.get("chi") or []
        cols["chi"].append(chi[a + best] if best is not None and a + best < len(chi) else 0)
    out.update(cols)
    return out
