#!/usr/bin/env python3
"""media-exporter: measures what Jellyfin viewers actually experience.

Loops (all independent threads, each failure is isolated and counted):
  sessions   15s  active streams, stall detection, remote bitrate demand
  jellyfin   15s  local /health latency
  network    15s  uplink / downlink Mbps from /proc/net/dev
  ping       30s  loss + RTT to the router and 1.1.1.1
  tailscale  30s  backend state, health warnings, home relay changes
  containers 30s  running / unhealthy / restart count for every container
  qbittorrent 30s  torrent states, idle downloads, stuck metadata
  logs       10s  counters derived from the Jellyfin log (cut-off progress
                  posts, websocket errors, abnormal ffmpeg exits)
  funnel     60s  small static asset via the PUBLIC Funnel URL, IPv4 + IPv6
  throughput 10m  several MB of the test movie via the PUBLIC Funnel URL
  playback    5m  forced GPU HLS transcode + direct read from the media disk
  upload      1h  upload capacity test (skipped while anyone streams remotely)

Metrics are exposed on :LISTEN_PORT/metrics. Standard library + prometheus_client.
"""
import http.client
import http.cookiejar
import ipaddress
import json
import logging
import os
import random
import re
import socket
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque

from prometheus_client import REGISTRY, start_http_server
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily

# --------------------------------------------------------------------------- config
JELLYFIN_URL = os.environ.get("JELLYFIN_URL", "http://127.0.0.1:8096")
API_KEY = os.environ.get("JELLYFIN_API_KEY", "")
FUNNEL_HOST = os.environ.get("FUNNEL_HOST", "fleur.skink-sirius.ts.net")
FUNNEL_PROBE_PATH = os.environ.get("FUNNEL_PROBE_PATH", "/web/node_modules.@mui.material.bundle.js")
LISTEN_PORT = int(os.environ.get("LISTEN_PORT", "9877"))
LOG_DIR = os.environ.get("LOG_DIR", "/jellyfin-logs")
DOCKER_SOCK = os.environ.get("DOCKER_SOCK", "/var/run/docker.sock")
TAILSCALE_CONTAINER = os.environ.get("TAILSCALE_CONTAINER", "tailscale")
PROBE_ITEM_ID = os.environ.get("PROBE_ITEM_ID", "")
STALL_EVENT_SECONDS = float(os.environ.get("STALL_EVENT_SECONDS", "30"))
THROUGHPUT_PROBE_MB = int(os.environ.get("THROUGHPUT_PROBE_MB", "6"))
UPLOAD_TEST_MB = int(os.environ.get("UPLOAD_TEST_MB", "20"))
UPLOAD_SKIP_ABOVE_MBPS = float(os.environ.get("UPLOAD_SKIP_ABOVE_MBPS", "10"))
QBIT_URL = os.environ.get("QBIT_URL", "http://127.0.0.1:8080").rstrip("/")
QBIT_USER = os.environ.get("QBIT_USER", "")
QBIT_PASSWORD = os.environ.get("QBIT_PASSWORD", "")
QBIT_STUCK_META_SECONDS = int(os.environ.get("QBIT_STUCK_META_SECONDS", "600"))

JF = urllib.parse.urlparse(JELLYFIN_URL)
JF_HOST, JF_PORT = JF.hostname, JF.port or 80

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("media-exporter")


# --------------------------------------------------------------------------- metric store
class Store:
    """Thread-safe store of metric families; scrapes read a consistent copy."""

    def __init__(self):
        self.lock = threading.Lock()
        self.fam = {}

    def _get(self, name, kind, help_, labels):
        f = self.fam.get(name)
        if f is None:
            f = {"kind": kind, "help": help_, "labels": tuple(labels), "values": {}}
            self.fam[name] = f
        return f

    def put(self, name, help_, value, labels=None, kind="gauge"):
        labels = labels or {}
        with self.lock:
            f = self._get(name, kind, help_, labels.keys())
            f["values"][tuple(labels.get(k, "") for k in f["labels"])] = float(value)

    def replace(self, name, help_, labelnames, samples):
        """Replace the whole family. samples: list of (labels dict, value)."""
        with self.lock:
            f = self._get(name, "gauge", help_, labelnames)
            f["values"] = {tuple(lb.get(k, "") for k in f["labels"]): float(v) for lb, v in samples}

    def inc(self, name, help_, labels=None, n=1.0):
        labels = labels or {}
        with self.lock:
            f = self._get(name, "counter", help_, labels.keys())
            key = tuple(labels.get(k, "") for k in f["labels"])
            f["values"][key] = f["values"].get(key, 0.0) + n

    def ensure_counter(self, name, help_, labels):
        """Make a counter series exist at 0 so increase() works from the first event."""
        with self.lock:
            f = self._get(name, "counter", help_, labels.keys())
            f["values"].setdefault(tuple(labels.get(k, "") for k in f["labels"]), 0.0)

    def get(self, name, labels=None):
        labels = labels or {}
        with self.lock:
            f = self.fam.get(name)
            if not f:
                return None
            return f["values"].get(tuple(labels.get(k, "") for k in f["labels"]))

    def snapshot(self):
        with self.lock:
            return {n: dict(f, values=dict(f["values"])) for n, f in self.fam.items()}


S = Store()


# --------------------------------------------------------------------------- incident journal
# Human-readable timeline of everything notable (who started/stopped, who lost
# contact, relay flips, probe failures, restarts, Jellyfin's own stop and
# websocket lines with client IPs). Persisted in a volume so "what happened at
# 10:05?" can be answered days later:  GET /events?at=10:05&window=15
EVENTS_FILE = os.environ.get("EVENTS_FILE", "/data/events.jsonl")
EVENTS = deque(maxlen=20000)
_ev_lock = threading.Lock()


def event(kind, ts=None, **fields):
    from datetime import datetime

    ts = ts or time.time()
    rec = {"ts": round(ts, 3), "time": datetime.fromtimestamp(ts).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z"),
           "kind": kind}
    rec.update({k: v for k, v in fields.items() if v is not None and v != ""})
    with _ev_lock:
        EVENTS.append(rec)
        try:
            os.makedirs(os.path.dirname(EVENTS_FILE), exist_ok=True)
            if os.path.exists(EVENTS_FILE) and os.path.getsize(EVENTS_FILE) > 30 * 1024 * 1024:
                os.replace(EVENTS_FILE, EVENTS_FILE + ".1")
            with open(EVENTS_FILE, "a") as f:
                f.write(json.dumps(rec) + "\n")
        except OSError as e:
            logging.getLogger("media-exporter").warning("journal write failed: %s", e)
    S.inc("media_journal_events_total", "Events written to the incident journal", {"kind": kind})
    logging.getLogger("media-exporter").info("EVENT %s", json.dumps(rec))


def load_events():
    for path in (EVENTS_FILE + ".1", EVENTS_FILE):
        try:
            with open(path) as f:
                for line in f:
                    try:
                        EVENTS.append(json.loads(line))
                    except ValueError:
                        pass
        except OSError:
            pass


