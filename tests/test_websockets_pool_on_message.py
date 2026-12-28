import json
import os
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from TwitchChannelPointsMiner.classes.entities.Bet import DelayMode
from TwitchChannelPointsMiner.classes.entities.Message import Message
from TwitchChannelPointsMiner.classes.entities.Streamer import Streamer
from TwitchChannelPointsMiner.classes.Settings import Settings
from TwitchChannelPointsMiner.classes.WebSocketsPool import WebSocketsPool

POOL_MODULE = "TwitchChannelPointsMiner.classes.WebSocketsPool"


class FakeStreamer:
    def __init__(self, username, channel_id, on_is_online=None):
        self.username = username
        self.channel_id = channel_id
        self.on_is_online = on_is_online
        self.channel_points = 1000
        self.settings = SimpleNamespace(bet=SimpleNamespace(minimum_points=None))
        self.stream_up = 0
        self.calls = []

    @property
    def is_online(self):
        # Lets a test retire or reorder streamers in the middle of a message,
        # as another thread can while on_message runs.
        if self.on_is_online is not None:
            self.on_is_online()
        return True

    def set_balance(self, balance, payout=0, sent_ns=None):
        self.channel_points = balance

    def stream_up_elapsed(self):
        return True

    def get_prediction_window(self, prediction_window_seconds):
        return prediction_window_seconds

    def __getattr__(self, name):
        # Record calls to the other Streamer methods on_message uses.
        if name in {
            "set_offline",
            "update_history",
            "add_community_goal",
            "update_community_goal",
            "delete_community_goal",
        }:
            return lambda *args, **kwargs: self.calls.append(name)
        raise AttributeError(name)


class ReorderedAfterLookup(list):
    """A streamer list that another thread reorders as soon as it's read."""

    def __iter__(self):
        snapshot = list(super().__iter__())
        self.reverse()
        return iter(snapshot)


def _websocket(streamers):
    return SimpleNamespace(
        index=0,
        streamers=streamers,
        twitch=MagicMock(),
        events_predictions={},
        last_message_timestamp=None,
        last_message_type_channel=None,
    )


def _pubsub(topic, channel_id, message):
    message = {"server_time": 1700000000.0, **message}
    return json.dumps(
        {
            "type": "MESSAGE",
            "data": {"topic": f"{topic}.{channel_id}", "message": json.dumps(message)},
        }
    )


@pytest.fixture
def logger(monkeypatch):
    logger = MagicMock()
    monkeypatch.setattr(f"{POOL_MODULE}.logger", logger)
    return logger


@pytest.mark.parametrize(
    "change_list",
    [
        pytest.param(lambda streamers: streamers.pop(0), id="shrunk"),
        pytest.param(lambda streamers: streamers.reverse(), id="reordered"),
    ],
)
def test_on_message_keeps_its_streamer_when_the_list_changes_mid_message(
    logger, change_list
):
    # #170: on_message looked the streamer up by position once, then indexed the
    # shared list again. Retiring or reordering streamers in between credited
    # the message to another channel or raised IndexError.
    streamers = []
    first = FakeStreamer("first", "1")
    target = FakeStreamer("target", "2", on_is_online=lambda: change_list(streamers))
    streamers.extend([first, target])

    WebSocketsPool.on_message(
        _websocket(streamers),
        _pubsub("video-playback-by-id", "2", {"type": "stream-down"}),
    )

    assert target.calls == ["set_offline"]
    assert first.calls == []
    logger.error.assert_not_called()


def test_stream_down_is_applied_under_the_channel_state_lock(logger):
    # A refresh applies its reply under the same lock, so the two never
    # interleave.
    import threading

    from TwitchChannelPointsMiner.classes.entities.Streamer import streamer_state_lock

    target = FakeStreamer("lock-target", "2")
    held = []

    def probe():
        acquired = streamer_state_lock("lock-target").acquire(blocking=False)
        if acquired:
            streamer_state_lock("lock-target").release()
        held.append(not acquired)

    def set_offline():
        thread = threading.Thread(target=probe)
        thread.start()
        thread.join(timeout=5)
        target.calls.append("set_offline")

    target.set_offline = set_offline

    WebSocketsPool.on_message(
        _websocket([target]),
        _pubsub("video-playback-by-id", "2", {"type": "stream-down"}),
    )

    assert target.calls == ["set_offline"]
    assert held == [True]


