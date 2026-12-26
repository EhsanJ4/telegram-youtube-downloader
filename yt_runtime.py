"""Runtime and dependency checks shared by every yt-dlp invocation.

Current yt-dlp YouTube support needs both a JavaScript runtime and the matching
``yt-dlp-ejs`` component.  Keeping this in one module prevents metadata,
download, subtitle and diagnostic calls from silently using different setups.
"""
from __future__ import annotations

from importlib import metadata
import os
import re
import shutil
import subprocess
from typing import Any

import config

_MIN_VERSIONS = {
    "deno": (2, 3, 0),
    "node": (22, 0, 0),
}
_EXPECTED_PACKAGES = {
    "yt_dlp": "2026.7.4",
    "ejs": "0.8.0",
    "bgutil": "1.3.1",
}


def _version_tuple(text: str) -> tuple[int, ...]:
    match = re.search(r"(?:deno\s+|v)?(\d+(?:\.\d+){1,3})", text or "")
    if not match:
        return ()
    return tuple(int(part) for part in match.group(1).split("."))


def _executable() -> str | None:
    path = config.YTDLP_JS_RUNTIME_PATH
    if path:
        if os.path.isdir(path):
            path = os.path.join(path, config.YTDLP_JS_RUNTIME)
        path = os.path.abspath(os.path.expanduser(path))
        return path if os.path.isfile(path) and os.access(path, os.X_OK) else None
    return shutil.which(config.YTDLP_JS_RUNTIME)


def status() -> dict[str, Any]:
    """Return a non-secret status report for the selected JS runtime."""
    name = config.YTDLP_JS_RUNTIME
    minimum = _MIN_VERSIONS.get(name)
    executable = _executable()
    out: dict[str, Any] = {
        "name": name,
        "path": executable,
        "found": bool(executable),
        "version": "",
        "version_tuple": (),
        "minimum": minimum,
        "ok": False,
        "detail": "",
    }
    if name not in _MIN_VERSIONS:
        out["detail"] = f"unsupported runtime {name!r}; use deno or node"
        return out
    if not executable:
        out["detail"] = f"{name} executable was not found"
        return out
    try:
        proc = subprocess.run(
            [executable, "--version"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        out["detail"] = f"could not run {name}: {exc}"
        return out
    first_line = (proc.stdout or "").splitlines()[0] if proc.stdout else ""
    version = _version_tuple(first_line)
    out.update(version=first_line.strip(), version_tuple=version)
    if proc.returncode:
        out["detail"] = f"{name} --version exited with {proc.returncode}"
    elif not version:
        out["detail"] = f"could not parse {name} version"
    elif (version + (0,) * max(0, len(minimum) - len(version))) < minimum:
        out["detail"] = (
            f"{name} {'.'.join(map(str, version))} is too old; "
            f"need >= {'.'.join(map(str, minimum))}"
        )
    else:
        out["ok"] = True
        out["detail"] = f"{name} {'.'.join(map(str, version))}"
    return out


def ytdlp_opts() -> dict[str, Any]:
    """Python-API options for the selected JS runtime and EJS policy."""
    runtime_cfg: dict[str, str] = {}
    if config.YTDLP_JS_RUNTIME_PATH:
        runtime_cfg["path"] = config.YTDLP_JS_RUNTIME_PATH
    opts: dict[str, Any] = {
        "js_runtimes": {config.YTDLP_JS_RUNTIME: runtime_cfg},
    }
    if config.YTDLP_REMOTE_COMPONENTS:
        opts["remote_components"] = set(config.YTDLP_REMOTE_COMPONENTS)
    return opts


def package_status() -> dict[str, str | bool]:
    """Versions of the packages that must move together."""
    out: dict[str, str | bool] = {}
    for dist, key in (
        ("yt-dlp", "yt_dlp"),
        ("yt-dlp-ejs", "ejs"),
        ("bgutil-ytdlp-pot-provider", "bgutil"),
    ):
        try:
            out[key] = metadata.version(dist)
        except metadata.PackageNotFoundError:
            out[key] = ""
    out["yt_dlp_ok"] = bool(out["yt_dlp"])
    out["ejs_ok"] = bool(out["ejs"])
    out["bgutil_ok"] = bool(out["bgutil"])
    out["stack_ok"] = bool(out["yt_dlp"] and out["ejs"])
    return out


def startup_report() -> str:
    rt = status()
    pkgs = package_status()
    runtime_note = rt["detail"] if rt["ok"] else f"ERROR: {rt['detail']}"
    ejs_note = pkgs["ejs"] or "missing"
    return f"yt-dlp {pkgs['yt_dlp'] or '?'} | EJS {ejs_note} | JS runtime: {runtime_note}"
