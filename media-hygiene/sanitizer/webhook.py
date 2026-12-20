#!/usr/bin/env python3
"""Lightweight webhook receiver for Radarr, Sonarr, and Bazarr.

Listens on LISTEN_PORT (default 9878):
  GET  /healthz
  POST /webhook/radarr
  POST /webhook/sonarr
  POST /webhook/bazarr
"""

import json
import logging
import os
import queue
import signal
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Tuple

from sanitize import fetch_arr_language_map, normalize_media_path, sanitize_file, trigger_jellyfin_refresh

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("sanitizer-webhook")

MAX_BODY_BYTES = 1024 * 1024  # 1 MiB
ALLOWED_PREFIXES = ("/movies/", "/tv/")

_LANG_MAP_LOCK = threading.Lock()
_LANG_MAP: Dict[str, str] = {}
_LANG_MAP_TS = 0.0
_LANG_MAP_TTL = 600.0

_WORK_QUEUE: "queue.Queue[Tuple[str, List[str]]]" = queue.Queue(maxsize=256)
_STOP_EVENT = threading.Event()


def get_lang_map() -> Dict[str, str]:
    global _LANG_MAP, _LANG_MAP_TS
    now = time.time()
    with _LANG_MAP_LOCK:
        if not _LANG_MAP or (now - _LANG_MAP_TS) > _LANG_MAP_TTL:
            _LANG_MAP = fetch_arr_language_map(
                os.environ.get("RADARR_URL", ""),
                os.environ.get("RADARR_API_KEY", ""),
                os.environ.get("SONARR_URL", ""),
                os.environ.get("SONARR_API_KEY", ""),
            )
            _LANG_MAP_TS = now
        return dict(_LANG_MAP)


def extract_paths(source: str, payload: Dict[str, Any]) -> List[str]:
    paths: List[str] = []
    if source == "radarr":
        mf = payload.get("movieFile") or {}
        if mf.get("path"):
            paths.append(mf["path"])
        elif (payload.get("movie") or {}).get("folderPath") and mf.get("relativePath"):
            paths.append(os.path.join(payload["movie"]["folderPath"], mf["relativePath"]))
    elif source == "sonarr":
        ef = payload.get("episodeFile") or {}
        if ef.get("path"):
            paths.append(ef["path"])
        for ef_item in payload.get("episodeFiles") or []:
            if ef_item.get("path"):
                paths.append(ef_item["path"])
    elif source == "bazarr":
        for k in ("path", "video_path", "media_path"):
            if payload.get(k):
                paths.append(payload[k])
    return [normalize_media_path(p) for p in paths]


def is_allowed_path(path: str) -> bool:
    if not isinstance(path, str) or not path:
        return False
    real = os.path.realpath(path)
    return any(real.startswith(prefix) for prefix in ALLOWED_PREFIXES)


def process_paths(source: str, paths: List[str]) -> None:
    if not paths:
        return
    # Brief delay so Radarr/Sonarr/Bazarr finishes atomic rename/write
    time.sleep(2.0)
    try:
        lang_map = get_lang_map()
    except Exception:
        log.exception("[%s] Failed to fetch *Arr language map; continuing with empty map", source)
        lang_map = {}

    any_changed = False
    for p in paths:
        if not is_allowed_path(p):
            log.warning("[%s] Ignoring path outside allowed media roots: %s", source, p)
            continue
        if not os.path.isfile(p):
            log.warning("[%s] Path not found inside container: %s", source, p)
            continue
        try:
            res = sanitize_file(p, lang_map, apply=True)
            log.info(
                "[%s] Sanitized %s -> status=%s container_changes=%d srt_changes=%d",
                source,
                p,
                res["status"],
                len(res["container_changes"]),
                len(res["srt_changes"]),
            )
            if res["container_changes"] or res["srt_changes"]:
                any_changed = True
        except Exception:
            log.exception("[%s] Error sanitizing %s", source, p)

    if any_changed:
        try:
            trigger_jellyfin_refresh(
                os.environ.get("JELLYFIN_URL", ""),
                os.environ.get("JELLYFIN_API_KEY", ""),
            )
        except Exception:
            log.exception("[%s] Failed to trigger Jellyfin refresh", source)


def _worker_loop() -> None:
    while not _STOP_EVENT.is_set():
        try:
            source, paths = _WORK_QUEUE.get(timeout=1.0)
        except queue.Empty:
            continue
        try:
            process_paths(source, paths)
        except Exception:
            log.exception("[%s] Unhandled error in sanitizer worker", source)
        finally:
            _WORK_QUEUE.task_done()


class WebhookHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        log.info("HTTP %s", fmt % args)

    def _send(self, code: int, body: Dict[str, Any]):
        data = json.dumps(body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/healthz":
            self._send(200, {"status": "ok"})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send(400, {"error": "invalid content-length"})
            return
        if length < 0 or length > MAX_BODY_BYTES:
            self._send(413, {"error": "payload too large"})
            return
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception:
            self._send(400, {"error": "invalid json"})
            return

        if self.path == "/webhook/radarr":
            source = "radarr"
        elif self.path == "/webhook/sonarr":
            source = "sonarr"
        elif self.path == "/webhook/bazarr":
            source = "bazarr"
        else:
            self._send(404, {"error": "unknown webhook"})
            return

        if payload.get("eventType") == "Test":
            log.info("[%s] Received Test webhook", source)
            self._send(200, {"status": "test_ok"})
            return

        paths = extract_paths(source, payload)
        if not paths:
            self._send(200, {"status": "ignored", "count": 0})
            return
        try:
            _WORK_QUEUE.put_nowait((source, paths))
        except queue.Full:
            log.warning("[%s] Sanitizer queue full; dropping %d path(s)", source, len(paths))
            self._send(503, {"error": "queue full"})
            return
        log.info("[%s] Queuing %d path(s) for sanitization (qsize=%d)", source, len(paths), _WORK_QUEUE.qsize())
        self._send(202, {"status": "queued", "count": len(paths)})


def main():
    port = int(os.environ.get("LISTEN_PORT", "9878"))
    worker = threading.Thread(target=_worker_loop, daemon=True)
    worker.start()

    server = ThreadingHTTPServer(("0.0.0.0", port), WebhookHandler)

    def _handle_signal(signum, _frame):
        log.info("Received signal %d; shutting down gracefully...", signum)
        _STOP_EVENT.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    log.info("media-sanitizer webhook listening on :%d", port)
    server.serve_forever()
    server.server_close()


if __name__ == "__main__":
    main()
