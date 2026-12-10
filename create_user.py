#!/usr/bin/env python3
"""Create and provision a new media-server user across Jellyfin, Seerr, and /access.

What this script does for a new user:
  1. Creates the Jellyfin account with a temporary password (auto-generated or --password).
  2. Applies standard non-admin Jellyfin permissions (hidden from public login screen,
     no content deletion, no admin/management rights, remote playback + transcoding enabled).
  3. Verifies Jellyfin authentication (the exact check used by
     https://fleur.skink-sirius.ts.net/access) and cleans up the test session.
  4. Imports the Jellyfin user into Seerr and sets permissions to:
       REQUEST (32) | AUTO_APPROVE (128) = 160
     -> Can request & auto-approve 1080p movies and TV shows without admin approval.
     -> All 4K request / 4K auto-approve / admin permissions are explicitly disabled.
  5. Verifies the Gatekeeper (/access) service is healthy (and optionally mints a
     one-time 10-minute join link with --issue-link).
  6. Prints a ready-to-send onboarding message with credentials and URLs.

Usage:
  ./create_user.py alice
  ./create_user.py alice --issue-link
  ./create_user.py alice --password CustomTempPass1
  ./create_user.py alice --libraries Movies,Shows
  ./create_user.py --list
  ./create_user.py --sync-seerr-permissions

Can be run either:
  - Directly on the server (192.168.2.55) from /home/fleur/media-server/create_user.py
  - From another machine on the LAN (auto-forwards over SSH to 192.168.2.55)
"""

import argparse
import json
import os
import secrets
import shlex
import shutil
import subprocess
import sys
import urllib.error
import urllib.request

def _load_dotenv():
    script_dir = os.path.dirname(os.path.abspath(__file__))
    for env_path in (os.path.join(script_dir, ".env"), "/home/fleur/ServerMisc/.env"):
        if not os.path.isfile(env_path):
            continue
        try:
            with open(env_path, "r", encoding="utf-8") as f:
                for raw in f:
                    line = raw.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    k = k.strip()
                    v = v.strip().strip('"').strip("'")
                    os.environ.setdefault(k, v)
        except OSError:
            pass
        break


_load_dotenv()

# --------------------------------------------------------------------------- Constants
SERVER_DEFAULT = os.environ.get("MEDIA_SERVER", "192.168.2.55")
SSH_USER_DEFAULT = os.environ.get("MEDIA_SSH_USER", "fred")
REMOTE_SCRIPT = os.environ.get("MEDIA_REMOTE_SCRIPT", "/home/fleur/media-server/create_user.py")

SEERR_SETTINGS_PATH = os.environ.get(
    "SEERR_SETTINGS_PATH", "/home/fleur/media-server/seerr/config/settings.json"
)
JELLYFIN_URL = os.environ.get("JELLYFIN_URL", "http://127.0.0.1:8096").rstrip("/")
SEERR_URL = os.environ.get("SEERR_URL", "http://127.0.0.1:5055").rstrip("/")
GATEKEEPER_URL = os.environ.get("GATEKEEPER_URL", "http://127.0.0.1:8098").rstrip("/")

ACCESS_URL = "https://fleur.skink-sirius.ts.net/access"
JELLYFIN_PRIMARY_URL = "https://skink-sirius.duckdns.org"
JELLYFIN_FUNNEL_URL = "https://fleur.skink-sirius.ts.net"
SEERR_PUBLIC_URL = "https://fleur.skink-sirius.ts.net:8443"

# Seerr Permission bitmask (from /app/dist/lib/permissions.js)
PERM_ADMIN = 2
PERM_MANAGE_SETTINGS = 4
PERM_MANAGE_USERS = 8
PERM_MANAGE_REQUESTS = 16
PERM_REQUEST = 32
PERM_AUTO_APPROVE = 128
PERM_AUTO_APPROVE_MOVIE = 256
PERM_AUTO_APPROVE_TV = 512
PERM_REQUEST_4K = 1024
PERM_REQUEST_4K_MOVIE = 2048
PERM_REQUEST_4K_TV = 4096
PERM_AUTO_APPROVE_4K = 32768
PERM_AUTO_APPROVE_4K_MOVIE = 65536
PERM_AUTO_APPROVE_4K_TV = 131072
PERM_REQUEST_MOVIE = 262144
PERM_REQUEST_TV = 524288
PERM_AUTO_REQUEST = 8388608

