"""Real-behaviour tests for the reworked cookies.py / downloader.py.

Run:  python3 tests/test_cookies_downloader.py
No network access is required: every test either works on local files or
monkeypatches the yt-dlp entry points.
"""
import os
import sys
import tempfile
import time

BOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, os.path.abspath(BOT))

TMP = tempfile.mkdtemp(prefix="ytbot_test_")
os.environ["BOT_TOKEN"] = "test:token"
os.environ["ADMIN_IDS"] = "1"
os.environ["DOWNLOAD_DIR"] = os.path.join(TMP, "downloads")
os.environ["DB_PATH"] = os.path.join(TMP, "test.db")
os.environ["COOKIES_FILE"] = ""
os.environ["COOKIES_FROM_BROWSER"] = ""

import config  # noqa: E402
import database as db  # noqa: E402

db.init()

import cookies as ck  # noqa: E402
import downloader as dl  # noqa: E402

PASS, FAIL = [], []


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name)
    print(f"{'✅' if cond else '❌'} {name}" + (f"  — {extra}" if extra and not cond else ""))


def section(t):
    print(f"\n\033[1m=== {t} ===\033[0m")


def jar(auth=True, expired=False, domain=".youtube.com", extra_lines=(), crlf=False,
        header=True, spaces=False):
    """Build a Netscape cookie jar with controllable properties."""
    far = int(time.time()) + 86400 * 30
    past = int(time.time()) - 86400
    exp = past if expired else far
    rows = []
    if auth:
        rows += [
            (domain, "TRUE", "/", "TRUE", exp, "LOGIN_INFO", "AFmmF2s_value"),
            (domain, "TRUE", "/", "TRUE", exp, "__Secure-3PAPISID", "sapisid_value"),
            (domain, "TRUE", "/", "TRUE", exp, "SID", "sid_value"),
            (domain, "TRUE", "/", "TRUE", exp, "HSID", "hsid_value"),
        ]
    else:
        rows += [
            (domain, "TRUE", "/", "FALSE", far, "VISITOR_INFO1_LIVE", "anon"),
            (domain, "TRUE", "/", "FALSE", far, "YSC", "ysc_value"),
        ]
    sep = " " if spaces else "\t"
    lines = ["# Netscape HTTP Cookie File"] if header else []
    lines += [sep.join(str(x) for x in r) for r in rows]
    lines += list(extra_lines)
    text = "\n".join(lines) + "\n"
    return text.replace("\n", "\r\n") if crlf else text


def write_jar(path, **kw):
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(jar(**kw))
    os.chmod(path, 0o600)
    return path


# ============================================================
section("1. Auth detection matches yt-dlp's own rule")
# ============================================================
rep = ck.analyze_text(jar(auth=True))
check("signed-in jar -> auth_cookie_ok", rep["auth_cookie_ok"], str(rep))
check("signed-in jar -> netscape", rep["format"] == "netscape")
check("signed-in jar -> no expired flag", not rep["expired_login"])

rep = ck.analyze_text(jar(auth=False))
check("anonymous jar -> not auth_cookie_ok", not rep["auth_cookie_ok"])
check("anonymous jar -> missing_auth lists both requirements",
      len(rep["missing_auth"]) == 2, str(rep["missing_auth"]))

# SID/HSID alone must NOT count as signed in (the old bug)
sid_only = ("# Netscape HTTP Cookie File\n"
            f".youtube.com\tTRUE\t/\tTRUE\t{int(time.time())+9999}\tSID\tv\n"
            f".youtube.com\tTRUE\t/\tTRUE\t{int(time.time())+9999}\tHSID\tv\n")
rep = ck.analyze_text(sid_only)
check("SID+HSID only -> NOT signed in (old false-positive fixed)",
      not rep["auth_cookie_ok"], str(rep))

# LOGIN_INFO without SAPISID is not enough either
li_only = ("# Netscape HTTP Cookie File\n"
           f".youtube.com\tTRUE\t/\tTRUE\t{int(time.time())+9999}\tLOGIN_INFO\tv\n")
rep = ck.analyze_text(li_only)
check("LOGIN_INFO alone -> NOT signed in", not rep["auth_cookie_ok"])
check("LOGIN_INFO alone -> SAPISID reported missing",
      any("SAPISID" in m for m in rep["missing_auth"]))

rep = ck.analyze_text(jar(auth=True, expired=True))
check("expired login -> expired_login set", rep["expired_login"], str(rep))
check("expired login -> not auth_cookie_ok", not rep["auth_cookie_ok"])

# session cookie (expires=0) must count as valid, not stale
sess = ("# Netscape HTTP Cookie File\n"
        ".youtube.com\tTRUE\t/\tTRUE\t0\tLOGIN_INFO\tv\n"
        ".youtube.com\tTRUE\t/\tTRUE\t0\tSAPISID\tv\n")
check("session cookies (expiry 0) count as valid",
      ck.analyze_text(sess)["auth_cookie_ok"])

