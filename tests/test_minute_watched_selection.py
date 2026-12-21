"""The two steps of one minute-watcher cycle, driven separately:
`Twitch._select_minute_watched_streamers` (which channels get the watch
slots) and `Twitch._post_minute_watched` (watch state, posts and sleeps)."""

import importlib
from datetime import datetime
from types import SimpleNamespace

import pytest

from TwitchChannelPointsMiner.classes import HttpSession
from TwitchChannelPointsMiner.classes.Settings import Priority, Settings
from TwitchChannelPointsMiner.classes.Twitch import Twitch
from TwitchChannelPointsMiner.classes.entities.ChannelBanStatus import (
    ChannelBanStatus,
)
from TwitchChannelPointsMiner.classes.entities.Streamer import StreamerSource

from tests.test_minute_watched_cycle import _twitch
from tests.test_streams_watched import _watch_streamer

START = 1000.0


@pytest.fixture(autouse=True)
def no_analytics(monkeypatch, tmp_path):
    monkeypatch.setattr(Settings, "enable_analytics", False)
    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)


@pytest.fixture
def clock(monkeypatch):
    # Only a sleep (or the test) moves it, so every sleep length is exact.
    twitch_module = importlib.import_module("TwitchChannelPointsMiner.classes.Twitch")
    current = [START]
    monkeypatch.setattr(twitch_module.time, "time", lambda: current[0])
    return current


@pytest.fixture
def no_io(monkeypatch, clock):
    # The selection step must neither post, sleep nor check a stream online.
    def _forbidden(name):
        def _fail(*_args, **_kwargs):
            raise AssertionError(f"selection called {name}")

        return _fail

    monkeypatch.setattr(HttpSession, "post", _forbidden("HttpSession.post"))
    monkeypatch.setattr(Twitch, "_Twitch__chuncked_sleep", _forbidden("sleep"))
    monkeypatch.setattr(
        Twitch, "check_streamer_online", _forbidden("check_streamer_online")
    )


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


def _select(
    twitch,
    streamers,
    state,
    streams_watched=2,
    priority=None,
    drop_pick_stickiness_minutes=0,
):
    return twitch._select_minute_watched_streamers(
        streamers,
        priority or [Priority.ORDER],
        state,
        streams_watched=streams_watched,
        drop_progress_stall_minutes=10,
        drop_pick_stickiness_minutes=drop_pick_stickiness_minutes,
        watch_streak_max_minutes=30,
    )


def _post(twitch, selection, state):
    twitch._post_minute_watched(
        selection, state, chunk_size=3, watch_status_interval_minutes=15
    )


def _watched_names(selection):
    return [
        selection.streamers_snapshot[index].username
        for index in selection.streamers_watching
    ]


def test_selection_picks_both_streamers_without_changing_watch_state(no_io):
    twitch = _twitch()
    streamers = [_watch_streamer("first"), _watch_streamer("second")]

    selection = _select(twitch, streamers, Twitch._MinuteWatchedLoopState())

    assert isinstance(selection, Twitch._MinuteWatchedSelection)
    assert selection.streamers_snapshot == streamers
    assert selection.streamers_snapshot is not streamers
    assert selection.streamers_watching == [0, 1]
    assert _watched_names(selection) == ["first", "second"]
    assert selection.streamer_source(0) == StreamerSource.STREAMERS
    assert selection.streak_selected_indexes == set()
    # The cycle's memoized Drops check, already asked about both picks.
    assert selection.is_drop_stream(0) is False
    assert selection.is_drop_stream.cache_info().currsize == 2
    # Marking streamers as watched is the posting step's job.
    assert [streamer.is_watching for streamer in streamers] == [False, False]


def test_selection_follows_priority_order_and_skips_ineligible_streamers(no_io):
    twitch = _twitch()
    twitch.channel_bans = {
        "7": (ChannelBanStatus(True, permanent=True), START + 3600),
    }
    offline = _watch_streamer("offline")
    offline.is_online = False
    capped = _watch_streamer("capped", points=100, points_limit=50)
    banned = _watch_streamer("banned")
    banned.channel_id = "7"
    streamers = [offline, capped, banned, _watch_streamer("first")]
    streamers.append(_watch_streamer("second"))

    selection = _select(
        twitch, streamers, Twitch._MinuteWatchedLoopState(), streams_watched=1
    )
    assert _watched_names(selection) == ["first"]

    selection = _select(twitch, streamers, Twitch._MinuteWatchedLoopState())
    assert _watched_names(selection) == ["first", "second"]


def test_selection_stores_normalized_source_priority(no_io):
    twitch = _twitch()
    caller_priority = [StreamerSource.CATEGORIES, StreamerSource.CATEGORIES]
    state = Twitch._MinuteWatchedLoopState(caller_priority)

    _select(twitch, [_watch_streamer("solo")], state, streams_watched=1)

    assert state.source_priority == [
        StreamerSource.CATEGORIES,
        StreamerSource.STREAMERS,
        StreamerSource.FOLLOWERS,
        StreamerSource.BADGES,
        StreamerSource.WILDCARD_CATEGORIES,
    ]
    assert caller_priority == [StreamerSource.CATEGORIES, StreamerSource.CATEGORIES]


