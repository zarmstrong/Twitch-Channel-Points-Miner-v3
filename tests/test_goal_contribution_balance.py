"""A goal contribution against the balances that arrive while it is out (#682).

Twitch answers that it took the points, but not what is left. A balance that
came in since the request went out may include the contribution already, so
the amount is taken off only when none did; else the balance is read again.
The production contribution, reads and PubSub handler run here, with only
Twitch's answers made up.
"""

import threading
from types import SimpleNamespace

import pytest
import requests
from test_balance_read_order import (
    _balance_payload,
    _payout,
    _real_client,
    _refresh,
    _spend,
    _streamer,
    _twitch,
)
from test_gql import FakeResponse
from test_history_call_sites import journal, written  # noqa: F401
from test_late_points_message import _while_at_step
from test_websockets_pool_on_message import POOL_MODULE

from TwitchChannelPointsMiner.classes.entities.Streamer import Streamer
from TwitchChannelPointsMiner.classes.Exceptions import StreamerDoesNotExistException
from TwitchChannelPointsMiner.classes.gql.Errors import RetryError
from TwitchChannelPointsMiner.history import journal as journal_module


@pytest.fixture(autouse=True)
def _no_analytics(monkeypatch):
    monkeypatch.setattr(f"{POOL_MODULE}.Settings.enable_analytics", False)


def _nothing():
    pass


def _contributor(during=_nothing, then=None, while_reading=_nothing, error=None):
    """A Twitch that takes the contribution, with `during` run while that
    request is out, and answers a balance read with `then`. Its `log` lists
    the requests."""
    twitch = _twitch(then, while_out=while_reading)
    twitch.gql.log = []
    read = twitch.gql.get_channel_points_context

    def contribute(_channel_id, _goal_id, amount):
        twitch.gql.log.append(amount)
        during()
        return SimpleNamespace(error=error)

    def logged_read(*args, **kwargs):
        twitch.gql.log.append("read")
        return read(*args, **kwargs)

    twitch.gql.contribute_to_community_goal = contribute
    twitch.gql.get_channel_points_context = logged_read
    return twitch


def _contribute(twitch, streamer, amount=40):
    twitch.contribute_to_community_goal(streamer, "goal", "Goal", amount)


def test_a_contribution_with_nothing_meanwhile_is_taken_off_without_a_read():
    streamer = _streamer(90)
    twitch = _contributor(then=77)

    _contribute(twitch, streamer)

    assert (streamer.channel_points, streamer.starting_balance) == (50, 90)
    assert twitch.gql.log == [40]

    # The next one starts from there.
    _contribute(twitch, streamer, 30)
    assert streamer.channel_points == 20
    assert twitch.gql.log == [40, 30]


def test_a_spend_message_during_the_request_is_not_taken_off_again():
    streamer = _streamer(90)
    twitch = _contributor(during=lambda: _spend(streamer, 50), then=50)

    _contribute(twitch, streamer)

    assert streamer.channel_points == 50
    assert twitch.gql.log == [40, "read"]


@pytest.mark.parametrize("paid", [60, 100], ids=["after_the_spend", "before_it"])
def test_a_payout_during_the_request_leaves_the_balance_to_a_read(paid):
    # 10 points came in, and the message doesn't say whether the 40 are
    # already off its balance.
    streamer = _streamer(90)
    twitch = _contributor(during=lambda: _payout(streamer, paid, 10), then=60)

    _contribute(twitch, streamer)

    assert streamer.channel_points == 60
    assert twitch.gql.log == [40, "read"]


def test_a_payout_that_brings_the_same_balance_is_a_new_one():
    # 90, 40 to the goal and a bonus of 40: the number is the one from
    # before, but the message is newer.
    streamer = _streamer(90)
    twitch = _contributor(during=lambda: _payout(streamer, 90, 40), then=90)

    _contribute(twitch, streamer)

    assert streamer.channel_points == 90


@pytest.mark.parametrize(
    "answer, left",
    [(50, 50), (90, 50), (90, 90)],
    ids=["after_the_spend", "before_it", "after_it_and_a_bonus_of_40"],
)
def test_a_read_answered_during_the_request_leaves_the_balance_to_a_read(answer, left):
    streamer = _streamer(90)
    twitch = _contributor(during=lambda: _refresh(_twitch(answer), streamer), then=left)

    _contribute(twitch, streamer)

    assert streamer.channel_points == left
    assert twitch.gql.log == [40, "read"]


