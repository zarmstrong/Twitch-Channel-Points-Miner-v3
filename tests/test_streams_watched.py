import importlib
import inspect
import json
import logging
from datetime import datetime, timedelta
from threading import Lock
from types import SimpleNamespace

import pytest
import requests
from colorama import Fore

from TwitchChannelPointsMiner.TwitchChannelPointsMiner import (
    TwitchChannelPointsMiner,
    _normalize_badge_drop_streamer_limit,
    _normalize_drop_progress_stall_minutes,
    _normalize_streamer_source_priority,
    _normalize_streams_watched,
    _normalize_watch_status_interval_minutes,
    _normalize_watch_streak_max_minutes,
)
from TwitchChannelPointsMiner.classes import HttpSession
from TwitchChannelPointsMiner.classes.Twitch import Twitch
from TwitchChannelPointsMiner.classes.Settings import (
    Events,
    Priority,
    Settings,
    StreamerSource,
)
from TwitchChannelPointsMiner.classes.entities.Campaign import Campaign
from TwitchChannelPointsMiner.classes.entities.ChannelBanStatus import (
    ChannelBanStatus,
)
from TwitchChannelPointsMiner.classes.entities.Raid import Raid
from TwitchChannelPointsMiner.classes.entities.RewardCampaign import (
    campaign_from_reward_groups,
)
from TwitchChannelPointsMiner.classes.entities.Stream import Stream
from TwitchChannelPointsMiner.classes.entities.Streamer import (
    Streamer,
    StreamerSettings,
)
from TwitchChannelPointsMiner.logger import SKIP_NOTIFICATIONS, WATCH_STATUS_COLOR
from TwitchChannelPointsMiner.utils.Utils import set_default_settings
from TwitchChannelPointsMiner.classes.entities.Drop import utc_now


def test_streams_watched_defaults_to_two():
    parameter = inspect.signature(TwitchChannelPointsMiner.__init__).parameters[
        "streams_watched"
    ]

    assert parameter.default == 2


@pytest.mark.parametrize("value", [0, 3, True, "1", None])
def test_streams_watched_invalid_values_use_default(caplog, value):
    assert _normalize_streams_watched(value) == 2
    assert "streams_watched must be either 1 or 2" in caplog.text


@pytest.mark.parametrize("value", [1, 2])
def test_streams_watched_supported_values_are_preserved(caplog, value):
    assert _normalize_streams_watched(value) == value
    assert caplog.text == ""


def test_minute_watcher_accepts_streams_watched_argument():
    parameter = inspect.signature(Twitch.send_minute_watched_events).parameters[
        "streams_watched"
    ]

    assert parameter.default == 2


def test_drop_progress_stall_defaults_to_ten_minutes():
    mine_parameter = inspect.signature(TwitchChannelPointsMiner.mine).parameters[
        "drop_progress_stall_minutes"
    ]
    watcher_parameter = inspect.signature(Twitch.send_minute_watched_events).parameters[
        "drop_progress_stall_minutes"
    ]

    assert mine_parameter.default == 10
    assert watcher_parameter.default == 10


@pytest.mark.parametrize("value", [-1, 1, 4.9, True, "10", None])
def test_drop_progress_stall_invalid_values_use_default(caplog, value):
    assert _normalize_drop_progress_stall_minutes(value) == 10
    assert "drop_progress_stall_minutes must be 0 or at least 5" in caplog.text


@pytest.mark.parametrize("value", [0, 5, 10, 12.5])
def test_drop_progress_stall_valid_values_are_preserved(caplog, value):
    assert _normalize_drop_progress_stall_minutes(value) == float(value)
    assert caplog.text == ""


def test_streamer_source_priority_default_is_immutable():
    parameter = inspect.signature(TwitchChannelPointsMiner.__init__).parameters[
        "streamer_source_priority"
    ]

    assert parameter.default == (
        StreamerSource.STREAMERS,
        StreamerSource.FOLLOWERS,
        StreamerSource.CATEGORIES,
        StreamerSource.BADGES,
        StreamerSource.WILDCARD_CATEGORIES,
    )


def _watch_streamer(
    username,
    from_category=False,
    drops_eligible=False,
    from_badge_campaign=False,
    from_followers=False,
    from_wildcard_category=False,
    explicitly_configured=False,
    favorite=False,
    points=0,
    points_limit=None,
    watch_streak=False,
    streak_only=False,
    minute_watched=0,
):
    # Production builds wildcard and badge-campaign streamers with
    # from_category=True as well; mirror that so the fakes classify the same.
    from_category = from_category or from_wildcard_category or from_badge_campaign
    stream = SimpleNamespace(
        update_elapsed=lambda: 0,
        update_minute_watched=lambda **kwargs: None,
        spade_url=f"https://spade.test/{username}",
        encode_payload=lambda: "payload",
        campaigns=[],
        campaigns_ids=[],
        game={"displayName": username},
        game_name=lambda: username,
        watch_streak_missing=watch_streak,
        watch_streak_final_checks=0,
        watch_streak_checked_at=0,
        watch_streak_missed_reported=False,
        minute_watched=minute_watched,
        broadcast_id=None,
    )

    def watch_streak_check_snapshot():
        return (
            stream.broadcast_id,
            stream.minute_watched,
            stream.watch_streak_final_checks,
        )

    def watch_streak_minutes():
        return max(
            stream.minute_watched or 0,
            getattr(stream, "watch_slot_minutes", 0) or 0,
        )

    def take_missed_watch_streak(
        broadcast_id,
        *,
        max_minutes=None,
        window_minutes=None,
        required_final_checks=None,
    ):
        if (
            stream.watch_streak_missing is not True
            or stream.watch_streak_missed_reported is True
            or stream.broadcast_id != broadcast_id
        ):
            return None
        if max_minutes is not None:
            if watch_streak_minutes() < max_minutes:
                return None
            stream.watch_streak_missing = False
        elif (
            window_minutes is None
            or required_final_checks is None
            or (stream.minute_watched or 0) < window_minutes
            or (stream.watch_streak_final_checks or 0) < required_final_checks
        ):
            return None
        stream.watch_streak_missed_reported = True
        return (
            broadcast_id,
            stream.minute_watched or 0,
            watch_streak_minutes(),
            stream.watch_streak_final_checks or 0,
        )

    stream.watch_streak_check_snapshot = watch_streak_check_snapshot
    stream.watch_streak_minutes = watch_streak_minutes
    stream.take_missed_watch_streak = take_missed_watch_streak
    return SimpleNamespace(
        username=username,
        is_online=True,
        is_watching=False,
        online_at=0,
        from_category=from_category,
        from_badge_campaign=from_badge_campaign,
        from_followers=from_followers,
        from_wildcard_category=from_wildcard_category,
        explicitly_configured=explicitly_configured,
        channel_points=points,
        offline_at=0,
        stream=stream,
        settings=SimpleNamespace(
            claim_drops=drops_eligible,
            favorite=favorite,
            points_limit=points_limit,
            watch_streak=watch_streak,
            streak_only=streak_only,
        ),
        drops_condition=lambda *_args, **_kwargs: drops_eligible,
    )


def _run_one_watch_iteration(
    monkeypatch,
    streamers,
    streams_watched,
    source_priority=None,
    priority=None,
    drop_inventory_progress=None,
    drop_watch_health=None,
    drop_progress_stall_minutes=10,
    drop_pick_stickiness_minutes=0,
    last_drop_pick_streamer=None,
    category_campaign_deadlines=None,
    now=None,
    twitch_out=None,
    post_side_effects=None,
    completed_drop_campaigns=None,
    category_drops_override_streamers=False,
    configured_category_slugs=None,
    drop_slot_covering_streamer=None,
    category_campaign_eligibility=None,
    on_sleep=None,
    gql=None,
    channel_bans=None,
    post_kwargs=None,
    watch_streak_max_minutes=None,
):
    twitch = Twitch.__new__(Twitch)
    twitch.running = True
    if gql is not None:
        twitch.gql = gql
    if channel_bans is not None:
        twitch.channel_bans = channel_bans
    twitch.analytics_mutex = Lock()
    twitch.user_agent = "test-agent"
    twitch.completed_drop_campaigns = set(completed_drop_campaigns or [])
    twitch.category_campaign_eligibility = {
        (
            twitch._Twitch__slugify(streamer.stream.game_name()),
            streamer.username,
        ): (1, 1)
        for streamer in streamers
        if streamer.from_category and streamer.drops_condition()
    }
    if category_campaign_eligibility:
        twitch.category_campaign_eligibility.update(category_campaign_eligibility)
    twitch.category_campaign_deadlines = category_campaign_deadlines or {}
    twitch.last_category_drop_selection = None
    twitch.last_wildcard_category_drop_selection = None
    twitch.last_drop_pick_streamer = last_drop_pick_streamer
    twitch.twitchdrops_app_campaigns = {}
    twitch.last_watch_status = None
    twitch.last_watch_status_logged_at = 0
    twitch.drop_inventory_progress = drop_inventory_progress or {}
    twitch.drop_inventory_progress_updated_at = (
        now if drop_inventory_progress and now is not None else 0
    )
    twitch.drop_watch_health = drop_watch_health or {}
    twitch.category_drops_override_streamers = category_drops_override_streamers
    twitch.configured_category_slugs = set(configured_category_slugs or [])
    twitch.drop_slot_covering_streamer = drop_slot_covering_streamer
    if twitch_out is not None:
        twitch_out.append(twitch)
    posted = []

    if now is not None:
        twitch_module = importlib.import_module(
            "TwitchChannelPointsMiner.classes.Twitch"
        )
        monkeypatch.setattr(twitch_module.time, "time", lambda: now)

    if post_side_effects is not None:
        responses = list(post_side_effects)

        def _post(url, **kwargs):
            posted.append(url)
            if post_kwargs is not None:
                post_kwargs.append(kwargs)
            assert (
                responses
            ), "HttpSession.post called more times than post_side_effects provided"
            effect = responses.pop(0)
            if isinstance(effect, Exception):
                raise effect
            return effect

        monkeypatch.setattr(HttpSession, "post", _post)
    else:
        monkeypatch.setattr(
            HttpSession,
            "post",
            lambda url, **kwargs: posted.append(url)
            or (post_kwargs is not None and post_kwargs.append(kwargs))
            or SimpleNamespace(status_code=500),
        )
    monkeypatch.setattr(
        Twitch,
        "_Twitch__chuncked_sleep",
        # By default the first sleep ends the run after one cycle. on_sleep
        # replaces that, so a test can drive several cycles.
        on_sleep or (lambda self, *args, **kwargs: setattr(self, "running", False)),
    )

    extra_kwargs = {}
    if watch_streak_max_minutes is not None:
        extra_kwargs["watch_streak_max_minutes"] = watch_streak_max_minutes
    twitch.send_minute_watched_events(
        streamers,
        priority or [Priority.ORDER],
        streams_watched=streams_watched,
        source_priority=source_priority,
        drop_progress_stall_minutes=drop_progress_stall_minutes,
        drop_pick_stickiness_minutes=drop_pick_stickiness_minutes,
        watch_event_transport="spade",  # The fixture records spade HTTP posts.
        **extra_kwargs,
    )
    return posted


def _drop_progress(current=5, allowed_channels=None):
    return (
        (
            "campaign-1",
            "Example campaign",
            "drop-1",
            "Example drop",
            current,
            15,
            allowed_channels,
        ),
    )


def _drop_watch_health(username, progress=None, last_progress_at=0):
    return {
        "game": {
            "username": username,
            "progress": progress or _drop_progress(),
            "last_progress_at": last_progress_at,
            "blocked_until": {},
            "rotation_from": None,
            "waiting_for_alternative": None,
        }
    }


def test_minute_watcher_prioritizes_favorites(monkeypatch):
    posted = _run_one_watch_iteration(
        monkeypatch,
        [
            _watch_streamer("first"),
            _watch_streamer("favorite", favorite=True),
        ],
        streams_watched=1,
        priority=[Priority.FAVORITE, Priority.ORDER],
    )

    assert posted == ["https://spade.test/favorite"]


def test_minute_watcher_persists_now_watching_analytics(monkeypatch, tmp_path):
    monkeypatch.setattr(Settings, "enable_analytics", True)
    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)

    now_watching_file = tmp_path / "now_watching.json"

    def _entries_by_username():
        assert now_watching_file.is_file()
        entries = json.loads(now_watching_file.read_text(encoding="utf-8"))
        return {entry["username"]: entry for entry in entries}

    # Only one Drops stream is watched at a time, so the badge and category
    # reasons are checked in separate iterations.
    _run_one_watch_iteration(
        monkeypatch,
        [
            _watch_streamer(
                "badge-streamer",
                from_category=True,
                from_badge_campaign=True,
                drops_eligible=True,
            ),
            _watch_streamer("points-streamer"),
        ],
        streams_watched=2,
        priority=[Priority.ORDER],
        source_priority=[StreamerSource.BADGES, StreamerSource.STREAMERS],
    )

    entries_by_username = _entries_by_username()
    assert entries_by_username["badge-streamer"]["reason"] == "badge"
    assert entries_by_username["points-streamer"]["reason"] == "points"
    assert entries_by_username["badge-streamer"]["game"] == "badge-streamer"

    _run_one_watch_iteration(
        monkeypatch,
        [
            _watch_streamer(
                "category-streamer", from_category=True, drops_eligible=True
            ),
            _watch_streamer("points-streamer"),
        ],
        streams_watched=2,
        priority=[Priority.ORDER],
        source_priority=[StreamerSource.CATEGORIES, StreamerSource.STREAMERS],
    )

    assert _entries_by_username()["category-streamer"]["reason"] == "drops"


def test_now_watching_analytics_labels_pending_watch_streak(monkeypatch, tmp_path):
    monkeypatch.setattr(Settings, "enable_analytics", True)
    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)

    _run_one_watch_iteration(
        monkeypatch,
        [
            _watch_streamer("streak-streamer", watch_streak=True, points=300),
            _watch_streamer("points-streamer", points=400),
        ],
        streams_watched=2,
        priority=[Priority.STREAK, Priority.ORDER],
    )

    entries = json.loads((tmp_path / "now_watching.json").read_text(encoding="utf-8"))
    entries_by_username = {entry["username"]: entry for entry in entries}
    assert entries_by_username["streak-streamer"]["reason"] == "streak"
    assert entries_by_username["points-streamer"]["reason"] == "points"


def test_minute_watcher_writes_empty_now_watching_when_nothing_watched(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(Settings, "enable_analytics", True)
    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)

    _run_one_watch_iteration(
        monkeypatch,
        [],
        streams_watched=1,
    )

    now_watching_file = tmp_path / "now_watching.json"
    assert now_watching_file.is_file()
    assert json.loads(now_watching_file.read_text(encoding="utf-8")) == []


def test_minute_watcher_skips_now_watching_when_analytics_disabled(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(Settings, "enable_analytics", False)
    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)

    _run_one_watch_iteration(
        monkeypatch,
        [_watch_streamer("points-streamer")],
        streams_watched=1,
    )

    assert not (tmp_path / "now_watching.json").exists()


def test_minute_watcher_retries_once_on_connection_error(monkeypatch, caplog):
    caplog.set_level(logging.WARNING)

    posted = _run_one_watch_iteration(
        monkeypatch,
        [_watch_streamer("solo")],
        streams_watched=1,
        post_side_effects=[
            requests.exceptions.ConnectionError("boom"),
            SimpleNamespace(status_code=204),
        ],
    )

    assert posted == ["https://spade.test/solo", "https://spade.test/solo"]
    assert "retrying once" in caplog.text
    assert "Error while trying to send minute watched" not in caplog.text


def test_minute_watcher_gives_up_after_two_connection_errors(monkeypatch, caplog):
    caplog.set_level(logging.WARNING)
    twitch_module = importlib.import_module("TwitchChannelPointsMiner.classes.Twitch")
    monkeypatch.setattr(
        twitch_module, "internet_connection_available", lambda *a, **k: True
    )

    posted = _run_one_watch_iteration(
        monkeypatch,
        [_watch_streamer("solo")],
        streams_watched=1,
        post_side_effects=[
            requests.exceptions.ConnectionError("boom"),
            requests.exceptions.ConnectionError("boom again"),
        ],
    )

    assert posted == ["https://spade.test/solo", "https://spade.test/solo"]
    assert "retrying once" in caplog.text
    assert "Error while trying to send minute watched" in caplog.text


def test_minute_watcher_fills_slot_after_selecting_favorite(monkeypatch):
    posted = _run_one_watch_iteration(
        monkeypatch,
        [
            _watch_streamer("first"),
            _watch_streamer("favorite", favorite=True),
            _watch_streamer("third"),
        ],
        streams_watched=2,
        priority=[Priority.FAVORITE, Priority.ORDER],
    )

    assert posted == ["https://spade.test/first", "https://spade.test/favorite"]


def test_minute_watcher_skips_streamers_at_their_points_limit(monkeypatch):
    posted = _run_one_watch_iteration(
        monkeypatch,
        [
            _watch_streamer("capped", points=500, points_limit=500),
            _watch_streamer("eligible", points=499, points_limit=500),
        ],
        streams_watched=2,
    )

    assert posted == ["https://spade.test/eligible"]


def test_pending_watch_streak_bypasses_points_limit(monkeypatch):
    posted = _run_one_watch_iteration(
        monkeypatch,
        [
            _watch_streamer(
                "capped-streak",
                points=500,
                points_limit=500,
                watch_streak=True,
            )
        ],
        streams_watched=1,
        priority=[Priority.STREAK],
    )

    assert posted == ["https://spade.test/capped-streak"]


def test_minute_watcher_skips_streak_only_streamers(monkeypatch):
    posted = _run_one_watch_iteration(
        monkeypatch,
        [
            _watch_streamer("streak-only", streak_only=True),
            _watch_streamer("eligible"),
        ],
        streams_watched=2,
    )

    assert posted == ["https://spade.test/eligible"]


def test_pending_watch_streak_bypasses_streak_only(monkeypatch):
    posted = _run_one_watch_iteration(
        monkeypatch,
        [_watch_streamer("streak-only", streak_only=True, watch_streak=True)],
        streams_watched=1,
        priority=[Priority.STREAK],
    )

    assert posted == ["https://spade.test/streak-only"]


def test_confirmed_watch_streak_drops_streak_only_streamer(monkeypatch):
    streamer = _watch_streamer("streak-only", streak_only=True, watch_streak=True)
    streamer.stream.watch_streak_missing = False

    posted = _run_one_watch_iteration(
        monkeypatch,
        [streamer],
        streams_watched=1,
        priority=[Priority.STREAK],
    )

    assert posted == []


