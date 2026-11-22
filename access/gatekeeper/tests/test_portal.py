import http.client
import os
import sys
import tempfile
import time
import unittest
import urllib.parse

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

import portal  # noqa: E402
import server  # noqa: E402
import totp as totp_mod  # noqa: E402
from store import Store, hash_token  # noqa: E402


class Clock:
    def __init__(self):
        self.t = 1_800_000_000

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


class TotpTests(unittest.TestCase):
    def test_roundtrip(self):
        secret = totp_mod.new_secret()
        code = totp_mod.totp(secret, now=1_800_000_000)
        self.assertTrue(totp_mod.verify(secret, code, now=1_800_000_000))
        self.assertFalse(totp_mod.verify(secret, "000000", now=1_800_000_000))
        self.assertFalse(totp_mod.verify(secret, "abcdef", now=1_800_000_000))

    def test_window(self):
        secret = totp_mod.new_secret()
        code = totp_mod.totp(secret, now=1_800_000_030)
        self.assertTrue(totp_mod.verify(secret, code, now=1_800_000_000, window=1))


class LinkTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.clock = Clock()
        self.st = Store(os.path.join(self.dir.name, "t.db"), ttl_days=30, clock=self.clock)

    def tearDown(self):
        self.dir.cleanup()

    def test_issue_and_consume(self):
        raw = self.st.issue_link("anna")
        with open(self.path_db(), "rb") as fh:
            self.assertNotIn(raw.encode(), fh.read())
        self.assertTrue(hash_token(raw))
        res, key, user = self.st.consume_link(raw, "203.0.113.7")
        self.assertEqual((res, user, key), ("ok", "anna", "203.0.113.7"))
        self.assertEqual(self.st.check("203.0.113.7")[0], "allowed")

    def path_db(self):
        return self.st.path

    def test_token_not_stored_raw(self):
        raw = self.st.issue_link("anna")
        blob = open(self.st.path, "rb").read()
        self.assertNotIn(raw.encode(), blob)

    def test_one_use(self):
        raw = self.st.issue_link("anna")
        self.assertEqual(self.st.consume_link(raw, "203.0.113.7")[0], "ok")
        self.assertEqual(self.st.consume_link(raw, "203.0.113.8")[0], "used")
        self.assertEqual(self.st.check("203.0.113.8")[0], "denied")

    def test_expiry(self):
        raw = self.st.issue_link("anna", ttl=60)
        self.clock.advance(61)
        self.assertEqual(self.st.consume_link(raw, "203.0.113.7")[0], "expired")

    def test_new_link_supersedes_old(self):
        a = self.st.issue_link("anna")
        b = self.st.issue_link("anna")
        self.assertEqual(self.st.consume_link(a, "203.0.113.7")[0], "used")
        self.assertEqual(self.st.consume_link(b, "203.0.113.7")[0], "ok")

    def test_bad_shape_is_invalid(self):
        self.assertEqual(self.st.consume_link("../etc/passwd", "1.2.3.4")[0], "bad_shape")
        self.assertEqual(self.st.consume_link("short", "1.2.3.4")[0], "bad_shape")

    def test_unknown_token(self):
        self.assertEqual(self.st.consume_link("A" * 22, "1.2.3.4")[0], "invalid")

    def test_lan_does_not_add_entry(self):
        raw = self.st.issue_link("anna")
        res, key, user = self.st.consume_link(raw, "192.168.1.56")
        self.assertEqual(res, "lan")
        self.assertIsNone(key)
        self.assertEqual(self.st.list(), [])

    def test_portal_cap_replaces_oldest(self):
        self.st.add_portal_ip("203.0.113.1", "anna")
        self.clock.advance(10)
        self.st.add_portal_ip("203.0.113.2", "anna")
        self.clock.advance(10)
        self.st.add_portal_ip("203.0.113.3", "anna")
        self.clock.advance(10)
        self.st.add_portal_ip("203.0.113.4", "anna")
        keys = {r["ip_key"] for r in self.st.list() if r["source"] == "portal"}
        self.assertEqual(keys, {"203.0.113.2", "203.0.113.3", "203.0.113.4"})
        self.assertEqual(self.st.check("203.0.113.1")[0], "denied")

    def test_seed_ips_do_not_count_toward_cap(self):
        self.st.add("198.51.100.1", user="anna", source="seed")
        self.st.add("198.51.100.2", user="anna", source="seed")
        self.st.add("198.51.100.3", user="anna", source="seed")
        self.st.add_portal_ip("203.0.113.1", "anna")
        self.st.add_portal_ip("203.0.113.2", "anna")
        self.st.add_portal_ip("203.0.113.3", "anna")
        self.assertEqual(len(self.st.list("anna")), 6)

    def test_revoke_user_clears_links_and_totp(self):
        self.st.issue_link("anna")
        self.st.totp_set("anna", "SECRET", confirmed=1)
        self.st.add_portal_ip("203.0.113.7", "anna")
        self.st.revoke_user("anna")
        self.assertEqual(self.st.list_links("anna", unused_only=True), [])
        self.assertIsNone(self.st.totp_get("anna"))
        self.assertEqual(self.st.list("anna"), [])


class PortalHttpTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        server.STORE = Store(os.path.join(self.dir.name, "s.db"), ttl_days=30)
        portal.IP_LIMIT = portal.RateLimit(window=600, max_fails=5, lockout=900)
        portal.USER_LIMIT = portal.RateLimit(window=600, max_fails=5, lockout=900)
        portal.JOIN_LIMIT = portal.RateLimit(window=60, max_fails=30, lockout=300)
        portal.COUNTERS = {k: 0 for k in portal.COUNTERS}
        portal.ENROL.clear()
        portal.notify = lambda *a, **k: None
        self.auth = {"ok": True, "name": "anna", "admin": False, "disabled": False, "error": None}
        portal.authenticate = lambda u, p: self.auth if (u == "anna" and p == "secret") else {"ok": False, "error": "bad_credentials"}
        self.srv = server.serve(server.InternalHandler, 0)
        self.port = self.srv.server_address[1]

    def tearDown(self):
        self.srv.shutdown()
        self.dir.cleanup()

    def req(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        h = {"X-Forwarded-For": "198.51.100.9"}
        h.update(headers or {})
        if body is not None:
            h.setdefault("Content-Type", "application/x-www-form-urlencoded")
        c.request(method, path, body=body, headers=h)
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, data, r

    def test_login_page(self):
        status, body, _ = self.req("GET", "/access")
        self.assertEqual(status, 200)
        self.assertIn(b"Jellyfin", body)

    def test_howto_and_faq(self):
        self.assertEqual(self.req("GET", "/access/howto")[0], 200)
        self.assertEqual(self.req("GET", "/access/faq")[0], 200)

    def test_bad_password(self):
        status, body, _ = self.req("POST", "/access", urllib.parse.urlencode({"username": "anna", "password": "nope"}))
        self.assertEqual(status, 401)
        self.assertIn(b"wrong", body)

    def test_admin_can_get_a_link(self):
        self.auth["admin"] = True
        status, body, _ = self.req("POST", "/access", urllib.parse.urlencode({"username": "anna", "password": "secret"}))
        self.assertEqual(status, 200)
        self.assertIn(b"/join/", body)

    def test_login_issues_link_and_join_allows_ip(self):
        status, body, _ = self.req("POST", "/access", urllib.parse.urlencode({"username": "anna", "password": "secret"}))
        self.assertEqual(status, 200)
        self.assertIn(b"/join/", body)
        text = body.decode()
        token = text.split("/join/")[1].split('"')[0].split("<")[0]
        status, body, _ = self.req("GET", "/join/" + token, headers={"X-Forwarded-For": "203.0.113.77"})
        self.assertEqual(status, 200)
        self.assertIn(b"You are in", body)
        self.assertEqual(server.STORE.check("203.0.113.77")[0], "allowed")

    def test_join_spoofed_xff_uses_rightmost(self):
        raw = server.STORE.issue_link("anna")
        # attacker sends allowed-looking left value; right-most is the real peer
        status, _, _ = self.req(
            "GET",
            "/join/" + raw,
            headers={"X-Forwarded-For": "8.8.8.8, 198.51.100.44"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(server.STORE.check("198.51.100.44")[0], "allowed")
        self.assertEqual(server.STORE.check("8.8.8.8")[0], "denied")

    def test_invalid_join_looks_generic(self):
        status, body, _ = self.req("GET", "/join/" + ("A" * 22))
        self.assertEqual(status, 404)
        self.assertIn(b"not valid", body)

    def test_rate_limit_username(self):
        form = urllib.parse.urlencode({"username": "anna", "password": "nope"})
        for _ in range(5):
            self.req("POST", "/access", form)
        status, body, _ = self.req("POST", "/access", form)
        self.assertEqual(status, 429)
        self.assertIn(b"Too many", body)

    def test_login_page_offers_stay_lengths(self):
        status, body, _ = self.req("GET", "/access")
        self.assertEqual(status, 200)
        self.assertIn(b'name="days" value="1"', body)
        self.assertIn(b'name="days" value="5"', body)
        self.assertIn(b'name="days" value="10"', body)
        self.assertIn(b'name="days" value="30" checked', body)

    def test_short_stay_is_fixed_and_unknown_days_stay_thirty(self):
        status, body, _ = self.req(
            "POST",
            "/access",
            urllib.parse.urlencode({"username": "anna", "password": "secret", "days": "5"}),
        )
        self.assertEqual(status, 200)
        self.assertIn(b"5 days from the moment", body)
        token = body.decode().split("/join/")[1].split('"')[0].split("<")[0]
        status, body, _ = self.req("GET", "/join/" + token, headers={"X-Forwarded-For": "203.0.113.77"})
        self.assertEqual(status, 200)
        self.assertIn(b"5 days from the moment", body)
        row = next(r for r in server.STORE.list() if r["ip_key"] == "203.0.113.77")
        self.assertEqual((row["ttl_days"], row["fixed"]), (5, 1))

        status, body, _ = self.req(
            "POST",
            "/access",
            urllib.parse.urlencode({"username": "anna", "password": "secret", "days": "99"}),
        )
        token = body.decode().split("/join/")[1].split('"')[0].split("<")[0]
        self.req("GET", "/join/" + token, headers={"X-Forwarded-For": "203.0.113.78"})
        row = next(r for r in server.STORE.list() if r["ip_key"] == "203.0.113.78")
        self.assertEqual((row["ttl_days"], row["fixed"]), (30, 0))

    def test_login_page_has_no_authenticator_card(self):
        status, body, _ = self.req("POST", "/access", urllib.parse.urlencode({"username": "anna", "password": "secret"}))
        self.assertEqual(status, 200)
        self.assertIn(b"/join/", body)
        self.assertNotIn(b"authenticator", body.lower())
        self.assertNotIn(b"otpauth://", body)


if __name__ == "__main__":
    unittest.main()
