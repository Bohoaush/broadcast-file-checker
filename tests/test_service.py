"""Watch-folder service: stability, renames, modifications, cancel, pause - and the web API."""
from __future__ import annotations

import json
import os
import shutil
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from broadcastchecker.server.service import Service
from broadcastchecker.server.store import CANCELLED, DONE, MISSING, QUEUED, RUNNING, WAITING
from broadcastchecker.server.web import Handler

from conftest import make_xdcam


def wait_for(cond, timeout=30.0, step=0.05):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        v = cond()
        if v:
            return v
        time.sleep(step)
    raise AssertionError("condition not met in time")


@pytest.fixture
def env(tmp_path):
    watch, cfg, data = tmp_path / "watch", tmp_path / "config", tmp_path / "data"
    watch.mkdir()
    cfg.mkdir()
    (cfg / "config.json").write_text(json.dumps({
        "folders": [{"path": str(watch), "profile": "xdcam-hd422-1080i50"}],
        "scan_interval": 1, "stable_seconds": 0.3,
    }))
    svc = Service(cfg, data)
    svc.start()
    yield svc, watch
    svc.stop()


def rec(svc, name):
    return next((r for r in svc.records.values() if Path(r.path).name == name), None)


def ffmpeg_state(svc, rid) -> str:
    """Process state letter (R/S/T) of the ffmpeg run of a record."""
    run = svc.active[rid]
    procs = list(run.control._procs)
    assert procs
    with open(f"/proc/{procs[0].pid}/stat") as f:
        return f.read().rsplit(")", 1)[1].split()[0]


def test_new_file_is_checked(env, xdcam_file):
    svc, watch = env
    shutil.copy(xdcam_file, watch / "a.mxf")
    svc.scan_now()
    r = wait_for(lambda: (x := rec(svc, "a.mxf")) and x.status == DONE and x)
    assert r.verdict == "fail"  # format is right, loudness of the test noise is not -23 LUFS
    fmt = [i for i in r.result["format_check"]["items"] if i["category"] != "loudness"]
    assert all(i["status"] in ("pass", "info") for i in fmt)
    assert Path(r.report).is_file() and Path(r.report[:-4] + ".json").is_file()
    assert svc.curves(r.id, None)["curve"]["t"]


def test_growing_file_waits(env, xdcam_file, tmp_path):
    svc, watch = env
    svc.update_config(dict(svc.config.to_dict(), stable_seconds=3))
    data = Path(xdcam_file).read_bytes()
    target = watch / "growing.mxf"
    half = len(data) // 2
    with open(target, "wb") as f:  # a copy in progress
        for i in range(0, half, 1 << 20):
            f.write(data[i:min(i + (1 << 20), half)])  # stop at half: the rest is written below
            f.flush()
            svc.scan_now()
            time.sleep(0.15)
            r = rec(svc, "growing.mxf")
            assert r is None or r.status == WAITING
        f.write(data[half:])
    wait_for(lambda: (x := rec(svc, "growing.mxf")) and x.status in (RUNNING, DONE), timeout=20)


def _slow_running(svc, watch, src, name):
    svc.update_config(dict(svc.config.to_dict(), read_limit_mbps=6))  # ~10× slower than real time
    shutil.copy(src, watch / name)
    svc.scan_now()
    return wait_for(lambda: (x := rec(svc, name)) and x.status == RUNNING and x.progress > 0 and x)


def test_rename_while_running_restarts(env, xdcam_file):
    svc, watch = env
    r = _slow_running(svc, watch, xdcam_file, "orig.mxf")
    first_run = svc.active[r.id]
    os.rename(watch / "orig.mxf", watch / "renamed.mxf")
    svc.scan_now()
    wait_for(lambda: r.path.endswith("renamed.mxf") and r.id in svc.active and svc.active[r.id] is not first_run
             and r.status == RUNNING)
    assert first_run.cancel.is_set() and first_run.reason == "renamed"
    assert len(svc.records) == 1  # the same record, not a new file
    assert any("Renamed while checking" in e["text"] for e in svc.events)
    svc.cancel(r.id)


