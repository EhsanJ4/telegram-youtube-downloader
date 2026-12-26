"""yt-dlp based download layer: format extraction, download and merge."""
import asyncio
import logging
import math
import os
import re
import time

import yt_dlp

import config
import cookies
import yt_runtime

log = logging.getLogger("ytbot.downloader")

YOUTUBE_RE = re.compile(
    r"(https?://)?(www\.)?(youtube\.com|youtu\.be|m\.youtube\.com)/\S+",
    re.IGNORECASE,
)

# -- download queue --------------------------------------
# At most MAX_CONCURRENT_DOWNLOADS run at once; the rest wait here. `_waiting`
# counts callers blocked on the semaphore so we can show a queue position.
_DL_SEM = asyncio.Semaphore(config.MAX_CONCURRENT_DOWNLOADS)
_waiting = 0


def slot_busy() -> bool:
    """True if every download slot is currently taken (caller would queue)."""
    return _DL_SEM.locked()


def queue_position() -> int:
    """Approximate position in the queue for a caller about to wait."""
    return _waiting + 1


class download_slot:
    """Async context manager: acquire a download slot, queueing if all are busy."""

    async def __aenter__(self):
        global _waiting
        if _DL_SEM.locked():
            _waiting += 1
            try:
                await _DL_SEM.acquire()
            finally:
                _waiting -= 1
        else:
            await _DL_SEM.acquire()
        return self

    async def __aexit__(self, *exc):
        _DL_SEM.release()
        return False


def is_youtube_url(text: str) -> bool:
    return bool(text and YOUTUBE_RE.search(text.strip()))


# -- Telegram upload caps ---------------------------------
# Bots on the public Bot API can upload at most 50 MB per file; a Local Bot
# API server raises that to 2 GB. This is the single biggest cause of
# "downloaded fine but never uploads": the file silently exceeds the cap.
# NOTE: 2 GB is a hard server-side limit for BOTS — the 4 GB tier belongs to
# Telegram Premium *user* accounts (MTProto clients), not to bots, and the
# owner's Premium does not raise the bot's cap.
TELEGRAM_CLOUD_UPLOAD_CAP_MB = 50
TELEGRAM_LOCAL_UPLOAD_CAP_MB = 2000


# -- YouTube player clients -------------------------------
# YouTube serves DIFFERENT format lists to different "player clients" and
# regularly breaks one while others keep working (PO-token / SABR rollouts,
# age checks, "confirm you're not a bot" interstitials, ...). A single
# hard-coded client therefore fails sporadically.
#
# Three rules learned the hard way:
#
# 1.  Never request a client yt-dlp doesn't have. yt-dlp only warns ("Skipping
#     unsupported client") and silently falls back to its defaults, so a
#     client removed upstream turns into a wasted round trip that looks like a
#     duplicate default attempt. `tv_embedded` was removed upstream and used
#     to sit in this list doing exactly that — so the ladder is now filtered
#     against yt-dlp's live client table (see _KNOWN_CLIENTS).
# 2.  Never request a cookie-less client on an authenticated run. When cookies
#     are loaded, yt-dlp drops every client whose SUPPORTS_COOKIES is False
#     (android, android_vr, ios, visionos, tv_simply) — requesting them just
#     burns an attempt.
# 3.  yt-dlp's own defaults already pick the right clients for the current
#     auth/JS-runtime state, so "default" is always tried first and the
#     explicit profiles exist only as recovery paths.
try:
    from yt_dlp.extractor.youtube._base import INNERTUBE_CLIENTS as _YT_CLIENTS
    _KNOWN_CLIENTS: set[str] = {c for c in _YT_CLIENTS if not c.startswith("_")}
    _COOKIE_CLIENTS: set[str] = {
        c for c, v in _YT_CLIENTS.items()
        if not c.startswith("_") and v.get("SUPPORTS_COOKIES")
    }
except Exception:  # pragma: no cover - never let a yt-dlp refactor break startup
    _KNOWN_CLIENTS = set()
    _COOKIE_CLIENTS = set()
    log.info("could not read yt-dlp's client table; client filtering disabled")

# Recovery profiles, best first. Each entry is (name, [player_client, ...]).
#   tv           — no PO token needed and supports cookies: the classic
#                  age-restricted workhorse
#   tv_downgraded— the first of yt-dlp's authenticated defaults
#   web_safari   — its HLS formats need no GVS PO token
#   mweb         — upstream's recommendation *when* a PO-token provider runs
#   web_embedded — no PO token, embeddable videos only
#   android_vr / visionos / ios — cookie-less clients, only for anonymous runs
_PROFILE_CLIENTS: dict[str, list[str]] = {
    "default": [],                  # let yt-dlp choose (auth-aware)
    "tv": ["tv"],
    "tv_downgraded": ["tv_downgraded"],
    "web_safari": ["web_safari", "web"],
    "mweb": ["mweb"],
    # Client fallbacks for content the default client cannot access. None of
    # these can substitute for age verification required on the account.
    "web_embedded": ["web_embedded", "web"],
    "web_creator": ["web_creator"],
    "android_vr": ["android_vr"],
    "visionos": ["visionos"],
    "ios": ["ios"],
}


def _supported(clients: list[str]) -> list[str]:
    """Drop client names this yt-dlp build doesn't know about."""
    if not _KNOWN_CLIENTS:
        return list(clients)
    return [c for c in clients if c in _KNOWN_CLIENTS]


def _profile_clients(name: str, *, authenticated: bool) -> list[str] | None:
    """Usable client list for a profile, or None when it can't apply.

    Returns [] for the "default" profile (meaning: pass no player_client and
    let yt-dlp decide).
    """
    raw = _PROFILE_CLIENTS.get(name)
    if raw is None:
        return None
    if not raw:
        return []
    clients = _supported(raw)
    if authenticated and _COOKIE_CLIENTS:
        # yt-dlp would drop these itself; skipping the profile saves a request.
        clients = [c for c in clients if c in _COOKIE_CLIENTS]
    return clients or None


