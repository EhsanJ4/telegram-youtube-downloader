"""Integration tests for the handler layer against the reworked cookie API.

These exercise the code paths that CONSUME the report dicts / functions I
changed (admin cookie panel, diagnose renderer, restricted-video alert, video
preview), using fake Telegram objects. A signature or dict-key mismatch would
show up here as an exception, which py_compile can never catch.

Run: python3 tests/test_handlers_integration.py
"""
import asyncio
import os
import sys
import tempfile
import time

BOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, os.path.abspath(BOT))

TMP = tempfile.mkdtemp(prefix="ytbot_h_")
os.environ.update(
    BOT_TOKEN="123:ABC", ADMIN_IDS="42",
    DOWNLOAD_DIR=os.path.join(TMP, "dl"), DB_PATH=os.path.join(TMP, "b.db"),
    COOKIES_FILE="", COOKIES_FROM_BROWSER="",
)

import config            # noqa: E402
import database as db    # noqa: E402
db.init()

import cookies as ck     # noqa: E402
import downloader as dl  # noqa: E402
import handlers.admin_handlers as ah   # noqa: E402
import handlers.user_handlers as uh    # noqa: E402

PASS, FAIL = [], []


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name)
    print(f"{'✅' if cond else '❌'} {name}" + (f"  — {extra}" if extra and not cond else ""))


def section(t):
    print(f"\n\033[1m=== {t} ===\033[0m")


# ---- fake Telegram plumbing -------------------------------
class FakeMsg:
    def __init__(self, text=""):
        self.texts, self.kwargs = [], []
        self.text = text

    async def edit_text(self, text, **kw):
        self.texts.append(text)
        self.kwargs.append(kw)
        return self

    async def reply_text(self, text, **kw):
        self.texts.append(text)
        self.kwargs.append(kw)
        return self

    @property
    def last(self):
        return self.texts[-1] if self.texts else ""


class FakeQuery:
    def __init__(self, data=""):
        self.data = data
        self.message = FakeMsg()
        self.answers = []

    async def edit_message_text(self, text, **kw):
        return await self.message.edit_text(text, **kw)

    async def answer(self, text="", **kw):
        self.answers.append(text)


class FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, **kw):
        self.sent.append((chat_id, text, kw))

    async def send_chat_action(self, *a, **kw):
        pass


class FakeCtx:
    def __init__(self):
        self.bot = FakeBot()
        self.user_data = {}


def jar(auth=True, sap="AAA", expired=False):
    exp = int(time.time()) + (-86400 if expired else 86400 * 30)
    if auth:
        return ("# Netscape HTTP Cookie File\n"
                f".youtube.com\tTRUE\t/\tTRUE\t{exp}\tLOGIN_INFO\tAFm\n"
                f".youtube.com\tTRUE\t/\tTRUE\t{exp}\t__Secure-3PAPISID\t{sap}\n"
                f".youtube.com\tTRUE\t/\tTRUE\t{exp}\tSID\ts\n")
    return ("# Netscape HTTP Cookie File\n"
            f".youtube.com\tTRUE\t/\tFALSE\t{exp}\tYSC\t{sap}\n")


run = asyncio.get_event_loop().run_until_complete

# ============================================================
section("1. Admin cookie panel renders for every jar state")
# ============================================================
ck.POOL_DIR = os.path.join(TMP, "pool")
os.makedirs(ck.POOL_DIR, exist_ok=True)

for label, data in (("signed-in", jar(True, "AAA")),
                    ("anonymous", jar(False, "BBB")),
                    ("expired", jar(True, "CCC", expired=True))):
    ok, rep, name = ck.pool_add(data.encode())
    check(f"pool_add accepts the {label} jar", ok, str(rep["issues"]))

q = FakeQuery()
try:
    run(ah._show_cookies(q))
    check("_show_cookies() renders", bool(q.message.last), q.message.last[:80])
    check("panel names the pool", "pool" in q.message.last.lower())
except Exception as e:
    check("_show_cookies() renders", False, repr(e))

for m in ck.pool_members():
    q = FakeQuery()
    try:
        run(ah._show_cookie_member(q, m["name"]))
        txt = q.message.last
        check(f"_show_cookie_member({m['name']}) renders", bool(txt))
        check(f"  {m['name']}: reports sign-in state", "Signed in:" in txt, txt[:150])
    except Exception as e:
        check(f"_show_cookie_member({m['name']}) renders", False, repr(e))

# a jar whose file vanished must not crash the panel
gone = os.path.join(ck.POOL_DIR, "pool_09.txt")
open(gone, "w").write(jar(True, "ZZZ"))
ck._invalidate_analysis(gone)
name_gone = "pool_09.txt"
os.remove(gone)
q = FakeQuery()
try:
    run(ah._show_cookie_member(q, name_gone))
    check("panel survives a vanished jar", True)
