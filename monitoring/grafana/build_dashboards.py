#!/usr/bin/env python3
"""Generate the three provisioned Grafana dashboards (dashboards as code).

    python3 build_dashboards.py          # writes ./dashboards/*.json

Edit this file, re-run, copy the JSON to the server: Grafana reloads it within 30s.
"""
import json
import os

DS = {"type": "prometheus", "uid": "prometheus"}
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dashboards")

GREEN, YELLOW, RED, BLUE = "green", "yellow", "red", "blue"
OK_FAIL = [{"type": "value", "options": {"0": {"text": "FAIL", "color": "red", "index": 0},
                                         "1": {"text": "OK", "color": "green", "index": 1}}}]
YES_NO_BAD = [{"type": "value", "options": {"0": {"text": "no", "color": "green", "index": 0},
                                            "1": {"text": "YES", "color": "red", "index": 1}}}]
UP_DOWN = [{"type": "value", "options": {"0": {"text": "DOWN", "color": "red", "index": 0},
                                         "1": {"text": "UP", "color": "green", "index": 1}}}]


def steps(*pairs):
    """steps((None,'green'),(30,'yellow'),(60,'red'))"""
    return {"mode": "absolute", "steps": [{"color": c, "value": v} for v, c in pairs]}


def tgt(expr, legend="", ref="A", instant=False):
    t = {"datasource": DS, "expr": expr, "legendFormat": legend, "refId": ref}
    if instant:
        t["instant"] = True
        t["range"] = False
    return t