def test_another_contribution_during_the_request_leaves_the_balance_to_a_read():
    # A refresh and a goal message can contribute on two threads.
    streamer = _streamer(90)
    other = _contributor()
    twitch = _contributor(during=lambda: _contribute(other, streamer, 20), then=30)

    _contribute(twitch, streamer)

    assert streamer.channel_points == 30
    assert (other.gql.log, twitch.gql.log) == ([20], [40, "read"])


class _Paused:
    """`work` on a thread, held where it calls the `pause` it is given until
    `go_on`."""

    def __init__(self, work):
        self._reached, self._released = threading.Event(), threading.Event()
        self._thread = threading.Thread(target=work, args=(self._pause,), daemon=True)
        self._thread.start()
        assert self._reached.wait(5)

    def _pause(self):
        self._reached.set()
        assert self._released.wait(5)

    def go_on(self):
        self._released.set()
        self._thread.join(5)
        assert not self._thread.is_alive()


def test_a_read_sent_before_the_answer_does_not_undo_the_new_read():
    # A refresh goes out after a payout and before Twitch takes the points,
    # and is answered last.
    streamer = _streamer(90)
    refreshes = []

    def during():
        _payout(streamer, 100, 10)
        refreshes.append(
            _Paused(lambda pause: _refresh(_twitch(100, while_out=pause), streamer))
        )

    _contribute(_contributor(during=during, then=60), streamer)
    assert streamer.channel_points == 60

    refreshes[0].go_on()
    assert streamer.channel_points == 60


def test_of_two_contributions_the_read_after_both_wins():
    # Both are out as a payout comes in, so both read the balance. The first
    # read is from before the second spend, and is answered last.
    streamer = _streamer(90)
    second = _Paused(
        lambda pause: _contribute(_contributor(during=pause, then=40), streamer, 20)
    )
    first = _contributor(
        during=lambda: _payout(streamer, 100, 10), then=60, while_reading=second.go_on
    )

    _contribute(first, streamer)

    assert streamer.channel_points == 40


def test_a_contribution_during_the_read_after_another_reads_as_well():
    # The first one kept the 100 of a payout, which lacks its 40. The second
    # one starts from there, and its new place takes that read's answer away.
    streamer = _streamer(90)
    second = _contributor(then=40)
    first = _contributor(
        during=lambda: _payout(streamer, 100, 10),
        then=60,
        while_reading=lambda: _contribute(second, streamer, 20),
    )

    _contribute(first, streamer)

    assert streamer.channel_points == 40
    assert second.gql.log == [20, "read"]


@pytest.mark.parametrize("settled_by", ["read", "refresh", "message"])
def test_contributions_read_the_balance_until_it_is_settled(settled_by):
    streamer = _streamer(90)

    def fail():
        raise RetryError("ChannelPointsContext", [])

    # Its balance lacks the 40, and the read that would tell fails.
    _contribute(
        _contributor(during=lambda: _payout(streamer, 100, 10), while_reading=fail),
        streamer,
    )
    assert streamer.channel_points == 100

    second = _contributor(while_reading=fail)
    _contribute(second, streamer, 20)
    assert streamer.channel_points == 80
    assert second.gql.log == [20, "read"]

    if settled_by == "read":
        third = _contributor(then=35)
        _contribute(third, streamer, 5)
        assert third.gql.log == [5, "read"]
    elif settled_by == "refresh":
        _refresh(_twitch(35), streamer)
    else:
        _spend(streamer, 35)
    assert streamer.channel_points == 35

    last = _contributor(then=77)
    _contribute(last, streamer, 5)
    assert streamer.channel_points == 30
    assert last.gql.log == [5]


def test_a_contribution_refused_on_an_unsettled_balance_reads_it():
    # The 100 lacks the 80 that went to the first goal, and the read that
    # would tell fails. Twitch refuses the next 40, as only 20 are left.
    streamer = _streamer(90)

    def fail():
        raise RetryError("ChannelPointsContext", [])

    _contribute(
        _contributor(during=lambda: _payout(streamer, 100, 10), while_reading=fail),
        streamer,
        80,
    )
    refused = _contributor(then=20, error="NOT_ENOUGH_POINTS")

    _contribute(refused, streamer)

    assert streamer.channel_points == 20
    assert refused.gql.log == [40, "read"]


