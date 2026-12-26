"""Subtitles: download srv3 via yt-dlp, convert to a clean SRT, and hardsub via ffmpeg."""
import asyncio
import contextlib
import glob
import logging
import os
import re
import time
import xml.etree.ElementTree as ET

import yt_dlp

import cookies
import downloader as _dl

log = logging.getLogger("ytbot.subtitles")


class SubtitleError(RuntimeError):
    """Subtitle download failed for network/throttling reasons (retryable)."""


FONTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts")
HARDSUB_FONT = "Vazirmatn Medium"


def ff_escape(value: str) -> str:
    out: list[str] = []
    for ch in value or "":
        if ch == "\\":
            out.append("\\\\\\\\")
        elif ch in ":'":
            out.append("\\\\" + ch)
        elif ch in ",;[]":
            out.append("\\" + ch)
        else:
            out.append(ch)
    return "".join(out)


PREFERRED = [
    "en", "fa", "ar", "es", "fr", "de", "ru", "tr", "hi",
    "ja", "ko", "it", "pt", "zh-Hans", "zh-Hant", "ur", "id",
]

LANG_NAMES = {
    "en": "English", "fa": "Persian", "ar": "Arabic", "es": "Spanish",
    "fr": "French", "de": "German", "ru": "Russian", "tr": "Turkish",
    "hi": "Hindi", "ja": "Japanese", "ko": "Korean", "it": "Italian",
    "pt": "Portuguese", "zh-Hans": "Chinese (S)", "zh-Hant": "Chinese (T)",
    "ur": "Urdu", "id": "Indonesian",
}


def lang_label(code: str, auto: bool) -> str:
    name = LANG_NAMES.get(code, code)
    return f"{name}{' (auto)' if auto else ''}"


def build_subtitle_options(info: dict, max_items: int = 24) -> list[dict]:
    manual = info.get("subtitles") or {}
    auto = info.get("automatic_captions") or {}

    out: list[dict] = []
    seen: set[str] = set()

    for code in manual:
        if code in seen:
            continue
        seen.add(code)
        out.append({"code": code, "auto": False})

    for code in PREFERRED:
        if code in auto and code not in seen:
            seen.add(code)
            out.append({"code": code, "auto": True})

    if not out and auto:
        for code in list(auto)[:max_items]:
            out.append({"code": code, "auto": True})

    return out[:max_items]


def _ts(ms: int) -> str:
    ms = max(0, int(ms))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1_000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


_DIGIT_MAP = {0x06F0 + i: str(i) for i in range(10)}
_DIGIT_MAP.update({0x0660 + i: str(i) for i in range(10)})

_RTL_RE = re.compile(
    r"[\u0590-\u05FF\u0600-\u06FF\u0700-\u074F\u0750-\u077F"
    r"\u08A0-\u08FF\uFB1D-\uFDFF\uFE70-\uFEFF]"
)

RLE = "\u202b"
PDF = "\u202c"


def _normalize_rtl(text: str) -> str:
    text = text.translate(_DIGIT_MAP)
    if _RTL_RE.search(text):
        text = re.sub(r"[\u200e\u200f\u202a-\u202e\u2066-\u2069]", "", text)
        text = RLE + text + PDF
    return text


def _clean_text(text: str) -> str:
    t = text
    t = re.sub(r"\[[^\]]*\]", " ", t)
    t = re.sub(r"[♪♫🎵🎶]+", " ", t)
    t = t.replace(">>", " ").replace("<<", " ")
    t = re.sub(r"^\s*[-–—]\s+", "", t)
    t = re.sub(r"\s+", " ", t).strip()
    if t:
        t = _normalize_rtl(t)
    return t


