"""Portal login, rate limits, Jellyfin auth, join handling."""
import json
import os
import secrets
import sys
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import parse_qs

import pages
import totp as totp_mod
from store import normalize_allow_days

JELLYFIN_URL = os.environ.get("JELLYFIN_URL", "http://host.docker.internal:8096").rstrip("/")
ALERT_RELAY = os.environ.get("ALERT_RELAY_URL", "http://alert-relay:8080").rstrip("/")
TOTP_REQUIRED = os.environ.get("TOTP_REQUIRED", "0") == "1"
LINK_TTL = int(os.environ.get("LINK_TTL", "600"))

# result -> count
COUNTERS = {
    "login_ok": 0,
    "login_fail": 0,
    "login_locked": 0,
    "login_totp": 0,
    "link_issued": 0,
    "join_ok": 0,
    "join_fail": 0,
    "rate_limited": 0,
}
LOCK = threading.Lock()

# Pending TOTP enrolment after a successful login: session_id -> {user, secret, exp, token}
ENROL = {}
ENROL_LOCK = threading.Lock()


class RateLimit:
    """Sliding-window failures with a lockout. In memory; resets on restart."""

    def __init__(self, window=600, max_fails=5, lockout=900):
        self.window = window
        self.max_fails = max_fails
        self.lockout = lockout
        self.fails = {}
        self.locked_until = {}
        self.lock = threading.Lock()

    def blocked(self, key, now=None):
        now = time.time() if now is None else now
        with self.lock:
            until = self.locked_until.get(key, 0)
            if until > now:
                return True
            self.fails[key] = [t for t in self.fails.get(key, []) if now - t < self.window]
            return False

    def hit(self, key, now=None):
        now = time.time() if now is None else now
        with self.lock:
            times = [t for t in self.fails.get(key, []) if now - t < self.window]
            times.append(now)
            self.fails[key] = times
            if len(times) >= self.max_fails:
                self.locked_until[key] = now + self.lockout

    def clear(self, key):
        with self.lock:
            self.fails.pop(key, None)
            self.locked_until.pop(key, None)


IP_LIMIT = RateLimit(window=600, max_fails=12, lockout=900)
USER_LIMIT = RateLimit(window=600, max_fails=5, lockout=900)
JOIN_LIMIT = RateLimit(window=60, max_fails=30, lockout=300)


def bump(name):
    with LOCK:
        COUNTERS[name] = COUNTERS.get(name, 0) + 1


def notify(title, text, severity="info"):
    def _send():
        try:
            payload = json.dumps({"title": title, "text": text, "severity": severity}).encode()
            req = urllib.request.Request(
                ALERT_RELAY + "/notify",
                data=payload,
                method="POST",
                headers={"Content-Type": "application/json"},
            )
            urllib.request.urlopen(req, timeout=8).read()
        except Exception as e:
            print("notify failed: %s" % e, file=sys.stderr, flush=True)

    threading.Thread(target=_send, daemon=True).start()