def test_pause_suspends_and_resume_continues(env, xdcam_file):
    svc, watch = env
    r = _slow_running(svc, watch, xdcam_file, "p.mxf")
    svc.pause()
    assert wait_for(lambda: ffmpeg_state(svc, r.id) == "T")
    p1 = r.progress
    time.sleep(1.0)
    assert r.progress == p1 and r.status == RUNNING  # nothing is read while paused
    shutil.copy(xdcam_file, watch / "second.mxf")
    svc.scan_now()
    wait_for(lambda: (x := rec(svc, "second.mxf")) and x.status == QUEUED)
    time.sleep(0.5)
    assert rec(svc, "second.mxf").status == QUEUED  # no new checks start while paused
    svc.resume()
    assert wait_for(lambda: ffmpeg_state(svc, r.id) in ("R", "S"))
    wait_for(lambda: r.progress > p1)
    svc.cancel(r.id)


def test_cancel_and_recheck(env, xdcam_file):
    svc, watch = env
    r = _slow_running(svc, watch, xdcam_file, "c.mxf")
    run = svc.active[r.id]
    assert svc.cancel(r.id)
    wait_for(lambda: r.id not in svc.active)
    assert r.status == CANCELLED and run.cancel.is_set()
    svc.scan_now()
    time.sleep(1.2)
    assert r.status == CANCELLED  # stays cancelled until asked again
    svc.update_config(dict(svc.config.to_dict(), read_limit_mbps=0))
    assert svc.recheck(r.id)
    wait_for(lambda: r.status == DONE)


def test_profile_change_keeps_finished_results(env, xdcam_file):
    svc, watch = env
    shutil.copy(xdcam_file, watch / "p1.mxf")
    svc.scan_now()
    done = wait_for(lambda: (x := rec(svc, "p1.mxf")) and x.status == DONE and x)
    finished_at = done.finished_at
    svc.pause()
    shutil.copy(xdcam_file, watch / "p2.mxf")
    svc.scan_now()
    queued = wait_for(lambda: (x := rec(svc, "p2.mxf")) and x.status == QUEUED and x)
    cfg = svc.config.to_dict()
    cfg["folders"][0]["profile"] = "loudness-only"
    svc.update_config(cfg)
    # the finished file is not checked again and keeps the profile its result belongs to
    assert done.status == DONE and done.profile == "xdcam-hd422-1080i50"
    assert queued.status == QUEUED and queued.profile == "loudness-only"
    svc.resume()
    wait_for(lambda: queued.status == DONE)
    assert queued.result["format_check"]["profile"] == "loudness-only"
    time.sleep(1.2)
    assert done.status == DONE and done.finished_at == finished_at
    # checking it again on request uses the folder's current profile
    assert svc.recheck(done.id)
    wait_for(lambda: done.status == DONE and done.finished_at != finished_at)
    assert done.profile == "loudness-only"


def test_modified_while_running_waits_again(env, xdcam_file):
    svc, watch = env
    r = _slow_running(svc, watch, xdcam_file, "m.mxf")
    with open(watch / "m.mxf", "ab") as f:
        f.write(b"\0" * 1000)
    first_run = svc.active[r.id]
    svc.scan_now()
    wait_for(lambda: any("Changed while checking" in e["text"] for e in svc.events))
    assert first_run.reason == "modified" and r.size == os.path.getsize(watch / "m.mxf")
    # checked again once it has been stable for a while
    wait_for(lambda: r.status == RUNNING and svc.active.get(r.id) not in (None, first_run))
    svc.cancel(r.id)


def test_rename_and_delete_after_done(env, xdcam_file):
    svc, watch = env
    shutil.copy(xdcam_file, watch / "d.mxf")
    svc.scan_now()
    r = wait_for(lambda: (x := rec(svc, "d.mxf")) and x.status == DONE and x)
    old_report = r.report
    (watch / "sub").mkdir()
    os.rename(watch / "d.mxf", watch / "sub" / "moved.mxf")
    svc.scan_now()
    wait_for(lambda: r.path.endswith("moved.mxf"))
    assert r.status == DONE and r.result["file"] == r.path  # result follows the file, no re-check
    assert Path(r.report).is_file() and not Path(old_report).exists()
    os.remove(watch / "sub" / "moved.mxf")
    svc.scan_now()
    wait_for(lambda: r.status == MISSING)
    shutil.copy2(xdcam_file, watch / "sub" / "moved.mxf")  # comes back (e.g. share remounted)
    os.utime(watch / "sub" / "moved.mxf", ns=(r.mtime_ns, r.mtime_ns))
    svc.scan_now()
    wait_for(lambda: r.status == DONE)


def test_unreadable_folder_keeps_records(env, xdcam_file, tmp_path):
    svc, watch = env
    shutil.copy(xdcam_file, watch / "k.mxf")
    svc.scan_now()
    r = wait_for(lambda: (x := rec(svc, "k.mxf")) and x.status == DONE and x)
    moved = tmp_path / "away"
    os.rename(watch, moved)  # the share is gone (unmounted)
    svc.scan_now()
    wait_for(lambda: not svc.folder_status.get(str(watch), {}).get("ok", True))
    assert r.status == DONE  # nothing is marked missing because the folder could not be read
    os.rename(moved, watch)