# Legacy shape kept so existing callers/tests that read CLIENT_PROFILES as a
# list of (name, clients) pairs keep working.
CLIENT_PROFILES: list[tuple[str, list[str]]] = [
    (name, list(clients)) for name, clients in _PROFILE_CLIENTS.items()
]

_last_good_profile = "default"


def _merge_extractor_args(*args_dicts: dict | None) -> dict:
    """Merge several extractor_args dicts ({ie_key: {arg: [...]}}) into one."""
    merged: dict = {}
    for d in args_dicts:
        for ie_key, ie_args in (d or {}).items():
            merged.setdefault(ie_key, {}).update(ie_args or {})
    return merged


def pot_extractor_args() -> dict:
    """extractor_args for the PO-token setup.

    Two independent things:

    1. Point the bgutil plugin at a non-default endpoint (when the provider
       runs somewhere other than its default URL — otherwise the plugin finds
       it by itself).
    2. ``youtube:formats=missing_pot``. Without it, yt-dlp *silently drops*
       every format whose PO token it could not obtain. On an age-restricted
       video with no working PO provider that leaves zero formats, which is
       exactly the "not even the video info comes through" failure: the video
       was fine, yt-dlp had simply hidden everything. Keeping those formats
       visible means the listing works and the download can at least be
       attempted (it may 403, and the client ladder then rotates).
    """
    args: dict = {}
    if config.POT_PROVIDER_URL and config.POT_PROVIDER_URL != config.POT_PROVIDER_DEFAULT:
        args["youtubepot-bgutilhttp"] = {"base_url": [config.POT_PROVIDER_URL]}
    if config.ALLOW_MISSING_POT:
        args.setdefault("youtube", {})["formats"] = ["missing_pot"]
    return args


def _profile_opts(name: str, *, authenticated: bool = False) -> dict:
    """extractor_args for one profile ({} for "default" / unusable profiles)."""
    clients = _profile_clients(name, authenticated=authenticated)
    if not clients:
        return {}
    return {"extractor_args": {"youtube": {"player_client": list(clients)}}}


def extractor_args_for(name: str, *, authenticated: bool = False) -> dict:
    """Full extractor_args (PO-token + player client) for a profile.

    Used by cookies.py's live test so the probe runs with exactly the same
    extractor configuration as a real request.
    """
    return _merge_extractor_args(
        pot_extractor_args(),
        _profile_opts(name, authenticated=authenticated).get("extractor_args"),
    )


def net_opts(download: bool = True) -> dict:
    """Shared network hardening for every yt-dlp call.

    - IPv4 by default: datacenter IPv6 ranges are aggressively flagged by
      YouTube (bot checks / 403s).
    - For downloads: parallel fragments (the single biggest speed lever on
      YouTube's DASH streams), 10 MB HTTP chunking (defeats mid-stream
      throttling and makes 403s resumable), a large socket buffer, dense
      retries with exponential backoff, and NO silent fragment skipping — a
      broken fragment must fail the attempt so the client-rotation retry kicks
      in instead of delivering a broken file.
    - For metadata: a small pause between API requests. Extraction fires
      several innertube calls back-to-back and hammering them is exactly what
      triggers "confirm you're not a bot"; downloads are excluded because
      there the delay would throttle the transfer itself.
    """
    opts: dict = {"socket_timeout": 30 if download else 15,
                  **yt_runtime.ytdlp_opts()}
    if config.FORCE_IPV4:
        opts["source_address"] = "0.0.0.0"
    if config.YTDLP_PROXY:
        opts["proxy"] = config.YTDLP_PROXY
    if download:
        opts.update({
            "retries": 10,
            "fragment_retries": 10,
            "skip_unavailable_fragments": False,
            "http_chunk_size": 10 * 1024 * 1024,
            # YouTube serves DASH video/audio as many small fragments and
            # yt-dlp fetches them ONE AT A TIME by default, so most of the
            # transfer is spent waiting on round trips rather than moving
            # bytes. Fetching several at once is what turns a "why is this so
            # slow" download into a fast one; it is also why the merge appeared
            # slow — the wait was upstream of ffmpeg, which only stream-copies.
            "concurrent_fragment_downloads": config.CONCURRENT_FRAGMENTS,
            # bigger socket buffer => fewer syscalls on a fast link
            "buffersize": 1024 * 1024,
            "retry_sleep_functions": {
                "http": lambda n: min(2 ** n, 30),
                "fragment": lambda n: min(2 ** n, 30),
            },
        })
    else:
        opts["retries"] = 1
        opts["sleep_interval_requests"] = 0.05
    return opts


def _profiles_to_try(*, authenticated: bool = False) -> list[str]:
    """Ordered recovery profiles for the current auth / PO-token state.

    Kept deliberately small: every extra profile is another round trip to
    YouTube, and requesting clients that can't work (cookie-less clients on an
    authenticated run, mweb without a PO-token provider) only slows failures
    down without ever fixing them.
    """
    names = ["default"]
    pot_ready = False
    try:
        pot_ready = bool(cookies.pot_provider_status()["ready"])
    except Exception:
        pot_ready = False

    if authenticated:
        # Cookie-capable clients only; tv/tv_downgraded need no PO token.
        names += ["tv", "tv_downgraded", "web_safari"]
        if pot_ready:
            names.append("mweb")
        # Try cookie-capable clients after the normal options fail. An account
        # that YouTube requires to verify its age cannot be fixed by switching
        # player clients; it must pass verification on YouTube first.
        names.append("web_embedded")
        if pot_ready:
            names.append("web_creator")
    else:
        names += ["android_vr", "visionos", "tv"]
        if pot_ready:
            names.append("mweb")
        # web_embedded can bypass the age gate for embeddable videos even
        # without cookies — worth trying before giving up.
        names += ["web_safari", "web_embedded", "ios"]

    # keep only profiles that still resolve to something usable
    out: list[str] = []
    for n in names:
        if n == "default" or _profile_clients(n, authenticated=authenticated):
            if n not in out:
                out.append(n)
    if _last_good_profile in out:
        out.remove(_last_good_profile)
        out.insert(0, _last_good_profile)
    return out