class Dash:
    def __init__(self, uid, title, description, tags):
        self.uid, self.title, self.description, self.tags = uid, title, description, tags
        self.panels = []
        self.x = 0
        self.y = 0
        self.rowh = 0
        self.next_id = 1

    def _place(self, w, h):
        if self.x + w > 24:
            self.x = 0
            self.y += self.rowh
            self.rowh = 0
        pos = {"x": self.x, "y": self.y, "w": w, "h": h}
        self.x += w
        self.rowh = max(self.rowh, h)
        return pos

    def newline(self):
        if self.x:
            self.x = 0
            self.y += self.rowh
            self.rowh = 0

    def _add(self, p):
        p["id"] = self.next_id
        self.next_id += 1
        self.panels.append(p)

    def row(self, title):
        self.newline()
        self._add({"type": "row", "title": title, "collapsed": False,
                   "gridPos": {"x": 0, "y": self.y, "w": 24, "h": 1}, "panels": []})
        self.y += 1

    def text(self, md, w=24, h=4):
        self._add({"type": "text", "title": "", "gridPos": self._place(w, h),
                   "options": {"mode": "markdown", "content": md}})

    def stat(self, title, expr, w=4, h=4, unit="short", th=None, mappings=None, desc="", legend="",
             text_mode="auto", no_value="0", decimals=None, color_mode="background"):
        d = {"unit": unit, "thresholds": th or steps((None, GREEN)), "mappings": mappings or [],
             "color": {"mode": "thresholds"}, "noValue": no_value}
        if decimals is not None:
            d["decimals"] = decimals
        self._add({"type": "stat", "title": title, "description": desc, "datasource": DS,
                   "gridPos": self._place(w, h), "targets": [tgt(expr, legend, instant=True)],
                   "fieldConfig": {"defaults": d, "overrides": []},
                   "options": {"reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
                               "colorMode": color_mode, "graphMode": "none", "textMode": text_mode,
                               "justifyMode": "center"}})

    def ts(self, title, targets, w=12, h=8, unit="short", desc="", th=None, stack=False, minv=None, maxv=None,
           th_line=True, fill=10, decimals=None, overrides=None):
        d = {"unit": unit, "color": {"mode": "palette-classic"},
             "custom": {"lineWidth": 1, "fillOpacity": fill, "showPoints": "never", "spanNulls": False,
                        "stacking": {"mode": "normal" if stack else "none", "group": "A"},
                        "thresholdsStyle": {"mode": "dashed" if (th and th_line) else "off"}},
             "thresholds": th or steps((None, GREEN))}
        if minv is not None:
            d["min"] = minv
        if maxv is not None:
            d["max"] = maxv
        if decimals is not None:
            d["decimals"] = decimals
        self._add({"type": "timeseries", "title": title, "description": desc, "datasource": DS,
                   "gridPos": self._place(w, h), "targets": targets,
                   "fieldConfig": {"defaults": d, "overrides": overrides or []},
                   "options": {"legend": {"displayMode": "list", "placement": "bottom", "showLegend": True},
                               "tooltip": {"mode": "multi", "sort": "desc"}}})

    def timeline(self, title, targets, w=12, h=6, mappings=None, desc="", th=None):
        self._add({"type": "state-timeline", "title": title, "description": desc, "datasource": DS,
                   "gridPos": self._place(w, h), "targets": targets,
                   "fieldConfig": {"defaults": {"mappings": mappings or OK_FAIL,
                                                "color": {"mode": "thresholds"},
                                                "thresholds": th or steps((None, RED), (1, GREEN)),
                                                "custom": {"fillOpacity": 80, "lineWidth": 0}},
                                   "overrides": []},
                   "options": {"showValue": "never", "mergeValues": True, "rowHeight": 0.8,
                               "legend": {"showLegend": True, "displayMode": "list", "placement": "bottom"},
                               "tooltip": {"mode": "multi"}}})

    def bargauge(self, title, expr, legend, w=12, h=6, unit="short", desc="", th=None):
        self._add({"type": "bargauge", "title": title, "description": desc, "datasource": DS,
                   "gridPos": self._place(w, h), "targets": [tgt(expr, legend, instant=True)],
                   "fieldConfig": {"defaults": {"unit": unit, "min": 0, "thresholds": th or steps((None, GREEN)),
                                                "color": {"mode": "thresholds"}, "noValue": "none"},
                                   "overrides": []},
                   "options": {"reduceOptions": {"calcs": ["lastNotNull"]}, "orientation": "horizontal",
                               "displayMode": "gradient", "showUnfilled": True}})

    def build(self, time_from="now-6h"):
        return {"uid": self.uid, "title": self.title, "description": self.description, "tags": self.tags,
                "timezone": "browser", "schemaVersion": 39, "version": 1, "editable": False,
                "graphTooltip": 1, "refresh": "30s", "time": {"from": time_from, "to": "now"},
                "annotations": {"list": [{
                    "name": "Alerts firing", "enable": False, "iconColor": "rgba(255, 96, 96, 0.7)", "datasource": DS,
                    "expr": 'ALERTS{alertstate="firing",severity=~"critical|warning"} unless (ALERTS{alertstate="firing",severity=~"critical|warning"} offset 2m)',
                    "titleFormat": "{{alertname}}", "textFormat": "{{summary}}", "step": "120s"}]},
                "templating": {"list": []}, "links": [
                    {"title": "Streaming experience", "type": "link", "url": "/d/streaming-experience", "icon": "dashboard"},
                    {"title": "Funnel & network", "type": "link", "url": "/d/funnel-network", "icon": "dashboard"},
                    {"title": "Server health", "type": "link", "url": "/d/server-health", "icon": "dashboard"}],
                "panels": self.panels}