except Exception as e:
    check("panel survives a vanished jar", False, repr(e))

# ============================================================
section("2. Cookie upload flow (on_admin_document -> pool_add)")
# ============================================================
# Exercise the message-building branches of the upload handler directly by
# replaying what it does with pool_add's report.
for label, data, want in (("signed-in", jar(True, "N1"), "signed-in session"),
                          ("anonymous", jar(False, "N2"), "NOT a signed-in"),
                          ("expired", jar(True, "N3", expired=True), "EXPIRED")):
    ok, report, member = ck.pool_add(data.encode())
    if not ok:
        check(f"upload report for the {label} jar", False, str(report["issues"]))
        continue
    if report.get("auth_cookie_ok"):
        login = "✅ signed-in session (age-restricted videos can work)"
    elif report.get("expired_login"):
        login = "⚠️ login cookies EXPIRED — re-export them"
    else:
        missing = ", ".join(report.get("missing_auth", [])) or "login cookies"
        login = (f"⚠️ NOT a signed-in session (missing {missing}) — "
                 f"age-restricted videos will still fail")
    check(f"upload message for the {label} jar says the right thing",
          want in login, login)

# ============================================================
section("3. Diagnose renderer handles every report shape")
# ============================================================
def diag_report(**over):
    base = {
        "url": "https://youtu.be/abc", "cookie_member": "pool_01.txt",
        "authenticated": True, "age_limit": 18, "session_rotated": False,
        "proxy": "(off)", "ipv4": True,
        "pot_plugin": True, "pot_service": True, "pot_ready": True,
        "pot_error": "",
        "results": [{"profile": "default", "ok": True, "formats": 12, "error": ""}],
    }
    base.update(over)
    return base


scenarios = {
    "all good": diag_report(),
    "IP flagged": diag_report(results=[{"profile": "default", "ok": False, "formats": 0,
                                        "error": "Sign in to confirm you're not a bot  [IP flagged, not the cookies]"}]),
    "not authenticated": diag_report(authenticated=False,
                                     results=[{"profile": "default", "ok": False,
                                               "formats": 0, "error": "Sign in to confirm your age"}]),
    "session rotated": diag_report(session_rotated=True),
    # age_limit 0 => not an age-gate problem, so the POT hint must win
    "pot down": diag_report(pot_ready=False, pot_error="service unreachable",
                            age_limit=0,
                            results=[{"profile": "default", "ok": False, "formats": 0,
                                      "error": "no video formats returned"}]),
    # a gated video that nothing could unlock => age-verification hint
    "age gate unbeatable": diag_report(age_limit=18,
                                       results=[{"profile": "default", "ok": False,
                                                 "formats": 0, "error": "no video formats returned"}]),
    "pot missing": diag_report(pot_plugin=False, pot_service=None, pot_ready=False,
                               pot_error="plugin not installed"),
    "no results": diag_report(results=[]),
}

for label, report in scenarios.items():
    async def go(rep=report):
        import handlers.admin_handlers as m
        ctx = FakeCtx()
        upd = type("U", (), {})()
        upd.message = FakeMsg("https://youtu.be/abc")
        upd.effective_user = type("X", (), {"id": 42})()

        class DLM:
            @staticmethod
            def is_youtube_url(t):
                return True

            @staticmethod
            async def adiagnose(t):
                return rep
        real = sys.modules["downloader"]
        sys.modules["downloader"] = DLM
        try:
            ctx.user_data[m.AWAIT] = "cookies_diag"
            await m.process_admin_input(upd, ctx)
        finally:
            sys.modules["downloader"] = real
        return upd.message
    try:
        msg = run(go())
        rendered = msg.texts[-1] if msg.texts else ""
        check(f"diagnose renders: {label}", bool(rendered), str(msg.texts))
        check(f"  {label}: includes a 💡 hint", "💡" in rendered, rendered[-200:])
    except Exception as e:
        check(f"diagnose renders: {label}", False, repr(e))

# check the hint actually matches the cause
async def hint_for(rep):
    import handlers.admin_handlers as m
    ctx = FakeCtx()
    upd = type("U", (), {})()
    upd.message = FakeMsg("https://youtu.be/abc")
    upd.effective_user = type("X", (), {"id": 42})()

    class DLM:
        @staticmethod
        def is_youtube_url(t):
            return True

        @staticmethod
        async def adiagnose(t):
            return rep
    real = sys.modules["downloader"]
    sys.modules["downloader"] = DLM
    try:
        ctx.user_data[m.AWAIT] = "cookies_diag"
        await m.process_admin_input(upd, ctx)
    finally:
        sys.modules["downloader"] = real
    return upd.message.texts[-1]