def profiles_for_test() -> list[str]:
    """Profile ladder used by the cookie live test (authenticated context)."""
    return _profiles_to_try(authenticated=True)


def _is_authenticated(auth_opts: dict | None) -> bool:
    """True when this run will actually send a logged-in YouTube session.

    Only a jar that yt-dlp itself would call authenticated counts: a cookie
    file without LOGIN_INFO + SAPISID does not make the run authenticated, and
    treating it as such would wrongly drop the cookie-less client fallbacks.
    """
    opts = auth_opts or {}
    if opts.get("cookiesfrombrowser"):
        return True
    path = opts.get("cookiefile")
    if not path:
        return False
    try:
        return bool(cookies.analyze_file_cached(path).get("auth_cookie_ok"))
    except Exception:
        return False


# Errors where retrying with another client can't possibly help.
#
# "private video" is deliberately NOT here. It reads like a permanent verdict,
# but YouTube also returns it for perfectly public videos when the request is
# unauthenticated or the server's IP is under suspicion — and treating it as
# fatal made the bot give up instantly instead of retrying with another player
# client or another cookie account. A genuinely private video simply fails
# again on every client, which costs a few seconds; a false positive used to
# cost the whole download.
_FATAL_MARKERS = (
    "this video has been removed",
    "account associated with this video has been terminated",
    "video is no longer available",
    "is not a valid url",
    "unsupported url",
    "copyright",
)


def _is_fatal(err: Exception) -> bool:
    low = str(err).lower()
    return any(m in low for m in _FATAL_MARKERS)


# Failures that mean the SESSION is dead/flagged (not the video, not the IP).
# These count against the cookie-pool member that served the request.
#
# "Sign in to confirm you're not a bot" is deliberately NOT here: that is an
# IP-reputation block which fires on requests with perfectly valid cookies, and
# counting it would cool down every healthy account whenever the VPS gets
# flagged. Same for bare HTTP 403 on a stream, which is normally PO-token /
# URL-expiry, not a dead login.
#
# Kept deliberately NARROW. Anything ambiguous was removed after it caused real
# breakage: on a flagged IP, YouTube answers plenty of requests with wording
# that merely *mentions* signing in ("Sign in to view this video", "login
# required", "private video" for a video that is public to a browser). Counting
# those as session failures cooled healthy accounts down, after which the bot
# sent no cookies at all and the fetch step failed on everything. Only messages
# that can ONLY mean "this specific session is not accepted" belong here.
_AUTHISH_MARKERS = (
    "cookies are no longer valid",   # yt-dlp's explicit rotation notice
    "account cookies",              # ditto, other phrasing
)

# Signals the server's IP is being challenged rather than the session.
_IPISH_MARKERS = (
    "not a bot",
    "unusual traffic",
    "too many requests",
    "http error 429",
)


def _is_authish(err: Exception | str) -> bool:
    low = str(err).lower()
    if any(m in low for m in _IPISH_MARKERS):
        return False
    return any(m in low for m in _AUTHISH_MARKERS)


def _is_ip_blocked(err: Exception | str) -> bool:
    low = str(err).lower()
    return any(m in low for m in _IPISH_MARKERS)


def _has_video_formats(info: dict | None) -> bool:
    """True if the extraction actually produced downloadable video formats."""
    if not info:
        return False
    for f in info.get("formats") or []:
        if f.get("vcodec") not in (None, "none") and f.get("height"):
            return True
    return False


class _WarnCatcher:
    """yt-dlp logger that records warnings while staying quiet on stdout.

    The cookie-rotation notice ("The provided YouTube account cookies are no
    longer valid") arrives as a WARNING on an otherwise SUCCESSFUL extraction.
    With no_warnings=True it was invisible, so a dead session kept serving
    requests until the failures piled up. Now it is caught and the jar is
    marked immediately.
    """

    def __init__(self) -> None:
        self.messages: list[str] = []

    def debug(self, msg: str) -> None:
        pass

    def info(self, msg: str) -> None:
        pass

    def warning(self, msg: str) -> None:
        self.messages.append(str(msg))
        log.debug("yt-dlp warning: %s", msg)

    def error(self, msg: str) -> None:
        self.messages.append(str(msg))

    @property
    def rotated(self) -> bool:
        return any("cookies are no longer valid" in m.lower()
                   for m in self.messages)


# A URL is a playlist if it carries a list= param or is a /playlist page.
_PLAYLIST_RE = re.compile(r"[?&]list=([A-Za-z0-9_-]+)", re.IGNORECASE)


def playlist_id(text: str) -> str | None:
    m = _PLAYLIST_RE.search(text or "")
    return m.group(1) if m else None


def is_playlist_url(text: str) -> bool:
    """True if the link references a playlist (ignores the personal 'Watch Later'/'LL')."""
    pid = playlist_id(text)
    if not pid:
        return False
    # RD* = autogenerated 'mix' radios; treat them as non-playlists (endless)
    return not pid.startswith("RD")


def has_single_video(text: str) -> bool:
    """True if a playlist URL also points at one specific video (watch?v=...&list=...)."""
    return "watch?v=" in (text or "") or "youtu.be/" in (text or "")


