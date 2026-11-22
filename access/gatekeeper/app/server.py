"""Gatekeeper HTTP service.

Listeners (only :8098 is published, on 127.0.0.1):
  :8098  GET  /check          -> 200 allowed / 403 denied   (Caddy forward-auth)
         GET  /join/<token>   -> consume a one-time link
         GET/POST /access*    -> Funnel-hosted login portal
  :9100  GET  /metrics, /healthz                            (Prometheus)
"""
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import portal
from store import Store

STORE = None
COUNTERS = {"allowed": 0, "lan": 0, "denied": 0, "invalid": 0}
COUNTER_LOCK = threading.Lock()
STARTED = time.time()
LAST_CHECK = [0.0]


def client_ip(handler):
    """Visitor IP. Caddy and the Funnel both replace/append X-Forwarded-For,
    so the right-most entry is the real peer."""
    xff = handler.headers.get("X-Forwarded-For")
    if xff:
        return xff.split(",")[-1].strip()
    real = handler.headers.get("X-Real-IP")
    if real:
        return real.strip()
    return handler.client_address[0]


class Quiet(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def reply(self, code, body=b"", ctype="text/plain; charset=utf-8", extra=None):
        if isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; img-src 'self' data:; form-action 'self'")
        for k, v in (extra or {}).items():
            if v is None:
                continue
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def html(self, code, body, extra=None):
        extra = dict(extra or {})
        if code == 303:
            extra.setdefault("Location", "/access")
        self.reply(code, body, "text/html; charset=utf-8", extra)

    def unpack(self, result):
        if len(result) == 3:
            return result
        return result[0], result[1], None


class InternalHandler(Quiet):
    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/check":
            result, _key = STORE.check(client_ip(self))
            with COUNTER_LOCK:
                COUNTERS[result] += 1
            LAST_CHECK[0] = time.time()
            if result in ("allowed", "lan"):
                return self.reply(200, "ok")
            return self.reply(403, "denied")
        if path == "/healthz":
            return self.reply(200, "ok")
        if path.startswith("/join/"):
            token = path[len("/join/") :]
            code, body = portal.handle_join(STORE, token, client_ip(self))
            return self.html(code, body)
        if path.startswith("/access") or path in ("/", "/howto", "/faq", "/totp"):
            code, body = portal.handle_access_get(self, STORE, path)
            return self.html(code, body)
        return self.reply(404, "not found")

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        ip = client_ip(self)
        if path in ("/access/totp", "/totp"):
            result = portal.handle_totp_post(self, STORE, ip)
            code, body, extra = self.unpack(result)
            return self.html(code, body, extra)
        if path.startswith("/access") or path == "/":
            result = portal.handle_access_post(self, STORE, path, ip)
            code, body, extra = self.unpack(result)
            return self.html(code, body, extra)
        return self.reply(404, "not found")

    do_HEAD = do_GET


def render_metrics():
    st = STORE.stats()
    lines = []

    def m(name, typ, help_, samples):
        lines.append("# HELP %s %s" % (name, help_))
        lines.append("# TYPE %s %s" % (name, typ))
        lines.extend(samples)

    with COUNTER_LOCK:
        c = dict(COUNTERS)
    m(
        "gatekeeper_checks_total", "counter", "Access checks by result.",
        ['gatekeeper_checks_total{result="%s"} %d' % (k, v) for k, v in sorted(c.items())],
    )
    m(
        "gatekeeper_allowed_entries", "gauge", "Allowlist entries by source.",
        ['gatekeeper_allowed_entries{source="%s"} %d' % (k, v) for k, v in sorted(st["by_source"].items())]
        or ['gatekeeper_allowed_entries{source="none"} 0'],
    )
    total = sum(st["by_source"].values())
    m("gatekeeper_allowed_entries_total", "gauge", "Total allowlist entries.", ["gatekeeper_allowed_entries_total %d" % total])
    m("gatekeeper_entries_expiring_7d", "gauge", "Entries expiring within 7 days.", ["gatekeeper_entries_expiring_7d %d" % st["expiring_7d"]])
    m("gatekeeper_last_check_timestamp_seconds", "gauge", "Unix time of the last access check.", ["gatekeeper_last_check_timestamp_seconds %d" % LAST_CHECK[0]])
    m("gatekeeper_start_timestamp_seconds", "gauge", "Process start time.", ["gatekeeper_start_timestamp_seconds %d" % STARTED])
    m("gatekeeper_up", "gauge", "Gatekeeper is running.", ["gatekeeper_up 1"])
    with portal.LOCK:
        pc = dict(portal.COUNTERS)
    m(
        "gatekeeper_portal_events_total", "counter", "Portal and join events.",
        ['gatekeeper_portal_events_total{event="%s"} %d' % (k, v) for k, v in sorted(pc.items())],
    )
    return "\n".join(lines) + "\n"


class MetricsHandler(Quiet):
    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/metrics":
            return self.reply(200, render_metrics(), "text/plain; version=0.0.4; charset=utf-8")
        if path == "/healthz":
            return self.reply(200, "ok")
        return self.reply(404, "not found")


def serve(handler, port):
    srv = ThreadingHTTPServer(("0.0.0.0", port), handler)
    srv.daemon_threads = True
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv


def housekeeping():
    while True:
        time.sleep(600)
        try:
            n = STORE.purge_expired()
            if n:
                print("purged %d expired entries" % n, flush=True)
        except Exception as e:
            print("housekeeping error: %s" % e, file=sys.stderr, flush=True)


def main():
    global STORE
    STORE = Store(os.environ.get("DB_PATH", "/data/access.db"), ttl_days=int(os.environ.get("TTL_DAYS", "30")))
    serve(InternalHandler, int(os.environ.get("INTERNAL_PORT", "8098")))
    serve(MetricsHandler, int(os.environ.get("METRICS_PORT", "9100")))
    print("gatekeeper up: %s" % STORE.stats(), flush=True)
    housekeeping()


if __name__ == "__main__":
    main()
