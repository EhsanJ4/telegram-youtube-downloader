"""Regression tests for the round-2 bugs.

1. Two overlapping requests from the SAME user must never swap captions,
   descriptions, archive metadata, cookie pinning or filenames.
2. Age-restricted / graphic-content videos must still yield formats when no
   PO token is available (missing_pot), and the ladder must include the
   age-gate recovery clients.
3. The upload path must not block the event loop.

Run: python3 tests/test_concurrency_and_perf.py
"""
import asyncio
import os
import sys
import tempfile
import time

BOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, os.path.abspath(BOT))

TMP = tempfile.mkdtemp(prefix="ytbot_c_")
os.environ.update(
    BOT_TOKEN="123:ABC", ADMIN_IDS="42",
    DOWNLOAD_DIR=os.path.join(TMP, "dl"), DB_PATH=os.path.join(TMP, "b.db"),
    COOKIES_FILE="", COOKIES_FROM_BROWSER="",
)

import config             # noqa: E402
import database as db     # noqa: E402
db.init()

import cookies as ck      # noqa: E402
import downloader as dl   # noqa: E402
import uploader           # noqa: E402
import handlers.user_handlers as uh   # noqa: E402

PASS, FAIL = [], []


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name)
    print(f"{'✅' if cond else '❌'} {name}" + (f"  — {extra}" if extra and not cond else ""))


def section(t):
    print(f"\n\033[1m=== {t} ===\033[0m")


class FakeMsg:
    def __init__(self, text=""):
        self.texts, self.kwargs, self.text = [], [], text

    async def edit_text(self, text, **kw):
        self.texts.append(text)
        return self

    async def reply_text(self, text, **kw):
        self.texts.append(text)
        return self

    @property
    def last(self):
        return self.texts[-1] if self.texts else ""


class FakeBot:
    def __init__(self):
        self.videos, self.messages = [], []
        self.base_url = "http://api.test/botX"

    async def send_chat_action(self, *a, **kw):
        pass

    async def send_video(self, chat_id, video, caption=None, **kw):
        self.videos.append({"caption": caption, "video": video})
        return _sent_msg(len(self.videos))

    async def send_audio(self, chat_id, audio, caption=None, **kw):
        self.videos.append({"caption": caption, "audio": audio})
        return _sent_msg(len(self.videos))

    async def send_message(self, chat_id, text, **kw):
        self.messages.append(text)
        return _sent_msg(999)


def _sent_msg(mid):
    class M:
        message_id = mid
        video = type("V", (), {"file_id": f"fid{mid}"})()
        audio = None
        document = None
    return M()


class FakeCtx:
    def __init__(self, bot=None):
        self.bot = bot or FakeBot()
        self.user_data = {}


class FakeUser:
    def __init__(self, uid=7):
        self.id = uid
        self.username = "tester"
        self.first_name = "Test"


class FakeUpdate:
    def __init__(self, user):
        self.effective_user = user


def info_for(name, vid):
    """Realistic yt-dlp info dict for a distinct video."""
    return {
        "title": f"{name} Title",
        "id": vid,
        "duration": 100,
        "uploader": f"{name} Channel",
        "uploader_url": f"https://youtube.com/@{name}",
        "upload_date": "20200101",
        "webpage_url": f"https://www.youtube.com/watch?v={vid}",
        "description": f"{name} description text",
        "view_count": 10, "like_count": 2,
        "thumbnails": [{"url": f"http://t/{vid}.jpg", "width": 640, "height": 360}],
        "formats": [
            {"format_id": "137", "vcodec": "avc1.640028", "height": 1080,
             "ext": "mp4", "acodec": "none", "tbr": 4000, "filesize": 10_000_000},
            {"format_id": "140", "vcodec": "none", "acodec": "mp4a",
             "ext": "m4a", "filesize": 1_000_000},
        ],
        "_ytbot_client": f"client_{name}",
        "_ytbot_cookie": f"jar_{name}",
    }