def test_streak_only_streamer_stops_after_the_watch_window(monkeypatch):
    streamer = _watch_streamer(
        "streak-only",
        streak_only=True,
        watch_streak=True,
        minute_watched=10,
    )

    posted = _run_one_watch_iteration(
        monkeypatch,
        [streamer],
        streams_watched=1,
        priority=[Priority.STREAK],
    )

    assert posted == []


def test_streak_only_integer_sets_a_custom_window(monkeypatch):
    in_window = _watch_streamer(
        "custom-window",
        streak_only=5,
        watch_streak=True,
        minute_watched=3,
    )
    at_window = _watch_streamer(
        "custom-window-done",
        streak_only=5,
        watch_streak=True,
        minute_watched=5,
    )

    posted = _run_one_watch_iteration(
        monkeypatch,
        [in_window, at_window],
        streams_watched=2,
        priority=[Priority.STREAK],
    )

    assert posted == ["https://spade.test/custom-window"]


def test_watch_window_applies_only_to_streak_only_streamers(monkeypatch):
    # A points-capped streamer with a long pending streak still gets watched
    # up to watch_streak_max_minutes, past any streak_only window.
    streamer = _watch_streamer(
        "capped-long-streak",
        points=500,
        points_limit=500,
        watch_streak=True,
        minute_watched=45,
    )

    posted = _run_one_watch_iteration(
        monkeypatch,
        [streamer],
        streams_watched=1,
        priority=[Priority.STREAK],
        watch_streak_max_minutes=60,
    )

    assert posted == ["https://spade.test/capped-long-streak"]


def test_unconfirmed_streak_stops_bypassing_points_limit_at_the_cap(monkeypatch):
    streamer = _watch_streamer(
        "capped-long-streak",
        points=500,
        points_limit=500,
        watch_streak=True,
        minute_watched=20,
    )

    posted = _run_one_watch_iteration(
        monkeypatch,
        [streamer],
        streams_watched=1,
        priority=[Priority.STREAK],
    )

    assert posted == []
    assert streamer.stream.watch_streak_missing is False


def test_short_restart_streak_is_immediately_eligible(monkeypatch):
    streamer = _watch_streamer("short-restart", watch_streak=True)
    streamer.offline_at = 100

    # A short restart can continue an unclaimed logical stream, so the pending
    # flag must not wait 30 minutes before the channel can be watched again.
    posted = _run_one_watch_iteration(
        monkeypatch,
        [streamer],
        streams_watched=1,
        priority=[Priority.STREAK],
        now=160,
    )

    assert posted == ["https://spade.test/short-restart"]


def test_pending_watch_streak_survives_beyond_eleven_minutes():
    streamer = _watch_streamer("streak", watch_streak=True, minute_watched=45)

    assert Twitch._has_pending_watch_streak(streamer) is True


def test_pending_watch_streak_stays_watched_until_confirmed(monkeypatch):
    # Past the old 11-minute limit but under the default cap: still pending,
    # so Priority.STREAK keeps the slot.
    streamer = _watch_streamer("slow-streak", watch_streak=True, minute_watched=15)
    posted = _run_one_watch_iteration(
        monkeypatch,
        [streamer],
        streams_watched=1,
        priority=[Priority.STREAK],
    )

    assert posted == ["https://spade.test/slow-streak"]
    assert streamer.stream.watch_streak_missing is True


def test_minute_watcher_reconciles_a_streak_that_advances_mid_stream(monkeypatch):
    # The first broadcast of a streak advances the milestone without paying a
    # WATCH_STREAK bonus, so no points event arrives to clear the pending flag.
    streamer = _watch_streamer(
        "mid-stream",
        watch_streak=True,
        points=500,
        points_limit=500,
        minute_watched=5,
    )
    streamer.channel_id = "channel-1"
    streamer.stream.broadcast_id = "broadcast-1"
    streamer.stream.watch_streak_checked_at = 0
    live_stream = SimpleNamespace(
        id="broadcast-1",
        created_at=datetime(2026, 10, 26, 17, 45, 7),
    )
    milestone = SimpleNamespace(
        achievement_timestamp=datetime(2026, 10, 26, 17, 50, 0),
        expires_at=datetime(2099, 1, 1),
    )
    calls = []
    gql = SimpleNamespace(
        get_stream_live_status=lambda channel_id: calls.append("live")
        or SimpleNamespace(stream=live_stream),
        get_reward_list=lambda channel_id: calls.append("rewards")
        or SimpleNamespace(watch_streak_milestone=milestone),
    )

    posted = _run_one_watch_iteration(
        monkeypatch,
        [streamer],
        streams_watched=1,
        priority=[Priority.STREAK],
        now=1_700_000_000,
        gql=gql,
    )

    assert calls == ["live", "rewards"]
    assert streamer.stream.watch_streak_missing is False
    # Once the streak is confirmed, the channel no longer bypasses its points
    # limit, so it does not take a watch slot in this cycle.
    assert posted == []


def test_confirmed_watch_streak_is_no_longer_pending():
    streamer = _watch_streamer("streak", watch_streak=True, minute_watched=30)
    streamer.stream.watch_streak_missing = False

    assert Twitch._has_pending_watch_streak(streamer) is False


def test_minute_watcher_posts_to_two_explicit_streamers(monkeypatch):
    posted = _run_one_watch_iteration(
        monkeypatch,
        [_watch_streamer("one"), _watch_streamer("two")],
        streams_watched=2,
    )

    assert posted == ["https://spade.test/one", "https://spade.test/two"]


def test_stale_category_streamer_is_refreshed_even_when_ineligible(monkeypatch):
    # A category streamer excluded from streamers_index by a cached negative
    # __drops_condition result must still reach check_streamer_online once its
    # stream data goes stale - otherwise the negative can never be refreshed
    # (it used to only run for streamers already in streamers_index).
    stale_category = _watch_streamer(
        "stale-category", from_category=True, drops_eligible=False
    )
    stale_category.stream.update_elapsed = lambda: 200

    # A non-category streamer stale by the same amount must NOT be refreshed
    # yet - it keeps the coarser 10-minute (600s) gate, not the 2-minute
    # (120s) gate used for category sources.
    fresh_explicit = _watch_streamer("fresh-explicit")
    fresh_explicit.stream.update_elapsed = lambda: 200

    checked = []
    monkeypatch.setattr(
        Twitch,
        "check_streamer_online",
        lambda self, streamer: checked.append(streamer.username),
    )

    _run_one_watch_iteration(
        monkeypatch,
        [stale_category, fresh_explicit],
        streams_watched=2,
    )

    assert checked == ["stale-category"]


def test_explicit_streamer_is_refreshed_at_ten_minute_gate(monkeypatch):
    stale_explicit = _watch_streamer("stale-explicit")
    stale_explicit.stream.update_elapsed = lambda: 600

    checked = []
    monkeypatch.setattr(
        Twitch,
        "check_streamer_online",
        lambda self, streamer: checked.append(streamer.username),
    )

    _run_one_watch_iteration(
        monkeypatch,
        [stale_explicit],
        streams_watched=1,
    )

    assert checked == ["stale-explicit"]


def test_streamer_with_a_requested_refresh_is_refreshed_before_its_gate(
    monkeypatch,
):
    # A stream-down sent before the streamer was marked online asks for a
    # recheck. Waiting for the 10-minute gate (or a viewcount message that
    # an ended stream no longer sends) would keep it online meanwhile.
    requested = _watch_streamer("requested")
    requested.stream.refresh_requested = lambda: True
    fresh = _watch_streamer("fresh")
    fresh.stream.refresh_requested = lambda: False

    checked = []
    monkeypatch.setattr(
        Twitch,
        "check_streamer_online",
        lambda self, streamer: checked.append(streamer.username),
    )

    _run_one_watch_iteration(monkeypatch, [requested, fresh], streams_watched=2)

    assert checked == ["requested"]


def test_stale_category_streamer_refresh_flips_it_into_watch_rotation(monkeypatch):
    # End-to-end companion to test_stale_category_streamer_is_refreshed_even_when_ineligible:
    # that test only proves check_streamer_online gets *called* on a stale,
    # ineligible category streamer. This proves a refresh that flips
    # eligibility to positive within the same iteration actually lands the
    # streamer in streamers_index and gets it watched, not just re-checked.
    # (_run_one_watch_iteration/_watch_streamer tie claim_drops to
    # drops_condition() and pre-seed eligibility from it, so this test builds
    # the Twitch/streamer state directly to start from "not yet eligible".)
    category_streamer = _watch_streamer(
        "revives", from_category=True, drops_eligible=True
    )
    category_streamer.stream.update_elapsed = lambda: 200

    twitch = Twitch.__new__(Twitch)
    twitch.running = True
    twitch.user_agent = "test-agent"
    twitch.completed_drop_campaigns = set()
    twitch.category_campaign_eligibility = {}
    twitch.category_campaign_deadlines = {}
    twitch.last_category_drop_selection = None
    twitch.twitchdrops_app_campaigns = {}
    twitch.drop_inventory_progress = {}
    twitch.drop_inventory_progress_updated_at = 0
    twitch.drop_watch_health = {}

    def fake_check_streamer_online(self, streamer):
        slug = self._Twitch__slugify(streamer.stream.game_name())
        self.category_campaign_eligibility[(slug, streamer.username)] = (1, 1)

    monkeypatch.setattr(Twitch, "check_streamer_online", fake_check_streamer_online)

    posted = []
    monkeypatch.setattr(
        HttpSession,
        "post",
        lambda url, **kwargs: posted.append(url) or SimpleNamespace(status_code=500),
    )
    monkeypatch.setattr(
        Twitch,
        "_Twitch__chuncked_sleep",
        lambda self, *args, **kwargs: setattr(self, "running", False),
    )

    twitch.send_minute_watched_events(
        [category_streamer],
        [Priority.ORDER],
        streams_watched=1,
        watch_event_transport="spade",
    )

    assert posted == ["https://spade.test/revives"]


def test_drop_priority_applies_across_streamer_sources(monkeypatch):
    posted = _run_one_watch_iteration(
        monkeypatch,
        [
            _watch_streamer("configured-one"),
            _watch_streamer("pathofexile"),
            _watch_streamer("live-drop", from_category=True, drops_eligible=True),
        ],
        streams_watched=2,
        priority=[Priority.DROPS, Priority.ORDER],
    )

    assert posted == [
        "https://spade.test/configured-one",
        "https://spade.test/live-drop",
    ]


def test_minute_watcher_marks_only_selected_streamers_as_watched(monkeypatch):
    streamers = [_watch_streamer("selected"), _watch_streamer("waiting")]

    _run_one_watch_iteration(monkeypatch, streamers, streams_watched=1)

    assert streamers[0].is_watching is True
    assert streamers[1].is_watching is False


def test_minute_watcher_rotates_stalled_drop_streamer(monkeypatch, caplog):
    stalled = _watch_streamer("stalled", from_category=True, drops_eligible=True)
    replacement = _watch_streamer(
        "replacement", from_category=True, drops_eligible=True
    )
    for streamer in (stalled, replacement):
        streamer.stream.game_name = lambda: "Game"
    stalled.is_watching = True

    posted = _run_one_watch_iteration(
        monkeypatch,
        [stalled, replacement],
        streams_watched=1,
        drop_inventory_progress={"game": _drop_progress()},
        drop_watch_health=_drop_watch_health("stalled"),
        now=600,
    )

    assert posted == ["https://spade.test/replacement"]
    assert stalled.is_watching is False
    assert replacement.is_watching is True
    assert "rotating to another eligible Game channel (replacement)" in caplog.text


def test_minute_watcher_keeps_stalled_streamer_without_alternative(monkeypatch, caplog):
    only_streamer = _watch_streamer("only", from_category=True, drops_eligible=True)
    only_streamer.stream.game_name = lambda: "Game"
    only_streamer.is_watching = True

    posted = _run_one_watch_iteration(
        monkeypatch,
        [only_streamer],
        streams_watched=1,
        drop_inventory_progress={"game": _drop_progress()},
        drop_watch_health=_drop_watch_health("only"),
        now=600,
    )

    assert posted == ["https://spade.test/only"]
    assert "no other eligible live Game channel is available" in caplog.text


def test_drop_progress_advancement_resets_stall_timer(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    replacement = _watch_streamer(
        "replacement", from_category=True, drops_eligible=True
    )
    replacement.stream.game_name = lambda: "Game"
    replacement.is_watching = True
    health = _drop_watch_health(
        "replacement", progress=_drop_progress(current=5), last_progress_at=0
    )
    health["game"]["rotation_from"] = "stalled"

    posted = _run_one_watch_iteration(
        monkeypatch,
        [replacement],
        streams_watched=1,
        drop_inventory_progress={"game": _drop_progress(current=6)},
        drop_watch_health=health,
        now=600,
    )

    assert posted == ["https://spade.test/replacement"]
    assert health["game"]["last_progress_at"] == 600
    assert health["game"]["rotation_from"] is None
    assert (
        "Drop progress resumed on replacement after rotating from stalled"
        in caplog.text
    )


def test_stale_inventory_does_not_rotate_drop_streamer(monkeypatch, caplog):
    stalled = _watch_streamer("stalled", from_category=True, drops_eligible=True)
    replacement = _watch_streamer(
        "replacement", from_category=True, drops_eligible=True
    )
    for streamer in (stalled, replacement):
        streamer.stream.game_name = lambda: "Game"
    stalled.is_watching = True
    health = _drop_watch_health("stalled")
    twitch = Twitch.__new__(Twitch)
    twitch.completed_drop_campaigns = set()
    twitch.category_campaign_eligibility = {
        ("game", "stalled"): (1, 1),
        ("game", "replacement"): (1, 1),
    }
    twitch.twitchdrops_app_campaigns = {}
    twitch.drop_inventory_progress = {"game": _drop_progress()}
    twitch.drop_inventory_progress_updated_at = 300
    twitch.drop_watch_health = health

    cooldowns = twitch._Twitch__drop_progress_streamer_cooldowns(
        [stalled, replacement], now=600, stall_seconds=600
    )

    assert cooldowns == set()
    assert "Drop progress has not changed" not in caplog.text


def test_raid_is_joined_only_from_watched_streamer():
    joined_raids = []
    twitch = Twitch.__new__(Twitch)
    twitch.gql = SimpleNamespace(join_raid=joined_raids.append)
    watched = Streamer("watched")
    watched.is_watching = True
    waiting = Streamer("waiting")

    twitch.update_raid(watched, Raid("watched-raid", "target-one"))
    twitch.update_raid(waiting, Raid("waiting-raid", "target-two"))

    assert joined_raids == ["watched-raid"]


def test_minute_watcher_uses_second_slot_for_explicit_stream(monkeypatch):
    posted = _run_one_watch_iteration(
        monkeypatch,
        [
            _watch_streamer("category", from_category=True, drops_eligible=True),
            _watch_streamer("explicit"),
        ],
        streams_watched=2,
    )

    assert posted == [
        "https://spade.test/explicit",
        "https://spade.test/category",
    ]


def test_minute_watcher_stops_completed_category_stream(monkeypatch):
    posted = _run_one_watch_iteration(
        monkeypatch,
        [_watch_streamer("completed-category", from_category=True)],
        streams_watched=1,
    )

    assert posted == []


def test_minute_watcher_ignores_stale_campaigns_after_category_completion(
    monkeypatch,
):
    streamer = _watch_streamer(
        "completed-category", from_category=True, drops_eligible=True
    )
    streamer.stream.game_name = lambda: "Completed Game"
    streamer.stream.campaigns_ids = ["campaign-1"]
    streamer.settings.claim_drops = True

    posted = _run_one_watch_iteration(
        monkeypatch,
        [streamer, _watch_streamer("next-streamer")],
        streams_watched=1,
    )

    assert posted == ["https://spade.test/next-streamer"]


def test_minute_watcher_stops_fully_captured_unclaimed_category_stream(monkeypatch):
    # A campaign whose drops are all at 100% watch time but not yet claimed
    # needs no more watching; completion must be inferred from progress alone.
    captured_streamer = _watch_streamer(
        "captured-category", from_category=True, drops_eligible=True
    )
    captured_streamer.stream.campaigns_ids = ["campaign-1"]
    captured_streamer.settings.claim_drops = True
    inventory_campaign = {
        "id": "campaign-1",
        "name": "Captured Campaign",
        "game": {"displayName": "captured-category"},
        "timeBasedDrops": [
            {
                "id": "drop-1",
                "name": "Reward",
                "requiredMinutesWatched": 30,
                "startAt": "2020-01-01T00:00:00Z",
                "endAt": "2099-01-01T00:00:00Z",
                "self": {
                    "hasPreconditionsMet": True,
                    "currentMinutesWatched": 30,
                    "dropInstanceID": "instance-1",
                    "isClaimed": False,
                },
            }
        ],
    }
    seed_twitch = Twitch.__new__(Twitch)
    completed = seed_twitch._Twitch__completed_campaign_ids_from_inventory(
        {"dropCampaignsInProgress": [inventory_campaign]}
    )

    posted = _run_one_watch_iteration(
        monkeypatch,
        [captured_streamer, _watch_streamer("next-streamer")],
        streams_watched=1,
        completed_drop_campaigns=completed,
    )

    assert completed == {"campaign-1"}
    assert posted == ["https://spade.test/next-streamer"]


def test_minute_watcher_backfills_slot_after_extra_category_stream(monkeypatch):
    posted = _run_one_watch_iteration(
        monkeypatch,
        [
            _watch_streamer("category-one", True, True),
            _watch_streamer("category-two", True, True),
            _watch_streamer("explicit"),
        ],
        streams_watched=2,
    )

    assert posted == [
        "https://spade.test/explicit",
        "https://spade.test/category-one",
    ]


def test_badge_source_can_be_given_first_priority(monkeypatch):
    posted = _run_one_watch_iteration(
        monkeypatch,
        [
            _watch_streamer("explicit"),
            _watch_streamer("category", True, True),
            _watch_streamer("badge", True, True, True),
        ],
        streams_watched=1,
        source_priority=[
            StreamerSource.BADGES,
            StreamerSource.STREAMERS,
            StreamerSource.CATEGORIES,
        ],
    )

    assert posted == ["https://spade.test/badge"]


def test_preferred_category_wins_shared_discovered_slot_over_wildcard(monkeypatch):
    # Twitch only accrues Drops progress on one watched stream regardless of
    # source, so the preferred-category and wildcard-category tiers share a
    # single discovered-stream slot per cycle rather than getting one each --
    # otherwise the second slot would be wasted from a Drops perspective.
    posted = _run_one_watch_iteration(
        monkeypatch,
        [
            _watch_streamer("preferred", True, True),
            _watch_streamer("wildcard", True, True, from_wildcard_category=True),
        ],
        streams_watched=2,
    )

    assert posted == ["https://spade.test/preferred"]


def test_wildcard_category_wins_shared_slot_when_ranked_above_preferred(monkeypatch):
    # The shared discovered-Drops slot (only one of category/wildcard is ever
    # watched per cycle) must go to whichever tier the user ranks higher in
    # streamer_source_priority, not a hardcoded "category always wins"
    # preference - kept_discovered_index previously ignored source_rank
    # entirely, even though its own comment claimed otherwise. The category
    # candidate is given the more urgent deadline here specifically to prove
    # the winner is determined by source_priority, not by soonest-to-expire,
    # when both tiers have a candidate.
    posted = _run_one_watch_iteration(
        monkeypatch,
        [
            _watch_streamer("preferred", True, True),
            _watch_streamer("wildcard", True, True, from_wildcard_category=True),
        ],
        streams_watched=2,
        source_priority=[
            StreamerSource.WILDCARD_CATEGORIES,
            StreamerSource.CATEGORIES,
        ],
        category_campaign_deadlines={
            "preferred": utc_now() + timedelta(minutes=1),
            "wildcard": utc_now() + timedelta(minutes=60),
        },
    )

    assert posted == ["https://spade.test/wildcard"]


def test_freed_wildcard_slot_backfills_with_explicit_streamer(monkeypatch):
    posted = _run_one_watch_iteration(
        monkeypatch,
        [
            _watch_streamer("preferred", True, True),
            _watch_streamer("wildcard", True, True, from_wildcard_category=True),
            _watch_streamer("explicit"),
        ],
        streams_watched=2,
    )

    assert sorted(posted) == [
        "https://spade.test/explicit",
        "https://spade.test/preferred",
    ]


def test_wildcard_category_one_per_cycle_prefers_soonest_expiring(monkeypatch):
    slow_game = _watch_streamer(
        "later-deadline",
        from_category=True,
        drops_eligible=True,
        from_wildcard_category=True,
    )
    slow_game.stream.game_name = lambda: "Slow Game"
    urgent_game = _watch_streamer(
        "sooner-deadline",
        from_category=True,
        drops_eligible=True,
        from_wildcard_category=True,
    )
    urgent_game.stream.game_name = lambda: "Urgent Game"

    posted = _run_one_watch_iteration(
        monkeypatch,
        [slow_game, urgent_game],
        streams_watched=2,
        category_campaign_deadlines={
            "slow-game": datetime(2099, 1, 1),
            "urgent-game": datetime(2020, 1, 1),
        },
    )

    # Only one discovered stream is watched per cycle, whether it's a
    # preferred-category or wildcard pick (see
    # test_preferred_category_wins_shared_discovered_slot_over_wildcard for
    # the cross-tier case) -- among two wildcard candidates competing for
    # that single shared slot, the soonest-expiring one wins.
    assert posted == ["https://spade.test/sooner-deadline"]


def test_follower_source_can_be_prioritized_over_explicit_streamers(monkeypatch):
    posted = _run_one_watch_iteration(
        monkeypatch,
        [
            _watch_streamer("explicit"),
            _watch_streamer("followed", from_followers=True),
        ],
        streams_watched=1,
        source_priority=[
            StreamerSource.FOLLOWERS,
            StreamerSource.STREAMERS,
        ],
    )

    assert posted == ["https://spade.test/followed"]


def test_watched_streamer_log_includes_selection_reason(monkeypatch):
    messages = []
    twitch_module = importlib.import_module("TwitchChannelPointsMiner.classes.Twitch")
    monkeypatch.setattr(
        twitch_module.logger,
        "info",
        lambda message, **kwargs: messages.append(message),
    )
    streamers = [
        _watch_streamer("explicit"),
        _watch_streamer("campaign", True, True),
        _watch_streamer("badge", True, True, True),
    ]

    _run_one_watch_iteration(
        monkeypatch,
        streamers,
        streams_watched=2,
        source_priority=[
            StreamerSource.BADGES,
            StreamerSource.STREAMERS,
            StreamerSource.CATEGORIES,
        ],
    )

    watch_message = next(
        message for message in messages if "Watching for points:" in message
    )
    assert "badge (badge drop)" in watch_message
    assert "explicit (streamer)" in watch_message
    assert "badge (badge drop; badge drops)" in watch_message


def test_pending_streak_is_labelled_points_without_streak_priority(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(Settings, "enable_analytics", True)
    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)
    messages = []
    twitch_module = importlib.import_module("TwitchChannelPointsMiner.classes.Twitch")
    monkeypatch.setattr(
        twitch_module.logger,
        "info",
        lambda message, **kwargs: messages.append(message),
    )

    _run_one_watch_iteration(
        monkeypatch,
        [_watch_streamer("points-channel", watch_streak=True, points=100)],
        streams_watched=1,
        priority=[Priority.ORDER],
    )

    watch_message = next(
        message for message in messages if "Watching for points:" in message
    )
    assert "Watching for points: points-channel (streamer)" in watch_message
    assert "watching for watch streak: none" in watch_message
    entries = json.loads((tmp_path / "now_watching.json").read_text(encoding="utf-8"))
    assert entries[0]["reason"] == "points"


def test_pending_streak_past_points_limit_is_labelled_streak(monkeypatch, tmp_path):
    monkeypatch.setattr(Settings, "enable_analytics", True)
    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)

    _run_one_watch_iteration(
        monkeypatch,
        [_watch_streamer("capped", watch_streak=True, points=500, points_limit=500)],
        streams_watched=1,
        priority=[Priority.ORDER],
    )

    entries = json.loads((tmp_path / "now_watching.json").read_text(encoding="utf-8"))
    assert entries[0]["reason"] == "streak"