def render_events(query):
    from datetime import datetime

    q = urllib.parse.parse_qs(query)
    one = lambda k, d=None: (q.get(k) or [d])[0]
    now = time.time()
    since = until = None
    if one("at"):
        day = one("date") or datetime.now().strftime("%Y-%m-%d")
        center = datetime.strptime("%s %s" % (day, one("at")), "%Y-%m-%d %H:%M").timestamp()
        win = float(one("window", "15")) * 60
        since, until = center - win, center + win
    else:
        since = float(one("since")) if one("since") else now - float(one("minutes", "120")) * 60
        until = float(one("until")) if one("until") else now
    kinds = set((one("kind") or "").split(",")) - {""}
    with _ev_lock:
        recs = [r for r in EVENTS if since <= r["ts"] <= until and (not kinds or r["kind"] in kinds)]
    recs.sort(key=lambda r: r["ts"])
    if one("format") == "json":
        return json.dumps(recs, indent=1), "application/json"
    lines = []
    for r in recs:
        rest = " ".join("%s=%s" % (k, v) for k, v in r.items() if k not in ("ts", "time", "kind"))
        lines.append("%s  %-20s %s" % (r["time"][5:], r["kind"], rest))
    return "\n".join(lines) + ("\n" if lines else "(no events in that window)\n"), "text/plain; charset=utf-8"


class StoreCollector:
    def collect(self):
        for name, f in S.snapshot().items():
            if f["kind"] == "counter":
                m = CounterMetricFamily(name, f["help"], labels=list(f["labels"]))
                for lv, v in f["values"].items():
                    m.add_metric(list(lv), v)
            else:
                m = GaugeMetricFamily(name, f["help"], labels=list(f["labels"]))
                for lv, v in f["values"].items():
                    m.add_metric(list(lv), v)
            yield m


# --------------------------------------------------------------------------- helpers
def now_ts():
    return time.time()


def jf(path, method="GET", timeout=10, headers=None, body=None):
    """Jellyfin request using the header that works on 12.x. Returns (status, bytes, seconds)."""
    t0 = time.monotonic()
    conn = http.client.HTTPConnection(JF_HOST, JF_PORT, timeout=timeout)
    try:
        h = {"Authorization": 'MediaBrowser Token="%s"' % API_KEY}
        if headers:
            h.update(headers)
        conn.request(method, path, body=body, headers=h)
        r = conn.getresponse()
        data = r.read()
        return r.status, data, time.monotonic() - t0
    finally:
        conn.close()


def jf_json(path, timeout=10):
    code, data, _ = jf(path, timeout=timeout)
    if code != 200:
        raise RuntimeError("HTTP %s for %s" % (code, path))
    return json.loads(data)


def classify_network(ep):
    """LAN / tailscale / funnel_proxy (loopback via tailscaled serve) / remote."""
    if not ep:
        return "unknown"
    ep = ep.strip("[]")
    if ep.startswith("::ffff:"):
        ep = ep[7:]
    try:
        ip = ipaddress.ip_address(ep)
    except ValueError:
        return "unknown"
    if ip.is_loopback:
        return "funnel_proxy"
    if ip in ipaddress.ip_network("100.64.0.0/10") or ip in ipaddress.ip_network("fd7a:115c:a1e0::/48"):
        return "tailscale"
    if ip.is_private or ip.is_link_local:
        return "lan"
    return "remote"


def parse_iso(ts):
    """Jellyfin timestamps have 7 fractional digits; datetime wants <= 6."""
    from datetime import datetime, timezone

    if not ts:
        return None
    m = re.match(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d+)?(Z|[+-]\d\d:\d\d)?$", ts)
    if not m:
        return None
    base, frac, tz = m.groups()
    frac = (frac or ".0")[:7]
    tz = "+00:00" if tz in (None, "Z") else tz
    return datetime.fromisoformat(base + frac + tz).astimezone(timezone.utc).timestamp()


class Docker:
    """Tiny Docker Engine API client over the unix socket."""

    class _Conn(http.client.HTTPConnection):
        def __init__(self, path, timeout):
            super().__init__("localhost", timeout=timeout)
            self._path = path

        def connect(self):
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(self.timeout)
            s.connect(self._path)
            self.sock = s

    def request(self, method, path, body=None, timeout=15):
        c = self._Conn(DOCKER_SOCK, timeout)
        try:
            data = json.dumps(body).encode() if body is not None else None
            c.request(method, path, body=data, headers={"Content-Type": "application/json"} if data else {})
            r = c.getresponse()
            raw = r.read()
            return r.status, raw
        finally:
            c.close()

    def json(self, method, path, body=None, timeout=15):
        code, raw = self.request(method, path, body, timeout)
        if code >= 300:
            raise RuntimeError("docker %s %s -> %s %s" % (method, path, code, raw[:200]))
        return json.loads(raw) if raw else None

    def exec(self, container, cmd, timeout=15):
        ex = self.json("POST", "/containers/%s/exec" % container,
                       {"AttachStdout": True, "AttachStderr": True, "Tty": True, "Cmd": cmd})
        code, raw = self.request("POST", "/exec/%s/start" % ex["Id"], {"Detach": False, "Tty": True}, timeout)
        if code >= 300:
            raise RuntimeError("exec start failed %s" % code)
        return raw.decode("utf-8", "replace")


DOCKER = Docker()


def run_loop(name, interval, fn, initial_delay=0.0):
    help_ts = "Unix time of the last successful run of an exporter loop"
    help_err = "Exporter loop failures"
    S.ensure_counter("media_exporter_loop_errors_total", help_err, {"loop": name})

    def _runner():
        time.sleep(initial_delay)
        while True:
            t0 = time.monotonic()
            try:
                fn()
                S.put("media_exporter_loop_last_success_timestamp_seconds", help_ts, now_ts(), {"loop": name})
            except Exception as e:  # keep the loop alive no matter what
                S.inc("media_exporter_loop_errors_total", help_err, {"loop": name})
                log.warning("loop %s failed: %s", name, e)
            time.sleep(max(1.0, interval - (time.monotonic() - t0)))

    threading.Thread(target=_runner, name=name, daemon=True).start()


# --------------------------------------------------------------------------- sessions
TRACK = {}  # session id -> tracking dict
REMOTE_NETS = ("remote", "funnel_proxy", "tailscale", "unknown")


