"""Persistent state of the watch-folder service (SQLite in the data folder)."""
from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any, Optional

# File states
WAITING = "waiting"  # seen, waiting until it stops changing (still being copied)
QUEUED = "queued"
RUNNING = "running"
DONE = "done"
ERROR = "error"
CANCELLED = "cancelled"
MISSING = "missing"  # disappeared; kept for a while in case it comes back (share remounted)
STATES = (WAITING, QUEUED, RUNNING, DONE, ERROR, CANCELLED, MISSING)


@dataclass
class Record:
    id: int
    path: str
    folder: str  # watch folder the file was found in
    profile: str
    size: int = 0
    mtime_ns: int = 0
    dev: int = 0
    ino: int = 0
    status: str = WAITING
    prev_status: str = ""  # status before the file went missing
    stage: str = ""
    progress: float = 0.0
    verdict: str = ""  # pass / warn / fail (DONE only)
    summary: str = ""
    loudness: str = ""  # headline loudness of the main programme
    media: str = ""  # short format description ("MXF, mpeg2video 1920x1080 25 fps, 8 audio")
    duration: Optional[float] = None
    error: str = ""
    first_seen: float = 0.0
    changed_at: float = 0.0  # last time size / mtime were seen changing (stability timer)
    queued_at: float = 0.0  # queue order: smaller is first
    started_at: float = 0.0
    finished_at: float = 0.0
    missing_since: float = 0.0
    active_seconds: float = 0.0  # processing time of the current / last run, pauses excluded
    checked_size: int = -1  # file signature the result belongs to
    checked_mtime_ns: int = -1
    report: str = ""  # path of the TXT report (the JSON report has the same stem)
    export_requested: bool = False  # export at the next check, whatever the folder's rule says
    export_status: str = ""  # "", done, error
    output_path: str = ""
    output_verdict: str = ""  # format check of the exported file (pass / warn / fail)
    output_summary: str = ""
    export_error: str = ""
    result: Optional[dict] = field(default=None, repr=False)

    @property
    def name(self) -> str:
        return Path(self.path).name

    def summary_dict(self) -> dict:
        d = asdict(self)
        d.pop("result", None)
        d["name"] = self.name
        return d


_COLUMNS = [f.name for f in fields(Record)]


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
        self._db.execute("CREATE TABLE IF NOT EXISTS files (id INTEGER PRIMARY KEY, data TEXT NOT NULL)")
        self._db.commit()
        self._closed = False

    def load(self) -> list[Record]:
        with self._lock:
            rows = self._db.execute("SELECT id, data FROM files").fetchall()
        out = []
        for rid, data in rows:
            try:
                d = json.loads(data)
                out.append(Record(**{k: v for k, v in d.items() if k in _COLUMNS}))
            except (ValueError, TypeError):
                continue
        return out

    def next_id(self) -> int:
        with self._lock:
            row = self._db.execute("SELECT MAX(id) FROM files").fetchone()
        return (row[0] or 0) + 1

    def save(self, r: Record) -> None:
        data = json.dumps(asdict(r), ensure_ascii=False, allow_nan=False, default=_json_default)
        with self._lock:
            if self._closed:
                return
            self._db.execute("INSERT OR REPLACE INTO files (id, data) VALUES (?, ?)", (r.id, data))
            self._db.commit()

    def delete(self, rid: int) -> None:
        with self._lock:
            if self._closed:
                return
            self._db.execute("DELETE FROM files WHERE id = ?", (rid,))
            self._db.commit()

    def get_meta(self, key: str, default: Any = None) -> Any:
        with self._lock:
            row = self._db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set_meta(self, key: str, value: Any) -> None:
        with self._lock:
            if self._closed:
                return
            self._db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, json.dumps(value)))
            self._db.commit()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._db.close()


def _json_default(o: Any):
    raise TypeError(f"not serialisable: {type(o).__name__}")