# ---------------------------------------------------------------------------- web API

@pytest.fixture
def web(env):
    svc, watch = env
    Handler.service = svc
    Handler.auth = None
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}", svc, watch
    httpd.shutdown()
    httpd.server_close()


def call(url, method="GET", body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json",
                                                                         **(headers or {})})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def test_web_api(web, xdcam_file):
    base, svc, watch = web
    code, body = call(base + "/")
    assert code == 200 and b"Broadcast File Checker" in body
    shutil.copy(xdcam_file, watch / "w.mxf")
    call(base + "/api/scan", "POST")
    r = wait_for(lambda: (x := rec(svc, "w.mxf")) and x.status == DONE and x)
    st = json.loads(call(base + "/api/state")[1])
    assert st["files"][0]["name"] == "w.mxf" and "result" not in st["files"][0]
    assert json.loads(call(base + f"/api/state?v={st['version']}")[1]).get("unchanged") is True
    d = json.loads(call(base + f"/api/files/{r.id}")[1])
    assert d["result"]["format_check"]["profile"] == "xdcam-hd422-1080i50"
    code, txt = call(base + f"/api/files/{r.id}/report.txt")
    assert code == 200 and b"Format check (XDCAM HD422 1080i50)" in txt
    assert call(base + "/api/pause", "POST")[0] == 200 and svc.paused
    assert call(base + "/api/resume", "POST")[0] == 200 and not svc.paused
    # cross-site requests and bad settings are refused
    assert call(base + "/api/pause", "POST", headers={"Origin": "http://elsewhere.example"})[0] == 403
    code, body = call(base + "/api/config", "PUT", {"folders": [{"path": str(watch), "profile": "nope"}]})
    assert code == 400 and b"unknown profile" in body
    code, body = call(base + "/api/config", "PUT", {"workers": 99})
    assert code == 400
    assert call(base + "/../../etc/passwd")[0] == 404


# ---------------------------------------------------------------------------- exports

def test_export_failed_files_in_target_format(env, tmp_path):
    svc, watch = env
    out = tmp_path / "exports"
    cfg = svc.config.to_dict()
    cfg["folders"][0].update(export="failed", export_format="xdcam-hd422-1080i50", export_dir=str(out))
    svc.update_config(cfg)
    (watch / "news").mkdir()
    src = watch / "news" / "web.mp4"
    from conftest import ff, NOISE
    ff("-f", "lavfi", "-i", "testsrc2=s=1280x720:r=50:d=2", "-f", "lavfi", "-i", NOISE.format(d=2),
       "-c:v", "mpeg4", "-c:a", "aac", "-ac", "2", "-shortest", str(src))
    svc.scan_now()
    r = wait_for(lambda: (x := rec(svc, "web.mp4")) and x.status == DONE and x, timeout=60)
    assert r.verdict == "fail" and r.export_status == "done", r.export_error
    assert r.output_path == str(out / "news" / "web.mxf")  # sub-folders mirrored, extension of the target
    assert Path(r.output_path).is_file() and r.output_verdict == "pass", r.output_summary
    assert r.result["output_format_check"]["verdict"] == "pass"
    assert any("Exported:" in e["text"] for e in svc.events)


def test_manual_export_and_validation(env, xdcam_file, tmp_path):
    svc, watch = env
    shutil.copy(xdcam_file, watch / "x.mxf")
    svc.scan_now()
    r = wait_for(lambda: (x := rec(svc, "x.mxf")) and x.status == DONE and x)
    assert r.export_status == ""  # export is off by default
    with pytest.raises(ValueError, match="export folder"):
        svc.request_export(r.id)
    cfg = svc.config.to_dict()
    cfg["folders"][0].update(export="always", export_dir=str(watch / "out"))
    with pytest.raises(ValueError, match="inside the watch folder"):
        svc.update_config(cfg)
    cfg["folders"][0].update(export="off", export_dir=str(tmp_path / "manual"))
    svc.update_config(cfg)
    assert svc.request_export(r.id)
    wait_for(lambda: r.status == DONE and r.export_status == "done")
    assert r.output_path == str(tmp_path / "manual" / "x.mxf") and not r.export_requested
    assert r.output_verdict == "pass"  # same format, loudness conformed
