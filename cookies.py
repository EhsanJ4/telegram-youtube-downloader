"""Cookie management for yt-dlp: discovery, validation, normalisation and safe use.

Why this module exists
----------------------
The single biggest source of "the bot suddenly can't download" reports is a
broken cookie setup, especially on Linux servers:

1.  The admin drops a ``cookies.txt`` in the bot folder but never sets
    ``COOKIES_FILE`` in ``.env`` -> the file was silently ignored.
    (Fixed: common cookie file names are now auto-detected.)
2.  ``COOKIES_FILE`` contains a *relative* path while the bot runs under
    systemd with a different working directory -> file "not found".
    (Fixed: relative paths are resolved against the project directory.)
3.  The file was exported/edited on Windows and carries a UTF-8 BOM, CRLF
    line endings, or is UTF-16 encoded -> yt-dlp fails with
    "does not look like a Netscape format cookies file".
    (Fixed: files are transparently normalised before use.)
4.  The browser extension exported JSON instead of the Netscape format.
    (Detected and reported with a clear message in the admin panel.)
5.  Several concurrent downloads share one cookie file which yt-dlp *writes
    back* on exit -> races can corrupt the master file, and a read-only
    file (e.g. owned by root) makes yt-dlp crash.
    (Fixed: every yt-dlp run gets its own disposable, normalised copy;
    the master file is only ever read.)

What the "authenticated" check really means
-------------------------------------------
This module deliberately mirrors yt-dlp's *own* definition of a logged-in
YouTube session (``YoutubeBaseInfoExtractor._has_auth_cookies``): the jar needs
``LOGIN_INFO`` **and** at least one of ``SAPISID`` / ``__Secure-1PAPISID`` /
``__Secure-3PAPISID``. Older versions of this file counted ``SID``/``HSID`` as
proof of login, which reported "login OK" for jars yt-dlp treated as logged
out — the classic "cookies look fine but age-restricted videos still fail".

Run lifecycle
-------------
Every yt-dlp call pairs ``cookie_opts()`` with exactly one ``finish_run()``.
``finish_run()`` records health, optionally writes rotated cookies back, and
always deletes the disposable copy — so temp files and bookkeeping never leak,
not even on the error paths.

The admin panel gets a "Cookies" section (see handlers/admin_handlers.py)
showing exactly what file is used, whether it parses, whether login cookies
are present/expired, plus upload / test / delete actions.
"""
import hashlib
import json
import logging
import os
import re
import stat
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone

import config
import database as db

log = logging.getLogger("ytbot.cookies")

# Project root (the folder this file lives in).
BASE_DIR = config.BASE_DIR

# File names that are picked up automatically when found in the bot folder.
AUTO_DETECT_NAMES = (
    "cookies.txt",
    "cookie.txt",
    "youtube_cookies.txt",
    "youtube.com_cookies.txt",
    "www.youtube.com_cookies.txt",
    "yt_cookies.txt",
)

# Where a cookie file uploaded through the admin panel is stored.
MANAGED_PATH = os.path.join(BASE_DIR, "cookies.txt")

# yt-dlp considers a YouTube session authenticated when LOGIN_INFO is present
# AND at least one SAPISID-family cookie exists (it builds the SAPISIDHASH
# authorization header from those). Keep this in sync with
# yt_dlp/extractor/youtube/_base.py::_has_auth_cookies.
LOGIN_COOKIE = "LOGIN_INFO"
AUTH_SID_COOKIES = {"SAPISID", "__Secure-1PAPISID", "__Secure-3PAPISID"}
# Session-id cookies: not sufficient on their own, but useful to report on.
SESSION_ID_COOKIES = {"SID", "HSID", "SSID", "APISID",
                      "__Secure-1PSID", "__Secure-3PSID"}
LOGIN_COOKIES = {LOGIN_COOKIE, *AUTH_SID_COOKIES, *SESSION_ID_COOKIES}

_NETSCAPE_HEADER = "# Netscape HTTP Cookie File"
_HEADER_RE = re.compile(r"#( Netscape)? HTTP Cookie File", re.IGNORECASE)

# Cookie files are tiny; refuse to slurp anything absurd.
_MAX_READ = 2 * 1024 * 1024


# Disposable per-run copies live here (tiny files, purged automatically).
def _tmp_dir() -> str:
    return os.path.join(config.DOWNLOAD_DIR, ".cookies_tmp")


# -- encoding / format normalisation ----------------------
def _decode(data: bytes) -> str:
    """Bytes -> text, coping with UTF-16 and BOMs from Windows editors."""
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        try:
            return data.decode("utf-16")
        except UnicodeDecodeError:
            return data.decode("latin-1")
    if data[:3] == b"\xef\xbb\xbf":
        return data[3:].decode("utf-8", "replace")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("latin-1")


def normalize_text(raw: bytes | str) -> str:
    """Return cookie-file text that yt-dlp is guaranteed to accept format-wise.

    - decodes UTF-16 / strips BOM
    - converts CRLF / CR line endings to LF
    - prepends the Netscape magic header if it's missing
    - repairs space-separated exports (some tools emit spaces, not TABs)
    """
    text = _decode(raw) if isinstance(raw, bytes) else raw
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    stripped = text.lstrip("\n \t")
    if stripped[:1] in ("[", "{"):
        return stripped  # JSON export — leave as-is so analyze_text reports it
    text = _retab(stripped)
    if not _HEADER_RE.match(text.split("\n", 1)[0].strip()):
        text = _NETSCAPE_HEADER + "\n" + text
    if not text.endswith("\n"):
        text += "\n"
    return text


def _retab(text: str) -> str:
    """Rebuild TAB separators for cookie lines that use runs of spaces.

    Some exporters (and every "helpful" text editor that reformats on save)
    turn the TABs into spaces, after which yt-dlp reads the whole line as one
    field and rejects the file. A cookie line is exactly 7 fields, so a line
    that yields 7 fields when split on whitespace is safe to re-join with TABs.
    A cookie *value* can itself contain spaces, so we only rewrite lines that
    are unambiguous: no TAB present and exactly 7 whitespace-separated parts.
    """
    out: list[str] = []
    for line in text.split("\n"):
        if not line.strip() or "\t" in line:
            out.append(line)
            continue
        bare = line[len("#HttpOnly_"):] if line.startswith("#HttpOnly_") else line
        if bare.lstrip().startswith("#"):
            out.append(line)
            continue
        parts = bare.split()
        if len(parts) == 7:
            prefix = "#HttpOnly_" if line.startswith("#HttpOnly_") else ""
            out.append(prefix + "\t".join(parts))
        else:
            out.append(line)
    return "\n".join(out)


def _is_youtube_domain(domain: str) -> bool:
    """True for youtube.com / google.com and their subdomains only.

    Substring matching ("youtube" in domain) used to count cookies from
    unrelated hosts such as ``notyoutube.example.com`` and made the panel
    report a healthy YouTube jar where there was none.
    """
    dom = (domain or "").lstrip(".").lower()
    return (dom in {"youtube.com", "google.com"}
            or dom.endswith((".youtube.com", ".google.com")))


