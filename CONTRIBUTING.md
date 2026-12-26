# Contributing

This is a Telegram-only YouTube downloader. Keep changes scoped to a real
failure or a clearly described feature; do not copy extractor workarounds from
other bots without confirming they apply to the installed yt-dlp version.

## Local setup

Use Python 3.11+, FFmpeg/FFprobe and Deno 2.3+ (or Node 22+). On Linux:

```bash
python3 -m venv venv
. venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
chmod 600 .env
```

Only a live bot needs a token. The tests use local files and fakes. To run them:

```bash
python -m pip check
python -m compileall -q *.py handlers tests
for test in tests/test_*.py; do python "$test" || exit 1; done
```

These tests are executable scripts, not pytest-collected tests. The CI workflow
runs the same commands. For a change to YouTube extraction, test both an
ordinary video and any relevant restricted case when you have authorized
cookies. Keep the two results separate: a successful login is not proof of
age verification. For handlers, cover stale callbacks, quota boundaries and
failure cleanup. Update the README when configuration or operational behavior
changes.

## Safety

Never commit tokens, cookies, browser exports, SQLite databases, downloads or
real user data. Use synthetic cookie jars and fake Telegram responses in tests.
If a test requires a live account, document its prerequisites and keep it out
of CI. Do not paste cookie diagnostics into an issue; they may expose session
identifiers. Keep changes compatible with the project license in `LICENSE`.