def test_pending_streak_picked_by_an_earlier_priority_is_labelled_points(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(Settings, "enable_analytics", True)
    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)

    _run_one_watch_iteration(
        monkeypatch,
        [_watch_streamer("ordered", watch_streak=True, points=100)],
        streams_watched=1,
        priority=[Priority.ORDER, Priority.STREAK],
    )

    entries = json.loads((tmp_path / "now_watching.json").read_text(encoding="utf-8"))
    assert entries[0]["reason"] == "points"


def test_watched_streamer_log_lists_pending_watch_streak(monkeypatch):
    messages = []
    twitch_module = importlib.import_module("TwitchChannelPointsMiner.classes.Twitch")
    monkeypatch.setattr(
        twitch_module.logger,
        "info",
        lambda message, **kwargs: messages.append(message),
    )
    streamers = [_watch_streamer("streaky", watch_streak=True)]

    _run_one_watch_iteration(
        monkeypatch,
        streamers,
        streams_watched=1,
        priority=[Priority.STREAK],
    )

    watch_message = next(
        message for message in messages if "Watching for points:" in message
    )
    assert "watching for watch streak: streaky (streamer)" in watch_message
    # A pending streak must not also be listed as a points watch, or the
    # dashboard/log appears to farm it for the lower-priority fallback reason.
    points_section = watch_message.split("Watching for points:", 1)[1].split(
        "; watching for drops:", 1
    )[0]
    assert "streaky" not in points_section


def test_source_priority_appends_omitted_sources():
    assert _normalize_streamer_source_priority([StreamerSource.BADGES]) == [
        StreamerSource.BADGES,
        StreamerSource.STREAMERS,
        StreamerSource.FOLLOWERS,
        StreamerSource.CATEGORIES,
        StreamerSource.WILDCARD_CATEGORIES,
    ]


def test_source_priority_default_order_sorts_wildcard_last():
    assert _normalize_streamer_source_priority([]) == [
        StreamerSource.STREAMERS,
        StreamerSource.FOLLOWERS,
        StreamerSource.CATEGORIES,
        StreamerSource.BADGES,
        StreamerSource.WILDCARD_CATEGORIES,
    ]


@pytest.mark.parametrize("value", [0, 3, True, "1", None])
def test_badge_drop_streamer_limit_rejects_values_other_than_one_or_two(caplog, value):
    assert _normalize_badge_drop_streamer_limit(value) == 1
    assert "badge_drop_streamer_limit must be either 1 or 2" in caplog.text


@pytest.mark.parametrize("value", [1, 2])
def test_badge_drop_streamer_limit_accepts_one_or_two(caplog, value):
    assert _normalize_badge_drop_streamer_limit(value) == value
    assert caplog.text == ""


def test_category_drop_pick_prefers_soonest_expiring_campaign(monkeypatch):
    # Discovered first (lower array index) but its campaign expires later -
    # discovery order must not win over expiration.
    slow_game = _watch_streamer(
        "later-deadline", from_category=True, drops_eligible=True
    )
    slow_game.stream.game_name = lambda: "Slow Game"
    urgent_game = _watch_streamer(
        "sooner-deadline", from_category=True, drops_eligible=True
    )
    urgent_game.stream.game_name = lambda: "Urgent Game"

    posted = _run_one_watch_iteration(
        monkeypatch,
        [slow_game, urgent_game],
        streams_watched=1,
        category_campaign_deadlines={
            "slow-game": datetime(2099, 1, 1),
            "urgent-game": datetime(2020, 1, 1),
        },
    )

    assert posted == ["https://spade.test/sooner-deadline"]


def test_drop_pick_stickiness_keeps_current_within_margin(monkeypatch):
    # The previously picked streamer's campaign expires 10 minutes later than
    # the best alternative - inside the stickiness margin, so no churn.
    current = _watch_streamer("current-pick", from_category=True, drops_eligible=True)
    current.stream.game_name = lambda: "Current Game"
    sooner = _watch_streamer("sooner-pick", from_category=True, drops_eligible=True)
    sooner.stream.game_name = lambda: "Sooner Game"

    posted = _run_one_watch_iteration(
        monkeypatch,
        [sooner, current],
        streams_watched=1,
        category_campaign_deadlines={
            "current-game": datetime(2099, 1, 2),
            "sooner-game": datetime(2099, 1, 1, 23, 50),
        },
        drop_pick_stickiness_minutes=15,
        last_drop_pick_streamer="current-pick",
    )

    assert posted == ["https://spade.test/current-pick"]


def test_drop_pick_stickiness_switches_when_alternative_beats_margin(monkeypatch):
    # The alternative's campaign expires 5 hours sooner - well beyond the
    # stickiness margin, so the pick must switch despite stickiness.
    current = _watch_streamer("current-pick", from_category=True, drops_eligible=True)
    current.stream.game_name = lambda: "Current Game"
    sooner = _watch_streamer("sooner-pick", from_category=True, drops_eligible=True)
    sooner.stream.game_name = lambda: "Sooner Game"

    posted = _run_one_watch_iteration(
        monkeypatch,
        [current, sooner],
        streams_watched=1,
        category_campaign_deadlines={
            "current-game": datetime(2099, 1, 2),
            "sooner-game": datetime(2099, 1, 1, 19, 0),
        },
        drop_pick_stickiness_minutes=15,
        last_drop_pick_streamer="current-pick",
    )

    assert posted == ["https://spade.test/sooner-pick"]


def test_drop_pick_stickiness_disabled_always_picks_soonest(monkeypatch):
    current = _watch_streamer("current-pick", from_category=True, drops_eligible=True)
    current.stream.game_name = lambda: "Current Game"
    sooner = _watch_streamer("sooner-pick", from_category=True, drops_eligible=True)
    sooner.stream.game_name = lambda: "Sooner Game"

    posted = _run_one_watch_iteration(
        monkeypatch,
        [sooner, current],
        streams_watched=1,
        category_campaign_deadlines={
            "current-game": datetime(2099, 1, 2),
            "sooner-game": datetime(2099, 1, 1, 23, 50),
        },
        drop_pick_stickiness_minutes=0,
        last_drop_pick_streamer="current-pick",
    )

    assert posted == ["https://spade.test/sooner-pick"]


def test_drop_pick_stickiness_updates_tracked_pick(monkeypatch):
    # The tracked pick must follow the actually watched streamer so the next
    # cycle's stickiness compares against the right campaign.
    current = _watch_streamer("current-pick", from_category=True, drops_eligible=True)
    current.stream.game_name = lambda: "Current Game"
    twitch_out = []
    _run_one_watch_iteration(
        monkeypatch,
        [current],
        streams_watched=1,
        drop_pick_stickiness_minutes=15,
        last_drop_pick_streamer="someone-else",
        twitch_out=twitch_out,
    )

    assert twitch_out[0].last_drop_pick_streamer == "current-pick"


def test_drop_pick_hold_keeps_current_while_drop_can_finish(monkeypatch):
    # A challenger whose campaign expires well beyond the stickiness margin
    # must still lose to the current pick while the current pick's game has an
    # in-progress drop that can finish before its campaign deadline.
    current = _watch_streamer("current-pick", from_category=True, drops_eligible=True)
    current.stream.game_name = lambda: "Current Game"
    sooner = _watch_streamer("sooner-pick", from_category=True, drops_eligible=True)
    sooner.stream.game_name = lambda: "Sooner Game"

    posted = _run_one_watch_iteration(
        monkeypatch,
        [current, sooner],
        streams_watched=2,
        category_campaign_deadlines={
            "current-game": datetime(2099, 1, 2),
            "sooner-game": datetime(2099, 1, 1, 19, 0),
        },
        drop_pick_stickiness_minutes=15,
        last_drop_pick_streamer="current-pick",
        drop_inventory_progress={"current-game": _drop_progress(current=10)},
        now=1_700_000_000,
    )

    assert posted == ["https://spade.test/current-pick"]


