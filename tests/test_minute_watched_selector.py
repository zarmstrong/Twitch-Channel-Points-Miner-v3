"""`MinuteWatchedSelector`, the minute watcher's selection step, driven
without a `Twitch` instance: the Drops pick state and every hook are fakes.
They record, in order, the Drops pick state writes and the calls to the
hooks that have side effects in production (plus
`previous_pick_still_farming`)."""

import importlib
import logging
from datetime import datetime, timedelta, timezone

import pytest

from TwitchChannelPointsMiner.classes.MinuteWatchedSelector import (
    MinuteWatchedSelection,
    MinuteWatchedSelectionHooks,
    MinuteWatchedSelector,
)
from TwitchChannelPointsMiner.classes.Settings import Priority
from TwitchChannelPointsMiner.classes.Twitch import Twitch
from TwitchChannelPointsMiner.classes.entities.Streamer import StreamerSource

from tests.test_minute_watched_cycle import _twitch
from tests.test_streams_watched import _watch_streamer

NOW = 1000.0

TWITCH_LOGGER = "TwitchChannelPointsMiner.classes.Twitch"


class RecordingDropState:
    """The Drops pick state selection reads and writes. Writes are
    appended to the shared event list in the order they happen."""

    def __init__(self, events, **attrs):
        object.__setattr__(self, "_events", events)
        values = {
            "category_campaign_deadlines": {},
            "last_drop_pick_streamer": None,
            "category_drops_override_streamers": False,
            "configured_category_slugs": set(),
            "drop_cover_revoked": set(),
            "drop_inventory_progress": {},
            "drop_slot_covering_streamer": None,
        }
        values.update(attrs)
        for name, value in values.items():
            object.__setattr__(self, name, value)

    def __setattr__(self, name, value):
        self._events.append(("set", name, value))
        object.__setattr__(self, name, value)


def _hooks(
    events,
    drop_state,
    *,
    drops=(),
    banned=(),
    capped=(),
    still_farming=(),
):
    """Fake hooks. ``drops`` are the usernames ``drops_condition`` accepts;
    the calls that have side effects in production are recorded."""

    def drops_condition(streamer):
        events.append(("drops_condition", streamer.username))
        return streamer.username in drops

    def previous_pick_still_farming(streamer):
        events.append(("previous_pick_still_farming", streamer.username))
        return streamer.username in still_farming

    def log_category_drop_pick(
        streamers_snapshot, selected_index, indexes, expiration, **kwargs
    ):
        events.append(
            (
                "log_category_drop_pick",
                kwargs.get("label", "category"),
                (
                    streamers_snapshot[selected_index].username
                    if selected_index is not None
                    else None
                ),
                [streamers_snapshot[index].username for index in indexes],
            )
        )

    def report_drop_conflict(drop_conflict_key, drop_conflict_parts):
        events.append(("report_drop_conflict", drop_conflict_key, drop_conflict_parts))

    return MinuteWatchedSelectionHooks(
        drop_state=drop_state,
        slugify=lambda name: name.lower().replace(" ", "-"),
        channel_ban_active=lambda streamer, now: streamer.username in banned,
        drops_condition=drops_condition,
        previous_pick_still_farming=previous_pick_still_farming,
        has_reached_points_limit=lambda streamer: streamer.username in capped,
        is_streak_only=lambda streamer: False,
        streak_worth_watching=lambda streamer: False,
        has_pending_watch_streak=lambda streamer: False,
        in_progress_drop_needs=lambda game_slug, username: None,
        log_category_drop_pick=log_category_drop_pick,
        report_drop_conflict=report_drop_conflict,
    )


def _select(
    hooks,
    streamers,
    state=None,
    *,
    priority=None,
    streams_watched=2,
    drop_progress_cooldowns=frozenset(),
):
    return MinuteWatchedSelector(hooks).select(
        list(streamers),
        priority or [Priority.ORDER],
        state if state is not None else Twitch._MinuteWatchedLoopState(),
        now=NOW,
        drop_progress_cooldowns=drop_progress_cooldowns,
        streams_watched=streams_watched,
        drop_progress_stall_minutes=10,
        drop_pick_stickiness_minutes=0,
    )


def _watched_names(selection):
    return [
        selection.streamers_snapshot[index].username
        for index in selection.streamers_watching
    ]


def test_twitch_alias_is_the_moved_selection_class():
    assert Twitch._MinuteWatchedSelection is MinuteWatchedSelection