# -- analysis ----------------------------------------------
def analyze_text(text: str) -> dict:
    """Parse cookie-file text and report format/health details.

    Returns a dict:
      format:         "netscape" | "json" | "empty" | "unknown"
      cookies:        total cookie lines parsed
      youtube:        cookies for youtube.com/google.com (and subdomains)
      login:          login-relevant cookies found (subset of youtube)
      auth_cookie_ok: LOGIN_INFO + a SAPISID-family cookie, both unexpired
                      (this is exactly what yt-dlp calls "authenticated")
      missing_auth:   names/groups still needed for auth_cookie_ok
      login_expiry:   earliest expiry (unix) among login cookies, 0 = session
      expired_login:  the required login cookies exist but have expired
      malformed:      count of lines that had the wrong number of fields
      issues:         list of human-readable issue strings
    """
    out = {
        "format": "unknown", "cookies": 0, "youtube": 0, "login": 0,
        "auth_cookie_ok": False, "missing_auth": [], "login_expiry": None,
        "expired_login": False, "malformed": 0, "issues": [],
    }
    body = text.strip()
    if not body:
        out["format"] = "empty"
        out["issues"].append("The file is empty.")
        return out
    if body[0] in "[{":
        out["format"] = "json"
        out["issues"].append(
            "This is a JSON export — yt-dlp needs the Netscape (cookies.txt) "
            "format. Re-export with a \"Netscape\"/\"cookies.txt\" option."
        )
        return out

    login_expiries: list[int] = []
    present: set[str] = set()   # login cookies present at all
    unexpired: set[str] = set()  # login cookies still valid
    now = time.time()
    for line in body.split("\n"):
        line = line.strip()
        if not line:
            continue
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_"):]
        elif line.startswith("#"):
            continue
        fields = line.split("\t")
        if len(fields) != 7:
            out["malformed"] += 1
            continue
        domain, _flag, _path, _secure, expires, name, _value = fields
        out["cookies"] += 1
        if not _is_youtube_domain(domain):
            continue
        out["youtube"] += 1
        if name not in LOGIN_COOKIES:
            continue
        out["login"] += 1
        present.add(name)
        try:
            exp = int(float(expires))
        except ValueError:
            exp = 0
        login_expiries.append(exp)
        # expires == 0 means a session cookie: valid for this session, not stale
        if exp == 0 or exp > now:
            unexpired.add(name)

    if out["cookies"]:
        out["format"] = "netscape"
    else:
        out["issues"].append(
            "No cookie entries could be parsed (fields must be TAB-separated)."
        )
    if out["malformed"]:
        out["issues"].append(f"{out['malformed']} malformed line(s) were skipped.")
    if out["cookies"] and not out["youtube"]:
        out["issues"].append("No cookies for youtube.com/google.com were found.")

    has_login_info = LOGIN_COOKIE in unexpired
    has_sapisid = bool(AUTH_SID_COOKIES & unexpired)
    out["auth_cookie_ok"] = has_login_info and has_sapisid
    if not has_login_info:
        out["missing_auth"].append(LOGIN_COOKIE)
    if not has_sapisid:
        out["missing_auth"].append("SAPISID / __Secure-1PAPISID / __Secure-3PAPISID")

    if login_expiries:
        persistent = [e for e in login_expiries if e > 0]
        if persistent:
            out["login_expiry"] = min(persistent)
    # "expired" = the right cookies are in the file, but no longer valid.
    required_present = (LOGIN_COOKIE in present
                        and bool(AUTH_SID_COOKIES & present))
    if required_present and not out["auth_cookie_ok"]:
        out["expired_login"] = True
        out["issues"].append(
            "The login cookies have expired — re-export them.")
    elif out["youtube"] and not out["auth_cookie_ok"]:
        out["issues"].append(
            "Not a logged-in export: yt-dlp needs " + " + ".join(out["missing_auth"])
            + ". Age/sign-in restricted videos will fail. Export while logged "
              "into YouTube (all cookies for youtube.com, Netscape format)."
        )
    return out


def analyze_file(path: str) -> dict:
    """analyze_text() for a file on disk + file-level info/issues."""
    out = {"exists": False, "readable": False, "size": 0, "mtime": None, "mode": 0}
    if not path or not os.path.isfile(path):
        out.update(analyze_text(""))
        out["issues"] = ["File does not exist."]
        return out
    out["exists"] = True
    try:
        st = os.stat(path)
        out["size"] = st.st_size
        out["mtime"] = st.st_mtime
        out["mode"] = stat.S_IMODE(st.st_mode)
        with open(path, "rb") as f:
            raw = f.read(_MAX_READ)
        out["readable"] = True
    except OSError as e:
        out.update(analyze_text(""))
        out["issues"] = [f"File can't be read: {e}"]
        return out

    text = _decode(raw)
    out.update(analyze_text(_retab(text.replace("\r\n", "\n").replace("\r", "\n"))))
    # extra file-level hints (informational; normalisation fixes them on use)
    if raw[:3] == b"\xef\xbb\xbf":
        out["issues"].append("Has a UTF-8 BOM (auto-fixed when used).")
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        out["issues"].append("Is UTF-16 encoded (auto-fixed when used).")
    if b"\r\n" in raw:
        out["issues"].append("Has Windows (CRLF) line endings (auto-fixed when used).")
    # A cookie jar is a live credential: warn, but never refuse to use it —
    # locking the admin out of their own bot over a permission bit is worse.
    if out["mode"] & 0o077:
        out["issues"].append(
            f"Readable by other users (mode {out['mode']:04o}) — "
            f"run: chmod 600 {path}")
    first = text.lstrip("\n").split("\n", 1)[0].strip()
    if out["format"] == "netscape" and not _HEADER_RE.match(first):
        out["issues"].append("Missing the Netscape header line (auto-fixed when used).")
    return out


# -- cached analysis ---------------------------------------
# analyze_file() is called from hot paths (pick_master -> _eligible, the admin
# panel, short_status, every extract_info). Re-reading and re-parsing every jar
# each time is pure waste, so results are cached on (path, mtime, size) and
# invalidate on file changes and periodically, since cookie expiry advances
# even while the file's mtime and size remain unchanged.
_an_lock = threading.Lock()
_an_cache: dict[str, tuple[tuple, dict, float]] = {}


def analyze_file_cached(path: str) -> dict:
    try:
        st = os.stat(path)
        key = (st.st_mtime_ns, st.st_size, stat.S_IMODE(st.st_mode))
    except OSError:
        return analyze_file(path)
    with _an_lock:
        hit = _an_cache.get(path)
        if hit and hit[0] == key and time.time() < hit[2]:
            return hit[1]
    rep = analyze_file(path)
    with _an_lock:
        if len(_an_cache) > 128:
            _an_cache.clear()
        expiry = rep.get("login_expiry")
        next_check = time.time() + 60
        if expiry and expiry > time.time():
            next_check = min(next_check, expiry)
        _an_cache[path] = (key, rep, next_check)
    return rep


def _invalidate_analysis(path: str | None = None) -> None:
    with _an_lock:
        if path is None:
            _an_cache.clear()
        else:
            _an_cache.pop(path, None)