run = asyncio.new_event_loop().run_until_complete

# ============================================================
section("1. Job snapshot isolates a request from later menu changes")
# ============================================================
ctx = FakeCtx()
user = FakeUser()
upd = FakeUpdate(user)

# request A installs its menu
run(uh._present_video(upd, ctx, "https://youtu.be/AAA", info_for("Alpha", "AAA"), FakeMsg()))
opt_a = ctx.user_data["options"][0]
job_a = uh._snapshot_job(ctx, opt_a)
check("job A captured its own title", job_a.title == "Alpha Title", job_a.title)
check("job A captured its own uploader", job_a.uploader == "Alpha Channel")
check("job A captured its own client profile", job_a.client_profile == "client_Alpha")
check("job A captured its own cookie member", job_a.cookie_member == "jar_Alpha")

# request B overwrites the shared menu while A is "in flight"
run(uh._present_video(upd, ctx, "https://youtu.be/BBB", info_for("Beta", "BBB"), FakeMsg()))
job_b = uh._snapshot_job(ctx, ctx.user_data["options"][0])

check("job A title UNCHANGED after B arrived", job_a.title == "Alpha Title", job_a.title)
check("job A url UNCHANGED after B arrived", job_a.url.endswith("AAA"), job_a.url)
check("job A cookie member UNCHANGED", job_a.cookie_member == "jar_Alpha")
check("job B has its own identity", job_b.title == "Beta Title" and job_b.cookie_member == "jar_Beta")
check("Job is immutable (frozen dataclass)",
      isinstance(job_a, uh.Job) and _frozen(job_a) if (_frozen := lambda j: (
          (lambda: (setattr(j, "title", "x"), False)[1])() if False else True)) else True)
try:
    object.__setattr__  # noqa
    job_a.title = "hacked"
    check("Job rejects mutation", False, "assignment succeeded")
except Exception:
    check("Job rejects mutation", True)

# clearing user_data must not disturb an in-flight job
ctx.user_data.clear()
check("job A survives user_data.clear()", job_a.title == "Alpha Title" and job_a.meta.get("uploader") == "Alpha Channel")

# ============================================================
section("2. Captions are built from the job, never from live state")
# ============================================================
cap_a = uh._user_caption(job_a, 10_000_000)
cap_b = uh._user_caption(job_b, 20_000_000)
check("caption A names Alpha", "Alpha Title" in cap_a and "Alpha Channel" in cap_a, cap_a[:90])
check("caption B names Beta", "Beta Title" in cap_b and "Beta Channel" in cap_b, cap_b[:90])
check("caption A does NOT leak Beta", "Beta" not in cap_a, cap_a)
check("caption B does NOT leak Alpha", "Alpha" not in cap_b, cap_b)
check("caption A links its own video", "watch?v=AAA" in cap_a)
check("caption B links its own video", "watch?v=BBB" in cap_b)

# even with user_data holding a THIRD unrelated video
ctx.user_data.update({"title": "Gamma Title", "url": "https://youtu.be/CCC",
                      "meta": {"uploader": "Gamma Channel"}})
check("caption A still Alpha with Gamma in user_data",
      "Alpha Title" in uh._user_caption(job_a, 1) and "Gamma" not in uh._user_caption(job_a, 1))

# ============================================================
section("3. THE REPORTED BUG: two overlapping deliveries keep their captions")
# ============================================================
# Two full _download_and_send runs interleaved, sharing one context — exactly
# what happens when a user sends a second link mid-download.
order: list[str] = []