@pytest.mark.parametrize(
    ("online_at", "expected_calls", "expected_refreshes"),
    [
        pytest.param(1700000000.0 + 30, [], 1, id="sent-before-online"),
        # Within two minutes either way, the two clocks can't tell: rechecked.
        pytest.param(1700000000.0 - 90, [], 1, id="within-the-clock-margin"),
        pytest.param(1700000000.0 - 3 * 60, ["set_offline"], 0, id="sent-after-online"),
        pytest.param(0, ["set_offline"], 0, id="online-time-unknown"),
    ],
)
def test_stream_down_sent_before_the_streamer_went_online_is_rechecked(
    logger, online_at, expected_calls, expected_refreshes
):
    # A's stream-down was delayed (or sent while the refresh that found B
    # was in flight). It may not be B's, so B isn't ended on it: the next
    # online check asks Twitch.
    from TwitchChannelPointsMiner.classes.entities.Streamer import Streamer

    target = FakeStreamer("predates-target", "2")
    target.online_at = online_at
    target.sent_before_online = lambda sent_at: Streamer.sent_before_online(
        target, sent_at
    )
    refreshes = []
    target.stream = SimpleNamespace(request_refresh=lambda: refreshes.append(1))

    WebSocketsPool.on_message(
        _websocket([target]),
        _pubsub("video-playback-by-id", "2", {"type": "stream-down"}),
    )

    assert target.calls == expected_calls
    assert len(refreshes) == expected_refreshes
    logger.error.assert_not_called()


@pytest.fixture
def host_not_on_utc():
    """Run with the host's local time away from UTC, where time.tzset()
    exists (not on Windows)."""
    if not hasattr(time, "tzset"):
        yield
        return
    previous = os.environ.get("TZ")
    os.environ["TZ"] = "America/New_York"
    time.tzset()
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = previous
        time.tzset()


@pytest.mark.parametrize(
    "timestamp",
    [
        pytest.param("2023-11-14T22:13:20.000000Z", id="utc"),
        pytest.param("2023-11-14T23:13:20+01:00", id="offset"),
        # Read as UTC, not as the host's local time.
        pytest.param("2023-11-14T22:13:20", id="no-offset"),
    ],
)
def test_points_earned_passes_twitch_send_time_with_the_award(
    logger, monkeypatch, host_not_on_utc, timestamp
):
    # The award's send time tells a late award for an earlier broadcast
    # from one for the broadcast now online.
    monkeypatch.setattr(f"{POOL_MODULE}.Settings.enable_analytics", False)
    monkeypatch.setattr(f"{POOL_MODULE}.is_drop_discovered", lambda streamer: False)
    target = FakeStreamer("award-target", "2")
    awards = []
    target.update_history = lambda *args, **kwargs: awards.append((args, kwargs))

    WebSocketsPool.on_message(
        _websocket([target]),
        _pubsub(
            "community-points-user-v1",
            "2",
            {
                "type": "points-earned",
                "data": {
                    "timestamp": timestamp,
                    "balance": {"balance": 1450, "channel_id": "2"},
                    "point_gain": {"total_points": 450, "reason_code": "WATCH_STREAK"},
                },
            },
        ),
    )

    assert awards == [
        (("WATCH_STREAK", 450), {"awarded_at": 1700000000.0}),
    ]


GOAL = {
    "id": "goal-1",
    "title": "Goal",
    "is_in_stock": True,
    "points_contributed": 0,
    "goal_amount": 100,
    "per_stream_maximum_user_contribution": 10,
    "status": "STARTED",
}