def poll_sessions():
    code, data, dur = jf("/Sessions", timeout=10)
    S.put("media_jellyfin_api_ok", "1 if the authenticated Jellyfin API answered 200", 1 if code == 200 else 0)
    S.put("media_jellyfin_api_seconds", "Latency of GET /Sessions", dur)
    if code != 200:
        raise RuntimeError("GET /Sessions -> HTTP %s" % code)
    sessions = json.loads(data)
    mono = time.monotonic()
    wall = time.time()

    active = {}
    stalled, checkin, bitrate = [], [], []
    remote_demand = 0.0
    seen = set()
    for s in sessions:
        npi = s.get("NowPlayingItem")
        if not npi:
            continue
        sid = s["Id"]
        seen.add(sid)
        ps = s.get("PlayState") or {}
        pos = ps.get("PositionTicks") or 0
        paused = bool(ps.get("IsPaused"))
        method = ps.get("PlayMethod") or "Unknown"
        user = s.get("UserName") or "?"
        device = s.get("DeviceName") or "?"
        net = classify_network(s.get("RemoteEndPoint"))
        lbl = {"user": user, "device": device, "method": method, "network": net}

        item = npi.get("Id")
        ip = s.get("RemoteEndPoint") or ""
        title = npi.get("Name") or "?"
        who = {"user": user, "device": device, "client": s.get("Client"), "method": method, "network": net,
               "ip": ip, "title": title}
        tr = TRACK.get(sid)
        if tr is None:
            TRACK[sid] = tr = {"item": item, "pos": pos, "t": mono, "counted": False, "lost": False, "start": wall}
            event("session_start", position_s=round(pos / 1e7), paused=paused, **who)
        elif tr["item"] != item:
            event("session_item_change", position_s=round(pos / 1e7), **who)
            tr.update(item=item, pos=pos, t=mono, counted=False, lost=False, start=wall)
        if tr["pos"] != pos or paused:
            if tr["counted"]:
                event("stall_end", frozen_s=round(mono - tr["t"]), **who)
            tr.update(pos=pos, t=mono, counted=False)
        tr["who"], tr["last_pos"], tr["last_seen"] = who, pos, wall
        stalled_for = 0.0 if paused else mono - tr["t"]
        if stalled_for >= STALL_EVENT_SECONDS and not tr["counted"]:
            tr["counted"] = True
            S.inc("media_stall_events_total", "Playback stall episodes (position frozen while not paused)",
                  {"user": user, "device": device, "network": net})
            event("stall", frozen_s=round(stalled_for), position_s=round(pos / 1e7), **who)
        ci = parse_iso(s.get("LastPlaybackCheckIn"))
        age = max(0.0, wall - ci) if ci else 0.0
        if not paused:
            if age > 90 and not tr["lost"]:
                tr["lost"] = True
                event("lost_contact", checkin_age_s=round(age), position_s=round(pos / 1e7), **who)
            elif age < 30 and tr["lost"]:
                tr["lost"] = False
                event("contact_restored", **who)

        # stream bitrate: transcode bitrate if transcoding, else source bitrate
        br = None
        ti = s.get("TranscodingInfo") or {}
        if method == "Transcode" and ti.get("Bitrate"):
            br = ti["Bitrate"]
        else:
            srcs = npi.get("MediaSources") or []
            if srcs and srcs[0].get("Bitrate"):
                br = srcs[0]["Bitrate"]
        if br:
            bitrate.append((lbl, br))
            if net != "lan":
                remote_demand += br

        active[(method, net)] = active.get((method, net), 0) + 1
        stalled.append((lbl, stalled_for))
        if not paused:  # paused clients report rarely; that is not a lost connection
            checkin.append(({"user": user, "device": device, "network": net}, age))

    for sid in list(TRACK):
        if sid not in seen:
            tr = TRACK.pop(sid)
            event("session_end", duration_s=round(wall - tr["start"]), last_position_s=round(tr["last_pos"] / 1e7),
                  lost_contact=tr["lost"], **tr["who"])

    S.replace("media_sessions_active", "Active playback sessions by play method and network class",
              ["method", "network"], [({"method": m, "network": n}, c) for (m, n), c in active.items()])
    S.replace("media_session_stalled_seconds", "Seconds the playback position has not advanced while not paused",
              ["user", "device", "method", "network"], stalled)
    S.replace("media_session_checkin_age_seconds", "Seconds since the client last reported playback progress",
              ["user", "device", "network"], checkin)
    S.replace("media_session_bitrate_bps", "Stream bitrate per active session",
              ["user", "device", "method", "network"], bitrate)
    S.put("media_remote_demand_bps", "Sum of stream bitrates for sessions that are not on the LAN", remote_demand)
    S.put("media_sessions_playing_total", "Number of sessions with something playing", len(seen))
    S.put("media_remote_sessions", "Playing sessions that are not on the LAN",
          sum(c for (_, n), c in active.items() if n != "lan"))


def poll_jellyfin_health():
    t0 = time.monotonic()
    try:
        conn = http.client.HTTPConnection(JF_HOST, JF_PORT, timeout=10)
        conn.request("GET", "/health")
        r = conn.getresponse()
        r.read()
        ok = r.status == 200
        conn.close()
    except Exception:
        ok = False
    prev = S.get("media_jellyfin_up")
    if prev is not None and bool(prev) != ok:
        event("jellyfin_up" if ok else "jellyfin_down")
    S.put("media_jellyfin_up", "1 if local Jellyfin /health answers 200", 1 if ok else 0)
    S.put("media_jellyfin_health_seconds", "Latency of local Jellyfin /health", time.monotonic() - t0)


# --------------------------------------------------------------------------- network
_prev_net = {}


def default_iface():
    with open("/proc/net/route") as f:
        next(f)
        for line in f:
            p = line.split()
            if p[1] == "00000000":
                return p[0], socket.inet_ntoa(bytes.fromhex(p[2])[::-1])
    raise RuntimeError("no default route")


def poll_network():
    iface, gw = default_iface()
    with open("/proc/net/dev") as f:
        for line in f:
            if line.strip().startswith(iface + ":"):
                cols = line.split(":", 1)[1].split()
                rx, tx = int(cols[0]), int(cols[8])
                break
        else:
            raise RuntimeError("iface %s not found" % iface)
    t = time.monotonic()
    prev = _prev_net.get(iface)
    _prev_net[iface] = (t, rx, tx)
    S.put("media_default_iface_info", "Default route interface", 1, {"iface": iface, "gateway": gw})
    if prev and t > prev[0]:
        dt = t - prev[0]
        S.put("media_uplink_mbps", "Current upload rate on the default interface", max(0, tx - prev[2]) * 8 / dt / 1e6)
        S.put("media_downlink_mbps", "Current download rate on the default interface", max(0, rx - prev[1]) * 8 / dt / 1e6)


def poll_ping():
    _, gw = default_iface()
    for name, host in (("gateway", gw), ("1.1.1.1", "1.1.1.1")):
        p = subprocess.run(["ping", "-n", "-c", "5", "-i", "0.3", "-W", "1", host],
                           capture_output=True, text=True, timeout=20)
        out = p.stdout
        m = re.search(r"([\d.]+)% packet loss", out)
        loss = float(m.group(1)) / 100 if m else 1.0
        S.put("media_ping_loss_ratio", "Packet loss ratio over the last 5-ping burst", loss, {"target": name})
        m = re.search(r"= [\d.]+/([\d.]+)/", out)
        if m:
            S.put("media_ping_rtt_ms", "Average RTT of the last ping burst", float(m.group(1)), {"target": name})
        elif loss >= 1.0:
            with S.lock:
                f = S.fam.get("media_ping_rtt_ms")
                if f:
                    f["values"].pop((name,), None)


# --------------------------------------------------------------------------- tailscale
_last_relay = {"v": None}
_ts_prev = {"state": None, "health": None, "funnel": None}


def poll_tailscale():
    out = DOCKER.exec(TAILSCALE_CONTAINER, ["tailscale", "status", "--json"])
    st = json.loads(out[out.index("{"):])
    state = st.get("BackendState", "")
    S.put("media_tailscale_up", "1 if Tailscale BackendState is Running", 1 if state == "Running" else 0)
    health = st.get("Health") or []
    S.put("media_tailscale_health_warnings", "Number of Tailscale health warnings", len(health))
    if _ts_prev["state"] is not None and state != _ts_prev["state"]:
        event("tailscale_state", frm=_ts_prev["state"], to=state)
    if _ts_prev["health"] is not None and health != _ts_prev["health"]:
        event("tailscale_health", warnings="; ".join(health)[:300] or "(cleared)")
    _ts_prev["state"], _ts_prev["health"] = state, health
    relay = (st.get("Self") or {}).get("Relay") or ""
    S.put("media_tailscale_home_relay_info", "Current Tailscale home DERP region", 1, {"relay": relay})
    S.ensure_counter("media_tailscale_relay_changes_total", "Changes of the Tailscale home DERP relay", {})
    if _last_relay["v"] is not None and relay != _last_relay["v"]:
        S.inc("media_tailscale_relay_changes_total", "Changes of the Tailscale home DERP relay")
        event("home_relay_change", frm=_last_relay["v"], to=relay,
              playing=S.get("media_sessions_playing_total"), remote_playing=S.get("media_remote_sessions"))
        # drop the old relay series so only the current one is exported
        with S.lock:
            f = S.fam["media_tailscale_home_relay_info"]
            f["values"] = {k: v for k, v in f["values"].items() if k == (relay,)}
    _last_relay["v"] = relay
    out2 = DOCKER.exec(TAILSCALE_CONTAINER, ["tailscale", "funnel", "status"])
    funnel_on = "Funnel on" in out2
    if _ts_prev["funnel"] is not None and funnel_on != _ts_prev["funnel"]:
        event("funnel_enabled" if funnel_on else "funnel_disabled")
    _ts_prev["funnel"] = funnel_on
    S.put("media_tailscale_funnel_enabled", "1 if `tailscale funnel status` reports Funnel on", 1 if funnel_on else 0)


