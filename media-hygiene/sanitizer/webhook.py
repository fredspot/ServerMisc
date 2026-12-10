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
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List

from sanitize import fetch_arr_language_map, sanitize_file, trigger_jellyfin_refresh

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("sanitizer-webhook")

_LANG_MAP_LOCK = threading.Lock()
_LANG_MAP: Dict[str, str] = {}
_LANG_MAP_TS = 0.0
_LANG_MAP_TTL = 600.0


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
    return paths


def process_async(source: str, paths: List[str]) -> None:
    if not paths:
        return
    # Brief delay so Radarr/Sonarr/Bazarr finishes atomic rename/write
    time.sleep(2.0)
    lang_map = get_lang_map()
    any_changed = False
    for p in paths:
        if not os.path.isfile(p):
            log.warning("[%s] Path not found inside container: %s", source, p)
            continue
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

    if any_changed:
        trigger_jellyfin_refresh(
            os.environ.get("JELLYFIN_URL", ""),
            os.environ.get("JELLYFIN_API_KEY", ""),
        )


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
        length = int(self.headers.get("Content-Length", "0"))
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
        log.info("[%s] Queuing %d path(s) for sanitization", source, len(paths))
        threading.Thread(target=process_async, args=(source, paths), daemon=True).start()
        self._send(202, {"status": "queued", "count": len(paths)})


def main():
    port = int(os.environ.get("LISTEN_PORT", "9878"))
    server = ThreadingHTTPServer(("0.0.0.0", port), WebhookHandler)
    log.info("media-sanitizer webhook listening on :%d", port)
    server.serve_forever()


if __name__ == "__main__":
    main()