@pytest.mark.parametrize(
    ("topic", "message", "twitch_call", "streamer_calls"),
    [
        pytest.param(
            "community-points-user-v1",
            {
                "type": "claim-available",
                "data": {"claim": {"id": "claim-1", "channel_id": "1"}},
            },
            "claim_bonus",
            [],
            id="bonus",
        ),
        pytest.param(
            "video-playback-by-id",
            {"type": "viewcount"},
            "check_streamer_online",
            [],
            id="viewcount",
        ),
        pytest.param(
            "raid",
            {"type": "raid_update_v2", "raid": {"id": "r", "target_login": "x"}},
            "update_raid",
            [],
            id="raid",
        ),
        pytest.param(
            "community-moments-channel-v1",
            {"type": "active", "data": {"moment_id": "m"}},
            "claim_moment",
            [],
            id="moment",
        ),
        pytest.param(
            "community-points-channel-v1",
            {"type": "community-goal-created", "data": {"community_goal": GOAL}},
            "contribute_to_community_goals",
            ["add_community_goal"],
            id="goal-created",
        ),
        pytest.param(
            "community-points-channel-v1",
            {"type": "community-goal-updated", "data": {"community_goal": GOAL}},
            "contribute_to_community_goals",
            ["update_community_goal"],
            id="goal-updated",
        ),
        pytest.param(
            "community-points-channel-v1",
            {"type": "community-goal-deleted", "data": {"community_goal": GOAL}},
            None,
            ["delete_community_goal"],
            id="goal-deleted",
        ),
    ],
)
def test_on_message_acts_on_its_streamer_after_the_list_is_reordered(
    logger, topic, message, twitch_call, streamer_calls
):
    target = FakeStreamer("target", "1")
    other = FakeStreamer("other", "2")
    streamers = ReorderedAfterLookup([target, other])
    websocket = _websocket(streamers)

    WebSocketsPool.on_message(websocket, _pubsub(topic, "1", message))

    # The lookup really did see the list change under it.
    assert streamers[0] is other
    if twitch_call is not None:
        call = getattr(websocket.twitch, twitch_call)
        call.assert_called_once()
        assert call.call_args.args[0] is target
    assert target.calls == streamer_calls
    assert other.calls == []
    logger.error.assert_not_called()


def test_on_message_bets_for_its_streamer_after_the_list_is_reordered(
    monkeypatch, logger
):
    event_prediction = MagicMock()
    event_prediction.closing_bet_after.return_value = 5
    event_prediction_class = MagicMock(return_value=event_prediction)
    timer = MagicMock()
    monkeypatch.setattr(f"{POOL_MODULE}.EventPrediction", event_prediction_class)
    monkeypatch.setattr(f"{POOL_MODULE}.Timer", timer)
    target = FakeStreamer("target", "1")
    other = FakeStreamer("other", "2")
    streamers = ReorderedAfterLookup([target, other])
    websocket = _websocket(streamers)

    WebSocketsPool.on_message(
        websocket,
        _pubsub(
            "predictions-channel-v1",
            "1",
            {
                "type": "event-created",
                "data": {
                    "timestamp": "2026-10-30T12:00:00Z",
                    "event": {
                        "id": "event-1",
                        "status": "ACTIVE",
                        "title": "Who wins?",
                        "created_at": "2026-10-30T12:00:00Z",
                        "prediction_window_seconds": 60,
                        "outcomes": [],
                    },
                },
            },
        ),
    )

    assert streamers[0] is other
    assert event_prediction_class.call_args.args[0] is target
    assert websocket.events_predictions == {"event-1": event_prediction}
    timer.return_value.start.assert_called_once()
    logger.error.assert_not_called()


class _DelayedStreamer(FakeStreamer):
    """A streamer whose bet target comes from the real delay-mode rules."""

    def __init__(self, delay_mode, delay):
        super().__init__("target", "1")
        self.settings = SimpleNamespace(
            bet=SimpleNamespace(minimum_points=None, delay_mode=delay_mode, delay=delay)
        )

    def get_prediction_window(self, prediction_window_seconds):
        return Streamer.get_prediction_window(self, prediction_window_seconds)


# docs/predictions.md (DelayMode): the bet is scheduled only while the target
# time is still later than the "event-created" message's timestamp. The
# FROM_START cap and FROM_END floor themselves are pinned by
# tests/test_streamer.py::test_prediction_window_modes.
@pytest.mark.parametrize(
    ("delay_mode", "delay", "seconds_after_opening", "expected_start_after"),
    [
        pytest.param(DelayMode.FROM_START, 20, 5, 15, id="from-start-ahead"),
        pytest.param(DelayMode.FROM_START, 20, 30, None, id="from-start-passed"),
        pytest.param(DelayMode.FROM_START, 20, 20, None, id="from-start-exactly-now"),
        pytest.param(DelayMode.FROM_START, 90, 50, 10, id="from-start-capped"),
        pytest.param(DelayMode.FROM_END, 20, 30, 10, id="from-end-ahead"),
        pytest.param(DelayMode.FROM_END, 90, 1, None, id="from-end-longer-than-window"),
    ],
)
def test_on_message_schedules_a_prediction_only_while_its_target_is_ahead(
    monkeypatch, logger, delay_mode, delay, seconds_after_opening, expected_start_after
):
    timer = MagicMock()
    monkeypatch.setattr(f"{POOL_MODULE}.Timer", timer)
    streamer = _DelayedStreamer(delay_mode, delay)
    websocket = _websocket([streamer])

    WebSocketsPool.on_message(
        websocket,
        _pubsub(
            "predictions-channel-v1",
            "1",
            {
                "type": "event-created",
                "data": {
                    "timestamp": f"2026-10-30T12:00:{seconds_after_opening:02d}Z",
                    "event": {
                        "id": "event-1",
                        "status": "ACTIVE",
                        "title": "Who wins?",
                        "created_at": "2026-10-30T12:00:00Z",
                        "prediction_window_seconds": 60,
                        "outcomes": [],
                    },
                },
            },
        ),
    )

    if expected_start_after is None:
        assert websocket.events_predictions == {}
        timer.assert_not_called()
    else:
        assert list(websocket.events_predictions) == ["event-1"]
        timer.assert_called_once()
        assert timer.call_args.args[0] == expected_start_after
        timer.return_value.start.assert_called_once()
    logger.error.assert_not_called()