# -- resolution --------------------------------------------
def resolve() -> dict:
    """Figure out which cookie source is in effect right now.

    Priority: panel-set path (DB) -> .env COOKIES_FILE -> auto-detected file
    in the bot folder -> .env COOKIES_FROM_BROWSER -> none.

    Returns {"source": "panel"|"env"|"auto"|"browser"|None,
             "path": str|None, "browser": str|None, "label": str}
    """
    try:
        panel_path = (db.get_setting("cookies_file", "") or "").strip()
    except Exception:
        panel_path = ""
    if panel_path and os.path.isfile(panel_path):
        return {"source": "panel", "path": panel_path, "browser": None,
                "label": "set from the admin panel"}

    if config.COOKIES_FILE:
        return {"source": "env", "path": config.COOKIES_FILE, "browser": None,
                "label": "COOKIES_FILE in .env"}

    for name in AUTO_DETECT_NAMES:
        candidate = os.path.join(BASE_DIR, name)
        if os.path.isfile(candidate):
            return {"source": "auto", "path": candidate, "browser": None,
                    "label": f"auto-detected {name} in the bot folder"}

    if config.COOKIES_FROM_BROWSER:
        return {"source": "browser", "path": None,
                "browser": config.COOKIES_FROM_BROWSER,
                "label": "COOKIES_FROM_BROWSER in .env"}

    return {"source": None, "path": None, "browser": None, "label": "not configured"}


def is_configured() -> bool:
    """True when the bot has some cookie source it can actually hand to yt-dlp."""
    return bool(pool_members()) or resolve()["source"] == "browser"


def has_usable_auth() -> bool:
    """True when at least one eligible jar is a genuinely logged-in session.

    This is the honest answer to "can we do age-restricted videos right now?".
    """
    return any(analyze_file_cached(m["path"]).get("auth_cookie_ok")
               for m in _eligible(pool_members()))


# -- yt-dlp integration ------------------------------------
def _purge_tmp(max_age_sec: int = 6 * 3600) -> None:
    """Delete stale per-run cookie copies (best-effort).

    finish_run() removes each copy as its run ends; this is the safety net for
    copies orphaned by a hard crash or SIGKILL.
    """
    d = _tmp_dir()
    try:
        now = time.time()
        for name in os.listdir(d):
            p = os.path.join(d, name)
            try:
                if now - os.path.getmtime(p) > max_age_sec:
                    os.remove(p)
            except OSError:
                pass
    except OSError:
        pass


def _run_copy(master: str) -> str | None:
    """Write a normalised disposable copy of the master cookie file.

    yt-dlp saves (possibly rotated) cookies back to the file it is given on
    exit; giving every run its own copy keeps the master file pristine, makes
    a read-only master perfectly fine, and prevents concurrent runs from
    corrupting each other. The copy is created 0600 because it holds a live
    Google session.
    """
    try:
        with open(master, "rb") as f:
            raw = f.read(_MAX_READ)
        text = normalize_text(raw)
        d = _tmp_dir()
        os.makedirs(d, mode=0o700, exist_ok=True)
        try:
            os.chmod(d, 0o700)
        except OSError:
            pass
        path = os.path.join(d, f"run_{os.getpid()}_{uuid.uuid4().hex[:10]}.txt")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        with _wb_lock:
            _copy_digests[path] = hashlib.sha256(raw).hexdigest()
        _purge_tmp()
        return path
    except OSError as e:
        log.warning("Could not prepare a cookie-file copy of %s: %s", master, e)
        return None


# -- cookie pool (multiple accounts) -----------------------
# Any number of cookies.txt files — one per account. Requests round-robin
# across healthy members so no single session carries all the traffic, and one
# flagged/expired account never takes the bot down: after 3 auth failures a
# member "cools down" for 30 minutes while the others keep serving. The legacy
# single file (panel/env/auto-detected) simply acts as one more member, so
# existing setups keep working unchanged.
POOL_DIR = os.path.join(BASE_DIR, "cookie_pool")
POOL_MAX = 20
_POOL_KEY = "cookie_pool_state"
# A cooldown exists to stop hammering YouTube with an account it has clearly
# rejected — not to punish an account for a bad afternoon on the server's IP.
# The old 3-strikes/30-minutes was far too eager: YouTube's IP-reputation
# replies sometimes look like session errors, so three unlucky requests could
# sideline a perfectly good account for half an hour, and the bot then fetched
# with NO cookies and failed on everything. Higher bar, shorter penalty.
_POOL_FAILS_LIMIT = 6
_POOL_COOLDOWN_SEC = 5 * 60

_rr_lock = threading.Lock()
_state_lock = threading.RLock()
_rr_index = 0


def _pool_state() -> dict:
    with _state_lock:
        try:
            raw = db.get_setting(_POOL_KEY, "")
            st = json.loads(raw) if raw else {}
            return st if isinstance(st, dict) else {}
        except Exception:
            return {}


def _save_pool_state(st: dict) -> None:
    with _state_lock:
        try:
            db.set_setting(_POOL_KEY, json.dumps(st, ensure_ascii=False))
        except Exception:
            pass


def member_state(name: str) -> dict:
    st = _pool_state().get(name) or {}
    return {
        "fails": int(st.get("fails") or 0),
        "cooldown_until": float(st.get("cooldown_until") or 0),
        "last_ok": float(st.get("last_ok") or 0),
        "last_test": st.get("last_test") or "",
        # None = never tested, True/False = last live-test verdict.
        # Informational only: it never gates whether a jar may be used.
        "verified": st.get("verified"),
    }


def _update_member_state(name: str, **changes) -> None:
    with _state_lock:
        st = _pool_state()
        cur = st.get(name) or {}
        cur.update(changes)
        st[name] = cur
        _save_pool_state(st)


def pool_members() -> list[dict]:
    """Every cookie jar the bot can use: pool files + the legacy single file.

    Returns [{"name", "path", "legacy"}, ...]. "name" is the stable key used
    in panel callbacks and the health state ("legacy" for the single file).
    """
    members: list[dict] = []
    try:
        if os.path.isdir(POOL_DIR):
            for fname in sorted(os.listdir(POOL_DIR)):
                if fname.endswith(".txt"):
                    members.append({"name": fname,
                                    "path": os.path.join(POOL_DIR, fname),
                                    "legacy": False})
    except OSError:
        pass
    src = resolve()
    if src["path"] and not os.path.abspath(src["path"]).startswith(POOL_DIR + os.sep):
        members.append({"name": "legacy", "path": src["path"], "legacy": True})
    return members


def _eligible(members: list[dict]) -> list[dict]:
    """Members that may serve a request right now.

    A jar is skipped only for reasons that make it *unusable*: the file is
    gone, it doesn't parse as Netscape, or it is cooling down after repeated
    auth failures. A jar that merely lacks login cookies is still eligible —
    plain cookies help against "confirm you're not a bot" throttling even when
    they can't unlock age-restricted videos — and a jar that has never been
    live-tested is eligible too, so upgrading this file never silently stops
    the bot from sending cookies at all.
    """
    now = time.time()
    ok: list[dict] = []
    for m in members:
        rep = analyze_file_cached(m["path"])
        if not rep.get("exists") or rep.get("format") != "netscape":
            continue
        if member_state(m["name"])["cooldown_until"] > now:
            continue
        ok.append(m)
    return ok


def healthy_member_count() -> int:
    return len(_eligible(pool_members()))


def authed_member_count() -> int:
    """Eligible jars that are genuinely logged in (can do age-restricted)."""
    return sum(1 for m in _eligible(pool_members())
               if analyze_file_cached(m["path"]).get("auth_cookie_ok"))


