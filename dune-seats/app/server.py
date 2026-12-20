#!/usr/bin/env python3
"""Lightweight real-time IMAX seating planner for dune.skink-sirius.duckdns.org."""

from __future__ import annotations

import copy
import hashlib
import hmac
import http.cookies
import ipaddress
import json
import os
import re
import secrets
import signal
import sys
import threading
import time
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

GRID_COLS = 35
J_TICKET_COUNT = 15
DEFAULT_J_START_COL = 10  # cols 10..24 -> J25..J11 (dead center of 35 seats)
MAX_HISTORY = 30
MAX_BODY_BYTES = 64 * 1024
MAX_ATTENDEES = 60
VALID_COLORS = {"", "amber", "sky", "emerald", "rose", "violet", "teal"}
ATT_ID_RE = re.compile(r"^att_(\d+)$")

CSP_HEADER = (
    "default-src 'self'; "
    "script-src 'unsafe-inline'; "
    "style-src 'unsafe-inline'; "
    "frame-ancestors 'none'; "
    "base-uri 'none'; "
    "form-action 'self'"
)

# Exact auditorium layout verified from the IMAX seating chart screenshots.
# Columns are 0 (left) to 34 (right); full 35-seat rows are numbered right-to-left (35 - col).
THEATER_ROWS: list[dict[str, Any]] = [
    {"row": "A", "start_col": 7, "end_col": 30},
    {"row": "B", "start_col": 6, "end_col": 31},
    {"row": "C", "start_col": 4, "end_col": 32},
    {"row": "D", "start_col": 1, "end_col": 33},
    {
        "row": "E",
        "start_col": 4,
        "end_col": 31,
        "wheelchair_cols": [4, 5, 30, 31],
        "companion_cols": [6, 29],
        "aisle_after": True,
    },
    {"row": "F", "start_col": 0, "end_col": 34},
    {"row": "G", "start_col": 0, "end_col": 34},
    {"row": "H", "start_col": 0, "end_col": 34},
    {"row": "I", "start_col": 0, "end_col": 34},
    {"row": "J", "start_col": 0, "end_col": 34},
    {"row": "K", "start_col": 3, "end_col": 32},
]

FIXED_F_COLS = [16, 17, 18, 19, 20]  # F19, F18, F17, F16, F15
FIXED_G_COLS = [19, 20, 21, 22, 23]  # G16, G15, G14, G13, G12