def test_eligibility_filter_skips_ineligible_streamers_in_priority_order():
    events = []
    hooks = _hooks(
        events,
        RecordingDropState(events),
        banned={"banned"},
        capped={"capped"},
    )
    offline = _watch_streamer("offline")
    offline.is_online = False
    streamers = [
        offline,
        _watch_streamer("banned"),
        _watch_streamer("capped"),
        _watch_streamer("cooling"),
        _watch_streamer("first"),
        _watch_streamer("second"),
        _watch_streamer("third"),
    ]
    cooldowns = {("cooling", "cooling")}

    selection = _select(hooks, streamers, drop_progress_cooldowns=cooldowns)
    assert _watched_names(selection) == ["first", "second"]

    selection = _select(
        hooks, streamers, drop_progress_cooldowns=cooldowns, streams_watched=1
    )
    assert _watched_names(selection) == ["first"]

    selection = _select(
        hooks, streamers, drop_progress_cooldowns=cooldowns, streams_watched=5
    )
    assert _watched_names(selection) == ["first", "second", "third"]


def test_selection_stores_normalized_source_priority_without_mutating_input():
    events = []
    hooks = _hooks(events, RecordingDropState(events))
    caller_priority = [StreamerSource.CATEGORIES, "bogus", StreamerSource.CATEGORIES]
    state = Twitch._MinuteWatchedLoopState(caller_priority)

    _select(hooks, [_watch_streamer("solo")], state)

    assert state.source_priority == [
        StreamerSource.CATEGORIES,
        StreamerSource.STREAMERS,
        StreamerSource.FOLLOWERS,
        StreamerSource.BADGES,
        StreamerSource.WILDCARD_CATEGORIES,
    ]
    assert caller_priority == [
        StreamerSource.CATEGORIES,
        "bogus",
        StreamerSource.CATEGORIES,
    ]


def _arbitration_streamers():
    later = _watch_streamer("later", from_category=True)
    later.stream.game_name = lambda: "Slow Game"
    sooner = _watch_streamer("sooner", from_category=True)
    sooner.stream.game_name = lambda: "Urgent Game"
    stale = _watch_streamer("stale", from_category=True)
    return [later, sooner, stale, _watch_streamer("points")]


def _arbitration_drop_state(events):
    return RecordingDropState(
        events,
        category_campaign_deadlines={
            "slow-game": datetime(2099, 1, 1),
            "urgent-game": datetime(2098, 1, 1),
        },
    )


def test_drops_arbitration_keeps_the_sooner_expiring_category_stream():
    events = []
    drop_state = _arbitration_drop_state(events)
    hooks = _hooks(events, drop_state, drops={"later", "sooner"})
    state = Twitch._MinuteWatchedLoopState(
        [StreamerSource.CATEGORIES, StreamerSource.STREAMERS]
    )

    selection = _select(hooks, _arbitration_streamers(), state)

    # Both eligible category streams fit in the two slots, but only the
    # soonest expiring one is kept; its freed slot goes to the points stream.
    assert isinstance(selection, MinuteWatchedSelection)
    assert _watched_names(selection) == ["sooner", "points"]
    assert selection.streamer_source(1) == StreamerSource.CATEGORIES
    assert selection.streamer_source(3) == StreamerSource.STREAMERS
    assert selection.streak_selected_indexes == set()
    assert selection.is_drop_stream(1) is True
    assert selection.is_drop_stream(3) is False
    assert drop_state.last_drop_pick_streamer == "sooner"
    assert drop_state.drop_slot_covering_streamer is None
    assert ("set", "last_drop_pick_streamer", "sooner") in events
    assert ("set", "drop_slot_covering_streamer", None) in events


def test_hooks_and_drop_state_writes_happen_in_the_original_order():
    events = []
    hooks = _hooks(events, _arbitration_drop_state(events), drops={"later", "sooner"})
    state = Twitch._MinuteWatchedLoopState(
        [StreamerSource.CATEGORIES, StreamerSource.STREAMERS]
    )

    _select(hooks, _arbitration_streamers(), state)

    assert events == [
        # The eligibility filter, in streamer order. "stale" fails the
        # Drops check, so the rescue check runs for it.
        ("drops_condition", "later"),
        ("drops_condition", "sooner"),
        ("drops_condition", "stale"),
        ("previous_pick_still_farming", "stale"),
        # The Drops pick, then the covering stream.
        ("set", "last_drop_pick_streamer", "sooner"),
        ("set", "drop_slot_covering_streamer", None),
        # No conflict this cycle: the key is reset without parts.
        ("report_drop_conflict", None, []),
        # The freed-slot backfill asks about the points stream.
        ("drops_condition", "points"),
        # Every slot settled: the channels watched for Drops (#563).
        ("set", "drops_slot_streamers", frozenset({"sooner"})),
        # The category, then the wildcard category pick logs.
        ("log_category_drop_pick", "category", "sooner", ["sooner", "later"]),
        ("log_category_drop_pick", "wildcard category", None, []),
    ]


