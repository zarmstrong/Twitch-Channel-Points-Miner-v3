"""A balance read (a GraphQL request) against the balances that arrive while
it is out (#661).

The answer describes the channel as of the request. A payout, a spend or a
goal contribution handled meanwhile is newer, so the answer may not put the
older balance back. The production reads and the PubSub handler run here,
with only Twitch's answers replaced.
"""

import io
import logging
import sys
import threading
from types import SimpleNamespace

import pytest
import requests
from test_gql import FakeResponse, client_session
from test_websockets_pool_on_message import (
    POOL_MODULE,
    _points_earned,
    _pubsub,
    _websocket,
)

from TwitchChannelPointsMiner.classes.entities.Streamer import (
    Streamer,
    StreamerSettings,
)
from TwitchChannelPointsMiner.classes.gql.Integration import GQL
from TwitchChannelPointsMiner.classes.Twitch import Twitch
from TwitchChannelPointsMiner.classes.WebSocketsPool import WebSocketsPool
from TwitchChannelPointsMiner.utils import AttemptStrategy


@pytest.fixture(autouse=True)
def _no_analytics(monkeypatch):
    monkeypatch.setattr(f"{POOL_MODULE}.Settings.enable_analytics", False)


def _refresh(twitch, streamer):
    twitch.load_channel_points_context(streamer)


def _bonus_check(twitch, streamer):
    twitch._Twitch__claim_bonus_without_push(streamer, [streamer])


both_reads = pytest.mark.parametrize(
    "read", [_refresh, _bonus_check], ids=lambda read: read.__name__.strip("_")
)


def _streamer(balance=None, goals=False):
    settings = StreamerSettings(community_goals=goals)
    streamer = Streamer("alpha", settings=settings, explicitly_configured=True)
    streamer.channel_id = "2"
    if balance is not None:
        streamer.channel_points = balance
    return streamer


def _twitch(balance, while_out=lambda: None, claim=None, goals=(), again=None):
    """A Twitch whose channel points request is answered with `balance`,
    after `while_out` ran. Requests after the first are answered with
    `again` if given, with nothing run meanwhile. `twitch.gql.answered`
    lists the balances answered."""
    answered = []

    def get_channel_points_context(_username, before_send=lambda: None, **_retries):
        before_send()
        if answered and again is not None:
            answer = again
        else:
            if not answered:
                while_out()
            answer = balance
        answered.append(answer)
        points = SimpleNamespace(
            balance=answer,
            active_multipliers=[SimpleNamespace(factor=1.2)],
            available_claim=claim,
        )
        return SimpleNamespace(
            community=SimpleNamespace(
                channel=SimpleNamespace(
                    edge=SimpleNamespace(community_points=points),
                    community_points_settings=SimpleNamespace(goals=list(goals)),
                )
            )
        )

    twitch = Twitch.__new__(Twitch)
    twitch.running = True

    twitch.gql = SimpleNamespace(
        get_channel_points_context=get_channel_points_context,
        contribute_to_community_goal=lambda *_args: SimpleNamespace(error=None),
        answered=answered,
    )
    return twitch


def _payout(streamer, balance=5010, points=20):
    WebSocketsPool.on_message(
        _websocket([streamer]), _points_earned("WATCH", points, balance=balance)
    )


def _spend(streamer, balance=3990):
    WebSocketsPool.on_message(
        _websocket([streamer]),
        _pubsub(
            "community-points-user-v1",
            "2",
            {
                "type": "points-spent",
                "data": {
                    "timestamp": "2026-12-14T19:00:00.123456Z",
                    "balance": {"balance": balance, "channel_id": "2"},
                },
            },
        ),
    )


@both_reads
@pytest.mark.parametrize("push, pushed", [(_payout, 5010), (_spend, 3990)])
def test_a_balance_pushed_while_a_read_is_out_wins(read, push, pushed):
    streamer = _streamer(4990)

    read(_twitch(4990, while_out=lambda: push(streamer)), streamer)

    assert (streamer.channel_points, streamer.starting_balance) == (pushed, 4990)

    # The next read is newer than the push.
    read(_twitch(5030), streamer)
    assert (streamer.channel_points, streamer.starting_balance) == (5030, 4990)


