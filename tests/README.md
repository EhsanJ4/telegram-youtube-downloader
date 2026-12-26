# Tests

Self-contained regression tests. No network access and no Telegram token are
needed: everything either works on local files or stubs out the yt-dlp /
Telegram entry points. A few hardsub tests need `ffmpeg` on PATH and skip
themselves cleanly when it is missing.

```bash
# from the project root, with the venv active
python tests/test_cookies_downloader.py     # cookies + downloader behaviour
python tests/test_handlers_integration.py   # admin panel / captions / previews
python tests/test_concurrency_and_perf.py   # concurrent requests, upload perf
python tests/test_full_audit.py             # subtitles, status, emojis, DB, quota
python tests/test_progress.py              # speed, ETA, stalls and status edits

# or all of them
for t in tests/test_*.py; do python "$t" || exit 1; done
```

Each script exits non-zero on failure. Run them directly, as the CI workflow does.

Every test corresponds to a bug that was actually reproduced before being
fixed — if one starts failing, that behaviour has regressed.