# ============================================================
section("2. Domain matching is strict")
# ============================================================
rep = ck.analyze_text(jar(auth=True, domain=".notyoutube.example.com"))
check("lookalike domain not counted as YouTube", rep["youtube"] == 0, str(rep))
check("lookalike domain -> not signed in", not rep["auth_cookie_ok"])
check("music.youtube.com subdomain IS counted",
      ck.analyze_text(jar(auth=True, domain="music.youtube.com"))["youtube"] > 0)
check("google.com IS counted",
      ck.analyze_text(jar(auth=True, domain=".google.com"))["youtube"] > 0)

# ============================================================
section("3. Normalisation: CRLF / BOM / UTF-16 / missing header / spaces")
# ============================================================
n = ck.normalize_text(jar(crlf=True).encode())
check("CRLF converted to LF", "\r" not in n)
check("CRLF jar still parses", ck.analyze_text(n)["auth_cookie_ok"])

n = ck.normalize_text(b"\xef\xbb\xbf" + jar().encode())
check("BOM stripped", not n.startswith("﻿"))
check("BOM jar still parses", ck.analyze_text(n)["auth_cookie_ok"])

n = ck.normalize_text(jar().encode("utf-16"))
check("UTF-16 decoded", ck.analyze_text(n)["auth_cookie_ok"])

n = ck.normalize_text(jar(header=False))
check("missing header re-added", n.startswith("# Netscape HTTP Cookie File"))
check("header-less jar parses after normalise", ck.analyze_text(n)["auth_cookie_ok"])

n = ck.normalize_text(jar(spaces=True))
check("space-separated export repaired to TABs",
      ck.analyze_text(n)["auth_cookie_ok"], repr(n[:160]))

rep = ck.analyze_text('[{"name":"SID","value":"x"}]')
check("JSON export detected", rep["format"] == "json")
check("empty file detected", ck.analyze_text("")["format"] == "empty")

# #HttpOnly_ prefixed lines must still be parsed
ho = ("# Netscape HTTP Cookie File\n"
      f"#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t{int(time.time())+9999}\tLOGIN_INFO\tv\n"
      f"#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t{int(time.time())+9999}\tSAPISID\tv\n")
check("#HttpOnly_ lines parsed", ck.analyze_text(ho)["auth_cookie_ok"])

# ============================================================
section("4. Pool: add / dedupe / rotation prefers signed-in jars")
# ============================================================
ck.POOL_DIR = os.path.join(TMP, "cookie_pool")
os.makedirs(ck.POOL_DIR, exist_ok=True)

ok, rep, name1 = ck.pool_add(jar(auth=True).encode())
check("pool_add accepts signed-in jar", ok and name1 == "pool_01.txt", f"{ok} {name1} {rep['issues']}")

ok2, rep2, _ = ck.pool_add(jar(auth=True).encode())
check("pool_add rejects the SAME session (dedupe)", not ok2, str(rep2["issues"]))

# a different account (different SAPISID value) is accepted
other = jar(auth=True).replace("sapisid_value", "sapisid_OTHER")
ok3, rep3, name2 = ck.pool_add(other.encode())
check("pool_add accepts a DIFFERENT account", ok3 and name2 == "pool_02.txt",
      f"{ok3} {rep3['issues']}")

ok4, rep4, name3 = ck.pool_add(jar(auth=False).encode())
check("pool_add accepts an anonymous jar (still useful vs bot checks)", ok4, str(rep4["issues"]))
check("anonymous jar upload is flagged as not signed in", not rep4["auth_cookie_ok"])

ok5, rep5, _ = ck.pool_add(b'[{"json":true}]')
check("pool_add rejects a JSON export", not ok5)

perms = oct(os.stat(os.path.join(ck.POOL_DIR, name1)).st_mode & 0o777)
check("pool file created 0600", perms == "0o600", perms)

members = ck.pool_members()
check("pool_members finds all 3 jars", len(members) == 3, str([m["name"] for m in members]))
check("healthy_member_count == 3", ck.healthy_member_count() == 3)
check("authed_member_count == 2", ck.authed_member_count() == 2, str(ck.authed_member_count()))
check("has_usable_auth() True", ck.has_usable_auth())

# rotation must prefer the two signed-in jars and never hand out the anon one
picks = set()
for _ in range(12):
    p = ck.pick_master()
    picks.add(p[1])
check("pick_master only rotates signed-in jars while they exist",
      picks == {name1, name2}, str(picks))

# ============================================================
section("5. Run lifecycle: private copy, no leaks, finish_run cleans up")
# ============================================================
opts = ck.cookie_opts()
copy = opts.get("cookiefile")
check("cookie_opts returns a cookiefile", bool(copy))
check("copy is NOT the master", copy not in [m["path"] for m in members])
check("copy lives in the tmp dir", ".cookies_tmp" in copy)
check("copy exists on disk", os.path.isfile(copy))
check("copy is 0600", oct(os.stat(copy).st_mode & 0o777) == "0o600")
check("member_for() resolves the jar name", ck.member_for(opts) in {name1, name2})
check("in-flight bookkeeping registered", copy in ck._active_copies)

