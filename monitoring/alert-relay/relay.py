#!/usr/bin/env python3
"""alert-relay: Alertmanager & gatekeeper webhook -> ntfy.sh (with optional Signal).

* Posts alerts and notifications directly to the configured ntfy.sh topic.
* Signal is optional and disabled unless SIGNAL_API is explicitly set.
* POST /test?channel=ntfy|signal|both sends a test message.
* GET /metrics exposes delivery metrics for Prometheus.
"""
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SIGNAL_API = os.environ.get("SIGNAL_API", "").strip().rstrip("/")
SIGNAL_NUMBER = os.environ.get("SIGNAL_NUMBER", "").strip()
SIGNAL_RECIPIENT = os.environ.get("SIGNAL_RECIPIENT", "").strip()
NTFY_SERVER = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
GRAFANA_URL = os.environ.get("GRAFANA_URL", "").rstrip("/")
NTFY_ALWAYS_FOR = set(x for x in os.environ.get("NTFY_ALWAYS_FOR", "critical").split(",") if x)
PORT = int(os.environ.get("PORT", "8080"))

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("alert-relay")

lock = threading.Lock()
state = {
    "signal_ready": 0,       # linked account present and API reachable
    "signal_api_up": 0,
    "signal_account": SIGNAL_NUMBER,
    "last_signal_ok": 0.0,
    "last_ntfy_ok": 0.0,
}
sent = {}  # (channel, result) -> count


def count(channel, result):
    with lock:
        sent[(channel, result)] = sent.get((channel, result), 0) + 1


def http(method, url, data=None, headers=None, timeout=15):
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read()


# ------------------------------------------------------------------ Signal
def signal_refresh():
    """Update link state; auto-detect the account when SIGNAL_NUMBER is not set."""
    try:
        _, body = http("GET", SIGNAL_API + "/v1/accounts", timeout=8)
        accounts = json.loads(body or b"[]")
        state["signal_api_up"] = 1
    except Exception as e:
        state["signal_api_up"] = 0
        state["signal_ready"] = 0
        log.warning("signal api unreachable: %s", e)
        return
    acct = SIGNAL_NUMBER
    if acct and acct not in accounts:
        # configured number is not linked here
        state["signal_ready"] = 0
        return
    if not acct and accounts:
        acct = accounts[0]
    state["signal_account"] = acct
    state["signal_ready"] = 1 if acct else 0


def send_signal(text):
    if not state["signal_ready"]:
        signal_refresh()
    if not state["signal_ready"]:
        raise RuntimeError("Signal is not linked / not ready")
    acct = state["signal_account"]
    rcpt = SIGNAL_RECIPIENT or acct
    payload = json.dumps({"message": text, "number": acct, "recipients": [rcpt]}).encode()
    last = None
    for attempt in range(2):
        try:
            http("POST", SIGNAL_API + "/v2/send", payload, {"Content-Type": "application/json"}, timeout=30)
            state["last_signal_ok"] = time.time()
            return
        except urllib.error.HTTPError as e:
            last = RuntimeError("signal HTTP %s %s" % (e.code, e.read()[:200]))
        except Exception as e:
            last = e
        time.sleep(2)
    raise last


# ------------------------------------------------------------------ ntfy
def send_ntfy(text, title, priority, tags):
    if not NTFY_TOPIC:
        raise RuntimeError("NTFY_TOPIC not set")
    headers = {"Title": title.encode("ascii", "replace").decode(), "Priority": str(priority), "Tags": tags}
    if GRAFANA_URL:
        headers["Click"] = GRAFANA_URL
    http("POST", "%s/%s" % (NTFY_SERVER, urllib.parse.quote(NTFY_TOPIC)), text.encode("utf-8"), headers, timeout=20)
    state["last_ntfy_ok"] = time.time()


# ------------------------------------------------------------------ dispatch
def deliver(text, title, severity, resolved_only=False):
    """Returns list of channels that accepted the message."""
    prio = {"critical": 5, "warning": 4}.get(severity, 3)
    tags = "white_check_mark" if resolved_only else ("rotating_light" if severity == "critical" else "warning")
    ok = []
    if not SIGNAL_API:
        try:
            send_ntfy(text, title, prio, tags)
            ok.append("ntfy")
            count("ntfy", "ok")
        except Exception as e:
            count("ntfy", "error")
            log.error("ntfy send failed: %s", e)
        return ok
    signal_err = None
    try:
        send_signal(text)
        ok.append("signal")
        count("signal", "ok")
    except Exception as e:
        signal_err = e
        count("signal", "error")
        log.warning("signal send failed: %s", e)
    if signal_err is not None or (severity in NTFY_ALWAYS_FOR and not resolved_only):
        body = text if signal_err is None else text + "\n\n(sent via ntfy because Signal failed: %s)" % signal_err
        try:
            send_ntfy(body, title, prio, tags)
            ok.append("ntfy")
            count("ntfy", "ok")
        except Exception as e:
            count("ntfy", "error")
            log.error("ntfy send failed: %s", e)
    return ok