def test_on_message_records_a_prediction_result_for_its_streamer_after_the_list_is_reordered(
    logger,
):
    event_prediction = MagicMock(
        bet_confirmed=True, result={"type": "WIN", "string": "WIN"}
    )
    event_prediction.parse_result.return_value = {
        "gained": 10,
        "placed": 5,
        "won": 15,
    }
    event_prediction.bet.get_decision.return_value = {"title": "A", "color": "BLUE"}
    event_prediction.bet.decision = {"choice": "A"}
    # Reported on this thread: no bet request of the miner's is waiting.
    event_prediction.miner_bet_pending.return_value = False
    event_prediction.placed_choice.return_value = None
    target = FakeStreamer("target", "1")
    other = FakeStreamer("other", "2")
    streamers = ReorderedAfterLookup([target, other])
    websocket = _websocket(streamers)
    websocket.events_predictions["event-1"] = event_prediction

    WebSocketsPool.on_message(
        websocket,
        _pubsub(
            "predictions-user-v1",
            "99",
            {
                "type": "prediction-result",
                "data": {
                    "timestamp": "2026-10-30T12:05:00Z",
                    "prediction": {
                        "event_id": "event-1",
                        "channel_id": "1",
                        "result": {"type": "WIN", "points_won": 15},
                    },
                },
            },
        ),
    )

    assert streamers[0] is other
    assert target.calls == ["update_history", "update_history"]
    assert other.calls == []
    logger.error.assert_not_called()


def test_on_message_claims_a_bonus_for_the_streamer_on_the_message():
    streamers = [FakeStreamer("first", "1"), FakeStreamer("target", "2")]
    websocket = _websocket(streamers)

    WebSocketsPool.on_message(
        websocket,
        _pubsub(
            "community-points-user-v1",
            "99",
            {
                "type": "claim-available",
                "data": {"claim": {"id": "claim-1", "channel_id": "2"}},
            },
        ),
    )

    websocket.twitch.claim_bonus.assert_called_once_with(streamers[1], "claim-1")


def test_on_message_ignores_a_channel_that_is_no_longer_mined():
    streamers = [FakeStreamer("first", "1")]
    websocket = _websocket(streamers)

    WebSocketsPool.on_message(
        websocket,
        _pubsub(
            "community-points-user-v1",
            "99",
            {
                "type": "claim-available",
                "data": {"claim": {"id": "claim-1", "channel_id": "2"}},
            },
        ),
    )

    websocket.twitch.claim_bonus.assert_not_called()


def _user_drop_event(message_type, data):
    return _pubsub("user-drop-events", "99", {"type": message_type, "data": data})


def test_on_message_claims_a_drop_reported_for_a_tracked_channel():
    streamers = [FakeStreamer("target", "2")]
    websocket = _websocket(streamers)
    data = {
        "drop_instance_id": "instance-1",
        "drop_id": "drop-1",
        "channel_id": "2",
        "timestamp": "2026-11-06T12:00:00Z",
    }

    WebSocketsPool.on_message(websocket, _user_drop_event("drop-claim", data))

    websocket.twitch.claim_drops_from_event.assert_called_once_with(data)
    assert streamers[0].calls == []


def test_on_message_still_claims_a_drop_for_an_untracked_channel():
    # user-drop-events are per user: the channel may not be one we mine.
    streamers = [FakeStreamer("first", "1")]
    websocket = _websocket(streamers)
    data = {
        "drop_instance_id": "instance-1",
        "drop_id": "drop-1",
        "channel_id": "555",
        "timestamp": "2026-11-06T12:00:00Z",
    }

    WebSocketsPool.on_message(websocket, _user_drop_event("drop-claim", data))

    websocket.twitch.claim_drops_from_event.assert_called_once_with(data)


