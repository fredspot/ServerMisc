"""Unit and HTTP integration tests for dune-seats (stdlib unittest)."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import server  # noqa: E402


EXPECTED_NAMES = [
    "Julia",
    "Stella",
    "Fred",
    "Jia Bao",
    "Min",
    "Julien",
    "Amelie",
    "Steven",
    "Camille",
    "Xuan-Lan",
    "William C.",
    "Mink",
    "Victor G",
    "Josephine G",
    "Francis G",
    "Zoe",
    "Pat Burn",
    "Bo",
    "Chloe",
    "John",
    "Gehau",
    "Annie",
    "Jin",
    "Sweet",
    "PC",
]


def _request(
    url: str,
    method: str = "GET",
    payload: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], dict | str]:
    req_headers = dict(headers or {})
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req) as resp:
            raw = resp.read().decode("utf-8")
            ctype = resp.headers.get("Content-Type", "")
            body = json.loads(raw) if "application/json" in ctype else raw
            return resp.status, dict(resp.headers), body
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8")
        try:
            body = json.loads(raw)
        except json.JSONDecodeError:
            body = raw
        return err.code, dict(err.headers), body


class DuneSeatsTests(unittest.TestCase):
    def test_default_layout_and_full_roster(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = server.SeatStore(Path(tmp))
            state = store.get_public_state()

            self.assertEqual([a["name"] for a in state["attendees"]], EXPECTED_NAMES)
            row_e = next(r for r in state["theater_rows"] if r["row"] == "E")
            self.assertTrue(row_e["aisle_after"])
            self.assertEqual(row_e["wheelchair_cols"], [4, 5, 30, 31])
            self.assertEqual(row_e["companion_cols"], [6, 29])

            owned = state["owned_seats"]
            self.assertEqual(len(owned), 25)
            f_ids = [s["id"] for s in owned if s["row"] == "F"]
            g_ids = [s["id"] for s in owned if s["row"] == "G"]
            j_ids = [s["id"] for s in owned if s["row"] == "J"]
            self.assertEqual(f_ids, ["F19", "F18", "F17", "F16", "F15"])
            self.assertEqual(g_ids, ["G16", "G15", "G14", "G13", "G12"])
            self.assertEqual(j_ids, [f"J{n}" for n in range(24, 9, -1)])
            cols_by_id = {s["id"]: s["col"] for s in owned}
            self.assertEqual(cols_by_id["F16"], 19)
            self.assertEqual(cols_by_id["G16"], 19)
            self.assertEqual(cols_by_id["F15"], 20)
            self.assertEqual(cols_by_id["G15"], 20)

    def test_assign_swap_unassign_and_undo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = server.SeatStore(Path(tmp))
            s1 = store.assign("att_3", "F17")  # Fred -> F17
            self.assertEqual(s1["assignments"], {"F17": "att_3"})

            # Self-assign is a no-op
            s1_noop = store.assign("att_3", "F17")
            self.assertEqual(s1_noop["version"], s1["version"])

            # Move seated attendee to empty seat clears previous seat
            s1_move = store.assign("att_3", "F16")
            self.assertEqual(s1_move["assignments"], {"F16": "att_3"})

            s2 = store.assign("att_1", "F18")  # Julia -> F18
            self.assertEqual(s2["assignments"], {"F16": "att_3", "F18": "att_1"})

            # Dragging Fred onto Julia's seat swaps them
            s3 = store.assign("att_3", "F18")
            self.assertEqual(s3["assignments"], {"F18": "att_3", "F16": "att_1"})

            # Dragging unassigned Stella (att_2) onto F18 moves Fred back to unassigned
            s4 = store.assign("att_2", "F18")
            self.assertEqual(s4["assignments"], {"F18": "att_2", "F16": "att_1"})

            # Undo restores swap state and reports what was undone
            s5 = store.undo()
            self.assertEqual(s5["assignments"], {"F18": "att_3", "F16": "att_1"})
            self.assertIn("Undid:", s5["last_action"])

            # Guarded unassign with mismatched attendee/seat is a no-op
            s5_guard = store.unassign(attendee_id="att_1", seat_id="F18")
            self.assertEqual(s5_guard["assignments"], {"F18": "att_3", "F16": "att_1"})

            # Matching attendee+seat unassign succeeds
            s6 = store.unassign(attendee_id="att_3", seat_id="F18")
            self.assertEqual(s6["assignments"], {"F16": "att_1"})

            # Unassign by attendee_id alone
            s6b = store.unassign(attendee_id="att_1")
            self.assertEqual(s6b["assignments"], {})

            # Clear & undo
            store.assign("att_1", "F16")
            s7 = store.clear_assignments()
            self.assertEqual(s7["assignments"], {})
            s8 = store.undo()
            self.assertEqual(s8["assignments"], {"F16": "att_1"})

    def test_shift_row_j_boundaries_persistence_and_bool_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            store = server.SeatStore(tmp_path)
            store.assign("att_3", "J18")
            store.assign("att_1", "F19")

            with self.assertRaises(ValueError):
                store.shift_row_j(True)  # type: ignore[arg-type]
            with self.assertRaises(ValueError):
                store.shift_row_j(0)
            with self.assertRaises(ValueError):
                store.shift_row_j(2)

            shifted = store.shift_row_j(-1)
            self.assertEqual(shifted["j_start_col"], 10)
            self.assertEqual(shifted["assignments"], {"J19": "att_3", "F19": "att_1"})

            reloaded = server.SeatStore(tmp_path).get_public_state()
            self.assertEqual(reloaded["j_start_col"], 10)
            self.assertEqual(reloaded["assignments"], {"J19": "att_3", "F19": "att_1"})

            # Clamp at left boundary (col 0)
            for _ in range(15):
                cur = store.shift_row_j(-1)
            self.assertEqual(cur["j_start_col"], 0)
            v_edge = cur["version"]
            self.assertEqual(store.shift_row_j(-1)["version"], v_edge)

    def test_corrupt_json_backup_and_seq_collision_prevention(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_file = tmp_path / "seating.json"
            state_file.write_text("{corrupt truncated json", encoding="utf-8")

            store = server.SeatStore(tmp_path)
            self.assertEqual(len(store.get_public_state()["attendees"]), 25)
            backups = list(tmp_path.glob("seating.json.corrupt.*"))
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_text(encoding="utf-8"), "{corrupt truncated json")

            # Simulate state file missing next_attendee_seq after att_1 deletion while att_25 exists
            raw = json.loads(state_file.read_text(encoding="utf-8"))
            raw["attendees"] = [a for a in raw["attendees"] if a["id"] != "att_1"]
            raw.pop("next_attendee_seq", None)
            state_file.write_text(json.dumps(raw), encoding="utf-8")

            store2 = server.SeatStore(tmp_path)
            s_add = store2.add_attendee("Chani", "amber")
            ids = [a["id"] for a in s_add["attendees"]]
            self.assertEqual(len(ids), len(set(ids)))
            self.assertEqual(s_add["attendees"][-1]["id"], "att_26")

    def test_undo_history_cap_and_delete_restore(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = server.SeatStore(Path(tmp))
            store.assign("att_1", "F19")
            store.delete_attendee("att_1")
            restored = store.undo()
            self.assertEqual(restored["assignments"].get("F19"), "att_1")
            self.assertTrue(any(a["id"] == "att_1" for a in restored["attendees"]))

            # Exceed MAX_HISTORY
            for i in range(server.MAX_HISTORY + 10):
                seat = "F19" if i % 2 == 0 else "F18"
                store.assign("att_2", seat)
            undo_count = 0
            while store.get_public_state()["can_undo"]:
                store.undo()
                undo_count += 1
            self.assertEqual(undo_count, server.MAX_HISTORY)

    def test_concurrent_mutations_preserve_invariants(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = server.SeatStore(Path(tmp))
            errors: list[Exception] = []

            def worker(idx: int) -> None:
                try:
                    seats = ["F19", "F18", "F17", "G16", "G15", "J18", "J17"]
                    for step in range(25):
                        att = f"att_{(idx + step) % 10 + 1}"
                        seat = seats[(idx * 3 + step) % len(seats)]
                        store.assign(att, seat)
                        if step % 7 == 0:
                            store.unassign(attendee_id=att)
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            self.assertEqual(errors, [])
            st = store.get_public_state()
            owned_ids = {s["id"] for s in st["owned_seats"]}
            self.assertTrue(set(st["assignments"].keys()).issubset(owned_ids))
            # No attendee sits in two seats simultaneously
            vals = list(st["assignments"].values())
            self.assertEqual(len(vals), len(set(vals)))

    def test_http_api_security_csrf_validation_and_rate_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            httpd = server.create_server(
                host="127.0.0.1",
                port=0,
                data_dir=Path(tmp),
                allowed_users="fred,stella",
                fail_delay=0.0,
            )
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            base = f"http://127.0.0.1:{port}"

            try:
                # Healthz & robots.txt
                code, headers, body = _request(f"{base}/healthz")
                self.assertEqual(code, 200)
                self.assertEqual(body, {"ok": True})
                self.assertEqual(headers.get("X-Frame-Options"), "DENY")
                self.assertEqual(headers.get("X-Robots-Tag"), "noindex, nofollow")

                code, _, txt = _request(f"{base}/robots.txt")
                self.assertEqual(code, 200)
                self.assertIn("Disallow: /", txt)

                # CSRF Origin mismatch blocked
                code, _, _ = _request(
                    f"{base}/api/auth",
                    method="POST",
                    payload={"username": "fred"},
                    headers={"Origin": "https://evil.example"},
                )
                self.assertEqual(code, 403)

                # Missing JSON Content-Type rejected
                code, _, _ = _request(
                    f"{base}/api/auth",
                    method="POST",
                    payload={"username": "fred"},
                    headers={"Content-Type": "text/plain"},
                )
                self.assertEqual(code, 415)

                # Rate limiting buckets IPv6 /64 prefixes together
                for i in range(server.AuthManager.MAX_FAILURES):
                    code, _, _ = _request(
                        f"{base}/api/auth",
                        method="POST",
                        payload={"username": "stranger"},
                        headers={"X-Real-IP": f"2001:db8:abcd:1::{i + 1}"},
                    )
                    self.assertEqual(code, 401)

                code, _, _ = _request(
                    f"{base}/api/auth",
                    method="POST",
                    payload={"username": "fred"},
                    headers={"X-Real-IP": "2001:db8:abcd:1::9999"},
                )
                self.assertEqual(code, 429)

                # Case-insensitive login for Stella works; Secure + SameSite=Strict cookie set
                code, headers, auth_body = _request(
                    f"{base}/api/auth",
                    method="POST",
                    payload={"username": "  Stella  "},
                    headers={"X-Real-IP": "203.0.113.5", "X-Forwarded-Proto": "https"},
                )
                self.assertEqual(code, 200)
                self.assertEqual(auth_body, {"authenticated": True, "user": "stella"})
                set_cookie = headers["Set-Cookie"]
                self.assertIn("HttpOnly", set_cookie)
                self.assertIn("SameSite=Strict", set_cookie)
                self.assertIn("Secure", set_cookie)
                cookie = set_cookie.split(";")[0]

                # Fred also works
                code, _, auth_fred = _request(
                    f"{base}/api/auth",
                    method="POST",
                    payload={"username": "Fred"},
                    headers={"X-Real-IP": "203.0.113.6"},
                )
                self.assertEqual(code, 200)
                self.assertEqual(auth_fred, {"authenticated": True, "user": "fred"})

                # Malformed JSON types return 400 (never 500)
                for path, method, bad_payload in [
                    ("/api/assign", "POST", {"attendee_id": 123, "seat_id": "F17"}),
                    ("/api/unassign", "POST", {"seat_id": ["F17"]}),
                    ("/api/shift-j", "POST", {"delta": True}),
                    ("/api/attendees", "POST", {"name": None}),
                    ("/api/attendees/att_1", "PATCH", {"name": 123}),
                    ("/api/attendees/att_1", "PATCH", {"color": []}),
                ]:
                    code, _, _ = _request(
                        f"{base}{path}",
                        method=method,
                        payload=bad_payload,
                        headers={"Cookie": cookie},
                    )
                    self.assertEqual(code, 400, f"Expected 400 for {method} {path} {bad_payload}")

                # Valid PATCH & DELETE work
                code, _, updated = _request(
                    f"{base}/api/attendees/att_1",
                    method="PATCH",
                    payload={"name": "Julia M", "color": "amber"},
                    headers={"Cookie": cookie},
                )
                self.assertEqual(code, 200)
                self.assertEqual(updated["attendees"][0]["name"], "Julia M")

                code, _, deleted = _request(
                    f"{base}/api/attendees/att_1",
                    method="DELETE",
                    headers={"Cookie": cookie},
                )
                self.assertEqual(code, 200)
                self.assertEqual(len(deleted["attendees"]), 24)
            finally:
                httpd.shutdown()
                httpd.server_close()


if __name__ == "__main__":
    unittest.main()