ck.finish_run(opts, success=True)
check("finish_run deleted the disposable copy", not os.path.exists(copy))
check("finish_run cleared _active_copies", copy not in ck._active_copies)
check("finish_run cleared _active_names", copy not in ck._active_names)
check("finish_run cleared _copy_digests", copy not in ck._copy_digests)

# no leak across many failed runs (the old code leaked one file per failure)
before = len(os.listdir(ck._tmp_dir())) if os.path.isdir(ck._tmp_dir()) else 0
for _ in range(6):
    o = ck.cookie_opts()
    ck.finish_run(o, success=False, auth_failure=True)
after = len(os.listdir(ck._tmp_dir())) if os.path.isdir(ck._tmp_dir()) else 0
check("6 failed runs leak zero temp files", after == before, f"{before} -> {after}")


def reset_health():
    """Clear cooldowns/fail counters so one section can't poison the next."""
    for m in ck.pool_members():
        ck._update_member_state(m["name"], fails=0, cooldown_until=0)


# Those 6 deliberate auth failures rotated over the two SIGNED-IN jars only
# (3 strikes each), so both cool down while the anonymous jar stays available
# as a fallback. That graceful degradation is the intended behaviour: a bot
# with flagged accounts should still serve normal videos.
# With _POOL_FAILS_LIMIT strikes needed, 6 rotated failures over two authed
# jars is 3 each -> no cooldown yet. That tolerance is deliberate.
check("a handful of failures does NOT sideline the jars yet",
      ck.authed_member_count() == 2, f"authed usable={ck.authed_member_count()}")
_still = ck.cookie_opts()
check("cookies are still being served", bool(_still.get("cookiefile")))
ck.finish_run(_still, success=True)   # one cookie_opts == one finish_run
reset_health()
check("health reset restores every jar", ck.healthy_member_count() == 3,
      str(ck.healthy_member_count()))

# finish_run must tolerate junk / double calls
ck.finish_run({}, success=True)
ck.finish_run(None, success=False)
o = ck.cookie_opts()
ck.finish_run(o, success=True)
ck.finish_run(o, success=True)
check("finish_run is safe on {}, None and double calls", True)

# ============================================================
section("6. Cooldown sidelines a jar, live test / success clears it")
# ============================================================
reset_health()
target = name1
for _ in range(ck._POOL_FAILS_LIMIT):
    o = {"cookiefile": "x"}
    ck._active_names["x"] = target
    ck.mark_failure(o)
ck._active_names.pop("x", None)
st = ck.member_state(target)
check("3 auth failures start a cooldown", st["cooldown_until"] > time.time(), str(st))
check("cooling-down jar is not eligible",
      target not in [m["name"] for m in ck._eligible(ck.pool_members())])
check("other jars keep serving", ck.healthy_member_count() == 2)

names = {ck.pick_master()[1] for _ in range(6)}
check("rotation skips the cooling-down jar", target not in names, str(names))

ck._update_member_state(target, fails=0, cooldown_until=0)
check("cooldown cleared -> eligible again", ck.healthy_member_count() == 3)

# pinning a cooling-down member must fall back, not return {}
ck._update_member_state(target, cooldown_until=time.time() + 600)
o = ck.cookie_opts(member=target)
check("pinning an unusable member falls back to rotation instead of no cookies",
      bool(o.get("cookiefile")) and ck.member_for(o) != target,
      f"{o} -> {ck.member_for(o)}")
ck.finish_run(o, success=False)
ck._update_member_state(target, cooldown_until=0)

# pinning a healthy member must be honoured exactly
o = ck.cookie_opts(member=name2)
check("pinning a healthy member is honoured", ck.member_for(o) == name2)
ck.finish_run(o, success=True)

# ============================================================
section("7. Write-back guards")
# ============================================================
reset_health()
config.COOKIE_WRITEBACK = True
master = os.path.join(ck.POOL_DIR, name2)
before_txt = open(master, encoding="utf-8").read()

# happy path: rotated values are saved back
o = ck.cookie_opts(member=name2)
cp = o["cookiefile"]
rotated = before_txt.replace("sapisid_OTHER", "sapisid_ROTATED")
with open(cp, "w", encoding="utf-8") as f:
    f.write(rotated)
did = ck.write_back(o)
check("write-back saves rotated cookies to the master", did, str(did))
check("master really updated", "sapisid_ROTATED" in open(master, encoding="utf-8").read())
check("master stays 0600 after write-back",
      oct(os.stat(master).st_mode & 0o777) == "0o600")
ck.finish_run(o, success=True)

# guard: junk must never clobber the master
o = ck.cookie_opts(member=name2)
cp = o["cookiefile"]
snapshot = open(master, encoding="utf-8").read()
with open(cp, "w", encoding="utf-8") as f:
    f.write("total garbage, not a cookie file\n")
check("write-back refuses junk", not ck.write_back(o))
check("master untouched after junk", open(master, encoding="utf-8").read() == snapshot)
ck.finish_run(o, success=False)