@both_reads
@pytest.mark.parametrize(
    "push, pushed, start", [(_payout, 5010, 4990), (_spend, 3990, 3990)]
)
def test_a_first_balance_pushed_while_a_read_is_out_wins(read, push, pushed, start):
    streamer = _streamer()

    read(_twitch(4980, while_out=lambda: push(streamer)), streamer)

    assert (streamer.channel_points, streamer.starting_balance) == (pushed, start)


@both_reads
@pytest.mark.parametrize("balance", [5030, 4500, 0])
def test_a_read_with_no_push_meanwhile_updates_the_balance(read, balance):
    streamer = _streamer()
    _payout(streamer)

    read(_twitch(balance), streamer)

    assert (streamer.channel_points, streamer.starting_balance) == (balance, 4990)


@both_reads
def test_of_two_first_reads_the_one_answered_last_is_read_again(read):
    # Sent by two threads before a balance was known. The one sent first is
    # answered last, with another balance: which of the two Twitch handled
    # last can't be told, so it reads once more (#684).
    streamer = _streamer()
    twitch = _twitch(5000, while_out=lambda: read(_twitch(4990), streamer), again=5005)

    read(twitch, streamer)

    assert (streamer.channel_points, streamer.starting_balance) == (5005, 4990)
    assert twitch.gql.answered == [5000, 5005]


def _read_after_spend(twitch, streamer):
    twitch._Twitch__read_balance_again(streamer)


all_reads = [_refresh, _bonus_check, _read_after_spend]


@pytest.mark.parametrize("first", all_reads, ids=lambda read: read.__name__.strip("_"))
@pytest.mark.parametrize("then", all_reads, ids=lambda read: read.__name__.strip("_"))
@pytest.mark.parametrize("known", [None, 50])
def test_of_two_reads_out_at_once_the_answer_to_the_later_send_stays(
    first, then, known
):
    # `first` is sent at 60. Points come in on Twitch's side, and `then` is
    # sent and answered with 70 while `first` is still out. `first` is
    # answered last, with 60 (#684). It then reads once more, and Twitch has
    # 75 by then.
    streamer = _streamer(known)
    twitch = _twitch(60, while_out=lambda: then(_twitch(70), streamer), again=75)

    first(twitch, streamer)

    assert streamer.channel_points == 75
    assert twitch.gql.answered == [60, 75]
    assert streamer.starting_balance == (70 if known is None else 50)
    assert streamer.start_balance_read().settled is True

    # A read sent after both still updates it.
    later = _twitch(80)
    first(later, streamer)
    assert streamer.channel_points == 80
    assert later.gql.answered == [80]
    assert streamer.start_balance_read().settled is True


def test_reading_again_stops_after_three_reads():
    # Each read is answered after another one sent later, with another
    # balance each time. The balance is left unsettled, so the next spend
    # reads again.
    streamer = _streamer(50)
    sent = []
    others = iter([70, 71, 72, 73])

    def get_channel_points_context(_username, before_send, **_retries):
        before_send()
        sent.append("again")
        _refresh(_twitch(next(others)), streamer)
        return _twitch(60).gql.get_channel_points_context(_username)

    twitch = _twitch(None)
    twitch.gql.get_channel_points_context = get_channel_points_context

    _read_after_spend(twitch, streamer)

    assert sent == ["again"] * 3
    assert streamer.channel_points == 72
    assert streamer.start_balance_read().settled is False


@pytest.mark.parametrize("first", all_reads, ids=lambda read: read.__name__.strip("_"))
def test_of_two_reads_out_at_once_with_the_same_balance_none_is_read_again(first):
    streamer = _streamer(50)
    twitch = _twitch(70, while_out=lambda: _refresh(_twitch(70), streamer), again=75)

    first(twitch, streamer)

    assert streamer.channel_points == 70
    assert twitch.gql.answered == [70]
    assert streamer.start_balance_read().settled is True


