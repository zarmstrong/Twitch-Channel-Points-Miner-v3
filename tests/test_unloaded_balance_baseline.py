"""A channel whose balance didn't load when it was added (#632).

Its points read 0 until a balance arrives. That 0 isn't what the channel
had, so neither the session report nor the daily report may count from it:
the first balance known since is the baseline. The production loader runs
here, with only Twitch's answers replaced.
"""

import sys
import threading
from datetime import date, datetime
from importlib import import_module
from types import MethodType, SimpleNamespace
from unittest.mock import patch

import pytest
from test_auto_mine_badge_drops import FakeCatalog
from test_auto_mine_badge_drops import FakeTwitch as BadgeTwitch
from test_source_switch_reload import _followers_twitch, _miner
from test_websockets_pool_on_message import (
    POOL_MODULE,
    _points_earned,
    _pubsub,
    _websocket,
)
from test_wildcard_categories import _bare_miner

from TwitchChannelPointsMiner.classes.Chat import ChatPresence
from TwitchChannelPointsMiner.classes.entities.Streamer import (
    Streamer,
    StreamerSettings,
)
from TwitchChannelPointsMiner.classes.gql.Errors import RetryError
from TwitchChannelPointsMiner.classes.Settings import Settings
from TwitchChannelPointsMiner.classes.Twitch import Twitch
from TwitchChannelPointsMiner.classes.WebSocketsPool import WebSocketsPool
from TwitchChannelPointsMiner.logger import LoggingFormat
from TwitchChannelPointsMiner.TwitchChannelPointsMiner import TwitchChannelPointsMiner

MODULE = "TwitchChannelPointsMiner.TwitchChannelPointsMiner"
FAILED = object()


def _answer(balance):
    points = SimpleNamespace(
        balance=balance, active_multipliers=[], available_claim=None
    )
    return SimpleNamespace(
        community=SimpleNamespace(
            channel=SimpleNamespace(
                edge=SimpleNamespace(community_points=points),
                community_points_settings=None,
            )
        )
    )


def _load_balances(twitch, balances):
    """Have the production loader answer each channel's requests from its
    list in `balances`, the last one repeating."""

    def get_channel_points_context(username, before_send=lambda: None):
        before_send()
        answers = balances[username]
        balance = answers.pop(0) if len(answers) > 1 else answers[0]
        if balance is FAILED:
            raise RetryError("ChannelPointsContext", ["timeout"])
        return _answer(balance)

    twitch.gql = SimpleNamespace(get_channel_points_context=get_channel_points_context)
    twitch.load_channel_points_context = MethodType(
        Twitch.load_channel_points_context, twitch
    )
    twitch.drop_report_snapshot = lambda: {}
    twitch.unlinked_drop_report = lambda: []


def _with_daily_report(miner, baselines=None, retired=None):
    Settings.logger = SimpleNamespace(
        less=False,
        console_format=LoggingFormat.JSON,
        daily_report=True,
        daily_report_time="09:00",
    )
    miner.daily_report_streamers = dict(baselines or {})
    miner.daily_report_retired_streamers = dict(retired or {})
    miner.daily_report_drop_progress = {}
    miner.daily_report_drop_progress_latest = {}
    miner.daily_report_lock = threading.RLock()
    miner.daily_report_state_dirty = False
    miner.daily_report_save_failing = False
    miner.daily_report_balances_loaded = True
    miner.daily_report_in_progress = None
    miner.daily_report_date = date(2026, 7, 20)
    miner.daily_report_state_path = "/unused/daily-report.json"


def _daily_report(miner, day=21):
    with (
        patch(f"{MODULE}.logger.info") as info,
        patch(f"{MODULE}._save_daily_report_state"),
    ):
        miner._TwitchChannelPointsMiner__send_daily_report_if_due(
            datetime(2026, 7, day, 9, 1)
        )
    return info.call_args.args[0] if info.called else ""


def _session_gains(miner):
    """The "Total Points Gained" of each channel in the session report."""
    miner.session_id = "session"
    miner.logs_file = None
    miner.start_datetime = datetime.now()
    miner.events_predictions = {}
    miner.original_drop_progress = {}
    lines = []

    def info(message, *args, **kwargs):
        if kwargs.get("extra", {}).get("emoji") == ":moneybag:":
            lines.append(message.split("\n")[0])

    with patch(f"{MODULE}.logger") as logger:
        logger.info.side_effect = info
        miner._TwitchChannelPointsMiner__print_report()
    return [line.rsplit(": ", 1)[1] for line in lines]