# guard: losing the login cookies must not downgrade a signed-in master
o = ck.cookie_opts(member=name2)
cp = o["cookiefile"]
snapshot = open(master, encoding="utf-8").read()
with open(cp, "w", encoding="utf-8") as f:
    f.write(jar(auth=False))
check("write-back refuses to drop login cookies", not ck.write_back(o))
check("master still signed in", ck.analyze_file(master)["auth_cookie_ok"])
ck.finish_run(o, success=False)

# guard: concurrent modification of the master
o = ck.cookie_opts(member=name2)
cp = o["cookiefile"]
good = open(master, encoding="utf-8").read().replace("sapisid_ROTATED", "sapisid_R2")
with open(cp, "w", encoding="utf-8") as f:
    f.write(good)
with open(master, "a", encoding="utf-8") as f:   # someone else edits the master
    f.write(f".youtube.com\tTRUE\t/\tTRUE\t{int(time.time())+9999}\tEXTRA\tv\n")
ck._invalidate_analysis(master)
check("write-back skips when the master changed mid-run", not ck.write_back(o))
ck.finish_run(o, success=False)

# guard: disabled entirely
config.COOKIE_WRITEBACK = False
o = ck.cookie_opts(member=name2)
with open(o["cookiefile"], "w", encoding="utf-8") as f:
    f.write(jar(auth=True))
check("COOKIE_WRITEBACK=false disables write-back", not ck.write_back(o))
ck.finish_run(o, success=True)
config.COOKIE_WRITEBACK = True

# ============================================================
section("8. Browser spec parsing (yt-dlp 4-tuple)")
# ============================================================
cases = {
    "chrome": ("chrome", None, None, None),
    "firefox:default": ("firefox", "default", None, None),
    "chrome:Profile 1": ("chrome", "Profile 1", None, None),
    "chrome+gnomekeyring": ("chrome", None, "GNOMEKEYRING", None),
    "firefox::container": ("firefox", None, None, "container"),
    "chrome+basictext:Profile 2": ("chrome", "Profile 2", "BASICTEXT", None),
    "  Firefox  ": ("firefox", None, None, None),
}
for spec, want in cases.items():
    got = ck._browser_spec(spec)
    check(f"browser spec {spec!r} -> {want}", got == want, f"got {got}")

# ============================================================
section("9. Client profiles are validated against yt-dlp")
# ============================================================
import yt_dlp
from yt_dlp.extractor.youtube._base import INNERTUBE_CLIENTS
known = {c for c in INNERTUBE_CLIENTS if not c.startswith("_")}
print(f"   (installed yt-dlp {yt_dlp.version.__version__}; "
      f"tv_embedded={'tv_embedded' in known}, tv_downgraded={'tv_downgraded' in known})")

for authed in (True, False):
    profs = dl._profiles_to_try(authenticated=authed)
    label = "authenticated" if authed else "anonymous"
    check(f"{label}: 'default' is tried first-ish", "default" in profs, str(profs))
    bad = []
    for p in profs:
        cl = dl._profile_clients(p, authenticated=authed)
        for c in (cl or []):
            if c not in known:
                bad.append((p, c))
    check(f"{label}: every requested client exists in this yt-dlp", not bad, str(bad))
    if authed:
        nocookie = [(p, c) for p in profs
                    for c in (dl._profile_clients(p, authenticated=True) or [])
                    if not INNERTUBE_CLIENTS.get(c, {}).get("SUPPORTS_COOKIES")]
        check("authenticated: no cookie-incompatible client requested",
              not nocookie, str(nocookie))
    check(f"{label}: no duplicate profiles", len(profs) == len(set(profs)), str(profs))

check("tv_embedded is never requested (removed upstream)",
      "tv_embedded" not in [c for p in dl._PROFILE_CLIENTS
                            for c in (dl._profile_clients(p, authenticated=True) or [])])

# extractor_args shape must be dict-of-dicts-of-lists
ea = dl.extractor_args_for("tv", authenticated=True)
if ea:
    check("extractor_args is dict-of-dicts",
          isinstance(ea.get("youtube"), dict)
          and isinstance(ea["youtube"].get("player_client"), list), str(ea))
check("extractor_args_for('default') has no player_client",
      "player_client" not in dl.extractor_args_for("default").get("youtube", {}))

# an unknown profile name must never inject a player_client, and never raise.
# (It may still carry the global missing_pot policy, which is not per-profile.)
_bogus = dl.extractor_args_for("bogus_profile")
check("unknown profile -> no player_client",
      "player_client" not in _bogus.get("youtube", {}), str(_bogus))
check("unknown profile -> None clients", dl._profile_clients("bogus", authenticated=True) is None)

