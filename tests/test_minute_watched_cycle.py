"""One minute-watcher cycle (`Twitch._send_minute_watched_cycle`), driven
directly without the timing loop of `send_minute_watched_events`."""

import logging
from threading import Lock
from types import SimpleNamespace

import pytest

from TwitchChannelPointsMiner.classes import HttpSession
from TwitchChannelPointsMiner.classes.Settings import Priority, Settings
from TwitchChannelPointsMiner.classes.Twitch import Twitch
from TwitchChannelPointsMiner.classes.entities.Streamer import StreamerSource

from tests.test_streams_watched import _watch_streamer

SPADE_MESSAGE = "spade URL not loaded yet"


@pytest.fixture
def sleeps(monkeypatch):
    calls = []
    monkeypatch.setattr(
        Twitch,
        "_Twitch__chuncked_sleep",
        lambda self, *args, **kwargs: calls.append((args, kwargs)),
    )
    return calls


@pytest.fixture
def posted(monkeypatch):
    urls = []
    monkeypatch.setattr(
        HttpSession,
        "post",
        lambda url, **kwargs: urls.append(url) or SimpleNamespace(status_code=500),
    )
    return urls


@pytest.fixture(autouse=True)
def no_analytics(monkeypatch, tmp_path):
    monkeypatch.setattr(Settings, "enable_analytics", False)
    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)


def _twitch():
    # The same minimal setup as _run_one_watch_iteration in
    # tests/test_streams_watched.py, without the loop around it.
    twitch = Twitch.__new__(Twitch)
    twitch.analytics_mutex = Lock()
    twitch.user_agent = "test-agent"
    twitch.completed_drop_campaigns = set()
    twitch.category_campaign_eligibility = {}
    twitch.category_campaign_deadlines = {}
    twitch.last_category_drop_selection = None
    twitch.last_wildcard_category_drop_selection = None
    twitch.last_drop_pick_streamer = None
    twitch.twitchdrops_app_campaigns = {}
    twitch.last_watch_status = None
    twitch.last_watch_status_logged_at = 0
    twitch.drop_inventory_progress = {}
    twitch.drop_inventory_progress_updated_at = 0
    twitch.drop_watch_health = {}
    twitch.category_drops_override_streamers = False
    twitch.configured_category_slugs = set()
    twitch.drop_slot_covering_streamer = None
    return twitch


def _cycle(twitch, streamers, state, streams_watched=2, priority=None):
    twitch._send_minute_watched_cycle(
        streamers,
        priority or [Priority.ORDER],
        state,
        chunk_size=3,
        streams_watched=streams_watched,
        drop_progress_stall_minutes=10,
        drop_pick_stickiness_minutes=0,
        watch_status_interval_minutes=15,
        watch_streak_max_minutes=30,
    )


def test_one_cycle_posts_for_selected_streamers_without_touching_running(
    sleeps, posted
):
    twitch = _twitch()
    streamers = [_watch_streamer("first"), _watch_streamer("second")]

    _cycle(twitch, streamers, Twitch._MinuteWatchedLoopState())

    assert posted == ["https://spade.test/first", "https://spade.test/second"]
    assert [streamer.is_watching for streamer in streamers] == [True, True]
    assert not hasattr(twitch, "running")
    # One per-stream sleep each; no idle sleep while something is watched.
    assert len(sleeps) == 2
    assert all(kwargs == {"chunk_size": 3} for _args, kwargs in sleeps)


def test_spade_url_warning_state_carries_across_cycles(sleeps, posted, caplog):
    caplog.set_level(logging.DEBUG)
    twitch = _twitch()
    broken = _watch_streamer("broken")
    broken.stream.spade_url = None
    state = Twitch._MinuteWatchedLoopState()

    def spade_levels():
        levels = [
            record.levelno
            for record in caplog.records
            if SPADE_MESSAGE in record.getMessage()
        ]
        caplog.clear()
        return levels

    _cycle(twitch, [broken], state, streams_watched=1)
    assert spade_levels() == [logging.WARNING]
    assert state.spade_url_warned == {"broken"}

    _cycle(twitch, [broken], state, streams_watched=1)
    assert spade_levels() == [logging.DEBUG]
    assert state.spade_url_warned == {"broken"}
    assert posted == []

    broken.stream.spade_url = "https://spade.test/broken"
    _cycle(twitch, [broken], state, streams_watched=1)
    assert spade_levels() == []
    assert state.spade_url_warned == set()
    assert posted == ["https://spade.test/broken"]


def test_cycle_stores_normalized_source_priority(sleeps, posted):
    twitch = _twitch()
    caller_priority = [StreamerSource.CATEGORIES]
    state = Twitch._MinuteWatchedLoopState(caller_priority)
    expected = [
        StreamerSource.CATEGORIES,
        StreamerSource.STREAMERS,
        StreamerSource.FOLLOWERS,
        StreamerSource.BADGES,
        StreamerSource.WILDCARD_CATEGORIES,
    ]

    _cycle(twitch, [_watch_streamer("solo")], state, streams_watched=1)

    assert state.source_priority == expected
    assert state.source_priority is not caller_priority
    assert caller_priority == [StreamerSource.CATEGORIES]

    _cycle(twitch, [_watch_streamer("solo")], state, streams_watched=1)

    assert state.source_priority == expected
    assert caller_priority == [StreamerSource.CATEGORIES]


def _raise(*_args, **_kwargs):
    raise RuntimeError("cycle failed")


def test_cycle_exception_propagates_and_the_loop_logs_and_sleeps(
    monkeypatch, sleeps, posted, caplog
):
    monkeypatch.setattr(Twitch, "_reconcile_due_watch_streaks", _raise)
    twitch = _twitch()
    streamers = [_watch_streamer("solo")]

    with pytest.raises(RuntimeError, match="cycle failed"):
        _cycle(twitch, streamers, Twitch._MinuteWatchedLoopState())
    assert sleeps == []

    def stop_on_sleep(self, *args, **kwargs):
        sleeps.append((args, kwargs))
        self.running = False

    monkeypatch.setattr(Twitch, "_Twitch__chuncked_sleep", stop_on_sleep)
    twitch.running = True
    twitch.send_minute_watched_events(streamers, [Priority.ORDER], chunk_size=3)

    assert "Exception raised in send minute watched" in caplog.text
    assert posted == []
    # Only the loop's floor sleep ran: the remainder of the 20 s cycle.
    assert len(sleeps) == 1
    (delay,), kwargs = sleeps[0]
    assert 0 < delay <= 20
    assert kwargs == {"chunk_size": 3}
    assert twitch.running is False


def test_cycle_with_nothing_watched_makes_the_idle_sleep(sleeps, posted):
    twitch = _twitch()

    _cycle(twitch, [], Twitch._MinuteWatchedLoopState())

    assert posted == []
    assert sleeps == [((20,), {"chunk_size": 3})]
