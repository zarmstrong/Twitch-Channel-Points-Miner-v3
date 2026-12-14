import json
import threading
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from TwitchChannelPointsMiner.WatchStreakCache import (
    STALE_SESSION_TTL_SECONDS,
    WatchStreakCache,
)
from TwitchChannelPointsMiner.classes.Chat import ChatPresence
from TwitchChannelPointsMiner.classes.Settings import Events
from TwitchChannelPointsMiner.classes.entities.Streamer import Streamer
from TwitchChannelPointsMiner.classes.gql.Errors import RetryError
from TwitchChannelPointsMiner.classes.Twitch import (
    WATCH_STREAK_RECONCILE_AFTER_MINUTES,
    WATCH_STREAK_RECONCILE_INTERVAL_SECONDS,
    Twitch,
)
from TwitchChannelPointsMiner.constants import WATCH_STREAK_STREAM_GAP_SECONDS
from TwitchChannelPointsMiner.history import journal as history_journal

# The real check, kept before tests replace it.
RECONCILE = Twitch.reconcile_watch_streak


def make_streamer(username):
    return Streamer(username, settings=SimpleNamespace(chat=ChatPresence.NEVER))


def make_streak_streamer(tmp_path, username="channel", broadcast_id="broadcast-1"):
    cache = WatchStreakCache.load(tmp_path / "watch-streak.json", "viewer")
    streamer = Streamer(
        username,
        settings=SimpleNamespace(
            chat=ChatPresence.NEVER,
            watch_streak=True,
        ),
    )
    streamer.channel_id = "channel-1"
    streamer.watch_streak_cache = cache
    streamer.stream.broadcast_id = broadcast_id
    streamer.stream.watch_streak_missing = True
    return streamer, cache


def twitch_with_streak_responses(live_stream, milestone):
    gql = SimpleNamespace(
        get_stream_live_status=lambda channel_id: SimpleNamespace(
            channel_id=channel_id, stream=live_stream
        ),
        get_reward_list=lambda channel_id: SimpleNamespace(
            watch_streak_milestone=milestone
        ),
    )
    twitch = Twitch.__new__(Twitch)
    twitch.gql = gql
    return twitch


def test_claimed_broadcast_is_restored_after_restart(tmp_path, monkeypatch):
    cache_path = tmp_path / "watch-streak.json"
    cache = WatchStreakCache.load(cache_path, "Viewer")
    streamer = make_streamer("Channel")
    streamer.watch_streak_cache = cache
    streamer.stream.broadcast_id = "broadcast-1"

    monkeypatch.setattr(
        "TwitchChannelPointsMiner.classes.entities.Streamer.time.time",
        lambda: 2_000_000_000.0,
    )
    monkeypatch.setattr(
        "TwitchChannelPointsMiner.WatchStreakCache.time.time",
        lambda: 2_000_000_000.0,
    )
    streamer.set_online()
    streamer.update_history("WATCH_STREAK", earned=450)

    restored = WatchStreakCache.load(cache_path, "viewer")
    restarted_streamer = make_streamer("channel")
    restarted_streamer.watch_streak_cache = restored
    restarted_streamer.stream.broadcast_id = "broadcast-1"
    restarted_streamer.set_online()

    assert restarted_streamer.stream.watch_streak_missing is False
    assert restored.get("channel", "broadcast-1").claimed is True
    assert restored.get("channel", "broadcast-1").claimed_at == 2_000_000_000


def test_new_broadcast_gets_a_new_pending_session(tmp_path):
    cache = WatchStreakCache.load(tmp_path / "watch-streak.json", "viewer")
    old_session = cache.ensure("channel", "broadcast-1", started_at=100)
    cache.mark_claimed("channel", "broadcast-1", claimed_at=110)

    new_session = cache.ensure("channel", "broadcast-2", started_at=200)

    assert old_session.ended_at == 200
    assert new_session.claimed is False


def test_short_restart_inherits_the_claimed_logical_stream(tmp_path):
    start = 2_000_000_000.0
    cache = WatchStreakCache.load(tmp_path / "watch-streak.json", "viewer")
    cache.ensure("channel", "broadcast-1", started_at=start)
    cache.mark_claimed("channel", "broadcast-1", claimed_at=start + 60)
    cache.mark_ended("channel", "broadcast-1", ended_at=start + 1000)

    cache.ensure("channel", "broadcast-2", started_at=start + 1100)

    assert cache.claimed_at_for_logical_stream("channel", "broadcast-2") == start + 60


def test_short_restart_chains_back_to_an_older_claim(tmp_path):
    start = 2_000_000_000.0
    cache = WatchStreakCache.load(tmp_path / "watch-streak.json", "viewer")
    cache.ensure("channel", "broadcast-1", started_at=start)
    cache.mark_claimed("channel", "broadcast-1", claimed_at=start + 60)
    cache.mark_ended("channel", "broadcast-1", ended_at=start + 1000)
    cache.ensure("channel", "broadcast-2", started_at=start + 1100)
    cache.mark_ended("channel", "broadcast-2", ended_at=start + 1500)

    cache.ensure("channel", "broadcast-3", started_at=start + 1600)

    assert cache.claimed_at_for_logical_stream("channel", "broadcast-3") == start + 60


def test_long_restart_does_not_inherit_the_previous_claim(tmp_path):
    start = 2_000_000_000.0
    cache = WatchStreakCache.load(tmp_path / "watch-streak.json", "viewer")
    cache.ensure("channel", "broadcast-1", started_at=start)
    cache.mark_claimed("channel", "broadcast-1", claimed_at=start + 60)
    cache.mark_ended("channel", "broadcast-1", ended_at=start + 1000)

    cache.ensure(
        "channel",
        "broadcast-2",
        started_at=start + 1000 + WATCH_STREAK_STREAM_GAP_SECONDS,
    )

    assert cache.claimed_at_for_logical_stream("channel", "broadcast-2") is None


def test_short_restart_keeps_an_unclaimed_stream_pending(tmp_path):
    start = 2_000_000_000.0
    cache = WatchStreakCache.load(tmp_path / "watch-streak.json", "viewer")
    cache.ensure("channel", "broadcast-1", started_at=start)
    cache.mark_ended("channel", "broadcast-1", ended_at=start + 1000)

    cache.ensure("channel", "broadcast-2", started_at=start + 1100)

    assert cache.claimed_at_for_logical_stream("channel", "broadcast-2") is None


def test_unobserved_restart_does_not_inherit_the_previous_claim(tmp_path):
    start = 2_000_000_000.0
    cache = WatchStreakCache.load(tmp_path / "watch-streak.json", "viewer")
    cache.ensure("channel", "broadcast-1", started_at=start)
    cache.mark_claimed("channel", "broadcast-1", claimed_at=start + 60)

    # The miner never saw the first broadcast end. ensure() closes it at the
    # second broadcast's start, so the zero gap must not prove a continuation.
    cache.ensure("channel", "broadcast-2", started_at=start + 1000)

    assert cache.claimed_at_for_logical_stream("channel", "broadcast-2") is None


def test_short_restart_after_a_claim_does_not_rearm_the_streamer(tmp_path, monkeypatch):
    cache = WatchStreakCache.load(tmp_path / "watch-streak.json", "viewer")
    streamer = make_streamer("channel")
    streamer.watch_streak_cache = cache

    current_time = [2_000_000_000.0]
    monkeypatch.setattr(
        "TwitchChannelPointsMiner.classes.entities.Streamer.time.time",
        lambda: current_time[0],
    )
    monkeypatch.setattr(
        "TwitchChannelPointsMiner.WatchStreakCache.time.time",
        lambda: current_time[0],
    )

    streamer.stream.broadcast_id = "broadcast-1"
    streamer.set_online()
    streamer.update_history("WATCH_STREAK", earned=450)
    current_time[0] += 100
    _refresh_live_stream(streamer, "broadcast-1")
    streamer.set_offline()

    # Restart two minutes after the previous broadcast ended; Twitch still
    # treats it as the same already-claimed stream.
    current_time[0] += 120
    streamer.stream.broadcast_id = "broadcast-2"
    streamer.set_online()

    assert streamer.stream.watch_streak_missing is False
    assert cache.get("channel", "broadcast-2").claimed is False


def test_a_restart_restores_the_claimed_broadcast_badge(tmp_path, monkeypatch):
    start = 2_000_000_000.0
    cache = WatchStreakCache.load(tmp_path / "watch-streak.json", "viewer")
    cache.ensure("channel", "broadcast-1", started_at=start)
    cache.mark_claimed("channel", "broadcast-1", claimed_at=start + 60)
    streamer = make_streamer("channel")
    streamer.watch_streak_cache = cache
    streamer.stream.broadcast_id = "broadcast-1"
    calls = []
    monkeypatch.setattr(
        history_journal,
        "JOURNAL",
        SimpleNamespace(
            record_live=lambda streamer: None,
            record_watch_streak_confirmed=(
                lambda streamer, broadcast_id, achieved_at=None: calls.append(
                    (streamer.username, broadcast_id, achieved_at)
                )
            ),
        ),
    )

    streamer.set_online()

    assert streamer.stream.watch_streak_missing is False
    assert calls == [("channel", "broadcast-1", start + 60)]


def test_a_restart_restores_an_inherited_claim_badge(tmp_path, monkeypatch):
    start = 2_000_000_000.0
    clock = [start + 1200]
    _pin_clock(monkeypatch, clock)
    cache = WatchStreakCache.load(tmp_path / "watch-streak.json", "viewer")
    cache.ensure("channel", "broadcast-1", started_at=start)
    cache.mark_claimed("channel", "broadcast-1", claimed_at=start + 60)
    cache.mark_ended("channel", "broadcast-1", ended_at=start + 1000)
    cache.ensure("channel", "broadcast-2", started_at=start + 1100)
    streamer = make_streamer("channel")
    streamer.watch_streak_cache = cache
    streamer.stream.broadcast_id = "broadcast-2"
    calls = []
    monkeypatch.setattr(
        history_journal,
        "JOURNAL",
        SimpleNamespace(
            record_live=lambda streamer: None,
            record_watch_streak_confirmed=(
                lambda streamer, broadcast_id, achieved_at=None: calls.append(
                    (streamer.username, broadcast_id, achieved_at)
                )
            ),
        ),
    )

    streamer.set_online()

    assert streamer.stream.watch_streak_missing is False
    assert calls == [("channel", "broadcast-2", start + 60)]


def test_award_before_online_transition_waits_for_the_milestone_check(
    tmp_path, monkeypatch
):
    cache = WatchStreakCache.load(tmp_path / "watch-streak.json", "viewer")
    streamer = make_streamer("channel")
    streamer.watch_streak_cache = cache

    current_time = [2_000_000_000.0]
    monkeypatch.setattr(
        "TwitchChannelPointsMiner.classes.entities.Streamer.time.time",
        lambda: current_time[0],
    )
    monkeypatch.setattr(
        "TwitchChannelPointsMiner.WatchStreakCache.time.time",
        lambda: current_time[0],
    )

    streamer.stream.broadcast_id = "broadcast-1"
    streamer.set_online()
    streamer.set_offline()

    # An award arrives after a stream-up but before the miner has moved to
    # the next broadcast. Receipt order can't show whether it is the new
    # broadcast's or a late one for the old, so it is credited to the old one
    # and the new broadcast stays pending until Twitch's milestone says so.
    current_time[0] += 200
    streamer.stream_up = current_time[0] - 50
    streamer.update_history("WATCH_STREAK", earned=450)

    current_time[0] += 1
    streamer.stream.broadcast_id = "broadcast-2"
    streamer.set_online()

    assert cache.get("channel", "broadcast-1").claimed is True
    assert cache.get("channel", "broadcast-2").claimed is False
    assert streamer.stream.watch_streak_missing is True


def test_award_between_refresh_and_transition_stays_with_the_old_broadcast(
    tmp_path, monkeypatch
):
    # A refresh already shows broadcast B (an hour after A was last seen
    # live) when a late award for A is processed, before the miner runs the
    # A-to-B transition. B must not be recorded as claimed.
    clock = [2_000_000_000.0]
    _pin_clock(monkeypatch, clock)
    cache = WatchStreakCache.load(tmp_path / "watch-streak.json", "viewer")
    streamer = make_streamer("channel")
    streamer.watch_streak_cache = cache
    _refresh_live_stream(streamer, "broadcast-1")
    streamer.set_online()
    previous_id, previous_seen = streamer.stream.live_snapshot()

    clock[0] += 60 * 60
    _refresh_live_stream(streamer, "broadcast-2")
    streamer.update_history("WATCH_STREAK", earned=450)
    streamer.set_offline(broadcast_id=previous_id, seen_live_at=previous_seen)
    streamer.set_online()

    assert cache.get("channel", "broadcast-1").claimed is True
    assert cache.get("channel", "broadcast-2").claimed is False
    assert streamer.stream.watch_streak_missing is True


def _streamer_moved_to_a_new_broadcast(tmp_path, monkeypatch, clock):
    _pin_clock(monkeypatch, clock)
    cache = WatchStreakCache.load(tmp_path / "watch-streak.json", "viewer")
    streamer = make_streamer("channel")
    streamer.watch_streak_cache = cache
    _refresh_live_stream(streamer, "broadcast-1")
    streamer.set_online()
    previous_id, previous_seen = streamer.stream.live_snapshot()
    clock[0] += 60 * 60
    _refresh_live_stream(streamer, "broadcast-2")
    streamer.set_offline(broadcast_id=previous_id, seen_live_at=previous_seen)
    streamer.set_online()
    return streamer, cache