def test_on_message_hands_a_duplicate_drop_claim_over_once():
    streamers = [FakeStreamer("target", "2")]
    websocket = _websocket(streamers)
    message = _user_drop_event(
        "drop-claim",
        {
            "drop_instance_id": "instance-1",
            "channel_id": "2",
            "timestamp": "2026-11-06T12:00:00Z",
        },
    )

    WebSocketsPool.on_message(websocket, message)
    WebSocketsPool.on_message(websocket, message)

    websocket.twitch.claim_drops_from_event.assert_called_once()


DROP_EVENT_HANDLERS = [
    pytest.param("drop-progress", "record_drop_progress_event", id="progress"),
    pytest.param("drop-claim", "claim_drops_from_event", id="claim"),
]


def _drop_event_data(drop_id):
    return {
        "drop_instance_id": f"instance-{drop_id}",
        "drop_id": drop_id,
        "channel_id": "2",
        "current_progress_min": 5,
        "required_progress_min": 60,
        "timestamp": "2026-11-06T12:00:00Z",
    }


@pytest.mark.parametrize("message_type, handler", DROP_EVENT_HANDLERS)
def test_on_message_hands_over_events_for_two_drops_sent_together(
    message_type, handler
):
    # user-drop-events are per user: two drops' events can share the type,
    # the channel and the timestamp.
    websocket = _websocket([FakeStreamer("target", "2")])

    for drop_id in ("drop-1", "drop-2"):
        WebSocketsPool.on_message(
            websocket, _user_drop_event(message_type, _drop_event_data(drop_id))
        )

    assert [
        call.args[0]["drop_id"]
        for call in getattr(websocket.twitch, handler).call_args_list
    ] == ["drop-1", "drop-2"]


@pytest.mark.parametrize("message_type, handler", DROP_EVENT_HANDLERS)
def test_on_message_hands_over_a_repeated_drop_event_once(message_type, handler):
    websocket = _websocket([FakeStreamer("target", "2")])
    message = _user_drop_event(message_type, _drop_event_data("drop-1"))

    WebSocketsPool.on_message(websocket, message)
    WebSocketsPool.on_message(websocket, message)

    getattr(websocket.twitch, handler).assert_called_once()


@pytest.mark.parametrize("message_type, handler", DROP_EVENT_HANDLERS)
@pytest.mark.parametrize(
    "missing_drop_id",
    [
        pytest.param({}, id="no-drop-id"),
        pytest.param({"drop_id": None}, id="null-drop-id"),
        pytest.param({"drop_id": "  "}, id="blank-drop-id"),
    ],
)
def test_on_message_tells_drops_apart_by_instance_without_a_drop_id(
    message_type, handler, missing_drop_id
):
    websocket = _websocket([FakeStreamer("target", "2")])

    for instance in ("instance-1", "instance-2", "instance-2"):
        data = {**_drop_event_data("drop-1"), "drop_instance_id": instance}
        del data["drop_id"]
        WebSocketsPool.on_message(
            websocket, _user_drop_event(message_type, {**data, **missing_drop_id})
        )

    assert [
        call.args[0]["drop_instance_id"]
        for call in getattr(websocket.twitch, handler).call_args_list
    ] == ["instance-1", "instance-2"]


@pytest.mark.parametrize("message_type, handler", DROP_EVENT_HANDLERS)
@pytest.mark.parametrize(
    "drop_id, instance",
    [
        pytest.param("instance:abc", "abc", id="colon-prefix"),
        pytest.param("instance.abc", "abc", id="dot-prefix"),
    ],
)
def test_on_message_keeps_a_drop_id_apart_from_an_instance_id(
    message_type, handler, drop_id, instance
):
    websocket = _websocket([FakeStreamer("target", "2")])
    by_drop = _drop_event_data(drop_id)
    by_instance = {**_drop_event_data("unused"), "drop_instance_id": instance}
    del by_instance["drop_id"]

    for data in (by_drop, by_instance, by_instance):
        WebSocketsPool.on_message(websocket, _user_drop_event(message_type, data))

    assert [
        call.args[0] for call in getattr(websocket.twitch, handler).call_args_list
    ] == [by_drop, by_instance]