def test_a_balance_read_says_when_only_another_read_can_tell():
    streamer = _streamer(50)
    older, newer = streamer.start_balance_read(), streamer.start_balance_read()
    assert streamer.set_balance(70, read=newer) is True
    assert streamer.set_balance(70, read=older) is True
    assert (streamer.channel_points, streamer.start_balance_read().settled) == (
        70,
        True,
    )
    assert streamer.set_balance(60, read=older) is False
    assert (streamer.channel_points, streamer.start_balance_read().settled) == (
        70,
        False,
    )
    assert streamer.set_balance(75, read=streamer.start_balance_read()) is True
    assert (streamer.channel_points, streamer.start_balance_read().settled) == (
        75,
        True,
    )

    # Answers in the order of their sends, and an answer after a push.
    older, newer = streamer.start_balance_read(), streamer.start_balance_read()
    assert streamer.set_balance(80, read=older) is True
    assert streamer.set_balance(90, read=newer) is True
    assert streamer.set_balance(100, payout=10) is True
    assert streamer.set_balance(85, read=older) is True
    assert (streamer.channel_points, streamer.start_balance_read().settled) == (
        100,
        True,
    )


@pytest.mark.parametrize(
    "then", [_refresh, _bonus_check], ids=lambda read: read.__name__.strip("_")
)
@pytest.mark.parametrize(
    "during, kept, sends",
    [("first", 60, ["first", "second"]), ("second", 75, ["first", "second", "again"])],
)
def test_a_retry_is_as_new_as_its_own_send(then, during, kept, sends):
    # The refresh's first try times out, and the client sends it again. The
    # other read is sent and answered with 70 during one of the tries. In the
    # second, the retry is answered last with another balance, and the
    # refresh reads once more.
    streamer = _streamer(50)
    sent = []

    def other_read():
        then(_twitch(70), streamer)

    def first():
        sent.append("first")
        if during == "first":
            other_read()
        raise requests.Timeout("read timed out")

    def second():
        sent.append("second")
        if during == "second":
            other_read()
        return _balance_payload(60)

    def again():
        sent.append("again")
        return _balance_payload(75)

    _refresh(_real_client(first, second, again), streamer)

    assert sent == sends
    assert streamer.channel_points == kept


def test_when_the_read_again_fails_the_next_spend_reads():
    streamer = _streamer(50)
    sent = []

    def first():
        sent.append("first")
        _bonus_check(_twitch(70), streamer)
        return _balance_payload(60)

    def again():
        sent.append("again")
        raise requests.Timeout("read timed out")

    _refresh(_real_client(first, again), streamer)

    assert sent == ["first", "again"]
    assert streamer.channel_points == 70
    assert streamer.start_balance_read().settled is False

    contributor = _twitch(80)
    contributor.contribute_to_community_goal(streamer, "goal", "Goal", 20)
    assert contributor.gql.answered == [80]
    assert streamer.channel_points == 80


@pytest.mark.parametrize("retired", [False, True])
def test_the_bonus_check_reads_again_after_its_claim_while_tracked(retired):
    # A channel that leaves the list during the claim isn't read again.
    streamer = _streamer(50)
    streamers = [streamer]
    events = []
    twitch = _twitch(
        60,
        while_out=lambda: _refresh(_twitch(70), streamer),
        claim=SimpleNamespace(id="bonus"),
        again=75,
    )

    def claim(*_args, **_retries):
        events.append("claim")
        if retired:
            streamers.remove(streamer)

    twitch.gql.claim_community_points = claim

    twitch._Twitch__claim_bonus_without_push(streamer, streamers)

    assert events == ["claim"]
    assert twitch.gql.answered == ([60] if retired else [60, 75])
    assert streamer.channel_points == (70 if retired else 75)


@both_reads
def test_a_push_while_the_read_waits_for_its_turn_does_not_outdate_it(read):
    # The request goes out after the push, so its answer is the newer one.
    streamer = _streamer(4990)
    twitch = _twitch(5030)

    class SlotFreedAfterAPayout:
        def __enter__(self):
            _payout(streamer)

        def __exit__(self, *_exc):
            return False

    twitch.channel_points_semaphore = SlotFreedAfterAPayout()
    read(twitch, streamer)

    assert streamer.channel_points == 5030


def _real_client(*sends):
    """A Twitch with the production GraphQL client, whose HTTP requests are
    answered by `sends` in turn."""
    sends = iter(sends)
    twitch = Twitch.__new__(Twitch)
    twitch.running = True
    twitch.gql = GQL(
        client_session(),
        attempt_strategy=AttemptStrategy(attempts=2, attempt_interval_seconds=0),
        post_request=lambda *_args, **_kwargs: next(sends)(),
    )
    return twitch


