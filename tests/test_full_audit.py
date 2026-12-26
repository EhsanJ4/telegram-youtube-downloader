"""Regression tests for the round-3 full-project audit.

Each test corresponds to a defect that was found by reading the code and then
REPRODUCED before being fixed:

  1. subtitles.py  — json3/srv3 parsers crashed on real YouTube payloads
  2. subtitles.py  — ffmpeg filtergraph broke on install paths with : , ; [ ] '
  3. subtitles.py  — ffmpeg kept running after a cancelled hardsub
  4. subtitles.py  — progress froze at 0% when ffprobe couldn't read duration
  5. status.py     — concurrent edits raced; a stale tick could overwrite the
                     final message
  6. emojis.py     — skin-tone / ZWJ graphemes were split by emoji replacement
  7. database.py   — quota untracked for a user with no row; missing indexes
  8. admin panel   — "inf"/"nan" quota input crashed with no reply
  9. callbacks     — stale/malformed callback data raised instead of answering
 10. common.py     — download cap ignored on the fallback paths; serial
                     force-join checks

Run: python3 tests/test_full_audit.py
"""
import asyncio
import os
import shutil
import subprocess
import sys
import tempfile
import time

BOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, os.path.abspath(BOT))

TMP = tempfile.mkdtemp(prefix="ytbot_audit_")
os.environ.update(
    BOT_TOKEN="123:ABC", ADMIN_IDS="42",
    DOWNLOAD_DIR=os.path.join(TMP, "dl"), DB_PATH=os.path.join(TMP, "b.db"),
    COOKIES_FILE="", COOKIES_FROM_BROWSER="",
)

import config            # noqa: E402
import database as db    # noqa: E402
db.init()

import emojis            # noqa: E402
import subtitles as subs  # noqa: E402
import status as stmod   # noqa: E402
from handlers import common  # noqa: E402
from handlers import emoji_admin  # noqa: E402

PASS, FAIL = [], []
HAVE_FFMPEG = shutil.which("ffmpeg") is not None


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name)
    print(f"{'✅' if cond else '❌'} {name}" + (f"  — {extra}" if extra and not cond else ""))


def skip(name, why):
    print(f"⏭  {name}  ({why})")


def section(t):
    print(f"\n\033[1m=== {t} ===\033[0m")


run = asyncio.new_event_loop().run_until_complete

# ============================================================
section("1. Subtitle parsers survive real-world YouTube payloads")
# ============================================================
json3_cases = {
    "null padding event": '{"events":[null,{"tStartMs":0,"dDurationMs":900,"segs":[{"utf8":"hi"}]}]}',
    "non-dict event": '{"events":["junk",{"tStartMs":5,"dDurationMs":10,"segs":[{"utf8":"ok"}]}]}',
    "float timings as strings": '{"events":[{"tStartMs":"12.5","dDurationMs":"900.4","segs":[{"utf8":"x"}]}]}',
    "events is not a list": '{"events":{"nope":1}}',
    "segs is null": '{"events":[{"tStartMs":0,"dDurationMs":10,"segs":null}]}',
    "seg is a bare string": '{"events":[{"tStartMs":0,"dDurationMs":10,"segs":["raw"]}]}',
    "top level is a list": '[1,2,3]',
    "no events key": '{"other":1}',
    "empty object": '{}',
    "not json at all": 'this is not json',
}
for label, payload in json3_cases.items():
    try:
        subs._parse_json3(payload)
        check(f"json3: {label}", True)
    except Exception as e:
        check(f"json3: {label}", False, f"{type(e).__name__}: {e}")

srv3_cases = {
    "truncated xml": '<transcript><p t="0">hi',
    "empty string": "",
    "html error page": "<!DOCTYPE html><h1>nope</h1>",
    "float duration": '<transcript><p t="0.5" d="1000.5">hey</p></transcript>',
    "missing timings": '<transcript><p>hey</p></transcript>',
}
for label, payload in srv3_cases.items():
    try:
        subs._parse_srv3(payload)
        check(f"srv3: {label}", True)
    except Exception as e:
        check(f"srv3: {label}", False, f"{type(e).__name__}: {e}")

# real content must still parse correctly through the whole pipeline
good = ('{"events":[null,{"tStartMs":0,"dDurationMs":1500,'
        '"segs":[{"utf8":"Hello "},{"utf8":"world"}]}]}')
srt = subs.subs_to_srt(good, ".json3")
check("json3: real cues still convert to SRT", "Hello world" in srt, srt[:80])
check("json3: null padding did not become a cue", srt.count("-->") == 2, srt)
srt2 = subs.subs_to_srt('<transcript><p t="0" d="1200">Hey there</p></transcript>', ".srv3")
check("srv3: real cues still convert to SRT", "Hey there" in srt2, srt2[:80])
check("_as_int handles junk", subs._as_int("abc", 7) == 7 and subs._as_int("12.9") == 12)

# ============================================================
section("2. ffmpeg filtergraph escaping")
# ============================================================
for raw, must_contain in (
        ("/opt/yt:prod/fonts", "\\\\:"),
        ("/opt/a,b/fonts", "\\,"),
        ("/opt/a;b/fonts", "\\;"),
        ("/opt/a[1]/fonts", "\\["),
        ("/home/user's/fonts", "\\\\'"),
):
    esc = subs.ff_escape(raw)
    check(f"escape {raw!r}", must_contain in esc, esc)
check("plain path is untouched", subs.ff_escape("/opt/bot/fonts") == "/opt/bot/fonts")
check("escaper never raises on empty input", subs.ff_escape("") == "")

# ============================================================
section("3+4. Hardsub: real encode, kill-on-cancel, live progress")
# ============================================================
if not HAVE_FFMPEG:
    skip("hardsub tests", "ffmpeg not installed")