def _mined_before(username, balance):
    """A Streamer object from STREAMERS that was loaded and mined earlier."""
    streamer = Streamer(username, settings=StreamerSettings(chat=ChatPresence.NEVER))
    streamer.channel_id = "2"
    streamer.channel_points = balance
    return streamer


def _add_configured(miner):
    miner.add_streamers(["alpha"])


def _add_followed(miner):
    miner.refresh_followers({"followers": True})


def _add_category(miner):
    miner._TwitchChannelPointsMiner__add_discovered_category_streamers(
        ["alpha"], [], ChatPresence.NEVER
    )


def _add_badge(miner):
    miner.drop_badge_catalog = FakeCatalog()
    miner.badge_inventory_state = None
    miner.badge_drop_streamer_limit = 1
    miner.badge_drop_category_chat = ChatPresence.NEVER
    miner.badge_drop_category_sort = "VIEWERS_DESC"
    miner.badge_drop_blacklist = {"allowedchannel"}
    miner.sync_campaigns_thread = object()
    badges = BadgeTwitch()
    badges.get_live_streamers_for_category = lambda _selector, **_kwargs: ["alpha"]
    badges.gql = miner.twitch.gql
    badges.load_channel_points_context = MethodType(
        Twitch.load_channel_points_context, badges
    )
    twitch, miner.twitch = miner.twitch, badges
    miner._TwitchChannelPointsMiner__auto_mine_badge_campaigns()
    miner.twitch = twitch


@pytest.mark.parametrize(
    "add",
    [_add_configured, _add_followed, _add_category, _add_badge],
    ids=lambda add: add.__name__,
)
def test_a_channel_added_without_a_balance_counts_from_the_first_one(add):
    twitch = _followers_twitch(("alpha",))
    # Followers loads it a second time once tracked: that fails too.
    _load_balances(twitch, {"alpha": [FAILED]})
    miner = _miner(twitch)
    _with_daily_report(miner)

    add(miner)

    (alpha,) = miner.streamers
    assert alpha.channel_points == 0

    # The next refresh reads what the channel had all along.
    _load_balances(twitch, {"alpha": [5000]})
    twitch.load_channel_points_context(alpha)
    alpha.update_history("WATCH", 10)
    alpha.channel_points = 5010

    assert _session_gains(miner) == ["10"]
    assert "alpha: +10 channel points" in _daily_report(miner)


def test_a_loaded_balance_of_zero_is_a_baseline():
    twitch = _followers_twitch(("alpha",))
    _load_balances(twitch, {"alpha": [0]})
    miner = _miner(twitch)
    _with_daily_report(miner)

    _add_configured(miner)
    (alpha,) = miner.streamers
    alpha.update_history("WATCH", 10)
    alpha.channel_points = 10

    assert miner.original_streamers == [0]
    assert _session_gains(miner) == ["10"]
    assert "alpha: +10 channel points" in _daily_report(miner)


def test_an_answer_without_a_balance_is_no_baseline_either():
    twitch = _followers_twitch(("alpha",))
    _load_balances(twitch, {"alpha": [None]})
    miner = _miner(twitch)
    _with_daily_report(miner)

    _add_configured(miner)
    (alpha,) = miner.streamers
    alpha.channel_points = 5000

    assert "alpha" not in _daily_report(miner)


def test_a_loading_retry_counts_the_payout_that_brought_the_balance(monkeypatch):
    monkeypatch.setattr(f"{POOL_MODULE}.Settings.enable_analytics", False)
    twitch = _followers_twitch(("alpha",))
    _load_balances(twitch, {"alpha": [FAILED]})
    miner = _miner(twitch)
    _with_daily_report(miner)
    submit = miner.ws_pool.submit

    def failing_submit(_topic):
        raise RuntimeError("Twitch is down")

    miner.ws_pool.submit = failing_submit
    with pytest.raises(RuntimeError):
        _add_configured(miner)
    miner.ws_pool.submit = submit

    # Tracked, its loading unfinished: a payout brings its first balance.
    (alpha,) = miner.streamers
    alpha.channel_id = "2"
    WebSocketsPool.on_message(
        _websocket(miner.streamers), _points_earned("WATCH", 10, balance=5010)
    )
    miner.finish_loading(["alpha"])

    assert _session_gains(miner) == ["10"]
    assert "alpha: +10 channel points" in _daily_report(miner)


