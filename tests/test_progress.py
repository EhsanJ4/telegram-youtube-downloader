"""Offline progress regressions. Run directly: python tests/test_progress.py."""
import asyncio
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))
with tempfile.TemporaryDirectory() as root:
    os.environ.update(BOT_TOKEN='123:ABC', ADMIN_IDS='42',
                      DB_PATH=os.path.join(root, 'test.db'),
                      DOWNLOAD_DIR=os.path.join(root, 'downloads'))
    import progress
    import status
    import uploader
    import downloader
    from handlers import user_handlers as ui

    class Clock:
        now = 100.0
        def tick(self, duration):
            self.now += duration
        def monotonic(self):
            return self.now

    clock = Clock()
    original = progress.time.monotonic
    progress.time.monotonic = clock.monotonic
    try:
        rate = progress.TransferRate()
        assert rate.update(100) is None
        clock.tick(1)
        assert round(rate.update(1100)) == 1000
        clock.tick(1)
        assert round(rate.update(2100)) == 1000
        clock.tick(4)
        assert rate.update(50) is None  # new stream/retry resets old sample
        clock.tick(1)
        assert round(rate.update(550)) == 500
        track_state = {}
        tracker = uploader._ProgressTracker(10000, track_state)
        tracker.advance(1000)
        clock.tick(1)
        tracker.advance(2000)
        assert track_state['done'] == 3000
        assert round(track_state['speed']) == 2000
        tracker.reset()
        assert track_state['done'] == 0 and track_state['eta'] is None
    finally:
        progress.time.monotonic = original

    state = {}
    hook = downloader._progress_wrapper(state)
    hook({'status': 'downloading', 'downloaded_bytes': 100})
    assert state['percent'] is None and state['done'] == 100
    hook({'status': 'finished', 'downloaded_bytes': 100})
    assert state['stage'] == 'preparing' and state['percent'] is None
    downloader._postprocessor_progress(state)({'status': 'started'})
    assert state['stage'] == 'processing'
    hook({'status': 'downloading', 'downloaded_bytes': 5, 'total_bytes': 100})
    assert state['stage'] == 'downloading' and state['percent'] == 5
    hook({'status': 'downloading', 'downloaded_bytes': 100, 'total_bytes': 100})
    assert state['percent'] < 100  # do not claim completion before processing
    state['last_progress'] = time.monotonic() - 10
    assert '/s' not in ui._progress_detail(state)
    assert '99.9%' in ui._upload_detail({'total': 1000, 'done': 999,
                                         'speed': 1024, 'eta': 1,
                                         'last_progress': time.monotonic()})
    assert '/s' not in ui._upload_detail({'total': 1000, 'done': 500,
                                          'speed': 1024, 'eta': 1,
                                          'last_progress': time.monotonic() - 10})
    assert 'encoded' in ui._hardsub_detail({'percent': None, 'encoded_seconds': 12})
    assert ui._bar(500) == '█' * 12
    assert ui._bar(-5) == '░' * 12
    assert 'waiting for Telegram' in ui._upload_detail({'total': 100, 'done': 100})

    class Message:
        def __init__(self):
            self.edits = []
        async def edit_text(self, text, **kwargs):
            self.edits.append((time.monotonic(), text))

    async def test_status():
        old_interval, old_tick = status.EDIT_INTERVAL_SECONDS, status.TICK_SECONDS
        status.EDIT_INTERVAL_SECONDS, status.TICK_SECONDS = .15, .025
        try:
            msg = Message()
            bar = status.StatusBar(msg, ['Download', 'Upload'])
            await bar.step(0, 'initial')
            for i in range(30):
                await bar.update_detail(str(i))
            assert len(msg.edits) == 1  # coalesce bursts
            await asyncio.sleep(.2)
            assert msg.edits[-1][1].find('29') != -1
            await bar.finish('done')
            assert msg.edits[-1][1] == 'done'
            assert bar._task.done()
        finally:
            status.EDIT_INTERVAL_SECONDS, status.TICK_SECONDS = old_interval, old_tick

    asyncio.run(test_status())

    async def test_backoff():
        from telegram.error import RetryAfter

        class Throttled(Message):
            async def edit_text(self, text, **kwargs):
                if not self.edits:
                    self.edits.append((time.monotonic(), 'throttled'))
                    raise RetryAfter(1)
                self.edits.append((time.monotonic(), text))

        msg = Throttled()
        bar = status.StatusBar(msg, ['Download'])
        try:
            await bar.step(0, 'first')
            assert bar._next_edit > time.monotonic()
            await bar.update_detail('second')
            assert len(msg.edits) == 1
            bar._next_edit = 0
            await bar.update_detail('newest')
            assert 'newest' in msg.edits[-1][1]
            assert 'Total elapsed:' in msg.edits[-1][1]
        finally:
            await bar.finish('done')

    asyncio.run(test_backoff())
    print('Progress checks passed')