# How are the Funnel ingress nodes reached? Direct (UDP hole punched) is fast and
# stable; via a DERP relay everything shares a rate-limited relay, and every home
# relay flip can interrupt streams. This is the key measurement for Funnel quality.
_ingress = {"known": {}, "path": {}}
IP6_RE = re.compile(r"Drop: TCP\{\[([0-9a-f:]+)\]:\d+ > \[[0-9a-f:]+\]:\d+\}", re.I)
EXTRA_INGRESS = [x for x in os.environ.get("INGRESS_PEERS", "").split(",") if x]


def docker_logs(container, since, tail=4000):
    code, raw = DOCKER.request("GET", "/containers/%s/logs?stdout=1&stderr=1&since=%d&tail=%d" % (container, since, tail),
                               timeout=20)
    if code != 200:
        raise RuntimeError("docker logs HTTP %s" % code)
    out, i = [], 0
    while i + 8 <= len(raw) and raw[i] in (0, 1, 2) and raw[i + 1:i + 4] == b"\0\0\0":
        n = int.from_bytes(raw[i + 4:i + 8], "big")
        out.append(raw[i + 8:i + 8 + n])
        i += 8 + n
    return (b"".join(out) if out else raw).decode("utf-8", "replace")


def discover_ingress():
    """Funnel ingress nodes keep probing us; tailscaled logs each probe as a dropped packet."""
    txt = docker_logs(TAILSCALE_CONTAINER, int(time.time()) - 1800)
    counts = {}
    for m in IP6_RE.finditer(txt):
        counts[m.group(1)] = counts.get(m.group(1), 0) + 1
    for ip, n in counts.items():
        if n >= 3 and ip not in _ingress["known"]:
            who = DOCKER.exec(TAILSCALE_CONTAINER, ["tailscale", "whois", ip])
            _ingress["known"][ip] = "tag:ingress" in who
    return [ip for ip, ok in _ingress["known"].items() if ok] + EXTRA_INGRESS


def poll_ingress():
    peers = discover_ingress()
    S.put("media_tailscale_ingress_peers", "Funnel ingress nodes discovered", len(peers))
    reach, direct, ms = [], [], []
    for ip in peers:
        out = DOCKER.exec(TAILSCALE_CONTAINER, ["tailscale", "ping", "--c", "3", "--timeout", "4s", ip], timeout=30)
        pongs = re.findall(r"pong from \S+ \(\S+\) via (\S+) in ([\d.]+)(ms|s)", out)
        lbl = {"peer": ip}
        if not pongs:
            reach.append((lbl, 0))
            if _ingress["path"].get(ip) != "unreachable":
                event("ingress_unreachable", peer=ip)
            _ingress["path"][ip] = "unreachable"
            continue
        via, val, unit = pongs[-1]
        rtt = float(val) * (1000 if unit == "s" else 1)
        is_direct = not via.startswith("DERP")
        path = "direct" if is_direct else via
        reach.append((lbl, 1))
        direct.append((lbl, 1 if is_direct else 0))
        ms.append((lbl, rtt))
        if _ingress["path"].get(ip) not in (None, path):
            event("ingress_path_change", peer=ip, frm=_ingress["path"][ip], to=path, rtt_ms=round(rtt))
        _ingress["path"][ip] = path
    S.replace("media_tailscale_ingress_reachable", "1 if a Funnel ingress node answers tailscale ping", ["peer"], reach)
    S.replace("media_tailscale_ingress_direct", "1 if the Funnel ingress node is reached directly, 0 if via a DERP relay",
              ["peer"], direct)
    S.replace("media_tailscale_ingress_ping_ms", "tailscale ping RTT to the Funnel ingress node", ["peer"], ms)


def poll_netcheck():
    out = DOCKER.exec(TAILSCALE_CONTAINER, ["tailscale", "netcheck", "--format=json"], timeout=40)
    d = json.loads(out[out.index("{"):])
    lat = {int(k): v / 1e6 for k, v in (d.get("RegionLatency") or {}).items() if v}
    pref = d.get("PreferredDERP") or 0
    S.put("media_tailscale_preferred_derp_region", "Region id Tailscale currently prefers as home relay", pref)
    S.put("media_tailscale_udp_ok", "1 if UDP works for Tailscale (netcheck)", 1 if d.get("UDP") else 0)
    S.put("media_tailscale_nat_portmap", "1 if UPnP/NAT-PMP/PCP is available on the router",
          1 if (d.get("UPnP") or d.get("PMP") or d.get("PCP")) else 0)
    S.replace("media_tailscale_derp_latency_ms", "Latency to each DERP region (best 6)", ["region"],
              [({"region": str(r)}, v) for r, v in sorted(lat.items(), key=lambda x: x[1])[:6]])
    if len(lat) >= 2:
        best = sorted(lat.values())
        S.put("media_tailscale_derp_top2_gap_ms",
              "Latency gap between the two closest relays; near 0 means a tie and the home relay may flap", best[1] - best[0])


# --------------------------------------------------------------------------- containers
_cont_started, _cont_running = {}, {}


def poll_containers():
    lst = DOCKER.json("GET", "/containers/json?all=1")
    running, unhealthy, restarts, started = [], [], [], []
    for c in lst:
        name = c["Names"][0].strip("/")
        info = DOCKER.json("GET", "/containers/%s/json" % c["Id"])
        stt = info.get("State") or {}
        is_run = 1 if stt.get("Running") else 0
        health = (stt.get("Health") or {}).get("Status")
        running.append(({"name": name}, is_run))
        if health:
            unhealthy.append(({"name": name}, 1 if health == "unhealthy" else 0))
        restarts.append(({"name": name}, info.get("RestartCount") or 0))
        sa = parse_iso((stt.get("StartedAt") or "").split(".")[0] + "Z") if stt.get("StartedAt") else None
        if sa:
            started.append(({"name": name}, sa))
            old = _cont_started.get(name)
            if old is not None and sa != old:
                event("container_started", name=name, restart_count=info.get("RestartCount") or 0,
                      playing=S.get("media_sessions_playing_total"))
            _cont_started[name] = sa
        if name in _cont_running and _cont_running[name] != is_run:
            event("container_running" if is_run else "container_stopped", name=name)
        _cont_running[name] = is_run
    S.replace("media_container_running", "1 if the container is running", ["name"], running)
    S.replace("media_container_unhealthy", "1 if the container healthcheck reports unhealthy", ["name"], unhealthy)
    S.replace("media_container_restart_count", "Docker restart count of the container", ["name"], restarts)
    S.replace("media_container_started_timestamp_seconds", "When the container last started", ["name"], started)


# --------------------------------------------------------------------------- log counters
LOG_PATTERNS = [
    ("progress_cutoff", re.compile(r"Unexpected end of request content.*Sessions/Playing")),
    ("websocket_error", re.compile(r"WebSocketConnection: .*error receiving data")),
    ("websocket_lost", re.compile(r"Lost \d+ WebSockets")),
    ("error_total", re.compile(r"\[ERR\]")),
    ("warning_total", re.compile(r"\[WRN\]")),
]
FFMPEG_EXIT = re.compile(r"FFmpeg exited with code (-?\d+)")
_log_state = {"path": None, "pos": 0, "rest": b""}