def test_a_contribution_refused_as_another_left_the_balance_unsettled_reads_it():
    # Both start from 90. The other one's 40 are not off the 100 that a
    # payout brings, and its read fails, so Twitch refuses the 80.
    streamer = _streamer(90)

    def fail():
        raise RetryError("ChannelPointsContext", [])

    other = _contributor(during=lambda: _payout(streamer, 100, 10), while_reading=fail)
    refused = _contributor(
        during=lambda: _contribute(other, streamer),
        then=60,
        error="NOT_ENOUGH_POINTS",
    )

    _contribute(refused, streamer, 80)

    assert streamer.channel_points == 60
    assert refused.gql.log == [80, "read"]


def test_a_refused_contribution_keeps_the_balance():
    streamer = _streamer(90)
    twitch = _contributor(
        during=lambda: _payout(streamer, 100, 10), then=77, error="NOT_IN_STOCK"
    )

    _contribute(twitch, streamer)

    assert streamer.channel_points == 100
    assert twitch.gql.log == [40]


def test_a_contribution_without_an_answer_keeps_the_balance():
    streamer = _streamer(90)

    def fail():
        _payout(streamer, 100, 10)
        raise RetryError("ContributeCommunityPointsCommunityGoal", [])

    twitch = _contributor(during=fail, then=77)

    _contribute(twitch, streamer)

    assert streamer.channel_points == 100
    assert twitch.gql.log == [40]


def test_a_spend_message_after_a_failed_try_counts_as_the_contributions():
    # The first try reached Twitch and its answer got lost. The client sends
    # the same transaction again, so the message is about the first one.
    streamer = _streamer(90)
    sent = []

    def lost():
        sent.append("lost")
        _spend(streamer, 50)
        raise requests.Timeout("read timed out")

    def taken():
        sent.append("taken")
        return FakeResponse(
            {
                "data": {"contributeCommunityPointsCommunityGoal": {"error": None}},
                "extensions": {
                    "operationName": "ContributeCommunityPointsCommunityGoal"
                },
            }
        )

    def read():
        sent.append("read")
        return _balance_payload(50)

    _contribute(_real_client(lost, taken, read), streamer)

    assert streamer.channel_points == 50
    assert sent == ["lost", "taken", "read"]


@pytest.mark.parametrize(
    "error",
    [
        RetryError("ChannelPointsContext", []),
        StreamerDoesNotExistException(),
        ValueError("made up"),
    ],
    ids=lambda error: type(error).__name__,
)
def test_a_failed_read_keeps_the_pushed_balance(error):
    streamer = _streamer(90)

    def fail():
        raise error

    twitch = _contributor(during=lambda: _spend(streamer, 50), while_reading=fail)

    _contribute(twitch, streamer)

    assert streamer.channel_points == 50
    assert twitch.gql.log == [40, "read"]


def test_a_failed_read_is_not_tried_again():
    streamer = _streamer(90)
    sent = []

    def taken():
        sent.append("taken")
        _spend(streamer, 50)
        return FakeResponse(
            {
                "data": {"contributeCommunityPointsCommunityGoal": {"error": None}},
                "extensions": {
                    "operationName": "ContributeCommunityPointsCommunityGoal"
                },
            }
        )

    def lost():
        sent.append("lost")
        raise requests.Timeout("read timed out")

    _contribute(_real_client(taken, lost, lost), streamer)

    assert streamer.channel_points == 50
    assert sent == ["taken", "lost"]


@pytest.mark.parametrize(
    "answer",
    [
        SimpleNamespace(community=None),
        SimpleNamespace(community=SimpleNamespace(channel=None)),
        SimpleNamespace(community=SimpleNamespace(channel=SimpleNamespace(edge=None))),
        SimpleNamespace(
            community=SimpleNamespace(
                channel=SimpleNamespace(edge=SimpleNamespace(community_points=None))
            )
        ),
        SimpleNamespace(
            community=SimpleNamespace(
                channel=SimpleNamespace(
                    edge=SimpleNamespace(community_points=SimpleNamespace(balance=None))
                )
            )
        ),
    ],
    ids=["community", "channel", "edge", "community_points", "balance"],
)
def test_a_read_without_a_balance_keeps_the_pushed_one(answer, caplog):
    streamer = _streamer(90)
    twitch = _contributor(during=lambda: _spend(streamer, 50))

    def read(_username, before_send, **_retries):
        before_send()
        return answer

    twitch.gql.get_channel_points_context = read
    with caplog.at_level("DEBUG"):
        _contribute(twitch, streamer)

    assert streamer.channel_points == 50
    assert "Unable to read the balance" not in caplog.text