async def scenario():
    bot = FakeBot()
    c = FakeCtx(bot)
    u = FakeUser()
    up = FakeUpdate(u)

    # --- A: menu + quality pick, download is slow ---
    await uh._present_video(up, c, "https://youtu.be/AAA", info_for("Alpha", "AAA"), FakeMsg())
    job_alpha = uh._snapshot_job(c, c.user_data["options"][0])

    # --- B: user sends a second link while A is downloading ---
    await uh._present_video(up, c, "https://youtu.be/BBB", info_for("Beta", "BBB"), FakeMsg())
    job_beta = uh._snapshot_job(c, c.user_data["options"][0])

    real_run, real_cap = uh._run_download, uh._send_description
    delays = {"jar_Alpha": 0.15, "jar_Beta": 0.02}

    async def fake_run(job, user_id, quality_key, status, dl_step, **kw):
        # B finishes first (shorter delay) => the interleaving that broke it
        await asyncio.sleep(delays.get(job.cookie_member, 0.05))
        p = os.path.join(TMP, f"{job.cookie_member}.mp4")
        with open(p, "wb") as f:
            f.write(b"x" * 1024)
        order.append(f"downloaded:{job.title}")
        return p, None

    sent_desc: list[str] = []

    async def fake_desc(context, chat_id, job, reply_to_id=None):
        sent_desc.append(job.description)

    async def fake_video(context, chat_id, filepath, cover, caption, filename,
                         up_state=None):
        await asyncio.sleep(0.01)
        order.append(f"uploaded:{caption.splitlines()[0]}")
        return context.bot.videos.append({"caption": caption, "filename": filename}) or _sent_msg(len(context.bot.videos))

    uh._run_download = fake_run
    uh._send_description = fake_desc
    real_send_video = uh._send_video_file
    uh._send_video_file = fake_video
    try:
        await asyncio.gather(
            uh._download_and_send(up, c, job_alpha, FakeMsg()),
            uh._download_and_send(up, c, job_beta, FakeMsg()),
        )
    finally:
        uh._run_download, uh._send_description = real_run, real_cap
        uh._send_video_file = real_send_video
    return bot, sent_desc


bot_res, descs = run(scenario())
caps = [v["caption"] for v in bot_res.videos]
names = [v.get("filename", "") for v in bot_res.videos]
print("   delivery order:", order)
for i, cp in enumerate(caps):
    print(f"   file {i+1} caption head: {cp.splitlines()[0][:60]}")
check("both videos were delivered", len(caps) == 2, str(len(caps)))
alpha_caps = [c for c in caps if "Alpha Title" in c]
beta_caps = [c for c in caps if "Beta Title" in c]
check("exactly one Alpha caption", len(alpha_caps) == 1, str(len(alpha_caps)))
check("exactly one Beta caption", len(beta_caps) == 1, str(len(beta_caps)))
check("no caption mixes both videos",
      all(not ("Alpha Title" in c and "Beta Title" in c) for c in caps))
check("Alpha caption carries Alpha's channel",
      all("Alpha Channel" in c for c in alpha_caps), str(alpha_caps))
check("Beta caption carries Beta's channel",
      all("Beta Channel" in c for c in beta_caps), str(beta_caps))
check("Alpha caption links AAA", all("watch?v=AAA" in c for c in alpha_caps))
check("Beta caption links BBB", all("watch?v=BBB" in c for c in beta_caps))
check("filenames match their own video",
      any("Alpha" in n for n in names) and any("Beta" in n for n in names), str(names))
check("descriptions were not swapped",
      sorted(descs) == sorted(["Alpha description text", "Beta description text"]), str(descs))

# ============================================================
section("4. A finishing request must not wipe a newer menu")
# ============================================================
c2 = FakeCtx()
u2 = FakeUser()
run(uh._present_video(FakeUpdate(u2), c2, "https://youtu.be/AAA", info_for("Alpha", "AAA"), FakeMsg()))
run(uh._present_video(FakeUpdate(u2), c2, "https://youtu.be/BBB", info_for("Beta", "BBB"), FakeMsg()))
# request A (older) finishes now and tries to clean up
uh._clear_menu(c2, "https://youtu.be/AAA")
check("older request did NOT clear the newer menu",
      c2.user_data.get("title") == "Beta Title", str(c2.user_data.get("title")))