t = run(hint_for(scenarios["IP flagged"]))
check("IP-flagged hint blames the IP, not the cookies",
      "IP is being challenged" in t and "will not help" in t, t[-260:])
t = run(hint_for(scenarios["not authenticated"]))
check("unauthenticated hint asks for a signed-in cookies.txt",
      "No signed-in session" in t, t[-260:])
t = run(hint_for(scenarios["pot down"]))
check("pot-down hint points at the PO Token provider",
      "PO Token provider" in t, t[-260:])
t = run(hint_for(scenarios["age gate unbeatable"]))
check("unbeatable age gate -> advises an age/ID-verified account",
      "age/ID-verified" in t, t[-260:])
t = run(hint_for(scenarios["session rotated"]))
check("rotated-session warning is surfaced", "rotated this session" in t, t[-300:])

# ============================================================
section("4. Restricted-video admin alert picks the right diagnosis")
# ============================================================
async def alert(raw, kind):
    ctx = FakeCtx()
    db.set_setting("cookie_alert_ts", "0")
    await uh._alert_admins_restricted(ctx, "https://youtu.be/x", kind, raw, force=True)
    return ctx.bot.sent[0][1] if ctx.bot.sent else ""


# _classify_extract_error must bucket the IP/bot check separately from a real
# age/sign-in wall: same-looking errors, opposite fixes.
cls = uh._classify_extract_error
for raw_msg, want_kind in (
        ("ERROR: Sign in to confirm you\u2019re not a bot. Use --cookies", "ip_blocked"),
        ("ERROR: Sign in to confirm you're not a bot. Use --cookies", "ip_blocked"),
        ("HTTP Error 429: Too Many Requests", "ip_blocked"),
        ("We have detected unusual traffic from your network", "ip_blocked"),
        ("ERROR: Sign in to confirm your age", "auth"),
        ("The provided YouTube account cookies are no longer valid", "auth"),
        ("This video is available to members-only", "auth"),
        ("does not look like a Netscape format cookies file", "cookie_file"),
        ("ERROR: Requested format is not available", "formats"),
        ("Some totally unrelated network glitch", "other"),
):
    got = cls(raw_msg.lower())
    check(f"classify {raw_msg[:46]!r} -> {want_kind}", got == want_kind, f"got {got!r}")

# the user-facing copy for an IP block must NOT blame the video
async def user_msg(kind):
    st = FakeMsg()
    ctx = FakeCtx()
    usr = type("X", (), {"id": 7})()
    real = dl.aextract_info
    async def boom(u):
        raise RuntimeError({"ip_blocked": "Sign in to confirm you're not a bot",
                            "auth": "Sign in to confirm your age"}[kind])
    dl.aextract_info = boom
    try:
        await uh._safe_extract(ctx, "https://youtu.be/x", st, usr)
    finally:
        dl.aextract_info = real
    return st.last

t = run(user_msg("ip_blocked"))
check("IP block: user is told the SERVER is rate-limited",
      "rate-limiting this server" in t, t)
check("IP block: user is explicitly told the video is fine",
      "video itself is fine" in t, t)
check("IP block: user is NOT told the video needs age verification",
      "age verification" not in t, t)
t = run(user_msg("auth"))
check("real age wall: user IS told about sign-in / age verification",
      "age verification" in t, t)

cases = [
    ("Sign in to confirm you're not a bot", "ip_blocked", "IP", "SERVER'S IP"),
    ("The provided YouTube account cookies are no longer valid", "auth",
     "rotated", "rotated/invalidated"),
    ("HTTP Error 403: Forbidden", "stream_cut", "stream", "cut mid-download"),
    ("cookies file is malformed netscape", "cookie_file", "file", "malformed"),
    ("Requested format is not available", "formats", "formats", "no downloadable formats"),
    ("Sign in to confirm your age", "auth", "auth wall", "age-verification wall"),
]
for raw, kind, label, want in cases:
    try:
        txt = run(alert(raw, kind))
        check(f"alert ({label}) mentions {want!r}", want in txt, txt[:240])
    except Exception as e:
        check(f"alert ({label}) renders", False, repr(e))

# with a signed-in jar present, the age-wall advice must change
txt = run(alert("Sign in to confirm your age", "auth"))
check("age wall + signed-in jar -> advises age/ID verification",
      "age/ID-verified" in txt or "age-verified" in txt, txt[:300])

# and with no cookies at all
saved_pool = ck.POOL_DIR
ck.POOL_DIR = os.path.join(TMP, "empty")
txt = run(alert("Sign in to confirm your age", "auth"))
check("age wall + no cookies -> advises uploading cookies",
      "no cookies configured" in txt, txt[:300])