# ======================================================================================
# 1. Streaming experience
# ======================================================================================
def streaming():
    d = Dash("streaming-experience", "1. Streaming experience",
             "What viewers actually feel: live streams, stalls, transcode health, disk reads.",
             ["media", "jellyfin"])
    d.text("**Is anyone having a bad time right now?** Top row = the answer in one glance. Toggle *Alerts firing* in the top bar "
           "to mark when an alert started. *Stalled* = the player's position stopped moving while not paused (buffering). "
           "*Check-in age* = how long since the player last phoned home (a lost connection shows up here first).", h=3)
    d.stat("Streams now", "media_sessions_playing_total", w=3, th=steps((None, BLUE)), color_mode="value")
    d.stat("Remote streams", "media_remote_sessions", w=3, th=steps((None, BLUE)), color_mode="value",
           desc="Sessions not on the home LAN (Funnel, Tailscale, other).")
    d.stat("Transcodes", 'sum(media_sessions_active{method="Transcode"})', w=3, th=steps((None, BLUE), (3, YELLOW), (5, RED)),
           color_mode="value")
    d.stat("Longest stall now", "max(media_session_stalled_seconds)", w=3, unit="s",
           th=steps((None, GREEN), (30, YELLOW), (60, RED)))
    d.stat("Jellyfin", "media_jellyfin_up", w=3, mappings=UP_DOWN, th=steps((None, RED), (1, GREEN)))
    d.stat("GPU transcode test", "media_gpu_probe_success", w=3, mappings=OK_FAIL, th=steps((None, RED), (1, GREEN)),
           desc="Forced GPU HLS transcode every 5 minutes.")
    d.stat("Transcode speed", "media_gpu_probe_speed_x", w=3, unit="x", decimals=1,
           th=steps((None, RED), (1.2, YELLOW), (2, GREEN)), desc="Media seconds produced per wall second. Below 1x playback cannot keep up.")
    d.stat("Disk read", "media_direct_read_mbytes_per_second", w=3, unit="MBs", decimals=0,
           th=steps((None, RED), (30, YELLOW), (80, GREEN)))

    d.row("Who is watching")
    d.ts("Streams by play method and network", [tgt("sum by (method, network) (media_sessions_active)", "{{method}} / {{network}}")],
         w=12, stack=True, desc="Transcode = server re-encodes (uses GPU and more upload headroom). network: lan / funnel_proxy (Funnel) / tailscale / remote.")
    d.ts("Stream bitrate per viewer", [tgt("media_session_bitrate_bps / 1e6", "{{user}} on {{device}} ({{method}}, {{network}})")],
         w=12, unit="Mbits", desc="How much each stream needs. Remote ones must fit in the upload link.")

    d.row("Is playback stuck?")
    d.ts("Stalled seconds per viewer", [tgt("media_session_stalled_seconds", "{{user}} on {{device}} ({{network}})")],
         w=12, unit="s", th=steps((None, GREEN), (30, YELLOW), (60, RED)), minv=0,
         desc="Position frozen while not paused. Over 30 s counts as a stall episode; over 60 s alerts.")
    d.ts("Player check-in age", [tgt("media_session_checkin_age_seconds", "{{user}} on {{device}} ({{network}})")],
         w=12, unit="s", th=steps((None, GREEN), (90, YELLOW), (180, RED)), minv=0,
         desc="Seconds since the player last reported progress. Climbing means the client lost its connection.")
    d.bargauge("Stall episodes in the selected period",
               "sum by (user, device, network) (increase(media_stall_events_total[$__range]))",
               "{{user}} on {{device}} ({{network}})", w=12, th=steps((None, GREEN), (1, YELLOW), (5, RED)),
               desc="Who has been affected, and how often, in the time range at the top right.")
    d.ts("Cut-off connections (from Jellyfin's log)",
         [tgt('increase(media_jellyfin_log_events_total{event="progress_cutoff"}[15m])', "progress reports cut off"),
          tgt('increase(media_jellyfin_log_events_total{event="websocket_error"}[15m])', "websocket errors", "B"),
          tgt('increase(media_jellyfin_log_events_total{event="websocket_lost"}[15m])', "websockets lost", "C")],
         w=12, desc="Per 15 minutes. Mid-request cut-offs are what a flaky remote connection looks like server-side.")

    d.row("Server-side playback health (probe results)")
    d.ts("GPU transcode: time to first segment", [tgt("media_gpu_probe_first_segment_seconds", "first segment")],
         w=8, unit="s", th=steps((None, GREEN), (10, RED)), minv=0,
         desc="Forced transcode of a small movie every 5 minutes. Long = viewers wait before playback starts.")
    d.ts("GPU transcode speed vs realtime", [tgt("media_gpu_probe_speed_x", "x realtime")],
         w=8, unit="x", th=steps((None, RED), (1.2, GREEN)), minv=0,
         desc="Below the dashed line transcodes cannot keep up with playback.")
    d.ts("Disk read throughput (20 MB random read)", [tgt("media_direct_read_mbytes_per_second", "MB/s")],
         w=8, unit="MBs", th=steps((None, RED), (30, GREEN)), minv=0)
    d.ts("Jellyfin API latency", [tgt("media_jellyfin_api_seconds", "GET /Sessions"), tgt("media_jellyfin_health_seconds", "GET /health", "B")],
         w=8, unit="s", minv=0)
    d.ts("FFmpeg exits", [tgt('increase(media_jellyfin_log_events_total{event="ffmpeg_exit_abnormal"}[15m])', "abnormal exit codes", "A"),
                          tgt('increase(media_jellyfin_log_events_total{event="ffmpeg_exit_normal"}[15m])', "normal (0)", "B")],
         w=8, desc="Per 15 minutes. Abnormal exit codes mean a transcode died unexpectedly.")
    d.ts("Errors and warnings in Jellyfin's log",
         [tgt('increase(media_jellyfin_log_events_total{event="error_total"}[15m])', "errors", "A"),
          tgt('increase(media_jellyfin_log_events_total{event="warning_total"}[15m])', "warnings", "B")], w=8)
    return d


