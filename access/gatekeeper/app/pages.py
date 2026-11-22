"""Small self-contained HTML pages for the access portal."""
import html

JOIN_BASE = "https://skink-sirius.duckdns.org"
PORTAL_PATH = "/access"
TITLE = "Jellyfin access"


def _page(title, body, extra_headers=None):
    doc = """<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex,nofollow">
<title>%s</title>
<style>
:root { color-scheme: dark; --bg:#111; --card:#1c1c1c; --fg:#eee; --muted:#aaa; --acc:#7eb6ff; --bad:#f5a; --ok:#8d8; }
html,body { margin:0; background:var(--bg); color:var(--fg); font:16px/1.45 system-ui,sans-serif; }
main { max-width:34rem; margin:2rem auto; padding:0 1.2rem 3rem; }
h1 { font-size:1.4rem; margin:0 0 1rem; }
h2 { font-size:1.1rem; margin:1.6rem 0 .4rem; }
p,li { color:var(--muted); }
a { color:var(--acc); }
.card { background:var(--card); border-radius:12px; padding:1.2rem 1.3rem; margin:1rem 0; }
label { display:block; margin:.7rem 0 .25rem; color:var(--fg); }
input[type="text"], input[type="password"], input:not([type]) { width:100%%; box-sizing:border-box; padding:.6rem .7rem; border:1px solid #444; border-radius:8px; background:#111; color:var(--fg); font:inherit; }
fieldset.days { border:1px solid #444; border-radius:8px; margin:1rem 0 0; padding:.7rem .9rem .9rem; }
legend { padding:0 .3rem; color:var(--fg); }
.days label { display:flex; align-items:center; gap:.4rem; margin:.35rem 0; }
.days input { width:auto; margin:0; }
button, .btn { display:inline-block; margin-top:1rem; padding:.65rem 1.1rem; border:0; border-radius:8px; background:var(--acc); color:#111; font:600 1rem/1 system-ui,sans-serif; text-decoration:none; cursor:pointer; }
.err { color:var(--bad); }
.ok { color:var(--ok); }
.nav { margin:1.2rem 0; }
.nav a { margin-right:1rem; }
code, .link { word-break:break-all; font-family:ui-monospace,monospace; font-size:.9rem; color:var(--fg); }
ol { padding-left:1.2rem; }
</style></head>
<body><main>
<h1>%s</h1>
%s
<p class="nav"><a href="%s">Get a link</a><a href="%s/howto">How to</a><a href="%s/faq">FAQ</a></p>
</main></body></html>""" % (html.escape(title), html.escape(title), body, PORTAL_PATH, PORTAL_PATH, PORTAL_PATH)
    return doc


def login(error=None, totp_needed=False, username=""):
    err = '<p class="err">%s</p>' % html.escape(error) if error else ""
    totp = ""
    if totp_needed:
        totp = """<label for="totp">Authenticator code</label>
<input id="totp" name="totp" inputmode="numeric" autocomplete="one-time-code" maxlength="6" required>"""
    return _page(
        TITLE,
        """<div class="card">
<p>Sign in with your <strong>Jellyfin</strong> username and password. You will get a one-time link that lets this network through to Jellyfin.</p>
%s
<form method="post" action="%s" autocomplete="on">
<label for="username">Username</label>
<input id="username" name="username" autocomplete="username" required maxlength="64" value="%s">
<label for="password">Password</label>
<input id="password" name="password" type="password" autocomplete="current-password" required maxlength="256">
%s
<fieldset class="days">
<legend>How long should this network stay allowed?</legend>
<label><input type="radio" name="days" value="1"> 1 day</label>
<label><input type="radio" name="days" value="5"> 5 days</label>
<label><input type="radio" name="days" value="10"> 10 days</label>
<label><input type="radio" name="days" value="30" checked> 30 days</label>
</fieldset>
<p>1, 5, and 10 days end on that schedule, even if you keep watching. Choose one of those when you know you are not staying. 30 days renews each time someone on that network watches.</p>
<button type="submit">Get my link</button>
</form>
</div>"""
        % (err, PORTAL_PATH, html.escape(username), totp),
    )