def _usable(members: list[dict]) -> list[dict]:
    """Members whose FILE is fine, ignoring cooldowns.

    A cooling-down account is throttled, not broken. Sending its cookies still
    beats sending none, which is why this exists as a last resort for
    pick_master().
    """
    out: list[dict] = []
    for m in members:
        rep = analyze_file_cached(m["path"])
        if rep.get("exists") and rep.get("format") == "netscape":
            out.append(m)
    return out


def pick_master() -> tuple[str, str] | None:
    """Round-robin over usable members, preferring authenticated sessions.

    Authenticated jars are tried first because they are the only ones that can
    unlock age/sign-in restricted videos; anonymous jars still rotate in as a
    fallback so a partly-broken setup keeps working.

    CRITICAL: when every member is cooling down we fall back to using them
    anyway. Returning None here means yt-dlp is handed NO cookies at all, and
    an anonymous request fails far more often than a rate-limited one — that
    turned a temporary hiccup into "the fetch step is broken for 30 minutes".
    A throttled account is still an account.
    """
    all_members = pool_members()
    members = _eligible(all_members) or _usable(all_members)
    if not members:
        return None
    authed = [m for m in members
              if analyze_file_cached(m["path"]).get("auth_cookie_ok")]
    pool = authed or members
    global _rr_index
    with _rr_lock:
        m = pool[_rr_index % len(pool)]
        _rr_index += 1
    return m["path"], m["name"]


def mark_success(opts: dict | None) -> None:
    """Reset the failure counter of the member a successful run used."""
    try:
        copy = (opts or {}).get("cookiefile") or ""
        with _wb_lock:
            name = _active_names.get(copy)
        if name:
            _update_member_state(name, fails=0, cooldown_until=0,
                                 last_ok=time.time())
    except Exception:
        pass


def mark_failure(opts: dict | None) -> None:
    """Count an auth-style failure; 3 strikes -> 30 min cooldown."""
    try:
        copy = (opts or {}).get("cookiefile") or ""
        with _wb_lock:
            name = _active_names.get(copy)
        if not name:
            return
        with _state_lock:
            fails = member_state(name)["fails"] + 1
            if fails >= _POOL_FAILS_LIMIT:
                _update_member_state(
                    name, fails=fails,
                    cooldown_until=time.time() + _POOL_COOLDOWN_SEC)
                log.warning("cookie member %s cooling down for %d min after %d "
                            "auth failures", name, _POOL_COOLDOWN_SEC // 60, fails)
            else:
                _update_member_state(name, fails=fails)
    except Exception:
        pass


def _fingerprint(text: str) -> str:
    """Identity of a cookie *session*, ignoring volatile values.

    Two exports of the same account minutes apart differ in nearly every
    value, so hashing the whole file would never detect the duplicate. The
    session identity lives in the SAPISID-family cookie values, so those are
    what we hash.
    """
    ids: list[str] = []
    for line in text.split("\n"):
        line = line.strip()
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_"):]
        elif line.startswith("#") or not line:
            continue
        fields = line.split("\t")
        if len(fields) != 7:
            continue
        domain, _f, _p, _s, _e, name, value = fields
        if name in AUTH_SID_COOKIES and _is_youtube_domain(domain):
            ids.append(f"{name}={value}")
    if not ids:
        return ""
    return hashlib.sha256("\n".join(sorted(ids)).encode("utf-8")).hexdigest()


def pool_add(data: bytes) -> tuple[bool, dict, str]:
    """Validate + normalise an uploaded cookie file and add it to the pool.

    A jar without login cookies is still accepted (it helps against bot
    checks) but the report says so loudly, so the admin knows age-restricted
    videos won't work with it. Returns (ok, report, member_name).
    """
    text = normalize_text(data)
    report = analyze_text(text)
    if report["format"] != "netscape" or not report["cookies"]:
        return False, report, ""

    fingerprint = _fingerprint(text)
    members = pool_members()
    if fingerprint:
        for m in members:
            try:
                with open(m["path"], "rb") as f:
                    other = normalize_text(f.read(_MAX_READ))
            except OSError:
                continue
            if _fingerprint(other) == fingerprint:
                report["issues"].append(
                    f"This is the same YouTube session as {m['name']} — "
                    "rotating two copies of one account gains nothing. "
                    "Export from a different account instead.")
                return False, report, ""

    if len(members) >= POOL_MAX:
        report["issues"].append(f"The pool is full ({POOL_MAX} members).")
        return False, report, ""

    name = ""
    try:
        os.makedirs(POOL_DIR, mode=0o700, exist_ok=True)
        try:
            os.chmod(POOL_DIR, 0o700)
        except OSError:
            pass
        path = ""
        for i in range(1, POOL_MAX + 1):
            candidate = f"pool_{i:02d}.txt"
            candidate_path = os.path.join(POOL_DIR, candidate)
            if not os.path.exists(candidate_path):
                name, path = candidate, candidate_path
                break
        if not path:
            report["issues"].append("No free pool slot was found.")
            return False, report, ""
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        _invalidate_analysis(path)
        _update_member_state(name, fails=0, cooldown_until=0, last_test="",
                             verified=None)
        return True, report, name
    except OSError as e:
        report["issues"].append(f"Could not write the file: {e}")
        return False, report, ""


def pool_delete(name: str) -> tuple[bool, str]:
    """Remove a member. Pool files are deleted; "legacy" delegates to
    delete_current() (panel override / managed single file)."""
    if name == "legacy":
        return delete_current()
    path = os.path.join(POOL_DIR, os.path.basename(name))
    if not os.path.isfile(path):
        return False, "That cookie file no longer exists."
    try:
        os.remove(path)
    except OSError as e:
        return False, f"Could not delete it: {e}"
    _invalidate_analysis(path)
    with _state_lock:
        st = _pool_state()
        st.pop(name, None)
        _save_pool_state(st)
    return True, f"{name} deleted."


# Bookkeeping for in-flight runs. Keyed by the disposable copy path:
#   _active_copies : copy -> master (where to write rotated cookies back)
#   _active_names  : copy -> member name (whose health to update)
#   _copy_digests  : copy -> sha256 of the master when the copy was made
# All three are cleared by finish_run(), which every call path must reach.
_active_copies: dict[str, str] = {}
_active_names: dict[str, str] = {}
_copy_digests: dict[str, str] = {}
_wb_lock = threading.Lock()


# Exactly the grammar yt-dlp's CLI accepts for --cookies-from-browser
# (yt_dlp/__init__.py). Reusing the real grammar instead of hand-splitting on
# ":" is what makes "chrome+gnomekeyring", "firefox:profile" and
# "firefox::container" all resolve the way the admin expects; the old
# partition(":") turned the keyring and container into part of the browser
# name, and yt-dlp then failed with "unsupported browser".
_BROWSER_SPEC_RE = re.compile(r"""(?x)
    (?P<name>[^+:]+)
    (?:\s*\+\s*(?P<keyring>[^:]+))?
    (?:\s*:\s*(?!:)(?P<profile>.+?))?
    (?:\s*::\s*(?P<container>.+))?
""")


def _browser_spec(raw: str) -> tuple[str, str | None, str | None, str | None]:
    """Parse yt-dlp's BROWSER[+KEYRING][:PROFILE][::CONTAINER] syntax.

    Returns the 4-tuple yt-dlp's ``cookiesfrombrowser`` option expects:
    (browser, profile, keyring, container). Note the order — it is NOT the
    order they appear in the spec string.
    """
    spec = (raw or "").strip()
    m = _BROWSER_SPEC_RE.fullmatch(spec)
    if not m:
        # Not parseable: hand the bare name over and let yt-dlp report it.
        return spec.lower(), None, None, None
    name, keyring, profile, container = m.group(
        "name", "keyring", "profile", "container")
    return (
        (name or "").strip().lower(),
        (profile.strip() or None) if profile else None,
        (keyring.strip().upper() or None) if keyring else None,
        (container.strip() or None) if container else None,
    )


def cookie_opts(member: str | None = None) -> dict:
    """yt-dlp options for cookies (use everywhere instead of hand-rolling).

    A file source yields {"cookiefile": <normalised disposable copy>}; a
    browser source yields {"cookiesfrombrowser": (...)}; otherwise {}.
    ALWAYS pair the returned dict with exactly one finish_run() call so the
    disposable copy is removed and the member's health is recorded.

    `member` pins a specific pool account (by name): the account that listed
    a video's formats MUST also download it — an age-verified session on
    account A is useless if the download rotates to account B. When the pinned
    account is gone or cooling down we fall back to normal rotation rather
    than sending no cookies at all.
    """
    pick = None
    if member:
        m = next((x for x in pool_members() if x["name"] == member), None)
        if m and _eligible([m]):
            pick = (m["path"], m["name"])
        elif m:
            log.info("pinned cookie member %s is not usable right now; rotating",
                     member)
    if pick is None:
        pick = pick_master()
    if pick:
        master, name = pick
        copy = _run_copy(master)
        if copy:
            with _wb_lock:
                _active_copies[copy] = master
                _active_names[copy] = name
            return {"cookiefile": copy}
        # Never hand yt-dlp the shared master: it rewrites the cookie file on
        # exit, so concurrent runs would corrupt each other's session.
        log.error("Refusing cookie member %s: no private run copy could be made",
                  name)
        return {}
    src = resolve()
    if src["browser"]:
        return {"cookiesfrombrowser": _browser_spec(src["browser"])}
    return {}


def member_for(opts: dict | None) -> str | None:
    """Name of the pool member a cookie_opts() dict is using (None if none)."""
    try:
        copy = (opts or {}).get("cookiefile") or ""
        with _wb_lock:
            return _active_names.get(copy)
    except Exception:
        return None


def write_back(opts: dict | None) -> bool:
    """Merge the (possibly rotated) cookies of a finished run into the master.

    Call ONLY after a successful yt-dlp run (finish_run does this for you).
    Heavily guarded — it never raises, refuses to clobber the master with junk
    (must still parse as Netscape and keep its authenticated status), refuses
    to overwrite a master that changed since this run started, writes
    atomically (temp file + os.replace) and serialises via a lock. Disabled
    entirely with COOKIE_WRITEBACK=false. Returns True when the master was
    updated.
    """
    if not config.COOKIE_WRITEBACK:
        return False
    try:
        copy = (opts or {}).get("cookiefile") or ""
        with _wb_lock:
            master = _active_copies.get(copy)
            expected = _copy_digests.get(copy)
        if not master or copy == master or not os.path.isfile(copy):
            return False
        with open(copy, "rb") as f:
            raw = f.read(_MAX_READ)
        text = normalize_text(raw)
        rep = analyze_text(text)
        if rep["format"] != "netscape" or not rep["youtube"]:
            log.info("cookie write-back skipped: run copy failed validation (%s)",
                     rep["format"])
            return False
        # Only demand auth cookies back if the master had them: an anonymous
        # jar legitimately has none, and refusing would disable write-back.
        master_rep = analyze_file_cached(master)
        if master_rep.get("auth_cookie_ok") and not rep["auth_cookie_ok"]:
            log.info("cookie write-back skipped: the run lost its login cookies")
            return False
        with _wb_lock:
            if not os.path.isfile(master):
                return False
            with open(master, "rb") as f:
                current = hashlib.sha256(f.read(_MAX_READ)).hexdigest()
            if not expected or current != expected:
                log.info("cookie write-back skipped: %s changed while the run "
                         "was in flight", os.path.basename(master))
                return False
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(master) or ".",
                                       prefix=".cookies_wb_")
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                    f.write(text)
                os.chmod(tmp, 0o600)
                os.replace(tmp, master)
            except OSError:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
                raise
        _invalidate_analysis(master)
        log.debug("cookie write-back: master refreshed from %s", copy)
        return True
    except Exception as e:
        log.info("cookie write-back failed (harmless): %s", e)
        return False