def test_drop_pick_hold_releases_when_drop_cannot_finish(monkeypatch):
    # When the in-progress drop needs more minutes than the campaign has left,
    # holding is pointless - the more urgent campaign must win the slot.
    current = _watch_streamer("current-pick", from_category=True, drops_eligible=True)
    current.stream.game_name = lambda: "Current Game"
    sooner = _watch_streamer("sooner-pick", from_category=True, drops_eligible=True)
    sooner.stream.game_name = lambda: "Sooner Game"

    deadline_in_minutes = 120
    # The deadlines are measured against the pass's ``now`` below
    # (1_700_000_000 = 2023-11-14 22:13:20 UTC), not the wall clock.
    now_utc = datetime(2023, 11, 14, 22, 13, 20)
    posted = _run_one_watch_iteration(
        monkeypatch,
        [current, sooner],
        streams_watched=2,
        category_campaign_deadlines={
            "current-game": now_utc + timedelta(minutes=deadline_in_minutes),
            "sooner-game": now_utc + timedelta(minutes=deadline_in_minutes // 2),
        },
        drop_pick_stickiness_minutes=15,
        last_drop_pick_streamer="current-pick",
        drop_inventory_progress={
            "current-game": (
                (
                    "campaign-1",
                    "Example campaign",
                    "drop-1",
                    "Example drop",
                    0,
                    220,
                    None,
                ),
            ),
        },
        now=1_700_000_000,
    )

    assert posted == ["https://spade.test/sooner-pick"]


def test_drop_pick_hold_yields_to_challenger_with_real_deadline_when_previous_has_none(
    monkeypatch,
):
    # The previous pick's game has an in-progress drop but no known campaign
    # deadline (absent from category_campaign_deadlines, so it evaluates to
    # datetime.max). A challenger with a real, known deadline must not lose
    # to a hold that has nothing to actually measure feasibility against -
    # otherwise the previous pick could hold the slot indefinitely while a
    # genuinely urgent campaign expires unclaimed.
    current = _watch_streamer("current-pick", from_category=True, drops_eligible=True)
    current.stream.game_name = lambda: "Current Game"
    sooner = _watch_streamer("sooner-pick", from_category=True, drops_eligible=True)
    sooner.stream.game_name = lambda: "Sooner Game"

    posted = _run_one_watch_iteration(
        monkeypatch,
        [current, sooner],
        streams_watched=2,
        category_campaign_deadlines={
            "sooner-game": utc_now() + timedelta(minutes=5),
        },
        drop_pick_stickiness_minutes=15,
        last_drop_pick_streamer="current-pick",
        drop_inventory_progress={"current-game": _drop_progress(current=10)},
        now=1_700_000_000,
    )

    assert posted == ["https://spade.test/sooner-pick"]


def test_drop_pick_hold_kept_when_both_previous_and_challenger_have_no_deadline(
    monkeypatch,
):
    # When neither the previous pick nor the challenger has a known campaign
    # deadline, the previous pick must still keep the slot - a regression
    # guard for the no-deadline-vs-no-deadline path, unaffected by threading
    # the challenger's deadline into the hold decision.
    current = _watch_streamer("current-pick", from_category=True, drops_eligible=True)
    current.stream.game_name = lambda: "Current Game"
    challenger = _watch_streamer(
        "challenger-pick", from_category=True, drops_eligible=True
    )
    challenger.stream.game_name = lambda: "Challenger Game"

    posted = _run_one_watch_iteration(
        monkeypatch,
        [current, challenger],
        streams_watched=2,
        category_campaign_deadlines={},
        drop_pick_stickiness_minutes=15,
        last_drop_pick_streamer="current-pick",
        drop_inventory_progress={"current-game": _drop_progress(current=10)},
        now=1_700_000_000,
    )

    assert posted == ["https://spade.test/current-pick"]


def test_drop_pick_survives_transient_eligibility_failure(monkeypatch):
    # A category refresh can leave the previously picked streamer with stale,
    # empty per-channel campaign state for a cycle. While its game still has
    # an in-progress drop in the inventory, the pick must not rotate to
    # another campaign. The failure is transient state, not a disabled
    # claim_drops setting - the hold requires claims to stay enabled.
    #
    # from_category=True is set here (in addition to from_wildcard_category)
    # to match real Streamer construction - wildcard streamers always also
    # carry from_category=True - because the streamers_index eligibility gate
    # only applies its __drops_condition/__previous_pick_still_farming check
    # to from_category=True streamers. Without it, this test would pass
    # trivially by bypassing the gate entirely rather than exercising the
    # rescue path it's meant to cover.
    current = _watch_streamer(
        "current-pick",
        from_category=True,
        from_wildcard_category=True,
        drops_eligible=True,
    )
    current.drops_condition = lambda *_args, **_kwargs: False
    current.stream.game_name = lambda: "Current Game"
    challenger = _watch_streamer(
        "challenger",
        from_category=True,
        from_wildcard_category=True,
        drops_eligible=True,
    )
    challenger.stream.game_name = lambda: "Challenger Game"

    posted = _run_one_watch_iteration(
        monkeypatch,
        [current, challenger],
        streams_watched=1,
        priority=[Priority.DROPS],
        category_campaign_deadlines={"current-game": datetime(2099, 1, 2)},
        drop_pick_stickiness_minutes=15,
        last_drop_pick_streamer="current-pick",
        drop_inventory_progress={"current-game": _drop_progress(current=10)},
        now=1_700_000_000,
    )

    assert posted == ["https://spade.test/current-pick"]


def test_watched_streamer_log_reports_held_drop_pick_as_drops(monkeypatch):
    # Regression (#144): the "watching for drops" label used the narrower
    # __drops_condition, so a category pick held through a transient
    # eligibility miss was watched for drops yet reported as "none".
    messages = []
    twitch_module = importlib.import_module("TwitchChannelPointsMiner.classes.Twitch")
    monkeypatch.setattr(
        twitch_module.logger,
        "info",
        lambda message, **kwargs: messages.append(message),
    )
    current = _watch_streamer("current-pick", from_category=True, drops_eligible=True)
    current.drops_condition = lambda *_args, **_kwargs: False
    current.stream.game_name = lambda: "Current Game"

    posted = _run_one_watch_iteration(
        monkeypatch,
        [current],
        streams_watched=1,
        priority=[Priority.DROPS],
        category_campaign_deadlines={"current-game": datetime(2099, 1, 2)},
        last_drop_pick_streamer="current-pick",
        drop_inventory_progress={"current-game": _drop_progress(current=10)},
        now=1_700_000_000,
    )

    assert posted == ["https://spade.test/current-pick"]
    watch_message = next(
        message for message in messages if "Watching for points:" in message
    )
    assert "watching for drops: current-pick (campaign drops;" in watch_message


def test_drop_pick_transient_hold_excludes_channel_ineligible_campaign(monkeypatch):
    # Same transient-eligibility scenario as above, but the only in-progress
    # drop for the game belongs to a campaign restricted to other channels.
    # The previous pick's channel cannot contribute to it, so the hold must
    # not apply - otherwise a channel-restricted campaign's progress could
    # keep an ineligible channel's watch slot.
    current = _watch_streamer(
        "current-pick",
        from_category=True,
        from_wildcard_category=True,
        drops_eligible=True,
    )
    current.drops_condition = lambda *_args, **_kwargs: False
    current.stream.game_name = lambda: "Current Game"
    challenger = _watch_streamer(
        "challenger",
        from_category=True,
        from_wildcard_category=True,
        drops_eligible=True,
    )
    challenger.stream.game_name = lambda: "Challenger Game"

    posted = _run_one_watch_iteration(
        monkeypatch,
        [current, challenger],
        streams_watched=1,
        priority=[Priority.DROPS],
        category_campaign_deadlines={"current-game": datetime(2099, 1, 2)},
        drop_pick_stickiness_minutes=15,
        last_drop_pick_streamer="current-pick",
        drop_inventory_progress={
            "current-game": _drop_progress(
                current=10, allowed_channels=("someone-else",)
            )
        },
        now=1_700_000_000,
    )

    assert posted == ["https://spade.test/challenger"]


def test_configured_and_followed_streamer_ranks_as_configured_by_default(monkeypatch):
    # A streamer the user configured that is also followed belongs to both the
    # STREAMERS and FOLLOWERS tiers; with the default order (STREAMERS first)
    # it must rank with the configured streamers, not be pushed behind them.
    both = _watch_streamer(
        "configured-and-followed", from_followers=True, explicitly_configured=True
    )
    configured = _watch_streamer("configured-only", explicitly_configured=True)

    posted = _run_one_watch_iteration(
        monkeypatch,
        [both, configured],
        streams_watched=1,
        priority=[Priority.ORDER],
    )

    assert posted == ["https://spade.test/configured-and-followed"]


def test_configured_and_followed_streamer_follows_user_source_priority(monkeypatch):
    # With FOLLOWERS ranked above STREAMERS the same overlapping streamer moves
    # up to the followed tier, even when a plain streamer is listed first.
    plain = _watch_streamer("plain", explicitly_configured=True)
    both = _watch_streamer(
        "configured-and-followed", from_followers=True, explicitly_configured=True
    )

    posted = _run_one_watch_iteration(
        monkeypatch,
        [plain, both],
        streams_watched=1,
        priority=[Priority.ORDER],
        source_priority=[StreamerSource.FOLLOWERS, StreamerSource.STREAMERS],
    )

    assert posted == ["https://spade.test/configured-and-followed"]


def test_badge_campaign_streamer_does_not_steal_preferred_category_slot(monkeypatch):
    # A badge-campaign streamer can also carry from_category=True in
    # production (badge-campaign streamers are built with from_category=True,
    # from_badge_campaign=True). Category-candidate selection must key off
    # tier membership (indexes_by_source[CATEGORIES]), not the from_category
    # attribute alone - otherwise a badge stream with an earlier-looking
    # deadline can win the shared discovered slot and the trim loop (which
    # does use tier membership) evicts the real category candidate instead,
    # since it no longer matches kept_discovered_index.
    badge = _watch_streamer(
        "badge-streamer",
        from_category=True,
        from_badge_campaign=True,
        drops_eligible=True,
    )
    category = _watch_streamer(
        "category-streamer", from_category=True, drops_eligible=True
    )

    posted = _run_one_watch_iteration(
        monkeypatch,
        [badge, category],
        streams_watched=2,
        priority=[Priority.DROPS],
        source_priority=[StreamerSource.CATEGORIES, StreamerSource.BADGES],
        # The badge stream's deadline looks more urgent than the real
        # category candidate's - under the bug, min(category_candidates, ...)
        # picks the badge streamer as kept_discovered_index and the trim loop
        # evicts the real category candidate.
        category_campaign_deadlines={
            "badge-streamer": utc_now() + timedelta(minutes=1),
            "category-streamer": utc_now() + timedelta(minutes=60),
        },
    )

    assert posted == ["https://spade.test/category-streamer"]


def test_badge_and_category_drop_streams_are_never_watched_together(monkeypatch):
    # Twitch credits Drops progress to only one watched channel at a time, and
    # badge campaigns are Drops campaigns too. With CATEGORIES ranked above
    # BADGES the category Drops stream keeps the drop slot and the badge
    # stream's slot goes to a points stream instead of splitting progress.
    category = _watch_streamer(
        "category-streamer", from_category=True, drops_eligible=True
    )
    badge = _watch_streamer(
        "badge-streamer",
        from_category=True,
        from_badge_campaign=True,
        drops_eligible=True,
    )
    followed = _watch_streamer("followed", from_followers=True)

    posted = _run_one_watch_iteration(
        monkeypatch,
        [category, badge, followed],
        streams_watched=2,
        priority=[Priority.DROPS, Priority.ORDER],
        source_priority=[
            StreamerSource.STREAMERS,
            StreamerSource.CATEGORIES,
            StreamerSource.BADGES,
            StreamerSource.FOLLOWERS,
        ],
    )

    assert posted == [
        "https://spade.test/category-streamer",
        "https://spade.test/followed",
    ]


def test_badge_drop_stream_wins_drop_slot_when_ranked_above_categories(monkeypatch):
    category = _watch_streamer(
        "category-streamer", from_category=True, drops_eligible=True
    )
    badge = _watch_streamer(
        "badge-streamer",
        from_category=True,
        from_badge_campaign=True,
        drops_eligible=True,
    )
    followed = _watch_streamer("followed", from_followers=True)

    posted = _run_one_watch_iteration(
        monkeypatch,
        [category, badge, followed],
        streams_watched=2,
        priority=[Priority.DROPS, Priority.ORDER],
        source_priority=[
            StreamerSource.BADGES,
            StreamerSource.CATEGORIES,
            StreamerSource.FOLLOWERS,
        ],
    )

    assert posted == [
        "https://spade.test/badge-streamer",
        "https://spade.test/followed",
    ]


def test_badge_drop_holder_is_recorded_as_drop_pick(monkeypatch):
    # Badge discovery keeps the recorded pick in its results; without it,
    # each badge check could hand the slot to another badge channel.
    badge = _watch_streamer(
        "badge-streamer",
        from_category=True,
        from_badge_campaign=True,
        drops_eligible=True,
    )
    twitch_out = []

    _run_one_watch_iteration(
        monkeypatch,
        [badge, _watch_streamer("followed", from_followers=True)],
        streams_watched=2,
        priority=[Priority.DROPS, Priority.ORDER],
        source_priority=[StreamerSource.BADGES, StreamerSource.FOLLOWERS],
        twitch_out=twitch_out,
    )

    assert twitch_out[0].last_drop_pick_streamer == "badge-streamer"


def test_badge_and_wildcard_drop_streams_are_never_watched_together(monkeypatch):
    wildcard = _watch_streamer(
        "wildcard-streamer", from_wildcard_category=True, drops_eligible=True
    )
    badge = _watch_streamer(
        "badge-streamer",
        from_category=True,
        from_badge_campaign=True,
        drops_eligible=True,
    )

    posted = _run_one_watch_iteration(
        monkeypatch,
        [wildcard, badge],
        streams_watched=2,
        priority=[Priority.DROPS],
        source_priority=[
            StreamerSource.BADGES,
            StreamerSource.WILDCARD_CATEGORIES,
        ],
    )

    assert posted == ["https://spade.test/badge-streamer"]


def test_only_one_badge_campaign_streamer_is_watched_per_cycle(monkeypatch):
    # Badge discovery adds a fresh live channel for the same campaign on each
    # refresh, so several badge-campaign streamers for one game can be online
    # at once. Only one may take a watch slot; the other slot goes to the
    # next non-discovered stream instead of a second badge channel.
    first_badge = _watch_streamer(
        "badge-one",
        from_category=True,
        from_badge_campaign=True,
        drops_eligible=True,
    )
    second_badge = _watch_streamer(
        "badge-two",
        from_category=True,
        from_badge_campaign=True,
        drops_eligible=True,
    )

    posted = _run_one_watch_iteration(
        monkeypatch,
        [first_badge, second_badge, _watch_streamer("explicit")],
        streams_watched=2,
        priority=[Priority.DROPS, Priority.ORDER],
        source_priority=[StreamerSource.BADGES, StreamerSource.STREAMERS],
    )

    assert posted == [
        "https://spade.test/badge-one",
        "https://spade.test/explicit",
    ]


def test_badge_streamer_without_eligible_campaign_is_not_watched_or_labelled_for_drops(
    monkeypatch,
):
    # Regression (#151): a badge-tier streamer whose drop eligibility is (0, N)
    # must neither take a watch slot nor appear under "watching for drops:".
    messages = []
    twitch_module = importlib.import_module("TwitchChannelPointsMiner.classes.Twitch")
    monkeypatch.setattr(
        twitch_module.logger,
        "info",
        lambda message, **kwargs: messages.append(message),
    )
    slug = Twitch.__new__(Twitch)._Twitch__slugify("badge-ineligible")

    posted = _run_one_watch_iteration(
        monkeypatch,
        [
            _watch_streamer(
                "badge-ineligible",
                from_category=True,
                from_badge_campaign=True,
                # The stream itself reports drops, so only the (0, 2)
                # eligibility below can keep this channel out.
                drops_eligible=True,
            ),
            _watch_streamer("explicit"),
        ],
        streams_watched=2,
        priority=[Priority.DROPS, Priority.ORDER],
        source_priority=[StreamerSource.BADGES, StreamerSource.STREAMERS],
        category_campaign_eligibility={
            ("special-events", "badge-ineligible"): (0, 2),
            (slug, "badge-ineligible"): (0, 2),
        },
    )

    assert posted == ["https://spade.test/explicit"]
    status_lines = [message for message in messages if "watching for drops:" in message]
    assert status_lines
    assert not any("badge-ineligible" in line for line in status_lines)


def test_drop_pick_transient_hold_releases_when_drop_cannot_finish(monkeypatch):
    # The transient-eligibility hold must apply the same feasibility check as
    # the stickiness hold: an in-progress drop that cannot finish before its
    # campaign deadline must not keep the previous pick's watch slot right up
    # until the deadline passes.
    current = _watch_streamer(
        "current-pick", from_wildcard_category=True, drops_eligible=True
    )
    current.drops_condition = lambda *_args, **_kwargs: False
    current.stream.game_name = lambda: "Current Game"
    challenger = _watch_streamer(
        "challenger", from_wildcard_category=True, drops_eligible=True
    )
    challenger.stream.game_name = lambda: "Challenger Game"

    posted = _run_one_watch_iteration(
        monkeypatch,
        [current, challenger],
        streams_watched=1,
        priority=[Priority.DROPS],
        # Needs 5 minutes (current=10, required=15) but the deadline is only
        # 2 minutes away: the drop cannot finish in time.
        category_campaign_deadlines={"current-game": utc_now() + timedelta(minutes=2)},
        drop_pick_stickiness_minutes=15,
        last_drop_pick_streamer="current-pick",
        drop_inventory_progress={"current-game": _drop_progress(current=10)},
        now=1_700_000_000,
    )

    assert posted == ["https://spade.test/challenger"]


def test_drop_pick_not_held_when_campaign_left_inventory(monkeypatch):
    # With no in-progress drop for its game, the transient hold must not keep
    # an otherwise ineligible streamer in the watch rotation.
    current = _watch_streamer(
        "current-pick", from_wildcard_category=True, drops_eligible=True
    )
    current.drops_condition = lambda *_args, **_kwargs: False
    current.stream.game_name = lambda: "Current Game"
    challenger = _watch_streamer(
        "challenger", from_wildcard_category=True, drops_eligible=True
    )
    challenger.stream.game_name = lambda: "Challenger Game"

    posted = _run_one_watch_iteration(
        monkeypatch,
        [current, challenger],
        streams_watched=1,
        priority=[Priority.DROPS],
        drop_pick_stickiness_minutes=15,
        last_drop_pick_streamer="current-pick",
        drop_inventory_progress={},
        now=1_700_000_000,
    )

    assert posted == ["https://spade.test/challenger"]


def test_drop_pick_not_held_when_channel_offline(monkeypatch):
    current = _watch_streamer(
        "current-pick", from_wildcard_category=True, drops_eligible=True
    )
    current.stream.game_name = lambda: "Current Game"
    current.is_online = False
    challenger = _watch_streamer(
        "challenger", from_wildcard_category=True, drops_eligible=True
    )
    challenger.stream.game_name = lambda: "Challenger Game"

    posted = _run_one_watch_iteration(
        monkeypatch,
        [current, challenger],
        streams_watched=1,
        priority=[Priority.DROPS],
        drop_pick_stickiness_minutes=15,
        last_drop_pick_streamer="current-pick",
        drop_inventory_progress={"current-game": _drop_progress(current=10)},
        now=1_700_000_000,
    )

    assert posted == ["https://spade.test/challenger"]


def test_drop_pick_hold_logs_reason(monkeypatch):
    messages = []
    twitch_module = importlib.import_module("TwitchChannelPointsMiner.classes.Twitch")
    monkeypatch.setattr(
        twitch_module.logger,
        "info",
        lambda message, **kwargs: messages.append(message),
    )

    current = _watch_streamer("current-pick", from_category=True, drops_eligible=True)
    current.stream.game_name = lambda: "Current Game"
    sooner = _watch_streamer("sooner-pick", from_category=True, drops_eligible=True)
    sooner.stream.game_name = lambda: "Sooner Game"

    _run_one_watch_iteration(
        monkeypatch,
        [current, sooner],
        streams_watched=2,
        category_campaign_deadlines={
            "current-game": datetime(2099, 1, 2),
            "sooner-game": datetime(2099, 1, 1, 19, 0),
        },
        drop_pick_stickiness_minutes=15,
        last_drop_pick_streamer="current-pick",
        drop_inventory_progress={"current-game": _drop_progress(current=10)},
        now=1_700_000_000,
    )

    selection_messages = [
        message
        for message in messages
        if "Selected" in message and "for drops" in message
    ]
    assert len(selection_messages) == 1
    assert "current-pick" in selection_messages[0]
    assert "holding in-progress drop 'Example drop'" in selection_messages[0]
    assert "campaign deadline in" in selection_messages[0]


def test_streak_priority_does_not_slot_discovered_streamers(monkeypatch):
    # Discovered category/wildcard/badge streamers are created with
    # watch_streak=False, so a freshly-online channel with a missing streak
    # can no longer grab a watch slot at the STREAK level - only explicitly
    # configured streamers (and enabled followed channels) do. The freed slot
    # then goes to the soonest-expiring campaign at the DROPS level.
    configured = _watch_streamer("configured-streak", watch_streak=True)
    streaky_fresh = _watch_streamer(
        "streaky-fresh", from_category=True, drops_eligible=True
    )
    streaky_fresh.settings.watch_streak = False
    streaky_fresh.stream.watch_streak_missing = True
    streaky_fresh.stream.game_name = lambda: "Later Game"
    soonest = _watch_streamer("category-soon", from_category=True, drops_eligible=True)
    soonest.stream.game_name = lambda: "Urgent Game"

    posted = _run_one_watch_iteration(
        monkeypatch,
        [configured, streaky_fresh, soonest],
        streams_watched=2,
        priority=[Priority.STREAK, Priority.DROPS],
        category_campaign_deadlines={
            "later-game": datetime(2099, 1, 3),
            "urgent-game": datetime(2099, 1, 1),
        },
    )

    assert posted == [
        "https://spade.test/configured-streak",
        "https://spade.test/category-soon",
    ]


def test_discovered_streamer_watch_streak_false_survives_defaults():
    # set_default_settings only fills None fields, so the watch_streak=False
    # passed at the discovered-streamer creation sites must survive the merge
    # with the user's global streamer settings (watch_streak=True here).
    original = getattr(Settings, "streamer_settings", None)
    Settings.streamer_settings = StreamerSettings(watch_streak=True)
    try:
        settings = set_default_settings(
            StreamerSettings(claim_drops=True, watch_streak=False),
            Settings.streamer_settings,
        )
    finally:
        Settings.streamer_settings = original

    assert settings.watch_streak is False


def test_followers_source_enabled_detection():
    miner = TwitchChannelPointsMiner.__new__(TwitchChannelPointsMiner)

    miner.configured_source_priority = None
    assert miner._followers_source_enabled() is True

    miner.configured_source_priority = [
        StreamerSource.STREAMERS,
        StreamerSource.CATEGORIES,
    ]
    assert miner._followers_source_enabled() is False

    miner.configured_source_priority = [StreamerSource.FOLLOWERS]
    assert miner._followers_source_enabled() is True


def test_drop_pick_logs_only_slotted_candidate_reason(monkeypatch):
    # A higher-priority allocation (FAVORITE) took the only watch slot for a
    # later-expiring category stream; the soonest-expiring eligible campaign
    # never competed for a slot. The log must not claim "soonest-expiring".
    messages = []
    twitch_module = importlib.import_module("TwitchChannelPointsMiner.classes.Twitch")
    monkeypatch.setattr(
        twitch_module.logger,
        "info",
        lambda message, **kwargs: messages.append(message),
    )

    urgent = _watch_streamer("urgent-drop", from_category=True, drops_eligible=True)
    urgent.stream.game_name = lambda: "Urgent Game"
    fav_later = _watch_streamer(
        "fav-later", from_category=True, drops_eligible=True, favorite=True
    )
    fav_later.stream.game_name = lambda: "Later Game"

    _run_one_watch_iteration(
        monkeypatch,
        [fav_later, urgent],
        streams_watched=1,
        priority=[Priority.FAVORITE, Priority.DROPS],
        category_campaign_deadlines={
            "urgent-game": datetime(2099, 1, 1),
            "later-game": datetime(2099, 1, 2),
        },
    )

    selection = [
        message
        for message in messages
        if "Selected" in message and "for drops" in message
    ]
    assert len(selection) == 1
    assert "fav-later" in selection[0]
    assert "only slotted category candidate" in selection[0]
    assert "urgent-drop" in selection[0]
    assert "soonest-expiring eligible stream (urgent-drop" in selection[0]
    assert "got no watch slot this cycle" in selection[0]
    assert "soonest-expiring of" not in selection[0]


def test_drop_pick_logs_slotted_subset_reason(monkeypatch):
    # Several slotted category streams plus an unslotted sooner-expiring one:
    # the reason must scope the expiration claim to the slotted subset and
    # name the unslotted campaign.
    messages = []
    twitch_module = importlib.import_module("TwitchChannelPointsMiner.classes.Twitch")
    monkeypatch.setattr(
        twitch_module.logger,
        "info",
        lambda message, **kwargs: messages.append(message),
    )

    urgent = _watch_streamer("urgent-drop", from_category=True, drops_eligible=True)
    urgent.stream.game_name = lambda: "Urgent Game"
    fav_a = _watch_streamer(
        "fav-a", from_category=True, drops_eligible=True, favorite=True
    )
    fav_a.stream.game_name = lambda: "Fav A Game"
    fav_b = _watch_streamer(
        "fav-b", from_category=True, drops_eligible=True, favorite=True
    )
    fav_b.stream.game_name = lambda: "Fav B Game"

    _run_one_watch_iteration(
        monkeypatch,
        [fav_b, fav_a, urgent],
        streams_watched=2,
        priority=[Priority.FAVORITE, Priority.DROPS],
        category_campaign_deadlines={
            "urgent-game": datetime(2099, 1, 1),
            "fav-a-game": datetime(2099, 1, 2),
            "fav-b-game": datetime(2099, 1, 3),
        },
    )

    selection = [
        message
        for message in messages
        if "Selected" in message and "for drops" in message
    ]
    assert len(selection) == 1
    assert "fav-a" in selection[0]
    assert (
        "soonest-expiring of 2 slotted category streams in 2 categories" in selection[0]
    )
    assert "1 eligible stream not slotted this cycle" in selection[0]
    assert "campaigns" not in selection[0]
    assert "urgent-drop" in selection[0]


def _drop_pick_selection(monkeypatch, streamers, deadlines, **kwargs):
    messages = []
    twitch_module = importlib.import_module("TwitchChannelPointsMiner.classes.Twitch")
    monkeypatch.setattr(
        twitch_module.logger,
        "info",
        lambda message, **kwargs: messages.append(message),
    )
    _run_one_watch_iteration(
        monkeypatch,
        streamers,
        category_campaign_deadlines=deadlines,
        **kwargs,
    )
    return [
        message
        for message in messages
        if "Selected" in message and "for drops" in message
    ]


def _category_streamers(*names_and_games, **kwargs):
    streamers = []
    for name, game in names_and_games:
        streamer = _watch_streamer(
            name, from_category=True, drops_eligible=True, **kwargs
        )
        streamer.stream.game_name = lambda game=game: game
        streamer.stream.game = {"displayName": game}
        streamers.append(streamer)
    return streamers


def test_drop_pick_log_counts_streams_of_one_category(monkeypatch):
    # #355: five live channels of one campaign are five streams in one
    # category, not "5 eligible campaigns", and with one shared deadline
    # "soonest-expiring" decides nothing.
    streamers = _category_streamers(
        *[(f"gta-{number}", "Grand Theft Auto VI") for number in range(1, 6)]
    )

    selection = _drop_pick_selection(
        monkeypatch,
        streamers,
        {"grand-theft-auto-vi": datetime(2099, 1, 1)},
        streams_watched=1,
    )

    assert len(selection) == 1
    assert "one of 5 eligible streams in 1 category (" in selection[0]
    assert "soonest-expiring" not in selection[0]
    assert "campaign" not in selection[0]
    assert "same deadline" not in selection[0]


def test_drop_pick_log_names_shared_deadline_across_categories(monkeypatch):
    streamers = _category_streamers(("first", "Game A"), ("second", "Game B"))

    selection = _drop_pick_selection(
        monkeypatch,
        streamers,
        {"game-a": datetime(2099, 1, 1), "game-b": datetime(2099, 1, 1)},
        streams_watched=1,
    )

    assert len(selection) == 1
    assert (
        "one of 2 eligible streams in 2 categories, all with the same deadline ("
        in selection[0]
    )
    assert "soonest-expiring" not in selection[0]


def test_drop_pick_log_names_no_known_deadline_across_categories(monkeypatch):
    streamers = _category_streamers(("first", "Game A"), ("second", "Game B"))

    selection = _drop_pick_selection(monkeypatch, streamers, {}, streams_watched=1)

    assert len(selection) == 1
    assert (
        "one of 2 eligible streams in 2 categories, none with a known deadline ("
        in selection[0]
    )
    assert "soonest-expiring" not in selection[0]


def test_drop_pick_log_keeps_soonest_expiring_for_different_deadlines(
    monkeypatch,
):
    streamers = _category_streamers(
        ("later-1", "Later Game"),
        ("later-2", "Later Game"),
        ("urgent", "Urgent Game"),
    )

    selection = _drop_pick_selection(
        monkeypatch,
        streamers,
        {"later-game": datetime(2099, 1, 2), "urgent-game": datetime(2099, 1, 1)},
        streams_watched=1,
    )

    assert len(selection) == 1
    assert "Selected urgent for drops" in selection[0]
    assert "soonest-expiring of 3 eligible streams in 2 categories (" in selection[0]


def test_drop_pick_log_counts_slotted_streams_with_one_deadline(monkeypatch):
    # The slotted variant of #355: two favorite streams of one category took
    # the slots, and an unslotted stream of another category is sooner.
    urgent = _category_streamers(("urgent-drop", "Urgent Game"))
    favorites = _category_streamers(
        ("fav-a", "Fav Game"), ("fav-b", "Fav Game"), favorite=True
    )

    selection = _drop_pick_selection(
        monkeypatch,
        [*favorites, *urgent],
        {"urgent-game": datetime(2099, 1, 1), "fav-game": datetime(2099, 1, 2)},
        streams_watched=2,
        priority=[Priority.FAVORITE, Priority.DROPS],
    )

    assert len(selection) == 1
    assert "one of 2 slotted category streams in 1 category (" in selection[0]
    assert "1 eligible stream not slotted this cycle" in selection[0]
    assert "soonest: urgent-drop" in selection[0]
    assert "soonest-expiring of" not in selection[0]


def test_drop_pick_log_only_slotted_candidate_ties_unslotted(monkeypatch):
    # The pick is the only slotted stream and the unslotted one, listed first,
    # shares its deadline: that stream is not "soonest-expiring", only as soon.
    unslotted = _category_streamers(("tied-drop", "Tied Game"))
    favorite = _category_streamers(("fav-tied", "Tied Game"), favorite=True)

    selection = _drop_pick_selection(
        monkeypatch,
        [*unslotted, *favorite],
        {"tied-game": datetime(2099, 1, 1)},
        streams_watched=1,
        priority=[Priority.FAVORITE, Priority.DROPS],
    )

    assert len(selection) == 1
    assert "Selected fav-tied for drops" in selection[0]
    assert "only slotted category candidate (fav-tied)" in selection[0]
    assert "eligible stream with the same deadline (tied-drop" in selection[0]
    assert "soonest-expiring" not in selection[0]


def test_drop_pick_log_only_slotted_candidate_no_known_deadlines(monkeypatch):
    # Neither the pick nor the unslotted stream has a known deadline: that is
    # not "the same deadline", and the unslotted one is not "soonest-expiring".
    unslotted = _category_streamers(("unslotted", "Fortnite"))
    favorite = _category_streamers(("fav-unknown", "Other Game"), favorite=True)

    selection = _drop_pick_selection(
        monkeypatch,
        [*unslotted, *favorite],
        {},
        streams_watched=1,
        priority=[Priority.FAVORITE, Priority.DROPS],
    )

    assert len(selection) == 1
    assert "only slotted category candidate (fav-unknown)" in selection[0]
    assert (
        "; eligible stream (unslotted (Fortnite: no known deadline)) got no "
        "watch slot" in selection[0]
    )
    assert "same deadline" not in selection[0]
    assert "soonest-expiring" not in selection[0]


def test_drop_pick_stickiness_hold_logs_stickiness_reason(monkeypatch):
    # Within the stickiness margin the previous pick keeps its slot over the
    # more urgent challenger - the log must attribute that to stickiness.
    messages = []
    twitch_module = importlib.import_module("TwitchChannelPointsMiner.classes.Twitch")
    monkeypatch.setattr(
        twitch_module.logger,
        "info",
        lambda message, **kwargs: messages.append(message),
    )

    current = _watch_streamer("current-pick", from_category=True, drops_eligible=True)
    current.stream.game_name = lambda: "Current Game"
    sooner = _watch_streamer("sooner-pick", from_category=True, drops_eligible=True)
    sooner.stream.game_name = lambda: "Sooner Game"

    _run_one_watch_iteration(
        monkeypatch,
        [sooner, current],
        streams_watched=1,
        category_campaign_deadlines={
            "current-game": datetime(2099, 1, 2),
            "sooner-game": datetime(2099, 1, 1, 23, 50),
        },
        drop_pick_stickiness_minutes=15,
        last_drop_pick_streamer="current-pick",
    )

    selection = [
        message
        for message in messages
        if "Selected" in message and "for drops" in message
    ]
    assert len(selection) == 1
    assert "current-pick" in selection[0]
    assert "held by stickiness" in selection[0]
    assert "sooner-pick" in selection[0]
    assert "soonest-expiring of" not in selection[0]


def test_category_drop_pick_logs_selection_reason_only_on_change(monkeypatch):
    messages = []
    twitch_module = importlib.import_module("TwitchChannelPointsMiner.classes.Twitch")
    monkeypatch.setattr(
        twitch_module.logger,
        "info",
        lambda message, **kwargs: messages.append(message),
    )
    monkeypatch.setattr(
        Twitch,
        "_Twitch__chuncked_sleep",
        lambda self, *args, **kwargs: setattr(self, "running", False),
    )

    fortnite = _watch_streamer(
        "brasil_fortnite", from_category=True, drops_eligible=True
    )
    fortnite.stream.game_name = lambda: "Fortnite"
    fortnite.stream.game = {"displayName": "Fortnite"}
    division = _watch_streamer(
        "nothingbutskillz", from_category=True, drops_eligible=True
    )
    division.stream.game_name = lambda: "The Division 2"
    division.stream.game = {"displayName": "The Division 2"}

    twitch_out = []
    _run_one_watch_iteration(
        monkeypatch,
        [division, fortnite],
        streams_watched=1,
        category_campaign_deadlines={
            "fortnite": datetime(2020, 1, 1),
            "the-division-2": datetime(2099, 1, 1),
        },
        twitch_out=twitch_out,
    )

    def selection_messages():
        return [m for m in messages if "Selected" in m and "for drops" in m]

    assert len(selection_messages()) == 1
    reason = selection_messages()[0]
    assert "brasil_fortnite" in reason
    assert "Fortnite" in reason
    assert "The Division 2" in reason

    # Re-running against the same, unchanged pick must not repeat the log line.
    messages.clear()
    twitch = twitch_out[0]
    twitch.running = True
    twitch.send_minute_watched_events(
        [division, fortnite],
        [Priority.ORDER],
        streams_watched=1,
        watch_event_transport="spade",
    )

    assert selection_messages() == []


def test_category_drop_pick_log_distinguishes_no_slot_from_no_eligible(monkeypatch):
    messages = []
    twitch_module = importlib.import_module("TwitchChannelPointsMiner.classes.Twitch")
    monkeypatch.setattr(
        twitch_module.logger,
        "info",
        lambda message, **kwargs: messages.append(message),
    )
    monkeypatch.setattr(
        Twitch,
        "_Twitch__chuncked_sleep",
        lambda self, *args, **kwargs: setattr(self, "running", False),
    )

    category_streamer = _watch_streamer(
        "queued-category", from_category=True, drops_eligible=True
    )
    category_streamer.stream.game_name = lambda: "Some Game"
    category_streamer.stream.game = {"displayName": "Some Game"}

    # First cycle: nothing else competes for the slot, so it gets watched
    # and logged normally.
    twitch_out = []
    _run_one_watch_iteration(
        monkeypatch,
        [category_streamer],
        streams_watched=2,
        twitch_out=twitch_out,
    )
    assert any(
        "Selected" in m and "for drops" in m and "queued-category" in m
        for m in messages
    )

    # Second cycle (same miner state): two explicit streamers now fill both
    # watch slots ahead of the category source, bumping the previously
    # eligible category stream out entirely - it never gets a chance to
    # watch, which is a different situation from "nothing is eligible".
    messages.clear()
    twitch = twitch_out[0]
    twitch.running = True
    twitch.send_minute_watched_events(
        [_watch_streamer("one"), _watch_streamer("two"), category_streamer],
        [Priority.ORDER],
        streams_watched=2,
        watch_event_transport="spade",
    )

    no_slot_messages = [m for m in messages if "eligible but no watch slot free" in m]
    assert len(no_slot_messages) == 1
    assert "queued-category" in no_slot_messages[0]
    assert "Some Game" in no_slot_messages[0]
    assert not any("Selected" in m and "for drops" in m for m in messages)
    assert not any("No category-discovered drop stream is" in m for m in messages)


def test_category_drop_pick_logs_when_first_candidate_appears_with_no_slot(
    monkeypatch,
):
    # Both "no eligible campaign at all" and "eligible but no watch slot
    # free" leave chosen_username as None - the dedup key must still treat
    # that transition as a change worth logging.
    messages = []
    twitch_module = importlib.import_module("TwitchChannelPointsMiner.classes.Twitch")
    monkeypatch.setattr(
        twitch_module.logger,
        "info",
        lambda message, **kwargs: messages.append(message),
    )
    monkeypatch.setattr(
        Twitch,
        "_Twitch__chuncked_sleep",
        lambda self, *args, **kwargs: setattr(self, "running", False),
    )

    def category_pick_messages():
        return [
            m
            for m in messages
            if ("Selected" in m and "for drops" in m)
            or "eligible but no watch slot free" in m
            or "No category-discovered drop stream is" in m
        ]

    # First cycle: no category streamer at all - no category-pick message
    # should be logged (the routine "Watching for points" line still is).
    twitch_out = []
    _run_one_watch_iteration(
        monkeypatch,
        [_watch_streamer("one"), _watch_streamer("two")],
        streams_watched=2,
        twitch_out=twitch_out,
    )
    assert category_pick_messages() == []

    # Second cycle (same miner state): an eligible category streamer shows
    # up, but both slots are still held by the explicit streamers - this is
    # a different situation from "nothing eligible" and must be logged.
    category_streamer = _watch_streamer(
        "late-arrival", from_category=True, drops_eligible=True
    )
    category_streamer.stream.game_name = lambda: "Late Game"
    category_streamer.stream.game = {"displayName": "Late Game"}

    twitch = twitch_out[0]
    twitch.running = True
    # This streamer didn't exist when _run_one_watch_iteration built the
    # eligibility cache from the first cycle's streamer list, so register it
    # directly - mirrors what a real category-discovery refresh would do.
    twitch.category_campaign_eligibility[("late-game", "late-arrival")] = (1, 1)
    twitch.send_minute_watched_events(
        [_watch_streamer("one"), _watch_streamer("two"), category_streamer],
        [Priority.ORDER],
        streams_watched=2,
        watch_event_transport="spade",
    )

    no_slot_messages = [m for m in messages if "eligible but no watch slot free" in m]
    assert len(no_slot_messages) == 1
    assert "late-arrival" in no_slot_messages[0]


def test_watch_iteration_polls_stream_segments_for_watched_streamers(monkeypatch):
    streamers = [
        _watch_streamer("alpha", explicitly_configured=True),
        _watch_streamer("bravo", explicitly_configured=True),
    ]
    polled = []
    monkeypatch.setattr(
        Twitch,
        "_poll_stream_segments",
        lambda self, streamer, drop_stream: polled.append(
            (streamer.username, drop_stream)
        ),
    )

    _run_one_watch_iteration(monkeypatch, streamers, streams_watched=2)

    # Points-only streams are passed through with drop_stream=False.
    assert polled == [("alpha", False), ("bravo", False)]


def test_minute_watched_error_does_not_skip_segment_polling(monkeypatch):
    streamers = [
        _watch_streamer("alpha", explicitly_configured=True),
        _watch_streamer("bravo", explicitly_configured=True),
    ]
    polled = []
    monkeypatch.setattr(
        Twitch,
        "_poll_stream_segments",
        lambda self, streamer, drop_stream: polled.append(streamer.username),
    )

    # The first spade POST raises an error the per-streamer handler does not
    # catch, which aborts the rest of the cycle.
    _run_one_watch_iteration(
        monkeypatch,
        streamers,
        streams_watched=2,
        post_side_effects=[ValueError("unexpected")],
    )

    assert polled == ["alpha", "bravo"]


def test_watch_iteration_marks_category_pick_as_drop_stream(monkeypatch):
    # A category-discovered Drops pick whose Stream campaigns Twitch did not
    # populate still fills the Drops slot, so its segments must be polled even
    # though the entity-level drops_condition() is False.
    category = _watch_streamer(
        "category-streamer", from_category=True, drops_eligible=True
    )
    # The harness seeds category eligibility from drops_condition(); after
    # that, model Twitch's private campaign query leaving Stream.campaigns
    # empty so the entity-level check is False.
    seed_eligibility = iter([True])
    category.drops_condition = lambda *_args, **_kwargs: next(seed_eligibility, False)
    streamers = [category, _watch_streamer("points-streamer")]
    polled = {}
    monkeypatch.setattr(
        Twitch,
        "_poll_stream_segments",
        lambda self, streamer, drop_stream: polled.__setitem__(
            streamer.username, drop_stream
        ),
    )

    _run_one_watch_iteration(
        monkeypatch,
        streamers,
        streams_watched=2,
        priority=[Priority.ORDER],
        source_priority=[StreamerSource.CATEGORIES, StreamerSource.STREAMERS],
    )

    assert polled["category-streamer"] is True
    assert polled["points-streamer"] is False


def _segment_twitch():
    twitch = Twitch.__new__(Twitch)
    twitch.user_agent = "test-agent"
    twitch.stream_segment_watchers = {}
    twitch.gql = SimpleNamespace()
    return twitch


def _segment_streamer(username="alice", broadcast_id="broadcast-1"):
    return SimpleNamespace(
        username=username, stream=SimpleNamespace(broadcast_id=broadcast_id)
    )


def test_poll_stream_segments_manages_watcher_lifecycle(monkeypatch):
    from TwitchChannelPointsMiner.classes.StreamSegmentWatcher import (
        StreamSegmentWatcher,
    )

    started = []
    monkeypatch.setattr(
        StreamSegmentWatcher, "start_poll", lambda self, now=None: started.append(self)
    )
    twitch = _segment_twitch()
    streamer = _segment_streamer()

    twitch._poll_stream_segments(streamer, True)
    watcher = twitch.stream_segment_watchers["alice"]
    assert isinstance(watcher, StreamSegmentWatcher)
    assert watcher.broadcast_id == "broadcast-1"
    assert started == [watcher]

    # Same broadcast reuses the watcher (and its dedup state).
    twitch._poll_stream_segments(streamer, True)
    assert twitch.stream_segment_watchers["alice"] is watcher

    # A new broadcast resets the watcher and releases the old one's session.
    closed = []
    monkeypatch.setattr(StreamSegmentWatcher, "close", lambda self: closed.append(self))
    streamer.stream.broadcast_id = "broadcast-2"
    twitch._poll_stream_segments(streamer, True)
    assert twitch.stream_segment_watchers["alice"] is not watcher
    assert twitch.stream_segment_watchers["alice"].broadcast_id == "broadcast-2"
    assert closed == [watcher]


def test_poll_stream_segments_keeps_watcher_when_broadcast_id_loads(monkeypatch):
    from TwitchChannelPointsMiner.classes.StreamSegmentWatcher import (
        StreamSegmentWatcher,
    )

    monkeypatch.setattr(StreamSegmentWatcher, "start_poll", lambda self, now=None: None)
    twitch = _segment_twitch()
    streamer = _segment_streamer(broadcast_id=None)

    twitch._poll_stream_segments(streamer, True)
    watcher = twitch.stream_segment_watchers["alice"]
    streamer.stream.broadcast_id = "broadcast-1"
    twitch._poll_stream_segments(streamer, True)

    assert twitch.stream_segment_watchers["alice"] is watcher
    assert watcher.broadcast_id == "broadcast-1"


def test_poll_stream_segments_skips_streams_without_drops(monkeypatch):
    from TwitchChannelPointsMiner.classes.StreamSegmentWatcher import (
        StreamSegmentWatcher,
    )

    started = []
    monkeypatch.setattr(
        StreamSegmentWatcher, "start_poll", lambda self, now=None: started.append(self)
    )
    twitch = _segment_twitch()

    twitch._poll_stream_segments(_segment_streamer(), False)

    assert twitch.stream_segment_watchers == {}
    assert started == []


def test_poll_stream_segments_is_noop_without_gql():
    twitch = Twitch.__new__(Twitch)
    twitch.user_agent = "test-agent"
    twitch.stream_segment_watchers = {}
    streamer = SimpleNamespace(
        username="alice", stream=SimpleNamespace(broadcast_id="broadcast-1")
    )

    twitch._poll_stream_segments(streamer, True)

    assert twitch.stream_segment_watchers == {}


def _explicit_drop_streamer(username, game):
    streamer = _watch_streamer(
        username, explicitly_configured=True, drops_eligible=True
    )
    streamer.stream.game_name = lambda: game
    return streamer


@pytest.mark.parametrize(
    "override, configured_slugs, expected",
    [
        # Without the override, source_priority alone decides: STREAMERS wins.
        (False, [], ["explicit-drops", "points"]),
        # With the override, an explicit streamer's Drops for a game outside the
        # configured category list rank below the category Drops stream.
        (True, [], ["category-streamer", "points"]),
        # The override does not apply to a game that is in the category list.
        (True, ["other-game"], ["explicit-drops", "points"]),
    ],
)
def test_explicit_streamer_drops_compete_for_the_single_drop_slot(
    monkeypatch, override, configured_slugs, expected
):
    explicit = _explicit_drop_streamer("explicit-drops", "Other Game")
    category = _watch_streamer(
        "category-streamer", from_category=True, drops_eligible=True
    )
    points = _watch_streamer("points", explicitly_configured=True)

    posted = _run_one_watch_iteration(
        monkeypatch,
        [explicit, category, points],
        streams_watched=2,
        priority=[Priority.DROPS, Priority.ORDER],
        source_priority=[StreamerSource.STREAMERS, StreamerSource.CATEGORIES],
        category_drops_override_streamers=override,
        configured_category_slugs=configured_slugs,
    )

    assert sorted(posted) == sorted(f"https://spade.test/{name}" for name in expected)


def test_two_explicit_drop_streamers_are_never_watched_together(monkeypatch):
    posted = _run_one_watch_iteration(
        monkeypatch,
        [
            _explicit_drop_streamer("drops-one", "Game One"),
            _explicit_drop_streamer("drops-two", "Game Two"),
            _watch_streamer("points", explicitly_configured=True),
        ],
        streams_watched=2,
        priority=[Priority.DROPS, Priority.ORDER],
    )

    assert posted == ["https://spade.test/drops-one", "https://spade.test/points"]


def test_override_leaves_explicit_drop_streamer_watched_without_category_rival(
    monkeypatch,
):
    posted = _run_one_watch_iteration(
        monkeypatch,
        [
            _explicit_drop_streamer("explicit-drops", "Other Game"),
            _watch_streamer("points", explicitly_configured=True),
        ],
        streams_watched=2,
        priority=[Priority.DROPS, Priority.ORDER],
        category_drops_override_streamers=True,
    )

    assert sorted(posted) == [
        "https://spade.test/explicit-drops",
        "https://spade.test/points",
    ]


def _drop_campaigns(*campaign_ids, channels=()):
    return [
        SimpleNamespace(
            id=campaign_id,
            name=campaign_id,
            game={"displayName": "Shared Game"},
            channels=list(channels),
            drops=[],
            has_watchable_drops=lambda: True,
        )
        for campaign_id in campaign_ids
    ]


def _reward_campaign_view(*drop_ids):
    # A reward campaign (quest) as one category's streams earn it: the groups
    # that count there (#348).
    [view] = _drop_campaigns("quest")
    view.reward_categories = [{"id": "1", "displayName": "Shared Game"}]
    view.drops = [SimpleNamespace(id=drop_id) for drop_id in drop_ids]
    view.watchable_drops = lambda: view.drops
    return [view]


def _quest_group(group_id, category_ids, subs=None, minutes=0):
    return {
        "id": group_id,
        "name": group_id,
        "track": None,
        "lane": None,
        "progressCriteria": {
            "requirementType": "WATCH",
            "requirements": {"minutesWatched": 60, "subs": subs},
            "isRepeatable": False,
            "repeatableConfig": None,
            "channels": None,
            "categories": [
                {"id": category_id, "displayName": f"Game {category_id}"}
                for category_id in category_ids
            ],
        },
        "rewards": [{"id": f"reward-{group_id}", "name": "Chest"}],
        "self": {
            "status": "IN_PROGRESS",
            "currentMinutesWatched": minutes,
            "currentSubs": 0,
            "grantCount": 0,
            "nextEligibleAt": None,
            "currentWindow": None,
        },
    }


def _quest_category_views(*groups):
    # The real entities, as the campaign sync hands each stream its
    # category's part of a reward campaign.
    campaign = Campaign(
        campaign_from_reward_groups(
            {
                "id": "quest",
                "name": "Quest",
                "startAt": "2020-01-01T00:00:00Z",
                "endAt": "2099-01-01T00:00:00Z",
                "game": None,
                "rewardGroups": list(groups),
            }
        )
    )
    for drop, group in zip(campaign.drops, groups):
        drop.update(
            {
                "hasPreconditionsMet": True,
                "currentMinutesWatched": group["self"]["currentMinutesWatched"],
                "currentSubs": 0,
                "dropInstanceID": None,
                "isClaimed": False,
            }
        )
    return {
        category["id"]: [campaign.in_reward_category(category)]
        for category in campaign.reward_categories
    }


@pytest.mark.parametrize(
    "unearnable_group",
    [
        # Needs a subscription the account has not made.
        _quest_group("group-sub", ["1"], subs=1),
        # Its minutes are in.
        _quest_group("group-done", ["1"], minutes=60),
    ],
)
def test_reward_group_watching_cannot_add_to_is_no_part_to_cover(
    monkeypatch, unearnable_group
):
    # The discovered pick's category also counts toward a group no stream can
    # add minutes to. The followed channel, in the other category of the
    # group both earn, misses nothing by not counting toward that one.
    messages = _capture_info(monkeypatch)
    views = _quest_category_views(
        unearnable_group, _quest_group("group-shared", ["1", "2"])
    )
    assert [drop.id for drop in views["1"][0].drops] == [
        unearnable_group["id"],
        "group-shared",
    ]
    category = _category_drop_streamer("category-streamer")
    category.stream.campaigns = views["1"]
    follower = _followed_drop_streamer("followed-streamer", views["2"])
    points = _watch_streamer("points", from_followers=True)

    _run_one_watch_iteration(
        monkeypatch,
        [category, follower, points],
        streams_watched=2,
        priority=[Priority.DROPS, Priority.ORDER],
        source_priority=[StreamerSource.CATEGORIES, StreamerSource.FOLLOWERS],
        drop_inventory_progress=_cover_progress(),
    )

    assert "category-streamer" not in _watched_for_drops(messages)
    assert "followed-streamer" in _watched_for_drops(messages)


@pytest.mark.parametrize(
    "followed_groups,pick_is_covered",
    [
        # The followed channel's category counts toward the same group.
        (("group-b",), True),
        # Or toward that group and another one.
        (("group-a", "group-b"), True),
        # It counts toward another group of the campaign: the discovered
        # pick's reward would get no progress from it.
        (("group-a",), False),
    ],
)
def test_reward_campaign_is_covered_only_by_a_stream_earning_the_same_groups(
    monkeypatch, followed_groups, pick_is_covered
):
    messages = _capture_info(monkeypatch)
    category = _category_drop_streamer("category-streamer")
    category.stream.campaigns = _reward_campaign_view("group-b")
    follower = _followed_drop_streamer(
        "followed-streamer", _reward_campaign_view(*followed_groups)
    )
    points = _watch_streamer("points", from_followers=True)

    _run_one_watch_iteration(
        monkeypatch,
        [category, follower, points],
        streams_watched=2,
        priority=[Priority.DROPS, Priority.ORDER],
        source_priority=[StreamerSource.CATEGORIES, StreamerSource.FOLLOWERS],
        drop_inventory_progress=_cover_progress(),
    )

    assert ("category-streamer" not in _watched_for_drops(messages)) is pick_is_covered


def test_watcher_reports_a_reward_drop_under_its_one_report_category(monkeypatch):
    # The stream is in the group's second category; the sync and the claim
    # report the drop under its first. A different category here would leave
    # a second, never-finished row in the report.
    saved = []
    monkeypatch.setattr(
        Twitch,
        "_Twitch__save_drop_progress_analytics",
        lambda self, drop, **kwargs: saved.append(
            (drop.id, kwargs.get("category_name_override"))
        ),
    )
    drop = SimpleNamespace(
        id="group#0",
        has_preconditions_met=True,
        is_claimed=False,
        is_printable=False,
        current_minutes_watched=12,
        minutes_required=60,
    )
    [quest] = _reward_campaign_view()
    quest.drops = [drop]
    quest.reward_drop_report_categories = {"group#0": "First Game"}
    [ordinary] = _drop_campaigns("drop-campaign")
    ordinary.drops = [SimpleNamespace(**{**vars(drop), "id": "drop-1"})]
    streamer = _category_drop_streamer("category-streamer")
    streamer.stream.campaigns = [quest, ordinary]

    class WithSavedProgress(list):
        def append(self, twitch):
            twitch.drop_progress_last_saved = {}
            super().append(twitch)

    _run_one_watch_iteration(
        monkeypatch,
        [streamer],
        streams_watched=1,
        priority=[Priority.DROPS, Priority.ORDER],
        post_side_effects=[SimpleNamespace(status_code=204)],
        twitch_out=WithSavedProgress(),
    )

    # A Drop campaign's drop is reported under the campaign's own game.
    assert saved == [("group#0", "First Game"), ("drop-1", None)]


def test_category_pick_evicted_by_badge_is_logged_as_no_free_slot(monkeypatch):
    messages = []
    twitch_module = importlib.import_module("TwitchChannelPointsMiner.classes.Twitch")
    monkeypatch.setattr(
        twitch_module.logger,
        "info",
        lambda message, **kwargs: messages.append(message),
    )
    category = _watch_streamer(
        "category-streamer", from_category=True, drops_eligible=True
    )
    badge = _watch_streamer(
        "badge-streamer",
        from_category=True,
        from_badge_campaign=True,
        drops_eligible=True,
    )

    posted = _run_one_watch_iteration(
        monkeypatch,
        [category, badge],
        streams_watched=2,
        priority=[Priority.DROPS],
        source_priority=[StreamerSource.BADGES, StreamerSource.CATEGORIES],
    )

    assert posted == ["https://spade.test/badge-streamer"]
    assert not any(
        "Selected" in message and "category-streamer" in message for message in messages
    )
    assert any(
        "eligible but no watch slot free" in message and "category-streamer" in message
        for message in messages
    )


def test_drop_streams_earning_the_same_unrestricted_campaigns_share_the_slot(
    monkeypatch,
):
    first = _explicit_drop_streamer("drops-one", "Shared Game")
    second = _explicit_drop_streamer("drops-two", "Shared Game")
    first.stream.campaigns = _drop_campaigns("campaign-a")
    second.stream.campaigns = _drop_campaigns("campaign-a")

    posted = _run_one_watch_iteration(
        monkeypatch,
        [first, second, _watch_streamer("points", explicitly_configured=True)],
        streams_watched=2,
        priority=[Priority.DROPS, Priority.ORDER],
    )

    assert posted == ["https://spade.test/drops-one", "https://spade.test/drops-two"]


def _capture_info(monkeypatch):
    messages = []
    twitch_module = importlib.import_module("TwitchChannelPointsMiner.classes.Twitch")
    monkeypatch.setattr(
        twitch_module.logger,
        "info",
        lambda message, **kwargs: messages.append(message),
    )
    return messages


def _category_drop_streamer(username, *campaign_ids):
    streamer = _watch_streamer(username, from_category=True, drops_eligible=True)
    streamer.stream.game_name = lambda: "Shared Game"
    streamer.stream.campaigns = _drop_campaigns(*campaign_ids)
    return streamer


def _followed_drop_streamer(
    username, campaigns, advertised=True, source="followers", channel_id="42"
):
    streamer = _watch_streamer(
        username,
        from_followers=source == "followers",
        explicitly_configured=source == "streamers",
        drops_eligible=True,
    )
    streamer.channel_id = channel_id
    streamer.stream.game_name = lambda: "Shared Game"
    streamer.stream.campaigns = campaigns
    # Campaign IDs Twitch's own channel query advertised for this broadcast.
    streamer.stream.channel_campaign_ids = (
        [campaign.id for campaign in campaigns] if advertised else []
    )
    return streamer


def _cover_progress():
    # Covering is only allowed while the stall check can watch the
    # game, which needs its progress in the inventory.
    return {"shared-game": _drop_progress()}


def _watched_for_drops(messages):
    lines = [message for message in messages if "watching for drops:" in message]
    return lines[-1].split("watching for drops:")[1] if lines else ""


@pytest.mark.parametrize(
    "follower_campaigns",
    [
        # The followed channel earns exactly the discovered pick's campaign.
        _drop_campaigns("campaign-a"),
        # Or every one of its campaigns plus another one.
        _drop_campaigns("campaign-a", "campaign-b"),
        # An extra campaign allow-listing the followed channel itself counts.
        _drop_campaigns("campaign-a") + _drop_campaigns("campaign-c", channels=("42",)),
    ],
)
@pytest.mark.parametrize(
    "source_priority",
    [
        [StreamerSource.CATEGORIES, StreamerSource.FOLLOWERS],
        [StreamerSource.FOLLOWERS, StreamerSource.CATEGORIES],
    ],
)
def test_followed_stream_covering_the_discovered_campaign_replaces_the_pick(
    monkeypatch, follower_campaigns, source_priority
):
    messages = _capture_info(monkeypatch)
    category = _category_drop_streamer("category-streamer", "campaign-a")
    follower = _followed_drop_streamer("followed-streamer", follower_campaigns)
    points = _watch_streamer("points", from_followers=True)
    twitch_out = []

    posted = _run_one_watch_iteration(
        monkeypatch,
        [category, follower, points],
        streams_watched=2,
        priority=[Priority.DROPS, Priority.ORDER],
        source_priority=source_priority,
        drop_inventory_progress=_cover_progress(),
        twitch_out=twitch_out,
    )

    # Whichever source ranks first, the followed channel earns the same Drop
    # and the points the user wants, so the discovered pick's slot goes to a
    # points stream.
    assert sorted(posted) == [
        "https://spade.test/followed-streamer",
        "https://spade.test/points",
    ]
    assert "category-streamer" not in _watched_for_drops(messages)
    assert any(
        "followed-streamer (followers) already earns the same Drops campaign(s)"
        in message
        and "skipping category-streamer (categories)" in message
        for message in messages
    )
    # The skipped pick was not starved of a slot.
    assert not any("no watch slot free" in message for message in messages)
    # It stays the remembered pick, so discovery keeps the same verified
    # channel for when the followed channel stops covering it, and the stall
    # check now watches the followed channel.
    assert twitch_out[0].last_drop_pick_streamer == "category-streamer"
    assert twitch_out[0].drop_slot_covering_streamer == "followed-streamer"


def test_covering_decision_is_logged_once_across_discovery_refreshes(monkeypatch):
    messages = _capture_info(monkeypatch)
    follower = _followed_drop_streamer(
        "followed-streamer", _drop_campaigns("campaign-a")
    )
    twitch_out = []
    _run_one_watch_iteration(
        monkeypatch,
        [_category_drop_streamer("category-one", "campaign-a"), follower],
        streams_watched=2,
        drop_inventory_progress=_cover_progress(),
        priority=[Priority.DROPS, Priority.ORDER],
        twitch_out=twitch_out,
    )
    twitch = twitch_out[0]

    # A discovery refresh offers a different channel for the same campaign.
    second = _category_drop_streamer("category-two", "campaign-a")
    twitch.category_campaign_eligibility[("shared-game", "category-two")] = (1, 1)
    twitch.running = True
    twitch.send_minute_watched_events(
        [second, follower],
        [Priority.DROPS, Priority.ORDER],
        streams_watched=2,
        watch_event_transport="spade",
    )

    # The second cycle made the same covering decision for the new channel.
    assert twitch.drop_slot_covering_streamer == "followed-streamer"
    assert "category-two" not in _watched_for_drops(messages)

    assert (
        len([message for message in messages if "already earns the same" in message])
        == 1
    )


def _stall_scenario(follower_campaign_ids):
    category = _category_drop_streamer("category-streamer", "campaign-a")
    category.stream.game_name = lambda: "Game"
    follower = _followed_drop_streamer(
        "followed-streamer", _drop_campaigns(*follower_campaign_ids)
    )
    follower.stream.game_name = lambda: "Game"
    follower.is_watching = True
    points = _watch_streamer("points", from_followers=True)
    return [category, follower, points]


@pytest.mark.parametrize(
    "source_priority, follower_campaign_ids",
    [
        ([StreamerSource.CATEGORIES, StreamerSource.FOLLOWERS], ("campaign-a",)),
        # Followers first is the default order.
        ([StreamerSource.FOLLOWERS, StreamerSource.CATEGORIES], ("campaign-a",)),
        (
            [StreamerSource.FOLLOWERS, StreamerSource.CATEGORIES],
            ("campaign-a", "campaign-b"),
        ),
    ],
)
def test_stalled_covering_stream_falls_back_to_the_slot_rules_without_covering(
    monkeypatch, caplog, source_priority, follower_campaign_ids
):
    run = {
        "streams_watched": 2,
        "priority": [Priority.DROPS, Priority.ORDER],
        "source_priority": source_priority,
        "drop_watch_health": _drop_watch_health("followed-streamer"),
        "now": 600,
    }
    twitch_out = []

    # The followed channel stood in for the discovered pick, but Twitch has
    # not credited it for the whole stall window.
    posted = _run_one_watch_iteration(
        monkeypatch,
        _stall_scenario(follower_campaign_ids),
        drop_inventory_progress={"game": _drop_progress()},
        drop_slot_covering_streamer="followed-streamer",
        twitch_out=twitch_out,
        **run,
    )

    # It stops covering the pick for the rest of the broadcast. It is not
    # benched, so it keeps its points slot; and the slots are what they
    # would be if covering did not exist (here: no inventory progress, so
    # no cover is allowed).
    assert "no longer replaces the discovered pick on this broadcast" in caplog.text
    twitch = twitch_out[0]
    assert twitch.drop_cover_revoked == {("game", "followed-streamer", None)}
    assert twitch.drop_slot_covering_streamer is None
    assert "https://spade.test/followed-streamer" in posted
    without_covering = _run_one_watch_iteration(
        monkeypatch, _stall_scenario(follower_campaign_ids), **run
    )
    assert sorted(posted) == sorted(without_covering)


def test_cover_revocation_lasts_for_the_broadcast(monkeypatch):
    scenario = _stall_scenario(("campaign-a",))
    follower = scenario[1]
    follower.stream.broadcast_id = "broadcast-1"
    run = {
        "streams_watched": 2,
        "priority": [Priority.DROPS, Priority.ORDER],
        "source_priority": [StreamerSource.CATEGORIES, StreamerSource.FOLLOWERS],
    }
    twitch_out = []
    _run_one_watch_iteration(
        monkeypatch,
        scenario,
        drop_inventory_progress={"game": _drop_progress()},
        drop_watch_health=_drop_watch_health("followed-streamer"),
        drop_slot_covering_streamer="followed-streamer",
        now=600,
        twitch_out=twitch_out,
        **run,
    )
    twitch = twitch_out[0]
    revoked = {("game", "followed-streamer", "broadcast-1")}
    assert twitch.drop_cover_revoked == revoked

    def next_cycle():
        twitch.running = True
        twitch.send_minute_watched_events(
            scenario, watch_event_transport="spade", **run
        )

    # Same broadcast: the cover stays revoked.
    next_cycle()
    assert twitch.drop_cover_revoked == revoked
    assert twitch.drop_slot_covering_streamer is None

    # A new broadcast gets a fresh chance to cover the pick.
    follower.stream.broadcast_id = "broadcast-2"
    next_cycle()
    assert twitch.drop_cover_revoked == set()
    assert twitch.drop_slot_covering_streamer == "followed-streamer"


def test_new_broadcast_clears_channel_advertised_campaigns():
    from TwitchChannelPointsMiner.classes.entities.Stream import Stream

    stream = Stream()
    stream.update("broadcast-1", "title", {}, [], 1)
    stream.channel_campaign_ids = ["campaign-a"]

    stream.update("broadcast-1", "title", {}, [], 2)
    assert stream.channel_campaign_ids == ["campaign-a"]

    stream.update("broadcast-2", "title", {}, [], 3)
    assert stream.channel_campaign_ids == []


def test_covering_stream_outside_the_capped_selection_replaces_the_pick(
    monkeypatch,
):
    category = _category_drop_streamer("category-streamer", "campaign-a")
    points = _watch_streamer("points", explicitly_configured=True)
    follower = _followed_drop_streamer(
        "followed-streamer", _drop_campaigns("campaign-a")
    )

    posted = _run_one_watch_iteration(
        monkeypatch,
        [category, points, follower],
        streams_watched=2,
        drop_inventory_progress=_cover_progress(),
        priority=[Priority.ORDER],
        source_priority=[
            StreamerSource.CATEGORIES,
            StreamerSource.STREAMERS,
            StreamerSource.FOLLOWERS,
        ],
    )

    # The followed channel missed the first two slots, but it takes the
    # discovered pick's place instead of being backfilled next to it.
    assert sorted(posted) == [
        "https://spade.test/followed-streamer",
        "https://spade.test/points",
    ]


def test_backfill_does_not_add_a_covering_stream_next_to_the_discovered_pick(
    monkeypatch,
):
    messages = _capture_info(monkeypatch)
    category = _category_drop_streamer("category-streamer", "campaign-a")
    first_points = _watch_streamer("points-one", explicitly_configured=True)
    second_points = _watch_streamer("points-two", explicitly_configured=True)
    follower = _followed_drop_streamer(
        "followed-streamer", _drop_campaigns("campaign-a")
    )

    posted = _run_one_watch_iteration(
        monkeypatch,
        [category, first_points, second_points, follower],
        streams_watched=3,
        drop_inventory_progress=_cover_progress(),
        priority=[Priority.ORDER],
        source_priority=[
            StreamerSource.CATEGORIES,
            StreamerSource.STREAMERS,
            StreamerSource.FOLLOWERS,
        ],
    )

    assert sorted(posted) == [
        "https://spade.test/followed-streamer",
        "https://spade.test/points-one",
        "https://spade.test/points-two",
    ]
    assert "category-streamer" not in _watched_for_drops(messages)


@pytest.mark.parametrize(
    "follower_kwargs, run_kwargs",
    [
        # The followed channel's campaign IDs came from the game-level
        # fallback, not its own channel query: Drops may not even be enabled
        # on that broadcast, so it cannot take over the verified pick.
        ({"advertised": False}, {}),
        # category_drops_override_streamers ranks the followed channel's
        # Drops (a game outside the configured categories) below the pick.
        ({}, {"category_drops_override_streamers": True}),
        # The stall check could not watch the followed channel: the
        # campaign has no progress in the inventory yet, or stall
        # detection is off.
        ({}, {"drop_inventory_progress": None}),
        ({}, {"drop_progress_stall_minutes": 0}),
    ],
)
def test_unproven_or_demoted_followed_stream_does_not_replace_the_pick(
    monkeypatch, follower_kwargs, run_kwargs
):
    category = _category_drop_streamer("category-streamer", "campaign-a")
    follower = _followed_drop_streamer(
        "followed-streamer", _drop_campaigns("campaign-a"), **follower_kwargs
    )
    points = _watch_streamer("points", from_followers=True)
    twitch_out = []

    posted = _run_one_watch_iteration(
        monkeypatch,
        [category, follower, points],
        streams_watched=2,
        priority=[Priority.DROPS, Priority.ORDER],
        source_priority=[StreamerSource.CATEGORIES, StreamerSource.FOLLOWERS],
        twitch_out=twitch_out,
        **{"drop_inventory_progress": _cover_progress(), **run_kwargs},
    )

    # Unchanged behavior: the discovered pick keeps the Drops slot.
    assert "https://spade.test/category-streamer" in posted
    assert twitch_out[0].last_drop_pick_streamer == "category-streamer"


def test_followed_stream_earning_part_of_the_campaigns_does_not_replace_the_pick(
    monkeypatch,
):
    category = _category_drop_streamer("category-streamer", "campaign-a", "campaign-b")
    # Only part of the discovered pick's campaigns: not a replacement.
    follower = _followed_drop_streamer(
        "followed-streamer", _drop_campaigns("campaign-a")
    )
    points = _watch_streamer("points", from_followers=True)

    posted = _run_one_watch_iteration(
        monkeypatch,
        [category, follower, points],
        streams_watched=2,
        priority=[Priority.DROPS, Priority.ORDER],
        source_priority=[StreamerSource.CATEGORIES, StreamerSource.FOLLOWERS],
        drop_inventory_progress=_cover_progress(),
    )

    assert posted == [
        "https://spade.test/category-streamer",
        "https://spade.test/points",
    ]


def test_stream_sharing_the_replaced_pick_is_evicted_by_a_larger_covering_set(
    monkeypatch,
):
    messages = _capture_info(monkeypatch)
    category = _category_drop_streamer("category-streamer", "campaign-a")
    # Shares campaign-a with the discovered pick, but its own channel query
    # did not advertise it, so it cannot replace the pick itself.
    configured = _followed_drop_streamer(
        "configured-streamer",
        _drop_campaigns("campaign-a"),
        advertised=False,
        source="streamers",
    )
    follower = _followed_drop_streamer(
        "followed-streamer", _drop_campaigns("campaign-a", "campaign-b")
    )

    posted = _run_one_watch_iteration(
        monkeypatch,
        [category, configured, follower],
        streams_watched=3,
        drop_inventory_progress=_cover_progress(),
        priority=[Priority.DROPS, Priority.ORDER],
        source_priority=[
            StreamerSource.CATEGORIES,
            StreamerSource.STREAMERS,
            StreamerSource.FOLLOWERS,
        ],
    )

    # Only identical campaign sets may share the Drops slot: if Twitch
    # credited the configured stream, campaign-b would get no progress.
    assert posted == ["https://spade.test/followed-streamer"]
    assert any(
        "Drops progress only counts on one channel at a time: keeping "
        "followed-streamer (followers), skipping configured-streamer (streamers)"
        in message
        for message in messages
    )


@pytest.mark.parametrize(
    "first_campaigns, second_campaigns",
    [
        # Same game, but each campaign is limited to listed channels.
        (
            _drop_campaigns("campaign-a", channels=("1",)),
            _drop_campaigns("campaign-b", channels=("2",)),
        ),
        # One restricted campaign on both streams is still not shareable.
        (
            _drop_campaigns("campaign-a", channels=("1", "2")),
            _drop_campaigns("campaign-a", channels=("1", "2")),
        ),
        # Different unrestricted campaigns.
        (_drop_campaigns("campaign-a"), _drop_campaigns("campaign-b")),
        # Unknown campaigns.
        ([], []),
    ],
)
def test_drop_streams_without_identical_unrestricted_campaigns_do_not_share(
    monkeypatch, first_campaigns, second_campaigns
):
    first = _explicit_drop_streamer("drops-one", "Shared Game")
    second = _explicit_drop_streamer("drops-two", "Shared Game")
    first.stream.campaigns = first_campaigns
    second.stream.campaigns = second_campaigns

    posted = _run_one_watch_iteration(
        monkeypatch,
        [first, second, _watch_streamer("points", explicitly_configured=True)],
        streams_watched=2,
        priority=[Priority.DROPS, Priority.ORDER],
    )

    assert posted == ["https://spade.test/drops-one", "https://spade.test/points"]


@pytest.mark.parametrize(
    "priority, expect_streak_stream",
    [
        ([Priority.STREAK, Priority.DROPS, Priority.ORDER], True),
        ([Priority.DROPS, Priority.ORDER], False),
    ],
)
def test_pending_watch_streak_keeps_a_second_drop_stream_when_streaks_prioritized(
    monkeypatch, priority, expect_streak_stream
):
    category = _watch_streamer(
        "category-streamer", from_category=True, drops_eligible=True
    )
    streak = _watch_streamer(
        "streak-streamer",
        explicitly_configured=True,
        drops_eligible=True,
        watch_streak=True,
    )
    streak.stream.game_name = lambda: "Other Game"
    points = _watch_streamer("points", explicitly_configured=True)

    posted = _run_one_watch_iteration(
        monkeypatch,
        [category, streak, points],
        streams_watched=2,
        priority=priority,
        source_priority=[StreamerSource.CATEGORIES, StreamerSource.STREAMERS],
        category_drops_override_streamers=True,
    )

    second = "streak-streamer" if expect_streak_stream else "points"
    assert posted == [
        "https://spade.test/category-streamer",
        f"https://spade.test/{second}",
    ]


def test_poll_stream_segments_logs_and_swallows_unexpected_errors(monkeypatch, caplog):
    from TwitchChannelPointsMiner.classes.StreamSegmentWatcher import (
        StreamSegmentWatcher,
    )

    def boom(self, now=None):
        raise ValueError("unexpected")

    monkeypatch.setattr(StreamSegmentWatcher, "start_poll", boom)
    twitch = _segment_twitch()

    with caplog.at_level("WARNING"):
        twitch._poll_stream_segments(_segment_streamer(), True)

    assert any(
        "Unable to request stream segments" in record.getMessage()
        and record.exc_info is not None
        for record in caplog.records
    )


def test_idle_stream_segment_watchers_are_forgotten():
    twitch = _segment_twitch()
    closed = []
    active = SimpleNamespace(is_idle=lambda now=None: False)
    idle = SimpleNamespace(is_idle=lambda now=None: True)
    idle.close = lambda: closed.append("idle")
    twitch.stream_segment_watchers = {"active": active, "idle": idle}

    twitch._forget_idle_stream_segment_watchers()

    assert twitch.stream_segment_watchers == {"active": active}
    assert closed == ["idle"]


def test_watch_status_interval_defaults_to_fifteen_minutes():
    mine_parameter = inspect.signature(TwitchChannelPointsMiner.mine).parameters[
        "watch_status_interval_minutes"
    ]
    watcher_parameter = inspect.signature(Twitch.send_minute_watched_events).parameters[
        "watch_status_interval_minutes"
    ]

    assert mine_parameter.default == 15
    assert watcher_parameter.default == 15


@pytest.mark.parametrize("value", [-1, True, "15", None, float("nan"), float("inf")])
def test_watch_status_interval_invalid_values_use_default(caplog, value):
    assert _normalize_watch_status_interval_minutes(value) == 15
    assert "watch_status_interval_minutes must be a non-negative number" in (
        caplog.text
    )


@pytest.mark.parametrize("value", [0, 2.5, 15, 60])
def test_watch_status_interval_valid_values_are_preserved(caplog, value):
    assert _normalize_watch_status_interval_minutes(value) == float(value)
    assert caplog.text == ""


def _watch_status_logger(monkeypatch):
    """Capture the status line's (level, message, extra) and pin the clock."""
    twitch_module = importlib.import_module("TwitchChannelPointsMiner.classes.Twitch")
    records = []
    for level in ("info", "debug"):
        monkeypatch.setattr(
            twitch_module.logger,
            level,
            lambda message, level=level, **kwargs: records.append(
                (level, message, kwargs.get("extra", {}))
            ),
        )
    clock = {"now": 1_000_000.0}
    monkeypatch.setattr(twitch_module.time, "monotonic", lambda: clock["now"])
    twitch = Twitch.__new__(Twitch)
    twitch.last_watch_status = None
    twitch.last_watch_status_logged_at = 0
    twitch.twitchdrops_app_campaigns = {}
    return twitch, records, clock


def _log_watch_status(
    twitch,
    streamers,
    sources=None,
    drop_indexes=(),
    interval_minutes=15,
):
    sources = sources or {}
    twitch._Twitch__log_watched_streamers(
        streamers,
        list(range(len(streamers))),
        lambda index: sources.get(index, StreamerSource.STREAMERS),
        is_drop_stream=lambda index: index in drop_indexes,
        interval_minutes=interval_minutes,
    )


def _campaign_streamer(username, campaign_name):
    streamer = _watch_streamer(username, from_category=True, drops_eligible=True)
    streamer.stream.game = {"displayName": "Example Game"}
    streamer.stream.campaigns = [
        SimpleNamespace(name=campaign_name, game={"displayName": "Example Game"})
    ]
    return streamer


def test_unchanged_watch_status_is_logged_once_then_at_debug(monkeypatch):
    twitch, records, clock = _watch_status_logger(monkeypatch)
    streamers = [_watch_streamer("one"), _watch_streamer("two")]

    _log_watch_status(twitch, streamers)
    clock["now"] += 20
    _log_watch_status(twitch, streamers)

    assert [level for level, _, _ in records] == ["info", "debug"]
    assert records[0][1] == records[1][1]
    assert records[0][1] == (
        "Watching for points: one (streamer), two (streamer); "
        "watching for drops: none; watching for watch streak: none"
    )


def test_watch_status_logs_change_in_points_list(monkeypatch):
    twitch, records, clock = _watch_status_logger(monkeypatch)

    _log_watch_status(twitch, [_watch_streamer("one"), _watch_streamer("two")])
    clock["now"] += 20
    _log_watch_status(twitch, [_watch_streamer("one"), _watch_streamer("three")])

    assert [level for level, _, _ in records] == ["info", "info"]
    assert "three (streamer)" in records[1][1]


def test_watch_status_logs_change_in_drops_list(monkeypatch):
    twitch, records, clock = _watch_status_logger(monkeypatch)
    streamers = [_campaign_streamer("one", "Alpha")]
    sources = {0: StreamerSource.CATEGORIES}

    _log_watch_status(twitch, streamers, sources)
    clock["now"] += 20
    _log_watch_status(twitch, streamers, sources, drop_indexes={0})

    assert [level for level, _, _ in records] == ["info", "info"]
    assert records[0][1].endswith(
        "watching for drops: none; watching for watch streak: none"
    )
    assert "Example Game drop campaign 'Alpha'" in records[1][1]


def test_watch_status_logs_change_in_watch_reason(monkeypatch):
    twitch, records, clock = _watch_status_logger(monkeypatch)
    streamers = [_watch_streamer("one")]

    _log_watch_status(twitch, streamers, {0: StreamerSource.STREAMERS})
    clock["now"] += 20
    _log_watch_status(twitch, streamers, {0: StreamerSource.FOLLOWERS})

    assert [level for level, _, _ in records] == ["info", "info"]
    assert "one (followed channel)" in records[1][1]


def test_watch_status_logs_change_in_campaign(monkeypatch):
    twitch, records, clock = _watch_status_logger(monkeypatch)
    sources = {0: StreamerSource.CATEGORIES}

    _log_watch_status(
        twitch, [_campaign_streamer("one", "Alpha")], sources, drop_indexes={0}
    )
    clock["now"] += 20
    _log_watch_status(
        twitch, [_campaign_streamer("one", "Beta")], sources, drop_indexes={0}
    )

    assert [level for level, _, _ in records] == ["info", "info"]
    assert "'Beta'" in records[1][1]


def test_watch_status_repeats_unchanged_line_after_interval(monkeypatch):
    twitch, records, clock = _watch_status_logger(monkeypatch)
    streamers = [_watch_streamer("one")]

    _log_watch_status(twitch, streamers)
    clock["now"] += 14 * 60
    _log_watch_status(twitch, streamers)
    clock["now"] += 60
    _log_watch_status(twitch, streamers)
    # The reminder restarts the interval.
    clock["now"] += 14 * 60
    _log_watch_status(twitch, streamers)
    clock["now"] += 60
    _log_watch_status(twitch, streamers)

    assert [level for level, _, _ in records] == [
        "info",
        "debug",
        "info",
        "debug",
        "info",
    ]


def test_watch_status_zero_interval_logs_only_on_change(monkeypatch):
    twitch, records, clock = _watch_status_logger(monkeypatch)
    streamers = [_watch_streamer("one")]

    _log_watch_status(twitch, streamers, interval_minutes=0)
    clock["now"] += 24 * 60 * 60
    _log_watch_status(twitch, streamers, interval_minutes=0)

    assert [level for level, _, _ in records] == ["info", "debug"]


def test_watch_status_skips_notifiers_and_uses_palette_color(monkeypatch):
    twitch, records, clock = _watch_status_logger(monkeypatch)
    streamers = [_watch_streamer("one")]

    _log_watch_status(twitch, streamers)
    clock["now"] += 20
    _log_watch_status(twitch, streamers)

    for _, message, extra in records:
        assert extra["event"] is Events.WATCH_STATUS
        for key in SKIP_NOTIFICATIONS:
            assert extra[key] is True
        # Not hard-coded in the message, so ColorPalette's WATCH_STATUS color
        # can replace it when colored=True.
        assert "\x1b[" not in message
        assert extra["default_color"] == WATCH_STATUS_COLOR
        assert WATCH_STATUS_COLOR == Fore.GREEN


class _FakeBanGQL:
    """Answers ChannelBanStatus checks from a dict and records each call."""

    def __init__(self, statuses=None, error=None):
        self.statuses = statuses or {}
        self.error = error
        self.calls = []

    def channel_ban_statuses(self, channel_ids):
        self.calls.append(list(channel_ids))
        if self.error is not None:
            raise self.error
        return {
            channel_id: self.statuses[channel_id]
            for channel_id in channel_ids
            if channel_id in self.statuses
        }


def _with_channel_id(streamer, channel_id):
    streamer.channel_id = channel_id
    return streamer


NOW = 1_800_000_000.0


def test_minute_watcher_skips_a_channel_the_account_is_banned_in(monkeypatch, caplog):
    gql = _FakeBanGQL(
        {"1": ChannelBanStatus(True, permanent=True), "2": ChannelBanStatus(False)}
    )
    twitch_out = []
    with caplog.at_level(logging.INFO):
        posted = _run_one_watch_iteration(
            monkeypatch,
            [
                _with_channel_id(_watch_streamer("banned"), "1"),
                _with_channel_id(_watch_streamer("allowed"), "2"),
            ],
            streams_watched=1,
            gql=gql,
            now=NOW,
            twitch_out=twitch_out,
        )

    assert posted == ["https://spade.test/allowed"]
    assert gql.calls == [["1", "2"]]
    assert (
        "Skipping banned for points and Drops: the account is banned in this channel"
        in caplog.text
    )
    status, next_check = twitch_out[0].channel_bans["1"]
    assert status.permanent is True
    assert next_check == NOW + 6 * 60 * 60
    assert twitch_out[0].channel_bans["2"][1] == NOW + 30 * 60


def test_a_banned_channel_does_not_take_the_drops_slot(monkeypatch):
    gql = _FakeBanGQL({"1": ChannelBanStatus(True, permanent=True)})
    posted = _run_one_watch_iteration(
        monkeypatch,
        [
            _with_channel_id(
                _watch_streamer(
                    "banned-drops", from_category=True, drops_eligible=True
                ),
                "1",
            ),
            _with_channel_id(
                _watch_streamer("open-drops", from_category=True, drops_eligible=True),
                "2",
            ),
        ],
        streams_watched=2,
        priority=[Priority.DROPS, Priority.ORDER],
        source_priority=[StreamerSource.CATEGORIES],
        gql=gql,
        now=NOW,
    )

    assert posted == ["https://spade.test/open-drops"]


def test_a_timeout_in_the_future_skips_the_channel_until_it_ends(monkeypatch):
    timeout = ChannelBanStatus(True, expires_at=NOW + 600)
    twitch_out = []
    posted = _run_one_watch_iteration(
        monkeypatch,
        [_with_channel_id(_watch_streamer("timed-out"), "1")],
        streams_watched=1,
        gql=_FakeBanGQL({"1": timeout}),
        now=NOW,
        twitch_out=twitch_out,
    )

    assert posted == []
    # Checked again when the timeout ends.
    assert twitch_out[0].channel_bans["1"][1] == NOW + 600


def test_a_timeout_that_has_ended_no_longer_skips_the_channel(monkeypatch):
    # The cached timeout ended before its scheduled recheck came round.
    gql = _FakeBanGQL()
    posted = _run_one_watch_iteration(
        monkeypatch,
        [_with_channel_id(_watch_streamer("was-timed-out"), "1")],
        streams_watched=1,
        gql=gql,
        channel_bans={
            "1": (ChannelBanStatus(True, expires_at=NOW - 1), NOW + 60),
        },
        now=NOW,
    )

    assert posted == ["https://spade.test/was-timed-out"]
    assert gql.calls == []


@pytest.mark.parametrize(
    "gql",
    [_FakeBanGQL(), _FakeBanGQL(error=RuntimeError("boom"))],
    ids=["no answer", "check raised"],
)
def test_a_failed_ban_check_never_skips_a_channel(monkeypatch, gql):
    twitch_out = []
    posted = _run_one_watch_iteration(
        monkeypatch,
        [_with_channel_id(_watch_streamer("unknown"), "1")],
        streams_watched=1,
        gql=gql,
        now=NOW,
        twitch_out=twitch_out,
    )

    assert posted == ["https://spade.test/unknown"]
    if gql.error is None:
        # Unknown, and checked again a few minutes later.
        assert twitch_out[0].channel_bans["1"] == (None, NOW + 5 * 60)


def test_a_failed_recheck_keeps_the_known_ban(monkeypatch):
    ban = ChannelBanStatus(True, permanent=True)
    twitch_out = []
    posted = _run_one_watch_iteration(
        monkeypatch,
        [_with_channel_id(_watch_streamer("banned"), "1")],
        streams_watched=1,
        gql=_FakeBanGQL(),
        channel_bans={"1": (ban, NOW - 1)},
        now=NOW,
        twitch_out=twitch_out,
    )

    assert posted == []
    assert twitch_out[0].channel_bans["1"] == (ban, NOW + 5 * 60)


def test_a_rediscovered_channel_keeps_its_known_ban(monkeypatch):
    # A new Streamer object for the same channel (category rediscovery) finds
    # the cached ban and isn't checked again before it is due.
    gql = _FakeBanGQL()
    posted = _run_one_watch_iteration(
        monkeypatch,
        [_with_channel_id(_watch_streamer("rediscovered"), "1")],
        streams_watched=1,
        gql=gql,
        channel_bans={
            "1": (ChannelBanStatus(True, permanent=True), NOW + 3600),
        },
        now=NOW,
    )

    assert posted == []
    assert gql.calls == []


def test_a_lifted_ban_is_logged_and_the_channel_watched_again(monkeypatch, caplog):
    with caplog.at_level(logging.INFO):
        posted = _run_one_watch_iteration(
            monkeypatch,
            [_with_channel_id(_watch_streamer("unbanned"), "1")],
            streams_watched=1,
            gql=_FakeBanGQL({"1": ChannelBanStatus(False)}),
            channel_bans={"1": (ChannelBanStatus(True, permanent=True), NOW)},
            now=NOW,
        )

    assert posted == ["https://spade.test/unbanned"]
    assert "unbanned can be watched again" in caplog.text


def test_the_same_ban_is_logged_only_once(monkeypatch, caplog):
    ban = ChannelBanStatus(True, permanent=True)
    with caplog.at_level(logging.INFO):
        _run_one_watch_iteration(
            monkeypatch,
            [_with_channel_id(_watch_streamer("banned"), "1")],
            streams_watched=1,
            gql=_FakeBanGQL({"1": ChannelBanStatus(True, permanent=True)}),
            channel_bans={"1": (ban, NOW)},
            now=NOW,
        )

    assert "Skipping banned" not in caplog.text


def test_ban_checks_skip_offline_channels_and_forget_departed_ones(monkeypatch):
    offline = _with_channel_id(_watch_streamer("offline"), "2")
    offline.is_online = False
    gql = _FakeBanGQL()
    twitch_out = []
    _run_one_watch_iteration(
        monkeypatch,
        [_with_channel_id(_watch_streamer("online"), "1"), offline],
        streams_watched=1,
        gql=gql,
        channel_bans={
            # Gone from the list: dropped unless a ban still applies.
            "9": (ChannelBanStatus(False), NOW + 60),
            "8": (ChannelBanStatus(True, permanent=True), NOW + 60),
        },
        now=NOW,
        twitch_out=twitch_out,
    )

    assert gql.calls == [["1"]]
    assert set(twitch_out[0].channel_bans) == {"1", "8"}


def test_minute_watched_skips_time_out_of_a_watch_slot(monkeypatch):
    clock = [1_000.0]
    monkeypatch.setattr(
        "TwitchChannelPointsMiner.classes.entities.Stream.time.monotonic",
        lambda: clock[0],
    )
    stream = Stream()

    for _ in range(3):
        stream.update_minute_watched()
        clock[0] += 20
    # The channel loses its watch slot for ten minutes, then gets it back.
    # The 20 seconds from the last post until the slot was lost count; the
    # ten minutes out of the slot don't.
    stream.pause_minute_watched()
    clock[0] += 600
    stream.update_minute_watched()
    clock[0] += 20
    stream.update_minute_watched()

    assert stream.minute_watched == pytest.approx(80 / 60, abs=1e-4)


def test_minute_watched_counts_single_cycle_slots(monkeypatch):
    # Two channels take turns holding one slot, a 20-second cycle each.
    clock = [1_000.0]
    monkeypatch.setattr(
        "TwitchChannelPointsMiner.classes.entities.Stream.time.monotonic",
        lambda: clock[0],
    )
    first, second = Stream(), Stream()

    for _ in range(45):
        first.update_minute_watched()
        clock[0] += 20
        first.pause_minute_watched()
        second.update_minute_watched()
        clock[0] += 20
        second.pause_minute_watched()

    # 45 slots of 20 seconds each: 15 minutes apiece.
    assert first.minute_watched == pytest.approx(15, abs=1e-3)
    assert second.minute_watched == pytest.approx(15, abs=1e-3)


def test_minute_watched_counts_at_most_a_minute_for_a_stalled_watcher(monkeypatch):
    clock = [1_000.0]
    monkeypatch.setattr(
        "TwitchChannelPointsMiner.classes.entities.Stream.time.monotonic",
        lambda: clock[0],
    )
    stream = Stream()
    stream.update_minute_watched()
    clock[0] += 600

    stream.update_minute_watched()

    assert stream.minute_watched == pytest.approx(1, abs=1e-4)


def test_watch_cycle_pauses_counters_of_unwatched_streams(monkeypatch):
    paused = []
    held = []
    watched = _watch_streamer("watched", points=100)
    waiting = _watch_streamer("waiting", points=50)
    for streamer in (watched, waiting):
        streamer.stream.pause_minute_watched = (
            lambda name=streamer.username: paused.append(name)
        )
        streamer.stream.hold_watch_slot = lambda name=streamer.username: held.append(
            name
        )

    _run_one_watch_iteration(
        monkeypatch,
        [watched, waiting],
        streams_watched=1,
        priority=[Priority.ORDER],
    )

    assert paused == ["waiting"]
    assert held == ["watched"]


def test_minute_watched_ignores_wall_clock_corrections(monkeypatch):
    # The wall clock steps back five minutes, then forward ten, between
    # posts 20 seconds apart: only the 40 seconds count.
    wall = [2_000_000_000.0]
    steady = [1_000.0]
    monkeypatch.setattr(
        "TwitchChannelPointsMiner.classes.entities.Stream.time.time",
        lambda: wall[0],
    )
    monkeypatch.setattr(
        "TwitchChannelPointsMiner.classes.entities.Stream.time.monotonic",
        lambda: steady[0],
    )
    stream = Stream()
    stream.update_minute_watched()
    wall[0] -= 300
    steady[0] += 20
    stream.update_minute_watched()
    wall[0] += 600
    steady[0] += 20

    stream.update_minute_watched()

    assert stream.minute_watched == pytest.approx(40 / 60, abs=1e-4)


def test_streamer_settings_keep_their_positional_order():
    settings = StreamerSettings(None, None, None, None, True, False, 1000)

    assert settings.watch_streak is True
    assert settings.favorite is False
    assert settings.points_limit == 1000
    assert settings.streak_only is None


def test_watch_streak_max_minutes_defaults_to_twenty():
    mine_parameter = inspect.signature(TwitchChannelPointsMiner.mine).parameters[
        "watch_streak_max_minutes"
    ]
    run_parameter = inspect.signature(TwitchChannelPointsMiner.run).parameters[
        "watch_streak_max_minutes"
    ]
    watcher_parameter = inspect.signature(Twitch.send_minute_watched_events).parameters[
        "watch_streak_max_minutes"
    ]

    assert mine_parameter.default == 20
    assert run_parameter.default == 20
    assert watcher_parameter.default == 20


@pytest.mark.parametrize("value", [11, 20, 45.5, 60])
def test_watch_streak_max_minutes_in_range_is_kept(caplog, value):
    assert _normalize_watch_streak_max_minutes(value) == float(value)
    assert caplog.text == ""


@pytest.mark.parametrize(
    "value, expected",
    [
        (0, 11),
        (10.9, 11),
        (61, 60),
        (600, 60),
        # Integers too large for a float.
        (10**1000, 60),
        (-(10**1000), 11),
    ],
)
def test_watch_streak_max_minutes_out_of_range_is_clamped(caplog, value, expected):
    assert _normalize_watch_streak_max_minutes(value) == expected
    assert "watch_streak_max_minutes must be between 11 and 60" in caplog.text


@pytest.mark.parametrize("value", [True, "20", None, float("nan"), float("inf")])
def test_watch_streak_max_minutes_invalid_values_use_default(caplog, value):
    assert _normalize_watch_streak_max_minutes(value) == 20
    assert "watch_streak_max_minutes must be a number of minutes" in caplog.text


@pytest.mark.parametrize("method", ["mine", "run"])
def test_watch_streak_max_minutes_is_the_last_parameter(method):
    # Appended so existing positional calls keep their meaning.
    parameters = list(
        inspect.signature(getattr(TwitchChannelPointsMiner, method)).parameters
    )

    # The stream source switches (#443) were appended after it the same way,
    # then wildcard_quests (#358), watch_event_transport (#564),
    # watch_pause_schedule (#566), push_transport (#565) and
    # watch_streak_retry_rounds (#566).
    assert parameters[-10:] == [
        "wildcard_category_pin_active",
        "watch_streak_max_minutes",
        "streamers_enabled",
        "categories_enabled",
        "followers_watch_streak",
        "wildcard_quests",
        "watch_event_transport",
        "watch_pause_schedule",
        "push_transport",
        "watch_streak_retry_rounds",
    ]


@pytest.mark.parametrize("method", ["mine", "run"])
def test_watch_streak_retry_rounds_is_the_last_parameter(method):
    parameters = inspect.signature(getattr(TwitchChannelPointsMiner, method)).parameters

    assert list(parameters)[-1] == "watch_streak_retry_rounds"
    assert parameters["watch_streak_retry_rounds"].default == 1


@pytest.mark.parametrize("value", range(1, 11))
def test_watch_streak_retry_rounds_in_range_is_kept(caplog, value):
    from TwitchChannelPointsMiner.TwitchChannelPointsMiner import (
        _normalize_watch_streak_retry_rounds,
    )

    assert _normalize_watch_streak_retry_rounds(value) == value
    assert caplog.text == ""


@pytest.mark.parametrize("value", [0, 11, -1, True, False, 2.0, "3", None])
def test_watch_streak_retry_rounds_invalid_values_use_default(caplog, value):
    from TwitchChannelPointsMiner.TwitchChannelPointsMiner import (
        _normalize_watch_streak_retry_rounds,
    )

    normalized = _normalize_watch_streak_retry_rounds(value)

    assert normalized == 1
    assert type(normalized) is int
    assert (
        "watch_streak_retry_rounds must be a whole number between 1 and 10; "
        "using the default value 1"
    ) in caplog.text


def test_minute_watched_reply_names_the_broadcast_it_was_posted_for(monkeypatch):
    # The streak state is reset for the next broadcast while the post is out:
    # the reply's watch time is the previous broadcast's.
    streamer = _watch_streamer("resetting", points=100)
    streamer.stream.watch_streak_broadcast_id = "broadcast-1"
    counted = []
    streamer.stream.update_minute_watched = lambda **kwargs: counted.append(kwargs)

    class AnsweredAfterTheReset:
        @property
        def status_code(self):
            streamer.stream.watch_streak_broadcast_id = "broadcast-2"
            return 204

    _run_one_watch_iteration(
        monkeypatch,
        [streamer],
        streams_watched=1,
        post_side_effects=[AnsweredAfterTheReset()],
    )

    assert counted == [{"broadcast_id": "broadcast-1"}]


def test_minute_watched_reply_for_a_previous_broadcast_is_not_counted(monkeypatch):
    clock = [1_000.0]
    monkeypatch.setattr(
        "TwitchChannelPointsMiner.classes.entities.Stream.time.monotonic",
        lambda: clock[0],
    )
    stream = Stream()
    stream.broadcast_id = "broadcast-2"
    stream.init_watch_streak()

    stream.update_minute_watched(broadcast_id="broadcast-1")
    clock[0] += 20
    stream.pause_minute_watched()
    stream.update_minute_watched(broadcast_id="broadcast-2")
    clock[0] += 20
    stream.update_minute_watched(broadcast_id="broadcast-2")

    assert stream.minute_watched == pytest.approx(20 / 60, abs=1e-4)