@pytest.mark.parametrize("message_type, handler", DROP_EVENT_HANDLERS)
@pytest.mark.parametrize("field", ["drop_id", "drop_instance_id"])
def test_on_message_tells_drops_apart_by_a_numeric_id(message_type, handler, field):
    websocket = _websocket([FakeStreamer("target", "2")])
    for value in (101, 102, 102):
        data = _drop_event_data("unused")
        del data["drop_id"]
        data[field] = value
        WebSocketsPool.on_message(websocket, _user_drop_event(message_type, data))

    assert [
        call.args[0][field]
        for call in getattr(websocket.twitch, handler).call_args_list
    ] == [101, 102]


@pytest.mark.parametrize(
    "value, suffix",
    [
        pytest.param(7, ".drop:7", id="int"),
        pytest.param(" abc ", ".drop:abc", id="padded-string"),
        pytest.param(True, "", id="bool"),
        pytest.param(1.5, "", id="float"),
        pytest.param(["abc"], "", id="list"),
        pytest.param({"id": "abc"}, "", id="dict"),
        pytest.param("", "", id="empty"),
    ],
)
def test_message_identifier_uses_only_a_string_or_integer_drop_id(value, suffix):
    data = {"drop_id": value, "channel_id": "2", "timestamp": "2026-11-06T12:00:00Z"}
    message = Message(
        {
            "topic": "user-drop-events.1",
            "message": json.dumps({"type": "drop-progress", "data": data}),
        }
    )

    assert message.identifier == f"drop-progress.user-drop-events.2{suffix}"


def test_message_identifier_uses_the_instance_when_the_drop_id_is_unusable():
    data = {
        "drop_id": True,
        "drop_instance_id": 9,
        "channel_id": "2",
        "timestamp": "2026-11-06T12:00:00Z",
    }
    message = Message(
        {
            "topic": "user-drop-events.1",
            "message": json.dumps({"type": "drop-claim", "data": data}),
        }
    )

    assert message.identifier == "drop-claim.user-drop-events.2.instance:9"


def test_on_message_does_not_claim_on_drop_progress():
    streamers = [FakeStreamer("target", "2")]
    websocket = _websocket(streamers)

    WebSocketsPool.on_message(
        websocket,
        _user_drop_event(
            "drop-progress",
            {
                "drop_id": "drop-1",
                "channel_id": "2",
                "timestamp": "2026-11-06T12:00:00Z",
            },
        ),
    )

    websocket.twitch.claim_drops_from_event.assert_not_called()


@pytest.mark.parametrize(
    "message",
    [
        pytest.param({"type": "drop-claim"}, id="no-data"),
        pytest.param({"type": "drop-claim", "data": None}, id="null-data"),
    ],
)
def test_on_message_passes_a_payloadless_drop_claim_to_twitch_without_raising(
    message,
):
    streamers = [FakeStreamer("target", "2")]
    websocket = _websocket(streamers)
    message = {"server_time": 1700000000.0, **message}
    raw = json.dumps(
        {
            "type": "MESSAGE",
            "data": {"topic": "user-drop-events.99", "message": json.dumps(message)},
        }
    )

    WebSocketsPool.on_message(websocket, raw)

    websocket.twitch.claim_drops_from_event.assert_called_once_with(None)
    assert streamers[0].calls == []


def _points_earned(
    reason_code,
    total_points,
    timestamp="2026-12-14T19:00:00.123456Z",
    balance=None,
):
    return _pubsub(
        "community-points-user-v1",
        "2",
        {
            "type": "points-earned",
            "data": {
                "timestamp": timestamp,
                "channel_id": "2",
                "balance": {
                    "balance": 1000 + total_points if balance is None else balance,
                    "channel_id": "2",
                },
                "point_gain": {
                    "channel_id": "2",
                    "total_points": total_points,
                    "reason_code": reason_code,
                },
            },
        },
    )


def _payout_streamer(monkeypatch):
    monkeypatch.setattr(f"{POOL_MODULE}.Settings.enable_analytics", True)
    monkeypatch.setattr(f"{POOL_MODULE}.is_drop_discovered", lambda streamer: False)
    target = FakeStreamer("payout-target", "2")
    awards = []
    target.update_history = lambda *args, **kwargs: awards.append(args)
    target.series = []
    target.annotations = []
    target.persistent_series = lambda **kwargs: target.series.append(
        kwargs["event_type"]
    )
    target.persistent_annotations = lambda reason, text: target.annotations.append(text)
    return target, awards


def _payout_logs(logger):
    return [
        call.args[0] for call in logger.info.call_args_list if "Reason:" in call.args[0]
    ]