def test_conflicting_drops_stream_is_reported_and_its_slot_backfilled():
    events = []
    drop_state = RecordingDropState(events)
    hooks = _hooks(events, drop_state, drops={"first", "second"})
    streamers = [
        _watch_streamer("first"),
        _watch_streamer("second"),
        _watch_streamer("points"),
    ]

    selection = _select(hooks, streamers)

    assert _watched_names(selection) == ["first", "points"]
    assert events == [
        # Configured streamers skip the filter's Drops check; no discovered
        # pick this cycle, and it is stored before the Drops streams are
        # asked about.
        ("set", "last_drop_pick_streamer", None),
        ("drops_condition", "first"),
        ("drops_condition", "second"),
        ("set", "drop_slot_covering_streamer", None),
        (
            "report_drop_conflict",
            (False, "first", ("second",)),
            [
                "Drops progress only counts on one channel at a time: "
                "keeping first (streamers), skipping second (streamers)"
            ],
        ),
        ("drops_condition", "points"),
        # A configured stream holds the Drops slot: it is recorded as
        # watched for Drops, though it is no discovered pick (#563).
        ("set", "drops_slot_streamers", frozenset({"first"})),
        ("log_category_drop_pick", "category", None, []),
        ("log_category_drop_pick", "wildcard category", None, []),
    ]


def test_in_progress_drop_hold_measures_the_deadline_against_now():
    # The deadline math runs on the ``now`` select receives, not the wall
    # clock. NOW is 1970-01-01 00:16:40 UTC: measured against the real
    # clock, both deadlines below are long past and the hold is dropped.
    events = []
    now_utc = datetime(1970, 1, 1, 0, 16, 40)
    assert now_utc == datetime.fromtimestamp(NOW, timezone.utc).replace(tzinfo=None)
    drop_state = RecordingDropState(
        events,
        category_campaign_deadlines={
            "slow-game": now_utc + timedelta(minutes=120),
            "urgent-game": now_utc + timedelta(minutes=30),
        },
        last_drop_pick_streamer="later",
    )
    reasons = []
    hooks = _hooks(events, drop_state, drops={"later", "sooner"})
    log_pick = hooks.log_category_drop_pick

    def log_category_drop_pick(*args, **kwargs):
        reasons.append(kwargs.get("reason"))
        log_pick(*args, **kwargs)

    hooks.log_category_drop_pick = log_category_drop_pick
    hooks.in_progress_drop_needs = lambda game_slug, username: (
        (60.0, "Example drop") if username == "later" else None
    )
    later, sooner, _stale, points = _arbitration_streamers()
    state = Twitch._MinuteWatchedLoopState(
        [StreamerSource.CATEGORIES, StreamerSource.STREAMERS]
    )

    selection = MinuteWatchedSelector(hooks).select(
        [later, sooner, points],
        [Priority.ORDER],
        state,
        now=NOW,
        drop_progress_cooldowns=frozenset(),
        streams_watched=2,
        drop_progress_stall_minutes=10,
        drop_pick_stickiness_minutes=10,
    )

    # "sooner" expires 90m earlier (past the 10m margin), but "later" can
    # still finish its 60m drop in the 120m left, so it keeps the slot.
    assert _watched_names(selection) == ["later", "points"]
    assert drop_state.last_drop_pick_streamer == "later"
    assert reasons[0] == (
        "holding in-progress drop 'Example drop' "
        "(needs 60m, campaign deadline in 120m)"
    )


# Wiring: Twitch._select_minute_watched_streamers and the conflict report.