def _as_int(value, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _parse_srv3(xml_text: str) -> list[dict]:
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        log.info("srv3 subtitle was not valid XML (%d bytes)", len(xml_text or ""))
        return []
    events: list[dict] = []
    for p in root.iter("p"):
        start = _as_int(p.get("t"), 0)
        dur = p.get("d")
        d_ms = _as_int(dur, 0) if dur else 0
        end = start + d_ms if d_ms else None

        parts: list[str] = []
        if p.text:
            parts.append(p.text)
        for s in p:
            if s.text:
                parts.append(s.text)
            if s.tail:
                parts.append(s.tail)
        text = _clean_text(re.sub(r"\s+", " ", "".join(parts)).strip())
        if not text:
            continue
        events.append({"start": start, "end": end, "text": text})

    events.sort(key=lambda e: e["start"])
    return events


def _parse_json3(json_text: str) -> list[dict]:
    import json
    try:
        data = json.loads(json_text)
    except Exception:
        return []
    if not isinstance(data, dict):
        return []

    raw_events = data.get("events")
    if not isinstance(raw_events, list):
        return []

    events: list[dict] = []
    for ev in raw_events:
        if not isinstance(ev, dict):
            continue
        start = _as_int(ev.get("tStartMs"), 0)
        dur = _as_int(ev.get("dDurationMs"), 0)
        end = start + dur if dur else None

        parts: list[str] = []
        segs = ev.get("segs")
        if isinstance(segs, list):
            for seg in segs:
                if isinstance(seg, dict):
                    piece = seg.get("utf8")
                    if isinstance(piece, str):
                        parts.append(piece)
                elif isinstance(seg, str):
                    parts.append(seg)

        text = _clean_text(re.sub(r"\s+", " ", "".join(parts)).strip())
        if not text:
            continue
        events.append({"start": start, "end": end, "text": text})

    events.sort(key=lambda e: e["start"])
    return events


def _parse_vtt(vtt_text: str) -> list[dict]:
    events: list[dict] = []
    lines = vtt_text.splitlines()

    def parse_time(ts: str) -> int:
        parts = ts.replace(",", ".").split(":")
        s = float(parts[-1])
        m = int(parts[-2])
        h = int(parts[-3]) if len(parts) > 2 else 0
        return int((h * 3600 + m * 60 + s) * 1000)

    start = end = None
    text_lines = []

    for line in lines:
        line = line.strip()
        if not line or line == "WEBVTT" or line.startswith("Kind:") or line.startswith("Language:"):
            continue

        if " --> " in line:
            if start is not None and text_lines:
                text = _clean_text(re.sub(r"\s+", " ", " ".join(text_lines)).strip())
                if text:
                    events.append({"start": start, "end": end, "text": text})
            text_lines = []

            try:
                t1, t2 = line.split(" --> ")
                t2 = t2.split(" ")[0]
                start = parse_time(t1)
                end = parse_time(t2)
            except Exception:
                start = end = None
        elif start is not None:
            line = re.sub(r"<[^>]+>", "", line)
            text_lines.append(line)

    if start is not None and text_lines:
        text = _clean_text(re.sub(r"\s+", " ", " ".join(text_lines)).strip())
        if text:
            events.append({"start": start, "end": end, "text": text})

    events.sort(key=lambda e: e["start"])
    return events


def _strip_bidi(t: str) -> str:
    return re.sub(r"[\u200e\u200f\u202a-\u202e\u2066-\u2069]", "", t)


def _dedupe(events: list[dict]) -> list[dict]:
    cleaned: list[dict] = []
    for ev in events:
        text, start, end = ev["text"], ev["start"], ev["end"]
        if cleaned:
            prev = cleaned[-1]
            t1 = _strip_bidi(prev["text"])
            t2 = _strip_bidi(text)

            if start > (prev["end"] or prev["start"]) + 0.3:
                cleaned.append({"start": start, "end": end, "text": text})
                continue

            if t1 == t2:
                if end:
                    prev["end"] = max(prev["end"] or 0, end)
                continue

            if t2.startswith(t1) and len(t2) > len(t1):
                prev["text"] = text
                if end:
                    prev["end"] = max(prev["end"] or 0, end)
                continue

            if t1.startswith(t2):
                if end:
                    prev["end"] = max(prev["end"] or 0, end)
                continue

        cleaned.append({"start": start, "end": end, "text": text})

    for i in range(len(cleaned) - 1):
        ev = cleaned[i]
        next_ev = cleaned[i + 1]

        if not ev["end"] or ev["end"] <= ev["start"]:
            ev["end"] = ev["start"] + 2000

        if ev["end"] > next_ev["start"]:
            ev["end"] = next_ev["start"]

        if ev["end"] <= ev["start"]:
            ev["end"] = ev["start"] + 10
            next_ev["start"] = max(next_ev["start"], ev["end"])

    if cleaned:
        last = cleaned[-1]
        if not last["end"] or last["end"] <= last["start"]:
            last["end"] = last["start"] + 2000

    return cleaned


def _bot_username() -> str:
    try:
        import database as db
        return db.get_setting("bot_username", "") or "@StanYtDownloaderbot"
    except Exception:
        return "@StanYtDownloaderbot"


SRT_COLOR = "#FFFF00"


def _color(text: str) -> str:
    return f'<font color="{SRT_COLOR}">{text}</font>'


def subs_to_srt(raw_text: str, ext: str, colorize: bool = True) -> str:
    def fmt(text: str) -> str:
        return _color(text) if colorize else text

    if ext == ".json3":
        parsed = _parse_json3(raw_text)
    elif ext == ".vtt":
        parsed = _parse_vtt(raw_text)
    else:
        parsed = _parse_srv3(raw_text)

    events = _dedupe(parsed)
    blocks = []
    for i, ev in enumerate(events, 1):
        blocks.append(f"{i}\n{_ts(ev['start'])} --> {_ts(ev['end'])}\n{fmt(ev['text'])}\n")

    if events:
        last_end = events[-1]["end"] or (events[-1]["start"] + 2000)
        sig_start = last_end + 500
        sig_end = sig_start + 4000
        sig_text = f"Downloaded with {_bot_username()}"
        blocks.append(
            f"{len(events) + 1}\n{_ts(sig_start)} --> {_ts(sig_end)}\n{fmt(sig_text)}\n")

    return "\n".join(blocks)


def srv3_file_to_srt(sub_path: str, srt_path: str, colorize: bool = True) -> str:
    with open(sub_path, "r", encoding="utf-8") as f:
        raw_text = f.read()

    ext = os.path.splitext(sub_path)[1].lower()
    srt = subs_to_srt(raw_text, ext, colorize=colorize)
    if not srt.strip():
        raise RuntimeError("Subtitle was empty or could not be parsed.")
    with open(srt_path, "w", encoding="utf-8") as f:
        f.write(srt)
    return srt_path


def _find_subtitle_file(out_base: str) -> str | None:
    for m in glob.glob(glob.escape(out_base) + ".*"):
        if m.endswith((".srv3", ".json3", ".vtt")):
            try:
                if os.path.getsize(m) > 0:
                    return m
            except OSError:
                continue
    return None


def _download_subtitle(url: str, lang: str, auto: bool, out_dir: str, uid: str,
                       member: str | None = None) -> str | None:
    out_base = os.path.join(out_dir, uid)
    pot = _dl.pot_extractor_args()
    base_opts = {
        "skip_download": True,
        "writesubtitles": not auto,
        "writeautomaticsub": auto,
        "subtitleslangs": [lang],
        "subtitlesformat": "json3/srv3/vtt/best",
        "outtmpl": out_base + ".%(ext)s",
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        **_dl.net_opts(download=False),
    }
    if pot:
        base_opts["extractor_args"] = pot
    cookie = cookies.cookie_opts(member=member)

    attempts: list[dict] = [
        {**base_opts, **cookie},
        {**base_opts, **cookie},
        {**base_opts},
    ]

    errors: list[str] = []
    success = False
    auth_failure = False
    try:
        for i, opts in enumerate(attempts):
            if i:
                time.sleep(1.5 * i)
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    ydl.download([url])
            except Exception as e:
                log.info("subtitle attempt %d/%d failed: %s", i + 1, len(attempts), e)
                errors.append(str(e))
                auth_failure = auth_failure or _dl._is_authish(e)
            path = _find_subtitle_file(out_base)
            if path:
                success = bool(opts.get("cookiefile") or opts.get("cookiesfrombrowser"))
                return path

        if errors:
            low = " ".join(errors).lower()
            if "429" in low or "too many requests" in low:
                raise SubtitleError(
                    "YouTube is rate-limiting subtitle downloads right now "
                    "(HTTP 429). Please try again in a few minutes.")
            raise SubtitleError(
                f"Subtitle download failed after {len(attempts)} attempts: "
                f"{errors[-1][:150]}")
        return None
    finally:
        cookies.finish_run(cookie, success=success,
                           auth_failure=auth_failure and not success)


async def adownload_subtitle(url: str, lang: str, auto: bool, out_dir: str, uid: str,
                             member: str | None = None) -> str | None:
    return await asyncio.to_thread(_download_subtitle, url, lang, auto, out_dir,
                                   uid, member)


def _probe_dimensions(path: str) -> tuple[int, int]:
    import json
    import subprocess
    try:
        proc = subprocess.run(
            ["ffprobe", "-v", "quiet", "-print_format", "json",
             "-show_streams", "-select_streams", "v:0", path],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=60,
        )
        data = json.loads(proc.stdout or b"{}")
        st = (data.get("streams") or [{}])[0]
        return int(st.get("width") or 0), int(st.get("height") or 0)
    except Exception:
        return 0, 0


def _probe_duration_seconds(path: str) -> float:
    import json
    import subprocess
    try:
        proc = subprocess.run(
            ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", path],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=60,
        )
        data = json.loads(proc.stdout or b"{}")
        return float((data.get("format") or {}).get("duration") or 0)
    except Exception:
        return 0.0


def _parse_out_time(val: str) -> int:
    try:
        hms, _, micro = val.strip().partition(".")
        h, m, s = (int(x) for x in hms.split(":"))
        us = int((micro or "0").ljust(6, "0")[:6])
        return ((h * 3600 + m * 60 + s) * 1_000_000) + us
    except (ValueError, AttributeError):
        return 0


async def hardsub(video_path: str, srt_path: str, out_path: str,
                  progress_state: dict | None = None) -> str:
    import shutil
    workdir = os.path.dirname(os.path.abspath(video_path))
    v = os.path.basename(video_path)
    s = os.path.basename(srt_path)
    o = os.path.basename(out_path)

    local_srt = os.path.join(workdir, s)
    if os.path.abspath(srt_path) != os.path.abspath(local_srt):
        shutil.copy2(srt_path, local_srt)

    width, height = await asyncio.to_thread(_probe_dimensions, video_path)

    playres_x = 384
    playres_y = max(1, round(384 * height / width)) if width else 216

    font_size = 22
    margin_v = max(10, round(playres_y * 0.08))
    box_pad = 8.5

    style = (
        f"FontName={HARDSUB_FONT},Fontsize={font_size},"
        "PrimaryColour=&H0000FFFF&,OutlineColour=&H40000000&,BackColour=&HFF000000&,"
        f"BorderStyle=3,Outline={box_pad},Shadow=0,MarginV={margin_v}"
    )

    sub = (f"subtitles={ff_escape(s)}"
           f":fontsdir={ff_escape(FONTS_DIR)}"
           f":force_style={ff_escape(style)}")
    if width and height:
        sub += f":original_size={playres_x}x{playres_y}"

    total = await asyncio.to_thread(_probe_duration_seconds, video_path)
    if progress_state is not None:
        progress_state.update({"percent": 0.0 if total > 0 else None,
                               "speed_x": 0.0, "eta": None})

    cmd = [
        "ffmpeg", "-y", "-i", v,
        "-vf", sub,
        "-c:a", "copy",
        "-preset", "veryfast", "-crf", "23",
        "-progress", "pipe:1", "-nostats", "-loglevel", "error",
        o,
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd, cwd=workdir,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    async def _drain_stderr() -> bytes:
        try:
            return await proc.stderr.read()
        except Exception:
            return b""

    err_task = asyncio.create_task(_drain_stderr())

    out_us = 0
    speed_x = 0.0
    smooth_speed = 0.0
    last_speed_at = time.monotonic()
    try:
        while True:
            line = await proc.stdout.readline()
            if not line:
                break
            key, _, val = line.decode("utf-8", "ignore").strip().partition("=")
            if key in ("out_time_us", "out_time_ms"):
                try:
                    out_us = max(out_us, int(val))
                except ValueError:
                    pass
            elif key == "out_time":
                out_us = max(out_us, _parse_out_time(val))
            elif key == "speed":
                try:
                    speed_x = float(val.strip().rstrip("x") or 0)
                except ValueError:
                    pass
            elif key == "progress" and progress_state is not None:
                done_s = out_us / 1_000_000
                now = time.monotonic()
                if speed_x > 0:
                    blend = min(1.0, (now - last_speed_at) / 3.0)
                    smooth_speed = (smooth_speed + blend * (speed_x - smooth_speed)) if smooth_speed else speed_x
                    last_speed_at = now
                progress_state["speed_x"] = smooth_speed
                progress_state["last_progress"] = now
                if total > 0:
                    done_s = min(total, done_s)
                    progress_state["percent"] = done_s / total * 100
                    progress_state["eta"] = (max(0.0, (total - done_s) / smooth_speed)
                                             if smooth_speed > 0.05 else None)
                else:
                    progress_state["encoded_seconds"] = done_s
                    progress_state["eta"] = None
                if val == "end":
                    progress_state["percent"] = 100.0
                    progress_state["eta"] = 0.0
        err = await err_task
        rc = await proc.wait()
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            except Exception:
                log.exception("could not kill the hardsub ffmpeg process")
            else:
                log.info("hardsub cancelled — ffmpeg killed")
            with contextlib.suppress(Exception):
                await proc.wait()
        if not err_task.done():
            err_task.cancel()
            with contextlib.suppress(BaseException):
                await err_task

    if rc != 0:
        raise RuntimeError((err or b"").decode("utf-8", "ignore")[-400:] or "ffmpeg failed")
    return out_path