def jellyfin_auth(username, password):
    """Check a Jellyfin username/password. Never keeps the token.

    Returns dict: ok, name, admin, disabled, error
    """
    device = "access-portal-" + secrets.token_hex(8)
    body = json.dumps({"Username": username, "Pw": password}).encode()
    auth_header = (
        'MediaBrowser Client="AccessPortal", Device="Access Portal", DeviceId="%s", Version="1.0.0"'
        % device
    )
    req = urllib.request.Request(
        JELLYFIN_URL + "/Users/AuthenticateByName",
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": auth_header,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            data = json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            return {"ok": False, "error": "bad_credentials"}
        return {"ok": False, "error": "jellyfin_http_%s" % e.code}
    except Exception:
        return {"ok": False, "error": "jellyfin_unreachable"}

    token = data.get("AccessToken")
    user = data.get("User") or {}
    policy = user.get("Policy") or {}
    # Drop the session immediately so the device list stays clean.
    if token:
        try:
            logout = urllib.request.Request(
                JELLYFIN_URL + "/Sessions/Logout",
                method="POST",
                headers={"Authorization": 'MediaBrowser Token="%s"' % token},
            )
            urllib.request.urlopen(logout, timeout=5).read()
        except Exception:
            pass
    return {
        "ok": True,
        "name": user.get("Name") or username,
        "admin": bool(policy.get("IsAdministrator")),
        "disabled": bool(policy.get("IsDisabled")),
        "error": None,
    }


# Tests replace this.
authenticate = jellyfin_auth


def parse_form(handler):
    n = int(handler.headers.get("Content-Length") or 0)
    if n > 4096:
        return None
    raw = handler.rfile.read(n) if n else b""
    parsed = parse_qs(raw.decode("utf-8", "replace"), keep_blank_values=True)
    return {k: (v[0] if v else "") for k, v in parsed.items()}


def _portal_page(path):
    """Funnel may pass /access/... or strip the prefix to /..."""
    if path.startswith("/access"):
        path = path[len("/access") :] or "/"
    return path


def handle_access_get(handler, store, path):
    path = _portal_page(path)
    if path in ("/", ""):
        return 200, pages.login()
    if path == "/howto":
        return 200, pages.howto()
    if path == "/faq":
        return 200, pages.faq()
    if path == "/totp":
        return 303, pages.login()
    return 404, pages.generic_error("Not found.")


def handle_access_post(handler, store, path, ip):
    form = parse_form(handler)
    if form is None:
        bump("rate_limited")
        return 413, pages.generic_error("Request too large.")

    path = _portal_page(path)
    if path not in ("/", ""):
        return 404, pages.generic_error("Not found.")

    username = (form.get("username") or "").strip()[:64]
    password = (form.get("password") or "")[:256]
    code = (form.get("totp") or "").strip()

    if IP_LIMIT.blocked(ip) or (username and USER_LIMIT.blocked(username.lower())):
        bump("login_locked")
        return 429, pages.login("Too many attempts. Try again in 15 minutes.", username=username)

    if not username or not password:
        bump("login_fail")
        return 401, pages.login("Enter your username and password.")

    result = authenticate(username, password)
    if not result.get("ok"):
        IP_LIMIT.hit(ip)
        if username:
            USER_LIMIT.hit(username.lower())
        bump("login_fail")
        if result.get("error") == "jellyfin_unreachable":
            return 503, pages.login("The login service is unreachable. Try again in a minute.")
        return 401, pages.login("Username or password is wrong.", username=username)

    if result.get("disabled"):
        bump("login_fail")
        return 401, pages.login("Username or password is wrong.", username=username)

    user = result["name"]
    IP_LIMIT.clear(ip)
    USER_LIMIT.clear(username.lower())
    days = normalize_allow_days(form.get("days"))
    token = store.issue_link(user, ttl=LINK_TTL, allow_days=days)
    bump("login_ok")
    bump("link_issued")
    notify("Portal: link issued", "%s signed in and got a one-time access link for %s days." % (user, days))
    return 200, pages.issued(user, token, days=days)


def _start_enrol(store, user, token=None, issue_link=True):
    if token is None and issue_link:
        token = store.issue_link(user, ttl=LINK_TTL)
        bump("link_issued")
    secret = totp_mod.new_secret()
    sid = secrets.token_urlsafe(16)
    with ENROL_LOCK:
        ENROL[sid] = {"user": user, "secret": secret, "token": token, "exp": time.time() + 600}
    uri = totp_mod.otpauth_uri(user, secret)
    return (
        200,
        pages.issued(user, token or "", totp_svg=totp_mod.qr_svg(uri), totp_uri=uri),
        {"Set-Cookie": "enrol=%s; Max-Age=600; Path=/access; HttpOnly; Secure; SameSite=Lax" % sid},
    )


def handle_totp_post(handler, store, ip):
    cookie = handler.headers.get("Cookie") or ""
    sid = ""
    for part in cookie.split(";"):
        k, _, v = part.strip().partition("=")
        if k == "enrol":
            sid = v
    with ENROL_LOCK:
        rec = ENROL.get(sid)
        if rec and rec["exp"] < time.time():
            ENROL.pop(sid, None)
            rec = None
    if not rec:
        return 400, pages.generic_error("That setup session expired. Sign in again to get a new link.")
    form = parse_form(handler)
    if form is None or not totp_mod.verify(rec["secret"], (form.get("totp") or "").strip()):
        return 401, pages.generic_error("That code was wrong. Sign in again and retry the authenticator setup.")
    store.totp_set(rec["user"], rec["secret"], confirmed=1)
    with ENROL_LOCK:
        ENROL.pop(sid, None)
    notify("Portal: authenticator added", "%s enrolled an authenticator app." % rec["user"])
    token = rec.get("token") or store.issue_link(rec["user"], ttl=LINK_TTL)
    return 200, pages.issued(rec["user"], token, totp_just_enrolled=True)


def handle_join(store, token, ip):
    if JOIN_LIMIT.blocked(ip):
        bump("rate_limited")
        return 429, pages.join_fail()
    result, key, user = store.consume_link(token, ip)
    if result == "ok":
        bump("join_ok")
        entry = {}
        for row in store.list():
            if row["ip_key"] == key:
                entry = row
                break
        days = entry.get("ttl_days") or 30
        notify("Portal: IP added", "%s added %s for %s days from a one-time link." % (user, key, days))
        return 200, pages.join_ok(user, key, days=days, fixed=bool(entry.get("fixed")))
    if result == "lan":
        bump("join_ok")
        return 200, pages.join_ok(user, key, already_lan=True)
    JOIN_LIMIT.hit(ip)
    bump("join_fail")
    return 404, pages.join_fail()