def poll_logs():
    helps = "Events derived from the Jellyfin log"
    for ev, _ in LOG_PATTERNS:
        S.ensure_counter("media_jellyfin_log_events_total", helps, {"event": ev})
    S.ensure_counter("media_jellyfin_log_events_total", helps, {"event": "ffmpeg_exit_abnormal"})
    S.ensure_counter("media_jellyfin_log_events_total", helps, {"event": "ffmpeg_exit_normal"})
    files = [f for f in os.listdir(LOG_DIR) if re.fullmatch(r"log_\d{8}\.log", f)]
    if not files:
        raise RuntimeError("no jellyfin log files in %s" % LOG_DIR)
    path = os.path.join(LOG_DIR, max(files))
    size = os.path.getsize(path)
    st = _log_state
    if st["path"] is None:
        st.update(path=path, pos=size, rest=b"")  # start at the end: only count new events
        return
    if path != st["path"]:
        st.update(path=path, pos=0, rest=b"")  # day rollover: read the new file from the start
    elif size < st["pos"]:
        st.update(pos=0, rest=b"")
    if size == st["pos"]:
        return
    with open(path, "rb") as f:
        f.seek(st["pos"])
        chunk = f.read(min(size - st["pos"], 8 * 1024 * 1024))
    st["pos"] += len(chunk)
    data = st["rest"] + chunk
    lines = data.split(b"\n")
    st["rest"] = lines.pop()
    for raw in lines:
        line = raw.decode("utf-8", "replace")
        for ev, rx in LOG_PATTERNS:
            if rx.search(line):
                S.inc("media_jellyfin_log_events_total", helps, {"event": ev})
        m = FFMPEG_EXIT.search(line)
        if m:
            S.inc("media_jellyfin_log_events_total", helps,
                  {"event": "ffmpeg_exit_normal" if m.group(1) in ("0",) else "ffmpeg_exit_abnormal"})
            if m.group(1) != "0":
                event("ffmpeg_exit_abnormal", ts=log_line_ts(line), code=m.group(1))
        journal_log_line(line)


LOG_TS = re.compile(r"^\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\.\d+ ([+-]\d\d):(\d\d)\]")
STOP_RE = re.compile(r'User "(?P<u>[^"]+)" stopped playback of \'?"?(?P<t>.*?)"?\'? at "(?P<p>\d+)"ms \("(?P<c>[^"]+)"')
WS_RE = re.compile(r'WebSocket\w*: WS "(?P<ip>[^"]+)" (?P<what>request|closed)')
WS_ERR_RE = re.compile(r'WebSocketConnection: WS "(?P<ip>[^"]+)" error receiving data: (?P<msg>.*)')
_last_start_ev = [0.0]


def log_line_ts(line):
    from datetime import datetime, timedelta, timezone

    m = LOG_TS.match(line)
    if not m:
        return None
    off = int(m.group(2)) * 3600 + (1 if m.group(2).startswith("+") else -1) * int(m.group(3)) * 60
    dt = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone(timedelta(seconds=off)))
    return dt.timestamp()


def journal_log_line(line):
    """Selected Jellyfin log lines become journal events with the log's own timestamp."""
    ts = log_line_ts(line)
    m = STOP_RE.search(line)
    if m:
        event("log_playback_stopped", ts=ts, user=m["u"], title=m["t"], position_s=round(int(m["p"]) / 1000), client=m["c"])
        return
    m = WS_ERR_RE.search(line)
    if m:
        event("log_websocket_error", ts=ts, ip=m["ip"], msg=m["msg"][:160])
        return
    m = WS_RE.search(line)
    if m:
        event("log_websocket_" + m["what"], ts=ts, ip=m["ip"])
        return
    if "Lost " in line and "WebSockets" in line:
        event("log_websockets_lost", ts=ts, msg=line.split(": ", 2)[-1][:100])
    elif "Unexpected end of request content" in line:
        event("log_request_cut_off", ts=ts, msg=line.split(": ", 2)[-1][:160])
    elif 'StartupCheck' in line and "starting up" in line and time.time() - _last_start_ev[0] > 60:
        _last_start_ev[0] = time.time()
        event("log_jellyfin_starting", ts=ts)


# --------------------------------------------------------------------------- https helper (Funnel probes)
class ProbeError(Exception):
    def __init__(self, stage, msg):
        super().__init__("%s: %s" % (stage, msg))
        self.stage = stage


def https_fetch(host, path, family, headers=None, max_bytes=None, timeout=25):
    """Fetch via a specific IP family. Returns dict of timings; raises ProbeError(stage)."""
    t0 = time.monotonic()
    try:
        infos = socket.getaddrinfo(host, 443, family, socket.SOCK_STREAM)
    except socket.gaierror as e:
        raise ProbeError("dns", e)
    t_dns = time.monotonic()
    addr = infos[0][4]
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        try:
            sock.connect(addr)
        except OSError as e:
            raise ProbeError("connect", e)
        t_conn = time.monotonic()
        try:
            ctx = ssl.create_default_context()
            ssock = ctx.wrap_socket(sock, server_hostname=host)
        except (ssl.SSLError, OSError) as e:
            raise ProbeError("tls", e)
        t_tls = time.monotonic()
        conn = http.client.HTTPSConnection(host, 443, timeout=timeout, context=ctx)
        conn.sock = ssock
        h = {"Accept-Encoding": "identity", "User-Agent": "media-exporter-probe"}
        if headers:
            h.update(headers)
        try:
            conn.request("GET", path, headers=h)
            r = conn.getresponse()
        except (OSError, http.client.HTTPException) as e:
            raise ProbeError("timeout" if isinstance(e, socket.timeout) else "http", e)
        t_hdr = time.monotonic()
        got = 0
        try:
            while True:
                n = 64 * 1024 if max_bytes is None else min(64 * 1024, max_bytes - got)
                if n <= 0:
                    break
                b = r.read(n)
                if not b:
                    break
                got += len(b)
        except (OSError, http.client.HTTPException) as e:
            raise ProbeError("read", e)
        t_end = time.monotonic()
        body_s = max(t_end - t_hdr, 1e-6)
        return {"code": r.status, "bytes": got, "dns": t_dns - t0, "connect": t_conn - t_dns,
                "tls": t_tls - t_conn, "ttfb": t_hdr - t0, "total": t_end - t0,
                "mbps": got * 8 / body_s / 1e6, "length": r.getheader("Content-Length")}
    finally:
        try:
            sock.close()
        except OSError:
            pass


FAMILIES = (("ipv4", socket.AF_INET), ("ipv6", socket.AF_INET6))
_fstate = {}


