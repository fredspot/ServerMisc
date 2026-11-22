"""IP allowlist storage and rules for the access gatekeeper.

Rules
- IPv4 is tracked per address, IPv6 per /64 (a home or phone network).
- IPv4-mapped IPv6 addresses (::ffff:1.2.3.4) are treated as IPv4.
- Private / loopback / Tailscale ranges are always allowed (LAN, hairpin NAT).
- Entries expire ttl_days after their last use (sliding). ttl_days NULL = permanent.
- A fixed entry expires on its original date. Watching does not extend it.
  Portal stays of 1, 5, and 10 days are fixed. 30 days stays sliding.
"""
import hashlib
import ipaddress
import json
import secrets
import sqlite3
import threading
import time

DEFAULT_TTL_DAYS = 30
PORTAL_ALLOW_DAYS = (1, 5, 10, 30)
FIXED_ALLOW_DAYS = (1, 5, 10)
TOUCH_INTERVAL = 60  # seconds between last_seen / expiry refreshes per entry
LINK_TTL_SECONDS = 600
MAX_PORTAL_IPS = 3
TOKEN_ALPHABET = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-")

ALWAYS_ALLOWED = [
    ipaddress.ip_network(n)
    for n in (
        "127.0.0.0/8",
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "100.64.0.0/10",
        "::1/128",
        "fc00::/7",
        "fe80::/10",
    )
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS allowed (
    ip_key    TEXT PRIMARY KEY,
    user      TEXT,
    label     TEXT,
    source    TEXT NOT NULL,           -- seed | portal | admin
    ttl_days  INTEGER,                 -- NULL = permanent
    fixed     INTEGER NOT NULL DEFAULT 0, -- 1 = do not slide expires on use
    created   INTEGER NOT NULL,
    last_seen INTEGER,
    expires   INTEGER                  -- NULL = permanent
);
CREATE INDEX IF NOT EXISTS allowed_user ON allowed(user);
CREATE TABLE IF NOT EXISTS audit (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    ts     INTEGER NOT NULL,
    event  TEXT NOT NULL,
    ip_key TEXT,
    user   TEXT,
    detail TEXT
);
CREATE INDEX IF NOT EXISTS audit_ts ON audit(ts);
CREATE TABLE IF NOT EXISTS links (
    token_hash TEXT PRIMARY KEY,
    user       TEXT NOT NULL,
    created    INTEGER NOT NULL,
    expires    INTEGER NOT NULL,
    allow_days INTEGER NOT NULL DEFAULT 30, -- how long the joined IP stays allowed
    used       INTEGER NOT NULL DEFAULT 0,
    used_ip    TEXT,
    used_at    INTEGER
);
CREATE INDEX IF NOT EXISTS links_user ON links(user);
CREATE TABLE IF NOT EXISTS totp (
    user      TEXT PRIMARY KEY,
    secret    TEXT NOT NULL,
    confirmed INTEGER NOT NULL DEFAULT 0,
    created   INTEGER NOT NULL
);
"""


class InvalidIP(ValueError):
    pass


def parse_ip(raw):
    """Parse an address from a header or CLI. Raises InvalidIP."""
    if raw is None:
        raise InvalidIP("empty")
    s = str(raw).strip().strip("[]")
    if "%" in s:  # IPv6 zone id
        s = s.split("%", 1)[0]
    if "/" in s:  # CIDR given (e.g. a stored v6 /64 key): use the network address
        try:
            net = ipaddress.ip_network(s, strict=False)
        except ValueError as e:
            raise InvalidIP(str(e))
        s = str(net.network_address)
    try:
        ip = ipaddress.ip_address(s)
    except ValueError as e:
        raise InvalidIP(str(e))
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip


def ip_key(raw):
    """Canonical allowlist key: IPv4 address, or IPv6 /64 network."""
    ip = parse_ip(raw)
    if ip.version == 6:
        return str(ipaddress.ip_network((int(ip) >> 64 << 64, 64)))
    return str(ip)


def is_always_allowed(raw):
    try:
        ip = parse_ip(raw)
    except InvalidIP:
        return False
    return any(ip in n for n in ALWAYS_ALLOWED if n.version == ip.version)


def hash_token(raw):
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def valid_token_shape(raw):
    return isinstance(raw, str) and 16 <= len(raw) <= 64 and set(raw) <= TOKEN_ALPHABET


def normalize_allow_days(value, default=DEFAULT_TTL_DAYS):
    """Portal choices only. Anything else becomes the default stay."""
    try:
        days = int(value)
    except (TypeError, ValueError):
        days = default
    if days not in PORTAL_ALLOW_DAYS:
        days = default if default in PORTAL_ALLOW_DAYS else DEFAULT_TTL_DAYS
    return days


class Store:
    def __init__(self, path, ttl_days=DEFAULT_TTL_DAYS, clock=time.time):
        self.path = path
        self.ttl_days = ttl_days
        self.clock = clock
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)
        self._ensure_columns()
        self._cache = {}  # ip_key -> (expires or None)
        self._last_seen = {}  # ip_key -> last touch time (in memory, throttle)
        self._version = None
        self._reload(force=True)

    # ---- cache -----------------------------------------------------------
    def _reload(self, force=False):
        v = self.db.execute("PRAGMA data_version").fetchone()[0]
        if not force and v == self._version:
            return
        self._version = v
        self._cache = {
            r["ip_key"]: r["expires"]
            for r in self.db.execute("SELECT ip_key, expires FROM allowed")
        }

    def _now(self):
        return int(self.clock())

    def _ensure_columns(self):
        """Add columns introduced after the first deploy. CREATE TABLE does not alter an existing database."""
        allowed = {row[1] for row in self.db.execute("PRAGMA table_info(allowed)")}
        if "fixed" not in allowed:
            self.db.execute("ALTER TABLE allowed ADD COLUMN fixed INTEGER NOT NULL DEFAULT 0")
        links = {row[1] for row in self.db.execute("PRAGMA table_info(links)")}
        if "allow_days" not in links:
            self.db.execute("ALTER TABLE links ADD COLUMN allow_days INTEGER NOT NULL DEFAULT 30")

    # ---- check -----------------------------------------------------------
    def check(self, raw):
        """Return ('lan'|'allowed'|'denied'|'invalid', key_or_None)."""
        try:
            parse_ip(raw)
        except InvalidIP:
            return "invalid", None
        if is_always_allowed(raw):
            return "lan", None
        key = ip_key(raw)
        now = self._now()
        with self.lock:
            # data_version only changes when ANOTHER connection (the CLI) writes.
            self._reload()
            if key in self._cache:
                exp = self._cache[key]
                if exp is None or exp > now:
                    self._touch(key, now)
                    return "allowed", key
            return "denied", key

    def _touch(self, key, now):
        if now - self._last_seen.get(key, 0) < TOUCH_INTERVAL:
            return
        self._last_seen[key] = now
        row = self.db.execute(
            "SELECT ttl_days, fixed FROM allowed WHERE ip_key=?", (key,)
        ).fetchone()
        if row is None:
            return
        if row["fixed"]:
            self.db.execute("UPDATE allowed SET last_seen=? WHERE ip_key=?", (now, key))
            return
        exp = None if row["ttl_days"] is None else now + row["ttl_days"] * 86400
        self.db.execute(
            "UPDATE allowed SET last_seen=?, expires=? WHERE ip_key=?", (now, exp, key)
        )
        # Our own writes never change this connection's data_version, so the
        # cache is updated directly; only the CLI's writes trigger a reload.
        self._cache[key] = exp

    # ---- changes ---------------------------------------------------------
    def add(self, raw, user=None, source="admin", label=None, ttl_days="default", fixed=None, detail=None):
        key = ip_key(raw)
        now = self._now()
        if ttl_days == "default":
            ttl_days = self.ttl_days
        if ttl_days is None:
            fixed = 0
            exp = None
        else:
            ttl_days = int(ttl_days)
            if fixed is None:
                fixed = 1 if ttl_days in FIXED_ALLOW_DAYS else 0
            fixed = 1 if fixed else 0
            exp = now + ttl_days * 86400
        with self.lock:
            self.db.execute(
                """INSERT INTO allowed(ip_key,user,label,source,ttl_days,fixed,created,last_seen,expires)
                   VALUES(?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(ip_key) DO UPDATE SET
                     user=COALESCE(excluded.user, allowed.user),
                     label=COALESCE(excluded.label, allowed.label),
                     ttl_days=excluded.ttl_days, fixed=excluded.fixed,
                     expires=excluded.expires, last_seen=excluded.last_seen""",
                (key, user, label, source, ttl_days, fixed, now, now, exp),
            )
            self._audit("ip_added", key, user, detail or source)
            self._reload(force=True)
        return key

    def revoke_ip(self, raw):
        key = ip_key(raw)
        with self.lock:
            n = self.db.execute("DELETE FROM allowed WHERE ip_key=?", (key,)).rowcount
            if n:
                self._audit("ip_revoked", key, None, None)
            self._reload(force=True)
        return n

    def revoke_user(self, user):
        with self.lock:
            keys = [r["ip_key"] for r in self.db.execute("SELECT ip_key FROM allowed WHERE user=?", (user,))]
            self.db.execute("DELETE FROM allowed WHERE user=?", (user,))
            self.db.execute("DELETE FROM links WHERE user=?", (user,))
            self.db.execute("DELETE FROM totp WHERE user=?", (user,))
            self._audit("user_revoked", None, user, "%d entries" % len(keys))
            self._reload(force=True)
        return len(keys)

    def purge_expired(self):
        now = self._now()
        with self.lock:
            rows = self.db.execute(
                "SELECT ip_key,user FROM allowed WHERE expires IS NOT NULL AND expires<=?", (now,)
            ).fetchall()
            for r in rows:
                self._audit("ip_expired", r["ip_key"], r["user"], None)
            self.db.execute("DELETE FROM allowed WHERE expires IS NOT NULL AND expires<=?", (now,))
            self.db.execute("DELETE FROM links WHERE (used=0 AND expires<=?) OR (used=1 AND created<=?)", (now, now - 30 * 86400))
            self._reload(force=True)
        return len(rows)

    # ---- one-time links --------------------------------------------------
    def issue_link(self, user, ttl=LINK_TTL_SECONDS, allow_days=None):
        raw = secrets.token_urlsafe(16)
        now = self._now()
        allow_days = normalize_allow_days(self.ttl_days if allow_days is None else allow_days, self.ttl_days)
        with self.lock:
            self.db.execute(
                "UPDATE links SET used=1, used_ip='superseded' WHERE user=? AND used=0", (user,)
            )
            self.db.execute(
                "INSERT INTO links(token_hash,user,created,expires,allow_days,used) VALUES(?,?,?,?,?,0)",
                (hash_token(raw), user, now, now + int(ttl), allow_days),
            )
            self._audit("link_issued", None, user, "ttl=%ss allow_days=%s" % (ttl, allow_days))
        return raw

    def consume_link(self, raw, ip):
        """Use a one-time link. Returns (result, ip_key_or_None, user_or_None).

        result: ok | lan | invalid | used | expired | bad_shape
        """
        if not valid_token_shape(raw):
            return "bad_shape", None, None
        h = hash_token(raw)
        now = self._now()
        with self.lock:
            cur = self.db.execute(
                "UPDATE links SET used=1, used_ip=?, used_at=? WHERE token_hash=? AND used=0 AND expires>?",
                (str(ip), now, h, now),
            )
            if cur.rowcount != 1:
                row = self.db.execute("SELECT * FROM links WHERE token_hash=?", (h,)).fetchone()
                if row is None:
                    return "invalid", None, None
                if row["used"]:
                    return "used", None, row["user"]
                return "expired", None, row["user"]
            link = self.db.execute("SELECT user, allow_days FROM links WHERE token_hash=?", (h,)).fetchone()
            user = link["user"]
            if is_always_allowed(ip):
                self._audit("join_lan", None, user, str(ip))
                return "lan", None, user
            key = self.add_portal_ip(ip, user, ttl_days=link["allow_days"])
            return "ok", key, user

    def add_portal_ip(self, raw, user, max_ips=MAX_PORTAL_IPS, ttl_days="default"):
        """Allow this IP as a portal entry. At most max_ips portal IPs per user."""
        key = ip_key(raw)
        with self.lock:
            rows = self.db.execute(
                "SELECT ip_key FROM allowed WHERE user=? AND source='portal' ORDER BY COALESCE(last_seen, created) ASC",
                (user,),
            ).fetchall()
            keys = [r["ip_key"] for r in rows]
            if key not in keys:
                while len(keys) >= max_ips:
                    old = keys.pop(0)
                    self.db.execute("DELETE FROM allowed WHERE ip_key=?", (old,))
                    self._audit("ip_replaced", old, user, "portal cap %d" % max_ips)
                    self._reload(force=True)
            return self.add(raw, user=user, source="portal", label="portal", ttl_days=ttl_days, detail="portal")

    def list_links(self, user=None, unused_only=False):
        now = self._now()
        with self.lock:
            q = "SELECT user, created, expires, used, used_ip FROM links"
            args = []
            where = []
            if user:
                where.append("user=?")
                args.append(user)
            if unused_only:
                where.append("used=0 AND expires>?")
                args.append(now)
            if where:
                q += " WHERE " + " AND ".join(where)
            q += " ORDER BY created DESC"
            return [dict(r) for r in self.db.execute(q, args)]

    # ---- TOTP ------------------------------------------------------------
    def totp_get(self, user):
        with self.lock:
            row = self.db.execute("SELECT * FROM totp WHERE user=?", (user,)).fetchone()
        return dict(row) if row else None

    def totp_set(self, user, secret, confirmed=0):
        with self.lock:
            self.db.execute(
                """INSERT INTO totp(user,secret,confirmed,created) VALUES(?,?,?,?)
                   ON CONFLICT(user) DO UPDATE SET secret=excluded.secret, confirmed=excluded.confirmed""",
                (user, secret, int(confirmed), self._now()),
            )
            self._audit("totp_set", None, user, "confirmed=%s" % int(confirmed))

    def totp_confirm(self, user):
        with self.lock:
            self.db.execute("UPDATE totp SET confirmed=1 WHERE user=?", (user,))
            self._audit("totp_confirmed", None, user, None)

    def totp_reset(self, user):
        with self.lock:
            n = self.db.execute("DELETE FROM totp WHERE user=?", (user,)).rowcount
            if n:
                self._audit("totp_reset", None, user, None)
        return n

    def import_seeds(self, entries, ttl_days="default"):
        """entries: [{"ip": "1.2.3.4" | "2001:db8::/64", "users": ["a","b"]}]"""
        n = 0
        for e in entries:
            users = sorted(e.get("users") or [])
            self.add(
                e["ip"],
                user=",".join(users) if users else None,
                source="seed",
                label="seed",
                ttl_days=ttl_days,
                detail="seed",
            )
            n += 1
        return n

    # ---- reading ---------------------------------------------------------
    def list(self, user=None):
        with self.lock:
            if user:
                q = self.db.execute("SELECT * FROM allowed WHERE user LIKE ? ORDER BY user, ip_key", ("%" + user + "%",))
            else:
                q = self.db.execute("SELECT * FROM allowed ORDER BY source, user, ip_key")
            return [dict(r) for r in q]

    def stats(self):
        now = self._now()
        with self.lock:
            by_source = {
                r["source"]: r["n"]
                for r in self.db.execute("SELECT source, COUNT(*) n FROM allowed GROUP BY source")
            }
            soon = self.db.execute(
                "SELECT COUNT(*) FROM allowed WHERE expires IS NOT NULL AND expires BETWEEN ? AND ?",
                (now, now + 7 * 86400),
            ).fetchone()[0]
        return {"by_source": by_source, "expiring_7d": soon}

    def audit_log(self, limit=50):
        with self.lock:
            return [dict(r) for r in self.db.execute("SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,))]

    def _audit(self, event, key, user, detail):
        self.db.execute(
            "INSERT INTO audit(ts,event,ip_key,user,detail) VALUES(?,?,?,?,?)",
            (self._now(), event, key, user, detail),
        )
        # keep the table bounded
        self.db.execute("DELETE FROM audit WHERE id < (SELECT MAX(id) FROM audit) - 20000")