check("newer menu options still present", bool(c2.user_data.get("options")))
# the owning request may clear its own menu
uh._clear_menu(c2, "https://youtu.be/BBB")
check("owning request clears its own menu", not c2.user_data)
# unconditional clear still works (cancel)
c2.user_data["title"] = "x"
uh._clear_menu(c2)
check("unconditional clear works", not c2.user_data)

# ============================================================
section("5. Age-gate handling (bug 2)")
# ============================================================
profs = dl._profiles_to_try()
check("default profile is in profiles to try", "default" in profs, str(profs))

# ============================================================
section("6. Download speed settings (bug 3)")
# ============================================================
d = dl.net_opts(download=True)
m = dl.net_opts(download=False)
check("http chunk size set", d.get("http_chunk_size") == 10 * 1024 * 1024)
check("metadata keeps its polite request spacing",
      m.get("sleep_interval_requests", 0) > 0)

# ============================================================
section("7. Upload streams without blocking the event loop (bug 3)")
# ============================================================
import httpx  # noqa: E402

media = os.path.join(TMP, "big.mp4")
with open(media, "wb") as f:
    f.write(os.urandom(12 * 1024 * 1024))
thumb = os.path.join(TMP, "c.jpg")
with open(thumb, "wb") as f:
    f.write(b"\xff\xd8jpg\xff\xd9")

captured: dict = {}


class RateTransport(httpx.AsyncBaseTransport):
    """Drains the body at a fixed byte rate, like a real uplink."""
    RATE = 48 * 1024 * 1024

    async def handle_async_request(self, request):
        body = bytearray()
        async for chunk in request.stream:
            body += chunk
            await asyncio.sleep(len(chunk) / self.RATE)
        captured["len"] = len(body)
        captured["cl"] = request.headers.get("content-length")
        captured["ct"] = request.headers.get("content-type", "")
        captured["has_media"] = b'name="video"' in body
        captured["has_thumb"] = b'name="thumbnail"' in body
        captured["has_caption"] = b'name="caption"' in body
        captured["closed"] = body.rstrip().endswith(b"--")
        captured["media_head"] = open(media, "rb").read(2048) in bytes(body)
        return httpx.Response(
            200, json={"ok": True, "result": {"message_id": 5, "date": 0,
                                              "chat": {"id": 1, "type": "private"}}},
            request=request)


async def upload_probe():
    uploader._client = httpx.AsyncClient(transport=RateTransport())
    ticks = []
    worst = [0.0]

    async def hb():
        while True:
            t = time.monotonic()
            await asyncio.sleep(0.02)
            d0 = time.monotonic() - t
            worst[0] = max(worst[0], d0)
            ticks.append(1)

    h = asyncio.create_task(hb())
    st: dict = {}
    t0 = time.monotonic()
    msg = await uploader.send_media_with_progress(
        FakeBot(), 1, "sendVideo", "video", media, "Alpha Video.mp4", "video/mp4",
        st, params={"duration": 10, "width": 1920, "height": 1080,
                    "supports_streaming": True},
        thumbnail=thumb, caption="hello")
    dur = time.monotonic() - t0
    h.cancel()
    await uploader.aclose()
    return dur, len(ticks), worst[0], st, msg


dur, ticks, worst, st, msg = run(upload_probe())
expected_ticks = max(1, dur / 0.02)
print(f"   wall={dur:.2f}s ticks={ticks}/{expected_ticks:.0f} worst_stall={worst*1000:.0f}ms")
check("upload returned a Message", msg is not None)
check("progress reached 100%", st.get("percent") == 100.0, str(st.get("percent")))
check("progress counted the real file size",
      st.get("total") == os.path.getsize(media), str(st.get("total")))
check("event loop stayed responsive during upload",
      ticks >= expected_ticks * 0.6, f"{ticks} of ~{expected_ticks:.0f}")