def probe_funnel():
    helps = {
        "ok": "1 if the public Funnel URL served the probe asset (HTTP 200, full body)",
        "fail": "Funnel probe failures by stage",
    }
    local_missing = None
    for fam, af in FAMILIES:
        lbl = {"family": fam}
        S.ensure_counter("media_funnel_probe_failures_total", helps["fail"], {"family": fam, "stage": "http_status"})
        try:
            r = https_fetch(FUNNEL_HOST, FUNNEL_PROBE_PATH, af, timeout=20)
        except ProbeError as e:
            S.put("media_funnel_probe_success", helps["ok"], 0, lbl)
            S.inc("media_funnel_probe_failures_total", helps["fail"], {"family": fam, "stage": e.stage})
            log.warning("funnel probe %s failed at %s: %s", fam, e.stage, e)
            fs = _fstate.setdefault(fam, {"since": None, "n": 0})
            fs["n"] += 1
            if fs["since"] is None:
                fs["since"] = time.time()
                event("funnel_probe_failed", family=fam, stage=e.stage, detail=str(e)[:200],
                      remote_playing=S.get("media_remote_sessions"))
            continue
        ok = r["code"] == 200 and (r["length"] is None or str(r["bytes"]) == r["length"])
        fs = _fstate.setdefault(fam, {"since": None, "n": 0})
        if ok and fs["since"] is not None:
            event("funnel_probe_recovered", family=fam, failed_for_s=round(time.time() - fs["since"]), failed_probes=fs["n"])
            fs["since"], fs["n"] = None, 0
        elif not ok and fs["since"] is None:
            fs["since"], fs["n"] = time.time(), 1
            event("funnel_probe_failed", family=fam, stage="http_status", detail="HTTP %s, %s bytes" % (r["code"], r["bytes"]))
        if ok and r["ttfb"] > 3:
            event("funnel_slow", family=fam, ttfb_s=round(r["ttfb"], 1), connect_s=round(r["connect"], 2),
                  tls_s=round(r["tls"], 2), total_s=round(r["total"], 1))
        if r["code"] == 404:
            # asset renamed by a Jellyfin upgrade? only a config problem if it is gone locally too
            try:
                local_missing = jf(FUNNEL_PROBE_PATH, timeout=5)[0] == 404
            except Exception:
                local_missing = False
        S.put("media_funnel_probe_success", helps["ok"], 1 if ok else 0, lbl)
        S.put("media_funnel_probe_http_code", "HTTP status of the Funnel probe", r["code"], lbl)
        S.put("media_funnel_probe_connect_seconds", "TCP connect time to the Funnel", r["connect"], lbl)
        S.put("media_funnel_probe_tls_seconds", "TLS handshake time to the Funnel", r["tls"], lbl)
        S.put("media_funnel_probe_ttfb_seconds", "Time to first byte via the Funnel (DNS+connect+TLS+request)", r["ttfb"], lbl)
        S.put("media_funnel_probe_total_seconds", "Total time to download the probe asset via the Funnel", r["total"], lbl)
        S.put("media_funnel_probe_bytes", "Bytes downloaded by the Funnel probe", r["bytes"], lbl)
        if not ok:
            S.inc("media_funnel_probe_failures_total", helps["fail"], {"family": fam, "stage": "http_status"})
    S.put("media_funnel_probe_config_error",
          "1 if the probe asset is 404 locally too (set FUNNEL_PROBE_PATH)", 1 if local_missing else 0)


# --------------------------------------------------------------------------- probe item selection
_item = {"id": None, "size": 0, "name": "", "picked": 0.0}


def pick_item():
    if _item["id"] and time.time() - _item["picked"] < 6 * 3600:
        return _item
    q = urllib.parse.urlencode({"IncludeItemTypes": "Movie", "Recursive": "true",
                                "Fields": "MediaSources", "Limit": "400"})
    items = jf_json("/Items?" + q, timeout=30).get("Items", [])
    if PROBE_ITEM_ID:
        items = [i for i in items if i["Id"] == PROBE_ITEM_ID] or items
    cands = []
    for it in items:
        srcs = it.get("MediaSources") or []
        if srcs and (srcs[0].get("Size") or 0) >= 300 * 1024 * 1024 and (srcs[0].get("Container") or "") != "iso":
            cands.append((srcs[0]["Size"], it["Id"], it.get("Name", "")))
    if not cands:
        raise RuntimeError("no suitable probe item found")
    if PROBE_ITEM_ID:
        cands = [c for c in cands if c[1] == PROBE_ITEM_ID] or cands
    cands.sort()
    size, iid, name = cands[0]
    _item.update(id=iid, size=size, name=name, picked=time.time())
    log.info("probe item: %s (%s, %.1f GB)", name, iid, size / 1e9)
    return _item


def remote_streaming():
    v = S.get("media_remote_sessions")
    return bool(v and v > 0)


# --------------------------------------------------------------------------- Funnel throughput
def probe_throughput():
    if remote_streaming():
        S.put("media_funnel_throughput_skipped", "1 if the last throughput probe was skipped (remote viewer active)", 1)
        return
    S.put("media_funnel_throughput_skipped", "1 if the last throughput probe was skipped (remote viewer active)", 0)
    item = pick_item()
    nbytes = THROUGHPUT_PROBE_MB * 1000 * 1000
    for fam, af in FAMILIES:
        start = random.randint(0, max(0, item["size"] - nbytes - 1))
        path = "/Videos/%s/stream?static=true" % item["id"]
        hdr = {"Authorization": 'MediaBrowser Token="%s"' % API_KEY,
               "Range": "bytes=%d-%d" % (start, start + nbytes - 1)}
        lbl = {"family": fam}
        try:
            r = https_fetch(FUNNEL_HOST, path, af, headers=hdr, max_bytes=nbytes, timeout=60)
        except ProbeError as e:
            S.put("media_funnel_throughput_success", "1 if the throughput probe completed", 0, lbl)
            log.warning("throughput probe %s failed: %s", fam, e)
            continue
        ok = r["code"] in (200, 206) and r["bytes"] >= nbytes * 0.99
        S.put("media_funnel_throughput_success", "1 if the throughput probe completed", 1 if ok else 0, lbl)
        if ok:
            S.put("media_funnel_throughput_mbps",
                  "Download speed of a multi-MB read of the movie through the public Funnel, from this server "
                  "(the server connects to its own public URL, so it exercises the same upload path viewers use)",
                  r["mbps"], lbl)
            S.put("media_funnel_throughput_timestamp_seconds", "Time of the last good throughput probe", now_ts(), lbl)


# --------------------------------------------------------------------------- playback probe
def probe_gpu_transcode(item):
    dev = "monitoring-probe"
    play = "probe-%d" % int(time.time())
    q = urllib.parse.urlencode({
        "MediaSourceId": item["id"], "DeviceId": dev, "PlaySessionId": play,
        "VideoCodec": "h264", "AudioCodec": "aac", "VideoBitrate": "1500000", "AudioBitrate": "128000",
        "MaxStreamingBitrate": "1700000", "TranscodingMaxAudioChannels": "2", "SegmentContainer": "ts",
        "MinSegments": "1", "BreakOnNonKeyFrames": "True", "AllowVideoStreamCopy": "false",
        "AllowAudioStreamCopy": "false", "EnableAutoStreamCopy": "false", "MaxWidth": "1280",
    })
    base = "/Videos/%s/master.m3u8?%s" % (item["id"], q)
    t0 = time.monotonic()
    try:
        code, body, _ = jf(base, timeout=40)
        if code != 200:
            raise RuntimeError("master.m3u8 HTTP %s" % code)
        variant = next(l for l in body.decode().splitlines() if l and not l.startswith("#"))
        vurl = urllib.parse.urljoin("/Videos/%s/master.m3u8" % item["id"], variant)
        code, body, _ = jf(vurl, timeout=60)
        if code != 200:
            raise RuntimeError("variant playlist HTTP %s" % code)
        durs, segs, cur = [], [], None
        for l in body.decode().splitlines():
            if l.startswith("#EXTINF:"):
                cur = float(l[8:].split(",")[0])
            elif l and not l.startswith("#") and cur is not None:
                durs.append(cur)
                segs.append(urllib.parse.urljoin(vurl, l))
                cur = None
        if len(segs) < 2:
            raise RuntimeError("playlist has %d segments" % len(segs))
        n = min(3, len(segs))
        t_first = None
        got = 0
        for i in range(n):
            code, data, _ = jf(segs[i], timeout=60)
            if code != 200 or not data:
                raise RuntimeError("segment %d HTTP %s" % (i, code))
            got += len(data)
            if t_first is None:
                t_first = time.monotonic() - t0
        total = time.monotonic() - t0
        media_seconds = sum(durs[:n])
        S.put("media_gpu_probe_success", "1 if a forced GPU HLS transcode produced playable segments", 1)
        S.put("media_gpu_probe_first_segment_seconds", "Time from request to the first transcoded segment", t_first)
        S.put("media_gpu_probe_speed_x", "Transcode speed vs realtime (media seconds per wall second)", media_seconds / total)
        S.put("media_gpu_probe_timestamp_seconds", "Time of the last successful GPU probe", now_ts())
        return True
    except Exception as e:
        S.put("media_gpu_probe_success", "1 if a forced GPU HLS transcode produced playable segments", 0)
        S.inc("media_gpu_probe_failures_total", "GPU transcode probe failures")
        log.warning("gpu probe failed: %s", e)
        return False
    finally:
        try:
            jf("/Videos/ActiveEncodings?deviceId=%s&playSessionId=%s" % (dev, play), method="DELETE", timeout=15)
        except Exception as e:
            log.warning("probe cleanup failed: %s", e)