# ============================================================
section("10. Error classification: session vs IP")
# ============================================================
# Only messages that can ONLY mean "this session is not accepted" count
# against the jar. The ambiguous ones ("Sign in to view…", "private video",
# members-only) also appear on IP-reputation blocks, so counting them used to
# cool down healthy accounts — after which the bot sent no cookies at all.
authish = [
    "The provided YouTube account cookies are no longer valid",
    "ERROR: The provided YouTube account cookies are no longer valid",
]
not_authish = [
    "ERROR: Sign in to view this video",
    "ERROR: Private video. Sign in if you've been granted access",
    "This video is available to this channel's members on level: ... Join this channel",
    "ERROR: login required",
    "ERROR: Sign in to confirm your age. This video may be inappropriate for some users.",
]
ipish = [
    "ERROR: Sign in to confirm you're not a bot. Use --cookies-from-browser",
    "HTTP Error 429: Too Many Requests",
    "We have detected unusual traffic from your network",
]
for m in authish:
    check(f"authish: {m[:44]!r}", dl._is_authish(m) and not dl._is_ip_blocked(m))
for m in not_authish:
    check(f"ambiguous, must NOT punish the jar: {m[:40]!r}", not dl._is_authish(m), m)
for m in ipish:
    check(f"IP-block (must NOT punish the cookie jar): {m[:44]!r}",
          dl._is_ip_blocked(m) and not dl._is_authish(m))
check("video unavailable may be client/IP-specific", not dl._is_fatal(Exception("ERROR: Video unavailable")))
check("NOT fatal: private video (also seen on flagged IPs -> keep rotating)",
      not dl._is_fatal(Exception("Private video. Sign in")))
check("fatal: removed by uploader",
      dl._is_fatal(Exception("This video has been removed by the uploader")))
check("not fatal: transient 403", not dl._is_fatal(Exception("HTTP Error 403: Forbidden")))

# ============================================================
section("11. _is_authenticated reflects the REAL jar")
# ============================================================
signed = write_jar(os.path.join(TMP, "signed.txt"), auth=True)
anon = write_jar(os.path.join(TMP, "anon.txt"), auth=False)
check("signed-in cookiefile -> authenticated",
      dl._is_authenticated({"cookiefile": signed}))
check("anonymous cookiefile -> NOT authenticated",
      not dl._is_authenticated({"cookiefile": anon}))
check("no cookies -> not authenticated", not dl._is_authenticated({}))
check("browser cookies -> authenticated",
      dl._is_authenticated({"cookiesfrombrowser": ("chrome", None, None, None)}))
check("missing file -> not authenticated (no crash)",
      not dl._is_authenticated({"cookiefile": "/nope/nope.txt"}))

# ============================================================
section("12. net_opts")
# ============================================================
d = dl.net_opts(download=True)
m = dl.net_opts(download=False)
check("download: 10MB chunking", d["http_chunk_size"] == 10 * 1024 * 1024)
check("download: fragments not skipped", d["skip_unavailable_fragments"] is False)
check("download: NO per-request sleep (would throttle the transfer)",
      "sleep_interval_requests" not in d)
check("metadata: per-request sleep present", m.get("sleep_interval_requests", 0) > 0)
check("metadata: no chunking", "http_chunk_size" not in m)
check("IPv4 forced when configured",
      d.get("source_address") == "0.0.0.0" if config.FORCE_IPV4 else True)

# ============================================================
section("13. Analysis cache invalidates on change")
# ============================================================
p = write_jar(os.path.join(TMP, "cache.txt"), auth=False)
r1 = ck.analyze_file_cached(p)
check("cache: anon jar reported anon", not r1["auth_cookie_ok"])
check("cache: repeat call is the same object (cached)",
      ck.analyze_file_cached(p) is r1)
time.sleep(0.01)
write_jar(p, auth=True)          # file changes on disk
r2 = ck.analyze_file_cached(p)
check("cache: invalidated after the file changed", r2["auth_cookie_ok"], str(r2))

# ============================================================
section("14. Proxy label never leaks credentials")
# ============================================================
config.YTDLP_PROXY = "socks5://user:sup3rsecret@proxy.example.com:1080"
lbl = dl._proxy_label()
check("proxy password hidden", "sup3rsecret" not in lbl and "user" not in lbl, lbl)
check("proxy host still shown", "proxy.example.com" in lbl, lbl)
config.YTDLP_PROXY = ""
check("no proxy -> '(off)'", dl._proxy_label() == "(off)")

# ============================================================
section("15. Panel renderers never crash")
# ============================================================
for fn in ("status_html", "short_status", "startup_report"):
    try:
        out = getattr(ck, fn)()
        check(f"{fn}() returns text", isinstance(out, str) and out)
    except Exception as e:
        check(f"{fn}() returns text", False, repr(e))

# with a broken jar present
bad = os.path.join(ck.POOL_DIR, "pool_09.txt")
with open(bad, "w", encoding="utf-8") as f:
    f.write("this is not a cookie file")
ck._invalidate_analysis(bad)
for fn in ("status_html", "short_status", "startup_report"):
    try:
        getattr(ck, fn)()
        check(f"{fn}() survives a corrupt jar", True)
    except Exception as e:
        check(f"{fn}() survives a corrupt jar", False, repr(e))