def finish_run(opts: dict | None, *, success: bool,
               auth_failure: bool = False) -> None:
    """Close out a yt-dlp run: record health, write back, drop the copy.

    Exactly one finish_run() per cookie_opts(). It is safe to call twice and
    safe to call with {} — and it must be reached on the error paths too,
    which is why every caller wraps its run in try/except or try/finally.
    Without it, disposable cookie copies pile up in the download folder and
    the in-flight bookkeeping grows forever.
    """
    copy = (opts or {}).get("cookiefile") or ""
    try:
        if success:
            mark_success(opts)   # reads _active_names, so before the cleanup
            write_back(opts)     # reads _active_copies/_copy_digests
        elif auth_failure:
            mark_failure(opts)
    except Exception as e:  # never let bookkeeping break a download
        log.info("finish_run bookkeeping failed (harmless): %s", e)
    finally:
        with _wb_lock:
            _active_copies.pop(copy, None)
            _active_names.pop(copy, None)
            _copy_digests.pop(copy, None)
        if copy:
            try:
                tmp_root = os.path.realpath(_tmp_dir()) + os.sep
                if os.path.realpath(copy).startswith(tmp_root):
                    os.remove(copy)
            except OSError:
                pass


# -- PO Token provider (bgutil) ----------------------------
# A pip-installed plugin is NOT the same as a working one: the plugin has to be
# discovered by yt-dlp, its HTTP token service has to answer, and the two have
# to be on the same major version (the plugin refuses to run otherwise). We
# check all three, because "installed but never loaded" looked healthy before
# and made age-restricted failures impossible to diagnose.
_POT_PROVIDER_KEY = "BgUtilHTTP"   # PROVIDER_KEY = class name minus the "PTP" suffix
_POT_PACKAGE = "bgutil-ytdlp-pot-provider"
_pot_lock = threading.Lock()
_pot_cache: tuple[float, dict] | None = None
_POT_TTL = 60.0