def _balance_payload(balance):
    points = {"balance": balance, "activeMultipliers": [], "availableClaim": None}
    channel = {
        "self": {"communityPoints": points},
        "communityPointsSettings": {"goals": []},
    }
    return FakeResponse(
        {
            "data": {"community": {"channel": channel}},
            "extensions": {"operationName": "ChannelPointsContext"},
        }
    )


@both_reads
def test_a_payout_during_a_request_of_the_real_client_wins(read):
    streamer = _streamer(4990)

    def answer():
        _payout(streamer)
        return _balance_payload(4990)

    read(_real_client(answer), streamer)

    assert streamer.channel_points == 5010


@pytest.mark.parametrize("paid_during, kept", [("first", 60), ("second", 5010)])
def test_an_answer_is_as_new_as_the_send_it_answers(paid_during, kept):
    # The first request times out, so the client sends it again.
    streamer = _streamer(4990)
    sent = []

    def first():
        sent.append("first")
        if paid_during == "first":
            _payout(streamer)
        raise requests.Timeout("read timed out")

    def second():
        sent.append("second")
        if paid_during == "second":
            _payout(streamer)
        return _balance_payload(60)

    _refresh(_real_client(first, second), streamer)

    assert sent == ["first", "second"]
    assert streamer.channel_points == kept


@both_reads
def test_a_goal_contribution_made_while_a_read_is_out_is_not_undone(read):
    streamer = _streamer(5000)
    contributor = _twitch(None)

    def contribute():
        contributor.contribute_to_community_goal(streamer, "goal", "Goal", 100)

    read(_twitch(5000, while_out=contribute), streamer)

    assert streamer.channel_points == 4900


@both_reads
@pytest.mark.parametrize("known", [None, 5000])
@pytest.mark.parametrize("answer", [None, 4990.0, "4990", True, float("inf")])
def test_a_read_without_a_usable_balance_changes_nothing(read, known, answer):
    streamer = _streamer(known)

    read(_twitch(answer), streamer)

    assert (streamer.channel_points, streamer.starting_balance) == (known or 0, known)


@both_reads
def test_an_unusable_pushed_balance_does_not_outdate_a_read(read):
    streamer = _streamer(4990)

    read(_twitch(5030, while_out=lambda: _payout(streamer, float("inf"))), streamer)

    assert streamer.channel_points == 5030


def test_the_rest_of_an_answer_with_an_older_balance_still_counts():
    # The multipliers, the goals and the bonus are used, and what goes to a
    # goal is limited by the newer balance.
    streamer = _streamer(5000, goals=True)
    goal = SimpleNamespace(
        id="goal",
        title="Goal",
        is_in_stock=True,
        points_contributed=0,
        amount_needed=100_000,
        per_stream_user_maximum_contribution=100_000,
        status="STARTED",
    )
    twitch = _twitch(
        5000,
        while_out=lambda: _spend(streamer, balance=60),
        claim=SimpleNamespace(id="bonus"),
        goals=[goal],
    )
    claimed, contributed = [], []
    twitch.gql.claim_community_points = lambda *args, **_retries: claimed.append(args)
    twitch.gql.get_user_points_contribution = lambda _username: SimpleNamespace(
        goal_contributions=[
            SimpleNamespace(id="goal", user_points_contributed_this_stream=0)
        ]
    )
    twitch.gql.contribute_to_community_goal = lambda *args: (
        contributed.append(args) or SimpleNamespace(error=None)
    )

    twitch.load_channel_points_context(streamer)

    assert contributed == [("2", "goal", 60)]
    assert streamer.channel_points == 0
    assert claimed == [("2", "bonus")]
    assert streamer.activeMultipliers == [{"factor": 1.2}]


def _push_at_step(store, push, step):
    """Run `store`, with `push` coming in at its `step`-th traced line, as
    another thread can. False once `store` has fewer steps."""
    steps = [0]

    def trace(_frame, event, _arg):
        if event == "line":
            steps[0] += 1
            if steps[0] == step:
                sys.settrace(None)
                push()
                return None
        return trace

    previous = sys.gettrace()
    sys.settrace(trace)
    try:
        store()
    finally:
        sys.settrace(previous)
    return steps[0] >= step