def test_selection_keeps_one_discovered_drops_stream(no_io):
    twitch = _twitch()
    later = _watch_streamer("later-deadline", from_category=True, drops_eligible=True)
    later.stream.game_name = lambda: "Slow Game"
    sooner = _watch_streamer("sooner-deadline", from_category=True, drops_eligible=True)
    sooner.stream.game_name = lambda: "Urgent Game"
    points = _watch_streamer("points")
    twitch.category_campaign_eligibility = {
        ("slow-game", "later-deadline"): (1, 1),
        ("urgent-game", "sooner-deadline"): (1, 1),
    }
    twitch.category_campaign_deadlines = {
        "slow-game": datetime(2099, 1, 1),
        "urgent-game": datetime(2098, 1, 1),
    }
    state = Twitch._MinuteWatchedLoopState(
        [StreamerSource.CATEGORIES, StreamerSource.STREAMERS]
    )

    selection = _select(twitch, [later, sooner, points], state)

    # Both category streams fit in the two slots, but only the soonest
    # expiring one is kept; its freed slot goes to the points stream.
    assert _watched_names(selection) == ["sooner-deadline", "points"]
    assert selection.streamer_source(1) == StreamerSource.CATEGORIES
    assert twitch.last_drop_pick_streamer == "sooner-deadline"
    assert twitch.drop_slot_covering_streamer is None
    assert selection.is_drop_stream(1) is True
    assert [streamer.is_watching for streamer in (later, sooner, points)] == [
        False,
        False,
        False,
    ]


def test_posting_watches_and_posts_only_the_selected_streams(monkeypatch, events):
    twitch = _twitch()
    streamers = [
        _watch_streamer("first"),
        _watch_streamer("skipped"),
        _watch_streamer("third"),
    ]
    streamers[1].is_watching = True
    drop_checks = []

    def is_drop_stream(index):
        drop_checks.append(index)
        return index == 2

    polled = []
    monkeypatch.setattr(
        Twitch,
        "_poll_stream_segments",
        lambda self, streamer, drop_stream: polled.append(
            (streamer.username, drop_stream)
        ),
    )
    selection = Twitch._MinuteWatchedSelection(
        streamers_snapshot=list(streamers),
        streamers_watching=[2, 0],
        streamer_source=lambda index: StreamerSource.STREAMERS,
        streak_selected_indexes=set(),
        is_drop_stream=is_drop_stream,
    )

    _post(
        twitch, selection, Twitch._MinuteWatchedLoopState(watch_event_transport="spade")
    )

    assert [streamer.is_watching for streamer in streamers] == [True, False, True]
    # Polls use the selection's own Drops check, in watch order.
    assert polled == [("third", True), ("first", False)]
    assert set(drop_checks) == {0, 2}
    assert events == [
        ("post", "https://spade.test/third"),
        ("sleep", 10.0, 3),
        ("post", "https://spade.test/first"),
        ("sleep", 10.0, 3),
    ]


def test_posting_an_empty_selection_makes_only_the_idle_sleep(events):
    twitch = _twitch()
    streamer = _watch_streamer("idle")
    streamer.is_watching = True
    selection = Twitch._MinuteWatchedSelection(
        streamers_snapshot=[streamer],
        streamers_watching=[],
        streamer_source=lambda index: StreamerSource.STREAMERS,
        streak_selected_indexes=set(),
        is_drop_stream=lambda index: False,
    )

    _post(
        twitch, selection, Twitch._MinuteWatchedLoopState(watch_event_transport="spade")
    )

    assert streamer.is_watching is False
    assert events == [("sleep", 20, 3)]


def test_cycle_runs_selection_then_posting_with_its_result(monkeypatch):
    calls = []
    selection = object()

    def _select_step(self, streamers, priority, state, **kwargs):
        calls.append(("select", self, streamers, priority, state, kwargs))
        return selection

    def _post_step(self, chosen, state, **kwargs):
        calls.append(("post", self, chosen, state, kwargs))

    monkeypatch.setattr(Twitch, "_select_minute_watched_streamers", _select_step)
    monkeypatch.setattr(Twitch, "_post_minute_watched", _post_step)
    twitch = _twitch()
    streamers = [_watch_streamer("solo")]
    priority = [Priority.ORDER]
    state = Twitch._MinuteWatchedLoopState()

    twitch._send_minute_watched_cycle(
        streamers,
        priority,
        state,
        chunk_size=3,
        streams_watched=1,
        drop_progress_stall_minutes=10,
        drop_pick_stickiness_minutes=5,
        watch_status_interval_minutes=15,
        watch_streak_max_minutes=30,
    )

    assert calls == [
        (
            "select",
            twitch,
            streamers,
            priority,
            state,
            {
                "streams_watched": 1,
                "drop_progress_stall_minutes": 10,
                "drop_pick_stickiness_minutes": 5,
                "watch_streak_max_minutes": 30,
            },
        ),
        (
            "post",
            twitch,
            selection,
            state,
            {"chunk_size": 3, "watch_status_interval_minutes": 15},
        ),
    ]
    assert calls[1][2] is selection
