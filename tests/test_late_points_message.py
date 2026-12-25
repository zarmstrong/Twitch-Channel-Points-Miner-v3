"""Points messages handled in another order than Twitch sent them (#664).

Each message carries the balance as of when it was sent. One handled late
may not put its older balance back; what it reports is still counted. The
production PubSub handler and streamer run here on made-up messages.
"""

import json
import sys
import threading

import pytest
from test_balance_read_order import _refresh, _streamer, _twitch
from test_websockets_pool_on_message import (
    POOL_MODULE,
    _points_earned,
    _pubsub,
    _websocket,
)

from TwitchChannelPointsMiner.analytics_files import chart_file_name
from TwitchChannelPointsMiner.classes.WebSocketsPool import WebSocketsPool


@pytest.fixture(autouse=True)
def _analytics(monkeypatch, tmp_path):
    monkeypatch.setattr(f"{POOL_MODULE}.Settings.enable_analytics", True)
    monkeypatch.setattr(
        f"{POOL_MODULE}.Settings.analytics_path", str(tmp_path), raising=False
    )


def _at(moment):
    """A send time `moment` seconds into a fixed minute, as Twitch writes it."""
    return f"2026-12-14T19:00:{moment:012.9f}Z"


def _payout(balance, moment, points=10, reason="WATCH"):
    return _points_earned(reason, points, timestamp=_at(moment), balance=balance)


def _spend(balance, moment):
    return _pubsub(
        "community-points-user-v1",
        "2",
        {
            "type": "points-spent",
            "data": {
                "timestamp": _at(moment),
                "balance": {"balance": balance, "channel_id": "2"},
            },
        },
    )


def _handle(streamer, *messages):
    for message in messages:
        WebSocketsPool.on_message(_websocket([streamer]), message)


def _chart(tmp_path):
    path = tmp_path / chart_file_name("alpha")
    entries = json.loads(path.read_text(encoding="utf-8"))["series"]
    return [(entry["y"], entry["z"]) for entry in entries]


def test_a_late_payout_keeps_the_newer_balance_and_is_still_counted(tmp_path):
    streamer = _streamer(90)

    _handle(
        streamer,
        _payout(550, 2, points=50, reason="CLAIM"),
        _payout(500, 1, points=410, reason="WATCH_STREAK"),
    )

    assert streamer.channel_points == 550
    assert {
        reason: (entry["counter"], entry["amount"])
        for reason, entry in streamer.history.items()
    } == {"CLAIM": (1, 50), "WATCH_STREAK": (1, 410)}
    # The entry stays, as the History import counts the streak by it.
    assert _chart(tmp_path) == [(550, "Claim"), (550, "Watch Streak")]

    _handle(streamer, _payout(560, 3))
    assert streamer.channel_points == 560
    assert _chart(tmp_path)[-1] == (560, "Watch")


def test_a_payout_sent_before_a_spend_does_not_undo_it(tmp_path):
    streamer = _streamer(140)

    _handle(streamer, _spend(100, 1.5), _payout(150, 1.25))
    assert streamer.channel_points == 100

    _handle(streamer, _payout(110, 1.75, reason="CLAIM"))
    assert streamer.channel_points == 110
    assert _chart(tmp_path) == [(100, "Spent"), (100, "Watch"), (110, "Claim")]


def test_a_spend_sent_before_a_payout_does_not_undo_it(tmp_path):
    streamer = _streamer(500)

    _handle(streamer, _payout(120, 2, points=20), _spend(100, 1))

    assert streamer.channel_points == 120
    assert _chart(tmp_path) == [(120, "Watch"), (120, "Spent")]


@pytest.mark.parametrize(
    "last", [_payout(110, 2), _spend(60, 2)], ids=["payout", "spend"]
)
def test_messages_in_order_each_set_the_balance(last):
    streamer = _streamer(90)

    _handle(streamer, _payout(100, 1), last)

    assert (
        streamer.channel_points
        == json.loads(json.loads(last)["data"]["message"])["data"]["balance"]["balance"]
    )


@pytest.mark.parametrize("message", [_payout, _spend])
def test_a_message_sent_at_the_same_moment_sets_the_balance(message):
    # Nothing says which one is older, so the one handled last counts, as
    # before: here points went to a goal in between.
    streamer = _streamer(100)

    _handle(streamer, _payout(110, 1), message(70, 1))

    assert streamer.channel_points == 70