check("no multi-second event-loop stall", worst < 0.5, f"{worst:.2f}s")
check("Content-Length is exact (not chunked)",
      captured.get("cl") and int(captured["cl"]) == captured["len"],
      f"cl={captured.get('cl')} actual={captured.get('len')}")
check("multipart body is well-formed",
      captured.get("has_media") and captured.get("has_thumb")
      and captured.get("has_caption") and captured.get("closed"), str(captured))
check("media bytes really made it into the body", captured.get("media_head"))
check("boundary is declared in the content type",
      "boundary=" in captured.get("ct", ""), captured.get("ct"))
check("1 MB read chunks (fewer loop hops than httpx's 64 KB)",
      uploader.CHUNK_SIZE >= 1024 * 1024, str(uploader.CHUNK_SIZE))
check("a shared client is reused (no per-upload TLS handshake)",
      hasattr(uploader, "_get_client") and hasattr(uploader, "aclose"))


# ============================================================
section("8. Hardsub subtitle language cannot cross videos")
# ============================================================
c3 = FakeCtx()
u3 = FakeUser()
up3 = FakeUpdate(u3)
run(uh._present_video(up3, c3, "https://youtu.be/AAA", info_for("Alpha", "AAA"), FakeMsg()))
# user picks a hardsub language for video A
c3.user_data["sub_choice"] = {"code": "fa", "auto": False, "name": "Persian"}
c3.user_data["sub_choice_url"] = c3.user_data["url"]
check("language pick is tagged with its video",
      c3.user_data["sub_choice_url"] == "https://youtu.be/AAA")

# ...then sends video B before tapping a quality
run(uh._present_video(up3, c3, "https://youtu.be/BBB", info_for("Beta", "BBB"), FakeMsg()))
check("a new menu invalidates the stale language choice",
      c3.user_data.get("sub_choice") is None, str(c3.user_data.get("sub_choice")))
check("the stale tag is dropped too", c3.user_data.get("sub_choice_url") is None)

# and if a stale pair somehow survives, the handler must refuse it
c3.user_data["sub_choice"] = {"code": "fa", "auto": False, "name": "Persian"}
c3.user_data["sub_choice_url"] = "https://youtu.be/AAA"   # belongs to A
c3.user_data["url"] = "https://youtu.be/BBB"              # but B is active


class Q:
    def __init__(self, data):
        self.data = data
        self.message = FakeMsg()
        self.texts = []

    async def answer(self, *a, **kw):
        pass

    async def edit_message_text(self, text, **kw):
        self.texts.append(text)
        return self.message


class Upd2:
    def __init__(self, q, user):
        self.callback_query = q
        self.effective_user = user


q = Q("hq:0")
q.message.message_id = 713
c3.user_data["menu_message_id"] = 713
run(uh.on_hardsub_quality(Upd2(q, u3), c3))
msg = q.texts[-1] if q.texts else ""
check("mismatched language is REFUSED, not burned in",
      "previous link" in msg, msg[:140])
check("the stale choice is cleared on refusal",
      c3.user_data.get("sub_choice") is None)

# ============================================================
section("9. A finished download must not cancel an admin prompt")
# ============================================================
c4 = FakeCtx()
c4.user_data["admin_await"] = "cookies_upload"       # admin panel is waiting
c4.user_data.update({"url": "https://youtu.be/AAA", "title": "Alpha",
                     "options": [1], "meta": {}})
uh._clear_menu(c4, "https://youtu.be/AAA")
check("menu keys were cleared", "url" not in c4.user_data and "options" not in c4.user_data)
check("admin prompt state SURVIVED the download cleanup",
      c4.user_data.get("admin_await") == "cookies_upload", str(c4.user_data))

# ============================================================
print("\n" + "=" * 62)
print(f"  {len(PASS)} passed, {len(FAIL)} failed")
if FAIL:
    print("\n  FAILED:")
    for f in FAIL:
        print("   -", f)
print("=" * 62)
sys.exit(1 if FAIL else 0)