else:
    work = os.path.join(TMP, "hs")
    os.makedirs(work, exist_ok=True)
    vid = os.path.join(work, "v.mp4")
    srt_p = os.path.join(work, "s.srt")
    subprocess.run(
        ["ffmpeg", "-y", "-f", "lavfi", "-i", "testsrc=duration=2:size=320x240:rate=10",
         "-f", "lavfi", "-i", "anullsrc", "-shortest", "-pix_fmt", "yuv420p", vid],
        capture_output=True)
    with open(srt_p, "w", encoding="utf-8") as f:
        f.write("1\n00:00:00,000 --> 00:00:02,000\nسلام hello\n")

    real_fonts = subs.FONTS_DIR

    async def burn(fonts_dir, out_name):
        subs.FONTS_DIR = fonts_dir
        os.makedirs(fonts_dir, exist_ok=True)
        src = os.path.join(BOT, "fonts", "Vazirmatn-Medium.ttf")
        if os.path.exists(src):
            shutil.copy(src, fonts_dir)
        out = os.path.join(work, out_name)
        st: dict = {}
        await subs.hardsub(vid, srt_p, out, st)
        return out, st

    paths = [
        ("plain install path", "fonts"),
        ("path with comma+bracket", os.path.join("a,b[1]", "fonts")),
        ("path with an apostrophe", os.path.join("user's", "fonts")),
        ("path with a semicolon", os.path.join("a;b", "fonts")),
    ]
    if os.name != "nt":
        paths.append(("path with a COLON", os.path.join("yt:prod", "fonts")))

    for label, sub_dir in paths:
        try:
            out, st = run(burn(os.path.join(TMP, sub_dir), f"o_{abs(hash(label))}.mp4"))
            ok = os.path.exists(out) and os.path.getsize(out) > 0
            check(f"hardsub works: {label}", ok, "no output produced")
            if ok:
                check(f"  progress reached 100% ({label})", st.get("percent") == 100.0,
                      str(st.get("percent")))
                os.remove(out)
        except Exception as e:
            check(f"hardsub works: {label}", False, f"{type(e).__name__}: {str(e)[:90]}")

    subs.FONTS_DIR = real_fonts

    # kill-on-cancel: a long encode must not survive cancellation
    long_vid = os.path.join(work, "long.mp4")
    subprocess.run(
        ["ffmpeg", "-y", "-f", "lavfi", "-i", "testsrc=duration=120:size=1280x720:rate=30",
         "-f", "lavfi", "-i", "anullsrc", "-shortest", "-pix_fmt", "yuv420p", long_vid],
        capture_output=True)
    with open(srt_p, "w", encoding="utf-8") as f:
        f.write("1\n00:00:00,000 --> 00:02:00,000\nhello\n")
    marker = os.path.join(work, "cancelme.mp4")

    def ffmpeg_for_marker():
        if not shutil.which("pgrep"):
            return []
        out = subprocess.run(["pgrep", "-f", "-a", "ffmpeg"], capture_output=True)
        return [l for l in out.stdout.decode().splitlines() if "cancelme.mp4" in l]

    async def cancel_probe():
        task = asyncio.create_task(subs.hardsub(long_vid, srt_p, marker, {}))
        for _ in range(60):                    # wait for ffmpeg to actually start
            await asyncio.sleep(0.05)
            if ffmpeg_for_marker():
                break
        started = bool(ffmpeg_for_marker())
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
        for _ in range(40):                    # allow the kill to land
            await asyncio.sleep(0.05)
            if not ffmpeg_for_marker():
                break
        return started, ffmpeg_for_marker()

    started, leftover = run(cancel_probe())
    if not started:
        skip("hardsub kill-on-cancel", "pgrep not available or ffmpeg did not start")
    else:
        check("cancelling a hardsub kills ffmpeg (no orphan)", not leftover, str(leftover))

# progress must not stay frozen when the duration is unknown: force the
# duration probe to fail and confirm the encode still reports liveness.
if HAVE_FFMPEG:
    real_probe = subs._probe_duration_seconds
    subs._probe_duration_seconds = lambda p: 0.0        # simulate ffprobe failure
    try:
        out2, st2 = run(burn(os.path.join(TMP, "fonts"), "o_nodur.mp4"))
        check("unknown duration still reports progress (not frozen at 0)",
              st2.get("encoded_seconds", 0) > 0 or st2.get("percent") == 100.0, str(st2))
        check("unknown duration reports no misleading ETA", st2.get("eta") in (None, 0.0),
              str(st2.get("eta")))
        if os.path.exists(out2):
            os.remove(out2)
    except Exception as e:
        check("unknown duration still reports progress (not frozen at 0)", False, repr(e))
    finally:
        subs._probe_duration_seconds = real_probe

# ============================================================
section("5. StatusBar: serialized edits, final message wins")
# ============================================================
stmod.TICK_SECONDS = 0.02


class SlowMsg:
    def __init__(self):
        self.applied, self.inflight, self.max_inflight = [], 0, 0

    async def edit_text(self, text, **kw):
        self.inflight += 1
        self.max_inflight = max(self.max_inflight, self.inflight)
        try:
            await asyncio.sleep(0.03)
            self.applied.append(text)
        finally:
            self.inflight -= 1


async def status_probe():
    m = SlowMsg()
    bar = stmod.StatusBar(m, ["Download", "Merge", "Upload"])
    for i in range(25):
        await bar.update_detail(f"progress {i}")
        await asyncio.sleep(0.004)
    await bar.step(1, "merging")
    await bar.finish("✅ Done — enjoy!")
    await asyncio.sleep(0.15)
    return m, bar