@pytest.mark.parametrize("newer_first", [False, True])
@pytest.mark.parametrize("newer", ["25.601846985", "25.6018461", "26"])
def test_send_times_are_compared_to_the_nanosecond(newer, newer_first):
    # Twitch leaves out zeros at the end of a timestamp.
    streamer = _streamer(90)
    messages = [
        _points_earned("WATCH", 10, f"2026-12-18T07:01:{second}Z", balance)
        for second, balance in [("25.601846001", 100), (newer, 110)]
    ]
    if newer_first:
        messages.reverse()

    _handle(streamer, *messages)

    assert streamer.channel_points == 110


@pytest.mark.parametrize("server_time, balance", [(0.1, 60), (0.09, 110)])
def test_a_server_time_stands_in_for_a_missing_timestamp(server_time, balance):
    streamer = _streamer(100)
    spend = _pubsub(
        "community-points-user-v1",
        "2",
        {
            "type": "points-spent",
            "data": {
                "server_time": 1797577285 + server_time,
                "balance": {"balance": 60, "channel_id": "2"},
            },
        },
    )

    # 1797577285.1
    _handle(streamer, _points_earned("WATCH", 10, "2026-12-18T07:01:25.1Z", 110))
    _handle(streamer, spend)

    assert streamer.channel_points == balance


@pytest.mark.parametrize(
    "late", [_payout(500, 1), _spend(500, 1)], ids=["payout", "spend"]
)
def test_a_late_message_does_not_undo_a_goal_contribution(late):
    streamer = _streamer(490)
    _handle(streamer, _payout(510, 2))
    _twitch(None).contribute_to_community_goal(streamer, "goal", "Goal", 100)

    _handle(streamer, late)

    assert streamer.channel_points == 410


def test_a_late_message_does_not_undo_a_refresh():
    streamer = _streamer(490)
    _handle(streamer, _payout(510, 2))
    _refresh(_twitch(530), streamer)

    _handle(streamer, _payout(500, 1))

    assert streamer.channel_points == 530


def test_a_message_with_an_unusable_balance_does_not_make_others_late():
    streamer = _streamer(90)

    _handle(streamer, _payout(float("inf"), 3), _payout(100, 2))

    assert streamer.channel_points == 100


def test_a_message_without_a_send_time_sets_the_balance():
    # Nothing says it is late, so it counts as before. It doesn't change what
    # the next message is compared with.
    streamer = _streamer(90)
    timeless = _pubsub(
        "community-points-user-v1",
        "2",
        {
            "type": "points-spent",
            "data": {"balance": {"balance": 40, "channel_id": "2"}},
        },
    )

    _handle(streamer, _payout(100, 2), timeless)
    assert streamer.channel_points == 40

    _handle(streamer, _payout(95, 1))
    assert streamer.channel_points == 40

    _handle(streamer, _payout(50, 3))
    assert streamer.channel_points == 50


def _while_at_step(store, step, meanwhile):
    """Run `store`, with `meanwhile` started on another thread at its
    `step`-th traced line. False once `store` has fewer steps."""
    steps = [0]
    other = threading.Thread(target=meanwhile, daemon=True)

    def trace(_frame, event, _arg):
        if event == "line":
            steps[0] += 1
            if steps[0] == step:
                other.start()
                # Done by then, unless it waits for the store.
                other.join(0.05)
        return trace

    previous = sys.gettrace()
    sys.settrace(trace)
    try:
        store()
    finally:
        sys.settrace(previous)
    if steps[0] < step:
        return False
    other.join(5)
    assert not other.is_alive()
    return True


@pytest.mark.parametrize("known", [None, 90])
@pytest.mark.parametrize("newer_first", [False, True])
def test_the_newer_of_two_messages_handled_at_once_wins(known, newer_first):
    # Two websockets each handle one: whichever is stored as the other comes
    # in, at any step of it.
    step = 0
    while True:
        step += 1
        streamer = _streamer(known)
        pushes = [
            lambda: streamer.set_balance(100, payout=10, sent_ns=1),
            lambda: streamer.set_balance(110, payout=10, sent_ns=2),
        ]
        if newer_first:
            pushes.reverse()
        if not _while_at_step(pushes[0], step, pushes[1]):
            break
        assert streamer.channel_points == 110, step

    # A step for each of the store's own lines, at least.
    assert step > 8


def test_reading_the_balance_does_not_wait_for_a_message_being_stored():
    # end() reads it as a signal handler.
    streamer = _streamer(90)
    read = []

    def use():
        read.append((streamer.channel_points, streamer.starting_balance))

    other = threading.Thread(target=use, daemon=True)
    with streamer._push_lock:
        other.start()
        other.join(2)
        meanwhile = list(read)
    other.join(5)

    assert meanwhile == [(90, 90)]