@pytest.mark.parametrize(
    "first, second",
    [
        pytest.param(("CLAIM", 50), ("WATCH", 10), id="reason-and-points"),
        pytest.param(("CLAIM", 10), ("WATCH", 10), id="reason-only"),
        pytest.param(("WATCH", 10), ("WATCH", 20), id="points-only"),
    ],
)
def test_on_message_handles_two_payouts_sent_together(
    logger, monkeypatch, first, second
):
    # #567: a bonus CLAIM and a WATCH payout on one channel can share a
    # timestamp; the second one was dropped as a duplicate of the first.
    target, awards = _payout_streamer(monkeypatch)
    websocket = _websocket([target])

    WebSocketsPool.on_message(websocket, _points_earned(*first))
    WebSocketsPool.on_message(websocket, _points_earned(*second))

    assert awards == [first, second]
    assert target.channel_points == 1000 + second[1]
    assert target.series == [first[0], second[0]]
    assert target.annotations == [
        f"+{first[1]} - {first[0]}",
        f"+{second[1]} - {second[0]}",
    ]
    assert len(_payout_logs(logger)) == 2


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(OSError(13, "Permission denied"), id="oserror"),
        pytest.param(TypeError("list indices must be integers"), id="other"),
    ],
)
def test_on_message_accounts_a_payout_whose_analytics_write_fails(
    logger, monkeypatch, error
):
    # #613: the analytics chart is written before the payout's log line,
    # History entry and prediction-credit bookkeeping; a write that raises
    # used to skip all of them.
    target, awards = _payout_streamer(monkeypatch)

    def failing_series(**kwargs):
        raise error

    target.persistent_series = failing_series
    websocket = _websocket([target])

    WebSocketsPool.on_message(websocket, _points_earned("WATCH", 10))

    assert awards == [("WATCH", 10)]
    assert target.channel_points == 1010
    assert target.annotations == ["+10 - WATCH"]
    assert len(_payout_logs(logger)) == 1
    chart_errors = [
        call
        for call in logger.error.call_args_list
        if "analytics chart" in call.args[0]
    ]
    assert len(chart_errors) == 1
    assert chart_errors[0].kwargs.get("exc_info") is True


@pytest.mark.parametrize("content", ["[]", '{"series": {}, "annotations": {}}'])
def test_on_message_logs_no_error_for_an_analytics_file_of_the_wrong_shape(
    logger, monkeypatch, tmp_path, content
):
    # #620: both writes of a watch streak (the chart's and the annotation's)
    # used to raise, for every payout, as long as the file kept that shape.
    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)
    path = tmp_path / "payout-target.json"
    path.write_text(content, encoding="utf-8")
    target, awards = _payout_streamer(monkeypatch)
    writer = Streamer(target.username)
    target.persistent_series = writer.persistent_series
    target.persistent_annotations = writer.persistent_annotations

    WebSocketsPool.on_message(_websocket([target]), _points_earned("WATCH_STREAK", 450))

    assert awards == [("WATCH_STREAK", 450)]
    assert logger.error.call_args_list == []
    assert logger.exception.call_args_list == []
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert (len(payload["series"]), len(payload["annotations"])) == (1, 1)
    (aside,) = tmp_path.glob("payout-target.json.invalid-*.bak")
    assert aside.read_text(encoding="utf-8") == content


def test_on_message_handles_a_repeated_payout_once(logger, monkeypatch):
    # The same payout from a second PubSub connection is still a duplicate.
    target, awards = _payout_streamer(monkeypatch)
    websocket = _websocket([target])
    message = _points_earned("WATCH", 10)

    WebSocketsPool.on_message(websocket, message)
    WebSocketsPool.on_message(websocket, message)

    assert awards == [("WATCH", 10)]
    assert target.channel_points == 1010
    assert target.series == ["WATCH"]
    assert target.annotations == ["+10 - WATCH"]
    assert len(_payout_logs(logger)) == 1


@pytest.mark.parametrize(
    "timestamp",
    [
        pytest.param("2026-12-14T19:00:00.123456Z", id="sub-second"),
        pytest.param("2026-12-14T19:00:00Z", id="whole-second"),
    ],
)
def test_on_message_handles_two_alike_payouts_sent_together(
    logger, monkeypatch, timestamp
):
    # Same timestamp, reason and points: the balance after each payout still
    # tells them apart.
    target, awards = _payout_streamer(monkeypatch)
    websocket = _websocket([target])

    WebSocketsPool.on_message(
        websocket, _points_earned("WATCH", 10, timestamp=timestamp, balance=1010)
    )
    WebSocketsPool.on_message(
        websocket, _points_earned("WATCH", 10, timestamp=timestamp, balance=1020)
    )

    assert awards == [("WATCH", 10), ("WATCH", 10)]
    assert target.channel_points == 1020
    assert target.series == ["WATCH", "WATCH"]
    assert target.annotations == ["+10 - WATCH", "+10 - WATCH"]
    assert len(_payout_logs(logger)) == 2