# -- resolution-based format selection (used for playlists) ----------------
# Each video in a playlist has different format ids, so we select by height.
# Audio 140 (m4a) is preferred for the merge, exactly like single downloads.
RES_FORMATS = {
    "1080": ("bestvideo[height<=1080][ext=mp4]+140/"
             "bestvideo[height<=1080]+bestaudio[ext=m4a]/"
             "bestvideo[height<=1080]+bestaudio/best[height<=1080]/best"),
    "720": ("bestvideo[height<=720][ext=mp4]+140/"
            "bestvideo[height<=720]+bestaudio[ext=m4a]/"
            "bestvideo[height<=720]+bestaudio/best[height<=720]/best"),
    "480": ("bestvideo[height<=480][ext=mp4]+140/"
            "bestvideo[height<=480]+bestaudio[ext=m4a]/"
            "bestvideo[height<=480]+bestaudio/best[height<=480]/best"),
    "360": ("bestvideo[height<=360][ext=mp4]+140/"
            "bestvideo[height<=360]+bestaudio[ext=m4a]/"
            "bestvideo[height<=360]+bestaudio/best[height<=360]/best"),
}
RES_LABELS = {"1080": "1080p", "720": "720p", "480": "480p", "360": "360p", "mp3": "Audio (MP3)"}


def extract_playlist(url: str, max_items: int) -> dict:
    """Flat-list a playlist's entries quickly (no per-video metadata fetch).

    Returns {"title", "count", "entries": [{"url", "title"}, ...]} (<= max_items).
    """
    auth = cookies.cookie_opts()
    catcher = _WarnCatcher()
    opts = {
        "quiet": True,
        "no_warnings": False,
        "logger": catcher,
        "skip_download": True,
        "extract_flat": "in_playlist",
        "noplaylist": False,
        "playlistend": max_items,
        **net_opts(download=False),
        **auth,
    }
    eargs = pot_extractor_args()
    if eargs:
        opts["extractor_args"] = eargs
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as e:
        cookies.finish_run(opts, success=False, auth_failure=_is_authish(e))
        raise
    cookies.finish_run(opts, success=not catcher.rotated,
                       auth_failure=catcher.rotated)
    entries = []
    for e in (info.get("entries") or []):
        if not e:
            continue
        vid_url = e.get("url") or e.get("id")
        if not vid_url:
            continue
        # extract_flat may give a bare id; build a canonical watch url
        if not str(vid_url).startswith("http"):
            vid_url = f"https://www.youtube.com/watch?v={vid_url}"
        entries.append({"url": vid_url, "title": e.get("title") or "Untitled"})
        if len(entries) >= max_items:
            break
    return {
        "title": info.get("title") or "Playlist",
        "count": len(entries),
        "entries": entries,
    }


def human_size(num: int | float | None) -> str:
    if not num:
        return "?"
    num = float(num)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if num < 1024:
            return f"{num:.1f} {unit}"
        num /= 1024
    return f"{num:.1f} PB"


def human_size_ceil(num: int | float | None) -> str:
    """Human-readable size rounded UP — 11.2 MB shows as 12 MB.

    Used for user-facing size *estimates* (quality buttons / previews): the
    real merged file is usually a bit larger than the raw stream sizes, so
    rounding up sets the right expectation. KB/MB round up to whole numbers,
    GB/TB to one decimal.
    """
    if not num:
        return "?"
    num = float(num)
    units = ("B", "KB", "MB", "GB", "TB", "PB")
    i = 0
    while num >= 1024 and i < len(units) - 1:
        num /= 1024
        i += 1
    if units[i] in ("GB", "TB", "PB"):
        return f"{math.ceil(num * 10) / 10:g} {units[i]}"
    c = math.ceil(num)
    if c >= 1024 and i < len(units) - 1:  # e.g. 1023.4 MB -> 1 GB, not 1024 MB
        return f"{math.ceil(num / 1024 * 10) / 10:g} {units[i + 1]}"
    return f"{c:d} {units[i]}"


def human_duration(seconds: int | float | None) -> str:
    if not seconds:
        return "?"
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def probe_media(path: str) -> dict:
    """ffprobe a media file for duration/width/height (best-effort).

    Telegram needs these to render the in-chat preview correctly; without them
    the video shows 00:00 and a wrong (often square) aspect ratio. Returns
    {"duration": int, "width": int, "height": int} with 0 for anything missing.
    """
    import json
    import subprocess
    out = {"duration": 0, "width": 0, "height": 0}
    try:
        proc = subprocess.run(
            ["ffprobe", "-v", "quiet", "-print_format", "json",
             "-show_format", "-show_streams", path],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=60,
        )
        if proc.returncode != 0:
            return out
        data = json.loads(proc.stdout or b"{}")
        dur = (data.get("format") or {}).get("duration")
        if dur:
            out["duration"] = int(float(dur))
        for st in data.get("streams", []):
            if st.get("codec_type") == "video":
                out["width"] = int(st.get("width") or 0)
                out["height"] = int(st.get("height") or 0)
                if not out["duration"] and st.get("duration"):
                    out["duration"] = int(float(st["duration"]))
                break
    except Exception:
        pass
    return out