def test_a_message_during_the_read_wins():
    streamer = _streamer(90)
    twitch = _contributor(
        during=lambda: _spend(streamer, 50),
        then=50,
        while_reading=lambda: _payout(streamer, 60, 10),
    )

    _contribute(twitch, streamer)

    assert streamer.channel_points == 60


def test_a_stopping_miner_does_not_read_the_balance():
    streamer = _streamer(90)

    def during():
        _spend(streamer, 50)
        twitch.running = False

    twitch = _contributor(during=during, then=77)

    _contribute(twitch, streamer)

    assert streamer.channel_points == 50
    assert twitch.gql.log == [40]


def test_the_read_does_not_wait_for_a_read_slot():
    # A goal message contributes on the websocket's thread, and the slots can
    # be taken by other channels' slow reads.
    class NoneFree:
        def __enter__(self):
            raise AssertionError("waits for a slot")

        def __exit__(self, *_exc):
            return False

    streamer = _streamer(90)
    twitch = _contributor(during=lambda: _payout(streamer, 100, 10), then=60)
    twitch.channel_points_semaphore = NoneFree()

    _contribute(twitch, streamer)

    assert streamer.channel_points == 60


def test_the_read_comes_after_the_spend_is_recorded(journal):  # noqa: F811
    # Stopping the miner waits for the spend, not for the read.
    streamer = _streamer(90)
    seen = []

    def while_reading():
        spends = [spend["amount"] for spend in written(journal, "spend")]
        seen.append((spends, dict(journal_module.JOURNAL._spending)))

    twitch = _contributor(
        during=lambda: _spend(streamer, 50), then=50, while_reading=while_reading
    )

    _contribute(twitch, streamer)

    assert seen == [([40], {})]
    # The one spend, however the balance came about.
    assert [spend["amount"] for spend in written(journal, "spend")] == [40]


def test_a_spend_is_recorded_though_the_balance_has_to_wait(
    journal, monkeypatch  # noqa: F811
):
    # Ctrl+C stopped the main thread as it was storing this channel's balance,
    # and the contribution of another thread is accepted meanwhile.
    monkeypatch.setattr(journal_module, "STOP_SPEND_SECONDS", 0.05)
    streamer = _streamer(90)
    recorded = threading.Event()
    record_spend = journal.record_spend
    monkeypatch.setattr(
        journal,
        "record_spend",
        lambda *args, **kwargs: (record_spend(*args, **kwargs), recorded.set()),
    )
    contribution = threading.Thread(
        target=_contribute, args=(_contributor(), streamer), daemon=True
    )
    with streamer._push_lock:
        contribution.start()
        assert recorded.wait(5)
        journal.stop()
    contribution.join(5)

    assert not contribution.is_alive()
    assert [spend["amount"] for spend in written(journal, "spend")] == [40]
    assert streamer.channel_points == 50


def _goal(goal_id):
    return SimpleNamespace(
        id=goal_id,
        title=goal_id,
        is_in_stock=True,
        points_contributed=0,
        amount_needed=100_000,
        per_stream_user_maximum_contribution=40,
        status="STARTED",
    )


@pytest.mark.parametrize("left, second", [(25, 25), (0, None), (200, 40)])
def test_the_next_goal_is_limited_by_the_balance_that_was_read(left, second):
    # Through the refresh, as at startup.
    streamer = _streamer(90, goals=True)
    messages = iter([lambda: _spend(streamer, 50)])
    twitch = _contributor(during=lambda: next(messages, _nothing)(), then=left)
    first_read = _twitch(90, goals=[_goal("first"), _goal("second")]).gql
    reads = iter([first_read.get_channel_points_context])
    reread = twitch.gql.get_channel_points_context
    twitch.gql.get_channel_points_context = lambda *args, **kwargs: next(reads, reread)(
        *args, **kwargs
    )
    twitch.gql.get_user_points_contribution = lambda _username: SimpleNamespace(
        goal_contributions=[
            SimpleNamespace(id=goal_id, user_points_contributed_this_stream=0)
            for goal_id in ("first", "second")
        ]
    )

    twitch.load_channel_points_context(streamer)

    assert twitch.gql.log == [40, "read", *([second] if second else [])]
    assert streamer.channel_points == left - (second or 0)