# Standard user: Request + Auto-Approve for 1080p movies & shows; NO 4K, NO admin.
SEERR_STANDARD_PERMISSIONS = PERM_REQUEST | PERM_AUTO_APPROVE  # 160
SEERR_4K_MASK = (
    PERM_REQUEST_4K
    | PERM_REQUEST_4K_MOVIE
    | PERM_REQUEST_4K_TV
    | PERM_AUTO_APPROVE_4K
    | PERM_AUTO_APPROVE_4K_MOVIE
    | PERM_AUTO_APPROVE_4K_TV
)

PERM_LABELS = [
    (PERM_ADMIN, "ADMIN"),
    (PERM_MANAGE_SETTINGS, "MANAGE_SETTINGS"),
    (PERM_MANAGE_USERS, "MANAGE_USERS"),
    (PERM_MANAGE_REQUESTS, "MANAGE_REQUESTS"),
    (PERM_REQUEST, "REQUEST"),
    (PERM_REQUEST_MOVIE, "REQUEST_MOVIE"),
    (PERM_REQUEST_TV, "REQUEST_TV"),
    (PERM_AUTO_APPROVE, "AUTO_APPROVE"),
    (PERM_AUTO_APPROVE_MOVIE, "AUTO_APPROVE_MOVIE"),
    (PERM_AUTO_APPROVE_TV, "AUTO_APPROVE_TV"),
    (PERM_REQUEST_4K, "REQUEST_4K"),
    (PERM_REQUEST_4K_MOVIE, "REQUEST_4K_MOVIE"),
    (PERM_REQUEST_4K_TV, "REQUEST_4K_TV"),
    (PERM_AUTO_APPROVE_4K, "AUTO_APPROVE_4K"),
    (PERM_AUTO_APPROVE_4K_MOVIE, "AUTO_APPROVE_4K_MOVIE"),
    (PERM_AUTO_APPROVE_4K_TV, "AUTO_APPROVE_4K_TV"),
    (PERM_AUTO_REQUEST, "AUTO_REQUEST"),
]


# --------------------------------------------------------------------------- Helpers
def die(msg, code=1):
    print("ERROR: %s" % msg, file=sys.stderr)
    sys.exit(code)


def generate_temp_password():
    """Generate a readable, high-entropy temporary password (~70 bits).

    Uses unambiguous characters (no 0/O/1/l/I) in XXXX-XXXX-XXXX format,
    guaranteeing at least one uppercase letter, one lowercase letter, and one digit.
    """
    upper = "ABCDEFGHJKLMNPQRSTUVWXYZ"
    lower = "abcdefghijkmnopqrstuvwxyz"
    digits = "23456789"
    alphabet = upper + lower + digits
    while True:
        chars = [secrets.choice(alphabet) for _ in range(12)]
        if (
            any(c in upper for c in chars)
            and any(c in lower for c in chars)
            and any(c in digits for c in chars)
        ):
            raw = "".join(chars)
            return "%s-%s-%s" % (raw[0:4], raw[4:8], raw[8:12])


def describe_seerr_perms(mask):
    names = [name for bit, name in PERM_LABELS if mask & bit]
    known = sum(bit for bit, _ in PERM_LABELS)
    extra = mask & ~known
    if extra:
        names.append("OTHER(0x%x)" % extra)
    return ", ".join(names) if names else "NONE"