def test_award_sent_before_the_new_broadcast_came_online_stays_with_the_old_one(
    tmp_path, monkeypatch
):
    # A's award was queued (a suspended websocket thread, a slow handler)
    # and is processed only after the A-to-B transition ran. Twitch sent it
    # before it showed B live, so it is A's.
    clock = [2_000_000_000.0]
    streamer, cache = _streamer_moved_to_a_new_broadcast(tmp_path, monkeypatch, clock)

    streamer.update_history(
        "WATCH_STREAK", earned=450, awarded_at=clock[0] - 60 * 60 + 30
    )

    assert cache.get("channel", "broadcast-1").claimed is True
    assert cache.get("channel", "broadcast-2").claimed is False
    assert streamer.stream.watch_streak_missing is True


def test_award_sent_after_the_new_broadcast_came_online_claims_it(
    tmp_path, monkeypatch
):
    clock = [2_000_000_000.0]
    streamer, cache = _streamer_moved_to_a_new_broadcast(tmp_path, monkeypatch, clock)

    streamer.update_history("WATCH_STREAK", earned=450, awarded_at=clock[0] + 5 * 60)

    assert cache.get("channel", "broadcast-2").claimed is True
    assert streamer.stream.watch_streak_missing is False


def test_award_delayed_across_two_transitions_credits_the_broadcast_it_was_sent_on(
    tmp_path, monkeypatch
):
    # A's award is delivered only after A-to-B (an hour apart) and a quick
    # B-to-C restart. Crediting B would let C inherit a claim that neither
    # earned.
    clock = [2_000_000_000.0]
    streamer, cache = _streamer_moved_to_a_new_broadcast(tmp_path, monkeypatch, clock)
    a_awarded_at = clock[0] - 60 * 60 + 30
    previous_id, previous_seen = streamer.stream.live_snapshot()
    clock[0] += 5 * 60
    _refresh_live_stream(streamer, "broadcast-3")
    streamer.set_offline(broadcast_id=previous_id, seen_live_at=previous_seen)
    streamer.set_online()

    streamer.update_history("WATCH_STREAK", earned=450, awarded_at=a_awarded_at)

    assert cache.get("channel", "broadcast-1").claimed is True
    assert cache.get("channel", "broadcast-2").claimed is False
    assert cache.get("channel", "broadcast-3").claimed is False
    assert streamer.stream.watch_streak_missing is True


def test_award_older_than_the_online_history_credits_no_broadcast(
    tmp_path, monkeypatch
):
    clock = [2_000_000_000.0]
    streamer, cache = _streamer_moved_to_a_new_broadcast(tmp_path, monkeypatch, clock)

    streamer.update_history(
        "WATCH_STREAK", earned=450, awarded_at=clock[0] - 2 * 60 * 60
    )

    assert cache.get("channel", "broadcast-1").claimed is False
    assert cache.get("channel", "broadcast-2").claimed is False
    assert streamer.stream.watch_streak_missing is True


def test_requested_refresh_makes_the_next_online_check_ask_twitch(monkeypatch):
    clock = [2_000_000_000.0]
    _pin_clock(monkeypatch, clock)
    streamer = make_streamer("channel")
    _refresh_live_stream(streamer, "broadcast-1")
    assert streamer.stream.update_required() is False

    streamer.stream.request_refresh()

    assert streamer.stream.update_required() is True
    assert streamer.stream.refresh_requested() is True
    # The age stays real, so staleness gates and logs aren't thrown off.
    clock[0] += 30
    assert streamer.stream.update_elapsed() == 30

    _refresh_live_stream(streamer, "broadcast-1")

    assert streamer.stream.refresh_requested() is False
    assert streamer.stream.update_required() is False


def test_cap_counts_slot_time_since_the_last_cycle(monkeypatch):
    # Cycles are slow (five minutes) and the cap is checked before the
    # cycle's hold_watch_slot() adds the time since the previous one.
    from TwitchChannelPointsMiner.classes.entities import Stream as stream_module

    steady = [1_000.0]
    monkeypatch.setattr(stream_module.time, "monotonic", lambda: steady[0])
    stream = stream_module.Stream()
    stream.broadcast_id = "broadcast-1"
    stream.init_watch_streak()
    stream.hold_watch_slot()
    for _ in range(3):
        steady[0] += 5 * 60
        stream.hold_watch_slot()
    steady[0] += 5 * 60

    assert stream.watch_streak_minutes() == pytest.approx(20, abs=1e-3)
    assert stream.stop_waiting_for_watch_streak(20) is True


def test_streak_confirmed_before_previous_broadcast_ended_is_refarmed(
    tmp_path, monkeypatch
):
    cache = WatchStreakCache.load(tmp_path / "watch-streak.json", "viewer")
    streamer = make_streamer("channel")
    streamer.watch_streak_cache = cache

    current_time = [2_000_000_000.0]
    monkeypatch.setattr(
        "TwitchChannelPointsMiner.classes.entities.Streamer.time.time",
        lambda: current_time[0],
    )
    monkeypatch.setattr(
        "TwitchChannelPointsMiner.WatchStreakCache.time.time",
        lambda: current_time[0],
    )

    streamer.stream.broadcast_id = "broadcast-1"
    streamer.set_online()
    streamer.update_history("WATCH_STREAK", earned=450)
    current_time[0] += 1
    streamer.set_offline()

    # A new broadcast begins without the miner seeing a fresh stream-up
    # message, so the stale stream_up timestamp must not make the previous
    # broadcast's confirmation look like it belongs to this one.
    current_time[0] += WATCH_STREAK_STREAM_GAP_SECONDS + 1
    streamer.stream.broadcast_id = "broadcast-2"
    streamer.set_online()

    assert streamer.stream.watch_streak_missing is True
    assert cache.get("channel", "broadcast-2").claimed is False


def test_streak_awarded_before_miner_connected_is_treated_as_claimed(tmp_path):
    streamer, cache = make_streak_streamer(tmp_path)
    live_stream = SimpleNamespace(
        id="broadcast-1",
        created_at=datetime(2026, 10, 26, 17, 45, 7),
    )
    milestone = SimpleNamespace(
        achievement_timestamp=datetime(2026, 10, 26, 17, 50, 0),
        expires_at=datetime(2099, 1, 1, 0, 0, 0),
    )
    twitch = twitch_with_streak_responses(live_stream, milestone)

    reconciled = twitch.reconcile_watch_streak(streamer)

    assert reconciled is True
    assert streamer.stream.watch_streak_missing is False
    assert cache.get("channel", "broadcast-1").claimed is True


def test_a_milestone_confirmation_is_recorded_for_history(tmp_path, monkeypatch):
    streamer, cache = make_streak_streamer(tmp_path)
    live_stream = SimpleNamespace(
        id="broadcast-1",
        created_at=datetime(2026, 10, 26, 17, 45, 7),
    )
    milestone = SimpleNamespace(
        achievement_timestamp=datetime(2026, 10, 26, 17, 50, 0),
        expires_at=datetime(2099, 1, 1, 0, 0, 0),
    )
    twitch = twitch_with_streak_responses(live_stream, milestone)
    calls = []
    monkeypatch.setattr(
        history_journal,
        "JOURNAL",
        SimpleNamespace(
            record_watch_streak_confirmed=(
                lambda streamer, broadcast_id, achieved_at=None: calls.append(
                    (streamer, broadcast_id, achieved_at)
                )
            )
        ),
    )

    assert twitch.reconcile_watch_streak(streamer) is True
    assert calls == [
        (
            streamer,
            "broadcast-1",
            datetime(2026, 10, 26, 17, 50, 0, tzinfo=timezone.utc).timestamp(),
        )
    ]
    assert cache.get("channel", "broadcast-1").claimed is True


def test_streak_from_previous_broadcast_stays_pending(tmp_path, caplog):
    caplog.set_level("INFO")
    streamer, cache = make_streak_streamer(tmp_path)
    live_stream = SimpleNamespace(
        id="broadcast-1",
        created_at=datetime(2026, 10, 26, 17, 45, 7),
    )
    milestone = SimpleNamespace(
        achievement_timestamp=datetime(2026, 10, 25, 17, 50, 0),
        expires_at=datetime(2099, 1, 1, 0, 0, 0),
    )
    twitch = twitch_with_streak_responses(live_stream, milestone)

    reconciled = twitch.reconcile_watch_streak(streamer)

    assert reconciled is False
    assert streamer.stream.watch_streak_missing is True
    assert cache.get("channel", "broadcast-1") is None
    assert "predates broadcast=broadcast-1" in caplog.text


def test_mid_stream_reconcile_waits_for_watched_minutes(tmp_path):
    streamer, _ = make_streak_streamer(tmp_path)
    streamer.is_online = True
    streamer.stream.minute_watched = WATCH_STREAK_RECONCILE_AFTER_MINUTES - 0.1
    calls = []

    def get_stream_live_status(channel_id):
        calls.append(channel_id)
        raise AssertionError("watch streak lookup should wait for watched time")

    twitch = Twitch.__new__(Twitch)
    twitch.gql = SimpleNamespace(get_stream_live_status=get_stream_live_status)

    twitch._reconcile_due_watch_streaks([streamer], now=2_000_000_000)

    assert calls == []
    assert streamer.stream.watch_streak_missing is True


def test_mid_stream_reconcile_observes_the_check_cooldown(tmp_path):
    streamer, _ = make_streak_streamer(tmp_path)
    streamer.is_online = True
    streamer.stream.minute_watched = WATCH_STREAK_RECONCILE_AFTER_MINUTES
    now = 2_000_000_000
    streamer.stream.watch_streak_checked_at = (
        now - WATCH_STREAK_RECONCILE_INTERVAL_SECONDS + 1
    )
    calls = []

    def get_stream_live_status(channel_id):
        calls.append(channel_id)
        return SimpleNamespace(stream=None)

    twitch = Twitch.__new__(Twitch)
    twitch.gql = SimpleNamespace(get_stream_live_status=get_stream_live_status)

    twitch._reconcile_due_watch_streaks([streamer], now=now)
    assert calls == []

    streamer.stream.watch_streak_checked_at = (
        now - WATCH_STREAK_RECONCILE_INTERVAL_SECONDS
    )
    twitch._reconcile_due_watch_streaks([streamer], now=now)
    assert calls == ["channel-1"]


def test_streak_check_skips_channels_without_streak_tracking(tmp_path):
    streamer, _ = make_streak_streamer(tmp_path)
    streamer.settings.watch_streak = False
    calls = []

    def get_stream_live_status(channel_id):
        calls.append(channel_id)
        raise AssertionError("watch streak lookup should not run")

    twitch = Twitch.__new__(Twitch)
    twitch.gql = SimpleNamespace(get_stream_live_status=get_stream_live_status)

    assert twitch.reconcile_watch_streak(streamer) is False
    assert calls == []


def test_streak_check_failure_leaves_streak_pending(tmp_path):
    streamer, cache = make_streak_streamer(tmp_path)
    twitch = Twitch.__new__(Twitch)
    twitch.gql = SimpleNamespace(
        get_stream_live_status=lambda channel_id: (_ for _ in ()).throw(
            RetryError("WithIsStreamLiveQuery", [])
        )
    )

    reconciled = twitch.reconcile_watch_streak(streamer)

    assert reconciled is False
    assert streamer.stream.watch_streak_missing is True
    assert cache.get("channel", "broadcast-1") is None


def test_offline_transition_is_persisted(tmp_path, monkeypatch):
    cache_path = tmp_path / "watch-streak.json"
    cache = WatchStreakCache.load(cache_path, "viewer")
    streamer = make_streamer("channel")
    streamer.watch_streak_cache = cache
    streamer.stream.broadcast_id = "broadcast-1"

    times = iter(
        [
            2_000_000_000.0,
            2_000_000_001.0,
            2_000_000_100.0,
            2_000_000_101.0,
            2_000_000_102.0,
        ]
    )
    monkeypatch.setattr(
        "TwitchChannelPointsMiner.classes.entities.Streamer.time.time",
        lambda: next(times),
    )
    streamer.set_online()
    streamer.set_offline()

    restored = WatchStreakCache.load(cache_path, "viewer")
    assert restored.get("channel", "broadcast-1").ended_at == 2_000_000_100


def test_saving_prunes_stale_sessions_without_restart(tmp_path, monkeypatch):
    cache_path = tmp_path / "watch-streak.json"
    current_time = [2_000_000_000.0]
    monkeypatch.setattr(
        "TwitchChannelPointsMiner.WatchStreakCache.time.time",
        lambda: current_time[0],
    )
    cache = WatchStreakCache.load(cache_path, "viewer")
    cache.ensure("old-channel", "old-broadcast", started_at=current_time[0])
    cache.mark_ended("old-channel", "old-broadcast", ended_at=current_time[0])

    current_time[0] += STALE_SESSION_TTL_SECONDS + 1
    cache.ensure("new-channel", "new-broadcast", started_at=current_time[0])

    assert cache.get("old-channel", "old-broadcast") is None
    assert cache.get("new-channel", "new-broadcast") is not None
    restored = WatchStreakCache.load(cache_path, "viewer")
    assert restored.get("old-channel", "old-broadcast") is None


