"""Admin CLI. Run through ./access.sh (docker exec into the gatekeeper)."""
import argparse
import datetime
import json
import os
import sys

from store import InvalidIP, Store, is_always_allowed


def fmt_ts(ts):
    if ts is None:
        return "never"
    return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def main(argv=None):
    p = argparse.ArgumentParser(prog="access.sh")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("list", help="show allowed IPs")
    s.add_argument("--user")
    s.add_argument("--source", choices=["seed", "portal", "admin"])

    s = sub.add_parser("add-ip", help="allow an IP (IPv6 is stored as its /64)")
    s.add_argument("ip")
    s.add_argument("--user", required=True)
    s.add_argument("--days", type=int, default=30, help="expiry after last use (0 = permanent)")

    s = sub.add_parser("revoke-ip")
    s.add_argument("ip")

    s = sub.add_parser("revoke-user", help="remove every IP of a user")
    s.add_argument("user")

    s = sub.add_parser("check", help="would this IP be allowed right now?")
    s.add_argument("ip")

    s = sub.add_parser("import-seeds", help="load seed entries from a JSON file ('-' = stdin)")
    s.add_argument("file")

    s = sub.add_parser("audit", help="recent changes")
    s.add_argument("-n", type=int, default=30)

    s = sub.add_parser("issue-link", help="mint a one-time join link for a user")
    s.add_argument("user")

    s = sub.add_parser("list-links", help="show unused one-time links")
    s.add_argument("--user")

    s = sub.add_parser("totp-reset", help="clear a user's authenticator")
    s.add_argument("user")

    sub.add_parser("stats")
    sub.add_parser("purge", help="delete expired entries now")

    a = p.parse_args(argv)
    st = Store(os.environ.get("DB_PATH", "/data/access.db"), ttl_days=int(os.environ.get("TTL_DAYS", "30")))

    try:
        if a.cmd == "list":
            rows = st.list(a.user)
            if a.source:
                rows = [r for r in rows if r["source"] == a.source]
            for r in rows:
                print("%-30s %-6s %-22s last=%s expires=%s" % (
                    r["ip_key"], r["source"], (r["user"] or "-")[:22], fmt_ts(r["last_seen"]), fmt_ts(r["expires"])))
            print("%d entries" % len(rows))
        elif a.cmd == "add-ip":
            key = st.add(a.ip, user=a.user, source="admin", ttl_days=None if a.days == 0 else a.days)
            print("allowed %s for %s" % (key, a.user))
        elif a.cmd == "revoke-ip":
            print("removed %d" % st.revoke_ip(a.ip))
        elif a.cmd == "revoke-user":
            print("removed %d entries for %s" % (st.revoke_user(a.user), a.user))
        elif a.cmd == "check":
            res, key = st.check(a.ip)
            print("%s (%s)" % (res, key or ("always allowed" if is_always_allowed(a.ip) else "-")))
        elif a.cmd == "import-seeds":
            data = json.load(sys.stdin if a.file == "-" else open(a.file))
            print("imported %d entries" % st.import_seeds(data))
        elif a.cmd == "audit":
            for r in st.audit_log(a.n):
                print("%s %-13s %-30s %-20s %s" % (fmt_ts(r["ts"]), r["event"], r["ip_key"] or "-", r["user"] or "-", r["detail"] or ""))
        elif a.cmd == "stats":
            print(json.dumps(st.stats(), indent=2))
        elif a.cmd == "issue-link":
            raw = st.issue_link(a.user)
            base = os.environ.get("JOIN_BASE", "https://skink-sirius.duckdns.org")
            print("%s/join/%s" % (base.rstrip("/"), raw))
        elif a.cmd == "list-links":
            rows = st.list_links(a.user, unused_only=True)
            for r in rows:
                print("%-20s expires=%s" % (r["user"], fmt_ts(r["expires"])))
            print("%d unused" % len(rows))
        elif a.cmd == "totp-reset":
            print("removed %d" % st.totp_reset(a.user))
        elif a.cmd == "purge":
            print("purged %d" % st.purge_expired())
    except InvalidIP as e:
        print("invalid IP: %s" % e, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
