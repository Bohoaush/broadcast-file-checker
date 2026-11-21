"""Web interface and JSON API of the watch-folder service (standard library HTTP server)."""
from __future__ import annotations

import base64
import hmac
import json
import logging
import mimetypes
import os
import re
import signal
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, quote, urlparse

from .. import __version__
from .service import Service

log = logging.getLogger("broadcastchecker.web")
STATIC = Path(__file__).resolve().parent / "static"
MAX_BODY = 2 * 1024 * 1024


class Handler(BaseHTTPRequestHandler):
    server_version = f"BroadcastFileChecker/{__version__}"
    service: Service  # set on the class by serve()
    auth: Optional[tuple[str, str]] = None

    # ---- plumbing ------------------------------------------------------------------------------

    def log_message(self, fmt: str, *args) -> None:  # quieter than the default stderr logging
        log.debug("%s - %s", self.address_string(), fmt % args)

    def _authorised(self) -> bool:
        if not self.auth:
            return True
        h = self.headers.get("Authorization", "")
        if h.startswith("Basic "):
            try:
                user, _, pw = base64.b64decode(h[6:]).decode("utf-8").partition(":")
            except (ValueError, UnicodeDecodeError):
                user, pw = "", ""
            if hmac.compare_digest(user, self.auth[0]) and hmac.compare_digest(pw, self.auth[1]):
                return True
        self.send_response(HTTPStatus.UNAUTHORIZED)
        self.send_header("WWW-Authenticate", 'Basic realm="Broadcast File Checker", charset="UTF-8"')
        self.send_header("Content-Length", "0")
        self.end_headers()
        return False

    def _send(self, status: int, body: bytes, ctype: str, extra: Optional[dict] = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, data: Any, status: int = 200) -> None:
        self._send(status, json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _error(self, status: int, message: str) -> None:
        self._json({"error": message}, status)

    def _body(self) -> Any:
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            raise ValueError("request too large")
        raw = self.rfile.read(n) if n else b""
        if not raw:
            return None
        if "json" in (self.headers.get("Content-Type") or ""):
            return json.loads(raw.decode("utf-8"))
        return raw.decode("utf-8")

    def _same_origin(self) -> bool:
        """Reject cross-site form posts (CSRF): a browser sends Origin on cross-site requests."""
        origin = self.headers.get("Origin")
        if not origin:
            return True
        host = self.headers.get("Host", "")
        return urlparse(origin).netloc == host

    # ---- routing -------------------------------------------------------------------------------

    def do_HEAD(self) -> None:
        self.do_GET()

    def do_GET(self) -> None:
        if not self._authorised():
            return
        url = urlparse(self.path)
        path, q = url.path, parse_qs(url.query)
        svc = self.service
        try:
            if path == "/api/state":
                st = svc.state()
                if q.get("v", [""])[0] == str(st["version"]):
                    return self._json({"version": st["version"], "unchanged": True})
                return self._json(st)
            if path == "/api/config":
                return self._json(svc.config.to_dict())
            if path == "/api/profiles":
                return self._json({
                    "profiles": [dict(p.to_dict(), builtin=p.builtin) for p in svc.profiles.all()],
                    "user_json": svc.profiles.user_json(), "error": svc.profiles.error,
                })
            m = re.fullmatch(r"/api/files/(\d+)(?:/(curves|report\.txt|report\.json))?", path)
            if m:
                rid, what = int(m.group(1)), m.group(2)
                if what is None:
                    d = svc.detail(rid)
                    return self._json(d) if d else self._error(404, "no such file")
                if what == "curves":
                    key = q.get("programme", [None])[0]
                    pts = int(q.get("points", ["2400"])[0])
                    d = svc.curves(rid, int(key) if key not in (None, "") else None, max(200, min(pts, 20000)))
                    return self._json(d) if d is not None else self._error(404, "no loudness data")
                r = svc.records.get(rid)
                name = Path(r.path).name if r else "report"
                if what == "report.txt":
                    text = svc.report_text(rid)
                    if text is None:
                        return self._error(404, "no report")
                    return self._send(200, text.encode("utf-8"), "text/plain; charset=utf-8",
                                      _attachment(f"{name}.qc.txt", q))
                data = svc.report_json(rid)
                if data is None:
                    return self._error(404, "no report")
                return self._send(200, json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8"),
                                  "application/json; charset=utf-8", _attachment(f"{name}.qc.json", q))
            if path == "/healthz":
                return self._send(200, b"ok", "text/plain")
            return self._static(path)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:  # noqa: BLE001
            log.exception("GET %s failed", path)
            self._error(500, str(e))

    def do_POST(self) -> None:
        self._mutate()

    def do_PUT(self) -> None:
        self._mutate()

    def _mutate(self) -> None:
        if not self._authorised():
            return
        if not self._same_origin():
            return self._error(403, "cross-origin request refused")
        path = urlparse(self.path).path
        svc = self.service
        try:
            body = self._body()
            if path == "/api/pause":
                svc.pause()
                return self._json({"ok": True, "paused": True})
            if path == "/api/resume":
                svc.resume()
                return self._json({"ok": True, "paused": False})
            if path == "/api/scan":
                svc.scan_now()
                return self._json({"ok": True})
            if path == "/api/config" and self.command == "PUT":
                c = svc.update_config(body)
                return self._json({"ok": True, "config": c.to_dict()})
            if path == "/api/profiles" and self.command == "PUT":
                text = body if isinstance(body, str) else json.dumps(body)
                svc.update_profiles(text)
                return self._json({"ok": True})
            m = re.fullmatch(r"/api/files/(\d+)/(cancel|recheck|forget|export)", path)
            if m:
                rid, action = int(m.group(1)), m.group(2)
                ok = {"cancel": svc.cancel, "recheck": svc.recheck, "forget": svc.forget,
                      "export": svc.request_export}[action](rid)
                return self._json({"ok": ok}, 200 if ok else 409)
            m = re.fullmatch(r"/api/files/(cancel|recheck)", path)  # several at once: {"ids": [..]}
            if m and isinstance(body, dict) and isinstance(body.get("ids"), list):
                fn = svc.cancel if m.group(1) == "cancel" else svc.recheck
                done = [i for i in body["ids"] if isinstance(i, int) and fn(i)]
                return self._json({"ok": True, "done": done})
            return self._error(404, "not found")
        except ValueError as e:
            return self._error(400, str(e))
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:  # noqa: BLE001
            log.exception("%s %s failed", self.command, path)
            self._error(500, str(e))

    def _static(self, path: str) -> None:
        if path in ("", "/"):
            path = "/index.html"
        target = (STATIC / path.lstrip("/")).resolve()
        if not str(target).startswith(str(STATIC)) or not target.is_file():
            return self._error(404, "not found")
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "image/svg+xml"):
            ctype += "; charset=utf-8"
        self._send(200, target.read_bytes(), ctype)