def extract_info(url: str) -> dict:
    """Fetch video metadata without downloading (blocking; call in executor).

    Rotates through player-client profiles until one returns actual video
    formats, so a single broken client — the classic "Requested format is not
    available" with perfectly good cookies — no longer kills the request. The
    winning profile is stored on the returned dict as "_ytbot_client" and the
    serving cookie account as "_ytbot_cookie", so the download step reuses
    both (format ids differ between clients, and age verification lives on the
    account).

    An auth-style failure gets one more full round with the next healthy
    account before giving up.
    """
    global _last_good_profile
    jar_rounds = max(1, min(2, cookies.healthy_member_count()))
    deadline = time.monotonic() + max(15, config.FETCH_TIMEOUT_SECONDS)
    timed_out = False
    last_err: Exception | None = None
    tried_profiles: list[str] = []

    for jar_try in range(jar_rounds):
        auth = cookies.cookie_opts()
        authenticated = _is_authenticated(auth)
        member = cookies.member_for(auth)
        auth_failure = False
        success = False
        catcher = _WarnCatcher()
        base = {
            "quiet": True,
            "no_warnings": False,
            "logger": catcher,
            "skip_download": True,
            "noplaylist": True,
            # don't blow up inside yt-dlp when a client returns zero formats —
            # we detect that ourselves and move on to the next client
            "ignore_no_formats_error": True,
            **net_opts(download=False),
            **auth,
        }
        try:
            for attempt, name in enumerate(_profiles_to_try(authenticated=authenticated)):
                if time.monotonic() >= deadline:
                    timed_out = True
                    break
                if attempt:
                    time.sleep(min(2 * attempt, 5))
                tried_profiles.append(name)
                opts = {**base}
                eargs = extractor_args_for(name, authenticated=authenticated)
                if eargs:
                    opts["extractor_args"] = eargs
                try:
                    with yt_dlp.YoutubeDL(opts) as ydl:
                        info = ydl.extract_info(url, download=False)
                except Exception as e:
                    if _is_fatal(e):
                        raise
                    last_err = e
                    auth_failure = auth_failure or _is_authish(e)
                    log.info("extract_info failed with client profile %r: %s", name, e)
                    continue
                if not _has_video_formats(info):
                    log.info("client profile %r returned no video formats for %s",
                             name, url)
                    continue
                if catcher.rotated:
                    # Formats came back, but YouTube told us the session is
                    # dead: sideline the jar and let the next one serve.
                    log.warning("cookie session rotated during extraction (%s)",
                                member or "?")
                    auth_failure = True
                    break
                if name != _last_good_profile:
                    log.info("client profile %r worked for %s", name, url)
                _last_good_profile = name
                info["_ytbot_client"] = name
                info["_ytbot_cookie"] = member
                success = True
                return info
        finally:
            cookies.finish_run(base, success=success,
                               auth_failure=auth_failure and not success)

        if timed_out:
            break
        if (auth_failure or catcher.rotated) and jar_try + 1 < jar_rounds:
            log.info("auth-style failure — retrying with the next cookie account")
            continue
        break

    if timed_out:
        raise yt_dlp.utils.DownloadError(
            "Metadata fetch exhausted its retry budget; try again later or "
            "check the VPS network, cookie login and PO-token provider.") from last_err
    if last_err:
        raise last_err
    hint = ("Check the VPS network and JS runtime; restricted videos also "
            "require an age-verified account. A PO-token provider may help."
            if not cookies.has_usable_auth()
            else "Check account age verification, cookie login, VPS network "
                 "and PO-token provider status.")
    raise yt_dlp.utils.DownloadError(
        "YouTube returned no downloadable formats for this video (tried: "
        f"{', '.join(tried_profiles) or 'default'}). {hint}."
    )


def _codec_short(vcodec: str) -> str:
    """avc1.640028 -> avc1, vp09.00.. -> vp9, av01... -> av01."""
    c = (vcodec or "").split(".")[0].lower()
    if c.startswith("vp09") or c == "vp9":
        return "vp9"
    if c.startswith("avc1") or c.startswith("h264"):
        return "avc1"
    if c.startswith("av01"):
        return "av01"
    return c or "?"


def _estimate_size(f: dict, duration: int) -> int:
    """Best available size estimate for a format, in bytes.

    Accuracy order: exact size -> YouTube's own approximation -> bitrate math
    (tbr is in kbit/s, so x1000 — the old x1024 overestimated by ~2.4%).
    """
    size = int(f.get("filesize") or 0)
    if not size:
        size = int(f.get("filesize_approx") or 0)
    if not size and duration and f.get("tbr"):
        size = int((float(f.get("tbr")) * 1000 * duration) / 8)
    return size


def audio_base_size(info: dict) -> int:
    """Size (bytes) of the audio stream that will be merged with the video.

    Prefers format 140 (m4a, the one we actually merge with); falls back to the
    smallest m4a audio, then any audio-only stream.
    """
    duration = int(info.get("duration") or 0)
    fmts = info.get("formats", [])
    by_id = {f.get("format_id"): f for f in fmts}
    f140 = by_id.get("140")
    if f140:
        return _estimate_size(f140, duration)

    audio = [f for f in fmts if f.get("vcodec") in (None, "none")
             and f.get("acodec") not in (None, "none")]
    m4a = [f for f in audio if (f.get("ext") == "m4a")]
    pick = (min(m4a, key=lambda f: _estimate_size(f, duration) or 1e18)
            if m4a else (audio[0] if audio else None))
    if pick:
        return _estimate_size(pick, duration)
    return 0