DEFAULT_ATTENDEE_NAMES = [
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

STATIC_DIR = Path(__file__).resolve().parent / "static"


def seat_id_for(row: str, col: int) -> str:
    return f"{row}{GRID_COLS - col}"


def compute_owned_seats(j_start_col: int) -> list[dict[str, Any]]:
    seats: list[dict[str, Any]] = []
    for col in FIXED_F_COLS:
        seats.append({"id": seat_id_for("F", col), "row": "F", "col": col, "num": GRID_COLS - col, "estimated": False})
    for col in FIXED_G_COLS:
        seats.append({"id": seat_id_for("G", col), "row": "G", "col": col, "num": GRID_COLS - col, "estimated": False})
    for col in range(j_start_col, j_start_col + J_TICKET_COUNT):
        seats.append({"id": seat_id_for("J", col), "row": "J", "col": col, "num": GRID_COLS - col, "estimated": True})
    return seats


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _max_att_seq(attendees: list[dict[str, Any]], history: list[dict[str, Any]]) -> int:
    highest = 0
    pools = [attendees] + [h.get("attendees", []) for h in history if isinstance(h, dict)]
    for pool in pools:
        if not isinstance(pool, list):
            continue
        for item in pool:
            if isinstance(item, dict) and isinstance(item.get("id"), str):
                m = ATT_ID_RE.match(item["id"])
                if m:
                    highest = max(highest, int(m.group(1)))
    return highest


def _sanitize_state(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    raw_attendees = raw.get("attendees")
    raw_assignments = raw.get("assignments")
    if not isinstance(raw_attendees, list) or not isinstance(raw_assignments, dict):
        return None

    j_start = raw.get("j_start_col", DEFAULT_J_START_COL)
    if isinstance(j_start, bool) or not isinstance(j_start, int):
        return None
    j_start = max(0, min(GRID_COLS - J_TICKET_COUNT, j_start))

    attendees: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for item in raw_attendees:
        if not isinstance(item, dict):
            continue
        aid = item.get("id")
        name = item.get("name")
        color = item.get("color", "")
        if not isinstance(aid, str) or not aid or aid in seen_ids:
            continue
        if not isinstance(name, str) or not name.strip():
            continue
        if not isinstance(color, str) or color not in VALID_COLORS:
            color = ""
        seen_ids.add(aid)
        attendees.append({"id": aid, "name": " ".join(name.strip().split())[:40], "color": color})

    owned_ids = {s["id"] for s in compute_owned_seats(j_start)}
    assignments: dict[str, str] = {}
    used_attendees: set[str] = set()
    for sid, aid in raw_assignments.items():
        if (
            isinstance(sid, str)
            and isinstance(aid, str)
            and sid in owned_ids
            and aid in seen_ids
            and aid not in used_attendees
        ):
            assignments[sid] = aid
            used_attendees.add(aid)

    raw_history = raw.get("history", [])
    history: list[dict[str, Any]] = []
    if isinstance(raw_history, list):
        for snap in raw_history[-MAX_HISTORY:]:
            if (
                isinstance(snap, dict)
                and isinstance(snap.get("j_start_col"), int)
                and not isinstance(snap.get("j_start_col"), bool)
                and isinstance(snap.get("attendees"), list)
                and isinstance(snap.get("assignments"), dict)
            ):
                history.append(
                    {
                        "j_start_col": max(0, min(GRID_COLS - J_TICKET_COUNT, snap["j_start_col"])),
                        "attendees": snap["attendees"],
                        "assignments": snap["assignments"],
                        "action": snap.get("action", "last change") if isinstance(snap.get("action"), str) else "last change",
                    }
                )

    raw_version = raw.get("version", 1)
    version = raw_version if isinstance(raw_version, int) and not isinstance(raw_version, bool) and raw_version >= 1 else 1

    raw_seq = raw.get("next_attendee_seq", 1)
    seq_val = raw_seq if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) else 1
    next_seq = max(seq_val, _max_att_seq(attendees, history) + 1)

    return {
        "version": version,
        "updated_at": raw.get("updated_at") if isinstance(raw.get("updated_at"), str) else utc_now_iso(),
        "last_action": raw.get("last_action") if isinstance(raw.get("last_action"), str) else "",
        "j_start_col": j_start,
        "next_attendee_seq": next_seq,
        "attendees": attendees,
        "assignments": assignments,
        "history": history,
    }


class SeatStore:
    """Thread-safe JSON-backed state store for seating assignments."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.data_dir / "seating.json"
        self._lock = threading.Lock()
        self._state = self._load_or_init()

    def _default_state(self) -> dict[str, Any]:
        return {
            "version": 1,
            "updated_at": utc_now_iso(),
            "last_action": "Initialized seating chart",
            "j_start_col": DEFAULT_J_START_COL,
            "next_attendee_seq": len(DEFAULT_ATTENDEE_NAMES) + 1,
            "attendees": [
                {"id": f"att_{i + 1}", "name": name, "color": ""}
                for i, name in enumerate(DEFAULT_ATTENDEE_NAMES)
            ],
            "assignments": {},
            "history": [],
        }

    def _backup_corrupt_file(self) -> None:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        backup = self.data_dir / f"seating.json.corrupt.{stamp}"
        try:
            os.replace(self.state_path, backup)
            print(f"[{utc_now_iso()}] WARNING: Backed up corrupt seating.json to {backup.name}", file=sys.stderr, flush=True)
        except OSError as exc:
            print(f"[{utc_now_iso()}] WARNING: Failed to back up corrupt seating.json: {exc}", file=sys.stderr, flush=True)

    def _load_or_init(self) -> dict[str, Any]:
        if self.state_path.exists():
            try:
                loaded = json.loads(self.state_path.read_text(encoding="utf-8"))
                sanitized = _sanitize_state(loaded)
                if sanitized is not None:
                    return sanitized
            except (OSError, json.JSONDecodeError) as exc:
                print(f"[{utc_now_iso()}] WARNING: Could not load seating.json: {exc}", file=sys.stderr, flush=True)
            self._backup_corrupt_file()

        state = self._default_state()
        self._persist_locked(state)
        return state

    def _persist_locked(self, state: dict[str, Any]) -> None:
        tmp = self.data_dir / "seating.json.tmp"
        payload = json.dumps(state, indent=2, ensure_ascii=False)
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.state_path)

    def _push_history_locked(self, action_desc: str) -> None:
        snap = {
            "j_start_col": self._state["j_start_col"],
            "attendees": copy.deepcopy(self._state["attendees"]),
            "assignments": copy.deepcopy(self._state["assignments"]),
            "action": action_desc,
        }
        hist = self._state.setdefault("history", [])
        hist.append(snap)
        if len(hist) > MAX_HISTORY:
            del hist[: len(hist) - MAX_HISTORY]

    def _bump_locked(self, action: str) -> None:
        self._state["version"] = int(self._state.get("version", 0)) + 1
        self._state["updated_at"] = utc_now_iso()
        self._state["last_action"] = action
        self._persist_locked(self._state)

    def _owned_ids_locked(self) -> set[str]:
        return {s["id"] for s in compute_owned_seats(self._state["j_start_col"])}

    def _attendee_map_locked(self) -> dict[str, dict[str, Any]]:
        return {a["id"]: a for a in self._state["attendees"]}

    def _seat_of_locked(self, attendee_id: str) -> str | None:
        for seat_id, aid in self._state["assignments"].items():
            if aid == attendee_id:
                return seat_id
        return None

    def get_public_state(self) -> dict[str, Any]:
        with self._lock:
            return self._build_public_state_locked()

    def _build_public_state_locked(self) -> dict[str, Any]:
        j_start = self._state["j_start_col"]
        return {
            "version": self._state["version"],
            "updated_at": self._state["updated_at"],
            "last_action": self._state["last_action"],
            "grid_cols": GRID_COLS,
            "theater_rows": THEATER_ROWS,
            "j_start_col": j_start,
            "j_min_col": 0,
            "j_max_col": GRID_COLS - J_TICKET_COUNT,
            "owned_seats": compute_owned_seats(j_start),
            "attendees": copy.deepcopy(self._state["attendees"]),
            "assignments": copy.deepcopy(self._state["assignments"]),
            "can_undo": bool(self._state.get("history")),
        }

    def assign(self, attendee_id: str, seat_id: str) -> dict[str, Any]:
        if not isinstance(attendee_id, str) or not isinstance(seat_id, str):
            raise ValueError("attendee_id and seat_id must be strings")
        with self._lock:
            att_map = self._attendee_map_locked()
            if attendee_id not in att_map:
                raise ValueError("Unknown attendee")
            if seat_id not in self._owned_ids_locked():
                raise ValueError("Seat is not one of our tickets")

            assignments = self._state["assignments"]
            prev_seat = self._seat_of_locked(attendee_id)
            if prev_seat == seat_id:
                return self._build_public_state_locked()

            occupant = assignments.get(seat_id)
            att_name = att_map[attendee_id]["name"]
            if prev_seat and occupant and occupant != attendee_id:
                occ_name = att_map.get(occupant, {}).get("name", occupant)
                action = f"Swapped {att_name} ({seat_id}) ↔ {occ_name} ({prev_seat})"
                self._push_history_locked(action)
                assignments[seat_id] = attendee_id
                assignments[prev_seat] = occupant
            else:
                if occupant and occupant != attendee_id:
                    occ_name = att_map.get(occupant, {}).get("name", occupant)
                    action = f"{att_name} → {seat_id} (moved {occ_name} to unassigned)"
                else:
                    action = f"{att_name} → {seat_id}"
                self._push_history_locked(action)
                if prev_seat:
                    del assignments[prev_seat]
                assignments[seat_id] = attendee_id

            self._bump_locked(action)
            return self._build_public_state_locked()

    def unassign(self, attendee_id: str | None = None, seat_id: str | None = None) -> dict[str, Any]:
        if attendee_id is not None and not isinstance(attendee_id, str):
            raise ValueError("attendee_id must be a string")
        if seat_id is not None and not isinstance(seat_id, str):
            raise ValueError("seat_id must be a string")
        with self._lock:
            assignments = self._state["assignments"]
            target_seat = None
            target_att = None

            if seat_id and attendee_id:
                # Guard against multi-user race: only unassign if this person still holds this seat.
                if assignments.get(seat_id) == attendee_id:
                    target_seat = seat_id
                    target_att = attendee_id
            elif seat_id and seat_id in assignments:
                target_seat = seat_id
                target_att = assignments[seat_id]
            elif attendee_id:
                target_seat = self._seat_of_locked(attendee_id)
                target_att = attendee_id

            if not target_seat or not target_att:
                return self._build_public_state_locked()

            att_name = self._attendee_map_locked().get(target_att, {}).get("name", target_att)
            action = f"Unassigned {att_name} from {target_seat}"
            self._push_history_locked(action)
            del assignments[target_seat]
            self._bump_locked(action)
            return self._build_public_state_locked()

    def clear_assignments(self) -> dict[str, Any]:
        with self._lock:
            if not self._state["assignments"]:
                return self._build_public_state_locked()
            action = "Cleared all seat assignments"
            self._push_history_locked(action)
            self._state["assignments"] = {}
            self._bump_locked(action)
            return self._build_public_state_locked()

    def undo(self) -> dict[str, Any]:
        with self._lock:
            hist = self._state.get("history", [])
            if not hist:
                return self._build_public_state_locked()
            snap = hist.pop()
            self._state["j_start_col"] = snap["j_start_col"]
            self._state["attendees"] = snap["attendees"]
            self._state["assignments"] = snap["assignments"]
            undone_desc = snap.get("action") or "last change"
            self._bump_locked(f"Undid: {undone_desc}")
            return self._build_public_state_locked()

    def shift_row_j(self, delta: int) -> dict[str, Any]:
        if isinstance(delta, bool) or not isinstance(delta, int) or delta not in (-1, 1):
            raise ValueError("delta must be -1 or 1")
        with self._lock:
            old_start = self._state["j_start_col"]
            new_start = max(0, min(GRID_COLS - J_TICKET_COUNT, old_start + delta))
            if new_start == old_start:
                return self._build_public_state_locked()

            left_num = GRID_COLS - new_start
            right_num = GRID_COLS - (new_start + J_TICKET_COUNT - 1)
            direction = "left" if delta < 0 else "right"
            action = f"Shifted Row J {direction} (J{left_num}–J{right_num})"
            self._push_history_locked(action)

            new_assignments: dict[str, str] = {}
            for sid, aid in self._state["assignments"].items():
                if sid.startswith("J"):
                    old_num = int(sid[1:])
                    old_col = GRID_COLS - old_num
                    new_col = old_col + (new_start - old_start)
                    new_assignments[seat_id_for("J", new_col)] = aid
                else:
                    new_assignments[sid] = aid

            self._state["j_start_col"] = new_start
            self._state["assignments"] = new_assignments
            self._bump_locked(action)
            return self._build_public_state_locked()

    def add_attendee(self, name: str, color: str = "") -> dict[str, Any]:
        if not isinstance(name, str):
            raise ValueError("Name must be a string")
        if not isinstance(color, str):
            raise ValueError("Color tag must be a string")
        clean = " ".join(name.strip().split())
        if not clean or len(clean) > 40:
            raise ValueError("Name must be 1–40 characters")
        if color not in VALID_COLORS:
            raise ValueError("Invalid color tag")
        with self._lock:
            if len(self._state["attendees"]) >= MAX_ATTENDEES:
                raise ValueError("Maximum attendee limit reached")
            action = f"Added {clean}"
            self._push_history_locked(action)
            existing_ids = self._attendee_map_locked()
            seq = max(
                int(self._state.get("next_attendee_seq", 1)),
                _max_att_seq(self._state["attendees"], self._state.get("history", [])) + 1,
            )
            while f"att_{seq}" in existing_ids:
                seq += 1
            self._state["next_attendee_seq"] = seq + 1
            self._state["attendees"].append({"id": f"att_{seq}", "name": clean, "color": color})
            self._bump_locked(action)
            return self._build_public_state_locked()

    def update_attendee(self, attendee_id: str, name: str | None = None, color: str | None = None) -> dict[str, Any]:
        if not isinstance(attendee_id, str):
            raise ValueError("attendee_id must be a string")
        with self._lock:
            target = self._attendee_map_locked().get(attendee_id)
            if not target:
                raise ValueError("Unknown attendee")

            new_name = target["name"]
            new_color = target.get("color", "")
            if name is not None:
                if not isinstance(name, str):
                    raise ValueError("Name must be a string")
                clean = " ".join(name.strip().split())
                if not clean or len(clean) > 40:
                    raise ValueError("Name must be 1–40 characters")
                new_name = clean
            if color is not None:
                if not isinstance(color, str) or color not in VALID_COLORS:
                    raise ValueError("Invalid color tag")
                new_color = color

            if new_name == target["name"] and new_color == target.get("color", ""):
                return self._build_public_state_locked()

            old_name = target["name"]
            action = f"Renamed {old_name} → {new_name}" if new_name != old_name else f"Updated tag for {new_name}"
            self._push_history_locked(action)
            target["name"] = new_name
            target["color"] = new_color
            self._bump_locked(action)
            return self._build_public_state_locked()

    def delete_attendee(self, attendee_id: str) -> dict[str, Any]:
        if not isinstance(attendee_id, str):
            raise ValueError("attendee_id must be a string")
        with self._lock:
            target = self._attendee_map_locked().get(attendee_id)
            if not target:
                raise ValueError("Unknown attendee")
            name = target["name"]
            action = f"Removed {name}"
            self._push_history_locked(action)
            self._state["attendees"] = [a for a in self._state["attendees"] if a["id"] != attendee_id]
            seat = self._seat_of_locked(attendee_id)
            if seat:
                del self._state["assignments"][seat]
            self._bump_locked(action)
            return self._build_public_state_locked()


class AuthManager:
    """Optional username-list cookie authentication with bounded IP/prefix rate limiting."""

    COOKIE_NAME = "dune_seat_auth"
    MAX_FAILURES = 10
    WINDOW_SECONDS = 300
    MAX_TRACKED_KEYS = 4096

    def __init__(self, allowed_users: str, data_dir: Path, fail_delay: float = 0.5) -> None:
        self.allowed_users = [u.strip().lower() for u in allowed_users.split(",") if u.strip()]
        self.fail_delay = fail_delay
        self._lock = threading.Lock()
        self._failures: dict[str, list[float]] = {}
        self._salt = self._load_or_create_salt(data_dir) if self.allowed_users else ""
        self._tokens = {user: self._sign_user(user) for user in self.allowed_users}

    def _load_or_create_salt(self, data_dir: Path) -> str:
        salt_path = data_dir / ".auth_salt"
        try:
            fd = os.open(salt_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            salt = secrets.token_hex(24)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(salt)
                fh.flush()
                os.fsync(fh.fileno())
            return salt
        except FileExistsError:
            return salt_path.read_text(encoding="utf-8").strip()

    def _sign_user(self, user: str) -> str:
        sig = hmac.new(self._salt.encode("utf-8"), user.encode("utf-8"), hashlib.sha256).hexdigest()
        return f"{user}.{sig}"

    @staticmethod
    def _bucket_key(ip: str) -> str:
        try:
            addr = ipaddress.ip_address(ip.strip())
            if isinstance(addr, ipaddress.IPv6Address):
                return str(ipaddress.ip_network(f"{addr}/64", strict=False))
            return str(addr)
        except ValueError:
            return ip.strip() or "unknown"

    def _prune_locked(self, now: float) -> None:
        expired_keys = []
        for k, stamps in self._failures.items():
            fresh = [t for t in stamps if now - t < self.WINDOW_SECONDS]
            if fresh:
                self._failures[k] = fresh
            else:
                expired_keys.append(k)
        for k in expired_keys:
            del self._failures[k]
        while len(self._failures) > self.MAX_TRACKED_KEYS:
            oldest_key = min(self._failures, key=lambda k: self._failures[k][-1])
            del self._failures[oldest_key]

    @property
    def required(self) -> bool:
        return bool(self.allowed_users)

    def current_user(self, cookie_header: str | None) -> str | None:
        if not self.required:
            return None
        if not cookie_header:
            return None
        jar = http.cookies.SimpleCookie()
        try:
            jar.load(cookie_header)
        except http.cookies.CookieError:
            return None
        morsel = jar.get(self.COOKIE_NAME)
        if not morsel:
            return None
        val = morsel.value
        for user, expected_token in self._tokens.items():
            if hmac.compare_digest(val, expected_token):
                return user
        return None

    def is_authenticated(self, cookie_header: str | None) -> bool:
        if not self.required:
            return True
        return self.current_user(cookie_header) is not None

    def is_rate_limited(self, ip: str) -> bool:
        key = self._bucket_key(ip)
        now = time.monotonic()
        with self._lock:
            stamps = [t for t in self._failures.get(key, []) if now - t < self.WINDOW_SECONDS]
            if stamps:
                self._failures[key] = stamps
            else:
                self._failures.pop(key, None)
            return len(stamps) >= self.MAX_FAILURES

    def verify_user(self, candidate: str, ip: str) -> tuple[bool, str, str]:
        if not self.required:
            return True, "", ""
        key = self._bucket_key(ip)
        if self.is_rate_limited(ip):
            return False, "rate_limited", ""
        normalized = candidate.strip().lower() if isinstance(candidate, str) else ""
        matched_user = None
        for user in self.allowed_users:
            if hmac.compare_digest(normalized, user):
                matched_user = user
        if matched_user is not None:
            with self._lock:
                self._failures.pop(key, None)
            return True, self._tokens[matched_user], matched_user
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            stamps = self._failures.get(key, [])
            stamps.append(now)
            self._failures[key] = stamps
        if self.fail_delay > 0:
            time.sleep(self.fail_delay)
        return False, "invalid", ""


class DuneHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def make_handler(store: SeatStore, auth: AuthManager, index_html: bytes):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 10.0
        server_version = ""
        sys_version = ""

        def log_message(self, fmt: str, *args: Any) -> None:
            msg = (fmt % args).translate(self._control_char_table)
            ip = self._client_ip().translate(self._control_char_table)
            print(f"[{utc_now_iso()}] {ip} {msg}", flush=True)

        def _client_ip(self) -> str:
            real_ip = self.headers.get("X-Real-IP")
            if real_ip:
                return real_ip.strip()
            return self.client_address[0]

        def _is_https(self) -> bool:
            return self.headers.get("X-Forwarded-Proto", "").lower() == "https"

        def _send_common_headers(self, content_type: str, length: int, extra: dict[str, str] | None = None) -> None:
            # Always close loopback upstream sockets after each response to prevent
            # HTTP/1.1 keep-alive desync or long-lived idle worker threads.
            self.close_connection = True
            self.send_header("Connection", "close")
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(length))
            self.send_header("X-Robots-Tag", "noindex, nofollow")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", CSP_HEADER)
            if extra:
                for k, v in extra.items():
                    self.send_header(k, v)

        def _send_json(self, status: int, payload: dict[str, Any], extra: dict[str, str] | None = None) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            headers = {"Cache-Control": "no-store"}
            if extra:
                headers.update(extra)
            self._send_common_headers("application/json; charset=utf-8", len(body), headers)
            self.end_headers()
            self.wfile.write(body)

        def _send_bytes(self, status: int, content_type: str, body: bytes, extra: dict[str, str] | None = None) -> None:
            self.send_response(status)
            self._send_common_headers(content_type, len(body), extra)
            self.end_headers()
            self.wfile.write(body)

        def _check_csrf(self, require_json_ct: bool = False) -> bool:
            sec_fetch = self.headers.get("Sec-Fetch-Site", "").strip().lower()
            if sec_fetch == "cross-site":
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Cross-site request rejected"})
                return False

            origin = self.headers.get("Origin", "").strip()
            host = self.headers.get("Host", "").strip()
            if origin and host:
                parsed_origin = urlparse(origin)
                if parsed_origin.netloc.lower() != host.lower():
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": "Origin mismatch"})
                    return False

            if require_json_ct:
                ct = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
                if ct != "application/json":
                    self._send_json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "Content-Type must be application/json"})
                    return False
            return True

        def _read_json(self) -> dict[str, Any]:
            if self.headers.get("Transfer-Encoding"):
                self.close_connection = True
                raise ValueError("Chunked transfer encoding is not supported")
            raw_len = self.headers.get("Content-Length")
            if raw_len is None:
                return {}
            try:
                length = int(raw_len)
            except ValueError as exc:
                self.close_connection = True
                raise ValueError("Invalid Content-Length") from exc
            if length < 0 or length > MAX_BODY_BYTES:
                self.close_connection = True
                raise ValueError("Request body too large")
            if length == 0:
                return {}
            raw = self.rfile.read(length)
            if len(raw) < length:
                self.close_connection = True
                raise ValueError("Incomplete request body")
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError("Invalid JSON body") from exc
            if not isinstance(data, dict):
                raise ValueError("JSON body must be an object")
            return data

        def _require_auth(self) -> bool:
            if auth.is_authenticated(self.headers.get("Cookie")):
                return True
            self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Sign-in required", "auth_required": True})
            return False

        def _handle_safely(self, fn: Any) -> None:
            try:
                fn()
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except TimeoutError:
                self.close_connection = True
                self._send_json(HTTPStatus.REQUEST_TIMEOUT, {"error": "Request timed out"})
            except Exception as exc:  # noqa: BLE001
                print(f"[{utc_now_iso()}] ERROR: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Internal server error"})

        def do_GET(self) -> None:
            def _run() -> None:
                path = urlparse(self.path).path
                if path == "/healthz":
                    self._send_json(HTTPStatus.OK, {"ok": True})
                    return
                if path == "/robots.txt":
                    self._send_bytes(HTTPStatus.OK, "text/plain; charset=utf-8", b"User-agent: *\nDisallow: /\n")
                    return
                if path in ("/", "/index.html"):
                    self._send_bytes(
                        HTTPStatus.OK,
                        "text/html; charset=utf-8",
                        index_html,
                        {"Cache-Control": "no-cache"},
                    )
                    return
                if path == "/api/auth/status":
                    user = auth.current_user(self.headers.get("Cookie"))
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "auth_required": auth.required,
                            "authenticated": auth.is_authenticated(self.headers.get("Cookie")),
                            "user": user,
                        },
                    )
                    return
                if path == "/api/state":
                    if not self._require_auth():
                        return
                    self._send_json(HTTPStatus.OK, store.get_public_state())
                    return
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

            self._handle_safely(_run)

        def do_POST(self) -> None:
            def _run() -> None:
                path = urlparse(self.path).path
                if not self._check_csrf(require_json_ct=True):
                    return

                if path == "/api/auth":
                    body = self._read_json()
                    candidate = body.get("username") if "username" in body else body.get("passcode")
                    if not isinstance(candidate, str):
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": "username must be a string"})
                        return
                    ok, result, matched_user = auth.verify_user(candidate, self._client_ip())
                    if not ok:
                        if result == "rate_limited":
                            self._send_json(
                                HTTPStatus.TOO_MANY_REQUESTS,
                                {"error": "Too many attempts; try again in a few minutes"},
                            )
                        else:
                            self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Unknown user"})
                        return
                    headers: dict[str, str] = {}
                    if result:
                        cookie = f"{auth.COOKIE_NAME}={result}; Path=/; HttpOnly; SameSite=Strict; Max-Age=2592000"
                        if self._is_https():
                            cookie += "; Secure"
                        headers["Set-Cookie"] = cookie
                    self._send_json(HTTPStatus.OK, {"authenticated": True, "user": matched_user}, headers)
                    return

                if path == "/api/logout":
                    cookie = f"{auth.COOKIE_NAME}=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0"
                    if self._is_https():
                        cookie += "; Secure"
                    self._send_json(HTTPStatus.OK, {"authenticated": False}, {"Set-Cookie": cookie})
                    return

                if not self._require_auth():
                    return

                body = self._read_json()

                if path == "/api/assign":
                    state = store.assign(body.get("attendee_id"), body.get("seat_id"))
                elif path == "/api/unassign":
                    state = store.unassign(
                        attendee_id=body.get("attendee_id"),
                        seat_id=body.get("seat_id"),
                    )
                elif path == "/api/clear":
                    state = store.clear_assignments()
                elif path == "/api/undo":
                    state = store.undo()
                elif path == "/api/shift-j":
                    state = store.shift_row_j(body.get("delta"))
                elif path == "/api/attendees":
                    color = body.get("color")
                    state = store.add_attendee(body.get("name"), "" if color is None else color)
                else:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
                    return

                self._send_json(HTTPStatus.OK, state)

            self._handle_safely(_run)

        def do_PATCH(self) -> None:
            def _run() -> None:
                path = urlparse(self.path).path
                if not path.startswith("/api/attendees/"):
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
                    return
                if not self._check_csrf(require_json_ct=True):
                    return
                if not self._require_auth():
                    return
                attendee_id = unquote(path.removeprefix("/api/attendees/")).strip()
                body = self._read_json()
                state = store.update_attendee(
                    attendee_id,
                    name=body["name"] if "name" in body and body["name"] is not None else None,
                    color=body["color"] if "color" in body and body["color"] is not None else None,
                )
                self._send_json(HTTPStatus.OK, state)

            self._handle_safely(_run)

        def do_DELETE(self) -> None:
            def _run() -> None:
                path = urlparse(self.path).path
                if not path.startswith("/api/attendees/"):
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
                    return
                if not self._check_csrf(require_json_ct=False):
                    return
                if not self._require_auth():
                    return
                attendee_id = unquote(path.removeprefix("/api/attendees/")).strip()
                state = store.delete_attendee(attendee_id)
                self._send_json(HTTPStatus.OK, state)

            self._handle_safely(_run)

    return Handler


def create_server(
    host: str = "0.0.0.0",
    port: int = 8099,
    data_dir: Path | None = None,
    allowed_users: str = "",
    fail_delay: float = 0.5,
) -> DuneHTTPServer:
    resolved_dir = data_dir or Path(os.environ.get("DATA_DIR", "/data"))
    store = SeatStore(resolved_dir)
    auth = AuthManager(allowed_users, resolved_dir, fail_delay=fail_delay)
    index_path = STATIC_DIR / "index.html"
    index_html = index_path.read_bytes() if index_path.exists() else b"<h1>Dune Seats</h1>"
    handler_cls = make_handler(store, auth, index_html)
    return DuneHTTPServer((host, port), handler_cls)


def main() -> None:
    host = os.environ.get("LISTEN_HOST", "0.0.0.0")
    port = int(os.environ.get("LISTEN_PORT", "8099"))
    data_dir = Path(os.environ.get("DATA_DIR", "/data"))
    allowed_users = os.environ.get("SEAT_ALLOWED_USERS") or os.environ.get("SEAT_PASSCODE", "")
    server = create_server(host=host, port=port, data_dir=data_dir, allowed_users=allowed_users)

    def _handle_sigterm(_signum: int, _frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_sigterm)

    print(f"dune-seats listening on http://{host}:{port} (auth={'on' if allowed_users.strip() else 'off'})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