@pytest.mark.parametrize("loads", [True, False])
def test_a_re_added_channel_counts_from_its_balance_then(loads):
    # The object has the balance from before it was removed: a report since
    # then already counted what it earned.
    twitch = _followers_twitch(("alpha",))
    _load_balances(twitch, {"alpha": [5300 if loads else FAILED]})
    earlier = _mined_before("alpha", 5000)
    miner = _miner(twitch)
    _with_daily_report(miner)

    miner.add_streamers([earlier])
    (alpha,) = miner.streamers
    assert alpha.settings.chat == ChatPresence.NEVER
    assert alpha.explicitly_configured is True
    alpha.channel_points = 5300
    alpha.update_history("WATCH", 10)
    alpha.channel_points = 5310

    assert _session_gains(miner) == ["10"]
    assert "alpha: +10 channel points" in _daily_report(miner)


def test_a_payout_as_the_channel_is_tracked_counts():
    twitch = _followers_twitch(("alpha",))
    _load_balances(twitch, {"alpha": [5000]})
    miner = _miner(twitch)
    _with_daily_report(miner)

    class PaidOnceTracked(list):
        def append(self, streamer):
            super().append(streamer)
            streamer.update_history("WATCH", 10)
            streamer.set_balance(5010, payout=10)

    miner.streamers = PaidOnceTracked()
    _add_configured(miner)

    assert _session_gains(miner) == ["10"]
    assert "alpha: +10 channel points" in _daily_report(miner)


def test_a_balance_that_never_loads_reports_no_gain():
    twitch = _followers_twitch(("alpha",))
    _load_balances(twitch, {"alpha": [FAILED]})
    miner = _miner(twitch)
    _with_daily_report(miner)

    _add_configured(miner)
    (alpha,) = miner.streamers
    alpha.update_history("WATCH", 10)

    assert miner.original_streamers == [None]
    assert _session_gains(miner) == ["0"]
    assert _daily_report(miner) == ""
    assert miner.daily_report_streamers == {}


def test_a_request_from_an_earlier_tracking_sets_no_balance():
    # A refresh sent while the channel was tracked before is answered as it
    # is added back.
    twitch = _followers_twitch(("alpha",))
    _load_balances(twitch, {"alpha": [5000, 5300]})
    load = twitch.load_channel_points_context
    earlier = _mined_before("alpha", 4990)
    miner = _miner(twitch)
    _with_daily_report(miner)

    def load_after_the_old_answer(streamer, claim=True):
        load(earlier)
        load(streamer)

    twitch.load_channel_points_context = load_after_the_old_answer
    miner.add_streamers([earlier])
    (alpha,) = miner.streamers
    alpha.update_history("WATCH", 10)
    alpha.channel_points = 5310

    assert earlier.channel_points == 5000
    assert _session_gains(miner) == ["10"]
    assert "alpha: +10 channel points" in _daily_report(miner)


def test_a_new_object_given_in_streamers_is_the_one_mined():
    twitch = _followers_twitch(("alpha",))
    _load_balances(twitch, {"alpha": [5300]})
    miner = _miner(twitch)
    _with_daily_report(miner)
    alpha = Streamer("alpha")

    miner.add_streamers([alpha])

    assert miner.streamers[0] is alpha


def test_no_goal_contribution_from_the_balance_of_an_earlier_tracking():
    twitch = _followers_twitch(("alpha",))
    _load_balances(twitch, {"alpha": [FAILED]})
    miner = _miner(twitch)
    _with_daily_report(miner)
    miner.add_streamers([_mined_before("alpha", 5000)])
    (alpha,) = miner.streamers

    # As a community goal PubSub event does, before any balance loaded.
    alpha.community_goals = {
        "goal": SimpleNamespace(
            title="Goal",
            status="STARTED",
            is_in_stock=True,
            per_stream_user_maximum_contribution=100,
            points_contributed=0,
            amount_left=lambda: 100,
        )
    }
    client = Twitch.__new__(Twitch)
    contributed = []
    client.gql = SimpleNamespace(
        get_user_points_contribution=lambda _username: SimpleNamespace(
            goal_contributions=[
                SimpleNamespace(id="goal", user_points_contributed_this_stream=0)
            ]
        ),
        contribute_to_community_goal=lambda *args: contributed.append(args)
        or SimpleNamespace(error=None),
    )
    client.contribute_to_community_goals(alpha)

    assert contributed == []
    assert alpha.starting_balance is None


class _Loaded(Exception):
    """Raised once startup has recorded its baselines."""