def build_quality_options(info: dict) -> list[dict]:
    """Build the full list of selectable video qualities (one per format).

    Every progressive/video-only format is listed with its codec, bitrate and a
    size that already includes the audio stream that will be merged in. The
    highest-resolution mp4(avc1) format is tagged as recommended. An audio-only
    (MP3) option is appended at the end.
    """
    audio_size = audio_base_size(info)

    vids = []
    for f in info.get("formats", []):
        if f.get("vcodec") in (None, "none"):
            continue  # audio only
        height = f.get("height")
        if not height:
            continue
        ext = f.get("ext") or "mp4"
        if ext not in ("mp4", "webm"):
            continue
        vsize = _estimate_size(f, int(info.get("duration") or 0))
        has_audio = f.get("acodec") not in (None, "none")
        # total size includes the merged audio unless the stream already has audio
        total = vsize + (0 if has_audio else audio_size) if vsize else 0
        vids.append({
            "format_id": f["format_id"],
            "height": height,
            "fps": int(f.get("fps") or 0),
            "ext": ext,
            "vcodec": _codec_short(f.get("vcodec")),
            "tbr": float(f.get("tbr") or 0),
            "filesize": total,
        })

    # sort: resolution desc, then fps desc, then mp4 before webm, then bitrate desc.
    # this keeps every same-resolution variant grouped together in the list.
    vids.sort(key=lambda o: (o["height"], o["fps"], 1 if o["ext"] == "mp4" else 0, o["tbr"]),
              reverse=True)

    # star the BEST variant of EACH resolution (not just one global pick).
    # "best" within a height = mp4/avc1 first (most compatible), then highest bitrate.
    best_by_height: dict[int, str] = {}
    for h in {o["height"] for o in vids}:
        same = [o for o in vids if o["height"] == h]
        same.sort(key=lambda o: (1 if (o["ext"] == "mp4" and o["vcodec"] == "avc1") else 0,
                                  o["tbr"], o["filesize"]), reverse=True)
        best_by_height[h] = same[0]["format_id"]

    options = []
    for o in vids:
        fps = str(o["fps"]) if o["fps"] else ""
        # `res` carries the frame rate ("1080p60"); `res_plain` never does
        # ("1080p"). The BUTTONS use the plain form — a picker row is narrow and
        # "1080p60 mp4 · 1.2 GB" wraps awkwardly on phones, while the frame rate
        # rarely drives the choice. Everything the user keeps afterwards (the
        # delivered caption, the archive copy, the history entry and the cache
        # key, all derived from `short`/`label`) keeps the frame rate, so no
        # information is actually lost.
        res = f"{o['height']}p{fps}"
        res_plain = f"{o['height']}p"
        br = f"{o['tbr'] / 1000:.1f} Mbps" if o["tbr"] else "?"
        # estimates are rounded UP (11.2 MB -> 12 MB) so nobody is surprised
        size = human_size_ceil(o["filesize"]) if o["filesize"] else "unknown"
        recommended = best_by_height.get(o["height"]) == o["format_id"]
        star = "⭐ " if recommended else ""
        # full label for the message text, compact label for the button,
        # and a short "resolution (FORMAT)" string for the delivered caption.
        label = f"{star}{res} · {o['ext']} ({o['vcodec']}) · {br} · ~{size}"
        btn = f"{star}{res_plain} {o['ext']} · {size}"
        short = f"{res} ({o['ext'].upper()})"
        options.append({
            "key": f"v:{o['format_id']}",
            "label": label,
            "btn": btn,
            "short": short,
            "size": size,
            "filesize": o["filesize"],
            "height": o["height"],
            "ext": o["ext"],
            "vcodec": o["vcodec"],
            "recommended": recommended,
        })

    # audio-only option
    options.append({
        "key": "a:mp3",
        "label": "🎵 Audio only (MP3)",
        "btn": "🎵 Audio (MP3)",
        "short": "MP3",
        "size": "small",
        "filesize": 0,
        "height": 0,
        "vcodec": "mp3",
        "recommended": False,
    })
    return options


def get_thumbnail_url(info: dict) -> str | None:
    """Best available thumbnail URL (highest resolution)."""
    thumbs = info.get("thumbnails") or []
    if not thumbs:
        return info.get("thumbnail")
    # prefer ones with a known width; pick the largest
    best = max(
        thumbs,
        key=lambda t: (t.get("preference") or -100, t.get("width") or 0, t.get("height") or 0),
    )
    return best.get("url") or info.get("thumbnail")


def _progress_wrapper(progress_state: dict):
    """Record measured bytes; yt-dlp invokes this in the download worker."""
    from progress import TransferRate

    rate = TransferRate()

    def hook(d):
        stage = d.get("status")
        if stage == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            done = d.get("downloaded_bytes") or 0
            speed = rate.update(done)
            progress_state.update({
                "done": done, "total": total,
                "percent": min(99.9, done / total * 100) if total else None,
                "speed": speed or 0,
                "eta": (total - done) / speed if total and speed and done < total else None,
                "last_progress": time.monotonic(), "stage": "downloading",
            })
        elif stage == "finished":
            progress_state.update({"done": d.get("downloaded_bytes") or progress_state.get("done", 0),
                                   "speed": 0, "eta": None, "stage": "preparing"})
            rate.reset()
    return hook


def _postprocessor_progress(progress_state: dict):
    def hook(d):
        if d.get("status") == "started":
            progress_state.update({"stage": "processing", "percent": None,
                                   "speed": 0, "eta": None})
    return hook