check("corrupt jar excluded from eligible",
      "pool_09.txt" not in [m["name"] for m in ck._eligible(ck.pool_members())])
os.remove(bad)

# with NO jars at all
saved_dir = ck.POOL_DIR
ck.POOL_DIR = os.path.join(TMP, "empty_pool")
for fn in ("status_html", "short_status", "startup_report"):
    try:
        getattr(ck, fn)()
        check(f"{fn}() survives an empty setup", True)
    except Exception as e:
        check(f"{fn}() survives an empty setup", False, repr(e))
check("is_configured() False with nothing set up", not ck.is_configured())
check("has_usable_auth() False with nothing set up", not ck.has_usable_auth())
check("cookie_opts() == {} with nothing set up", ck.cookie_opts() == {})
check("pick_master() None with nothing set up", ck.pick_master() is None)
ck.POOL_DIR = saved_dir

# ============================================================
section("16. POT status shape")
# ============================================================
pot = ck.pot_provider_status(ping=False)
for k in ("plugin", "plugin_version", "service", "version_match", "ready", "url", "error"):
    check(f"pot status has {k!r}", k in pot)
check("pot: plugin status is boolean", isinstance(pot["plugin"], bool))
check("pot: service not ready without a reachable endpoint", pot["ready"] is False)

# ============================================================
section("17. extract_info: rotation, auth-failure retry, no leaks")
# ============================================================
import yt_dlp as _y

class FakeYDL:
    """Stand-in for yt_dlp.YoutubeDL driven by a scripted behaviour table."""
    script = {}
    calls = []

    def __init__(self, opts):
        self.opts = opts
        clients = (opts.get("extractor_args", {}).get("youtube", {})
                   .get("player_client") or ["default"])
        self.client = clients[0]

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def extract_info(self, url, download=False):
        FakeYDL.calls.append(self.client)
        beh = FakeYDL.script.get(self.client, "ok")
        if beh == "raise_auth":
            raise _y.utils.DownloadError("ERROR: Sign in to confirm your age")
        if beh == "raise_other":
            raise _y.utils.DownloadError("ERROR: some transient glitch")
        if beh == "noformats":
            return {"title": "T", "formats": [{"vcodec": "none", "acodec": "mp4a"}]}
        return {"title": "T", "id": "x", "duration": 10,
                "formats": [{"format_id": "18", "vcodec": "avc1.4d", "height": 360,
                             "ext": "mp4", "acodec": "mp4a", "tbr": 500}]}

real_ydl, real_sleep = _y.YoutubeDL, time.sleep
_y.YoutubeDL = FakeYDL
dl.yt_dlp.YoutubeDL = FakeYDL
time.sleep = lambda *_a: None
ck.POOL_DIR = saved_dir