def _points_earned_identifier(data):
    return Message(
        {
            "topic": "community-points-user-v1.1",
            "message": json.dumps({"type": "points-earned", "data": data}),
        }
    ).identifier


def test_message_identifier_of_alike_payouts_without_a_balance_matches():
    # The documented trade-off: with no balance, two payouts sharing the
    # timestamp, reason and points can't be told apart from a copy.
    data = {
        "channel_id": "2",
        "timestamp": "2026-12-14T19:00:00Z",
        "point_gain": {"reason_code": "WATCH", "total_points": 10},
    }

    assert _points_earned_identifier(data) == _points_earned_identifier(dict(data))
    assert _points_earned_identifier(data).endswith(".gain:WATCH:10")


@pytest.mark.parametrize(
    "balance, suffix",
    [
        pytest.param({"balance": 1020}, ".balance:1020", id="balance"),
        pytest.param({"balance": 0}, ".balance:0", id="zero-balance"),
        pytest.param({"balance": 1020.0}, ".balance:1020", id="float-balance"),
        pytest.param({"balance": True}, "", id="bool-balance"),
        pytest.param({"balance": "1020"}, "", id="text-balance"),
        pytest.param({}, "", id="no-balance-field"),
        pytest.param(1020, "", id="not-a-dict"),
    ],
)
def test_message_identifier_names_the_balance(balance, suffix):
    data = {
        "channel_id": "2",
        "timestamp": "2026-12-14T19:00:00Z",
        "point_gain": {"reason_code": "WATCH", "total_points": 10},
        "balance": balance,
    }

    assert _points_earned_identifier(data) == (
        f"points-earned.community-points-user-v1.2.gain:WATCH:10{suffix}"
    )


@pytest.mark.parametrize(
    "point_gain, suffix",
    [
        pytest.param(
            {"reason_code": "WATCH", "total_points": 10}, ".gain:WATCH:10", id="gain"
        ),
        pytest.param({"reason_code": "CLAIM"}, ".gain:CLAIM:None", id="no-points"),
        pytest.param({"total_points": 0}, ".gain:None:0", id="zero-points-only"),
        pytest.param(
            {"reason_code": "WATCH", "total_points": 10.0},
            ".gain:WATCH:10",
            id="float-points",
        ),
        pytest.param(
            {"reason_code": "WATCH", "total_points": 2.5},
            ".gain:WATCH:2.5",
            id="fractional-points",
        ),
        pytest.param(
            {"reason_code": "WATCH", "total_points": float("nan")},
            ".gain:WATCH:None",
            id="nan-points",
        ),
        pytest.param(
            {"reason_code": [], "total_points": False}, "", id="unusable-fields"
        ),
        pytest.param(
            {"reason_code": "  ", "total_points": 5}, ".gain:None:5", id="blank-reason"
        ),
        pytest.param(None, "", id="no-gain"),
        pytest.param("null", "", id="null-gain"),
        pytest.param(True, "", id="bool-gain"),
        pytest.param("WATCH", "", id="not-a-dict"),
        pytest.param({}, "", id="empty"),
    ],
)
def test_message_identifier_names_the_payout(point_gain, suffix):
    data = {"channel_id": "2", "timestamp": "2026-12-14T19:00:00Z"}
    if point_gain == "null":
        data["point_gain"] = None
    elif point_gain is not None:
        data["point_gain"] = point_gain
    message = Message(
        {
            "topic": "community-points-user-v1.1",
            "message": json.dumps({"type": "points-earned", "data": data}),
        }
    )

    assert message.identifier == f"points-earned.community-points-user-v1.2{suffix}"


def test_message_identifier_of_a_points_spent_message_is_unchanged():
    data = {
        "channel_id": "2",
        "timestamp": "2026-12-14T19:00:00Z",
        "point_gain": {"reason_code": "WATCH", "total_points": 10},
    }
    message = Message(
        {
            "topic": "community-points-user-v1.1",
            "message": json.dumps({"type": "points-spent", "data": data}),
        }
    )

    assert message.identifier == "points-spent.community-points-user-v1.2"