def _attachment(name: str, q: dict) -> dict:
    if q.get("inline"):
        return {}
    return {"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"}


def serve(config_dir: str, data_dir: str, host: str = "0.0.0.0", port: int = 8080) -> int:
    logging.basicConfig(level=os.environ.get("BFC_LOG_LEVEL", "INFO").upper(),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    nice = int(os.environ.get("BFC_NICE", "10") or 0)
    if nice and hasattr(os, "nice"):
        try:
            os.nice(nice)  # ffmpeg inherits it: checks yield the CPU to everything else
        except OSError:
            pass
    svc = Service(config_dir, data_dir)
    Handler.service = svc
    user, pw = os.environ.get("BFC_WEB_USER", ""), os.environ.get("BFC_WEB_PASSWORD", "")
    Handler.auth = (user or "admin", pw) if pw else None
    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.daemon_threads = True
    svc.start()
    log.info("Broadcast File Checker %s - web interface on http://%s:%d/ (config %s, data %s)",
             __version__, host, port, config_dir, data_dir)

    def shutdown(*_):
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, shutdown)
        except (ValueError, OSError):
            pass
    try:
        httpd.serve_forever(poll_interval=0.5)
    finally:
        log.info("shutting down")
        svc.stop()
        httpd.server_close()
    return 0