@pytest.mark.parametrize("mined_before", [False, True])
@pytest.mark.parametrize("first_report", [True, False])
def test_startup_takes_no_baseline_from_a_balance_that_did_not_load(
    monkeypatch, first_report, mined_before
):
    twitch = _followers_twitch(())
    _load_balances(twitch, {"alpha": [FAILED], "beta": [70]})
    miner = _bare_miner(twitch)
    # A restart restores yesterday's baseline; a first run has none.
    _with_daily_report(miner, baselines={} if first_report else {"alpha": 4900})
    if first_report:
        miner.daily_report_date = None

    def initialize(streamers):
        for streamer in streamers:
            twitch.load_channel_points_context(streamer)
        return set()

    def stop(*_args):
        raise _Loaded()

    twitch.login = lambda: None
    twitch.initialize_streamers_context = initialize
    miner.running = False
    miner.session_id = "test-session"
    miner.claim_drops_startup = False
    miner.watch_streak_cache = None
    for name in ("start_history_journal", "list_history_streamers"):
        monkeypatch.setattr(
            TwitchChannelPointsMiner,
            f"_TwitchChannelPointsMiner__{name}",
            lambda self: None,
        )
    monkeypatch.setattr("time.sleep", lambda _seconds: None)
    monkeypatch.setattr(
        import_module(MODULE), "at_least_one_value_in_settings_is", stop
    )
    streamers = ["alpha", "beta"]
    if mined_before:
        streamers = [_mined_before(username, 30) for username in streamers]
    with (
        patch(f"{MODULE}._save_daily_report_state", return_value=True),
        pytest.raises(_Loaded),
    ):
        miner.run(streamers=streamers, drop_badge_catalog=False)

    miner.daily_report_date = date(2026, 7, 20)
    alpha, beta = miner.streamers
    # Still without a balance: no loss of 4900 points is reported either.
    assert "alpha" not in _daily_report(miner)

    alpha.channel_points = 5000
    alpha.update_history("WATCH", 10)
    alpha.channel_points = 5010
    beta.update_history("WATCH", 10)
    beta.channel_points = 80

    assert _session_gains(miner) == ["10", "10"]
    report = _daily_report(miner, day=22)
    gained = 10 if first_report else 110
    assert f"alpha: +{gained} channel points" in report
    assert "beta: +10 channel points" in report


def test_the_last_known_balance_is_kept_while_none_loads():
    miner = _miner(_followers_twitch(()), [Streamer("alpha")])
    _load_balances(miner.twitch, {})
    # As saved at the last exit: 100 points earned since the last report.
    _with_daily_report(miner, baselines={"alpha": 5000}, retired={"alpha": 5100})
    (alpha,) = miner.streamers

    miner._record_daily_report_streamers([alpha])
    # An exit before a balance loads keeps the saved one.
    miner._record_daily_report_retired_streamers([alpha])
    assert miner.daily_report_retired_streamers == {"alpha": 5100}

    assert "alpha: +100 channel points" in _daily_report(miner)

    alpha.channel_points = 5130
    assert "alpha: +30 channel points" in _daily_report(miner, day=22)


def test_a_late_baseline_is_saved_and_outlives_the_channel():
    miner = _miner(_followers_twitch(()), [Streamer("alpha")])
    _load_balances(miner.twitch, {})
    _with_daily_report(miner)
    (alpha,) = miner.streamers
    miner._record_daily_report_streamers([alpha])
    alpha.channel_points = 5000

    with patch(f"{MODULE}._save_daily_report_state", return_value=True) as save:
        miner._save_daily_report_state_if_changed()
    assert save.call_args.args[2] == {"alpha": 5000}

    alpha.channel_points = 5040
    miner._record_daily_report_retired_streamers([alpha])
    miner.streamers[:] = []
    assert "alpha: +40 channel points" in _daily_report(miner)


def test_a_first_balance_read_after_the_save_pass_still_counts_on_retirement():
    miner = _miner(_followers_twitch(()), [Streamer("alpha")])
    _load_balances(miner.twitch, {})
    _with_daily_report(miner)
    (alpha,) = miner.streamers
    alpha.channel_points = 5000
    alpha.channel_points = 5040

    miner._record_daily_report_retired_streamers([alpha])
    miner.streamers[:] = []

    assert "alpha: +40 channel points" in _daily_report(miner)


def _pubsub_streamer(monkeypatch):
    monkeypatch.setattr(f"{POOL_MODULE}.Settings.enable_analytics", False)
    streamer = Streamer("alpha", explicitly_configured=True)
    streamer.channel_id = "2"
    return streamer


def test_a_payout_that_brings_the_first_balance_counts_itself(monkeypatch):
    streamer = _pubsub_streamer(monkeypatch)
    websocket = _websocket([streamer])

    WebSocketsPool.on_message(websocket, _points_earned("WATCH", 10, balance=5010))
    assert (streamer.channel_points, streamer.starting_balance) == (5010, 5000)

    WebSocketsPool.on_message(
        websocket,
        _points_earned("WATCH", 10, "2026-12-14T19:05:00.123456Z", balance=5020),
    )
    assert (streamer.channel_points, streamer.starting_balance) == (5020, 5000)


