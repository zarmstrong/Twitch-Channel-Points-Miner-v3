"""The silent-crediting check (#564): accepted minute-watched posts that earn
no WATCH points for WATCH_CREDIT_CHECK_MINUTES warn once per broadcast."""

import logging
import threading
import time
from types import SimpleNamespace

import pytest

from TwitchChannelPointsMiner.classes.Settings import Events
from TwitchChannelPointsMiner.classes.WebSocketsPool import (
    WebSocketsPool,
    _note_watch_payout,
)
from TwitchChannelPointsMiner.classes.entities import Stream as stream_module
from TwitchChannelPointsMiner.classes.entities.Stream import (
    WATCH_CREDIT_CHECK_MINUTES,
    Stream,
)

from TwitchChannelPointsMiner.classes.Twitch import Twitch
from tests.test_watch_event_transport import (  # noqa: F401 (fixtures)
    ACCEPTED,
    FakeGQL,
    _cycle,
    _streamer,
    _twitch,
    journal,
    no_analytics,
    spade_posts,
)
from tests.test_websockets_pool_on_message import FakeStreamer, _pubsub, _websocket

POOL_MODULE = "TwitchChannelPointsMiner.classes.WebSocketsPool"
LIMIT = WATCH_CREDIT_CHECK_MINUTES * 60


def _post_every_20_seconds(stream, start, end, broadcast_id="b1"):
    """Accepted posts from start to end (inclusive); the warnings taken."""
    warned = []
    now = start
    while now <= end:
        result = stream.record_accepted_watch(broadcast_id, now=now)
        if result is not None:
            warned.append((now, result))
        now += 20
    return warned


def test_the_limit_is_fifteen_minutes():
    # Below the default watch_streak_max_minutes (20), so a channel watched
    # only for its streak is still checked before it gives up its slot.
    assert WATCH_CREDIT_CHECK_MINUTES == 15


def test_warns_once_after_fifteen_unpaid_minutes():
    stream = Stream()

    # The first post counts nothing, each later one its 20 s.
    assert _post_every_20_seconds(stream, 0, LIMIT - 20) == []
    assert stream.watch_credit_unpaid_seconds == LIMIT - 20
    assert stream.record_accepted_watch("b1", now=LIMIT) == LIMIT
    # Taken once per broadcast.
    assert _post_every_20_seconds(stream, LIMIT + 20, 3 * LIMIT) == []
    assert stream.watch_credit_warned is True


def test_a_payout_starts_the_unpaid_time_over():
    stream = Stream()

    assert _post_every_20_seconds(stream, 0, LIMIT - 20) == []
    stream.note_watch_payout()
    assert stream.watch_credit_unpaid_seconds == 0
    # The post right after the payout counts the 20 s since the last one.
    assert _post_every_20_seconds(stream, LIMIT, 2 * LIMIT - 40) == []
    assert stream.record_accepted_watch("b1", now=2 * LIMIT - 20) == LIMIT


@pytest.fixture
def mono(monkeypatch):
    """Stream's monotonic clock, set by the test (pause/stop read it)."""
    clock = {"now": 0.0}
    monkeypatch.setattr(
        stream_module,
        "time",
        SimpleNamespace(monotonic=lambda: clock["now"], time=time.time),
    )
    return clock


def test_time_out_of_a_watch_slot_does_not_count(mono):
    stream = Stream()
    _post_every_20_seconds(stream, 0, 600)
    assert stream.watch_credit_unpaid_seconds == 600

    # The slot is lost 10 s after the last accepted post: those 10 s count.
    mono["now"] = 610
    stream.pause_minute_watched()
    assert stream.watch_credit_unpaid_seconds == 610
    # A second pause (every cycle without a slot) adds nothing more.
    mono["now"] = 700
    stream.pause_minute_watched()
    stream.record_accepted_watch("b1", now=730)

    assert stream.watch_credit_unpaid_seconds == 610