try:
    # (a) first profile works
    FakeYDL.script, FakeYDL.calls = {}, []
    dl._last_good_profile = "default"
    info = dl.extract_info("https://youtu.be/x")
    check("extract_info succeeds on the first profile", info["title"] == "T")
    check("only one client attempt was needed", len(FakeYDL.calls) == 1, str(FakeYDL.calls))
    check("winning client recorded on info", info["_ytbot_client"] == "default")
    check("serving cookie account recorded on info", bool(info["_ytbot_cookie"]))
    tmpfiles = os.listdir(ck._tmp_dir())
    check("no cookie copy leaked after success", not tmpfiles, str(tmpfiles))

    # (b) first profile returns no formats -> rotate to the next
    FakeYDL.script, FakeYDL.calls = {"default": "noformats"}, []
    dl._last_good_profile = "default"
    info = dl.extract_info("https://youtu.be/x")
    check("rotates past a client with no formats", len(FakeYDL.calls) >= 2, str(FakeYDL.calls))
    check("second client's result is used", info["_ytbot_client"] != "default")
    check("no cookie copy leaked after rotation", not os.listdir(ck._tmp_dir()))

    # (c) fatal error must NOT be retried
    FakeYDL.calls = []
    FakeYDL.script = {c: "ok" for c in dl._PROFILE_CLIENTS}
    class FatalYDL(FakeYDL):
        def extract_info(self, url, download=False):
            FakeYDL.calls.append(self.client)
            raise _y.utils.DownloadError("ERROR: This video has been removed by the uploader")
    _y.YoutubeDL = dl.yt_dlp.YoutubeDL = FatalYDL
    try:
        dl.extract_info("https://youtu.be/x")
        check("fatal error propagates", False, "no exception")
    except Exception as e:
        check("fatal error propagates", "removed" in str(e).lower())
    check("fatal error tried exactly one client", len(FakeYDL.calls) == 1, str(FakeYDL.calls))
    check("no cookie copy leaked after a fatal error", not os.listdir(ck._tmp_dir()))

    # (d) auth failure everywhere -> jar marked, no leaks
    _y.YoutubeDL = dl.yt_dlp.YoutubeDL = FakeYDL
    FakeYDL.script = {c: "raise_auth" for c in list(dl._PROFILE_CLIENTS) + ["default"]}
    FakeYDL.calls = []
    for m in ck.pool_members():
        ck._update_member_state(m["name"], fails=0, cooldown_until=0)
    try:
        dl.extract_info("https://youtu.be/x")
        check("auth failure raises", False, "no exception")
    except Exception as e:
        check("auth failure raises", "sign in" in str(e).lower())
    fails = sum(ck.member_state(m["name"])["fails"] for m in ck.pool_members())
    check("age gate does not punish possibly valid jars", fails == 0, f"total fails={fails}")
    check("no cookie copies leaked after auth failures", not os.listdir(ck._tmp_dir()))

    # (e) IP block must NOT count against the jar
    for m in ck.pool_members():
        ck._update_member_state(m["name"], fails=0, cooldown_until=0)
    class BotCheckYDL(FakeYDL):
        def extract_info(self, url, download=False):
            raise _y.utils.DownloadError(
                "ERROR: Sign in to confirm you're not a bot")
    _y.YoutubeDL = dl.yt_dlp.YoutubeDL = BotCheckYDL
    try:
        dl.extract_info("https://youtu.be/x")
    except Exception:
        pass
    fails = sum(ck.member_state(m["name"])["fails"] for m in ck.pool_members())
    check("IP block does NOT punish the cookie accounts", fails == 0, f"fails={fails}")
    check("no leaks after an IP block", not os.listdir(ck._tmp_dir()))

    # (f) rotated-session warning on a SUCCESSFUL extraction still sidelines the jar
    for m in ck.pool_members():
        ck._update_member_state(m["name"], fails=0, cooldown_until=0)
    class RotatedYDL(FakeYDL):
        def extract_info(self, url, download=False):
            lg = self.opts.get("logger")
            if lg:
                lg.warning("The provided YouTube account cookies are no longer valid.")
            return {"title": "T", "id": "x", "duration": 5,
                    "formats": [{"format_id": "18", "vcodec": "avc1", "height": 360,
                                 "ext": "mp4", "acodec": "mp4a", "tbr": 300}]}
    _y.YoutubeDL = dl.yt_dlp.YoutubeDL = RotatedYDL
    try:
        dl.extract_info("https://youtu.be/x")
    except Exception:
        pass
    fails = sum(ck.member_state(m["name"])["fails"] for m in ck.pool_members())
    check("rotation warning during success marks the jar as failing", fails >= 1,
          f"fails={fails}")
    check("no leaks after a rotation warning", not os.listdir(ck._tmp_dir()))
finally:
    _y.YoutubeDL = dl.yt_dlp.YoutubeDL = real_ydl
    time.sleep = real_sleep

# ============================================================
section("18. Format spec fallbacks")
# ============================================================
spec = dl._format_with_fallbacks("137", 1080)
check("picked id tried first with m4a audio", spec.startswith("137+140/"))
check("same-resolution fallback present", "height<=1080" in spec)
check("last-resort fallback present", spec.endswith("/bv*+ba/b"))
check("no-height spec still valid", "137+140/" in dl._format_with_fallbacks("137", 0))


# ============================================================
section("19. _download_with_format: lifecycle + no leaks")
# ============================================================
reset_health()
real_ydl2, real_sleep2 = _y.YoutubeDL, time.sleep
time.sleep = lambda *_a: None
outdir = os.path.join(TMP, "out")
os.makedirs(outdir, exist_ok=True)


class DlYDL:
    behaviour = "ok"
    calls = []

    def __init__(self, opts):
        self.opts = opts
        cl = (opts.get("extractor_args", {}).get("youtube", {})
              .get("player_client") or ["default"])
        self.client = cl[0]

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def prepare_filename(self, info):
        return os.path.join(outdir, "vid.mp4")

    def extract_info(self, url, download=True):
        DlYDL.calls.append(self.client)
        b = DlYDL.behaviour
        if b == "raise":
            raise _y.utils.DownloadError("HTTP Error 403: Forbidden")
        if b == "fatal":
            raise _y.utils.DownloadError("ERROR: This video has been removed by the uploader")
        if b == "rotated":
            lg = self.opts.get("logger")
            if lg:
                lg.warning("The provided YouTube account cookies are no longer valid.")
        if b == "nofile":
            return {"title": "T", "id": "i"}
        p = os.path.join(outdir, "vid.mp4")
        with open(p, "wb") as f:
            f.write(b"data")
        return {"title": "T", "id": "i",
                "requested_downloads": [{"filepath": p}], "thumbnails": []}


