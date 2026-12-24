"""An error in a background badge Drop check (#634).

The Drop badge catalog thread checks for badge Drops after its startup sync
and again on every pass of its loop. An error in one check must not end the
thread: the next pass still refreshes the catalog and checks again.
"""

import logging
import threading

from tests.test_source_switch_reload import _badge, _badge_miner, _names
from TwitchChannelPointsMiner.TwitchChannelPointsMiner import TwitchChannelPointsMiner

_MANGLED = "_TwitchChannelPointsMiner__"
_FOUND = ["allchannel", "blacklisted", "allowedchannel"]


class _StopAfter:
    """The catalog thread's stop event: lets `passes` loop passes run, and
    records the tracked channels as each wait begins."""

    def __init__(self, miner, passes):
        self.miner = miner
        self.passes = passes
        self.tracked = []

    def wait(self, _timeout):
        self.tracked.append(_names(self.miner))
        return len(self.tracked) > self.passes


def _loop_miner(passes):
    miner = _badge_miner(True)
    miner.twitch.running = True
    miner.drop_badge_catalog.path = "drop_badge_catalog.json"
    miner.drop_badge_catalog_stop_event = _StopAfter(miner, passes)
    return miner


def _run_catalog_thread(miner, monkeypatch, refresh_seconds=3600):
    """Run the catalog loop on its own thread, as run() does. Returns the
    `initial` flag of each catalog sync and the error that ended the thread,
    if one did."""
    syncs = []
    monkeypatch.setattr(
        TwitchChannelPointsMiner,
        _MANGLED + "sync_drop_badge_catalog",
        lambda self, initial=False: syncs.append(initial),
    )
    ended_by = []

    def target():
        try:
            getattr(miner, _MANGLED + "drop_badge_catalog_loop")(refresh_seconds)
        except Exception as error:
            ended_by.append(error)

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(timeout=10)
    assert not thread.is_alive()
    return syncs, ended_by


def _warnings(caplog):
    return [
        record
        for record in caplog.records
        if record.message.startswith("Unable to check for badge Drop campaigns")
    ]


def _fail_removal_once(miner):
    remove = miner.ws_pool.remove_streamer_topics
    failed = []

    def remove_once_broken(streamer):
        if not failed:
            failed.append(streamer.username)
            raise RuntimeError("socket closed")
        remove(streamer)

    miner.ws_pool.remove_streamer_topics = remove_once_broken
    return failed


def test_a_failed_startup_check_keeps_the_catalog_thread_running(monkeypatch, caplog):
    miner = _loop_miner(passes=1)
    miner.streamers[:] = [_badge("stale")]
    miner.original_streamers[:] = [1]
    failed = _fail_removal_once(miner)

    with caplog.at_level(logging.WARNING):
        _syncs, ended_by = _run_catalog_thread(miner, monkeypatch)

    assert failed == ["stale"]
    assert ended_by == []
    # The failed check retired the stale channel and added none; the next
    # pass's check added what it found.
    assert miner.drop_badge_catalog_stop_event.tracked == [[], _FOUND]
    (warning,) = _warnings(caplog)
    assert "RuntimeError: socket closed" in warning.message
    assert warning.exc_info


def test_a_failed_check_in_a_later_pass_keeps_the_catalog_refreshing(
    monkeypatch, caplog
):
    miner = _loop_miner(passes=3)
    checks = []

    def check(self):
        checks.append(len(checks))
        if len(checks) == 2:
            raise RuntimeError("daily report broke")

    monkeypatch.setattr(
        TwitchChannelPointsMiner, _MANGLED + "auto_mine_badge_campaigns", check
    )

    with caplog.at_level(logging.WARNING):
        # So short an interval that every pass refreshes the catalog.
        syncs, ended_by = _run_catalog_thread(miner, monkeypatch, 1e-9)

    assert ended_by == []
    # The startup check and one per pass, with a refresh before each.
    assert len(checks) == 4
    assert syncs == [True, False, False, False]
    assert len(_warnings(caplog)) == 1


def test_a_failed_check_leaves_the_check_lock_free(monkeypatch, caplog):
    # A check a reload asks for after one that raised still runs.
    miner = _badge_miner(True)
    miner.streamers[:] = [_badge("stale")]
    miner.original_streamers[:] = [1]
    _fail_removal_once(miner)

    for _ in range(2):
        with caplog.at_level(logging.WARNING):
            miner.refresh_badge_drops({"auto_mine_badge_drops": True}, check=True)
            miner.badge_check_thread.join(timeout=5)
        assert not miner.badge_check_thread.is_alive()

    assert _names(miner) == _FOUND
    assert len(_warnings(caplog)) == 1


def test_a_campaign_sync_worker_that_failed_to_start_starts_next_check(monkeypatch):
    # The failed check tracked its channels, so the next one adds none: it
    # must start the worker all the same, or their Drops are never synced.
    miner = _loop_miner(passes=1)
    miner.sync_campaigns_thread = None
    synced = []
    miner.twitch.sync_campaigns = synced.append
    start = threading.Thread.start
    failed = []

    def start_once_broken(self):
        if self.name == "Sync campaigns/inventory" and not failed:
            failed.append(self.name)
            raise RuntimeError("can't start new thread")
        start(self)

    monkeypatch.setattr(threading.Thread, "start", start_once_broken)

    _syncs, ended_by = _run_catalog_thread(miner, monkeypatch)

    assert ended_by == []
    assert failed
    assert miner.drop_badge_catalog_stop_event.tracked == [_FOUND, _FOUND]
    assert miner.sync_campaigns_thread is not None
    miner.sync_campaigns_thread.join(timeout=5)
    assert synced == [miner.streamers]


def test_no_campaign_sync_worker_starts_without_a_badge_channel():
    miner = _badge_miner(True)
    miner.sync_campaigns_thread = None
    miner.badge_drop_blacklist = set(_FOUND)

    getattr(miner, _MANGLED + "run_badge_check")()

    assert miner.streamers == []
    assert miner.sync_campaigns_thread is None