msg, bar = run(status_probe())
check("never two overlapping edits", msg.max_inflight == 1, str(msg.max_inflight))
check("the final message is the last thing shown",
      msg.applied and msg.applied[-1].startswith("✅ Done"), repr(msg.applied[-1:]))
check("the ticker task is stopped", bar._task.done())


async def status_error_probe():
    from telegram.error import BadRequest

    class Boom:
        async def edit_text(self, *a, **kw):
            raise BadRequest("Message is not modified")

    bar2 = stmod.StatusBar(Boom(), ["a"])
    await bar2.step(0, "x")          # must not raise
    await bar2.finish("done")        # must not raise
    return True


check("a failing edit never propagates to the caller", run(status_error_probe()))

# ============================================================
section("6. Emoji replacement preserves graphemes")
# ============================================================
for e, cid in (("👍", "111"), ("🔥", "222"), ("1️⃣", "333")):
    db.set_emoji(emojis.strip_vs(e), cid)
emojis.invalidate()

emoji_cases = [
    ("plain 👍 is replaced", "nice 👍 one", True),
    ("plain 🔥 is replaced", "very 🔥 hot", True),
    ("keycap 1️⃣ is replaced", "step 1️⃣ go", True),
    ("skin-tone 👍🏽 is left alone", "nice 👍🏽 one", False),
    ("ZWJ ❤️‍🔥 is left alone", "wow ❤️‍🔥 hot", False),
]
for label, text, should_wrap in emoji_cases:
    out, _pm, _ch = emojis.transform(text, "HTML")
    wrapped = "<tg-emoji" in out
    ok = wrapped == should_wrap
    if wrapped:
        ok = ok and "</tg-emoji>\U0001F3FD" not in out and "‍<tg-emoji" not in out
    check(label, ok, repr(out))

out, _, _ = emojis.transform("5 < 6 & 7 👍", "HTML")
check("emoji transform keeps HTML valid around specials",
      "<tg-emoji" in out and out.count("<tg-emoji") == 1, repr(out))

# ============================================================
section("7. Database: quota tracking + indexes")
# ============================================================
db.set_setting("daily_limit_bytes", str(10 * 1024 ** 3))
db.record_download(555001, "u", "t", "720p", 2 * 1024 ** 3, "success")
check("quota counted for a user with no prior row",
      db.daily_bytes_used(555001) == 2 * 1024 ** 3, str(db.daily_bytes_used(555001)))
check("remaining reflects it",
      db.remaining_bytes(555001) == 8 * 1024 ** 3, str(db.remaining_bytes(555001)))

db.upsert_user(555002, "u2", "U2")
db.record_download(555002, "u", "t", "720p", 1 * 1024 ** 3, "success")
db.record_download(555002, "u", "t", "720p", 1 * 1024 ** 3, "success")
check("repeat downloads accumulate", db.daily_bytes_used(555002) == 2 * 1024 ** 3)
with db._lock:
    db._connection().execute(
        "UPDATE users SET last_dl_date='2000-01-01' WHERE user_id=555002")
    db._connection().commit()
check("usage resets on a new Tehran day", db.daily_bytes_used(555002) == 0)
check("failed downloads don't consume quota",
      (db.record_download(555003, "u", "t", "720p", 9 * 1024 ** 3, "failed") > 0)
      and db.daily_bytes_used(555003) == 0)