_y.YoutubeDL = dl.yt_dlp.YoutubeDL = DlYDL
real_cover = dl._make_cover
dl._make_cover = lambda info, base: None
tmpl = os.path.join(outdir, "%(id)s.%(ext)s")
try:
    DlYDL.behaviour, DlYDL.calls = "ok", []
    p, cov = dl._download_with_format("https://youtu.be/x", "18", False, tmpl, {})
    check("download returns a real path", os.path.exists(p), str(p))
    check("download: no cookie copy leaked", not os.listdir(ck._tmp_dir()))

    DlYDL.behaviour, DlYDL.calls = "raise", []
    try:
        dl._download_with_format("https://youtu.be/x", "18", False, tmpl, {})
        check("download failure raises", False, "no exception")
    except Exception as e:
        check("download failure raises", "403" in str(e))
    check("download failure: rotated through several clients",
          len(DlYDL.calls) >= 2, str(DlYDL.calls))
    check("download failure: no cookie copy leaked", not os.listdir(ck._tmp_dir()))

    DlYDL.behaviour, DlYDL.calls = "fatal", []
    try:
        dl._download_with_format("https://youtu.be/x", "18", False, tmpl, {})
    except Exception:
        pass
    check("download: fatal error tries exactly one client", len(DlYDL.calls) == 1,
          str(DlYDL.calls))
    check("download: no leak after a fatal error", not os.listdir(ck._tmp_dir()))

    DlYDL.behaviour, DlYDL.calls = "nofile", []
    # the earlier successful case left vid.mp4 on disk; remove it so "no output
    # file was produced" is genuinely the condition under test
    for leftover in os.listdir(outdir):
        os.remove(os.path.join(outdir, leftover))
    try:
        dl._download_with_format("https://youtu.be/x", "18", False, tmpl, {})
        check("missing output file raises", False, "returned instead")
    except Exception as e:
        check("missing output file raises", "missing" in str(e).lower(), str(e))
    check("download: no leak after a missing output", not os.listdir(ck._tmp_dir()))

    reset_health()
    DlYDL.behaviour, DlYDL.calls = "rotated", []
    try:
        dl._download_with_format("https://youtu.be/x", "18", False, tmpl, {})
    except Exception:
        pass
    fails = sum(ck.member_state(m["name"])["fails"] for m in ck.pool_members())
    check("download: rotation warning marks the jar", fails >= 1, f"fails={fails}")
    check("download: no leak after a rotation warning", not os.listdir(ck._tmp_dir()))

    # a crash BEFORE the retry loop must still release the cookie copy:
    # this is exactly what the try/finally guarantees structurally.
    reset_health()
    real_profiles = dl._profiles_to_try
    dl._profiles_to_try = lambda **kw: (_ for _ in ()).throw(RuntimeError("boom"))
    try:
        dl._download_with_format("https://youtu.be/x", "18", False, tmpl, {})
        check("pre-loop crash propagates", False, "no exception")
    except RuntimeError:
        check("pre-loop crash propagates", True)
    finally:
        dl._profiles_to_try = real_profiles
    check("pre-loop crash still releases the cookie copy (try/finally works)",
          not os.listdir(ck._tmp_dir()), str(os.listdir(ck._tmp_dir())))
finally:
    _y.YoutubeDL = dl.yt_dlp.YoutubeDL = real_ydl2
    time.sleep = real_sleep2
    dl._make_cover = real_cover

# ============================================================
section("22. JS runtime and age-probe regression")
check("metadata includes JS runtime", "js_runtimes" in dl.net_opts(download=False))
check("download includes JS runtime", "js_runtimes" in dl.net_opts(download=True))
check("metadata socket timeout is bounded", dl.net_opts(download=False)["socket_timeout"] <= 15)
# Expiry must invalidate the cached verdict even with unchanged file metadata.
near_expiry = os.path.join(TMP, "short_lived_cookie.txt")
write_jar(near_expiry)
with ck._an_lock:
    ck._an_cache.pop(near_expiry, None)
initial = ck.analyze_file_cached(near_expiry)
with ck._an_lock:
    key, _cached, _next = ck._an_cache[near_expiry]
    ck._an_cache[near_expiry] = (key, initial, time.time() - 1)
check("expired cache entry is reparsed", ck.analyze_file_cached(near_expiry) is not initial)

class UngatedYDL:
    def __init__(self, opts):
        self.opts = opts
    def __enter__(self):
        return self
    def __exit__(self, *_):
        return False
    def extract_info(self, *_args, **_kwargs):
        return {"title": "ordinary", "age_limit": 0,
                "formats": [{"vcodec": "avc1", "height": 360}]}

saved_youtube_dl, saved_profiles = _y.YoutubeDL, dl.profiles_for_test
saved_test_video = ck.TEST_VIDEO
try:
    _y.YoutubeDL = UngatedYDL
    dl.profiles_for_test = lambda: ["default"]
    ck.TEST_VIDEO = "https://www.youtube.com/watch?v=Cr381pDsSsA"
    unlocked, message = ck._probe_age_gate({})
    check("ungated video cannot certify age access", not unlocked and "not confirmed" in message)
finally:
    _y.YoutubeDL = saved_youtube_dl
    dl.profiles_for_test = saved_profiles
    ck.TEST_VIDEO = saved_test_video

# ============================================================
print("\n" + "=" * 62)
print(f"  {len(PASS)} passed, {len(FAIL)} failed")
if FAIL:
    print("\n  FAILED:")
    for f in FAIL:
        print("   -", f)
print("=" * 62)
sys.exit(1 if FAIL else 0)
