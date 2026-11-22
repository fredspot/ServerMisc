"""TOTP (RFC 6238) with no third-party crypto library."""
import base64
import hashlib
import hmac
import os
import struct
import time


def new_secret():
    return base64.b32encode(os.urandom(20)).decode("ascii").rstrip("=")


def _hotp(secret, counter, digits=6):
    pad = secret + ("=" * ((8 - len(secret) % 8) % 8))
    key = base64.b32decode(pad, casefold=True)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return "%0*d" % (digits, code % (10 ** digits))


def totp(secret, now=None, step=30, digits=6):
    counter = int((time.time() if now is None else now) // step)
    return _hotp(secret, counter, digits)


def verify(secret, code, now=None, window=1, step=30):
    """Accept the current step and `window` steps either side."""
    if not code or not str(code).isdigit() or len(str(code)) != 6:
        return False
    t = time.time() if now is None else now
    want = str(code)
    for delta in range(-window, window + 1):
        if hmac.compare_digest(totp(secret, now=t + delta * step, step=step), want):
            return True
    return False


def otpauth_uri(user, secret, issuer="Jellyfin Access"):
    from urllib.parse import quote

    label = quote("%s:%s" % (issuer, user), safe="")
    return "otpauth://totp/%s?secret=%s&issuer=%s&algorithm=SHA1&digits=6&period=30" % (
        label,
        secret,
        quote(issuer, safe=""),
    )


def qr_svg(uri):
    try:
        import segno

        return segno.make(uri, error="m").svg_inline(scale=5)
    except Exception:
        return ""