def http_json(method, url, headers=None, body=None, timeout=15):
    hdrs = dict(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            if not raw:
                return resp.status, None
            return resp.status, json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as e:
        err_body = ""
        try:
            err_body = e.read().decode("utf-8", "replace").strip()
        except Exception:
            pass
        raise RuntimeError(
            "HTTP %d on %s %s%s" % (e.code, method, url, (": " + err_body) if err_body else "")
        ) from e
    except urllib.error.URLError as e:
        raise RuntimeError("Request failed for %s %s: %s" % (method, url, e.reason)) from e


def load_api_keys():
    jf_key = os.environ.get("JELLYFIN_API_KEY", "").strip()
    seerr_key = os.environ.get("SEERR_API_KEY", "").strip()
    if (not jf_key or not seerr_key) and os.path.isfile(SEERR_SETTINGS_PATH):
        try:
            with open(SEERR_SETTINGS_PATH, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            if not jf_key:
                jf_key = (cfg.get("jellyfin") or {}).get("apiKey", "").strip()
            if not seerr_key:
                seerr_key = (cfg.get("main") or {}).get("apiKey", "").strip()
        except OSError as e:
            die("Could not read %s: %s" % (SEERR_SETTINGS_PATH, e))
    if not jf_key:
        die("Jellyfin API key not found (checked JELLYFIN_API_KEY and %s)" % SEERR_SETTINGS_PATH)
    if not seerr_key:
        die("Seerr API key not found (checked SEERR_API_KEY and %s)" % SEERR_SETTINGS_PATH)
    return jf_key, seerr_key


def maybe_forward_via_ssh(argv):
    """If run off-server without explicit --local / API keys, execute on 192.168.2.55 via SSH."""
    if "--local" in argv or "-h" in argv or "--help" in argv:
        return
    if os.path.isfile(SEERR_SETTINGS_PATH):
        return
    if os.environ.get("JELLYFIN_API_KEY") and os.environ.get("SEERR_API_KEY"):
        return

    ssh_target = "%s@%s" % (SSH_USER_DEFAULT, SERVER_DEFAULT)
    remote_cmd = "python3 %s --local %s" % (
        shlex.quote(REMOTE_SCRIPT),
        " ".join(shlex.quote(a) for a in argv),
    )
    ssh_cmd = ["ssh"]
    if sys.stdin.isatty():
        ssh_cmd.append("-t")
    ssh_cmd += ["-o", "StrictHostKeyChecking=accept-new", ssh_target, remote_cmd]

    ssh_pass = os.environ.get("MEDIA_SSH_PASS")
    if ssh_pass and shutil.which("sshpass"):
        ssh_cmd = [
            "sshpass",
            "-e",
            "ssh",
            "-o",
            "StrictHostKeyChecking=accept-new",
            "-o",
            "PreferredAuthentications=password",
            "-o",
            "PubkeyAuthentication=no",
            ssh_target,
            remote_cmd,
        ]
        env = dict(os.environ, SSHPASS=ssh_pass)
        sys.exit(subprocess.call(ssh_cmd, env=env))

    print("Running on server %s..." % ssh_target, file=sys.stderr)
    sys.exit(subprocess.call(ssh_cmd))


# --------------------------------------------------------------------------- Jellyfin API
def jf_headers(jf_key):
    return {"Authorization": 'MediaBrowser Token="%s"' % jf_key}


def jf_list_users(jf_key):
    _, users = http_json("GET", JELLYFIN_URL + "/Users", headers=jf_headers(jf_key))
    return users or []


def jf_list_libraries(jf_key):
    _, data = http_json("GET", JELLYFIN_URL + "/Library/MediaFolders", headers=jf_headers(jf_key))
    return (data or {}).get("Items", [])


def jf_create_user(jf_key, username, password):
    _, user = http_json(
        "POST",
        JELLYFIN_URL + "/Users/New",
        headers=jf_headers(jf_key),
        body={"Name": username, "Password": password},
    )
    return user


def jf_build_standard_policy(current_policy, allow_download=True, enabled_folder_ids=None):
    policy = dict(current_policy or {})
    policy.update(
        {
            "IsAdministrator": False,
            "IsHidden": True,
            "IsDisabled": False,
            "EnableCollectionManagement": False,
            "EnableSubtitleManagement": False,
            "EnableLyricManagement": False,
            "EnableUserPreferenceAccess": True,
            "EnableRemoteControlOfOtherUsers": False,
            "EnableSharedDeviceControl": True,
            "EnableRemoteAccess": True,
            "EnableLiveTvAccess": False,
            "EnableLiveTvManagement": False,
            "EnableMediaPlayback": True,
            "EnableAudioPlaybackTranscoding": True,
            "EnableVideoPlaybackTranscoding": True,
            "EnablePlaybackRemuxing": True,
            "ForceRemoteSourceTranscoding": False,
            "EnableContentDeletion": False,
            "EnableContentDeletionFromFolders": [],
            "EnableContentDownloading": bool(allow_download),
            "EnableSyncTranscoding": True,
            "EnableMediaConversion": True,
            "EnableAllDevices": True,
            "EnabledDevices": [],
            "EnableAllChannels": False,
            "EnabledChannels": [],
            "EnablePublicSharing": True,
            "RemoteClientBitrateLimit": 0,
            "MaxActiveSessions": 0,
            "LoginAttemptsBeforeLockout": -1,
        }
    )
    if enabled_folder_ids is not None:
        policy["EnableAllFolders"] = False
        policy["EnabledFolders"] = list(enabled_folder_ids)
    else:
        policy["EnableAllFolders"] = True
        policy["EnabledFolders"] = []
    return policy


def jf_set_policy(jf_key, user_id, policy):
    http_json(
        "POST",
        "%s/Users/%s/Policy" % (JELLYFIN_URL, user_id),
        headers=jf_headers(jf_key),
        body=policy,
    )


def jf_set_configuration(jf_key, user_id, config):
    http_json(
        "POST",
        "%s/Users/Configuration?userId=%s" % (JELLYFIN_URL, user_id),
        headers=jf_headers(jf_key),
        body=config,
    )


def jf_build_playback_defaults(current_config, sub_lang="eng"):
    """Original-audio + Netflix Smart subtitles:
    PlayDefaultAudioTrack=True plays the original-language track (enforced by media-sanitizer),
    while SubtitleMode='Smart' shows subs automatically when audio != sub_lang plus Forced tracks.
    """
    cfg = dict(current_config or {})
    cfg["PlayDefaultAudioTrack"] = True
    cfg["SubtitleMode"] = "Smart"
    cfg["SubtitleLanguagePreference"] = sub_lang
    cfg["RememberAudioSelections"] = True
    cfg["RememberSubtitleSelections"] = True
    return cfg


def cmd_sync_playback_defaults(jf_key, sub_lang="eng", dry_run=False):
    users = jf_list_users(jf_key)
    updated = 0
    skipped = 0
    for u in users:
        name = u.get("Name") or u.get("Id")
        cfg = u.get("Configuration") or {}
        cur_sub = (cfg.get("SubtitleLanguagePreference") or "").strip()
        cur_mode = cfg.get("SubtitleMode") or "Default"
        # Only update users who still have blank/default subtitle preferences
        if cur_sub and cur_mode != "Default":
            skipped += 1
            print("  [keep]   %-20s (subPref=%r, subMode=%r)" % (name, cur_sub, cur_mode))
            continue
        new_cfg = jf_build_playback_defaults(cfg, sub_lang=sub_lang)
        updated += 1
        if dry_run:
            print("  [dryrun] %-20s -> subPref=%r, subMode='Smart', playDefaultAudio=True" % (name, sub_lang))
        else:
            jf_set_configuration(jf_key, u["Id"], new_cfg)
            print("  [update] %-20s -> subPref=%r, subMode='Smart', playDefaultAudio=True" % (name, sub_lang))
    print("Done: %d updated, %d kept custom." % (updated, skipped))


def jf_verify_login(username, password):
    """Run the exact Jellyfin auth check that Gatekeeper (/access) uses, then logout."""
    device = "create-user-verify-" + secrets.token_hex(6)
    auth_header = (
        'MediaBrowser Client="UserProvisioner", Device="Verify", DeviceId="%s", Version="1.0.0"'
        % device
    )
    _, data = http_json(
        "POST",
        JELLYFIN_URL + "/Users/AuthenticateByName",
        headers={"Authorization": auth_header},
        body={"Username": username, "Pw": password},
    )
    token = (data or {}).get("AccessToken")
    user = (data or {}).get("User") or {}
    policy = user.get("Policy") or {}
    if token:
        try:
            http_json(
                "POST",
                JELLYFIN_URL + "/Sessions/Logout",
                headers={"Authorization": 'MediaBrowser Token="%s"' % token},
            )
        except Exception:
            pass
    if policy.get("IsDisabled"):
        raise RuntimeError("Jellyfin user is marked disabled after creation")
    return True


# --------------------------------------------------------------------------- Seerr API
def seerr_headers(seerr_key):
    return {"X-Api-Key": seerr_key}


def seerr_list_users(seerr_key):
    _, data = http_json(
        "GET", SEERR_URL + "/api/v1/user?take=200", headers=seerr_headers(seerr_key)
    )
    return (data or {}).get("results", [])


def seerr_get_main_settings(seerr_key):
    _, data = http_json("GET", SEERR_URL + "/api/v1/settings/main", headers=seerr_headers(seerr_key))
    return data or {}


def seerr_set_default_permissions(seerr_key, permissions):
    current = seerr_get_main_settings(seerr_key)
    if current.get("defaultPermissions") == permissions:
        return False
    current["defaultPermissions"] = permissions
    http_json(
        "POST",
        SEERR_URL + "/api/v1/settings/main",
        headers=seerr_headers(seerr_key),
        body=current,
    )
    return True


def seerr_import_jellyfin_user(seerr_key, jf_user_id):
    _, created = http_json(
        "POST",
        SEERR_URL + "/api/v1/user/import-from-jellyfin",
        headers=seerr_headers(seerr_key),
        body={"jellyfinUserIds": [jf_user_id]},
    )
    if created:
        return created[0]
    # Already existed in Seerr; look up by jellyfinUserId
    norm_id = jf_user_id.replace("-", "").lower()
    for u in seerr_list_users(seerr_key):
        uid = (u.get("jellyfinUserId") or "").replace("-", "").lower()
        if uid == norm_id:
            return u
    raise RuntimeError("Seerr import returned no user for Jellyfin ID %s" % jf_user_id)


def seerr_set_users_permissions(seerr_key, user_ids, permissions):
    _, updated = http_json(
        "PUT",
        SEERR_URL + "/api/v1/user",
        headers=seerr_headers(seerr_key),
        body={"ids": list(user_ids), "permissions": permissions},
    )
    return updated or []


def seerr_get_user(seerr_key, seerr_id):
    _, user = http_json(
        "GET", "%s/api/v1/user/%d" % (SEERR_URL, seerr_id), headers=seerr_headers(seerr_key)
    )
    return user


# --------------------------------------------------------------------------- Gatekeeper (/access)
def check_gatekeeper_health():
    req = urllib.request.Request(GATEKEEPER_URL + "/healthz", method="GET")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status == 200
    except Exception:
        return False


def issue_gatekeeper_link(username):
    proc = subprocess.run(
        ["docker", "exec", "gatekeeper", "python", "/app/cli.py", "issue-link", username],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            "Failed to issue gatekeeper link: %s" % (proc.stderr.strip() or proc.stdout.strip())
        )
    return proc.stdout.strip()


# --------------------------------------------------------------------------- Commands
def cmd_list(jf_key, seerr_key):
    jf_users = jf_list_users(jf_key)
    seerr_users = seerr_list_users(seerr_key)
    seerr_by_jfid = {
        (u.get("jellyfinUserId") or "").replace("-", "").lower(): u for u in seerr_users
    }

    main_s = seerr_get_main_settings(seerr_key)
    print(
        "Seerr defaultPermissions: %d (%s)"
        % (main_s.get("defaultPermissions", 0), describe_seerr_perms(main_s.get("defaultPermissions", 0)))
    )
    print("")
    print("%-16s %-7s %-7s %-8s %s" % ("USERNAME", "JF_ROLE", "HIDDEN", "SEERR", "SEERR PERMISSIONS"))
    print("-" * 78)
    for u in sorted(jf_users, key=lambda x: (x.get("Name") or "").lower()):
        p = u.get("Policy") or {}
        role = "admin" if p.get("IsAdministrator") else "user"
        hidden = "yes" if p.get("IsHidden") else "NO"
        su = seerr_by_jfid.get((u.get("Id") or "").replace("-", "").lower())
        if su:
            s_state = "id=%d" % su["id"]
            s_perms = "%d (%s)" % (su["permissions"], describe_seerr_perms(su["permissions"]))
        else:
            s_state = "-"
            s_perms = "(not in Seerr)"
        print("%-16s %-7s %-7s %-8s %s" % (u.get("Name"), role, hidden, s_state, s_perms))


def cmd_sync_seerr_permissions(seerr_key, dry_run=False):
    main_s = seerr_get_main_settings(seerr_key)
    cur_default = main_s.get("defaultPermissions")
    if cur_default != SEERR_STANDARD_PERMISSIONS:
        print(
            "Seerr defaultPermissions: %s -> %d (%s)"
            % (cur_default, SEERR_STANDARD_PERMISSIONS, describe_seerr_perms(SEERR_STANDARD_PERMISSIONS))
        )
        if not dry_run:
            seerr_set_default_permissions(seerr_key, SEERR_STANDARD_PERMISSIONS)
    else:
        print(
            "Seerr defaultPermissions: already %d (%s)"
            % (SEERR_STANDARD_PERMISSIONS, describe_seerr_perms(SEERR_STANDARD_PERMISSIONS))
        )

    users = seerr_list_users(seerr_key)
    to_update = []
    for u in users:
        is_admin = bool(u["permissions"] & PERM_ADMIN) or u["id"] == 1
        if is_admin:
            print("  KEEP admin  %-14s perms=%d (%s)" % (u["displayName"], u["permissions"], describe_seerr_perms(u["permissions"])))
            continue
        if u["permissions"] != SEERR_STANDARD_PERMISSIONS:
            print(
                "  UPDATE user %-14s %d (%s) -> %d (%s)"
                % (
                    u["displayName"],
                    u["permissions"],
                    describe_seerr_perms(u["permissions"]),
                    SEERR_STANDARD_PERMISSIONS,
                    describe_seerr_perms(SEERR_STANDARD_PERMISSIONS),
                )
            )
            to_update.append(u["id"])
        else:
            print("  OK     user %-14s perms=%d (%s)" % (u["displayName"], u["permissions"], describe_seerr_perms(u["permissions"])))

    if to_update and not dry_run:
        seerr_set_users_permissions(seerr_key, to_update, SEERR_STANDARD_PERMISSIONS)
        print("Updated %d Seerr user(s)." % len(to_update))
    elif to_update:
        print("[dry-run] Would update %d Seerr user(s)." % len(to_update))
    else:
        print("All non-admin Seerr users already have the target 1080p auto-approve permissions.")


def cmd_create_user(args, jf_key, seerr_key):
    username = (args.username or "").strip()
    if not username:
        if not sys.stdin.isatty():
            die("Username is required.")
        username = input("New username: ").strip()
    if not username:
        die("Username cannot be empty.")
    if len(username) > 64:
        die("Username must be 64 characters or fewer (Gatekeeper portal limit).")
    if any(ch in username for ch in ("\n", "\r", "\t")):
        die("Username cannot contain control characters.")

    # Check if user already exists in Jellyfin
    existing_jf = jf_list_users(jf_key)
    for u in existing_jf:
        if (u.get("Name") or "").lower() == username.lower():
            die("Jellyfin user '%s' already exists (id=%s)." % (u.get("Name"), u.get("Id")))

    # Resolve libraries if --libraries was specified
    enabled_folder_ids = None
    selected_lib_names = "All libraries"
    if args.libraries:
        wanted = [x.strip() for x in args.libraries.split(",") if x.strip()]
        libs = jf_list_libraries(jf_key)
        by_lower = {(lib.get("Name") or "").lower(): lib for lib in libs}
        missing = [w for w in wanted if w.lower() not in by_lower]
        if missing:
            avail = ", ".join(sorted(lib.get("Name", "") for lib in libs))
            die("Unknown Jellyfin library name(s): %s (available: %s)" % (", ".join(missing), avail))
        enabled_folder_ids = [by_lower[w.lower()]["Id"] for w in wanted]
        selected_lib_names = ", ".join(by_lower[w.lower()]["Name"] for w in wanted)

    password = args.password if args.password is not None else generate_temp_password()
    if not password:
        die("Password cannot be empty.")

    allow_download = not args.no_download

    if args.dry_run:
        print("[dry-run] Would create user '%s'" % username)
        print("  Temporary password : %s" % password)
        print("  Jellyfin libraries : %s" % selected_lib_names)
        print("  Jellyfin download  : %s" % ("allowed" if allow_download else "disabled"))
        print("  Jellyfin policy    : non-admin, hidden from login screen, no delete, remote+transcoding ON")
        print(
            "  Seerr permissions  : %d (%s; 4K disabled)"
            % (SEERR_STANDARD_PERMISSIONS, describe_seerr_perms(SEERR_STANDARD_PERMISSIONS))
        )
        print("  /access portal     : enabled via Jellyfin auth (%s)" % ACCESS_URL)
        if args.issue_link:
            print("  One-time join link : would mint via gatekeeper")
        return

    # 1. Create Jellyfin account
    print("[1/5] Creating Jellyfin user '%s'..." % username)
    jf_user = jf_create_user(jf_key, username, password)
    jf_id = jf_user["Id"]

    # 2. Apply standard non-admin Jellyfin policy + Netflix Smart subtitle defaults
    print("[2/5] Applying Jellyfin permissions & Smart subtitle defaults (%s)..." % selected_lib_names)
    policy = jf_build_standard_policy(
        jf_user.get("Policy"),
        allow_download=allow_download,
        enabled_folder_ids=enabled_folder_ids,
    )
    jf_set_policy(jf_key, jf_id, policy)
    playback_cfg = jf_build_playback_defaults(jf_user.get("Configuration"), sub_lang=args.sub_lang)
    jf_set_configuration(jf_key, jf_id, playback_cfg)

    # 3. Verify Jellyfin auth (also proves /access portal login will work)
    print("[3/5] Verifying Jellyfin & /access authentication...")
    jf_verify_login(username, password)

    # 4. Import into Seerr and enforce 1080p-only auto-approve permissions
    print("[4/5] Importing into Seerr and setting 1080p auto-approve permissions (no 4K)...")
    seerr_user = seerr_import_jellyfin_user(seerr_key, jf_id)
    seerr_id = seerr_user["id"]
    seerr_set_users_permissions(seerr_key, [seerr_id], SEERR_STANDARD_PERMISSIONS)
    verified_seerr = seerr_get_user(seerr_key, seerr_id)
    if verified_seerr.get("permissions") != SEERR_STANDARD_PERMISSIONS:
        raise RuntimeError(
            "Seerr permission verification failed: expected %d, got %s"
            % (SEERR_STANDARD_PERMISSIONS, verified_seerr.get("permissions"))
        )
    if verified_seerr["permissions"] & SEERR_4K_MASK:
        raise RuntimeError("Seerr 4K permission bit unexpectedly set!")

    # 5. Check Gatekeeper (/access) health and optionally mint one-time join link
    print("[5/5] Checking Gatekeeper (/access) service...")
    gk_ok = check_gatekeeper_health()
    join_link = None
    if args.issue_link:
        join_link = issue_gatekeeper_link(username)

    print("")
    print("=" * 68)
    print("USER CREATED SUCCESSFULLY")
    print("=" * 68)
    print("Username          : %s" % username)
    print("Temporary Password: %s" % password)
    print("Jellyfin ID       : %s" % jf_id)
    print("Jellyfin Policy   : non-admin, hidden, no delete, downloads=%s, libs=%s" % (
        "on" if allow_download else "off", selected_lib_names
    ))
    print("Seerr ID          : %d" % seerr_id)
    print("Seerr Permissions : %d (%s — 1080p only, 4K disabled)" % (
        verified_seerr["permissions"], describe_seerr_perms(verified_seerr["permissions"])
    ))
    print("Access Portal     : %s (%s)" % (ACCESS_URL, "healthy" if gk_ok else "WARNING: health check failed"))
    if join_link:
        print("One-Time Join Link: %s (valid 10 min, single use)" % join_link)

    print("")
    print("-" * 68)
    print("READY-TO-SEND MESSAGE FOR %s" % username)
    print("-" * 68)
    print(
        """Your media server account is ready!

Username: {user}
Temporary password: {pw}
(Please change your password after signing in to Jellyfin: Profile icon -> Profile -> Password.)

1) Unlock your home Wi-Fi (needed once per network):
   - Open {access}
   - Sign in with your username and password above.
   - Choose how long to allow the network (30 days renews automatically while you watch).
   - Tap the one-time link on the same Wi-Fi as your TV / device.

2) Watch on Jellyfin:
   - Server URL: {jf_primary}
   - (Fallback URL: {jf_funnel})
   - Sign in with the same username and password.

3) Request new movies & TV shows (Seerr):
   - Open {seerr}
   - Sign in with your Jellyfin username and password.
   - 1080p movies and shows are approved automatically!""".format(
            user=username,
            pw=password,
            access=ACCESS_URL,
            jf_primary=JELLYFIN_PRIMARY_URL,
            jf_funnel=JELLYFIN_FUNNEL_URL,
            seerr=SEERR_PUBLIC_URL,
        )
    )
    if join_link:
        print("\nDirect one-time Wi-Fi unlock link (valid 10 min, single use):\n   %s" % join_link)
    print("-" * 68)


def parse_args(argv):
    p = argparse.ArgumentParser(
        description="Create a new user across Jellyfin, Seerr (1080p auto-approve, no 4K), and /access."
    )
    p.add_argument("username", nargs="?", help="New username (prompted interactively if omitted)")
    p.add_argument("--password", help="Custom temporary password (default: auto-generated)")
    p.add_argument(
        "--libraries",
        help="Comma-separated Jellyfin library names (e.g. Movies,Shows). Default: all libraries.",
    )
    p.add_argument(
        "--no-download",
        action="store_true",
        help="Disable media file downloading in Jellyfin for this user.",
    )
    p.add_argument(
        "--issue-link",
        action="store_true",
        help="Also generate a one-time 10-minute Gatekeeper Wi-Fi unlock link right now.",
    )
    p.add_argument(
        "--list",
        action="store_true",
        help="List all Jellyfin and Seerr users and their current permissions.",
    )
    p.add_argument(
        "--sync-seerr-permissions",
        action="store_true",
        help="Ensure Seerr defaultPermissions and all non-admin users are set to 1080p auto-approve (160).",
    )
    p.add_argument(
        "--sync-playback-defaults",
        action="store_true",
        help="Set Smart subtitle mode & default subtitle language for Jellyfin users who still have blank defaults.",
    )
    p.add_argument(
        "--sub-lang",
        default="eng",
        help="Preferred Jellyfin subtitle language ISO-639-2 code (default: eng; e.g. fre, spa).",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Print planned actions without making any changes.",
    )
    p.add_argument(
        "--local",
        action="store_true",
        help="Force local execution instead of forwarding to the server via SSH.",
    )
    return p.parse_args(argv)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    maybe_forward_via_ssh(argv)
    args = parse_args(argv)

    jf_key, seerr_key = load_api_keys()
    try:
        if args.list:
            cmd_list(jf_key, seerr_key)
        elif args.sync_seerr_permissions:
            cmd_sync_seerr_permissions(seerr_key, dry_run=args.dry_run)
        elif args.sync_playback_defaults:
            cmd_sync_playback_defaults(jf_key, sub_lang=args.sub_lang, dry_run=args.dry_run)
        else:
            cmd_create_user(args, jf_key, seerr_key)
    except RuntimeError as e:
        die(str(e))


if __name__ == "__main__":
    main()