ck.POOL_DIR = saved_pool

# ============================================================
section("5. Video preview caption formatting (the user-visible fix)")
# ============================================================
class FakeStatus(FakeMsg):
    pass


def preview(info, subs_available=True, limit_gb=10, used_gb=2.1):
    db.set_setting("daily_limit_bytes", str(int(limit_gb * 1024 ** 3)))
    st = FakeStatus()
    ctx = FakeCtx()
    upd = type("U", (), {})()
    upd.effective_user = type("X", (), {"id": 7})()

    real_subs = uh.subs.build_subtitle_options
    real_used = db.daily_bytes_used
    uh.subs.build_subtitle_options = lambda i: (["en"] if subs_available else [])
    db.daily_bytes_used = lambda uid: int(used_gb * 1024 ** 3)
    try:
        run(uh._present_video(upd, ctx, "https://youtu.be/x", info, st))
    finally:
        uh.subs.build_subtitle_options = real_subs
        db.daily_bytes_used = real_used
    return st.last


full = {
    "title": "Rick Astley - Never Gonna Give You Up",
    "view_count": 1_600_000_000, "like_count": 18_200_000,
    "duration": 213, "uploader": "Rick Astley", "upload_date": "20091025",
    "formats": [{"format_id": "137", "vcodec": "avc1.640028", "height": 1080,
                 "ext": "mp4", "acodec": "none", "tbr": 4500, "filesize": 120_000_000},
                {"format_id": "140", "vcodec": "none", "acodec": "mp4a",
                 "ext": "m4a", "filesize": 3_400_000}],
    "thumbnails": [{"url": "http://x/t.jpg", "width": 1280, "height": 720}],
}

cap = preview(full)
lines = cap.split("\n")
print("\n--- rendered preview ---")
for i, l in enumerate(lines, 1):
    print(f"  {i:2}| {l if l else '⟨blank⟩'}")
print("--- end ---\n")

check("title is the first line", lines[0].startswith("🎬"), lines[0][:60])
check("BLANK LINE right after the title (requirement 1a)", lines[1] == "",
      repr(lines[:3]))
qi = next((i for i, l in enumerate(lines) if "Today used" in l), -1)
check("quota line present", qi > 0)
check("BLANK LINE before the Today-used block (requirement 1b)",
      qi > 0 and lines[qi - 1] == "", repr(lines[max(0, qi - 2):qi + 1]))
check("subtitle line sits directly above that blank line (requirement 1b)",
      qi >= 2 and "Subtitles" in lines[qi - 2], repr(lines[qi - 2] if qi >= 2 else None))
check("'Today used:' uses a COLON (requirement 1c)", "Today used: " in cap,
      lines[qi] if qi > 0 else "")
check("quota value follows the colon", "Today used: 2.1 GB" in cap,
      lines[qi] if qi > 0 else "")
check("no triple newline anywhere", "\n\n\n" not in cap)
check("quality hint block still present", "Pick a quality" in cap)

# minimal metadata: the blank lines must still be right
minimal = {"title": "Minimal", "duration": 65, "uploader": "Someone",
           "formats": full["formats"], "thumbnails": []}
cap2 = preview(minimal, subs_available=False)
l2 = cap2.split("\n")
print("--- minimal preview ---")
for i, l in enumerate(l2, 1):
    print(f"  {i:2}| {l if l else '⟨blank⟩'}")
print("--- end ---\n")
check("minimal: blank line after title", l2[1] == "", repr(l2[:3]))
qi2 = next((i for i, l in enumerate(l2) if "Today used" in l), -1)
check("minimal: blank line before Today used", qi2 > 0 and l2[qi2 - 1] == "")
check("minimal: no stray empty line where views/date/subs would be",
      "\n\n\n" not in cap2 and l2[2].startswith("⏱"), repr(l2[:5]))
check("minimal: colon still used", "Today used: " in cap2)

# unlimited quota
cap3 = preview(minimal, subs_available=False, limit_gb=0, used_gb=0.5)
check("unlimited quota still uses 'Today used:'", "Today used: " in cap3,
      [l for l in cap3.split("\n") if "Today" in l])
check("unlimited quota says unlimited", "unlimited" in cap3)

# a title containing HTML must be escaped
cap4 = preview({**full, "title": "5 < 6 & <b>bold</b>"})
check("title HTML-escaped", "&lt;b&gt;" in cap4 and "&amp;" in cap4,
      cap4.split("\n")[0])

# ============================================================
print("\n" + "=" * 62)
print(f"  {len(PASS)} passed, {len(FAIL)} failed")
if FAIL:
    print("\n  FAILED:")
    for f in FAIL:
        print("   -", f)
print("=" * 62)
sys.exit(1 if FAIL else 0)