@pytest.mark.parametrize("amount", [float("inf"), float("nan"), "10", None])
def test_a_malformed_payout_does_not_reach_the_baseline(monkeypatch, amount):
    streamer = _pubsub_streamer(monkeypatch)

    WebSocketsPool.on_message(
        _websocket([streamer]), _points_earned("WATCH", amount, balance=5010)
    )

    assert (streamer.channel_points, streamer.starting_balance) == (5010, 5010)


@pytest.mark.parametrize("balance", [float("inf"), float("nan"), "5010", None])
def test_a_malformed_balance_is_no_baseline(monkeypatch, balance):
    streamer = _pubsub_streamer(monkeypatch)
    websocket = _websocket([streamer])

    WebSocketsPool.on_message(
        websocket,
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
    assert (streamer.channel_points, streamer.starting_balance) == (0, None)

    WebSocketsPool.on_message(websocket, _points_earned("WATCH", 10, balance=5010))
    assert (streamer.channel_points, streamer.starting_balance) == (5010, 5000)


@pytest.mark.parametrize(
    "bring, start",
    [
        (lambda streamer: streamer.set_balance(5010, payout=10), 5000),
        (
            lambda streamer: streamer.set_balance(
                5010, read=streamer.start_balance_read()
            ),
            5010,
        ),
    ],
    ids=["payout", "read"],
)
def test_another_thread_sees_the_first_balance_and_its_baseline_together(bring, start):
    # Read at every line of the update, where another thread can come in: a
    # refresh that finds a balance with no baseline would set its own, without
    # the payout, and a report that finds a baseline with the 0 from before
    # would count the balance as lost.
    streamer = Streamer("alpha")
    seen = set()

    def look(_frame, _event, _arg):
        sys.settrace(None)
        seen.add((streamer.channel_points, streamer.starting_balance))
        sys.settrace(look)
        return look

    previous = sys.gettrace()
    sys.settrace(look)
    try:
        bring(streamer)
    finally:
        sys.settrace(previous)

    assert seen == {(0, None), (5010, start)}

    # A refresh from then on leaves the baseline alone.
    streamer.channel_points = 5010
    assert streamer.starting_balance == start


@pytest.mark.parametrize(
    "arrived",
    [
        lambda streamer: streamer.starting_balance is not None,
        lambda streamer: streamer.channel_points == 5010,
    ],
    ids=["baseline", "balance"],
)
def test_a_first_balance_does_not_undo_a_newer_one(arrived):
    # A second payout comes in on another thread as soon as the first one's
    # balance is there, or its baseline: both count.
    streamer = Streamer("alpha")
    paid = []
    second = threading.Thread(
        target=lambda: streamer.set_balance(5020, payout=10), daemon=True
    )

    def pay(_frame, _event, _arg):
        if not paid and arrived(streamer):
            paid.append(True)
            sys.settrace(None)
            second.start()
            # Done by then, unless it waits for the first one's store.
            second.join(0.05)
            sys.settrace(pay)
        return pay

    previous = sys.gettrace()
    sys.settrace(pay)
    try:
        streamer.set_balance(5010, payout=10)
    finally:
        sys.settrace(previous)

    assert paid
    second.join(5)
    assert not second.is_alive()
    assert (streamer.channel_points, streamer.starting_balance) == (5020, 5000)


def test_two_threads_bringing_the_first_balance_set_one_baseline():
    streamer = Streamer("alpha")
    raced = []

    class SetMeanwhile(dict):
        def setdefault(self, key, value):
            if not raced:
                # The refresh's thread gets there first.
                raced.append(True)
                streamer.set_balance(4990, read=streamer.start_balance_read())
            return super().setdefault(key, value)

    streamer._first_balance = SetMeanwhile()
    streamer.set_balance(5010, payout=10)

    assert raced
    assert (streamer.channel_points, streamer.starting_balance) == (5010, 4990)


def test_a_spend_that_brings_the_first_balance_is_the_baseline(monkeypatch):
    streamer = _pubsub_streamer(monkeypatch)

    WebSocketsPool.on_message(
        _websocket([streamer]),
        _pubsub(
            "community-points-user-v1",
            "2",
            {
                "type": "points-spent",
                "data": {
                    "timestamp": "2026-12-14T19:00:00.123456Z",
                    "balance": {"balance": 4000, "channel_id": "2"},
                },
            },
        ),
    )

    assert (streamer.channel_points, streamer.starting_balance) == (4000, 4000)
