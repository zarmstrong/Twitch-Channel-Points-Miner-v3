"""One minute-watcher cycle (`Twitch._send_minute_watched_cycle`), driven
directly without the timing loop of `send_minute_watched_events`."""

import importlib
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
START = 1000.0


@pytest.fixture
def clock(monkeypatch):
    # A fake clock for the Twitch module: it only moves when a sleep (or a
    # test) moves it, so every sleep length is exact.
    twitch_module = importlib.import_module("TwitchChannelPointsMiner.classes.Twitch")
    current = [START]
    monkeypatch.setattr(twitch_module.time, "time", lambda: current[0])
    return current


@pytest.fixture
def events(monkeypatch, clock):
    # Posts and sleeps in the order they happen. A sleep advances the clock.
    calls = []

    def _sleep(self, delay, chunk_size=None):
        calls.append(("sleep", delay, chunk_size))
        clock[0] += max(delay, 0)

    def _post(url, **kwargs):
        calls.append(("post", url))
        return SimpleNamespace(status_code=500)

    monkeypatch.setattr(Twitch, "_Twitch__chuncked_sleep", _sleep)
    monkeypatch.setattr(HttpSession, "post", _post)
    return calls


def _posted(events):
    return [event[1] for event in events if event[0] == "post"]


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


def test_one_cycle_posts_for_selected_streamers_without_touching_running(events):
    twitch = _twitch()
    streamers = [_watch_streamer("first"), _watch_streamer("second")]

    _cycle(
        twitch, streamers, Twitch._MinuteWatchedLoopState(watch_event_transport="spade")
    )

    # Each watched stream gets its share of the 20 s cycle after its post,
    # and there is no idle sleep while something is watched.
    assert events == [
        ("post", "https://spade.test/first"),
        ("sleep", 10.0, 3),
        ("post", "https://spade.test/second"),
        ("sleep", 10.0, 3),
    ]
    assert [streamer.is_watching for streamer in streamers] == [True, True]
    assert not hasattr(twitch, "running")


def test_spade_url_warning_state_carries_across_cycles(events, caplog):
    caplog.set_level(logging.DEBUG)
    twitch = _twitch()
    broken = _watch_streamer("broken")
    broken.stream.spade_url = None
    healthy = _watch_streamer("healthy")
    state = Twitch._MinuteWatchedLoopState(watch_event_transport="spade")

    def spade_levels():
        levels = [
            record.levelno
            for record in caplog.records
            if SPADE_MESSAGE in record.getMessage()
        ]
        caplog.clear()
        return levels

    _cycle(twitch, [broken, healthy], state)
    assert spade_levels() == [logging.WARNING]
    assert state.spade_url_warned == {"broken"}
    # The skipped stream still waits out its share of the cycle before the
    # next stream's post.
    assert events == [
        ("sleep", 10.0, 3),
        ("post", "https://spade.test/healthy"),
        ("sleep", 10.0, 3),
    ]
    events.clear()

    _cycle(twitch, [broken, healthy], state)
    assert spade_levels() == [logging.DEBUG]
    assert state.spade_url_warned == {"broken"}
    assert _posted(events) == ["https://spade.test/healthy"]
    events.clear()

    broken.stream.spade_url = "https://spade.test/broken"
    _cycle(twitch, [broken, healthy], state)
    assert spade_levels() == []
    assert state.spade_url_warned == set()
    assert _posted(events) == [
        "https://spade.test/broken",
        "https://spade.test/healthy",
    ]


def test_cycle_stores_normalized_source_priority(events):
    twitch = _twitch()
    caller_priority = [StreamerSource.CATEGORIES]
    state = Twitch._MinuteWatchedLoopState(caller_priority, "spade")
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


def test_cycle_exception_propagates_and_the_loop_logs_and_sleeps(
    monkeypatch, clock, events, caplog
):
    def _fail_after_seven_seconds(*_args, **_kwargs):
        clock[0] += 7
        raise RuntimeError("cycle failed")

    monkeypatch.setattr(
        Twitch, "_reconcile_due_watch_streaks", _fail_after_seven_seconds
    )
    twitch = _twitch()
    streamers = [_watch_streamer("solo")]

    with pytest.raises(RuntimeError, match="cycle failed"):
        _cycle(twitch, streamers, Twitch._MinuteWatchedLoopState())
    assert events == []

    def stop_on_sleep(self, delay, chunk_size=None):
        events.append(("sleep", delay, chunk_size))
        self.running = False

    monkeypatch.setattr(Twitch, "_Twitch__chuncked_sleep", stop_on_sleep)
    twitch.running = True
    clock[0] = START
    twitch.send_minute_watched_events(streamers, [Priority.ORDER], chunk_size=3)

    assert "Exception raised in send minute watched" in caplog.text
    # Only the loop's floor sleep ran: the rest of the 20 s cycle after the
    # 7 s the failed cycle took.
    assert events == [("sleep", 13.0, 3)]
    assert twitch.running is False


def test_cycle_with_nothing_watched_makes_the_idle_sleep(events):
    twitch = _twitch()

    _cycle(twitch, [], Twitch._MinuteWatchedLoopState())

    assert events == [("sleep", 20, 3)]


def test_the_watch_loop_survives_an_unwritable_now_watching_file(
    monkeypatch, tmp_path, events, caplog
):
    # now_watching.json only feeds the dashboard: while it can't be written,
    # every pass still polls segments and sends its watch events (#603).
    # The real writer runs, against an analytics folder that isn't there.
    monkeypatch.setattr(Settings, "enable_analytics", True)
    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path / "missing"))
    monkeypatch.setattr(
        Twitch,
        "_poll_stream_segments",
        lambda self, streamer, drop_stream: events.append(("poll", streamer.username)),
    )

    # Runs once per pass, right before the loop's floor sleep.
    def _end_of_pass(self, *_args):
        events.append(("pass over",))
        self.running = events.count(("pass over",)) < 2

    monkeypatch.setattr(Twitch, "_poll_bonus_claims_without_push", _end_of_pass)
    twitch = _twitch()
    twitch.running = True
    streamers = [_watch_streamer("first"), _watch_streamer("second")]

    with caplog.at_level(logging.WARNING):
        twitch.send_minute_watched_events(
            streamers, [Priority.ORDER], watch_event_transport="spade"
        )

    one_pass = [
        ("poll", "first"),
        ("poll", "second"),
        ("post", "https://spade.test/first"),
        ("sleep", 10.0, 3),
        ("post", "https://spade.test/second"),
        ("sleep", 10.0, 3),
        ("pass over",),
        # The floor sleep: the posts' own sleeps already used up the 20 s.
        ("sleep", 0.0, 3),
    ]
    assert events == one_pass * 2
    assert [streamer.is_watching for streamer in streamers] == [True, True]
    messages = [record.getMessage() for record in caplog.records]
    assert sum("Now Watching file" in message for message in messages) == 2
    assert not any("Exception raised" in message for message in messages)
