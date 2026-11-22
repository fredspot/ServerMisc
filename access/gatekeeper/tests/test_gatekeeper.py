import http.client
import os
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

import server  # noqa: E402
from store import InvalidIP, Store, ip_key, is_always_allowed  # noqa: E402


class Clock:
    def __init__(self):
        self.t = 1_800_000_000

    def __call__(self):
        return self.t

    def days(self, n):
        self.t += n * 86400


class KeyTests(unittest.TestCase):
    def test_ipv4_unchanged(self):
        self.assertEqual(ip_key("203.0.113.7"), "203.0.113.7")

    def test_ipv6_grouped_by_64(self):
        a = ip_key("2607:fa49:1234:5678:aaaa:bbbb:cccc:dddd")
        b = ip_key("2607:fa49:1234:5678::1")
        self.assertEqual(a, b)
        self.assertEqual(a, "2607:fa49:1234:5678::/64")
        self.assertNotEqual(a, ip_key("2607:fa49:1234:5679::1"))

    def test_v4_mapped_is_v4(self):
        self.assertEqual(ip_key("::ffff:203.0.113.7"), "203.0.113.7")

    def test_cidr_key_roundtrip(self):
        self.assertEqual(ip_key("2607:fa49:1234:5678::/64"), "2607:fa49:1234:5678::/64")

    def test_invalid(self):
        for bad in ("", "nope", "999.1.1.1", None):
            with self.assertRaises(InvalidIP):
                ip_key(bad)

    def test_always_allowed(self):
        for ok in ("192.168.1.56", "127.0.0.1", "100.95.86.64", "172.18.0.1", "10.1.2.3", "::1", "fd7a:115c:a1e0::1"):
            self.assertTrue(is_always_allowed(ok), ok)
        for no in ("23.233.251.71", "8.8.8.8", "2607:fa49::1", "100.128.0.1", "172.32.0.1"):
            self.assertFalse(is_always_allowed(no), no)


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "t.db")
        self.clock = Clock()
        self.st = Store(self.path, ttl_days=30, clock=self.clock)

    def tearDown(self):
        self.dir.cleanup()

    def test_denied_by_default(self):
        self.assertEqual(self.st.check("203.0.113.7")[0], "denied")

    def test_add_then_allowed_then_expires(self):
        self.st.add("203.0.113.7", user="anna", source="portal")
        self.assertEqual(self.st.check("203.0.113.7")[0], "allowed")
        self.clock.days(29)
        self.assertEqual(self.st.check("203.0.113.7")[0], "allowed")  # touch renews
        self.clock.days(29)
        self.assertEqual(self.st.check("203.0.113.7")[0], "allowed")  # still renewed
        self.clock.days(31)
        self.assertEqual(self.st.check("203.0.113.7")[0], "denied")

    def test_fixed_stay_does_not_renew(self):
        self.st.add("203.0.113.7", user="anna", ttl_days=1)
        self.assertEqual(self.st.list()[0]["fixed"], 1)
        self.clock.t += 12 * 3600
        self.assertEqual(self.st.check("203.0.113.7")[0], "allowed")
        self.clock.t += 13 * 3600
        self.assertEqual(self.st.check("203.0.113.7")[0], "denied")

    def test_unused_entry_expires_without_renewal(self):
        self.st.add("203.0.113.7", user="anna")
        self.clock.days(31)
        self.assertEqual(self.st.check("203.0.113.7")[0], "denied")
        self.assertEqual(self.st.purge_expired(), 1)
        self.assertEqual(self.st.list(), [])

    def test_ipv6_any_address_in_64(self):
        self.st.add("2607:fa49:1234:5678::1", user="anna")
        self.assertEqual(self.st.check("2607:fa49:1234:5678:1111:2222:3333:4444")[0], "allowed")
        self.assertEqual(self.st.check("2607:fa49:1234:9999::1")[0], "denied")

    def test_permanent_entry(self):
        self.st.add("203.0.113.9", user="me", ttl_days=None)
        self.clock.days(3650)
        self.assertEqual(self.st.check("203.0.113.9")[0], "allowed")

    def test_revoke_ip_and_user(self):
        self.st.add("203.0.113.1", user="anna")
        self.st.add("203.0.113.2", user="anna")
        self.st.add("203.0.113.3", user="bob")
        self.assertEqual(self.st.revoke_ip("203.0.113.1"), 1)
        self.assertEqual(self.st.check("203.0.113.1")[0], "denied")
        self.assertEqual(self.st.revoke_user("anna"), 1)
        self.assertEqual(self.st.check("203.0.113.2")[0], "denied")
        self.assertEqual(self.st.check("203.0.113.3")[0], "allowed")

    def test_lan_always_allowed_and_invalid_denied(self):
        self.assertEqual(self.st.check("192.168.1.56")[0], "lan")
        self.assertEqual(self.st.check("garbage")[0], "invalid")

    def test_changes_from_another_connection_are_seen(self):
        other = Store(self.path, ttl_days=30, clock=self.clock)  # like the CLI
        self.assertEqual(self.st.check("203.0.113.7")[0], "denied")
        other.add("203.0.113.7", user="cli")
        self.assertEqual(self.st.check("203.0.113.7")[0], "allowed")
        other.revoke_ip("203.0.113.7")
        self.assertEqual(self.st.check("203.0.113.7")[0], "denied")

    def test_import_seeds(self):
        n = self.st.import_seeds([
            {"ip": "203.0.113.5", "users": ["a", "b"]},
            {"ip": "2607:fa49:1:2::/64", "users": ["c"]},
        ])
        self.assertEqual(n, 2)
        self.assertEqual(self.st.check("2607:fa49:1:2::99")[0], "allowed")
        rows = {r["ip_key"]: r for r in self.st.list()}
        self.assertEqual(rows["203.0.113.5"]["user"], "a,b")
        self.assertEqual(rows["203.0.113.5"]["source"], "seed")

    def test_audit_records_changes(self):
        self.st.add("203.0.113.7", user="anna")
        self.st.revoke_ip("203.0.113.7")
        events = [r["event"] for r in self.st.audit_log()]
        self.assertEqual(events[:2], ["ip_revoked", "ip_added"])


class ServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.TemporaryDirectory()
        server.STORE = Store(os.path.join(cls.dir.name, "s.db"), ttl_days=30)
        server.STORE.add("203.0.113.7", user="anna")
        cls.srv = server.serve(server.InternalHandler, 0)
        cls.port = cls.srv.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.dir.cleanup()

    def get(self, path, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request("GET", path, headers=headers or {})
        r = c.getresponse()
        body = r.read()
        c.close()
        return r.status, body

    def test_allowed_ip_gets_200(self):
        self.assertEqual(self.get("/check", {"X-Forwarded-For": "203.0.113.7"})[0], 200)

    def test_unknown_ip_gets_403(self):
        self.assertEqual(self.get("/check", {"X-Forwarded-For": "198.51.100.9"})[0], 403)

    def test_spoofed_xff_cannot_borrow_an_allowed_ip(self):
        # An attacker sends X-Forwarded-For: <allowed ip>. Caddy replaces the
        # header with the real peer, so the gatekeeper sees [attacker]. If a
        # proxy chain ever APPENDS the real peer, the right-most entry wins.
        status, _ = self.get("/check", {"X-Forwarded-For": "203.0.113.7, 198.51.100.9"})
        self.assertEqual(status, 403)

    def test_lan_allowed(self):
        self.assertEqual(self.get("/check", {"X-Forwarded-For": "192.168.1.56"})[0], 200)

    def test_garbage_header_denied(self):
        self.assertEqual(self.get("/check", {"X-Forwarded-For": "not-an-ip"})[0], 403)

    def test_unknown_path_404(self):
        self.assertEqual(self.get("/nope")[0], 404)

    def test_metrics_render(self):
        text = server.render_metrics()
        self.assertIn('gatekeeper_checks_total{result="denied"}', text)
        self.assertIn("gatekeeper_up 1", text)


if __name__ == "__main__":
    unittest.main()