def fmt_alert(a):
    lb, an = a.get("labels", {}), a.get("annotations", {})
    status = a.get("status", "firing")
    name = lb.get("alertname", "?")
    sev = lb.get("severity", "warning")
    if status == "resolved":
        head = "RESOLVED  %s" % name
    else:
        head = "%s  %s" % ("CRITICAL" if sev == "critical" else "WARNING", name)
    lines = [head]
    if an.get("summary"):
        lines.append(an["summary"])
    if an.get("description"):
        lines.append(an["description"])
    return "\n".join(lines)


def handle_alertmanager(payload):
    alerts = payload.get("alerts", [])
    firing = [a for a in alerts if a.get("status") == "firing"]
    resolved = [a for a in alerts if a.get("status") == "resolved"]
    results = []
    for group, resolved_only in ((firing, False), (resolved, True)):
        if not group:
            continue
        sev = "critical" if any(a.get("labels", {}).get("severity") == "critical" for a in group) else "warning"
        text = "\n\n".join(fmt_alert(a) for a in group)
        if GRAFANA_URL and not resolved_only:
            text += "\n\n" + GRAFANA_URL
        title = "%s: %s" % ("Resolved" if resolved_only else sev.upper(),
                            ", ".join(sorted({a.get("labels", {}).get("alertname", "?") for a in group}))[:80])
        results.append(deliver(text, title, "info" if resolved_only else sev, resolved_only))
    return results


# ------------------------------------------------------------------ http server
def metrics_text():
    with lock:
        s = dict(state)
        c = dict(sent)
    out = []

    def g(name, help_, val):
        out.extend(["# HELP %s %s" % (name, help_), "# TYPE %s gauge" % name, "%s %s" % (name, val)])

    g("alert_relay_ntfy_configured", "1 if NTFY_TOPIC is configured", 1 if NTFY_TOPIC else 0)
    g("alert_relay_last_ntfy_ok_timestamp_seconds", "Last successful ntfy send", s["last_ntfy_ok"])
    if SIGNAL_API:
        g("alert_relay_signal_api_up", "1 if signal-cli-rest-api answers", s["signal_api_up"])
        g("alert_relay_signal_ready", "1 if Signal has a linked account and the API is reachable", s["signal_ready"])
        g("alert_relay_last_signal_ok_timestamp_seconds", "Last successful Signal send", s["last_signal_ok"])
    out.extend(["# HELP alert_relay_messages_total Messages sent by channel and result",
                "# TYPE alert_relay_messages_total counter"])
    channels = ("signal", "ntfy") if SIGNAL_API else ("ntfy",)
    for ch in channels:
        for res in ("ok", "error"):
            out.append('alert_relay_messages_total{channel="%s",result="%s"} %d' % (ch, res, c.get((ch, res), 0)))
    return "\n".join(out) + "\n"


class Handler(BaseHTTPRequestHandler):
    def _reply(self, code, body, ctype="application/json"):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/metrics":
            self._reply(200, metrics_text(), "text/plain; version=0.0.4")
        elif self.path == "/healthz":
            self._reply(200, '{"ok":true}')
        else:
            self._reply(404, '{"error":"not found"}')

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        u = urllib.parse.urlparse(self.path)
        try:
            if u.path == "/alert":
                res = handle_alertmanager(json.loads(raw or b"{}"))
                self._reply(200, json.dumps({"delivered": res}))
            elif u.path == "/notify":
                p = json.loads(raw or b"{}")
                text = (p.get("text") or "").strip()
                if not text:
                    self._reply(400, '{"error":"text required"}')
                    return
                title = (p.get("title") or "Access")[:80]
                sev = p.get("severity") or "info"
                if sev not in ("critical", "warning", "info"):
                    sev = "info"
                delivered = deliver(text, title, sev, resolved_only=False)
                self._reply(200, json.dumps({"delivered": delivered}))
            elif u.path == "/test":
                default_ch = "both" if SIGNAL_API else "ntfy"
                ch = urllib.parse.parse_qs(u.query).get("channel", [default_ch])[0]
                text = "Test message from the media server monitoring (%s)." % time.strftime("%Y-%m-%d %H:%M:%S")
                res = {}
                if ch in ("signal", "both"):
                    if not SIGNAL_API:
                        res["signal"] = "disabled"
                    else:
                        try:
                            send_signal(text)
                            count("signal", "ok")
                            res["signal"] = "ok"
                        except Exception as e:
                            count("signal", "error")
                            res["signal"] = "error: %s" % e
                if ch in ("ntfy", "both"):
                    try:
                        send_ntfy(text, "Monitoring test", 3, "test_tube")
                        count("ntfy", "ok")
                        res["ntfy"] = "ok"
                    except Exception as e:
                        count("ntfy", "error")
                        res["ntfy"] = "error: %s" % e
                self._reply(200, json.dumps(res))
            else:
                self._reply(404, '{"error":"not found"}')
        except Exception as e:
            log.exception("request failed")
            self._reply(500, json.dumps({"error": str(e)}))

    def log_message(self, fmt, *args):
        log.info("%s %s", self.address_string(), fmt % args)


def refresher():
    while True:
        try:
            signal_refresh()
        except Exception:
            log.exception("refresh failed")
        time.sleep(60)


if __name__ == "__main__":
    if SIGNAL_API:
        threading.Thread(target=refresher, daemon=True).start()
    log.info("alert-relay listening on :%d (signal=%s, ntfy topic set=%s)", PORT, SIGNAL_API or "disabled", bool(NTFY_TOPIC))
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