def pot_provider_status(ping: bool = True) -> dict:
    """State of the PO-Token provider setup.

    Returns {"plugin": bool, "plugin_version": str, "service": bool|None,
             "service_version": str, "version_match": bool|None,
             "ready": bool, "url": str, "error": str}

    "ready" is the only field worth branching on: plugin discovered by yt-dlp
    AND service answering AND versions compatible.
    """
    global _pot_cache
    now = time.time()
    if ping:
        with _pot_lock:
            if _pot_cache and now - _pot_cache[0] < _POT_TTL:
                return dict(_pot_cache[1])

    out = {"plugin": False, "plugin_version": "", "service": None,
           "service_version": "", "version_match": None, "ready": False,
           "url": config.POT_PROVIDER_URL, "error": ""}
    try:
        from importlib import metadata
        try:
            out["plugin_version"] = metadata.version(_POT_PACKAGE)
        except Exception:
            out["plugin_version"] = ""
        # Ask yt-dlp whether the provider actually registered. Import paths
        # differ across yt-dlp versions, so treat a missing registry as
        # "can't introspect" and fall back to the package check.
        registered = None
        try:
            from yt_dlp.plugins import load_all_plugins
            from yt_dlp.extractor.youtube.pot._registry import _pot_providers
            if not _pot_providers.value:
                load_all_plugins()
            registered = _POT_PROVIDER_KEY in _pot_providers.value
        except Exception:
            registered = None
        if registered is None:
            out["plugin"] = bool(out["plugin_version"])
            if not out["plugin"]:
                out["error"] = "plugin not installed"
                return out
        else:
            out["plugin"] = registered
            if not registered:
                out["error"] = ("package installed but yt-dlp did not load the "
                                "BgUtilHTTP provider"
                                if out["plugin_version"] else "plugin not installed")
                return out
    except Exception as e:
        out["error"] = f"plugin check failed: {e}"
        return out

    if not ping:
        return out

    try:
        import urllib.request
        req = urllib.request.Request(config.POT_PROVIDER_URL + "/ping")
        with urllib.request.urlopen(req, timeout=4) as resp:
            out["service"] = 200 <= resp.status < 300
            body = resp.read(65536)
        try:
            out["service_version"] = str((json.loads(body or b"{}") or {}).get("version") or "")
        except Exception:
            out["service_version"] = ""
        if not out["service_version"] or not out["plugin_version"]:
            # Can't compare — don't block on an unknown version.
            out["version_match"] = None
            out["ready"] = bool(out["service"])
        else:
            same_major = (out["service_version"].split(".", 1)[0]
                          == out["plugin_version"].split(".", 1)[0])
            out["version_match"] = out["service_version"] == out["plugin_version"]
            out["ready"] = bool(out["service"]) and same_major
            if not same_major:
                out["error"] = (f"plugin/service major version mismatch "
                                f"(plugin {out['plugin_version']}, "
                                f"service {out['service_version']}) — "
                                f"update both to the same version")
            elif not out["version_match"]:
                out["error"] = (f"minor version difference (plugin "
                                f"{out['plugin_version']}, service "
                                f"{out['service_version']})")
    except Exception as e:
        out["service"] = False
        out["ready"] = False
        out["error"] = f"token service unreachable at {config.POT_PROVIDER_URL}: {e}"

    with _pot_lock:
        _pot_cache = (now, dict(out))
    return out


# -- panel actions -----------------------------------------
def save_uploaded(data: bytes) -> tuple[bool, dict]:
    """Deprecated shim: uploads now join the account pool (see pool_add)."""
    ok, report, _name = pool_add(data)
    return ok, report


def set_path(path: str) -> tuple[bool, dict]:
    """Point the bot at an existing cookie file on the server (panel action)."""
    path = os.path.abspath(os.path.expanduser(path.strip()))
    report = analyze_file(path)
    if not report.get("exists"):
        return False, report
    if report["format"] != "netscape" or not report["cookies"]:
        return False, report
    db.set_setting("cookies_file", path)
    db.set_setting("cookies_last_test", "")
    _invalidate_analysis(path)
    return True, report


def delete_current() -> tuple[bool, str]:
    """Remove the active cookie FILE (panel action).

    The panel override is always cleared. The file itself is deleted only when
    it lives inside the bot folder (panel-managed or auto-detected); a file
    referenced from .env outside the project is left alone and reported.
    """
    src = resolve()
    db.set_setting("cookies_file", "")
    db.set_setting("cookies_last_test", "")
    _invalidate_analysis()
    if not src["path"]:
        return True, "Nothing to delete — no cookie file was configured."
    inside = os.path.abspath(src["path"]).startswith(BASE_DIR + os.sep)
    if inside:
        try:
            os.remove(src["path"])
            return True, "Cookie file deleted."
        except OSError as e:
            return False, f"Could not delete the file: {e}"
    return True, ("The panel override was cleared, but the file itself was NOT "
                  "deleted because it is referenced by COOKIES_FILE in .env and "
                  "lives outside the bot folder. Remove it from .env manually "
                  "if you no longer want it.")


# -- live test ---------------------------------------------
# Two different questions, two different probes:
#
#   1. Is this jar a working LOGGED-IN session?  ->  fetch a login-only feed
#      (youtube.com/feed/history). No cookies, no session, no data. This can
#      never rot: it does not depend on one particular video staying
#      age-restricted forever.
#   2. Can it actually unlock an AGE-RESTRICTED video?  ->  extract formats
#      for COOKIE_TEST_URL. Only meaningful while that video stays gated, so a
#      failure here is reported as a warning, not as "your cookies are broken".
AUTH_PROBE_URL = "https://www.youtube.com/feed/history"
TEST_VIDEO = config.COOKIE_TEST_URL


class _CaptureLogger:
    """Collect yt-dlp warnings so we can see the cookie-rotation notice.

    yt-dlp reports "The provided YouTube account cookies are no longer valid"
    as a WARNING while the extraction itself may still succeed — with
    no_warnings=True it was invisible and the panel kept calling dead sessions
    healthy.
    """

    def __init__(self) -> None:
        self.messages: list[str] = []

    def debug(self, msg: str) -> None:
        pass

    def info(self, msg: str) -> None:
        pass

    def warning(self, msg: str) -> None:
        self.messages.append(str(msg))

    def error(self, msg: str) -> None:
        self.messages.append(str(msg))

    @property
    def text(self) -> str:
        return " ".join(self.messages).lower()


def _rotated(cap: "_CaptureLogger") -> bool:
    return "cookies are no longer valid" in cap.text