def test_cache_filters_sessions_from_other_accounts(tmp_path):
    cache_path = tmp_path / "watch-streak.json"
    cache_path.write_text(
        json.dumps(
            {
                "version": 1,
                "sessions": [
                    {
                        "account_name": "other",
                        "streamer_login": "channel",
                        "broadcast_id": "broadcast-1",
                        "started_at": 100,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    cache = WatchStreakCache.load(cache_path, "viewer")

    assert cache.get("channel", "broadcast-1") is None


@pytest.mark.parametrize(
    ("field", "invalid_value"),
    [
        ("account_name", None),
        ("account_name", ""),
        ("streamer_login", None),
        ("streamer_login", ""),
        ("broadcast_id", None),
        ("broadcast_id", ""),
    ],
)
def test_cache_ignores_sessions_with_invalid_identity_fields(
    tmp_path, field, invalid_value
):
    cache_path = tmp_path / "watch-streak.json"
    session = {
        "account_name": "viewer",
        "streamer_login": "channel",
        "broadcast_id": "broadcast-1",
        "started_at": 100,
    }
    session[field] = invalid_value
    cache_path.write_text(
        json.dumps({"version": 1, "sessions": [session]}),
        encoding="utf-8",
    )

    cache = WatchStreakCache.load(cache_path, "viewer")

    assert cache.get("channel", "broadcast-1") is None


def test_corrupt_cache_starts_empty(tmp_path, caplog):
    caplog.set_level("WARNING")
    cache_path = tmp_path / "watch-streak.json"
    cache_path.write_text("not-json", encoding="utf-8")

    cache = WatchStreakCache.load(cache_path, "viewer")

    assert cache.get("channel", "broadcast-1") is None
    assert "starting with an empty cache" in caplog.text


def test_unsupported_cache_version_starts_empty(tmp_path, caplog):
    caplog.set_level("WARNING")
    cache_path = tmp_path / "watch-streak.json"
    cache_path.write_text(
        json.dumps(
            {
                "version": 999,
                "sessions": [
                    {
                        "account_name": "viewer",
                        "streamer_login": "channel",
                        "broadcast_id": "broadcast-1",
                        "started_at": 100,
                        "claimed": True,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    cache = WatchStreakCache.load(cache_path, "viewer")

    assert cache.get("channel", "broadcast-1") is None
    assert "Unsupported watch-streak cache version 999" in caplog.text


def _utc_datetime(timestamp):
    # Twitch timestamps are parsed as naive UTC datetimes.
    return datetime.fromtimestamp(timestamp, timezone.utc).replace(tzinfo=None)


def _pin_clock(monkeypatch, clock):
    for module in (
        "TwitchChannelPointsMiner.classes.entities.Streamer",
        "TwitchChannelPointsMiner.classes.entities.Stream",
        "TwitchChannelPointsMiner.WatchStreakCache",
    ):
        monkeypatch.setattr(f"{module}.time.time", lambda: clock[0])


def _refresh_live_stream(streamer, broadcast_id):
    streamer.stream.update(
        broadcast_id=broadcast_id,
        title="title",
        game={},
        tags=[],
        viewers_count=1,
    )


def test_late_offline_detection_does_not_invent_a_continuation(tmp_path, monkeypatch):
    # Broadcast A is last seen live at T+600, but the miner (offline, or with
    # a dropped websocket) only notices it ended 45 minutes later. B starts
    # two minutes after that: the real gap is far past 30 minutes.
    clock = [2_000_000_000.0]
    _pin_clock(monkeypatch, clock)
    cache = WatchStreakCache.load(tmp_path / "watch-streak.json", "viewer")
    streamer = make_streamer("channel")
    streamer.watch_streak_cache = cache
    _refresh_live_stream(streamer, "broadcast-1")
    streamer.set_online()
    streamer.update_history("WATCH_STREAK", earned=450)
    clock[0] += 600
    _refresh_live_stream(streamer, "broadcast-1")

    clock[0] += 45 * 60
    streamer.set_offline()
    clock[0] += 120
    _refresh_live_stream(streamer, "broadcast-2")
    streamer.set_online()

    assert cache.get("channel", "broadcast-1").ended_at == 2_000_000_600
    assert streamer.stream.watch_streak_missing is True


def test_short_restart_seen_live_until_the_end_is_inherited(tmp_path, monkeypatch):
    clock = [2_000_000_000.0]
    _pin_clock(monkeypatch, clock)
    cache = WatchStreakCache.load(tmp_path / "watch-streak.json", "viewer")
    streamer = make_streamer("channel")
    streamer.watch_streak_cache = cache
    _refresh_live_stream(streamer, "broadcast-1")
    streamer.set_online()
    streamer.update_history("WATCH_STREAK", earned=450)
    clock[0] += 600
    _refresh_live_stream(streamer, "broadcast-1")

    clock[0] += 60
    streamer.set_offline()
    clock[0] += 5 * 60
    _refresh_live_stream(streamer, "broadcast-2")
    streamer.set_online()

    assert streamer.stream.watch_streak_missing is False


def test_late_streak_event_after_stream_down_is_not_carried_over(tmp_path, monkeypatch):
    # A's WATCH_STREAK event arrives just after A's stream-down, and B's
    # stream-up is missed: the confirmation is A's, not B's.
    clock = [2_000_000_000.0]
    _pin_clock(monkeypatch, clock)
    cache = WatchStreakCache.load(tmp_path / "watch-streak.json", "viewer")
    streamer = make_streamer("channel")
    streamer.watch_streak_cache = cache
    _refresh_live_stream(streamer, "broadcast-1")
    streamer.set_online()
    clock[0] += 600
    streamer.set_offline()
    clock[0] += 5
    streamer.update_history("WATCH_STREAK", earned=450)

    clock[0] += 40 * 60
    _refresh_live_stream(streamer, "broadcast-2")
    streamer.set_online()

    assert streamer.stream.watch_streak_missing is True
    assert cache.get("channel", "broadcast-2").claimed is False


def test_mid_stream_reconcile_looks_up_one_channel_per_cycle(tmp_path):
    first, _ = make_streak_streamer(tmp_path, username="first")
    second, _ = make_streak_streamer(tmp_path, username="second")
    calls = []
    for streamer in (first, second):
        streamer.is_online = True
        streamer.stream.minute_watched = WATCH_STREAK_RECONCILE_AFTER_MINUTES
        streamer.channel_id = f"{streamer.username}-id"

    def get_stream_live_status(channel_id):
        calls.append(channel_id)
        return SimpleNamespace(stream=None)

    twitch = Twitch.__new__(Twitch)
    twitch.running = True
    twitch.gql = SimpleNamespace(get_stream_live_status=get_stream_live_status)

    # The watch loop passes the real clock, which reconcile_watch_streak()
    # also uses to stamp each check.
    twitch._reconcile_due_watch_streaks([first, second])
    assert calls == ["first-id"]
    twitch._reconcile_due_watch_streaks([first, second])
    assert calls == ["first-id", "second-id"]


def test_mid_stream_reconcile_stops_on_shutdown(tmp_path):
    streamer, _ = make_streak_streamer(tmp_path)
    streamer.is_online = True
    streamer.stream.minute_watched = 30
    twitch = Twitch.__new__(Twitch)
    twitch.running = False
    twitch.gql = SimpleNamespace()

    twitch._reconcile_due_watch_streaks([streamer], now=2_000_000_000, max_minutes=20)

    assert streamer.stream.watch_streak_missing is True


def test_late_noticed_continuation_uses_twitch_start_time(tmp_path):
    # A claimed broadcast ends, its continuation starts two minutes later,
    # and the miner (restarted, say) only notices it an hour later. The gap
    # from the noticed time is too long; Twitch's own start time is not.
    start = 2_000_000_000.0
    streamer, cache = make_streak_streamer(tmp_path, broadcast_id="broadcast-2")
    cache.ensure("channel", "broadcast-1", started_at=start)
    cache.mark_claimed("channel", "broadcast-1", claimed_at=start + 60)
    cache.mark_ended("channel", "broadcast-1", ended_at=start + 1000)
    cache.ensure("channel", "broadcast-2", started_at=start + 1000 + 3600)
    assert cache.claimed_at_for_logical_stream("channel", "broadcast-2") is None

    created_at = start + 1000 + 120
    live_stream = SimpleNamespace(
        id="broadcast-2", created_at=_utc_datetime(created_at)
    )
    twitch = twitch_with_streak_responses(live_stream, None)
    twitch.gql.get_reward_list = lambda channel_id: pytest.fail(
        "a continuation of a claimed stream needs no milestone lookup"
    )

    reconciled = twitch.reconcile_watch_streak(streamer)

    assert reconciled is True
    assert streamer.stream.watch_streak_missing is False
    assert cache.get("channel", "broadcast-2").started_at == created_at
    assert cache.claimed_at_for_logical_stream("channel", "broadcast-2") == start + 60


def test_a_claimed_stream_continuation_is_recorded_for_history(tmp_path, monkeypatch):
    start = 2_000_000_000.0
    streamer, cache = make_streak_streamer(tmp_path, broadcast_id="broadcast-2")
    cache.ensure("channel", "broadcast-1", started_at=start)
    cache.mark_claimed("channel", "broadcast-1", claimed_at=start + 60)
    cache.mark_ended("channel", "broadcast-1", ended_at=start + 1000)
    cache.ensure("channel", "broadcast-2", started_at=start + 1000 + 3600)
    live_stream = SimpleNamespace(
        id="broadcast-2", created_at=_utc_datetime(start + 1000 + 120)
    )
    twitch = twitch_with_streak_responses(live_stream, None)
    calls = []
    monkeypatch.setattr(
        history_journal,
        "JOURNAL",
        SimpleNamespace(
            record_watch_streak_confirmed=(
                lambda streamer, broadcast_id, achieved_at=None: calls.append(
                    (streamer, broadcast_id, achieved_at)
                )
            )
        ),
    )

    assert twitch.reconcile_watch_streak(streamer) is True
    assert calls == [(streamer, "broadcast-2", start + 60)]


def test_twitch_start_time_does_not_invent_a_continuation(tmp_path):
    start = 2_000_000_000.0
    streamer, cache = make_streak_streamer(tmp_path, broadcast_id="broadcast-2")
    cache.ensure("channel", "broadcast-1", started_at=start)
    cache.mark_claimed("channel", "broadcast-1", claimed_at=start + 60)
    cache.mark_ended("channel", "broadcast-1", ended_at=start + 1000)
    cache.ensure("channel", "broadcast-2", started_at=start + 1000 + 3600)
    live_stream = SimpleNamespace(
        id="broadcast-2", created_at=_utc_datetime(start + 1000 + 3500)
    )
    twitch = twitch_with_streak_responses(live_stream, None)

    reconciled = twitch.reconcile_watch_streak(streamer)

    assert reconciled is False
    assert streamer.stream.watch_streak_missing is True


def test_unconfirmed_streak_stops_being_pending_at_the_cap(tmp_path, caplog):
    caplog.set_level("INFO")
    streamer, cache = make_streak_streamer(tmp_path)
    streamer.is_online = True
    streamer.stream.minute_watched = 20
    twitch = Twitch.__new__(Twitch)
    twitch.gql = SimpleNamespace(
        get_stream_live_status=lambda channel_id: pytest.fail(
            "a streak past the cap needs no further lookups"
        )
    )

    twitch._reconcile_due_watch_streaks([streamer], now=2_000_000_000, max_minutes=20)

    assert streamer.stream.watch_streak_missing is False
    # Giving up is not a claim: a later broadcast must not inherit it.
    assert cache.get("channel", "broadcast-1") is None
    assert "watch_streak_max_minutes=20" in caplog.text


def test_unconfirmed_streak_at_the_cap_logs_a_failure_once(tmp_path, caplog):
    caplog.set_level("WARNING")
    streamer, cache = make_streak_streamer(tmp_path)
    streamer.is_online = True
    streamer.stream.minute_watched = 20
    streamer.stream.watch_slot_minutes = 21
    twitch = Twitch.__new__(Twitch)
    twitch.running = True
    twitch.gql = SimpleNamespace(
        get_stream_live_status=lambda channel_id: pytest.fail(
            "a streak past the cap needs no further lookups"
        )
    )

    twitch._reconcile_due_watch_streaks([streamer], now=2_000_000_000, max_minutes=20)

    failures = [
        record
        for record in caplog.records
        if getattr(record, "event", None) is Events.WATCH_STREAK_FAILED
    ]
    assert len(failures) == 1
    message = failures[0].getMessage()
    assert "failed to earn watch streak" in message
    assert "broadcast=broadcast-1" in message
    assert "watch_streak_max_minutes=20" in message
    assert "watched=20.00m in a watch slot, counted toward the cap=21.00m" in message
    assert failures[0].emoji == ":broken_heart:"
    assert streamer.stream.watch_streak_missing is False
    assert streamer.stream.watch_streak_missed_reported is True
    assert cache.get("channel", "broadcast-1") is None

    twitch._reconcile_due_watch_streaks([streamer], now=2_000_000_000, max_minutes=20)

    assert (
        len(
            [
                record
                for record in caplog.records
                if getattr(record, "event", None) is Events.WATCH_STREAK_FAILED
            ]
        )
        == 1
    )


def test_streak_only_window_closed_unconfirmed_logs_a_failure_once(tmp_path, caplog):
    caplog.set_level("WARNING")
    streamer, _ = make_streak_streamer(tmp_path)
    streamer.settings.streak_only = True
    streamer.is_online = True
    streamer.stream.minute_watched = 10
    streamer.stream.watch_streak_final_checks = 3
    twitch = Twitch.__new__(Twitch)
    twitch.running = True
    twitch.gql = SimpleNamespace(
        get_stream_live_status=lambda channel_id: pytest.fail(
            "a streak-only channel past its window is no longer watched"
        )
    )

    twitch._reconcile_due_watch_streaks([streamer], now=2_000_000_000, max_minutes=20)

    failures = [
        record
        for record in caplog.records
        if getattr(record, "event", None) is Events.WATCH_STREAK_FAILED
    ]
    assert len(failures) == 1
    assert "its streak_only window closed" in failures[0].getMessage()
    assert "3 final milestone checks" in failures[0].getMessage()
    # The pending state stays until a late confirmation or the next broadcast,
    # so the streak is still visible as unclaimed.
    assert streamer.stream.watch_streak_missing is True
    assert streamer.stream.watch_streak_missed_reported is True

    twitch._reconcile_due_watch_streaks([streamer], now=2_000_000_000, max_minutes=20)

    assert (
        len(
            [
                record
                for record in caplog.records
                if getattr(record, "event", None) is Events.WATCH_STREAK_FAILED
            ]
        )
        == 1
    )


def test_first_broadcast_milestone_confirmation_is_not_reported_as_missed(
    tmp_path, caplog
):
    # The first broadcast of a streak advances Twitch's milestone without
    # sending a WATCH_STREAK points message. The final check must still count
    # that as confirmed, not as a failure.
    caplog.set_level("WARNING")
    streamer, _ = make_streak_streamer(tmp_path)
    streamer.settings.streak_only = 5
    streamer.is_online = True
    streamer.stream.minute_watched = 5
    streamer.stream.watch_streak_final_checks = 2
    live_stream = SimpleNamespace(
        id="broadcast-1",
        created_at=datetime(2026, 10, 26, 17, 45, 7),
    )
    milestone = SimpleNamespace(
        achievement_timestamp=datetime(2026, 10, 26, 17, 50, 0),
        expires_at=datetime(2099, 1, 1),
    )
    twitch = twitch_with_streak_responses(live_stream, milestone)
    twitch.running = True

    twitch._reconcile_due_watch_streaks([streamer], now=2_000_000_000, max_minutes=20)

    assert streamer.stream.watch_streak_missing is False
    assert streamer.stream.watch_streak_final_checks == 3
    assert not [
        record
        for record in caplog.records
        if getattr(record, "event", None) is Events.WATCH_STREAK_FAILED
    ]

    twitch._reconcile_due_watch_streaks([streamer], now=2_000_000_000, max_minutes=20)

    assert not [
        record
        for record in caplog.records
        if getattr(record, "event", None) is Events.WATCH_STREAK_FAILED
    ]


def test_missed_watch_streak_is_reported_once_per_broadcast():
    from TwitchChannelPointsMiner.classes.entities.Stream import Stream

    stream = Stream()
    stream.broadcast_id = "broadcast-1"
    stream.init_watch_streak()
    stream.minute_watched = 12

    assert stream.take_missed_watch_streak("broadcast-1", max_minutes=10) == (
        "broadcast-1",
        12,
        12,
        0,
    )
    assert stream.take_missed_watch_streak("broadcast-1", max_minutes=10) is None

    stream.broadcast_id = "broadcast-2"
    stream.init_watch_streak()

    assert stream.take_missed_watch_streak("broadcast-1", max_minutes=10) is None
    assert stream.watch_streak_missed_reported is False
    assert stream.take_missed_watch_streak("broadcast-2", max_minutes=1) is None
    stream.minute_watched = 2
    assert stream.take_missed_watch_streak("broadcast-2", max_minutes=1) == (
        "broadcast-2",
        2,
        2,
        0,
    )


def test_missed_watch_streak_final_check_report_rejects_a_new_broadcast():
    from TwitchChannelPointsMiner.classes.entities.Stream import Stream

    stream = Stream()
    stream.broadcast_id = "broadcast-1"
    stream.init_watch_streak()
    stream.minute_watched = 10
    stream.watch_streak_final_checks = 3
    stream.broadcast_id = "broadcast-2"
    stream.init_watch_streak()
    stream.minute_watched = 10
    stream.watch_streak_final_checks = 3

    assert (
        stream.take_missed_watch_streak(
            "broadcast-1",
            window_minutes=10,
            required_final_checks=3,
        )
        is None
    )
    assert stream.watch_streak_missed_reported is False
    assert stream.watch_streak_missing is True


def test_third_unconfirmed_final_check_reports_before_going_offline(tmp_path, caplog):
    # A streak_only channel that goes offline right after its third
    # unconfirmed final check was still missed, and must already be reported.
    caplog.set_level("WARNING")
    streamer, _ = make_streak_streamer(tmp_path)
    streamer.settings.streak_only = 5
    streamer.is_online = True
    streamer.stream.init_watch_streak()
    streamer.stream.minute_watched = 5
    live_stream = SimpleNamespace(
        id="broadcast-1", created_at=datetime(2026, 10, 26, 17, 45, 7)
    )
    twitch = twitch_with_streak_responses(live_stream, None)
    twitch.running = True

    for _ in range(3):
        assert twitch.reconcile_watch_streak(streamer) is False

    streamer.is_online = False
    twitch._reconcile_due_watch_streaks([streamer], now=2_000_000_000, max_minutes=20)

    failures = [
        record
        for record in caplog.records
        if getattr(record, "event", None) is Events.WATCH_STREAK_FAILED
    ]
    assert len(failures) == 1
    message = failures[0].getMessage()
    assert "broadcast=broadcast-1" in message
    assert "its streak_only window closed" in message
    assert "3 final milestone checks" in message
    assert streamer.stream.watch_streak_missing is True
    assert streamer.stream.watch_streak_missed_reported is True


def test_confirming_final_check_is_not_reported_as_failed_from_another_thread(
    tmp_path, caplog, monkeypatch
):
    # The minute watcher sees final_checks >= 3 while the confirming check
    # is between recording its answer and clearing the pending flag. That
    # response confirms the streak, so no failure may be reported.
    caplog.set_level("WARNING")
    streamer, _ = make_streak_streamer(tmp_path)
    streamer.settings.streak_only = 5
    streamer.is_online = True
    streamer.stream.init_watch_streak()
    streamer.stream.minute_watched = 5
    streamer.stream.watch_streak_final_checks = 2
    live_stream = SimpleNamespace(
        id="broadcast-1", created_at=datetime(2026, 10, 26, 17, 45, 7)
    )
    milestone = SimpleNamespace(
        achievement_timestamp=datetime(2026, 10, 26, 17, 50, 0),
        expires_at=datetime(2099, 1, 1),
    )
    twitch = twitch_with_streak_responses(live_stream, milestone)
    twitch.running = True
    record = Twitch._record_final_watch_streak_check

    def record_then_due_pass(stream, broadcast_id):
        result = record(stream, broadcast_id)
        twitch._reconcile_due_watch_streaks(
            [streamer], now=2_000_000_000, max_minutes=20
        )
        return result

    monkeypatch.setattr(
        Twitch,
        "_record_final_watch_streak_check",
        staticmethod(record_then_due_pass),
    )

    assert twitch.reconcile_watch_streak(streamer) is True
    assert streamer.stream.watch_streak_missing is False
    assert streamer.stream.watch_streak_final_checks == 3
    assert not [
        record
        for record in caplog.records
        if getattr(record, "event", None) is Events.WATCH_STREAK_FAILED
    ]


def test_overlapping_reconciles_cannot_report_a_confirming_streak_as_failed(
    tmp_path, caplog, monkeypatch
):
    # A confirming check pauses before clearing pending while a stale check
    # starts. The stale check must skip: its older answer could otherwise
    # report a failure for the streak the confirming check then clears.
    caplog.set_level("WARNING")
    streamer, _ = make_streak_streamer(tmp_path)
    streamer.settings.streak_only = 5
    streamer.is_online = True
    streamer.stream.init_watch_streak()
    streamer.stream.minute_watched = 5
    streamer.stream.watch_streak_final_checks = 2
    live_stream = SimpleNamespace(
        id="broadcast-1", created_at=datetime(2026, 10, 26, 17, 45, 7)
    )
    confirming_milestone = SimpleNamespace(
        achievement_timestamp=datetime(2026, 10, 26, 17, 50, 0),
        expires_at=datetime(2099, 1, 1),
    )
    calls = []

    def get_stream_live_status(channel_id):
        calls.append((threading.current_thread().name, "live"))
        return SimpleNamespace(stream=live_stream)

    def get_reward_list(channel_id):
        name = threading.current_thread().name
        calls.append((name, "reward"))
        milestone = None if name == "stale" else confirming_milestone
        return SimpleNamespace(watch_streak_milestone=milestone)

    twitch = Twitch.__new__(Twitch)
    twitch.running = True
    twitch.gql = SimpleNamespace(
        get_stream_live_status=get_stream_live_status,
        get_reward_list=get_reward_list,
    )
    confirming_before_clear = threading.Event()
    release_confirming = threading.Event()
    clear = Twitch._clear_pending_watch_streak

    def clear_after_pause(stream, broadcast_id):
        if threading.current_thread().name == "confirming":
            confirming_before_clear.set()
            assert release_confirming.wait(timeout=5)
        return clear(stream, broadcast_id)

    monkeypatch.setattr(
        Twitch,
        "_clear_pending_watch_streak",
        staticmethod(clear_after_pause),
    )
    results = {}

    def run_check(name):
        results[name] = twitch.reconcile_watch_streak(streamer)

    confirming_thread = threading.Thread(
        target=run_check, args=("confirming",), name="confirming"
    )
    stale_thread = threading.Thread(target=run_check, args=("stale",), name="stale")
    confirming_thread.start()
    assert confirming_before_clear.wait(timeout=5)
    try:
        stale_thread.start()
        stale_thread.join(timeout=5)
        assert not stale_thread.is_alive()
        assert results["stale"] is False
    finally:
        release_confirming.set()
        confirming_thread.join(timeout=5)
        stale_thread.join(timeout=5)

    assert not confirming_thread.is_alive()
    assert results["confirming"] is True
    assert [name for name, _step in calls] == ["confirming", "confirming"]
    assert streamer.stream.watch_streak_missing is False
    assert streamer.stream.watch_streak_final_checks == 3
    assert not [
        record
        for record in caplog.records
        if getattr(record, "event", None) is Events.WATCH_STREAK_FAILED
    ]


def test_unconfirmed_streak_below_the_cap_keeps_checking(tmp_path):
    streamer, _ = make_streak_streamer(tmp_path)
    streamer.is_online = True
    streamer.stream.minute_watched = 19.9
    calls = []

    def get_stream_live_status(channel_id):
        calls.append(channel_id)
        return SimpleNamespace(stream=None)

    twitch = Twitch.__new__(Twitch)
    twitch.gql = SimpleNamespace(get_stream_live_status=get_stream_live_status)

    twitch._reconcile_due_watch_streaks([streamer], now=2_000_000_000, max_minutes=20)

    assert calls == ["channel-1"]
    assert streamer.stream.watch_streak_missing is True


def test_streak_only_channel_past_its_window_is_not_rechecked(tmp_path):
    streamer, _ = make_streak_streamer(tmp_path)
    streamer.settings.streak_only = True
    streamer.is_online = True
    streamer.stream.minute_watched = 10
    # The window's final checks already ran.
    streamer.stream.watch_streak_final_checks = 3
    twitch = Twitch.__new__(Twitch)
    twitch.gql = SimpleNamespace(
        get_stream_live_status=lambda channel_id: pytest.fail(
            "a streak-only channel past its window is no longer watched"
        )
    )

    twitch._reconcile_due_watch_streaks([streamer], now=2_000_000_000, max_minutes=20)

    assert streamer.stream.watch_streak_missing is True


def test_offline_end_uses_the_request_time_of_the_last_live_refresh(
    tmp_path, monkeypatch
):
    # The live response is applied 20 seconds after its request; the stream
    # may have ended right after the request, so that is the safe end.
    clock = [2_000_000_000.0]
    _pin_clock(monkeypatch, clock)
    cache = WatchStreakCache.load(tmp_path / "watch-streak.json", "viewer")
    streamer = make_streamer("channel")
    streamer.watch_streak_cache = cache
    _refresh_live_stream(streamer, "broadcast-1")
    streamer.set_online()
    requested_at = clock[0] + 600
    clock[0] = requested_at + 20
    streamer.stream.update(
        broadcast_id="broadcast-1",
        title="title",
        game={},
        tags=[],
        viewers_count=1,
        seen_live_at=requested_at,
    )

    clock[0] += 60
    streamer.set_offline()

    assert cache.get("channel", "broadcast-1").ended_at == requested_at


def test_update_stream_records_the_request_time_as_seen_live(monkeypatch):
    clock = [2_000_000_000.0]
    monkeypatch.setattr(
        "TwitchChannelPointsMiner.classes.Twitch.time.time", lambda: clock[0]
    )
    monkeypatch.setattr(
        "TwitchChannelPointsMiner.classes.entities.Stream.time.time",
        lambda: clock[0],
    )
    streamer = make_streamer("channel")
    streamer.settings.claim_drops = False

    def get_stream_info(target):
        clock[0] += 20
        return {
            "stream": {"id": "broadcast-1", "tags": [], "viewersCount": 1},
            "broadcastSettings": {"title": "title", "game": {}},
        }

    monkeypatch.setattr(
        Twitch, "get_stream_info", lambda self, target: get_stream_info(target)
    )
    twitch = Twitch.__new__(Twitch)
    twitch.twitch_login = SimpleNamespace(get_user_id=lambda: "viewer-id")

    twitch.update_stream(streamer)

    assert streamer.stream.live_seen_at == 2_000_000_000.0


def test_reconcile_ignores_a_milestone_after_the_broadcast_changed(tmp_path):
    streamer, cache = make_streak_streamer(tmp_path)
    live_stream = SimpleNamespace(
        id="broadcast-1",
        created_at=datetime(2026, 10, 26, 17, 45, 7),
    )
    milestone = SimpleNamespace(
        achievement_timestamp=datetime(2026, 10, 26, 17, 50, 0),
        expires_at=None,
    )
    twitch = twitch_with_streak_responses(live_stream, milestone)

    def get_reward_list(channel_id):
        # Another thread moves the stream to a new broadcast meanwhile.
        streamer.stream.broadcast_id = "broadcast-2"
        return SimpleNamespace(watch_streak_milestone=milestone)

    twitch.gql.get_reward_list = get_reward_list

    reconciled = twitch.reconcile_watch_streak(streamer)

    assert reconciled is False
    assert streamer.stream.watch_streak_missing is True
    # Never tracked: no session is invented for it.
    assert cache.get("channel", "broadcast-1") is None
    assert cache.get("channel", "broadcast-2") is None


def test_milestone_for_the_previous_broadcast_still_records_its_claim(tmp_path):
    # The check confirms A just as the stream moves to B. A's claim is kept,
    # so a short continuation inherits it; B stays pending.
    streamer, cache = make_streak_streamer(tmp_path)
    cache.ensure("channel", "broadcast-1")
    live_stream = SimpleNamespace(
        id="broadcast-1",
        created_at=datetime(2026, 10, 26, 17, 45, 7),
    )
    milestone = SimpleNamespace(
        achievement_timestamp=datetime(2026, 10, 26, 17, 50, 0),
        expires_at=None,
    )
    twitch = twitch_with_streak_responses(live_stream, milestone)

    def get_reward_list(channel_id):
        streamer.stream.broadcast_id = "broadcast-2"
        return SimpleNamespace(watch_streak_milestone=milestone)

    twitch.gql.get_reward_list = get_reward_list

    assert twitch.reconcile_watch_streak(streamer) is False
    assert cache.get("channel", "broadcast-1").claimed is True
    assert streamer.stream.watch_streak_missing is True


def _patch_refresh(monkeypatch, fetch):
    """Replace a refresh's requests with fetch(twitch, streamer), which
    returns the broadcast ID Twitch reports (or raises
    StreamerIsOfflineException); the reply is applied as usual."""

    def fetch_stream_update(self, streamer):
        return ("fetched", fetch(self, streamer))

    def apply_stream_update(self, streamer, fetched):
        _refresh_live_stream(streamer, fetched[1])

    monkeypatch.setattr(Twitch, "_fetch_stream_update", fetch_stream_update)
    monkeypatch.setattr(Twitch, "_apply_stream_update", apply_stream_update)
    monkeypatch.setattr(Twitch, "_update_stream_campaigns", lambda self, s: None)
    monkeypatch.setattr(Twitch, "get_spade_url", lambda self, s: None)


def _twitch_moving_to_broadcast(monkeypatch, clock, broadcast_id, gap_seconds):
    """A Twitch whose next stream refresh shows a new broadcast."""
    reconciled = []
    _patch_refresh(
        monkeypatch,
        lambda self, streamer: clock.__setitem__(0, clock[0] + gap_seconds)
        or broadcast_id,
    )
    monkeypatch.setattr(
        Twitch, "reconcile_watch_streak", lambda self, s: reconciled.append(s)
    )
    monkeypatch.setattr(
        "TwitchChannelPointsMiner.classes.Twitch.time.time", lambda: clock[0]
    )
    twitch = Twitch.__new__(Twitch)
    twitch.category_campaign_eligibility = {}
    return twitch, reconciled


def _claimed_live_streamer(tmp_path, monkeypatch, clock):
    _pin_clock(monkeypatch, clock)
    cache = WatchStreakCache.load(tmp_path / "watch-streak.json", "viewer")
    streamer = make_streamer("channel")
    streamer.watch_streak_cache = cache
    _refresh_live_stream(streamer, "broadcast-1")
    streamer.set_online()
    streamer.stream.minute_watched = 15
    streamer.update_history("WATCH_STREAK", earned=450)
    return streamer, cache


def test_new_broadcast_without_an_offline_gets_fresh_streak_state(
    tmp_path, monkeypatch
):
    # The machine slept through A's end; when it wakes, B is live and the
    # miner never saw an offline. B must not inherit A's minutes or claim.
    clock = [2_000_000_000.0]
    streamer, cache = _claimed_live_streamer(tmp_path, monkeypatch, clock)
    seen_live_at = streamer.stream.live_seen_at
    twitch, reconciled = _twitch_moving_to_broadcast(
        monkeypatch, clock, "broadcast-2", gap_seconds=3 * 60 * 60
    )

    twitch.check_streamer_online(streamer)

    assert streamer.is_online is True
    assert streamer.stream.broadcast_id == "broadcast-2"
    assert streamer.stream.minute_watched == 0
    assert streamer.stream.watch_streak_missing is True
    assert cache.get("channel", "broadcast-1").ended_at == seen_live_at
    assert cache.get("channel", "broadcast-2").claimed is False
    # The milestone check is queued for the minute watcher's budget rather
    # than run here.
    assert reconciled == []
    assert streamer.stream.watch_streak_check_due is True


def test_quick_new_broadcast_without_an_offline_keeps_the_claim(tmp_path, monkeypatch):
    clock = [2_000_000_000.0]
    streamer, _ = _claimed_live_streamer(tmp_path, monkeypatch, clock)
    twitch, _ = _twitch_moving_to_broadcast(
        monkeypatch, clock, "broadcast-2", gap_seconds=5 * 60
    )

    twitch.check_streamer_online(streamer)

    assert streamer.stream.broadcast_id == "broadcast-2"
    assert streamer.stream.watch_streak_missing is False


def test_same_broadcast_refresh_keeps_streak_state(tmp_path, monkeypatch):
    clock = [2_000_000_000.0]
    streamer, _ = _claimed_live_streamer(tmp_path, monkeypatch, clock)
    twitch, reconciled = _twitch_moving_to_broadcast(
        monkeypatch, clock, "broadcast-1", gap_seconds=120
    )

    twitch.check_streamer_online(streamer)

    assert streamer.stream.minute_watched == 15
    assert streamer.stream.watch_streak_missing is False
    assert reconciled == []


def test_cap_does_not_give_up_a_streak_reset_for_a_new_broadcast(tmp_path, caplog):
    from TwitchChannelPointsMiner.classes.entities.Stream import Stream

    class ResetDuringMinutesRead(Stream):
        # Another thread starts the next broadcast between the broadcast
        # being snapshotted and the cap being checked.
        def watch_streak_minutes(self):
            minutes = super().watch_streak_minutes()
            self.broadcast_id = "broadcast-2"
            self.init_watch_streak()
            return minutes

    caplog.set_level("WARNING")
    streamer, _ = make_streak_streamer(tmp_path)
    streamer.stream = ResetDuringMinutesRead()
    streamer.stream.broadcast_id = "broadcast-1"
    streamer.stream.init_watch_streak()
    streamer.stream.minute_watched = 25
    streamer.is_online = True
    twitch = Twitch.__new__(Twitch)
    twitch.running = True

    twitch._reconcile_due_watch_streaks([streamer], max_minutes=20)

    assert streamer.stream.watch_streak_broadcast_id == "broadcast-2"
    assert streamer.stream.watch_streak_missing is True
    assert streamer.stream.watch_streak_missed_reported is False
    assert not [
        record
        for record in caplog.records
        if getattr(record, "event", None) is Events.WATCH_STREAK_FAILED
    ]


def test_queued_milestone_checks_skip_the_wait_but_keep_the_budget(tmp_path):
    first, _ = make_streak_streamer(tmp_path, username="first")
    second, _ = make_streak_streamer(tmp_path, username="second")
    calls = []
    for streamer in (first, second):
        streamer.is_online = True
        streamer.channel_id = f"{streamer.username}-id"
        # A new broadcast: nothing watched yet, check queued.
        streamer.stream.watch_streak_check_due = True

    def get_stream_live_status(channel_id):
        calls.append(channel_id)
        return SimpleNamespace(stream=None)

    twitch = Twitch.__new__(Twitch)
    twitch.running = True
    twitch.gql = SimpleNamespace(get_stream_live_status=get_stream_live_status)

    twitch._reconcile_due_watch_streaks([first, second])
    assert calls == ["first-id"]
    assert first.stream.watch_streak_check_due is False
    twitch._reconcile_due_watch_streaks([first, second])
    assert calls == ["first-id", "second-id"]
    # Back to the usual wait for watched minutes.
    twitch._reconcile_due_watch_streaks([first, second])
    assert calls == ["first-id", "second-id"]


def test_confirming_a_streak_for_an_older_broadcast_changes_nothing():
    from TwitchChannelPointsMiner.classes.entities.Stream import Stream

    stream = Stream()
    stream.broadcast_id = "broadcast-2"

    assert stream.confirm_watch_streak_for("broadcast-1") is False
    assert stream.watch_streak_missing is True
    assert stream.confirm_watch_streak_for("broadcast-2") is True
    assert stream.watch_streak_missing is False


def test_legacy_cache_end_does_not_prove_a_continuation(tmp_path):
    # Written before ended_seen_live existed: ended_at was when the miner
    # noticed the offline, possibly long after the real end.
    start = 2_000_000_000.0
    path = tmp_path / "watch-streak.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "sessions": [
                    {
                        "account_name": "viewer",
                        "streamer_login": "channel",
                        "broadcast_id": "broadcast-1",
                        "started_at": start,
                        "claimed": True,
                        "claimed_at": start + 60,
                        "ended_at": start + 2700,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    cache = WatchStreakCache.load(path, "viewer")

    cache.ensure("channel", "broadcast-2", started_at=start + 2820)

    assert cache.get("channel", "broadcast-1").claimed is True
    assert cache.claimed_at_for_logical_stream("channel", "broadcast-2") is None


def test_seen_live_end_survives_a_restart(tmp_path):
    start = 2_000_000_000.0
    path = tmp_path / "watch-streak.json"
    cache = WatchStreakCache.load(path, "viewer")
    cache.ensure("channel", "broadcast-1", started_at=start)
    cache.mark_claimed("channel", "broadcast-1", claimed_at=start + 60)
    cache.mark_ended("channel", "broadcast-1", ended_at=start + 1000)

    restored = WatchStreakCache.load(path, "viewer")
    restored.ensure("channel", "broadcast-2", started_at=start + 1100)

    assert restored.get("channel", "broadcast-1").ended_seen_live is True
    assert restored.claimed_at_for_logical_stream("channel", "broadcast-2") == (
        start + 60
    )


def test_offline_without_a_live_refresh_does_not_prove_a_continuation(
    tmp_path, monkeypatch
):
    clock = [2_000_000_000.0]
    _pin_clock(monkeypatch, clock)
    cache = WatchStreakCache.load(tmp_path / "watch-streak.json", "viewer")
    streamer = make_streamer("channel")
    streamer.watch_streak_cache = cache
    streamer.stream.broadcast_id = "broadcast-1"
    streamer.set_online()
    streamer.update_history("WATCH_STREAK", earned=450)
    clock[0] += 600
    # No stream refresh: the offline time is only when the miner noticed.
    streamer.set_offline()
    clock[0] += 120
    streamer.stream.broadcast_id = "broadcast-2"
    streamer.set_online()

    assert cache.get("channel", "broadcast-1").ended_seen_live is False
    assert streamer.stream.watch_streak_missing is True


def test_mid_stream_reconcile_reaches_every_due_channel(tmp_path, monkeypatch):
    # Ten due channels, one lookup per 20-second cycle and a 3-minute
    # cooldown: a fixed scan order would keep rechecking the first nine.
    clock = [2_000_000_000.0]
    monkeypatch.setattr(
        "TwitchChannelPointsMiner.classes.Twitch.time.time", lambda: clock[0]
    )
    streamers = []
    for index in range(10):
        streamer, _ = make_streak_streamer(tmp_path, username=f"channel{index}")
        streamer.is_online = True
        streamer.channel_id = f"channel{index}-id"
        streamer.stream.minute_watched = WATCH_STREAK_RECONCILE_AFTER_MINUTES
        streamers.append(streamer)
    calls = []

    def get_stream_live_status(channel_id):
        calls.append(channel_id)
        return SimpleNamespace(stream=None)

    twitch = Twitch.__new__(Twitch)
    twitch.running = True
    twitch.gql = SimpleNamespace(get_stream_live_status=get_stream_live_status)

    for _ in range(30):
        twitch._reconcile_due_watch_streaks(streamers)
        clock[0] += 20

    assert {f"channel{index}-id" for index in range(10)} <= set(calls)


class _RefreshBetweenReads:
    """A stream another thread refreshes right after its ID is read alone."""

    def __init__(self, stream, on_id_read):
        object.__setattr__(self, "_stream", stream)
        object.__setattr__(self, "_on_id_read", on_id_read)

    def __getattr__(self, name):
        value = getattr(self._stream, name)
        if name == "broadcast_id" and self._on_id_read is not None:
            on_id_read = self._on_id_read
            object.__setattr__(self, "_on_id_read", None)
            on_id_read()
        return value

    def __setattr__(self, name, value):
        setattr(self._stream, name, value)


def test_previous_broadcast_snapshot_is_one_consistent_read(tmp_path, monkeypatch):
    # The websocket thread refreshes the stream to B (an hour after A was last
    # seen live) between this thread's read of A's ID and of its last-seen
    # time. A's end must still be A's own last-seen time.
    clock = [2_000_000_000.0]
    streamer, cache = _claimed_live_streamer(tmp_path, monkeypatch, clock)
    seen_live_at = streamer.stream.live_seen_at
    real_stream = streamer.stream

    def other_thread_refresh():
        if real_stream.broadcast_id == "broadcast-1":
            clock[0] += 60 * 60
            _refresh_live_stream(streamer, "broadcast-2")

    streamer.stream = _RefreshBetweenReads(real_stream, other_thread_refresh)
    twitch, _ = _twitch_moving_to_broadcast(
        monkeypatch, clock, "broadcast-2", gap_seconds=60 * 60
    )

    twitch.check_streamer_online(streamer)

    assert cache.get("channel", "broadcast-1").ended_at == seen_live_at
    assert real_stream.watch_streak_missing is True


def test_offline_snapshot_is_one_consistent_read(tmp_path, monkeypatch):
    # A refresh on another thread applies B (an hour after A was last seen
    # live) between set_offline()'s read of A's ID and of its last-seen time.
    clock = [2_000_000_000.0]
    streamer, cache = _claimed_live_streamer(tmp_path, monkeypatch, clock)
    seen_live_at = streamer.stream.live_seen_at
    real_stream = streamer.stream

    def other_thread_refresh():
        if real_stream.broadcast_id == "broadcast-1":
            clock[0] += 60 * 60
            _refresh_live_stream(streamer, "broadcast-2")

    streamer.stream = _RefreshBetweenReads(real_stream, other_thread_refresh)

    streamer.set_offline()

    assert cache.get("channel", "broadcast-1").ended_at == seen_live_at


def test_a_reset_during_a_counter_step_does_not_carry_the_step_over(monkeypatch):
    # The websocket thread starts a new broadcast while the minute watcher is
    # measuring the previous broadcast's step: the new count starts at zero.
    import threading

    from TwitchChannelPointsMiner.classes.entities import Stream as stream_module

    stream = stream_module.Stream()
    clock = [2_000_000_000.0]
    monkeypatch.setattr(stream_module.time, "time", lambda: clock[0])
    monkeypatch.setattr(stream_module.time, "monotonic", lambda: clock[0])
    stream.update_minute_watched()
    clock[0] += 60
    measuring = threading.Event()
    reset_done = threading.Event()

    def round_during_step(value, digits):
        # The step is measured; give the reset thread its chance before the
        # step is added.
        measuring.set()
        reset_done.wait(0.5)
        return round(value, digits)

    monkeypatch.setattr(stream_module, "round", round_during_step, raising=False)
    watcher = threading.Thread(target=stream.update_minute_watched)
    watcher.start()
    measuring.wait(1)
    resetter = threading.Thread(
        target=lambda: (stream.init_watch_streak(), reset_done.set())
    )
    resetter.start()
    watcher.join(2)
    resetter.join(2)

    assert stream.minute_watched == 0


def test_cap_counts_slot_time_whose_posts_failed(tmp_path, monkeypatch):
    # Minute-watched posts never succeed, so the credited count stays at
    # zero; the channel still holds its slot, and the cap must let it go.
    from TwitchChannelPointsMiner.classes.entities import Stream as stream_module

    clock = [2_000_000_000.0]
    monkeypatch.setattr(stream_module.time, "time", lambda: clock[0])
    monkeypatch.setattr(stream_module.time, "monotonic", lambda: clock[0])
    streamer, _ = make_streak_streamer(tmp_path)
    streamer.is_online = True
    for _ in range(int(21 * 60 / 20)):
        streamer.stream.hold_watch_slot()
        clock[0] += 20
    streamer.stream.hold_watch_slot()
    twitch = Twitch.__new__(Twitch)
    twitch.running = True

    twitch._reconcile_due_watch_streaks([streamer], max_minutes=20)

    assert streamer.stream.minute_watched == 0
    assert streamer.stream.watch_streak_missing is False


def test_slot_time_counts_the_last_cycle_and_skips_time_out_of_a_slot(monkeypatch):
    from TwitchChannelPointsMiner.classes.entities import Stream as stream_module

    clock = [2_000_000_000.0]
    monkeypatch.setattr(stream_module.time, "time", lambda: clock[0])
    monkeypatch.setattr(stream_module.time, "monotonic", lambda: clock[0])
    stream = stream_module.Stream()
    stream.hold_watch_slot()
    clock[0] += 20
    stream.pause_minute_watched()
    clock[0] += 600
    stream.hold_watch_slot()
    clock[0] += 20
    stream.hold_watch_slot()

    assert stream.watch_slot_minutes == pytest.approx(40 / 60, abs=1e-4)


def test_gap_just_under_thirty_minutes_is_not_trusted_across_clocks(tmp_path):
    # Both ends can be this machine's readings, with a clock correction in
    # between: two minutes fast at the end and two minutes slow at the start
    # turn a real 30-minute gap into 26 measured minutes.
    start = 2_000_000_000.0
    cache = WatchStreakCache.load(tmp_path / "watch-streak.json", "viewer")
    cache.ensure("channel", "broadcast-1", started_at=start)
    cache.mark_claimed("channel", "broadcast-1", claimed_at=start + 60)
    cache.mark_ended("channel", "broadcast-1", ended_at=start + 1000)

    assert (
        cache.claimed_at_for_logical_stream(
            "channel", "broadcast-2", started_at=start + 1000 + 26 * 60
        )
        is None
    )
    assert cache.claimed_at_for_logical_stream(
        "channel", "broadcast-2", started_at=start + 1000 + 25 * 60
    ) == (start + 60)


def test_slot_time_counts_slow_cycles_in_full(monkeypatch):
    # Slow refreshes stretch each cycle to five minutes; the channel held the
    # slot for all twenty.
    from TwitchChannelPointsMiner.classes.entities import Stream as stream_module

    clock = [2_000_000_000.0]
    monkeypatch.setattr(stream_module.time, "time", lambda: clock[0])
    monkeypatch.setattr(stream_module.time, "monotonic", lambda: clock[0])
    stream = stream_module.Stream()
    stream.hold_watch_slot()
    for _ in range(4):
        clock[0] += 5 * 60
        stream.hold_watch_slot()

    assert stream.watch_slot_minutes == pytest.approx(20, abs=1e-3)
    assert stream.watch_streak_minutes() == pytest.approx(20, abs=1e-3)


def test_award_credit_belongs_to_the_tracked_broadcast():
    from TwitchChannelPointsMiner.classes.entities.Stream import Stream

    stream = Stream()
    stream.broadcast_id = "broadcast-1"
    stream.init_watch_streak()
    # A refresh shows B before the transition: the award is still A's.
    stream.broadcast_id = "broadcast-2"

    assert stream.credit_watch_streak() == "broadcast-1"
    assert stream.watch_streak_missing is False

    stream.init_watch_streak()
    assert stream.credit_watch_streak() == "broadcast-2"


def test_a_slower_overlapping_check_does_not_reset_the_new_broadcast(
    tmp_path, monkeypatch
):
    # The minute watcher and the websocket thread both took their snapshot
    # while A was live and both fetch B. The faster one runs the A-to-B
    # transition and B starts counting; the slower one must leave B alone.
    clock = [2_000_000_000.0]
    streamer, _ = _claimed_live_streamer(tmp_path, monkeypatch, clock)
    twitch, _ = _twitch_moving_to_broadcast(
        monkeypatch, clock, "broadcast-2", gap_seconds=60 * 60
    )
    depth = []

    def overlapping_fetch(self, streamer):
        depth.append(1)
        if len(depth) == 1:
            # The faster check runs start to finish inside this fetch.
            twitch.check_streamer_online(streamer)
            streamer.stream.minute_watched = 2
        else:
            clock[0] += 60 * 60
        return "broadcast-2"

    _patch_refresh(monkeypatch, overlapping_fetch)

    twitch.check_streamer_online(streamer)

    assert streamer.stream.broadcast_id == "broadcast-2"
    assert streamer.stream.minute_watched == 2


def test_streak_only_window_end_gets_bounded_final_checks(tmp_path, monkeypatch):
    # streak_only=5: the usual recheck waits for five watched minutes, which
    # is exactly when the window closes. The window's last minutes still get
    # milestone checks, a bounded number of answered ones.
    streamer, _ = make_streak_streamer(tmp_path)
    streamer.settings.streak_only = 5
    streamer.is_online = True
    streamer.stream.minute_watched = 5
    clock = [2_000_000_000.0]
    monkeypatch.setattr(
        "TwitchChannelPointsMiner.classes.Twitch.time.time", lambda: clock[0]
    )
    live_stream = SimpleNamespace(
        id="broadcast-1", created_at=datetime(2026, 10, 26, 17, 45, 7)
    )
    calls = []
    twitch = Twitch.__new__(Twitch)
    twitch.running = True
    twitch.gql = SimpleNamespace(
        get_stream_live_status=lambda channel_id: calls.append("live")
        or SimpleNamespace(stream=live_stream),
        get_reward_list=lambda channel_id: SimpleNamespace(watch_streak_milestone=None),
    )

    for _ in range(5):
        twitch._reconcile_due_watch_streaks([streamer], max_minutes=20)
        clock[0] += 10 * 60

    # Three answered final checks, in case Twitch was still processing the
    # window's last minutes at the first; then no more.
    assert calls == ["live", "live", "live"]


def test_failed_final_streak_only_check_is_retried(tmp_path, monkeypatch):
    streamer, _ = make_streak_streamer(tmp_path)
    streamer.settings.streak_only = 5
    streamer.is_online = True
    streamer.stream.minute_watched = 5
    clock = [2_000_000_000.0]
    monkeypatch.setattr(
        "TwitchChannelPointsMiner.classes.Twitch.time.time", lambda: clock[0]
    )
    calls = []

    def get_stream_live_status(channel_id):
        calls.append("live")
        if len(calls) == 1:
            raise RetryError("WithIsStreamLiveQuery", [])
        return SimpleNamespace(stream=None)

    twitch = Twitch.__new__(Twitch)
    twitch.running = True
    twitch.gql = SimpleNamespace(get_stream_live_status=get_stream_live_status)

    twitch._reconcile_due_watch_streaks([streamer], max_minutes=20)
    # Retried once the cooldown has passed, not every cycle.
    clock[0] += 20
    twitch._reconcile_due_watch_streaks([streamer], max_minutes=20)
    clock[0] += 10 * 60
    twitch._reconcile_due_watch_streaks([streamer], max_minutes=20)

    assert calls == ["live", "live"]


def test_stream_refresh_still_applies_after_the_clock_steps_back():
    from TwitchChannelPointsMiner.classes.entities.Stream import Stream

    stream = Stream()
    kwargs = dict(title="title", game={}, tags=[], viewers_count=1)
    stream.update("broadcast-1", seen_live_at=2_000_003_600, **kwargs)

    # The wall clock was an hour fast and got corrected.
    stream.update("broadcast-1", seen_live_at=2_000_000_000, **kwargs)
    assert stream.live_snapshot() == ("broadcast-1", 2_000_000_000)


def _held_by_another_thread(username, which="state"):
    """Whether another thread holds the channel's state (or refresh) lock
    right now."""
    from TwitchChannelPointsMiner.classes.entities.Streamer import (
        streamer_refresh_lock,
        streamer_state_lock,
    )

    lock = (streamer_state_lock if which == "state" else streamer_refresh_lock)(
        username
    )
    result = []

    def probe():
        acquired = lock.acquire(blocking=False)
        if acquired:
            lock.release()
        result.append(acquired)

    thread = threading.Thread(target=probe)
    thread.start()
    thread.join(timeout=5)
    assert result, "probe thread did not finish"
    return result[0] is False


def test_refresh_requests_hold_the_refresh_lock_but_not_the_state_lock(
    monkeypatch,
):
    # Refreshes from the main loop, the minute watcher and the websockets
    # must not overlap: overlapping replies could apply in another order
    # than Twitch answered them. The websocket handlers take only the state
    # lock, so it must be free while Twitch answers.
    streamer = make_streamer("channel")
    streamer.settings.claim_drops = False
    twitch = Twitch.__new__(Twitch)
    twitch.twitch_login = SimpleNamespace(get_user_id=lambda: "viewer-id")
    held = []

    def get_stream_info(self, target):
        held.append(
            (
                _held_by_another_thread("channel", "refresh"),
                _held_by_another_thread("channel"),
            )
        )
        return {
            "stream": {"id": "broadcast-1", "tags": [], "viewersCount": 1},
            "broadcastSettings": {"title": "title", "game": {}},
        }

    monkeypatch.setattr(Twitch, "get_stream_info", get_stream_info)

    twitch.update_stream(streamer)

    assert held == [(True, False)]
    assert streamer.stream.broadcast_id == "broadcast-1"
    assert not _held_by_another_thread("channel", "refresh")


def test_missed_offline_transition_holds_the_channel_state_lock(tmp_path, monkeypatch):
    # A websocket stream-down for B must not land between the refresh that
    # found B and the synthetic offline/online pair, which would put the
    # ended broadcast back online.
    clock = [2_000_000_000.0]
    streamer, _ = _claimed_live_streamer(tmp_path, monkeypatch, clock)
    twitch, _ = _twitch_moving_to_broadcast(
        monkeypatch, clock, "broadcast-2", gap_seconds=60 * 60
    )
    held = []
    set_online = Streamer.set_online

    def recording_set_online(self, *args, **kwargs):
        held.append(_held_by_another_thread("channel"))
        return set_online(self, *args, **kwargs)

    monkeypatch.setattr(Streamer, "set_online", recording_set_online)

    twitch.check_streamer_online(streamer)

    assert streamer.stream.broadcast_id == "broadcast-2"
    assert held == [True]


def test_offline_reply_is_applied_under_the_channel_state_lock(monkeypatch):
    # Another thread's refresh can't show the stream live between this
    # thread's offline reply and its set_offline().
    from TwitchChannelPointsMiner.classes.Exceptions import (
        StreamerIsOfflineException,
    )

    streamer = make_streamer("channel")
    streamer.is_online = True
    twitch = Twitch.__new__(Twitch)
    held = []

    def offline_fetch(self, target):
        raise StreamerIsOfflineException

    set_offline = Streamer.set_offline

    def recording_set_offline(self, *args, **kwargs):
        held.append(_held_by_another_thread("channel"))
        return set_offline(self, *args, **kwargs)

    monkeypatch.setattr(Twitch, "_fetch_stream_update", offline_fetch)
    monkeypatch.setattr(Streamer, "set_offline", recording_set_offline)

    twitch.check_streamer_online(streamer)

    assert streamer.is_online is False
    assert held == [True]


def test_a_refresh_waits_for_another_threads_refresh_of_the_same_channel(
    monkeypatch,
):
    # The first refresh is waiting on Twitch when a second thread starts
    # one. The second must not send its request until the first is applied.
    streamer = make_streamer("channel")
    streamer.settings.claim_drops = False
    twitch = Twitch.__new__(Twitch)
    twitch.twitch_login = SimpleNamespace(get_user_id=lambda: "viewer-id")
    first_inside = threading.Event()
    release_first = threading.Event()
    requests_sent = []

    def get_stream_info(self, target):
        requests_sent.append(threading.current_thread().name)
        if threading.current_thread().name == "first":
            first_inside.set()
            assert release_first.wait(timeout=5)
        return {
            "stream": {"id": "broadcast-1", "tags": [], "viewersCount": 1},
            "broadcastSettings": {"title": "title", "game": {}},
        }

    monkeypatch.setattr(Twitch, "get_stream_info", get_stream_info)
    first = threading.Thread(
        target=twitch.update_stream, args=(streamer,), name="first"
    )
    second = threading.Thread(
        target=twitch.update_stream, args=(streamer,), name="second"
    )
    first.start()
    assert first_inside.wait(timeout=5)
    second.start()
    # The second thread is blocked on the lock, not inside the request.
    assert _held_by_another_thread("channel", "refresh")
    assert requests_sent == ["first"]
    release_first.set()
    first.join(timeout=5)
    second.join(timeout=5)

    assert not first.is_alive() and not second.is_alive()
    # The first reply was applied, so the second found nothing to refresh.
    assert requests_sent == ["first"]


def test_slow_check_of_the_old_broadcast_does_not_mark_the_new_one_checked(
    tmp_path,
):
    # A's check is still waiting on Twitch when the stream moves to B and B's
    # state is reset. A's answer must not count as B's final check.
    streamer, _ = make_streak_streamer(tmp_path)
    streamer.settings.streak_only = 5
    streamer.stream.init_watch_streak()
    streamer.stream.minute_watched = 5
    live_stream = SimpleNamespace(
        id="broadcast-1", created_at=datetime(2026, 10, 26, 17, 45, 7)
    )
    twitch = twitch_with_streak_responses(live_stream, None)

    def get_reward_list(channel_id):
        streamer.stream.broadcast_id = "broadcast-2"
        streamer.stream.init_watch_streak()
        return SimpleNamespace(watch_streak_milestone=None)

    twitch.gql.get_reward_list = get_reward_list

    twitch.reconcile_watch_streak(streamer)

    assert streamer.stream.watch_streak_broadcast_id == "broadcast-2"
    assert streamer.stream.watch_streak_final_checks == 0


def test_slot_time_ignores_a_wall_clock_jump_forward(monkeypatch):
    # The host clock is corrected an hour forward between two cycles that
    # are really 20 seconds apart.
    from TwitchChannelPointsMiner.classes.entities import Stream as stream_module

    wall = [2_000_000_000.0]
    steady = [1_000.0]
    monkeypatch.setattr(stream_module.time, "time", lambda: wall[0])
    monkeypatch.setattr(stream_module.time, "monotonic", lambda: steady[0])
    stream = stream_module.Stream()
    stream.hold_watch_slot()
    wall[0] += 60 * 60 + 20
    steady[0] += 20
    stream.hold_watch_slot()

    assert stream.watch_slot_minutes == pytest.approx(20 / 60, abs=1e-4)


class _ResetOnMinutesRead(_RefreshBetweenReads):
    """A stream reset for the next broadcast right after minutes are read."""

    def __getattr__(self, name):
        value = getattr(self._stream, name)
        if name == "minute_watched" and self._on_id_read is not None:
            on_read = self._on_id_read
            object.__setattr__(self, "_on_id_read", None)
            on_read()
        return value


def test_check_pairs_minutes_with_the_broadcast_they_belong_to(tmp_path):
    # A's five watched minutes are read, then the stream moves to B before
    # the check reads which broadcast it is about. A's minutes must not make
    # the check count as B's final one.
    streamer, _ = make_streak_streamer(tmp_path)
    streamer.settings.streak_only = 5
    real_stream = streamer.stream
    real_stream.init_watch_streak()
    real_stream.minute_watched = 5

    def move_to_next_broadcast():
        real_stream.broadcast_id = "broadcast-2"
        real_stream.init_watch_streak()

    streamer.stream = _ResetOnMinutesRead(real_stream, move_to_next_broadcast)
    live_stream = SimpleNamespace(
        id="broadcast-2", created_at=datetime(2026, 10, 26, 17, 45, 7)
    )
    twitch = twitch_with_streak_responses(live_stream, None)

    twitch.reconcile_watch_streak(streamer)

    assert real_stream.watch_streak_final_checks == 0


def _stream_info(broadcast_id):
    return {
        "stream": {"id": broadcast_id, "tags": [], "viewersCount": 1},
        "broadcastSettings": {"title": "title", "game": {}},
    }


def _stream_down(channel_id, server_time):
    return json.dumps(
        {
            "type": "MESSAGE",
            "data": {
                "topic": f"video-playback-by-id.{channel_id}",
                "message": json.dumps(
                    {"type": "stream-down", "server_time": server_time}
                ),
            },
        }
    )


def _run_with_timeout(target, *args):
    """Run target in a thread; return whether it finished within 5 s."""
    thread = threading.Thread(target=target, args=args)
    thread.start()
    thread.join(timeout=5)
    return not thread.is_alive()


def _twitch_with_a_slow_stream_info(monkeypatch, broadcast_id):
    """A Twitch whose stream-info request waits until released."""
    inside = threading.Event()
    release = threading.Event()

    def get_stream_info(self, target):
        inside.set()
        assert release.wait(timeout=5)
        return _stream_info(broadcast_id)

    monkeypatch.setattr(Twitch, "get_stream_info", get_stream_info)
    monkeypatch.setattr(Twitch, "get_spade_url", lambda self, s: None)
    reconciled = []
    monkeypatch.setattr(
        Twitch, "reconcile_watch_streak", lambda self, s: reconciled.append(s)
    )
    twitch = Twitch.__new__(Twitch)
    twitch.twitch_login = SimpleNamespace(get_user_id=lambda: "viewer-id")
    twitch.category_campaign_eligibility = {}
    return twitch, inside, release, reconciled


def _websocket_for(streamer):
    return SimpleNamespace(
        index=0,
        streamers=[streamer],
        twitch=SimpleNamespace(),
        events_predictions={},
        last_message_timestamp=None,
        last_message_type_channel=None,
    )


def test_stream_down_during_a_refresh_request_is_not_held_up_and_wins(
    monkeypatch,
):
    # The refresh's request went out while B was live and its reply comes
    # back after B's stream-down. The stream-down must not wait for Twitch,
    # and the stale reply must not put B back online.
    from TwitchChannelPointsMiner.classes.WebSocketsPool import WebSocketsPool

    streamer = make_streamer("slow-refresh")
    streamer.channel_id = "41"
    streamer.settings.claim_drops = False
    _refresh_live_stream(streamer, "broadcast-1")
    streamer.set_online()
    streamer.online_at -= 60 * 60
    streamer.stream.request_refresh()
    twitch, inside, release, _ = _twitch_with_a_slow_stream_info(
        monkeypatch, "broadcast-1"
    )
    refresh = threading.Thread(target=twitch.check_streamer_online, args=(streamer,))
    refresh.start()
    assert inside.wait(timeout=5)

    handled = _run_with_timeout(
        WebSocketsPool.on_message,
        _websocket_for(streamer),
        _stream_down("41", time.time()),
    )
    awarded = _run_with_timeout(streamer.update_history, "WATCH", 10)
    release.set()
    refresh.join(timeout=5)

    assert handled and awarded
    assert not refresh.is_alive()
    assert streamer.is_online is False
    # The dropped reply leaves the next online check to ask Twitch again.
    assert streamer.stream.update_required() is True


def test_stream_down_while_going_online_keeps_the_streamer_offline(monkeypatch):
    # The streamer is offline and a refresh is finding it live when the
    # broadcast ends. The handler ignores a stream-down for an offline
    # streamer, so the refresh itself must notice it and stay offline.
    from TwitchChannelPointsMiner.classes.WebSocketsPool import WebSocketsPool

    streamer = make_streamer("going-online")
    streamer.channel_id = "42"
    streamer.settings.claim_drops = False
    twitch, inside, release, reconciled = _twitch_with_a_slow_stream_info(
        monkeypatch, "broadcast-1"
    )
    refresh = threading.Thread(target=twitch.check_streamer_online, args=(streamer,))
    refresh.start()
    assert inside.wait(timeout=5)

    assert _run_with_timeout(
        WebSocketsPool.on_message,
        _websocket_for(streamer),
        _stream_down("42", time.time()),
    )
    release.set()
    refresh.join(timeout=5)

    assert not refresh.is_alive()
    assert streamer.is_online is False
    assert reconciled == []
    assert streamer.stream.update_required() is True


def test_non_blocking_online_check_skips_a_channel_being_refreshed(monkeypatch):
    # A websocket viewcount must not wait behind another thread's refresh.
    streamer = make_streamer("busy-channel")
    twitch, inside, release, _ = _twitch_with_a_slow_stream_info(
        monkeypatch, "broadcast-1"
    )
    streamer.settings.claim_drops = False
    refresh = threading.Thread(target=twitch.check_streamer_online, args=(streamer,))
    refresh.start()
    assert inside.wait(timeout=5)
    fetches = []
    monkeypatch.setattr(
        Twitch, "_fetch_stream_update", lambda self, s: fetches.append(s)
    )

    skipped = _run_with_timeout(twitch.check_streamer_online, streamer, False)
    release.set()
    refresh.join(timeout=5)

    assert skipped and not refresh.is_alive()
    assert fetches == []


def test_viewcount_online_check_does_not_hold_up_the_socket():
    # The check makes Twitch requests; the socket's next messages must not
    # wait for them, and it must not wait for another thread's refresh.
    from TwitchChannelPointsMiner.classes.WebSocketsPool import WebSocketsPool

    streamer = make_streamer("viewcount-channel")
    streamer.channel_id = "43"
    started = threading.Event()
    release = threading.Event()
    calls = []

    def slow_check(target, **kwargs):
        calls.append(kwargs)
        started.set()
        assert release.wait(timeout=5)

    ws = _websocket_for(streamer)
    ws.twitch = SimpleNamespace(check_streamer_online=slow_check)
    message = json.dumps(
        {
            "type": "MESSAGE",
            "data": {
                "topic": "video-playback-by-id.43",
                "message": json.dumps({"type": "viewcount", "server_time": 1.0}),
            },
        }
    )

    try:
        assert _run_with_timeout(WebSocketsPool.on_message, ws, message)
        assert started.wait(timeout=5)
    finally:
        release.set()

    assert calls == [{"blocking": False}]


def test_milestone_check_stays_on_its_broadcast_across_a_refresh(tmp_path, monkeypatch):
    # The check snapshots A's state; before its requests go out, another
    # thread's refresh moves the stream to B and runs the transition. Twitch
    # then shows B, so the check must not confirm B with A's bookkeeping.
    streamer, _ = make_streak_streamer(tmp_path)
    streamer.stream.init_watch_streak()
    live_stream = SimpleNamespace(
        id="broadcast-2", created_at=datetime(2026, 10, 26, 17, 45, 7)
    )
    milestone = SimpleNamespace(
        achievement_timestamp=datetime(2026, 10, 26, 17, 50, 0), expires_at=None
    )
    twitch = twitch_with_streak_responses(live_stream, milestone)
    stream_class = type(streamer.stream)
    snapshot = stream_class.watch_streak_check_snapshot

    def snapshot_then_refresh(stream):
        result = snapshot(stream)
        stream.broadcast_id = "broadcast-2"
        stream.init_watch_streak()
        return result

    monkeypatch.setattr(
        stream_class, "watch_streak_check_snapshot", snapshot_then_refresh
    )

    assert twitch.reconcile_watch_streak(streamer) is False
    assert streamer.stream.watch_streak_missing is True


def test_award_just_after_a_new_broadcast_came_online_stays_with_the_old_one(
    tmp_path, monkeypatch
):
    # The host clock is a minute behind Twitch's: A's late award, sent
    # before the miner found B, carries a time a minute after B's online
    # time. Crediting B would stop pursuing B's streak; crediting A only
    # costs a milestone check if it was B's after all.
    clock = [2_000_000_000.0]
    streamer, cache = _streamer_moved_to_a_new_broadcast(tmp_path, monkeypatch, clock)

    streamer.update_history("WATCH_STREAK", earned=450, awarded_at=clock[0] + 60)

    assert cache.get("channel", "broadcast-1").claimed is True
    assert cache.get("channel", "broadcast-2").claimed is False
    assert streamer.stream.watch_streak_missing is True


def test_award_just_after_the_first_broadcast_came_online_claims_it(
    tmp_path, monkeypatch
):
    # No earlier broadcast is known, so there is nothing else it can be for.
    clock = [2_000_000_000.0]
    _pin_clock(monkeypatch, clock)
    cache = WatchStreakCache.load(tmp_path / "watch-streak.json", "viewer")
    streamer = make_streamer("channel")
    streamer.watch_streak_cache = cache
    _refresh_live_stream(streamer, "broadcast-1")
    streamer.set_online()

    streamer.update_history("WATCH_STREAK", earned=450, awarded_at=clock[0] + 30)

    assert cache.get("channel", "broadcast-1").claimed is True
    assert streamer.stream.watch_streak_missing is False


def test_award_processed_before_a_missed_transition_is_rechecked(tmp_path, monkeypatch):
    # B started on Twitch before the miner's refresh found it, and B's award
    # was processed first, so it went to A. The transition then resets B as
    # pending, and the milestone check it queues confirms B from Twitch.
    clock = [2_000_000_000.0]
    _pin_clock(monkeypatch, clock)
    cache = WatchStreakCache.load(tmp_path / "watch-streak.json", "viewer")
    streamer = make_streamer("channel")
    streamer.channel_id = "channel-1"
    streamer.settings.watch_streak = True
    streamer.watch_streak_cache = cache
    _refresh_live_stream(streamer, "broadcast-1")
    streamer.set_online()
    clock[0] += 3 * 60 * 60
    streamer.update_history("WATCH_STREAK", earned=450, awarded_at=clock[0])
    twitch, _ = _twitch_moving_to_broadcast(
        monkeypatch, clock, "broadcast-2", gap_seconds=60
    )

    twitch.check_streamer_online(streamer)

    assert streamer.stream.broadcast_id == "broadcast-2"
    assert streamer.stream.watch_streak_missing is True
    assert streamer.stream.watch_streak_check_due is True
    # Twitch: B started before the award, and the milestone is B's.
    started = datetime.fromtimestamp(clock[0] - 10 * 60, timezone.utc)
    milestone = SimpleNamespace(
        achievement_timestamp=datetime.fromtimestamp(
            clock[0] - 60, timezone.utc
        ).replace(tzinfo=None),
        expires_at=None,
    )
    checker = twitch_with_streak_responses(
        SimpleNamespace(id="broadcast-2", created_at=started.replace(tzinfo=None)),
        milestone,
    )
    monkeypatch.setattr(Twitch, "reconcile_watch_streak", RECONCILE)

    assert checker.reconcile_watch_streak(streamer) is True
    assert streamer.stream.watch_streak_missing is False


def test_same_broadcast_back_online_keeps_its_cap_and_claim_state(
    tmp_path, monkeypatch
):
    # A brief stream-down (or a refresh blip) on the same broadcast ID must
    # not restart watch_streak_max_minutes for that broadcast.
    clock = [2_000_000_000.0]
    _pin_clock(monkeypatch, clock)
    cache = WatchStreakCache.load(tmp_path / "watch-streak.json", "viewer")
    streamer = make_streamer("channel")
    streamer.watch_streak_cache = cache
    _refresh_live_stream(streamer, "broadcast-1")
    streamer.set_online()
    streamer.stream.minute_watched = 12
    streamer.stream.watch_slot_minutes = 14
    streamer.stream.watch_streak_final_checks = 2

    clock[0] += 60
    streamer.set_offline()
    assert cache.get("channel", "broadcast-1").ended_at is not None
    clock[0] += 90
    _refresh_live_stream(streamer, "broadcast-1")
    streamer.set_online()

    assert streamer.stream.minute_watched == 12
    assert streamer.stream.watch_slot_minutes == 14
    assert streamer.stream.watch_streak_final_checks == 2
    assert streamer.stream.watch_streak_missing is True
    assert cache.get("channel", "broadcast-1").ended_at is None


def test_new_broadcast_after_an_offline_still_gets_fresh_state(tmp_path, monkeypatch):
    clock = [2_000_000_000.0]
    _pin_clock(monkeypatch, clock)
    streamer = make_streamer("channel")
    _refresh_live_stream(streamer, "broadcast-1")
    streamer.set_online()
    streamer.stream.minute_watched = 12
    streamer.set_offline()
    clock[0] += 60 * 60
    _refresh_live_stream(streamer, "broadcast-2")
    streamer.set_online()

    assert streamer.stream.minute_watched == 0
    assert streamer.stream.watch_streak_broadcast_id == "broadcast-2"


def test_reopened_session_is_saved(tmp_path):
    path = tmp_path / "watch-streak.json"
    cache = WatchStreakCache.load(path, "viewer")
    now = time.time()
    cache.ensure("channel", "broadcast-1", started_at=now - 600)
    cache.mark_ended("channel", "broadcast-1", ended_at=now - 60)

    cache.reopen("channel", "broadcast-1")

    reloaded = WatchStreakCache.load(path, "viewer")
    assert reloaded.get("channel", "broadcast-1").ended_at is None


def test_stream_down_while_the_campaigns_load_keeps_the_streamer_offline(
    monkeypatch,
):
    # The stream info said live; the broadcast ends while the campaigns for
    # it load, after that reply was applied but before going online.
    from TwitchChannelPointsMiner.classes.WebSocketsPool import WebSocketsPool

    streamer = make_streamer("campaigns-channel")
    streamer.channel_id = "44"
    monkeypatch.setattr(
        Twitch, "get_stream_info", lambda self, s: _stream_info("broadcast-1")
    )
    monkeypatch.setattr(Twitch, "get_spade_url", lambda self, s: None)

    def campaigns_while_it_ends(self, target):
        WebSocketsPool.on_message(
            _websocket_for(target), _stream_down("44", time.time())
        )

    monkeypatch.setattr(Twitch, "_update_stream_campaigns", campaigns_while_it_ends)
    reconciled = []
    monkeypatch.setattr(
        Twitch, "reconcile_watch_streak", lambda self, s: reconciled.append(s)
    )
    twitch = Twitch.__new__(Twitch)
    twitch.twitch_login = SimpleNamespace(get_user_id=lambda: "viewer-id")
    twitch.category_campaign_eligibility = {}

    twitch.check_streamer_online(streamer)

    assert streamer.is_online is False
    assert reconciled == []
    assert streamer.stream.update_required() is True


def test_milestone_confirmation_goes_to_the_broadcast_the_state_belongs_to():
    # A refresh has applied B, and B's transition has not reset the state
    # yet: it is still A's, so a check of B must not clear it.
    from TwitchChannelPointsMiner.classes.entities.Stream import Stream

    stream = Stream()
    stream.broadcast_id = "broadcast-1"
    stream.init_watch_streak()
    stream.broadcast_id = "broadcast-2"

    assert stream.confirm_watch_streak_for("broadcast-2") is False
    assert stream.watch_streak_missing is True
    assert stream.confirm_watch_streak_for("broadcast-1") is True


def test_offline_time_does_not_count_when_the_same_broadcast_resumes(monkeypatch):
    # The channel goes offline mid-slot and comes back on the same broadcast
    # before the minute watcher's next cycle: the offline minutes are not
    # slot time, so they must not use up the cap.
    from TwitchChannelPointsMiner.classes.entities import Stream as stream_module

    clock = [2_000_000_000.0]
    monkeypatch.setattr(stream_module.time, "monotonic", lambda: clock[0])
    _pin_clock(monkeypatch, clock)
    streamer = make_streamer("channel")
    _refresh_live_stream(streamer, "broadcast-1")
    streamer.set_online()
    streamer.stream.hold_watch_slot()
    streamer.stream.update_minute_watched()
    clock[0] += 60
    streamer.stream.hold_watch_slot()
    streamer.stream.update_minute_watched()
    clock[0] += 30

    streamer.set_offline()
    clock[0] += 10 * 60
    _refresh_live_stream(streamer, "broadcast-1")
    streamer.set_online()

    assert streamer.stream.watch_streak_minutes() == pytest.approx(1.5, abs=1e-3)
    assert streamer.stream.minute_watched == pytest.approx(1.5, abs=1e-3)


def test_a_reply_in_flight_at_offline_does_not_count_offline_time(monkeypatch):
    # A minute-watched post is in flight when the stream goes offline; its
    # 204 arrives afterwards and restarts the counter. When the same
    # broadcast comes back, the offline minutes must still not count.
    from TwitchChannelPointsMiner.classes.entities import Stream as stream_module

    clock = [2_000_000_000.0]
    monkeypatch.setattr(stream_module.time, "monotonic", lambda: clock[0])
    _pin_clock(monkeypatch, clock)
    streamer = make_streamer("channel")
    _refresh_live_stream(streamer, "broadcast-1")
    streamer.set_online()
    streamer.stream.hold_watch_slot()
    streamer.stream.update_minute_watched()
    clock[0] += 30

    streamer.set_offline()
    streamer.stream.update_minute_watched()
    streamer.stream.hold_watch_slot()
    clock[0] += 10 * 60
    _refresh_live_stream(streamer, "broadcast-1")
    streamer.set_online()
    streamer.stream.hold_watch_slot()
    streamer.stream.update_minute_watched()

    assert streamer.stream.minute_watched == pytest.approx(0.5, abs=1e-3)
    assert streamer.stream.watch_streak_minutes() == pytest.approx(0.5, abs=1e-3)


def test_a_reply_in_flight_at_offline_and_a_cycle_while_offline_count_nothing(
    monkeypatch,
):
    # The in-flight 204 restarts the counter after the offline, and the next
    # watch cycle, with the channel still offline, pauses it: that pause must
    # not add the offline time either.
    from TwitchChannelPointsMiner.classes.entities import Stream as stream_module

    clock = [2_000_000_000.0]
    monkeypatch.setattr(stream_module.time, "monotonic", lambda: clock[0])
    _pin_clock(monkeypatch, clock)
    streamer = make_streamer("channel")
    _refresh_live_stream(streamer, "broadcast-1")
    streamer.set_online()
    streamer.stream.hold_watch_slot()
    streamer.stream.update_minute_watched()
    clock[0] += 30

    streamer.set_offline()
    streamer.stream.update_minute_watched()
    clock[0] += 20
    streamer.stream.pause_minute_watched()
    clock[0] += 10 * 60
    _refresh_live_stream(streamer, "broadcast-1")
    streamer.set_online()

    assert streamer.stream.minute_watched == pytest.approx(0.5, abs=1e-3)
    assert streamer.stream.watch_streak_minutes() == pytest.approx(0.5, abs=1e-3)


def _join_threads_named(prefix):
    for thread in threading.enumerate():
        if thread.name.startswith(prefix):
            thread.join(timeout=5)
            assert not thread.is_alive()


def test_stream_down_while_a_reply_is_applied_does_not_hold_up_the_socket(
    monkeypatch,
):
    # Another thread holds the state lock while it applies a refresh (which
    # saves the cache and joins chat). The stream-down returns at once and is
    # applied when that thread is done.
    from TwitchChannelPointsMiner.classes.entities.Streamer import (
        streamer_state_lock,
    )
    from TwitchChannelPointsMiner.classes.WebSocketsPool import WebSocketsPool

    streamer = make_streamer("busy-state")
    streamer.channel_id = "45"
    _refresh_live_stream(streamer, "broadcast-1")
    streamer.set_online()
    streamer.online_at -= 60 * 60
    holding = threading.Event()
    release = threading.Event()

    def hold():
        with streamer_state_lock("busy-state"):
            holding.set()
            assert release.wait(timeout=5)

    holder = threading.Thread(target=hold)
    holder.start()
    assert holding.wait(timeout=5)
    try:
        handled = _run_with_timeout(
            WebSocketsPool.on_message,
            _websocket_for(streamer),
            _stream_down("45", time.time()),
        )
        awarded = _run_with_timeout(
            streamer.update_history, "WATCH_STREAK", 450, 1, time.time()
        )
        assert streamer.is_online is True
        assert streamer.stream.watch_streak_missing is True
    finally:
        release.set()
        holder.join(timeout=5)
    _join_threads_named("stream-down-busy-state")
    _join_threads_named("watch-streak-award-busy-state")

    assert handled and awarded
    assert streamer.is_online is False
    assert streamer.stream.watch_streak_missing is False


def test_deferred_stream_down_yields_to_a_later_refresh_that_found_it_live():
    # The stream-down waits for the state lock; meanwhile a refresh sent
    # after it arrived finds the same broadcast live again. That answer is
    # newer, so the stream stays online.
    from TwitchChannelPointsMiner.classes.entities.Streamer import (
        streamer_state_lock,
    )
    from TwitchChannelPointsMiner.classes.WebSocketsPool import WebSocketsPool

    streamer = make_streamer("overtaken")
    streamer.channel_id = "46"
    _refresh_live_stream(streamer, "broadcast-1")
    streamer.set_online()
    streamer.online_at -= 60 * 60
    holding = threading.Event()
    delivered = threading.Event()

    def refresh_after_the_stream_down():
        with streamer_state_lock("overtaken"):
            holding.set()
            assert delivered.wait(timeout=5)
            streamer.stream.update(
                broadcast_id="broadcast-1",
                title="title",
                game={},
                tags=[],
                viewers_count=1,
                seen_live_at=time.time() + 1,
            )

    holder = threading.Thread(target=refresh_after_the_stream_down)
    holder.start()
    assert holding.wait(timeout=5)
    try:
        assert _run_with_timeout(
            WebSocketsPool.on_message,
            _websocket_for(streamer),
            _stream_down("46", time.time()),
        )
    finally:
        delivered.set()
        holder.join(timeout=5)
    _join_threads_named("stream-down-overtaken")

    assert streamer.is_online is True


def test_broadcast_still_live_after_a_restart_reopens_its_session(
    tmp_path, monkeypatch
):
    # The miner marked the broadcast offline, restarted, and finds it live:
    # its session must record the real end later, not the stale one.
    clock = [2_000_000_000.0]
    _pin_clock(monkeypatch, clock)
    path = tmp_path / "watch-streak.json"
    cache = WatchStreakCache.load(path, "viewer")
    streamer = make_streamer("channel")
    streamer.watch_streak_cache = cache
    _refresh_live_stream(streamer, "broadcast-1")
    streamer.set_online()
    clock[0] += 60
    streamer.set_offline()

    clock[0] += 5 * 60
    restarted = make_streamer("channel")
    restarted.watch_streak_cache = WatchStreakCache.load(path, "viewer")
    _refresh_live_stream(restarted, "broadcast-1")
    restarted.set_online()

    assert restarted.watch_streak_cache.get("channel", "broadcast-1").ended_at is None
    clock[0] += 60 * 60
    _refresh_live_stream(restarted, "broadcast-1")
    restarted.set_offline()
    assert restarted.watch_streak_cache.get("channel", "broadcast-1").ended_at == (
        clock[0]
    )