@pytest.mark.parametrize("known", [None, 4900])
def test_a_push_at_any_step_of_storing_an_answer_wins(known):
    # The answer is in and being stored as the payout is handled.
    step = 0
    while True:
        step += 1
        streamer = _streamer(known)
        started = streamer.start_balance_read()
        if not _push_at_step(
            lambda: streamer.set_balance(4990, read=started),
            lambda: streamer.set_balance(5010, payout=20),
            step,
        ):
            break
        assert streamer.channel_points == 5010, step
        assert streamer.starting_balance == (known or 4990), step

    # A step for each of the store's own lines, at least.
    assert step > 4


@pytest.mark.parametrize("known", [None, 4900])
@pytest.mark.parametrize("stored", ["older", "newer"])
def test_an_answer_at_any_step_of_storing_another_leaves_the_later_send_s(
    known, stored
):
    # Two reads went out with no balance in between, and their answers are
    # stored on two threads at once (#684). The older one comes in last only
    # when it is stored meanwhile after the newer one; then the balance is
    # unsettled however the steps fall.
    step = 0
    starts = set()
    while True:
        step += 1
        streamer = _streamer(known)
        older = streamer.start_balance_read()
        newer = streamer.start_balance_read()
        results = {}
        answers = {
            "older": lambda: results.update(
                older=streamer.set_balance(4990, read=older)
            ),
            "newer": lambda: results.update(
                newer=streamer.set_balance(5010, read=newer)
            ),
        }
        meanwhile = answers["newer" if stored == "older" else "older"]
        if not _push_at_step(answers[stored], meanwhile, step):
            break
        assert streamer.channel_points == 5010, step
        assert results["newer"] is True, step
        assert streamer.start_balance_read().settled is results["older"], step
        starts.add(streamer.starting_balance)

    assert step > 4
    # Whichever answer brings a first balance is its baseline.
    assert starts <= ({4990, 5010} if known is None else {4900})


def test_storing_an_answer_waits_for_no_lock():
    # end() reads balances as a signal handler, on a thread it may have
    # stopped in the middle of a store. It also waits for a config reload,
    # which stores the answers to its reads.
    streamer = _streamer(4990)
    read = []
    stopped, go_on = threading.Event(), threading.Event()

    def store():
        _push_at_step(
            lambda: streamer.set_balance(5010, payout=20),
            lambda: (stopped.set(), go_on.wait(5)),
            5,
        )

    storing = threading.Thread(target=store, daemon=True)
    storing.start()
    assert stopped.wait(5)
    assert streamer._push_lock.locked()

    def use():
        streamer.set_balance(5030, read=streamer.start_balance_read())
        read.append((streamer.channel_points, streamer.starting_balance))

    other = threading.Thread(target=use, daemon=True)
    other.start()
    other.join(2)
    meanwhile = list(read)
    go_on.set()
    storing.join(5)
    other.join(5)

    assert meanwhile == [(5030, 4990)]


def test_an_answer_that_is_not_kept_waits_for_no_lock_either():
    # Not even a log handler's, which the thread end() stopped may hold
    # (#684). The answer to a read sent later is in already.
    streamer = _streamer(4990)
    older = streamer.start_balance_read()
    streamer.set_balance(5010, read=streamer.start_balance_read())
    handler = logging.StreamHandler(io.StringIO())
    module_logger = logging.getLogger(Streamer.__module__)
    level, disabled = module_logger.level, module_logger.disabled
    module_logger.addHandler(handler)
    module_logger.setLevel(logging.DEBUG)
    module_logger.disabled = False
    held, release = threading.Event(), threading.Event()

    def hold():
        handler.acquire()
        try:
            held.set()
            release.wait(5)
        finally:
            handler.release()

    holder = threading.Thread(target=hold, daemon=True)
    storing = threading.Thread(
        target=lambda: streamer.set_balance(4990, read=older), daemon=True
    )
    try:
        holder.start()
        assert held.wait(5)
        storing.start()
        storing.join(2)
        waited = storing.is_alive()
    finally:
        release.set()
        holder.join(5)
        storing.join(5)
        module_logger.removeHandler(handler)
        module_logger.setLevel(level)
        module_logger.disabled = disabled

    assert not waited
    assert streamer.channel_points == 5010