def _probe_auth(auth_opts: dict) -> tuple[bool, str]:
    """Prove the jar is a logged-in session by reading a login-only feed."""
    import yt_dlp
    import downloader as dl

    cap = _CaptureLogger()
    opts = {
        "quiet": True,
        "no_warnings": False,
        "logger": cap,
        "skip_download": True,
        "extract_flat": "in_playlist",
        "playlistend": 1,
        "ignore_no_formats_error": True,
        **dl.net_opts(download=False),
        **auth_opts,
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.extract_info(AUTH_PROBE_URL, download=False)
    except Exception as e:
        low = str(e).lower()
        if _rotated(cap):
            return False, ("YouTube has rotated/invalidated this session — "
                           "re-export the cookies.")
        if "sign in" in low or "login" in low or "not signed in" in low:
            return False, ("Not signed in: YouTube rejected the session for a "
                           "login-only page.")
        if "netscape" in low or ("cookie" in low and "format" in low):
            return False, "yt-dlp rejected the cookie file format: " + str(e)[:180]
        return False, str(e)[:220]
    if _rotated(cap):
        return False, ("YouTube has rotated/invalidated this session — "
                       "re-export the cookies.")
    return True, "Signed in: a login-only page loaded successfully."


def _probe_age_gate(auth_opts: dict) -> tuple[bool, str]:
    """Try to list formats for the configured age-restricted test video."""
    import yt_dlp
    import downloader as dl

    if not TEST_VIDEO:
        return False, "no age-restricted test URL configured"
    errors: list[str] = []
    for attempt, profile in enumerate(dl.profiles_for_test()):
        if attempt:
            time.sleep(min(2 * attempt, 4))
        cap = _CaptureLogger()
        opts = {
            "quiet": True,
            "no_warnings": False,
            "logger": cap,
            "skip_download": True,
            "noplaylist": True,
            "ignore_no_formats_error": True,
            **dl.net_opts(download=False),
            **auth_opts,
        }
        eargs = dl.extractor_args_for(profile, authenticated=True)
        if eargs:
            opts["extractor_args"] = eargs
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(TEST_VIDEO, download=False)
        except Exception as e:
            errors.append(f"{profile}: {str(e)[:140]}")
            continue
        if _rotated(cap):
            return False, "the session was rotated/invalidated during the test"
        fmts = [f for f in (info.get("formats") or [])
                if f.get("vcodec") not in (None, "none") and f.get("height")]
        if not fmts:
            errors.append(f"{profile}: no video formats")
            continue
        if int(info.get("age_limit") or 0) < 18:
            return False, ("Test video is not confirmed age-restricted; set "
                           "COOKIE_TEST_URL to a known 18+ video before "
                           "claiming age-gate access works.")
        return True, (f"unlocked \"{(info.get('title') or '?')[:45]}\" via "
                      f"{profile} ({len(fmts)} formats)")
    return False, ("; ".join(errors[-2:]) or "no formats returned")


def _test_one_jar(auth_opts: dict) -> tuple[bool, str]:
    """Full verdict for one jar: format check, sign-in probe, age-gate probe."""
    if not auth_opts:
        return False, "No usable cookie source (the jar may be cooling down)."

    cookiefile = auth_opts.get("cookiefile")
    if cookiefile:
        rep = analyze_file(cookiefile)
        if rep["format"] != "netscape":
            return False, (f"Not a Netscape cookie file (detected: "
                           f"{rep['format']}).")
        if not rep["auth_cookie_ok"]:
            detail = "; ".join(rep["issues"][:2]) or "no login cookies"
            # Still worth reporting whether plain requests work at all.
            ok, why = _probe_auth(auth_opts)
            return False, (f"Anonymous jar (no usable login cookies): {detail}. "
                           f"Age-restricted videos will fail." if not ok
                           else f"Anonymous jar: {detail}.")

    signed_in, detail = _probe_auth(auth_opts)
    if not signed_in:
        return False, detail
    if not TEST_VIDEO:
        return True, detail
    gate_ok, gate_detail = _probe_age_gate(auth_opts)
    if gate_ok:
        return True, f"Signed in and age-gate OK — {gate_detail}."
    # Signed in but the gated video failed: usually IP reputation or an
    # account that isn't age-verified. Report it, but the jar is still usable.
    return True, (f"Signed in, but the age-restricted test failed "
                  f"({gate_detail}). Normal videos will work; age-gated ones "
                  f"may not — try an age-verified account or a proxy.")


def _record_test(payload: dict) -> None:
    try:
        db.set_setting("cookies_last_test", json.dumps(payload))
    except Exception:
        pass


def live_test() -> dict:
    """Test the ACTIVE cookie source once (kept for compatibility)."""
    src = resolve()
    if src["path"]:
        result = live_test_member("legacy")
        payload = {"ok": result["ok"], "detail": result["detail"],
                   "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        _record_test(payload)
        return payload
    opts = cookie_opts()
    ok = False
    try:
        ok, detail = _test_one_jar(opts)
        if src["source"] == "browser":
            _update_member_state("browser", verified=ok,
                                 last_test=f"{'ok' if ok else 'fail'}: {detail[:160]}")
        payload = {"ok": ok, "detail": detail,
                   "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        _record_test(payload)
        return payload
    finally:
        finish_run(opts, success=ok, auth_failure=not ok)


def live_test_member(name: str) -> dict:
    """Test one pool member and remember the outcome on its state."""
    member = next((m for m in pool_members() if m["name"] == name), None)
    if not member:
        return {"ok": False, "detail": "member not found", "name": name}

    rep = analyze_file(member["path"])
    if not rep.get("exists"):
        detail = "The cookie file no longer exists."
        _update_member_state(name, verified=False, last_test=f"fail: {detail}")
        return {"ok": False, "detail": detail, "name": name}
    if rep["format"] != "netscape":
        detail = f"Not a Netscape cookie file (detected: {rep['format']})."
        _update_member_state(name, verified=False, last_test=f"fail: {detail}")
        return {"ok": False, "detail": detail, "name": name}

    # Test THIS jar, bypassing rotation and any active cooldown: the admin
    # asked about this specific account, and a passing test clears the cooldown.
    copy = _run_copy(member["path"])
    if not copy:
        detail = "Could not create a private copy of the cookie file."
        _update_member_state(name, verified=False, last_test=f"fail: {detail}")
        return {"ok": False, "detail": detail, "name": name}
    with _wb_lock:
        _active_copies[copy] = member["path"]
        _active_names[copy] = name
    opts = {"cookiefile": copy}
    ok = False
    try:
        ok, detail = _test_one_jar(opts)
        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        _update_member_state(
            name, verified=ok,
            last_test=f"{'ok' if ok else 'fail'}: {detail[:160]} ({stamp})")
        if ok:  # a working account should not stay sidelined
            _update_member_state(name, fails=0, cooldown_until=0,
                                 last_ok=time.time())
        return {"ok": ok, "detail": detail, "name": name}
    finally:
        # A failed *test* must not also count as a production auth failure —
        # the test already records the verdict.
        finish_run(opts, success=ok, auth_failure=False)


def live_test_all() -> list[dict]:
    """Test every pool member; store per-member outcomes + an overall summary."""
    members = pool_members()
    if not members and resolve()["source"] == "browser":
        results = [{**live_test(), "name": "browser"}]
    else:
        results = [live_test_member(m["name"]) for m in members]
    ok_n = sum(1 for r in results if r["ok"])
    summary = {
        "ok": bool(results) and ok_n == len(results),
        "detail": (f"{ok_n}/{len(results)} account(s) passed" if results
                   else "no cookie files configured"),
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    _record_test(summary)
    return results


def last_test() -> dict | None:
    try:
        raw = db.get_setting("cookies_last_test", "")
        return json.loads(raw) if raw else None
    except Exception:
        return None


# -- presentation helpers ----------------------------------
def _esc(s: str) -> str:
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _fmt_ts(ts: float | int | None) -> str:
    if not ts:
        return "?"
    try:
        return datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M")
    except (OverflowError, OSError, ValueError):
        return "?"


def _auth_word(rep: dict) -> str:
    """Short verdict on a jar's login state."""
    if rep.get("auth_cookie_ok"):
        return "login OK"
    if rep.get("expired_login"):
        return "login EXPIRED"
    return "no login cookies"


def short_status() -> str:
    """One-line summary for the settings screen."""
    members = pool_members()
    if members:
        usable = _eligible(members)
        authed = sum(1 for m in usable
                     if analyze_file_cached(m["path"]).get("auth_cookie_ok"))
        icon = "✅" if authed else ("⚠️" if usable else "❌")
        word = "account" if len(members) == 1 else "accounts"
        return (f"{icon} {len(members)} {word} · {len(usable)} usable · "
                f"{authed} signed in")
    src = resolve()
    if src["source"] is None:
        return "❌ not set"
    if src["source"] == "browser":
        verified = member_state("browser")["verified"]
        state = ("tested OK" if verified is True
                 else ("test failed" if verified is False else "not tested"))
        return f"🌐 from browser ({_esc(src['browser'])}; {state})"
    return "⚠️ file missing"


def _member_line(i: int, m: dict) -> str:
    """One compact HTML line for a pool member in the panel."""
    rep = analyze_file_cached(m["path"])
    st = member_state(m["name"])
    now = time.time()
    if not rep.get("exists"):
        health = "❌ file missing"
    elif rep["format"] != "netscape":
        health = f"❌ invalid ({rep['format']})"
    elif st["cooldown_until"] > now:
        health = f"⏸ cooling down ({int((st['cooldown_until'] - now) / 60) + 1} min left)"
    elif rep["expired_login"]:
        health = "⚠️ login EXPIRED"
    elif not rep["auth_cookie_ok"]:
        health = "⚠️ anonymous (no login cookies)"
    elif st["verified"] is False:
        health = "⚠️ last test failed"
    elif st["verified"] is None:
        health = "✅ signed in (not tested yet)"
    else:
        health = "✅ signed in (test passed)"
    fails = f" · {st['fails']} fail(s)" if st["fails"] else ""
    label = "legacy file" if m["legacy"] else m["name"]
    return (f"{i}. <b>{_esc(label)}</b> — {health} · "
            f"{rep.get('cookies', 0)} cookies{fails}")


def _pot_line() -> str:
    pot = pot_provider_status()
    if pot["ready"]:
        v = f" v{pot['plugin_version']}" if pot["plugin_version"] else ""
        return f"PO Token provider: ✅ plugin + token service running{v}"
    if pot["plugin"]:
        return (f"PO Token provider: ⚠️ {_esc(pot['error'] or 'service down')} "
                f"(<code>{_esc(pot['url'])}</code>)")
    return ("PO Token provider: ❌ not installed — <b>strongly recommended</b> "
            "(README → PO Token Provider)")


def _writeback_line() -> str:
    return ("Session write-back: "
            + ("✅ on (rotated cookies are saved back)" if config.COOKIE_WRITEBACK
               else "🔴 off (COOKIE_WRITEBACK=false)"))


def status_html() -> str:
    """Full HTML report for the admin panel's Cookies screen."""
    members = pool_members()
    if members:
        usable = _eligible(members)
        authed = sum(1 for m in usable
                     if analyze_file_cached(m["path"]).get("auth_cookie_ok"))
        lines = ["🍪 <b>Cookies — account pool</b>\n"]
        lines.append(f"Accounts: <b>{len(members)}</b> · {len(usable)} usable · "
                     f"<b>{authed}</b> signed in — requests rotate across them "
                     "(signed-in accounts first), and an account that keeps "
                     "failing cools down for 30 min automatically.\n")
        if not authed:
            lines.append("⚠️ <b>No signed-in account.</b> Age-restricted and "
                         "sign-in-only videos cannot work until you add a "
                         "cookies.txt exported while logged into YouTube.\n")
        for i, m in enumerate(members, 1):
            lines.append(_member_line(i, m))
        lines.append("\nTap an account button below for details / test / "
                     "delete, or 📤 add another cookies.txt.")
        lt = last_test()
        if lt:
            icon = "✅" if lt.get("ok") else "❌"
            lines.append(f"\nLast test: {icon} {_esc(str(lt.get('detail', ''))[:200])}")
        lines.append("\n" + _writeback_line())
        lines.append(_pot_line())
        return "\n".join(lines)

    src = resolve()
    lines = ["🍪 <b>Cookies</b>\n", f"Source: <b>{_esc(src['label'])}</b>"]

    if src["source"] is None:
        lines += [
            "Status: ❌ <b>No cookies configured.</b>\n",
            "Without cookies, age-restricted / sign-in videos fail and YouTube "
            "may throttle or block the server (\"confirm you're not a bot\").",
            "",
            "To set them up, do <b>one</b> of these:",
            "• Tap <b>📤 Upload cookies.txt</b> below and send the file here",
            f"• Drop a <code>cookies.txt</code> into <code>{_esc(BASE_DIR)}</code> (auto-detected)",
            "• Set <code>COOKIES_FILE</code> in <code>.env</code>",
            "",
            "Export with an extension like \"Get cookies.txt LOCALLY\" while "
            "logged into YouTube (Netscape format). Use a throwaway account, "
            "export from a private window and close that window afterwards "
            "without logging out — that keeps the session from being rotated.",
        ]
        return "\n".join(lines)

    if src["source"] == "browser":
        verified = member_state("browser")["verified"]
        lines += [
            f"Browser: <code>{_esc(src['browser'])}</code>",
            "Status: 🌐 cookies are read live from the browser profile.",
            ("Live test: ✅ passed" if verified is True
             else ("Live test: ❌ failed" if verified is False
                   else "Live test: — not run yet")),
            "\nNote: on a headless server this usually fails — prefer a "
            "cookies.txt file (upload one below to override).",
        ]
    else:
        lines.append(f"File: <code>{_esc(src['path'])}</code>")
        lines.append("Status: ⚠️ the file is no longer there.")

    lt = last_test()
    if lt:
        icon = "✅" if lt.get("ok") else "❌"
        lines.append(f"\nLast live test: {icon} {_esc(str(lt.get('detail', ''))[:300])}")
        lines.append(f"  <i>at {_esc(str(lt.get('at', ''))[:19].replace('T', ' '))} UTC</i>")
    else:
        lines.append("\nLast live test: — (tap 🧪 Test cookies below)")

    lines.append("\n" + _writeback_line())
    lines.append(_pot_line())
    return "\n".join(lines)


def startup_report() -> str:
    """One log line for bot startup."""
    pot = pot_provider_status()
    if pot["ready"]:
        pot_note = " | PO-token provider: OK"
    elif pot["plugin"]:
        pot_note = f" | PO-token provider: {pot['error'] or 'service down'}"
    else:
        pot_note = " | PO-token provider: NOT installed (recommended)"

    members = pool_members()
    if members:
        usable = _eligible(members)
        authed = [m for m in usable
                  if analyze_file_cached(m["path"]).get("auth_cookie_ok")]
        bad = [m["name"] for m in members
               if analyze_file_cached(m["path"]).get("format") != "netscape"]
        parts = [f"Cookies: {len(members)} jar(s), {len(usable)} usable, "
                 f"{len(authed)} signed in"]
        if bad:
            parts.append(f"unusable: {', '.join(bad[:5])}")
        if not authed:
            parts.append("WARNING - no signed-in session: age-restricted "
                         "videos will fail")
        return " | ".join(parts) + pot_note

    src = resolve()
    if src["source"] is None:
        return ("Cookies: not configured (age-restricted videos will fail)."
                + pot_note)
    if src["source"] == "browser":
        return f"Cookies: from browser ({src['browser']})." + pot_note
    return f"Cookies: WARNING - configured file is missing: {src['path']}" + pot_note