# ======================================================================================
# 2. Funnel & network
# ======================================================================================
def funnel():
    d = Dash("funnel-network", "2. Funnel & network",
             "Can people reach the server, and is the internet path good enough to stream?",
             ["media", "tailscale", "funnel"])
    d.text("**Probes run from the server against its own public Funnel URL, over IPv4 and IPv6 separately** "
           "(1-minute small page, 10-minute multi-MB read). Because they use the same Tailscale ingress and the same upload "
           "link remote viewers use, they catch problems local checks cannot. *Throughput below ~6-10 Mbps means a 1080p "
           "remote stream will buffer, however fast the server is.*", h=3)
    d.stat("Funnel IPv4", 'media_funnel_probe_success{family="ipv4"}', w=3, mappings=OK_FAIL, th=steps((None, RED), (1, GREEN)))
    d.stat("Funnel IPv6", 'media_funnel_probe_success{family="ipv6"}', w=3, mappings=OK_FAIL, th=steps((None, RED), (1, GREEN)))
    d.stat("Funnel switched on", "media_tailscale_funnel_enabled", w=3, mappings=[{"type": "value", "options": {
        "0": {"text": "OFF", "color": "red", "index": 0}, "1": {"text": "ON", "color": "green", "index": 1}}}],
        th=steps((None, RED), (1, GREEN)))
    d.stat("Tailscale", "media_tailscale_up", w=3, mappings=UP_DOWN, th=steps((None, RED), (1, GREEN)))
    d.stat("Home relay", "media_tailscale_home_relay_info", w=3, legend="{{relay}}", text_mode="name",
           th=steps((None, BLUE)), color_mode="value", desc="Tailscale DERP region. Changes cause brief connection resets.")
    d.stat("Funnel speed (v4)", 'media_funnel_throughput_mbps{family="ipv4"}', w=3, unit="Mbits", decimals=1,
           th=steps((None, RED), (3, YELLOW), (8, GREEN)))
    d.stat("Upload capacity", "media_uplink_capacity_mbps", w=3, unit="Mbits", decimals=0, th=steps((None, BLUE)),
           color_mode="value", desc="Best of the last 6 hourly tests.")
    d.stat("Upload in use", "100 * media_uplink_mbps / media_uplink_capacity_mbps", w=3, unit="percent", decimals=0,
           th=steps((None, GREEN), (60, YELLOW), (85, RED)))

    d.row("Public reachability (what remote users hit)")
    d.timeline("Funnel probe success", [tgt("media_funnel_probe_success", "{{family}}")], w=12, h=5,
               desc="One row per IP family. Red = that probe failed.")
    d.ts("Funnel response time", [tgt("media_funnel_probe_ttfb_seconds", "first byte, {{family}}"),
                                  tgt("media_funnel_probe_total_seconds", "full small page, {{family}}", "B")],
         w=12, h=5, unit="s", th=steps((None, GREEN), (3, RED)), minv=0,
         desc="Time to load a 741 KB page asset through the public URL (includes DNS, connect and TLS).")
    d.ts("Funnel throughput (multi-MB read via the public URL)",
         [tgt("media_funnel_throughput_mbps", "{{family}}")],
         w=12, unit="Mbits", th=steps((None, RED), (3, YELLOW), (8, GREEN)), minv=0,
         desc="The server reads 6 MB of a movie through its own public Funnel URL every 10 minutes (skipped while a remote "
              "viewer is streaming). This is the closest measurement of the path remote viewers get. One connection.")
    d.ts("Seen from outside (check-host.net)", [tgt("100 * media_external_probe_success_ratio", "% of outside locations that loaded the URL", "A"),
                                                tgt("media_external_probe_median_seconds", "median response (s)", "B"),
                                                tgt("media_external_probe_max_seconds", "slowest response (s)", "C")],
         w=12, minv=0, th=steps((None, RED), (50, YELLOW), (100, GREEN)),
         desc="Every 10 minutes a free public service fetches your public URL from about 5 places worldwide. "
              "The server's own probes cannot see this view.")
    d.ts("Connect and TLS time", [tgt("media_funnel_probe_connect_seconds", "TCP connect, {{family}}"),
                                  tgt("media_funnel_probe_tls_seconds", "TLS, {{family}}", "B")],
         w=12, unit="s", minv=0)
    d.ts("Funnel probe failures by stage", [tgt("increase(media_funnel_probe_failures_total[15m])", "{{family}} / {{stage}}")],
         w=12, desc="Per 15 minutes. Stage tells where it broke: dns, connect, tls, http, timeout, read, http_status.")
    d.ts("Tailscale relay changes and warnings",
         [tgt("increase(media_tailscale_relay_changes_total[15m])", "home relay changes per 15 min", "A"),
          tgt("media_tailscale_health_warnings", "health warnings", "B")], w=12,
         desc="Every home-relay change can interrupt remote streams: Funnel traffic reaches this server THROUGH the home relay.")

    d.row("How Funnel traffic reaches the server (relay vs direct)")
    d.stat("Ingress path", "min(media_tailscale_ingress_direct)", w=4, h=5, no_value="unknown",
           mappings=[{"type": "value", "options": {"0": {"text": "VIA RELAY", "color": "red", "index": 0},
                                                   "1": {"text": "DIRECT", "color": "green", "index": 1}}}],
           th=steps((None, RED), (1, GREEN)),
           desc="Tailscale's Funnel ingress servers reach this machine either directly (fast, stable) or through a shared DERP "
                "relay (rate-limited, interrupted whenever the home relay flips). Opening UDP on the router fixes it.")
    d.ts("Funnel ingress ping", [tgt("media_tailscale_ingress_ping_ms", "{{peer}}")], w=10, h=5, unit="ms", minv=0,
         desc="Round trip from this server to the Funnel ingress nodes.")
    d.ts("Latency to the closest relays", [tgt("media_tailscale_derp_latency_ms", "region {{region}}")], w=10, h=5, unit="ms", minv=0,
         desc="Region 1 = nyc, region 21 = tor. When the two lines sit on top of each other, Tailscale keeps flipping between them.")
    d.ts("Relay latency tie", [tgt("media_tailscale_derp_top2_gap_ms", "gap between two closest")], w=8, h=5, unit="ms", minv=0,
         th=steps((None, RED), (5, GREEN)),
         desc="Under about 5 ms the home relay choice is a coin flip.")
    d.ts("Router port mapping", [tgt("media_tailscale_nat_portmap", "UPnP / NAT-PMP available"),
                                 tgt("media_tailscale_udp_ok", "UDP works", "B")], w=8, h=5, minv=0, maxv=1)

    d.row("Upload link (the buffering ceiling)")
    d.ts("Upload now vs measured capacity vs remote demand",
         [tgt("media_uplink_mbps", "uploading now", "A"),
          tgt("media_uplink_capacity_mbps", "measured capacity", "B"),
          tgt("media_remote_demand_bps / 1e6", "remote streams need", "C")],
         w=12, unit="Mbits", minv=0,
         desc="If 'remote streams need' approaches 'measured capacity', someone will buffer.")
    d.ts("Hourly upload capacity tests", [tgt("media_uplink_test_mbps", "test result")], w=6, unit="Mbits", minv=0,
         desc="4 parallel uploads to Cloudflare, skipped while the link is busy.")
    d.ts("Download rate", [tgt("media_downlink_mbps", "downloading now")], w=6, unit="Mbits", minv=0)
    d.ts("Round-trip time", [tgt("media_ping_rtt_ms", "{{target}}")], w=12, unit="ms", minv=0,
         desc="gateway = your router. 1.1.1.1 = the internet.")
    d.ts("Packet loss", [tgt("100 * media_ping_loss_ratio", "{{target}}")], w=12, unit="percent", minv=0,
         th=steps((None, GREEN), (2, YELLOW), (5, RED)),
         desc="Loss to the router points at the house; loss only to 1.1.1.1 points at the ISP.")
    return d