def test_single_cycle_slots_still_add_up_and_warn(mono):
    # A channel that keeps getting a slot for one cycle at a time: each
    # accepted post is followed by the loss of the slot 20 s later.
    stream = Stream()
    warned = []
    now = 0
    while now < 4 * LIMIT:
        result = stream.record_accepted_watch("b1", now=now)
        if result is not None:
            warned.append(now)
        mono["now"] = now + 20
        stream.pause_minute_watched()
        now += 60

    assert len(warned) == 1
    # 20 s counted per slot: the warning comes with the slot after LIMIT s.
    assert warned[0] == (LIMIT // 20) * 60


def test_going_offline_does_not_count(mono):
    stream = Stream()
    _post_every_20_seconds(stream, 0, 600)

    mono["now"] = 605
    stream.stop_watch_timers()
    stream.record_accepted_watch("b1", now=630)

    assert stream.watch_credit_unpaid_seconds == 605


def test_a_reply_after_going_offline_does_not_restart_the_count(mono):
    stream = Stream()
    stream.broadcast_id = "b1"
    stream.init_watch_streak()
    _post_every_20_seconds(stream, 0, 600)

    mono["now"] = 605
    stream.stop_watch_timers()
    assert stream.watch_credit_unpaid_seconds == 605
    # A post sent before the stream went offline, answered after it.
    assert stream.record_accepted_watch("b1", now=610) is None
    # Back online on the same broadcast: the first post counts nothing for
    # the time offline, the next one its 20 s.
    assert stream.resume_watch_streak() is True
    stream.record_accepted_watch("b1", now=640)
    assert stream.watch_credit_unpaid_seconds == 605
    stream.record_accepted_watch("b1", now=660)
    assert stream.watch_credit_unpaid_seconds == 625


def test_a_gap_between_posts_counts_at_most_sixty_seconds():
    stream = Stream()
    stream.record_accepted_watch("b1", now=0)
    stream.record_accepted_watch("b1", now=45)
    assert stream.watch_credit_unpaid_seconds == 45

    stream.record_accepted_watch("b1", now=1000)

    assert stream.watch_credit_unpaid_seconds == 105


def test_a_new_broadcast_starts_over_and_may_warn_again():
    stream = Stream()
    assert [at for at, _ in _post_every_20_seconds(stream, 0, LIMIT)] == [LIMIT]

    stream.record_accepted_watch("b2", now=LIMIT + 20)

    assert stream.watch_credit_broadcast_id == "b2"
    assert stream.watch_credit_unpaid_seconds == 0
    assert stream.watch_credit_warned is False
    warned = _post_every_20_seconds(stream, LIMIT + 40, 3 * LIMIT, "b2")
    assert [at for at, _ in warned] == [2 * LIMIT + 20]


def test_only_one_of_two_racing_posts_takes_the_warning():
    stream = Stream()
    _post_every_20_seconds(stream, 0, LIMIT - 20)
    barrier = threading.Barrier(8)
    results = []

    def post():
        barrier.wait(timeout=5)
        results.append(stream.record_accepted_watch("b1", now=LIMIT))

    threads = [threading.Thread(target=post) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    assert sorted(results, key=lambda value: value is None) == [LIMIT] + [None] * 7


# -- payouts from PubSub -------------------------------------------------------
def _points_earned(channel_id, reason_code):
    return _pubsub(
        "community-points-user-v1",
        channel_id,
        {
            "type": "points-earned",
            "data": {
                "timestamp": "2026-12-14T12:00:00Z",
                "balance": {"balance": 1450, "channel_id": channel_id},
                "point_gain": {"total_points": 10, "reason_code": reason_code},
            },
        },
    )


def _unpaid_streamer(channel_id="2"):
    streamer = FakeStreamer("alice", channel_id)
    streamer.explicitly_configured = False
    streamer.stream = Stream()
    _post_every_20_seconds(streamer.stream, 0, 600)
    assert streamer.stream.watch_credit_unpaid_seconds == 600
    return streamer


@pytest.mark.parametrize("reason_code", ["WATCH", "WATCH_STREAK"])
def test_a_watch_payout_message_clears_the_unpaid_time(monkeypatch, reason_code):
    monkeypatch.setattr(f"{POOL_MODULE}.Settings.enable_analytics", False)
    monkeypatch.setattr(f"{POOL_MODULE}.is_drop_discovered", lambda streamer: False)
    streamer = _unpaid_streamer()

    WebSocketsPool.on_message(_websocket([streamer]), _points_earned("2", reason_code))

    assert streamer.stream.watch_credit_unpaid_seconds == 0
    assert streamer.calls == ["update_history"]


def test_other_payouts_leave_the_unpaid_time(monkeypatch):
    monkeypatch.setattr(f"{POOL_MODULE}.Settings.enable_analytics", False)
    monkeypatch.setattr(f"{POOL_MODULE}.is_drop_discovered", lambda streamer: False)
    streamer = _unpaid_streamer()

    WebSocketsPool.on_message(_websocket([streamer]), _points_earned("2", "CLAIM"))

    assert streamer.stream.watch_credit_unpaid_seconds == 600


def test_a_payout_on_a_channel_whose_points_are_not_tracked_still_counts(
    monkeypatch,
):
    # A channel found for Drops: its points aren't tracked, but it is paid.
    monkeypatch.setattr(f"{POOL_MODULE}.Settings.enable_analytics", False)
    monkeypatch.setattr(f"{POOL_MODULE}.Settings.track_category_streamer_points", False)
    monkeypatch.setattr(f"{POOL_MODULE}.is_drop_discovered", lambda streamer: True)
    streamer = _unpaid_streamer()

    WebSocketsPool.on_message(_websocket([streamer]), _points_earned("2", "WATCH"))

    assert streamer.stream.watch_credit_unpaid_seconds == 0
    # The points themselves were not tracked.
    assert streamer.calls == []
    assert streamer.channel_points == 1000


@pytest.mark.parametrize("discovered", [False, True], ids=["tracked", "untracked"])
def test_a_watch_payout_right_after_a_claim_payout_still_counts(
    monkeypatch, discovered
):
    # Twitch can send a CLAIM and a WATCH payout for one channel with the
    # same timestamp; the duplicate filter then drops the second message.
    monkeypatch.setattr(f"{POOL_MODULE}.Settings.enable_analytics", False)
    monkeypatch.setattr(f"{POOL_MODULE}.Settings.track_category_streamer_points", False)
    monkeypatch.setattr(
        f"{POOL_MODULE}.is_drop_discovered", lambda streamer: discovered
    )
    streamer = _unpaid_streamer()
    ws = _websocket([streamer])

    WebSocketsPool.on_message(ws, _points_earned("2", "CLAIM"))
    assert streamer.stream.watch_credit_unpaid_seconds == 600
    WebSocketsPool.on_message(ws, _points_earned("2", "WATCH"))

    assert streamer.stream.watch_credit_unpaid_seconds == 0


@pytest.mark.parametrize("data", [None, [], {"point_gain": None}, {"point_gain": []}])
def test_a_malformed_payout_is_left_to_the_handler(data):
    streamer = _unpaid_streamer()

    _note_watch_payout(streamer, data)

    assert streamer.stream.watch_credit_unpaid_seconds == 600


# -- the warning from the minute watcher ---------------------------------------
def _nearly_unpaid(streamer):
    """Give the fake stream a real Stream's check, 1 s short of the limit."""
    real = Stream()
    real.record_accepted_watch("b1", now=time.monotonic() - 20)
    real.watch_credit_unpaid_seconds = LIMIT - 1
    streamer.stream.record_accepted_watch = real.record_accepted_watch
    return real


def _credit_warnings(caplog):
    return [
        record
        for record in caplog.records
        if getattr(record, "event", None) == Events.WATCH_NOT_CREDITED
    ]


@pytest.mark.parametrize(
    "transport, other", [("spade", "gql"), ("gql", "spade")], ids=["spade", "gql"]
)
def test_an_unpaid_watch_warns_with_its_event_and_the_other_transport(
    journal, spade_posts, caplog, transport, other
):
    caplog.set_level(logging.DEBUG)
    alice = _streamer("alice")
    real = _nearly_unpaid(alice)

    _cycle(_twitch(FakeGQL(ACCEPTED)), [alice], transport)

    [warning] = _credit_warnings(caplog)
    assert warning.levelno == logging.WARNING
    assert (
        f"{WATCH_CREDIT_CHECK_MINUTES} minutes of accepted minute-watched posts "
        f"({transport}) but no WATCH points from Twitch"
    ) in warning.getMessage()
    assert f'try watch_event_transport="{other}"' in warning.getMessage()
    assert real.watch_credit_warned is True

    # The next accepted post on the broadcast doesn't warn again.
    caplog.clear()
    _cycle(_twitch(FakeGQL(ACCEPTED)), [alice], transport)
    assert _credit_warnings(caplog) == []


def test_a_rejected_post_adds_no_unpaid_time(journal, spade_posts, caplog):
    alice = _streamer("alice")
    real = _nearly_unpaid(alice)

    _cycle(
        _twitch(FakeGQL({"data": {"sendSpadeEvents": {"statusCode": 400}}})),
        [alice],
        "gql",
    )

    assert _credit_warnings(caplog) == []
    assert real.watch_credit_unpaid_seconds == LIMIT - 1


def test_a_lost_slot_that_reaches_the_limit_offers_the_warning(mono):
    stream = Stream()
    _post_every_20_seconds(stream, 0, LIMIT - 20)
    assert stream.take_watch_credit_warning() is None

    # The slot is lost 20 s after the last accepted post, with no post to
    # follow (e.g. the channel's streak window or points limit ends here).
    mono["now"] = LIMIT
    stream.pause_minute_watched()

    assert stream.take_watch_credit_warning() == LIMIT
    # Once per broadcast.
    assert stream.take_watch_credit_warning() is None
    mono["now"] = LIMIT + 60
    stream.pause_minute_watched()
    assert stream.take_watch_credit_warning() is None


@pytest.mark.parametrize("transport, other", [("spade", "gql"), ("gql", "spade")])
def test_a_channel_that_loses_its_slot_at_the_limit_warns(
    journal, spade_posts, caplog, transport, other
):
    from TwitchChannelPointsMiner.classes.MinuteWatchedSelector import (
        MinuteWatchedSelection,
    )

    alice = _streamer("alice")
    real = _nearly_unpaid(alice)
    alice.stream.pause_minute_watched = real.pause_minute_watched
    # getattr: the test then fails on its assert, not in setup, on code
    # without the method.
    alice.stream.take_watch_credit_warning = getattr(
        real, "take_watch_credit_warning", None
    )
    twitch = _twitch(FakeGQL())
    selection = MinuteWatchedSelection(
        streamers_snapshot=[alice],
        streamers_watching=[],
        streamer_source={},
        streak_selected_indexes=set(),
        is_drop_stream=lambda index: False,
    )

    twitch._post_minute_watched(
        selection,
        Twitch._MinuteWatchedLoopState(None, transport),
        chunk_size=3,
        watch_status_interval_minutes=15,
    )

    warnings = _credit_warnings(caplog)
    assert len(warnings) == 1
    warning = warnings[0]
    assert f"({transport}) but no WATCH points from Twitch" in warning.getMessage()
    assert f'try watch_event_transport="{other}"' in warning.getMessage()
    assert real.watch_credit_warned is True
    assert spade_posts == []


def test_a_warning_due_when_going_offline_survives_the_next_broadcast(mono):
    stream = Stream()
    stream.broadcast_id = "b1"
    stream.init_watch_streak()
    _post_every_20_seconds(stream, 0, LIMIT - 20)

    # Offline 20 s after the last accepted post: b1 reaches the limit.
    mono["now"] = LIMIT
    stream.stop_watch_timers()
    # The next broadcast starts before anything took b1's warning, and its
    # first accepted post starts the count over.
    stream.broadcast_id = "b2"
    stream.init_watch_streak()
    assert stream.record_accepted_watch("b2", now=LIMIT + 100) == LIMIT

    assert stream.watch_credit_broadcast_id == "b2"
    assert stream.watch_credit_unpaid_seconds == 0
    assert stream.take_watch_credit_warning() is None


def test_a_due_warning_is_taken_while_the_channel_keeps_its_slot(
    journal, spade_posts, caplog
):
    # The warning became due outside a post (here a lost slot), and the
    # channel's next post is rejected, so no accepted post takes it.
    alice = _streamer("alice")
    real = _nearly_unpaid(alice)
    real.pause_minute_watched()
    alice.stream.take_watch_credit_warning = getattr(
        real, "take_watch_credit_warning", None
    )

    _cycle(
        _twitch(FakeGQL({"data": {"sendSpadeEvents": {"statusCode": 400}}})),
        [alice],
        "gql",
    )

    assert len(_credit_warnings(caplog)) == 1


def test_a_payout_before_a_due_warning_is_taken_drops_it(monkeypatch, mono):
    monkeypatch.setattr(f"{POOL_MODULE}.Settings.enable_analytics", False)
    monkeypatch.setattr(f"{POOL_MODULE}.is_drop_discovered", lambda streamer: False)
    streamer = FakeStreamer("alice", "2")
    streamer.explicitly_configured = False
    streamer.stream = Stream()
    _post_every_20_seconds(streamer.stream, 0, LIMIT - 20)
    # The lost slot makes the warning due ...
    mono["now"] = LIMIT
    streamer.stream.pause_minute_watched()
    # ... but a WATCH payout arrives before the minute watcher takes it.
    WebSocketsPool.on_message(_websocket([streamer]), _points_earned("2", "WATCH"))

    assert streamer.stream.take_watch_credit_warning() is None
    # The broadcast can still warn if payouts stop again.
    _post_every_20_seconds(streamer.stream, LIMIT + 100, 2 * LIMIT + 100)
    assert streamer.stream.watch_credit_warned is True