class _Interrupted(Streamer):
    """Runs `before_store` and `after_store` around the next store, as
    another thread can: reads take no lock."""

    before_store = after_store = None

    def _Streamer__store_balance(self, *args, **kwargs):
        before, after = self.before_store, self.after_store
        self.before_store = self.after_store = None
        if before is not None:
            before()
        stored = super()._Streamer__store_balance(*args, **kwargs)
        if after is not None:
            after()
        return stored


@pytest.mark.parametrize("failed", [False, True])
def test_a_read_answered_as_the_amount_is_taken_off_leads_to_another(failed):
    # The answer has the 40 off and 10 more. It comes in after the comparison
    # and before the store.
    streamer = _Interrupted("alpha", explicitly_configured=True)
    streamer.channel_points = 90

    def during():
        read = streamer.start_balance_read()
        streamer.before_store = lambda: streamer.set_balance(60, read=read)

    def fail():
        raise RetryError("ChannelPointsContext", [])

    twitch = _contributor(
        during=during, then=60, while_reading=fail if failed else _nothing
    )

    _contribute(twitch, streamer)

    assert streamer.before_store is None
    assert streamer.channel_points == (50 if failed else 60)
    assert twitch.gql.log == [40, "read"]

    # The next one reads only if that failed.
    following = _contributor(then=50)
    _contribute(following, streamer, 10)
    assert streamer.channel_points == 50
    assert following.gql.log == ([10, "read"] if failed else [10])


def test_a_newer_read_answered_as_the_amount_is_taken_off_stays():
    # A read sent before the contribution is answered right after the store,
    # then one that was sent after it, and the last one fails.
    streamer = _Interrupted("alpha", explicitly_configured=True)
    streamer.channel_points = 90

    def during():
        older = streamer.start_balance_read()

        def answers():
            streamer.set_balance(60, read=older)
            streamer.set_balance(70, read=streamer.start_balance_read())

        streamer.after_store = answers

    def fail():
        raise RetryError("ChannelPointsContext", [])

    twitch = _contributor(during=during, while_reading=fail)

    _contribute(twitch, streamer)

    assert streamer.after_store is None
    assert streamer.channel_points == 70


@pytest.mark.parametrize("late", [100, 80], ids=["same", "other"])
@pytest.mark.parametrize("when", ["request", "before_store", "after_store"])
def test_an_older_answer_not_kept_during_the_spend_leads_to_a_read(late, when):
    # Two reads were out, and the answer to the later one, 100, is in. The
    # other one's isn't kept: it comes in while the contribution is out, or
    # as the amount is taken off. Twitch may have handled it after the spend
    # all the same, so a read tells (#684).
    streamer = _Interrupted("alpha", explicitly_configured=True)
    streamer.channel_points = 50
    older, newer = streamer.start_balance_read(), streamer.start_balance_read()
    streamer.set_balance(100, read=newer)
    answered = []

    def answer():
        answered.append(streamer.set_balance(late, read=older))

    def during():
        if when == "request":
            answer()
        else:
            setattr(streamer, when, answer)

    twitch = _contributor(during=during, then=100)

    _contribute(twitch, streamer, 50)

    # After the store, the balance the spend left is newer than both: the
    # spend's own check sees the answer came in.
    assert answered == [late == 100 or when == "after_store"]
    assert twitch.gql.log == [50, "read"]
    assert streamer.channel_points == 100
    assert streamer.start_balance_read().settled is True


@pytest.mark.parametrize("sent_ns", [1, None])
def test_a_message_at_any_step_of_taking_the_amount_off_wins(sent_ns):
    # It has the 40 off and 10 more: whichever comes first, 60 is left.
    step = 0
    results = set()
    while True:
        step += 1
        streamer = _streamer(90)
        before = streamer.start_balance_read().stored
        if not _while_at_step(
            lambda: results.add(streamer.take_off_spend(40, before)),
            step,
            lambda: streamer.set_balance(60, payout=10, sent_ns=sent_ns),
        ):
            break
        assert streamer.channel_points == 60, step

    # A step for each of the method's own lines, at least.
    assert step > 6
    assert results == {True, False}