def test_twitch_runs_pre_selection_steps_then_selector_with_bound_hooks(
    monkeypatch,
):
    twitch_module = importlib.import_module(TWITCH_LOGGER)
    monkeypatch.setattr(twitch_module.time, "time", lambda: NOW)
    calls = []
    cooldowns = {("sentinel", "sentinel")}
    result = object()

    monkeypatch.setattr(
        Twitch,
        "_reconcile_due_watch_streaks",
        lambda self, snapshot, now, max_minutes: calls.append(
            ("reconcile", now, max_minutes)
        ),
    )

    def _cooldowns(self, snapshot, now, stall_seconds, priority=None, **kwargs):
        calls.append(("cooldowns", now, stall_seconds, priority, kwargs))
        return cooldowns

    monkeypatch.setattr(Twitch, "_Twitch__drop_progress_streamer_cooldowns", _cooldowns)
    monkeypatch.setattr(
        Twitch,
        "check_streamer_online",
        lambda self, streamer: calls.append(("check_online", streamer.username)),
    )
    monkeypatch.setattr(
        Twitch,
        "_Twitch__refresh_channel_bans",
        lambda self, snapshot, now: calls.append(("bans", now)),
    )

    def _select_step(selector, streamers_snapshot, priority, state, **kwargs):
        calls.append(("select", selector.hooks, streamers_snapshot, state, kwargs))
        return result

    monkeypatch.setattr(MinuteWatchedSelector, "select", _select_step)

    twitch = _twitch()
    stale = _watch_streamer("stale")
    stale.stream.update_elapsed = lambda: 601
    streamers = [_watch_streamer("fresh"), stale]
    state = Twitch._MinuteWatchedLoopState()
    state.source_priority = [StreamerSource.FOLLOWERS, StreamerSource.CATEGORIES]

    returned = twitch._select_minute_watched_streamers(
        streamers,
        [Priority.ORDER],
        state,
        streams_watched=2,
        drop_progress_stall_minutes=10,
        drop_pick_stickiness_minutes=5,
        watch_streak_max_minutes=30,
    )

    assert returned is result
    assert [call[0] for call in calls] == [
        "reconcile",
        "check_online",
        "bans",
        "cooldowns",
        "select",
    ]
    assert calls[0] == ("reconcile", NOW, 30)
    # The stall check runs after the online and ban refreshes, so it doesn't
    # rotate to a replacement this cycle's refresh found offline or banned.
    assert calls[3] == (
        "cooldowns",
        NOW,
        600.0,
        [Priority.ORDER],
        {"source_priority": [StreamerSource.FOLLOWERS, StreamerSource.CATEGORIES]},
    )
    assert calls[1] == ("check_online", "stale")
    _, hooks, snapshot, selected_state, kwargs = calls[4]
    assert snapshot == streamers and snapshot is not streamers
    assert selected_state is state
    assert kwargs == {
        "now": NOW,
        "drop_progress_cooldowns": cooldowns,
        "streams_watched": 2,
        "drop_progress_stall_minutes": 10,
        "drop_pick_stickiness_minutes": 5,
    }
    assert hooks.drop_state is twitch
    bound = {
        "slugify": Twitch._Twitch__slugify,
        "channel_ban_active": Twitch._Twitch__channel_ban_active,
        "drops_condition": Twitch._Twitch__drops_condition,
        "previous_pick_still_farming": Twitch._Twitch__previous_pick_still_farming,
        "has_reached_points_limit": Twitch._has_reached_points_limit,
        "is_streak_only": Twitch._is_streak_only,
        "streak_worth_watching": Twitch._streak_worth_watching,
        "has_pending_watch_streak": Twitch._has_pending_watch_streak,
        "in_progress_drop_needs": Twitch._Twitch__in_progress_drop_needs,
        "log_category_drop_pick": Twitch._Twitch__log_category_drop_pick,
        "report_drop_conflict": Twitch._Twitch__report_drop_conflict,
        "quest_participates": Twitch._Twitch__quest_participates,
    }
    assert set(bound) | {"drop_state"} == set(MinuteWatchedSelectionHooks.__slots__)
    # These three are staticmethods, so the instance hands out the function.
    static = {"has_reached_points_limit", "is_streak_only", "has_pending_watch_streak"}
    for name, function in bound.items():
        hook = getattr(hooks, name)
        if name in static:
            assert hook is function, name
        else:
            assert hook.__self__ is twitch, name
            assert hook.__func__ is function, name


def test_report_drop_conflict_logs_once_per_changed_key(caplog):
    twitch = _twitch()
    key = (False, "first", ("second",))
    parts = ["keeping first", "skipping second"]

    with caplog.at_level(logging.INFO, logger=TWITCH_LOGGER):
        twitch._Twitch__report_drop_conflict(key, parts)
        twitch._Twitch__report_drop_conflict(key, parts)
        assert twitch.last_drop_conflict_key == key
        twitch._Twitch__report_drop_conflict(None, [])
        assert twitch.last_drop_conflict_key is None
        twitch._Twitch__report_drop_conflict(key, parts)

    records = [record for record in caplog.records if record.name == TWITCH_LOGGER]
    assert [record.getMessage() for record in records] == [
        "keeping first; skipping second",
        "keeping first; skipping second",
    ]
    assert all(record.emoji == ":dart:" for record in records)
    assert twitch.last_drop_conflict_key == key