def probe_direct_read(item):
    nbytes = 20 * 1024 * 1024
    start = random.randint(0, max(0, item["size"] - nbytes - 1))
    t0 = time.monotonic()
    try:
        conn = http.client.HTTPConnection(JF_HOST, JF_PORT, timeout=30)
        conn.request("GET", "/Videos/%s/stream?static=true" % item["id"], headers={
            "Authorization": 'MediaBrowser Token="%s"' % API_KEY,
            "Range": "bytes=%d-%d" % (start, start + nbytes - 1)})
        r = conn.getresponse()
        got = 0
        while got < nbytes:
            b = r.read(min(1024 * 1024, nbytes - got))
            if not b:
                break
            got += len(b)
        conn.close()
        dt = max(time.monotonic() - t0, 1e-6)
        ok = r.status in (200, 206) and got >= nbytes * 0.99
        S.put("media_direct_read_success", "1 if a 20 MB random read from the media disk via Jellyfin worked", 1 if ok else 0)
        if ok:
            S.put("media_direct_read_mbytes_per_second", "Throughput of a 20 MB random read via Jellyfin direct play", got / dt / 1e6)
    except Exception as e:
        S.put("media_direct_read_success", "1 if a 20 MB random read from the media disk via Jellyfin worked", 0)
        log.warning("direct read probe failed: %s", e)


def probe_playback():
    item = pick_item()
    S.put("media_probe_item_info", "Item used by the playback probes", 1, {"name": item["name"]})
    with S.lock:
        f = S.fam["media_probe_item_info"]
        f["values"] = {k: v for k, v in f["values"].items() if k == (item["name"],)}
    S.ensure_counter("media_gpu_probe_failures_total", "GPU transcode probe failures", {})
    probe_direct_read(item)
    probe_gpu_transcode(item)


# --------------------------------------------------------------------------- upload capacity
_upload_hist = deque(maxlen=6)


def _upload_worker(nbytes, results, idx):
    try:
        ctx = ssl.create_default_context()
        conn = http.client.HTTPSConnection("speed.cloudflare.com", 443, timeout=40, context=ctx)
        conn.request("POST", "/__up", body=os.urandom(nbytes),
                     headers={"Content-Type": "application/octet-stream", "User-Agent": "media-exporter-probe"})
        r = conn.getresponse()
        r.read()
        results[idx] = r.status == 200
        conn.close()
    except Exception as e:
        log.warning("upload worker failed: %s", e)
        results[idx] = False


def probe_upload():
    up = S.get("media_uplink_mbps") or 0
    if up > UPLOAD_SKIP_ABOVE_MBPS or remote_streaming():
        S.put("media_uplink_test_skipped", "1 if the last upload capacity test was skipped because the link is busy", 1)
        return
    S.put("media_uplink_test_skipped", "1 if the last upload capacity test was skipped because the link is busy", 0)
    streams = 4
    per = UPLOAD_TEST_MB * 1024 * 1024 // streams
    results = [False] * streams
    t0 = time.monotonic()
    ths = [threading.Thread(target=_upload_worker, args=(per, results, i)) for i in range(streams)]
    [t.start() for t in ths]
    [t.join() for t in ths]
    dt = time.monotonic() - t0
    if all(results):
        mbps = per * streams * 8 / dt / 1e6
        _upload_hist.append(mbps)
        S.put("media_uplink_test_success", "1 if the last upload capacity test worked", 1)
        S.put("media_uplink_test_mbps", "Last measured upload capacity (4 parallel streams to Cloudflare)", mbps)
        S.put("media_uplink_capacity_mbps", "Best of the last 6 upload capacity tests (used as the link capacity)", max(_upload_hist))
        S.put("media_uplink_test_timestamp_seconds", "Time of the last good upload capacity test", now_ts())
    else:
        S.put("media_uplink_test_success", "1 if the last upload capacity test worked", 0)


# --------------------------------------------------------------------------- external (outside-in) probe
# The only way to see what viewers' networks see: ask a free public service
# (check-host.net) to fetch the public Funnel URL from several places in the
# world. Only the public hostname is sent. Runs every 10 minutes.
EXTERNAL_NODES = int(os.environ.get("EXTERNAL_PROBE_NODES", "5"))
_ext_fail = {"since": None}