# ======================================================================================
# 3. Server health
# ======================================================================================
def server():
    d = Dash("server-health", "3. Server health",
             "CPU, RAM per container, media disk, GPU, free space and drive health.",
             ["media", "node"])
    free = lambda mp: 'node_filesystem_avail_bytes{mountpoint="%s"} / node_filesystem_size_bytes{mountpoint="%s"} * 100' % (mp, mp)
    d.text("**Is the machine itself coping?** Media lives on two pooled 8 TB spinning drives (`/mnt/media`), so *disk latency and busy %* are "
           "the numbers to watch when playback is slow while the network is fine. Container RAM includes everything "
           "inside the container (Jellyfin's number includes its ffmpeg processes).", h=3)
    d.stat("Free: media pool", free("/mnt/media"), w=3, unit="percent", decimals=0, th=steps((None, RED), (5, YELLOW), (10, GREEN)))
    d.stat("Free: system SSD", free("/"), w=3, unit="percent", decimals=0, th=steps((None, RED), (5, YELLOW), (10, GREEN)))
    d.stat("RAM available", "100 * node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes", w=3, unit="percent", decimals=0,
           th=steps((None, RED), (8, YELLOW), (20, GREEN)))
    d.stat("CPU busy", '100 * (1 - avg(rate(node_cpu_seconds_total{mode="idle"}[2m])))', w=3, unit="percent", decimals=0,
           th=steps((None, GREEN), (70, YELLOW), (90, RED)))
    d.stat("GPU busy", "100 * nvidia_smi_utilization_gpu_ratio", w=3, unit="percent", decimals=0, th=steps((None, GREEN), (90, YELLOW)))
    d.stat("GPU temp", "nvidia_smi_temperature_gpu", w=3, unit="celsius", decimals=0, th=steps((None, GREEN), (75, YELLOW), (85, RED)))
    d.stat("Media drives", 'min(smartctl_device_smart_status{device=~"sd[a-z]"})', w=3,
           mappings=[{"type": "value", "options": {"0": {"text": "FAILING", "color": "red", "index": 0},
                                                   "1": {"text": "healthy", "color": "green", "index": 1}}}],
           th=steps((None, RED), (1, GREEN)), desc="Worst SMART overall health across the 8 TB media drives.")
    d.stat("Max HDD temp", 'max(smartctl_device_temperature{device=~"sd[a-z]",temperature_type="current"})', w=3, unit="celsius", decimals=0,
           th=steps((None, GREEN), (50, YELLOW), (55, RED)))

    d.row("CPU and memory")
    d.ts("CPU by mode", [tgt('100 * sum by (mode) (rate(node_cpu_seconds_total{mode!="idle"}[2m])) / scalar(count(node_cpu_seconds_total{mode="idle"}))', "{{mode}}")],
         w=8, unit="percent", stack=True, minv=0, maxv=100,
         desc="iowait = CPU waiting on the disk (slow media disk shows here).")
    d.ts("RAM", [tgt("node_memory_MemTotal_bytes - node_memory_MemAvailable_bytes", "in use by programs", "A"),
                 tgt("node_memory_Cached_bytes + node_memory_Buffers_bytes", "file cache (reclaimable)", "B")],
         w=8, unit="bytes", stack=True, minv=0,
         desc="File cache grows to use free RAM; that is normal and speeds up playback.")
    d.ts("RAM per container", [tgt('topk(10, container_memory_working_set_bytes{name!=""})', "{{name}}")],
         w=8, unit="bytes", minv=0)
    d.ts("CPU per container (100% = one core)", [tgt('topk(8, 100 * rate(container_cpu_usage_seconds_total{name!=""}[2m]))', "{{name}}")],
         w=12, unit="percent", minv=0)
    d.ts("Load average", [tgt("node_load1", "1 min"), tgt("node_load5", "5 min", "B"), tgt("node_load15", "15 min", "C")], w=12, minv=0)

    d.row("Media disks (sda, sdb) and storage")
    d.ts("Disk busy %", [tgt('100 * rate(node_disk_io_time_seconds_total{device=~"sd[a-z]"}[2m])', "{{device}} busy")],
         w=8, unit="percent", th=steps((None, GREEN), (80, YELLOW), (95, RED)), minv=0, maxv=100,
         desc="Near 100% for long = the drive cannot serve more; playback will stutter.")
    d.ts("Disk latency", [tgt('rate(node_disk_read_time_seconds_total{device=~"sd[a-z]"}[2m]) / (rate(node_disk_reads_completed_total{device=~"sd[a-z]"}[2m]) > 0)', "{{device}} read"),
                          tgt('rate(node_disk_write_time_seconds_total{device=~"sd[a-z]"}[2m]) / (rate(node_disk_writes_completed_total{device=~"sd[a-z]"}[2m]) > 0)', "{{device}} write", "B")],
         w=8, unit="s", th=steps((None, GREEN), (0.05, YELLOW), (0.15, RED)), minv=0,
         desc="Average time per read/write request. A spinning disk is normally 5-20 ms.")
    d.ts("Disk throughput", [tgt('rate(node_disk_read_bytes_total{device=~"sd[a-z]"}[2m])', "{{device}} read"),
                             tgt('rate(node_disk_written_bytes_total{device=~"sd[a-z]"}[2m])', "{{device}} write", "B")],
         w=8, unit="Bps", minv=0)
    d.ts("Free space", [tgt('node_filesystem_avail_bytes{mountpoint=~"/|/mnt/media|/mnt/storage1|/mnt/storage2"}', "{{mountpoint}}")],
         w=12, unit="bytes", minv=0)
    d.ts("Drive temperatures", [tgt('smartctl_device_temperature{temperature_type="current"}', "{{device}}")],
         w=12, unit="celsius", th=steps((None, GREEN), (55, RED)))

    d.row("GPU (GTX 1060)")
    d.ts("GPU, video encoder and memory use", [tgt("100 * nvidia_smi_utilization_gpu_ratio", "GPU", "A"),
                                               tgt("100 * nvidia_smi_utilization_encoder_ratio", "video encoder", "B"),
                                               tgt("100 * nvidia_smi_utilization_decoder_ratio", "video decoder", "C"),
                                               tgt("100 * nvidia_smi_memory_used_bytes / nvidia_smi_memory_total_bytes", "memory", "D")],
         w=8, unit="percent", minv=0, maxv=100)
    d.ts("Encoder sessions and FPS", [tgt("nvidia_smi_encoder_stats_session_count", "encoder sessions", "A"),
                                      tgt("nvidia_smi_encoder_stats_average_fps", "average FPS", "B")], w=8, minv=0,
         desc="Each active transcode (and each probe) is one encoder session.")
    d.ts("GPU temperature and power", [tgt("nvidia_smi_temperature_gpu", "temperature (C)", "A"),
                                       tgt("nvidia_smi_power_draw_watts", "power (W)", "B")], w=8, minv=0)

    d.row("Downloads (qBittorrent)")
    d.text("**Idle / metadata** is the 'it says downloading but nothing arrives' case: the torrent wants data "
           "(downloading, stalled, or fetching metadata) and the download speed is 0. "
           "*Stuck metadata* means a magnet has been looking for the file list for more than 10 minutes.", h=3)
    d.stat("qBittorrent", "media_qbit_up", w=3, mappings=UP_DOWN, th=steps((None, RED), (1, GREEN)))
    d.stat("Swarm", "media_qbit_connected", w=3,
           mappings=[{"type": "value", "options": {"0": {"text": "OFFLINE", "color": "red", "index": 0},
                                                   "1": {"text": "connected", "color": "green", "index": 1}}}],
           th=steps((None, RED), (1, GREEN)), desc="BitTorrent session, not the Web UI.")
    d.stat("Download now", "media_qbit_download_bytes_per_second", w=3, unit="Bps", decimals=1,
           th=steps((None, BLUE)))
    d.stat("Upload now", "media_qbit_upload_bytes_per_second", w=3, unit="Bps", decimals=1,
           th=steps((None, BLUE)))
    d.stat("Idle wanting data", "media_qbit_idle_wanting", w=3,
           th=steps((None, GREEN), (1, YELLOW), (3, RED)),
           desc="Downloading / stalled / metadata torrents with speed 0.")
    d.stat("Stuck metadata", "media_qbit_metadata_stuck", w=3,
           th=steps((None, GREEN), (1, RED)),
           desc="Still fetching the torrent file list after 10 minutes.")
    d.stat("Stalled", "media_qbit_stalled", w=3, th=steps((None, GREEN), (1, YELLOW), (3, RED)))
    d.stat("No seeds", "media_qbit_no_seeds", w=3, th=steps((None, GREEN), (1, YELLOW)),
           desc="Idle torrents that currently see zero seeds.")
    d.ts("Download and upload speed",
         [tgt("media_qbit_download_bytes_per_second", "download"),
          tgt("media_qbit_upload_bytes_per_second", "upload", "B")],
         w=12, h=7, unit="Bps", minv=0,
         desc="What qBittorrent itself reports. Compare with the host download rate above if they disagree (VPN vs LAN).")
    d.ts("Torrents by state", [tgt("media_qbit_torrents", "{{state}}")],
         w=12, h=7, minv=0, stack=True,
         desc="metaDL / forcedMetaDL = fetching metadata. stalledDL = peers found but no pieces. downloading = actually moving.")
    d.ts("Idle, metadata and stalled",
         [tgt("media_qbit_idle_wanting", "idle wanting data"),
          tgt("media_qbit_metadata", "fetching metadata", "B"),
          tgt("media_qbit_metadata_stuck", "stuck metadata (>10 min)", "C"),
          tgt("media_qbit_stalled", "stalled", "D"),
          tgt("media_qbit_no_seeds", "no seeds", "E")],
         w=12, h=7, minv=0,
         desc="If these stay above 0 while download speed is 0, the grab is not actually loading.")
    d.ts("DHT nodes and oldest idle torrent",
         [tgt("media_qbit_dht_nodes", "DHT nodes"),
          tgt("media_qbit_oldest_idle_seconds", "oldest idle torrent (s)", "B")],
         w=12, h=6, minv=0,
         desc="DHT near 0 with idle torrents usually means the VPN path cannot talk to the swarm.")

    d.row("Monitoring itself")
    d.timeline("Scrape targets", [tgt("up", "{{job}}")], w=12, h=7, mappings=UP_DOWN)
    d.timeline("Containers running", [tgt("media_container_running", "{{name}}")], w=12, h=7, mappings=UP_DOWN)
    d.ts("Alert channels", [tgt("alert_relay_signal_ready", "Signal linked and ready", "A"),
                            tgt("alert_relay_signal_api_up", "Signal gateway reachable", "B")], w=8, h=6, minv=0, maxv=1)
    d.ts("Messages sent", [tgt("increase(alert_relay_messages_total[1h])", "{{channel}} {{result}}")], w=8, h=6,
         desc="Per hour.")
    d.ts("Container restarts (automatic)", [tgt("media_container_restart_count > 0", "{{name}}")], w=8, h=6, minv=0)
    return d


def main():
    os.makedirs(OUT, exist_ok=True)
    for fn, name in ((streaming, "streaming-experience"), (funnel, "funnel-network"), (server, "server-health")):
        path = os.path.join(OUT, name + ".json")
        with open(path, "w") as f:
            json.dump(fn().build(), f, indent=1)
            f.write("\n")
        print("wrote", path)


if __name__ == "__main__":
    main()