def _stay_text(days, fixed):
    days = int(days)
    unit = "day" if days == 1 else "days"
    if fixed:
        return "for %d %s from the moment the link is opened. Watching does not extend it." % (days, unit)
    return "for %d %s after the last time someone on that network watches." % (days, unit)


def issued(user, token, days=30):
    url = "%s/join/%s" % (JOIN_BASE, token)
    fixed = int(days) in (1, 5, 10)
    return _page(
        "Your access link",
        """<div class="card">
<p class="ok">Signed in as %s. This link works <strong>once</strong>, for the next 10 minutes.</p>
<p>Open it on the <strong>same Wi-Fi or network</strong> as the TV or computer you watch on. That network stays allowed %s</p>
<p><a class="btn" href="%s">Connect this network</a></p>
<p class="link">%s</p>
</div>
%s"""
        % (html.escape(user), _stay_text(days, fixed), html.escape(url), html.escape(url), howto_body()),
    )


def howto_body():
    return """<div class="card">
<h2>How to connect</h2>
<ol>
<li>On this page, sign in with your Jellyfin username and password.</li>
<li>On the phone or computer that is on the <em>same Wi-Fi</em> as your TV, tap <strong>Connect this network</strong>.</li>
<li>In the Jellyfin app, set the server to <code>%s</code>.</li>
<li>Sign in to Jellyfin as usual.</li>
</ol>
<p>On the sign-in page, choose 1, 5, or 10 days if you know you are not staying. Those end on schedule. 30 days renews when someone watches. If access stops working, come back here and get a new link.</p>
</div>""" % html.escape(JOIN_BASE)


def howto():
    return _page("How to connect", howto_body())


def faq():
    return _page(
        "FAQ",
        """<div class="card">
<h2>It stopped working</h2>
<p>Your internet address probably changed. Open the access page, sign in, and tap the new link on the same Wi-Fi as the device.</p>
<h2>I watch on a TV</h2>
<p>TVs usually cannot open the link themselves. Open it on a phone connected to the same Wi-Fi. That covers the TV too.</p>
<h2>I am on mobile data</h2>
<p>Mobile addresses change often, so this works poorly. Use home Wi-Fi for the link, or install Tailscale on the phone.</p>
<h2>How long does it last?</h2>
<p>You choose on the sign-in page. 1, 5, and 10 days end at that time even if you keep watching. 30 days renews each time someone on that network watches, so regular use does not expire.</p>
<h2>A child needs access</h2>
<p>A parent should sign in here and open the link on the child's network. Do not share the child's password.</p>
</div>""",
    )


def join_ok(user, key, already_lan=False, days=30, fixed=False):
    if already_lan:
        body = """<div class="card">
<p class="ok">You are already on the home or Tailscale network, so you did not need this link.</p>
<p>Open Jellyfin at <a href="%s">%s</a>.</p>
</div>""" % (html.escape(JOIN_BASE), html.escape(JOIN_BASE))
    else:
        body = """<div class="card">
<p class="ok">You are in%s.</p>
<p>This network can reach Jellyfin %s</p>
<p><a class="btn" href="%s">Open Jellyfin</a></p>
<p>If it later stops working, get a new link from the access page.</p>
</div>""" % (
            (" (" + html.escape(user) + ")") if user else "",
            _stay_text(days, fixed),
            html.escape(JOIN_BASE),
        )
    return _page("You're in", body)


def join_fail():
    return _page(
        "Link not valid",
        """<div class="card">
<p class="err">This link is not valid, was already used, or has expired.</p>
<p>Sign in again on the access page to get a new one. Links last 10 minutes and work once.</p>
<p><a class="btn" href="https://fleur.skink-sirius.ts.net%s">Get a new link</a></p>
</div>"""
        % PORTAL_PATH,
    )


def generic_error(message):
    return _page(TITLE, '<div class="card"><p class="err">%s</p></div>' % html.escape(message))