def probe_external():
    url = "https://%s/health" % FUNNEL_HOST
    hdr = {"Accept": "application/json", "User-Agent": "media-exporter-probe"}

    def get(u):
        req = urllib.request.Request(u, headers=hdr)
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read())

    start = get("https://check-host.net/check-http?host=%s&max_nodes=%d" % (urllib.parse.quote(url, safe=""), EXTERNAL_NODES))
    rid, nodes = start["request_id"], start.get("nodes", {})
    res = {}
    for _ in range(8):
        time.sleep(4)
        res = get("https://check-host.net/check-result/" + rid)
        if res and all(v is not None for v in res.values()):
            break
    done = {k: v for k, v in res.items() if v}
    if not done:
        raise RuntimeError("check-host returned no results")
    oks, times, bad = 0, [], []
    for node, v in done.items():
        row = v[0] if v and isinstance(v[0], list) else None
        where = "%s/%s" % ((nodes.get(node) or ["", "?", "?"])[1], (nodes.get(node) or ["", "?", "?"])[2])
        if row and row[0] == 1 and str(row[3]).startswith("2"):
            oks += 1
            times.append(float(row[1]))
        else:
            bad.append("%s: %s" % (where, (row[2] if row and len(row) > 2 else "no answer")))
    ratio = oks / len(done)
    S.put("media_external_probe_nodes", "Outside check nodes that answered", len(done))
    S.put("media_external_probe_success_ratio", "Share of outside check nodes that loaded the public Funnel URL", ratio)
    S.put("media_external_probe_timestamp_seconds", "Time of the last outside check", now_ts())
    if times:
        times.sort()
        S.put("media_external_probe_median_seconds", "Median response time seen by the outside nodes", times[len(times) // 2])
        S.put("media_external_probe_max_seconds", "Slowest response time seen by the outside nodes", times[-1])
    if bad:
        event("external_probe_failed", ok=oks, of=len(done), failures="; ".join(bad)[:300],
              link="https://check-host.net/check-report/" + rid)
        if _ext_fail["since"] is None:
            _ext_fail["since"] = time.time()
    elif _ext_fail["since"] is not None:
        event("external_probe_recovered", failed_for_s=round(time.time() - _ext_fail["since"]))
        _ext_fail["since"] = None


# --------------------------------------------------------------------------- qbittorrent
# Host-network exporter talks to the published Web UI. Localhost is not
# bypassed from the docker-proxy source IP, so we log in and keep a cookie.
_qbit_cj = http.cookiejar.CookieJar()
_qbit_opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(_qbit_cj))
_qbit_prev = {"idle": False, "meta_stuck": False, "connected": True}

# Trying to get data (not merely queued or paused).
_QBIT_WANTING = ("metaDL", "forcedMetaDL", "stalledDL", "downloading", "forcedDL")
_QBIT_META = ("metaDL", "forcedMetaDL")


def qbit_login():
    if not QBIT_USER:
        raise RuntimeError("QBIT_USER is not set")
    data = urllib.parse.urlencode({"username": QBIT_USER, "password": QBIT_PASSWORD}).encode()
    req = urllib.request.Request(QBIT_URL + "/api/v2/auth/login", data=data, method="POST")
    with _qbit_opener.open(req, timeout=8) as r:
        body = (r.read() or b"").strip()
        # Newer qBittorrent returns 204; older returns 200 and "Ok."
        if r.status not in (200, 204) or body in (b"Fails.", b"Fails"):
            raise RuntimeError("qBittorrent login failed (HTTP %s)" % r.status)


def qbit_json(path):
    url = QBIT_URL + path
    try:
        with _qbit_opener.open(urllib.request.Request(url), timeout=10) as r:
            return json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        if e.code not in (401, 403):
            raise
        qbit_login()
        with _qbit_opener.open(urllib.request.Request(url), timeout=10) as r:
            return json.loads(r.read() or b"null")


def poll_qbittorrent():
    try:
        info = qbit_json("/api/v2/transfer/info")
        torrents = qbit_json("/api/v2/torrents/info") or []
    except Exception:
        S.put("media_qbit_up", "1 if the qBittorrent Web UI answered", 0)
        raise
    S.put("media_qbit_up", "1 if the qBittorrent Web UI answered", 1)
    conn = (info or {}).get("connection_status") or "unknown"
    connected = 1 if conn == "connected" else 0
    S.put("media_qbit_connected", "1 if qBittorrent reports the BitTorrent session as connected", connected)
    S.put("media_qbit_firewalled", "1 if qBittorrent reports the session as firewalled", 1 if conn == "firewalled" else 0)
    S.put("media_qbit_dht_nodes", "DHT nodes qBittorrent currently sees", (info or {}).get("dht_nodes") or 0)
    S.put("media_qbit_download_bytes_per_second", "qBittorrent download speed", (info or {}).get("dl_info_speed") or 0)
    S.put("media_qbit_upload_bytes_per_second", "qBittorrent upload speed", (info or {}).get("up_info_speed") or 0)

    by_state = {}
    idle = meta = meta_stuck = stalled = no_seeds = 0
    oldest_idle = 0
    examples = []
    for t in torrents:
        state = t.get("state") or "unknown"
        by_state[state] = by_state.get(state, 0) + 1
        speed = t.get("dlspeed") or 0
        active = t.get("time_active") or 0
        wanting = state in _QBIT_WANTING
        fetching_meta = state in _QBIT_META or (wanting and t.get("has_metadata") is False)
        if state == "stalledDL":
            stalled += 1
        if fetching_meta:
            meta += 1
            if active >= QBIT_STUCK_META_SECONDS:
                meta_stuck += 1
        if wanting and speed == 0:
            idle += 1
            oldest_idle = max(oldest_idle, active)
            if (t.get("num_seeds") or 0) == 0 and (t.get("num_complete") or 0) == 0:
                no_seeds += 1
            if len(examples) < 3:
                examples.append("%s/%s" % (state, (t.get("name") or "?")[:40]))

    S.replace(
        "media_qbit_torrents",
        "Torrents in qBittorrent by state",
        ["state"],
        [({"state": k}, v) for k, v in by_state.items()] or [({"state": "none"}, 0)],
    )
    S.put("media_qbit_torrents_total", "Torrents in qBittorrent", len(torrents))
    S.put("media_qbit_idle_wanting", "Torrents that want data but have download speed 0 (metadata, stalled, or dead)", idle)
    S.put("media_qbit_metadata", "Torrents still fetching metadata", meta)
    S.put("media_qbit_metadata_stuck", "Torrents fetching metadata for longer than QBIT_STUCK_META_SECONDS", meta_stuck)
    S.put("media_qbit_stalled", "Torrents in stalledDL", stalled)
    S.put("media_qbit_no_seeds", "Idle wanting torrents that currently see zero seeds", no_seeds)
    S.put("media_qbit_oldest_idle_seconds", "Longest time_active among idle wanting torrents", oldest_idle)

    prev = _qbit_prev
    if idle and not prev["idle"]:
        event("qbit_idle_downloads", count=idle, metadata=meta, stalled=stalled, examples="; ".join(examples))
    elif not idle and prev["idle"]:
        event("qbit_idle_cleared")
    if meta_stuck and not prev["meta_stuck"]:
        event("qbit_metadata_stuck", count=meta_stuck, examples="; ".join(examples))
    elif not meta_stuck and prev["meta_stuck"]:
        event("qbit_metadata_cleared")
    if not connected and prev["connected"]:
        event("qbit_disconnected", status=conn, dht=(info or {}).get("dht_nodes") or 0)
    elif connected and not prev["connected"]:
        event("qbit_connected", dht=(info or {}).get("dht_nodes") or 0)
    prev.update(idle=bool(idle), meta_stuck=bool(meta_stuck), connected=bool(connected))


# --------------------------------------------------------------------------- http server
def serve():
    from socketserver import ThreadingMixIn
    from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

    from prometheus_client import make_wsgi_app

    class Quiet(WSGIRequestHandler):
        def log_message(self, *a):
            pass

    class Threaded(ThreadingMixIn, WSGIServer):
        daemon_threads = True

    metrics_app = make_wsgi_app()

    def app(environ, start_response):
        if environ.get("PATH_INFO") == "/events":
            try:
                body, ctype = render_events(environ.get("QUERY_STRING", ""))
                code = "200 OK"
            except Exception as e:
                body, ctype, code = "bad request: %s\n" % e, "text/plain", "400 Bad Request"
            data = body.encode()
            start_response(code, [("Content-Type", ctype), ("Content-Length", str(len(data)))])
            return [data]
        return metrics_app(environ, start_response)

    srv = make_server("0.0.0.0", LISTEN_PORT, app, server_class=Threaded, handler_class=Quiet)
    threading.Thread(target=srv.serve_forever, name="http", daemon=True).start()


# --------------------------------------------------------------------------- main
def main():
    if not API_KEY:
        raise SystemExit("JELLYFIN_API_KEY is required")
    REGISTRY.register(StoreCollector())
    S.put("media_exporter_info", "Exporter build info", 1, {"funnel_host": FUNNEL_HOST})
    load_events()
    serve()
    event("exporter_started", events_loaded=len(EVENTS))
    log.info("listening on :%d, funnel host %s", LISTEN_PORT, FUNNEL_HOST)
    run_loop("external", 600, probe_external, 30)
    run_loop("ingress", 300, poll_ingress, 45)
    run_loop("netcheck", 300, poll_netcheck, 60)
    run_loop("sessions", 15, poll_sessions)
    run_loop("jellyfin_health", 15, poll_jellyfin_health, 1)
    run_loop("network", 15, poll_network, 2)
    run_loop("ping", 30, poll_ping, 3)
    run_loop("tailscale", 30, poll_tailscale, 4)
    run_loop("containers", 30, poll_containers, 5)
    run_loop("qbittorrent", 30, poll_qbittorrent, 7)
    run_loop("logs", 10, poll_logs, 1)
    run_loop("funnel", 60, probe_funnel, 6)
    run_loop("throughput", 600, probe_throughput, 90)
    run_loop("playback", 300, probe_playback, 20)
    run_loop("upload", 3600, probe_upload, 150)
    while True:
        time.sleep(3600)


if __name__ == "__main__":
    main()