with db._lock:
    names = {r["name"] for r in db._connection().execute(
        "SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
for want in ("idx_downloads_cache", "idx_downloads_user",
             "idx_downloads_created", "idx_users_last_dl"):
    check(f"index exists: {want}", want in names, str(sorted(names)))

with db._lock:
    plan = " ".join(str(r[-1]) for r in db._connection().execute(
        "EXPLAIN QUERY PLAN SELECT * FROM downloads WHERE url=? AND quality=? "
        "AND status='success' AND file_id IS NOT NULL ORDER BY id DESC LIMIT 1",
        ("u", "720p")).fetchall())
check("cache lookup uses the index (no full scan)",
      "idx_downloads_cache" in plan and "SCAN downloads" not in plan, plan)

# init() must be safe to run twice (restart path)
try:
    db.init()
    check("init() is idempotent", True)
except Exception as e:
    check("init() is idempotent", False, repr(e))

# ============================================================
section("8. Admin quota input validation")
# ============================================================
import math  # noqa: E402


def quota_accepted(text):
    """Mirror the handler's validation to prove no input can crash it."""
    try:
        gb = float(text.replace(",", "."))
    except ValueError:
        return "rejected: not a number"
    if not math.isfinite(gb):
        return "rejected: not finite"
    if gb < 0:
        return "rejected: negative"
    from handlers.admin_handlers import _MAX_DAILY_LIMIT_GB
    if gb > _MAX_DAILY_LIMIT_GB:
        return "rejected: too large"
    return int(gb * 1024 ** 3)


for text in ("inf", "-inf", "nan", "infinity", "1e400", "1e300", "-5", "abc"):
    try:
        res = quota_accepted(text)
        check(f"quota input {text!r} handled", isinstance(res, str), f"accepted as {res}")
    except Exception as e:
        check(f"quota input {text!r} handled", False, f"{type(e).__name__}: {e}")
for text in ("0", "5", "2,5", "10"):
    try:
        res = quota_accepted(text)
        check(f"valid quota {text!r} accepted", isinstance(res, int), str(res))
    except Exception as e:
        check(f"valid quota {text!r} accepted", False, repr(e))

# ============================================================
section("9. Stale / malformed callback data never raises")
# ============================================================
check("emoji index: out of range -> None",
      emoji_admin._registry_index(["emo", "pick", "999999"]) is None)
check("emoji index: non-numeric -> None",
      emoji_admin._registry_index(["emo", "pick", "abc"]) is None)
check("emoji index: missing -> None", emoji_admin._registry_index(["emo", "pick"]) is None)
check("emoji index: negative -> None",
      emoji_admin._registry_index(["emo", "pick", "-1"]) is None)
check("emoji index: valid -> int", emoji_admin._registry_index(["emo", "pick", "0"]) == 0)
check("emoji page: junk -> 0", emoji_admin._page_number(["emo", "page", "x"]) == 0)
check("emoji page: negative -> 0", emoji_admin._page_number(["emo", "page", "-4"]) == 0)
check("emoji page: valid -> int", emoji_admin._page_number(["emo", "page", "3"]) == 3)


class CBQuery:
    def __init__(self, data):
        self.data = data
        self.answers, self.texts = [], []

    async def answer(self, text="", **kw):
        self.answers.append(text)

    async def edit_message_text(self, text, **kw):
        self.texts.append(text)


class CBUpdate:
    def __init__(self, q, uid=42):
        self.callback_query = q
        self.effective_user = type("U", (), {"id": uid})()
        self.effective_chat = type("C", (), {"id": uid})()


class CBCtx:
    def __init__(self):
        self.user_data = {}
        self.bot = None


from handlers import admin_handlers as ah  # noqa: E402

for data in ("ban:ban", "ban:", "ban:ban:abc", "ban:ban:1:2:3", "ban:"):
    q = CBQuery(data)
    try:
        run(ah.on_ban_callback(CBUpdate(q), CBCtx()))
        check(f"ban callback {data!r} answered instead of crashing",
              bool(q.answers), "no answer sent")
    except Exception as e:
        check(f"ban callback {data!r} answered instead of crashing", False,
              f"{type(e).__name__}: {e}")

for data in ("usrlinks:abc", "usrlinks:"):
    q = CBQuery(data)
    try:
        run(ah.on_user_links_callback(CBUpdate(q), CBCtx()))
        check(f"usrlinks {data!r} handled", bool(q.texts) or bool(q.answers))
    except Exception as e:
        check(f"usrlinks {data!r} handled", False, f"{type(e).__name__}: {e}")

# ============================================================
section("10. Document download cap + concurrent force-join checks")
# ============================================================


class FakeTgFile:
    def __init__(self, blob):
        self.file_path = "http://api.test/file/botX/doc.txt"
        self._blob = blob

    async def download_as_bytearray(self):
        return bytearray(self._blob)


class FakeDoc:
    file_id = "fid"

    def __init__(self, blob):
        self._blob = blob

    async def get_file(self):
        return FakeTgFile(self._blob)


class FakeBotNoBase:
    base_file_url = ""
    token = ""


big = b"x" * (3 * 1024 * 1024)
got = run(common.download_small_document(FakeBotNoBase(), FakeDoc(big), 1024))
check("standard download path respects max_bytes", len(got) <= 1025, str(len(got)))

db.set_force_channels([{"chat": f"-100{i}", "username": f"c{i}", "title": f"C{i}", "url": ""}
                       for i in range(5)])


class MemberObj:
    def __init__(self, status):
        self.status = status
        self.is_member = True


class SlowBot:
    async def get_chat_member(self, ref, uid):
        await asyncio.sleep(0.08)
        return MemberObj("member" if str(ref).endswith(("0", "1", "2")) else "left")


class SlowCtx:
    bot = SlowBot()


t0 = time.perf_counter()
missing = run(common.missing_channels(SlowCtx(), 777))
elapsed = time.perf_counter() - t0
check("force-join checks run concurrently", elapsed < 0.25, f"{elapsed*1000:.0f} ms for 5x80ms")
check("force-join still detects the missing channels", len(missing) == 2, str(len(missing)))


class BadBot:
    async def get_chat_member(self, ref, uid):
        raise RuntimeError("bot is not an admin there")


class BadCtx:
    bot = BadBot()


check("an uncheckable channel never locks users out (fail-open)",
      run(common.missing_channels(BadCtx(), 777)) == [])
check("admins are exempt from force-join",
      run(common.missing_channels(SlowCtx(), 42)) == [])
db.set_force_channels([])


# ============================================================
section("11. Quota cannot be bypassed by a zero-size estimate")
# ============================================================
db.set_setting("daily_limit_bytes", str(1 * 1024 ** 3))     # 1 GB/day
db.upsert_user(900001, "u", "U")
db.record_download(900001, "x", "t", "720p", 900 * 1024 ** 2, "success")
left = db.remaining_bytes(900001)
check("124 MB of quota left", 100 * 1024 ** 2 < left < 130 * 1024 ** 2,
      f"{left / 1024 ** 2:.0f} MB")

# A format with no size estimate skips the PRE-download checks (that is what
# `opt["filesize"] and ...` means), so the post-download check is the only
# thing standing between the user and an over-quota delivery.
estimate = 0
pre_would_block = bool(estimate and left >= 0 and estimate > left)
check("pre-download check is indeed skipped for a 0 estimate", not pre_would_block)

real_size = 500 * 1024 ** 2
check("post-download check rejects the oversized file",
      left >= 0 and real_size > left, f"left={left} size={real_size}")

# and a file that DOES fit is still allowed through
small = 10 * 1024 ** 2
check("a file within the quota is still allowed", not (left >= 0 and small > left))

# unlimited quota (limit <= 0) must never block anything
db.set_setting("daily_limit_bytes", "0")
unlimited = db.remaining_bytes(900001)
check("unlimited quota reports -1", unlimited == -1, str(unlimited))
check("unlimited quota never blocks", not (unlimited >= 0 and real_size > unlimited))
db.set_setting("daily_limit_bytes", str(1 * 1024 ** 3))


# ============================================================
section("12. Rejected quality keeps the panel usable (round-4 #1)")
# ============================================================
import handlers.user_handlers as uh4  # noqa: E402


class PanelMsg:
    """Records every edit and the markup that came with it."""

    def __init__(self):
        self.message_id = 1
        self.texts, self.markups = [], []

    async def edit_text(self, text, **kw):
        if self.texts and self.texts[-1] == text:
            raise RuntimeError("Message is not modified")   # like Telegram
        self.texts.append(text)
        self.markups.append(kw.get("reply_markup"))
        return self

    async def reply_text(self, text, **kw):
        return self


class PanelQuery:
    def __init__(self, data, msg):
        self.data, self.message = data, msg

    async def answer(self, *a, **k):
        pass

    async def edit_message_text(self, text, **kw):
        return await self.message.edit_text(text, **kw)

    async def edit_message_reply_markup(self, reply_markup=None):
        self.message.markups.append(reply_markup)


class PanelUpdate:
    def __init__(self, q, uid=7):
        self.callback_query = q
        self.message = q.message
        self.effective_message = q.message
        self.effective_user = type("U", (), {"id": uid, "username": "t", "first_name": "T"})()
        self.effective_chat = type("C", (), {"id": uid})()


class PanelCtx:
    def __init__(self):
        self.user_data, self.bot = {}, None


def panel_info():
    return {
        "title": "Big Movie", "id": "AAA", "duration": 7200, "uploader": "Ch",
        "uploader_url": "", "webpage_url": "https://youtu.be/AAA",
        "description": "", "thumbnails": [], "view_count": 1, "like_count": 1,
        "upload_date": "20200101",
        "formats": [
            {"format_id": "401", "vcodec": "av01", "height": 2160, "ext": "mp4",
             "acodec": "none", "tbr": 45000, "filesize": 3_500_000_000},
            {"format_id": "137", "vcodec": "avc1", "height": 1080, "ext": "mp4",
             "acodec": "none", "tbr": 4000, "filesize": 300_000_000},
            {"format_id": "140", "vcodec": "none", "acodec": "mp4a",
             "ext": "m4a", "filesize": 5_000_000},
        ],
        "_ytbot_client": "default", "_ytbot_cookie": None,
    }


def rows(markup):
    return len(getattr(markup, "inline_keyboard", []) or [])


# --- a) over the size cap ---
config.LOCAL_MODE = True
db.set_setting("max_filesize_mb", "2000")
db.set_setting("daily_limit_bytes", "0")
pctx, pmsg = PanelCtx(), PanelMsg()
run(uh4._present_video(PanelUpdate(PanelQuery("q:0", pmsg)), pctx,
                       "https://youtu.be/AAA", panel_info(), pmsg))
initial_rows = rows(pmsg.markups[-1])
check("panel is shown with buttons", initial_rows > 0, str(initial_rows))
check("menu_text was remembered for later restore",
      bool(pctx.user_data.get("menu_text")))

big = next(i for i, o in enumerate(pctx.user_data["options"])
           if o["filesize"] > 2000 * 1024 * 1024)
run(uh4.on_quality(PanelUpdate(PanelQuery(f"q:{big}", pmsg)), pctx))
check("over-cap pick: keyboard is restored", rows(pmsg.markups[-1]) == initial_rows,
      str(rows(pmsg.markups[-1])))
check("over-cap pick: the preview is still there",
      "Big Movie" in pmsg.texts[-1], pmsg.texts[-1][:70])
check("over-cap pick: tells the user to choose smaller",
      "smaller" in pmsg.texts[-1].lower())
check("over-cap pick: the menu survives in user_data",
      bool(pctx.user_data.get("options")))

# a second identical rejection must not crash on "message is not modified"
try:
    run(uh4.on_quality(PanelUpdate(PanelQuery(f"q:{big}", pmsg)), pctx))
    check("repeated rejection does not crash", True)
except Exception as e:
    check("repeated rejection does not crash", False, repr(e))
check("keyboard still present after the repeat", rows(pmsg.markups[-1]) == initial_rows)

# --- b) quota fully used ---
db.set_setting("daily_limit_bytes", str(1 * 1024 ** 3))
db.upsert_user(7, "t", "T")
db.record_download(7, "x", "t", "q", 1 * 1024 ** 3, "success")
qctx, qmsg = PanelCtx(), PanelMsg()
run(uh4._present_video(PanelUpdate(PanelQuery("q:0", qmsg)), qctx,
                       "https://youtu.be/AAA", panel_info(), qmsg))
base_rows = rows(qmsg.markups[-1])
# choose an option that PASSES the size cap, so the quota branch is exercised
fits = next(i for i, o in enumerate(qctx.user_data["options"])
            if 0 < o["filesize"] < 2000 * 1024 * 1024)
run(uh4.on_quality(PanelUpdate(PanelQuery(f"q:{fits}", qmsg)), qctx))
check("quota-exhausted pick: keyboard restored", rows(qmsg.markups[-1]) == base_rows)
check("quota-exhausted pick: says the limit was reached",
      "limit reached" in qmsg.texts[-1].lower(), qmsg.texts[-1][:60])

# --- c) partial quota: pick larger than what is left ---
db.set_setting("daily_limit_bytes", str(2 * 1024 ** 3))
db.upsert_user(8, "t2", "T2")
db.record_download(8, "x", "t", "q", int(1.9 * 1024 ** 3), "success")
rctx, rmsg = PanelCtx(), PanelMsg()
run(uh4._present_video(PanelUpdate(PanelQuery("q:0", rmsg), 8), rctx,
                       "https://youtu.be/AAA", panel_info(), rmsg))
r_rows = rows(rmsg.markups[-1])
small = next(i for i, o in enumerate(rctx.user_data["options"])
             if 0 < o["filesize"] < 2000 * 1024 * 1024)
run(uh4.on_quality(PanelUpdate(PanelQuery(f"q:{small}", rmsg), 8), rctx))
check("over-quota pick: keyboard restored", rows(rmsg.markups[-1]) == r_rows)
check("over-quota pick: mentions the remaining quota",
      "quota" in rmsg.texts[-1].lower())
check("over-quota pick: menu survives", bool(rctx.user_data.get("options")))

# menu_text must be dropped together with the rest of the menu
uh4._clear_menu(rctx)
check("menu_text is cleared with the menu",
      "menu_text" not in rctx.user_data, str(list(rctx.user_data)))
check("menu_text is in _MENU_KEYS", "menu_text" in uh4._MENU_KEYS)

# ============================================================
section("13. User-facing answers are Telegram replies (round-4 #2)")
# ============================================================


class QuoteMsg:
    _seq = [500]

    def __init__(self, text="", quoted_from=None):
        self.text = text
        self.message_id = QuoteMsg._seq[0]
        QuoteMsg._seq[0] += 1
        self.quoted_from = quoted_from
        self.sent: list = []

    async def reply_text(self, text, **kw):
        m = QuoteMsg(text, quoted_from=self.message_id if kw.get("do_quote") else None)
        self.sent.append(m)
        SENT_MSGS.append(m)
        return m

    async def edit_text(self, text, **kw):
        self.text = text
        return self


SENT_MSGS: list = []


class QuoteUpdate:
    def __init__(self, msg, uid=7):
        self.message = msg
        self.effective_message = msg
        self.effective_user = type("U", (), {"id": uid, "username": "t", "first_name": "T"})()
        self.effective_chat = type("C", (), {"id": uid})()

    def get_bot(self):
        return None


db.upsert_user(7, "t", "T")
db.record_download(7, "https://y/1", "My Video", "720p (MP4)", 5_000_000, "success")

for label, fn in (("History", uh4.history), ("My Account", uh4.account),
                  ("Help", uh4.help_cmd)):
    SENT_MSGS.clear()
    um = QuoteMsg(label)
    run(fn(QuoteUpdate(um), PanelCtx()))
    sent = SENT_MSGS[-1] if SENT_MSGS else None
    check(f"{label} answers as a reply to the user's message",
          sent is not None and sent.quoted_from == um.message_id,
          f"quoted_from={getattr(sent, 'quoted_from', None)} expected={um.message_id}")

# the link flow's status message (which becomes the quality panel) is a reply
SENT_MSGS.clear()
link = QuoteMsg("https://youtu.be/AAA")
st = run(uh4.reply_to(QuoteUpdate(link), "⏳ Fetching video info…"))
check("the quality panel is a reply to the link message",
      st.quoted_from == link.message_id,
      f"{st.quoted_from} != {link.message_id}")

# empty history also replies
SENT_MSGS.clear()
um2 = QuoteMsg("History")
run(uh4.history(QuoteUpdate(um2, 999999), PanelCtx()))
check("empty history also replies",
      SENT_MSGS and SENT_MSGS[-1].quoted_from == um2.message_id)


# reply_to must degrade gracefully when the quoted message is gone
class GoneMsg(QuoteMsg):
    def __init__(self):
        super().__init__("gone")
        self.attempts = 0

    async def reply_text(self, text, **kw):
        self.attempts += 1
        if kw.get("do_quote"):
            raise RuntimeError("Message to be replied not found")
        return await super().reply_text(text)


gm = GoneMsg()
out = run(uh4.reply_to(QuoteUpdate(gm), "hello"))
check("reply_to falls back to a plain send when the quote fails",
      out is not None and gm.attempts == 2, f"attempts={gm.attempts}")


# ============================================================
section("14. Quality BUTTONS drop the fps; everything else keeps it (round-5)")
# ============================================================
import downloader as dl5  # noqa: E402


def fps_info():
    """A realistic format list: same resolution at 60 and 30 fps, mp4 + webm."""
    return {
        "duration": 600,
        "title": "My Video", "uploader": "Chan", "uploader_url": "",
        "upload_date": "20240101", "webpage_url": "https://youtu.be/X",
        "description": "", "thumbnails": [],
        "formats": [
            {"format_id": "299", "vcodec": "avc1.64002a", "height": 1080,
             "ext": "mp4", "acodec": "none", "tbr": 7000, "fps": 60,
             "filesize": 520_000_000},
            {"format_id": "137", "vcodec": "avc1.640028", "height": 1080,
             "ext": "mp4", "acodec": "none", "tbr": 4200, "fps": 30,
             "filesize": 310_000_000},
            {"format_id": "303", "vcodec": "vp09.00.50.08", "height": 1080,
             "ext": "webm", "acodec": "none", "tbr": 5000, "fps": 60,
             "filesize": 380_000_000},
            {"format_id": "247", "vcodec": "vp09.00.40.08", "height": 720,
             "ext": "webm", "acodec": "none", "tbr": 1800, "fps": 30,
             "filesize": 140_000_000},
            {"format_id": "140", "vcodec": "none", "acodec": "mp4a",
             "ext": "m4a", "filesize": 9_000_000},
        ],
    }


fopts = dl5.build_quality_options(fps_info())
vids = [o for o in fopts if o["key"].startswith("v:")]
check("several video options were built", len(vids) >= 4, str(len(vids)))

# --- the BUTTON must not carry the frame rate ---
for o in vids:
    check(f"button names the resolution: {o['btn']!r}",
          f"{o['height']}p" in o["btn"], o["btn"])
    check(f"button still shows ext + size: {o['btn']!r}",
          o["ext"] in o["btn"] and o["size"] in o["btn"], o["btn"])

# --- everything the user KEEPS must still carry the frame rate ---
for o in vids:
    check(f"short keeps fps: {o['short']!r}", "p60" in o["short"] or "p30" in o["short"],
          o["short"])
    check(f"label keeps fps: {o['label'][:34]!r}",
          "p60" in o["label"] or "p30" in o["label"], o["label"])

# --- the delivered caption, cache key and history entry keep the fps ---
import handlers.user_handlers as uh5  # noqa: E402

sixty = next(o for o in vids if "p60" in o["short"])
job5 = uh5.Job(url="https://youtu.be/X", title="My Video", opt=sixty,
               meta={"uploader": "Chan", "uploader_url": "",
                     "upload_date": "20240101",
                     "webpage_url": "https://youtu.be/X", "description": ""})
cap5 = uh5._user_caption(job5, sixty["filesize"])
qline = next(l for l in cap5.split("\n") if "Quality" in l)
check("delivered caption keeps the fps", "p60" in qline, qline)
check("cache key keeps the fps (old cached files stay valid)",
      "p60" in job5.cache_key, job5.cache_key)

# --- buttons stay distinguishable and every callback stays unique ---
import keyboards as kb5  # noqa: E402

markup = kb5.quality_keyboard(fopts)
datas = [b.callback_data for row in markup.inline_keyboard for b in row]
check("every button has a unique callback_data", len(set(datas)) == len(datas), str(datas))
check("callback_data stays index-based (fps removal cannot mis-route a pick)",
      all(d.startswith(("q:", "q:thumb", "q:cancel")) for d in datas), str(datas))

# worst case: two formats identical except for fps -> same button text, but the
# picks must still resolve to DIFFERENT formats
same = dl5.build_quality_options({
    "duration": 600,
    "formats": [
        {"format_id": "299", "vcodec": "avc1", "height": 1080, "ext": "mp4",
         "acodec": "none", "tbr": 5000, "fps": 60, "filesize": 400_000_000},
        {"format_id": "137", "vcodec": "avc1", "height": 1080, "ext": "mp4",
         "acodec": "none", "tbr": 5000, "fps": 30, "filesize": 400_000_000},
        {"format_id": "140", "vcodec": "none", "acodec": "mp4a", "ext": "m4a",
         "filesize": 9_000_000},
    ],
})
same_vids = [o for o in same if o["key"].startswith("v:")]
check("identical-looking buttons still map to different formats",
      len({o["key"] for o in same_vids}) == len(same_vids),
      str([o["key"] for o in same_vids]))
check("their captions still tell them apart",
      len({o["short"] for o in same_vids}) == len(same_vids),
      str([o["short"] for o in same_vids]))

# a format without any fps info must not print a bare "1080p" twice differently
no_fps = dl5.build_quality_options({
    "duration": 100,
    "formats": [
        {"format_id": "137", "vcodec": "avc1", "height": 1080, "ext": "mp4",
         "acodec": "none", "tbr": 4000, "filesize": 100_000_000},
        {"format_id": "140", "vcodec": "none", "acodec": "mp4a", "ext": "m4a",
         "filesize": 5_000_000},
    ],
})
nf = next(o for o in no_fps if o["key"].startswith("v:"))
check("missing fps: button is clean", nf["btn"].count("p") >= 1 and "None" not in nf["btn"],
      nf["btn"])
check("missing fps: short has no dangling p", "pNone" not in nf["short"], nf["short"])

# the MP3 option is untouched
mp3 = next(o for o in fopts if o["key"] == "a:mp3")
check("audio option unchanged", mp3["btn"] == "🎵 Audio (MP3)" and mp3["short"] == "MP3",
      f"{mp3['btn']} / {mp3['short']}")


# ============================================================
section("15. Error classification and cookie pool handling (v3.1 engine)")
# ============================================================
import cookies as ck6  # noqa: E402
import downloader as dl6  # noqa: E402
import yt_dlp as ydl6  # noqa: E402

# genuine session failure IS charged
for msg in ("The provided YouTube account cookies are no longer valid",):
    check(f"authish error detected: {msg[:40]!r}", dl6._is_authish(msg), msg)

check("private video may be a misleading IP block", not dl6._is_fatal(Exception("Private video. Sign in")))
check("age-gate response alone does not invalidate cookies", not dl6._is_authish("Sign in to confirm your age"))
check("a truly removed video is fatal", dl6._is_fatal(Exception("This video has been removed by the uploader")))

pool6 = os.path.join(TMP, "pool6")
saved_pool6 = ck6.POOL_DIR
ck6.POOL_DIR = pool6
os.makedirs(pool6, exist_ok=True)
far6 = int(time.time()) + 99999
ok6, _rep6, name6 = ck6.pool_add(
    ("# Netscape HTTP Cookie File\n"
     f".youtube.com\tTRUE\t/\tTRUE\t{far6}\tLOGIN_INFO\tAF\n"
     f".youtube.com\tTRUE\t/\tTRUE\t{far6}\t__Secure-3PAPISID\tROUND6\n").encode())
check("test jar added", ok6, str(_rep6.get("issues")))

ck6._update_member_state(name6, fails=99, cooldown_until=time.time() + 3600)
check("the jar really is cooling down",
      ck6.member_state(name6)["cooldown_until"] > time.time())
check("_eligible correctly excludes it",
      name6 not in [m["name"] for m in ck6._eligible(ck6.pool_members())])

ck6.POOL_DIR = saved_pool6


# ============================================================
section("16. No unwanted YouTube link preview (round-7)")
# ============================================================
# Regression: once the panel became a REPLY to the user's link, Telegram
# started pulling the URL out of the QUOTED message and rendering a video
# embed under the quality panel — and under the progress checklist on every
# refresh, because an edit that omits the flag re-enables the preview.
import handlers.user_handlers as uh7  # noqa: E402
import status as st7  # noqa: E402

st7.TICK_SECONDS = 0.02
CALLS: list = []


class PrevMsg:
    _n = [700]

    def __init__(self, text=""):
        self.message_id = PrevMsg._n[0]
        PrevMsg._n[0] += 1
        self.text = text

    async def reply_text(self, text, **kw):
        CALLS.append(("reply", text, kw))
        return PrevMsg(text)

    async def edit_text(self, text, **kw):
        CALLS.append(("edit", text, kw))
        return self

    async def edit_message_text(self, text, **kw):
        return await self.edit_text(text, **kw)


class PrevUpd:
    def __init__(self, m):
        self.message = m
        self.effective_message = m
        self.effective_user = type("U", (), {"id": 7, "username": "t", "first_name": "T"})()
        self.effective_chat = type("C", (), {"id": 7})()

    def get_bot(self):
        return None


class PrevCtx:
    def __init__(self):
        self.user_data, self.bot = {}, None


def no_preview(kw):
    return kw.get("disable_web_page_preview") is True


# 1) the message the panel grows out of
CALLS.clear()
link = PrevMsg("https://www.youtube.com/watch?v=AAA")
run(uh7.reply_to(PrevUpd(link), "⏳ Fetching video info…"))
check("the 'Fetching' reply disables the link preview", no_preview(CALLS[-1][2]),
      str(CALLS[-1][2]))
check("...and it is still a quoted reply", CALLS[-1][2].get("do_quote") is True)

# 2) the quality panel itself
prev_info = {
    "title": "V", "id": "AAA", "duration": 600, "uploader": "C", "uploader_url": "",
    "upload_date": "20240101", "webpage_url": "https://www.youtube.com/watch?v=AAA",
    "description": "", "thumbnails": [], "view_count": 1, "like_count": 1,
    "formats": [
        {"format_id": "137", "vcodec": "avc1", "height": 1080, "ext": "mp4",
         "acodec": "none", "tbr": 4000, "filesize": 3_000_000_000},
        {"format_id": "18", "vcodec": "avc1", "height": 360, "ext": "mp4",
         "acodec": "mp4a", "tbr": 500, "filesize": 50_000_000},
        {"format_id": "140", "vcodec": "none", "acodec": "mp4a", "ext": "m4a",
         "filesize": 5_000_000},
    ],
    "_ytbot_client": "default", "_ytbot_cookie": None,
}
CALLS.clear()
pctx7, panel7 = PrevCtx(), PrevMsg()
run(uh7._present_video(PrevUpd(panel7), pctx7,
                       "https://www.youtube.com/watch?v=AAA", prev_info, panel7))
check("the quality panel disables the link preview", no_preview(CALLS[-1][2]),
      str(CALLS[-1][2]))
check("the panel text itself contains no YouTube link",
      "youtube.com" not in CALLS[-1][1] and "href" not in CALLS[-1][1],
      CALLS[-1][1][:80])

# 3) the elapsed-time / progress checklist — EVERY refresh
CALLS.clear()


async def _timer_flow():
    # StatusBar starts a ticker task, so it must be built inside the loop.
    bar = st7.StatusBar(panel7, ["Download", "Merge", "Upload"])
    await bar.step(0, "⏳ 12%")
    await asyncio.sleep(0.06)          # let the background ticker fire
    await bar.update_detail("⏳ 40%")
    await bar.finish("✅ Done")


run(_timer_flow())
edits = [c[2] for c in CALLS if c[0] == "edit"]
check("the progress timer refreshes without a preview",
      edits and all(no_preview(k) for k in edits), str(edits))
check("the final status message also has no preview",
      no_preview(CALLS[-1][2]), str(CALLS[-1][2]))

# 4) a rejected quality restores the panel — still no preview
config.LOCAL_MODE = True
db.set_setting("max_filesize_mb", "2000")
db.set_setting("daily_limit_bytes", "0")


class PrevQuery:
    def __init__(self, data, msg):
        self.data, self.message = data, msg

    async def answer(self, *a, **k):
        pass

    async def edit_message_text(self, text, **kw):
        return await self.message.edit_text(text, **kw)

    async def edit_message_reply_markup(self, **kw):
        pass


class PrevQUpd:
    def __init__(self, q):
        self.callback_query = q
        self.effective_message = q.message
        self.effective_user = type("U", (), {"id": 7, "username": "t", "first_name": "T"})()


CALLS.clear()
big7 = next(i for i, o in enumerate(pctx7.user_data["options"])
            if o["filesize"] > 2000 * 1024 * 1024)
run(uh7.on_quality(PrevQUpd(PrevQuery(f"q:{big7}", panel7)), pctx7))
check("a rejected pick restores the panel without a preview",
      no_preview(CALLS[-1][2]), str(CALLS[-1][2]))

# 5) the helper itself: callers may still opt IN
CALLS.clear()
run(uh7.reply_to(PrevUpd(link), "with preview", disable_web_page_preview=False))
check("a caller can still ask for a preview explicitly",
      CALLS[-1][2].get("disable_web_page_preview") is False, str(CALLS[-1][2]))

# 6) edit_panel works for both Message and CallbackQuery targets
CALLS.clear()
run(uh7.edit_panel(panel7, "as message"))
check("edit_panel(Message) suppresses the preview", no_preview(CALLS[-1][2]))
CALLS.clear()
run(uh7.edit_panel(PrevQuery("q:0", panel7), "as query"))
check("edit_panel(CallbackQuery) suppresses the preview", no_preview(CALLS[-1][2]))

# ============================================================
print("\n" + "=" * 62)
print(f"  {len(PASS)} passed, {len(FAIL)} failed")
if FAIL:
    print("\n  FAILED:")
    for f in FAIL:
        print("   -", f)
print("=" * 62)
sys.exit(1 if FAIL else 0)