def _make_cover(info: dict, base: str) -> str | None:
    """Download the video thumbnail and re-encode it as a small JPEG cover.

    Telegram wants a JPEG <=320px for the video thumbnail, so we scale it down
    with ffmpeg. Returns the cover path, or None if anything fails (cover is
    optional and must never break the download).
    """
    url = get_thumbnail_url(info)
    if not url:
        return None
    src = base + ".cover_src"
    out = base + ".cover.jpg"
    try:
        import urllib.request
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=30) as r, open(src, "wb") as f:
            f.write(r.read())
        import subprocess
        proc = subprocess.run(
            ["ffmpeg", "-y", "-i", src, "-vf", "scale=320:-2", "-frames:v", "1", out],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        if proc.returncode == 0 and os.path.exists(out):
            return out
        return None
    except Exception:
        return None
    finally:
        if os.path.exists(src):
            try:
                os.remove(src)
            except OSError:
                pass


def _format_with_fallbacks(format_id: str, height: int = 0) -> str:
    """Format spec for one picked format id, with layered fallbacks.

    Preference: the exact format + m4a audio -> same format + any audio ->
    the same *resolution* from whatever formats are currently offered (format
    ids can vanish between the listing and the download!) -> the bare format
    -> anything. This is what makes a picked button survive YouTube swapping
    format lists under our feet.
    """
    h_fallback = ""
    if height:
        h_fallback = (f"bv*[height<={height}][ext=mp4]+ba[ext=m4a]/"
                      f"bv*[height<={height}]+ba/b[height<={height}]/")
    return (f"{format_id}+140/{format_id}+bestaudio[ext=m4a]/"
            f"{format_id}+bestaudio/{h_fallback}{format_id}/bv*+ba/b")


def _do_download(url: str, quality_key: str, outtmpl: str, progress_state: dict,
                 client: str | None = None, height: int = 0,
                 cookie_member: str | None = None) -> tuple[str, str | None]:
    """Actual download (blocking). Returns (file_path, cover_path|None).

    `client` is the player-client profile that produced the format listing
    (so the format ids match); `cookie_member` pins the pool account that
    listed them; `height` enables same-resolution fallbacks. A cover
    thumbnail is produced only for video downloads.
    """
    is_audio = quality_key.startswith("a:")
    if is_audio:
        fmt = "bestaudio/best"
    else:
        format_id = quality_key.split(":", 1)[1]
        fmt = _format_with_fallbacks(format_id, height)
    return _download_with_format(url, fmt, is_audio, outtmpl, progress_state,
                                 client=client, cookie_member=cookie_member)


def download_by_resolution(url: str, res_key: str, outtmpl: str,
                           progress_state: dict) -> tuple[str, str | None]:
    """Download one video at a target resolution (used for playlists).

    res_key is one of RES_FORMATS keys ("1080".."360") or "mp3".
    """
    if res_key == "mp3":
        return _download_with_format(url, "bestaudio/best", True, outtmpl, progress_state)
    fmt = RES_FORMATS.get(res_key, RES_FORMATS["720"])
    return _download_with_format(url, fmt, False, outtmpl, progress_state)


def _download_with_format(url: str, fmt: str, is_audio: bool, outtmpl: str,
                          progress_state: dict,
                          client: str | None = None,
                          cookie_member: str | None = None) -> tuple[str, str | None]:
    """Shared yt-dlp download: builds opts from a format spec, makes a cover,
    and tags MP3s. Returns (file_path, cover_path|None).

    Like extract_info, this rotates through player-client profiles when a
    client-specific failure occurs (missing format, 403, bot check, ...), so
    one broken client doesn't fail the whole download.
    """
    global _last_good_profile
    if is_audio:
        base = {
            "format": fmt,
            "outtmpl": outtmpl,
            "postprocessors": [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }],
        }
    else:
        base = {
            "format": fmt,
            "merge_output_format": "mp4",
            "outtmpl": outtmpl,
        }

    auth = cookies.cookie_opts(member=cookie_member)
    authenticated = _is_authenticated(auth)
    catcher = _WarnCatcher()
    base.update({
        "quiet": True,
        "no_warnings": False,
        "logger": catcher,
        "noplaylist": True,
        "progress_hooks": [_progress_wrapper(progress_state)],
        "postprocessor_hooks": [_postprocessor_progress(progress_state)],
        **net_opts(download=True),
        **auth,
    })

    info = None
    path = None
    last_err: Exception | None = None
    # try/finally (rather than a finish_run() call on each exit branch) is what
    # guarantees the disposable cookie copy is always released: anything that
    # raises between here and the end of the retry loop would otherwise leak
    # the temp file and its bookkeeping entry.
    try:
        # the profile that listed the formats first, then the rest.
        order = _profiles_to_try(authenticated=authenticated)
        if client and client in order:
            order.remove(client)
            order.insert(0, client)
        elif client and (client == "default"
                         or _profile_clients(client, authenticated=authenticated)):
            # the listing client is still valid even if it's not in the current
            # ladder — try it first anyway, its format ids are the ones we have
            order.insert(0, client)
        # Mid-stream cuts (403 / PO-token enforcement / expiring URLs) are often
        # transient for the SAME client: retry it once with freshly extracted
        # URLs — the .part file resumes where it stopped — before rotating to a
        # different client whose format ids may differ.
        order = ([order[0]] + order)[:5]

        for attempt, name in enumerate(order):
            if attempt:
                progress_state.update({"percent": None, "speed": 0, "eta": None,
                                       "done": 0, "total": 0, "stage": "retrying"})
                time.sleep(min(2 * attempt, 6))
            opts = {**base}
            eargs = extractor_args_for(name, authenticated=authenticated)
            if eargs:
                opts["extractor_args"] = eargs
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=True)
                    if info.get("requested_downloads"):
                        path = info["requested_downloads"][0]["filepath"]
                    else:
                        path = ydl.prepare_filename(info)
                        if is_audio:
                            path = os.path.splitext(path)[0] + ".mp3"
                if not path or not os.path.exists(path):
                    # Treat a missing output like any other failure so the next
                    # client profile still gets its turn.
                    raise yt_dlp.utils.DownloadError(
                        "Download finished but the output file is missing.")
                _last_good_profile = name
                last_err = None
                break
            except Exception as e:
                log.info("download failed with client profile %r: %s", name, e)
                last_err = e
                if _is_fatal(e):
                    break
        if last_err is not None:
            raise last_err
    finally:
        ok = last_err is None and not catcher.rotated
        cookies.finish_run(
            base, success=ok,
            auth_failure=catcher.rotated
            or bool(last_err is not None and _is_authish(last_err)))

    # a cover thumbnail is used as the video/audio thumbnail and embedded in MP3s
    cover = _make_cover(info, os.path.splitext(path)[0])
    if is_audio:
        _tag_mp3(path, info, cover)
    return path, cover


def _tag_mp3(path: str, info: dict, cover_path: str | None) -> None:
    """Write ID3 tags + cover art to the MP3 (best-effort, never raises).

    Artist = YouTube channel, Title = video title, comment/album = bot handle.
    """
    try:
        from mutagen.id3 import ID3, APIC, TIT2, TPE1, TALB, COMM, ID3NoHeaderError
        try:
            tags = ID3(path)
        except ID3NoHeaderError:
            tags = ID3()

        title = info.get("title") or "Untitled"
        artist = info.get("uploader") or info.get("channel") or "YouTube"
        try:
            import database as db
            handle = db.get_setting("bot_username", "") or "@StanYtDownloaderbot"
        except Exception:
            handle = "@StanYtDownloaderbot"
        signature = f"Downloaded with {handle}"

        tags.setall("TIT2", [TIT2(encoding=3, text=title)])
        tags.setall("TPE1", [TPE1(encoding=3, text=artist)])
        tags.setall("TALB", [TALB(encoding=3, text=signature)])
        tags.setall("COMM", [COMM(encoding=3, lang="eng", desc="", text=signature)])

        if cover_path and os.path.exists(cover_path):
            with open(cover_path, "rb") as cf:
                tags.setall("APIC", [APIC(
                    encoding=3, mime="image/jpeg", type=3, desc="Cover", data=cf.read(),
                )])
        tags.save(path)
    except Exception:
        pass  # tagging is optional; a missing tag must never fail the download


def _proxy_label() -> str:
    """Proxy description safe to show in Telegram (credentials stripped).

    A proxy URL often embeds user:password — printing it raw into the admin
    chat would leak it into message history.
    """
    if not config.YTDLP_PROXY:
        return "(off)"
    try:
        from urllib.parse import urlsplit
        parsed = urlsplit(config.YTDLP_PROXY)
        host = parsed.hostname or "configured"
        port = f":{parsed.port}" if parsed.port else ""
        return f"{parsed.scheme or 'proxy'}://{host}{port}"
    except (TypeError, ValueError):
        return "(configured; credentials hidden)"


def diagnose(url: str) -> dict:
    """Run one extraction per client profile and report the exact outcomes.

    Powers the admin panel's 🔬 Diagnose tool: instead of guessing why a
    restricted video fails, the admin sees per-client results with the very
    cookie account, proxy and PO-token state that real requests use.
    """
    base_ck = cookies.cookie_opts()
    authenticated = _is_authenticated(base_ck)
    member = cookies.member_for(base_ck)
    results: list[dict] = []
    age_limit = 0
    rotated = False
    try:
        for name in _profiles_to_try(authenticated=authenticated):
            catcher = _WarnCatcher()
            opts = {
                "quiet": True,
                "no_warnings": False,
                "logger": catcher,
                "skip_download": True,
                "noplaylist": True,
                "ignore_no_formats_error": True,
                **net_opts(download=False),
                **base_ck,
            }
            eargs = extractor_args_for(name, authenticated=authenticated)
            if eargs:
                opts["extractor_args"] = eargs
            row = {"profile": name, "ok": False, "formats": 0, "error": ""}
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=False)
                fmts = [f for f in (info.get("formats") or [])
                        if f.get("vcodec") not in (None, "none") and f.get("height")]
                row["formats"] = len(fmts)
                row["ok"] = bool(fmts)
                age_limit = max(age_limit, int(info.get("age_limit") or 0))
                if not fmts:
                    row["error"] = "no video formats returned"
            except Exception as e:
                row["error"] = str(e)[:180]
                if _is_ip_blocked(e):
                    row["error"] += "  [IP flagged, not the cookies]"
            rotated = rotated or catcher.rotated
            if catcher.rotated:
                row["error"] = (row["error"] + "  [session rotated]").strip()
            results.append(row)
    finally:
        any_ok = any(r["ok"] for r in results)
        cookies.finish_run(base_ck, success=any_ok and not rotated,
                           auth_failure=rotated)

    pot = cookies.pot_provider_status()
    return {
        "url": url,
        "cookie_member": member or "(none)",
        "authenticated": authenticated,
        "age_limit": age_limit,
        "session_rotated": rotated,
        "proxy": _proxy_label(),
        "ipv4": config.FORCE_IPV4,
        "pot_plugin": pot["plugin"],
        "pot_service": pot["service"],
        "pot_ready": pot["ready"],
        "pot_error": pot["error"],
        "results": results,
    }


async def adiagnose(url: str) -> dict:
    return await asyncio.to_thread(diagnose, url)


# -- async wrappers --------------------------------------
async def aextract_info(url: str) -> dict:
    return await asyncio.to_thread(extract_info, url)


async def aextract_playlist(url: str, max_items: int) -> dict:
    return await asyncio.to_thread(extract_playlist, url, max_items)


async def _join_worker_on_cancel(worker):
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        # Threaded yt-dlp cannot be interrupted safely. Keep its slot and
        # temporary files until the synchronous worker has actually exited.
        try:
            await asyncio.shield(worker)
        except Exception:
            pass
        raise


async def adownload(url: str, quality_key: str, outtmpl: str, progress_state: dict,
                    client: str | None = None, height: int = 0,
                    cookie_member: str | None = None) -> tuple[str, str | None]:
    worker = asyncio.create_task(asyncio.to_thread(
        _do_download, url, quality_key, outtmpl, progress_state, client, height,
        cookie_member))
    return await _join_worker_on_cancel(worker)


async def adownload_resolution(url: str, res_key: str, outtmpl: str,
                               progress_state: dict) -> tuple[str, str | None]:
    worker = asyncio.create_task(asyncio.to_thread(
        download_by_resolution, url, res_key, outtmpl, progress_state))
    return await _join_worker_on_cancel(worker)
