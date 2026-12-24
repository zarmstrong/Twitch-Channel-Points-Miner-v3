"""A channel whose balance didn't load when it was added (#632).

Its points read 0 until a balance arrives. That 0 isn't what the channel
had, so neither the session report nor the daily report may count from it:
the first balance known since is the baseline. The production loader runs
here, with only Twitch's answers replaced.
"""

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

    def get_channel_points_context(username):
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
    # The balance it had is from before it was removed: a report since then
    # already counted what it earned.
    twitch = _followers_twitch(("alpha",))
    _load_balances(twitch, {"alpha": [5300 if loads else FAILED]})
    alpha = Streamer("alpha")
    alpha.channel_points = 5000
    miner = _miner(twitch)
    _with_daily_report(miner)

    # The main loop's save lands as the channel is tracked, before its
    # daily-report baseline is recorded.
    record = miner._record_daily_report_streamers

    def save_first(streamers):
        with patch(f"{MODULE}._save_daily_report_state", return_value=True):
            miner._save_daily_report_state_if_changed()
        record(streamers)

    with patch.object(
        TwitchChannelPointsMiner,
        "_record_daily_report_streamers",
        side_effect=save_first,
    ):
        miner.add_streamers([alpha])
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


@pytest.mark.parametrize("late_read", ["refresh", "bonus poll"])
def test_a_read_from_an_earlier_tracking_sets_no_balance(monkeypatch, late_read):
    # A slow request sent while the channel was tracked before answers once
    # it is being added back.
    twitch = _followers_twitch(("alpha",))
    _load_balances(twitch, {})
    alpha = Streamer("alpha")
    alpha.settings = StreamerSettings(chat=ChatPresence.NEVER)
    alpha.channel_points = 5000
    miner = _miner(twitch, [alpha])
    _with_daily_report(miner)
    client = Twitch.__new__(Twitch)
    client.running = True
    asked, answer = threading.Event(), threading.Event()
    claims = []

    def late_answer(_username, **_retries):
        asked.set()
        assert answer.wait(5)
        reply = _answer(5000)
        points = reply.community.channel.edge.community_points
        points.available_claim = SimpleNamespace(id="old-claim")
        return reply

    client.gql = SimpleNamespace(get_channel_points_context=late_answer)
    monkeypatch.setattr(
        Twitch,
        "claim_bonus",
        lambda _self, _streamer, claim_id, **_retries: claims.append(claim_id),
    )
    read = threading.Thread(
        target=(
            client.load_channel_points_context
            if late_read == "refresh"
            else client._Twitch__claim_bonus_without_push
        ),
        args=(alpha,) if late_read == "refresh" else (alpha, [alpha]),
        daemon=True,
    )
    read.start()
    assert asked.wait(5)

    def load_as_the_old_answer_lands(streamer, claim=True):
        answer.set()
        read.join(5)
        assert not read.is_alive()
        streamer.set_balance(5300)

    twitch.load_channel_points_context = load_as_the_old_answer_lands
    miner.streamers[:] = []
    miner.original_streamers[:] = []
    miner.add_streamers([alpha])
    alpha.update_history("WATCH", 10)
    alpha.channel_points = 5310

    assert _session_gains(miner) == ["10"]
    assert "alpha: +10 channel points" in _daily_report(miner)
    # Loading it again claims whatever waits there.
    assert claims == []


@pytest.mark.parametrize("loads_first", [True, False])
def test_a_contribution_from_an_earlier_tracking_is_not_taken_off(loads_first):
    alpha = Streamer("alpha")
    alpha.channel_points = 5000
    client = Twitch.__new__(Twitch)

    def contribute(*_args):
        # The channel is removed and added back while the request is out.
        alpha.forget_balance()
        if loads_first:
            alpha.channel_points = 4900
        return SimpleNamespace(error=None)

    client.gql = SimpleNamespace(contribute_to_community_goal=contribute)
    client._contribute_to_community_goal(alpha, "goal", "Goal", 100)

    if not loads_first:
        assert alpha.starting_balance is None
        alpha.channel_points = 4900
    assert (alpha.channel_points, alpha.starting_balance) == (4900, 4900)


def test_no_goal_contribution_from_the_balance_of_an_earlier_tracking():
    twitch = _followers_twitch(("alpha",))
    _load_balances(twitch, {"alpha": [FAILED]})
    alpha = Streamer("alpha")
    alpha.channel_points = 5000
    miner = _miner(twitch)
    _with_daily_report(miner)
    miner.add_streamers([alpha])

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
        streamers = [Streamer(username) for username in streamers]
        for streamer in streamers:
            streamer.channel_points = 30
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


def test_a_report_during_a_re_add_does_not_take_its_reset_for_a_balance(monkeypatch):
    alpha = Streamer("alpha")
    alpha.channel_points = 5100
    miner = _miner(_followers_twitch(()), [alpha])
    _load_balances(miner.twitch, {})
    # Retired, its final balance saved; the report still has it in its copy
    # of the list when a reload adds the object again.
    _with_daily_report(miner, baselines={"alpha": 5000}, retired={"alpha": 5100})
    name = "_TwitchChannelPointsMiner__settle_daily_report_baseline"
    settle = getattr(TwitchChannelPointsMiner, name)

    def added_again_meanwhile(self, streamer):
        streamer.forget_balance()
        settle(self, streamer)

    monkeypatch.setattr(TwitchChannelPointsMiner, name, added_again_meanwhile)
    assert "alpha: +100 channel points" in _daily_report(miner)
    assert miner.daily_report_streamers == {"alpha": 5100}


def test_an_exit_that_interrupts_a_balance_update_still_records_balances():
    # end() runs as a signal handler, possibly on a thread inside
    # set_balance: waiting for its lock there would hang the exit.
    miner = _miner(_followers_twitch(()), [Streamer("alpha")])
    _load_balances(miner.twitch, {})
    _with_daily_report(miner, baselines={"alpha": 5000})
    (alpha,) = miner.streamers
    alpha.channel_points = 5100

    def interrupted():
        with alpha._balance_lock:
            miner._record_daily_report_retired_streamers([alpha])

    thread = threading.Thread(target=interrupted, daemon=True)
    thread.start()
    thread.join(5)

    assert not thread.is_alive()
    assert miner.daily_report_retired_streamers == {"alpha": 5100}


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


def test_a_payout_from_an_earlier_tracking_sets_no_balance(monkeypatch):
    streamer = _pubsub_streamer(monkeypatch)
    streamer.channel_points = 4000

    def added_again_meanwhile(_streamer):
        # Another reload, after this message found its channel.
        streamer.forget_balance()
        return False

    charted = []
    monkeypatch.setattr(f"{POOL_MODULE}.Settings.enable_analytics", True)
    monkeypatch.setattr(Streamer, "persistent_annotations", lambda *_args: None)
    monkeypatch.setattr(
        f"{POOL_MODULE}._save_points_series",
        lambda charting, _reason: charted.append(charting.channel_points),
    )
    monkeypatch.setattr(f"{POOL_MODULE}.is_drop_discovered", added_again_meanwhile)
    websocket = _websocket([streamer])
    WebSocketsPool.on_message(websocket, _points_earned("WATCH", 10, balance=5010))

    assert (streamer.channel_points, streamer.starting_balance) == (0, None)
    # The 0 isn't a balance to chart, and the payout was still earned.
    assert charted == []
    assert streamer.history["WATCH"] == {"counter": 1, "amount": 10}

    monkeypatch.setattr(f"{POOL_MODULE}.is_drop_discovered", lambda _streamer: False)
    WebSocketsPool.on_message(
        websocket,
        _points_earned("WATCH", 10, "2026-12-14T19:05:00.123456Z", balance=5020),
    )
    assert charted == [5020]


@pytest.mark.parametrize("amount", [float("inf"), float("nan"), "10", None])
def test_a_malformed_payout_does_not_reach_the_baseline(monkeypatch, amount):
    streamer = _pubsub_streamer(monkeypatch)

    WebSocketsPool.on_message(
        _websocket([streamer]), _points_earned("WATCH", amount, balance=5010)
    )

    assert (streamer.channel_points, streamer.starting_balance) == (5010, 5010)


@pytest.mark.parametrize("payout_first", [True, False])
def test_two_threads_bringing_the_first_balance_set_one_baseline(payout_first):
    # A payout (5000 before it) and a load that read 4990 earlier: the first
    # one in sets the baseline, whole, and the other leaves it alone.
    streamer = Streamer("alpha")
    inside, release = threading.Event(), threading.Event()

    class HeldLock:
        def __init__(self):
            self.lock = threading.Lock()

        def __enter__(self):
            self.lock.acquire()
            if not inside.is_set():
                inside.set()
                assert release.wait(5)

        def __exit__(self, *_exc):
            self.lock.release()

    streamer._balance_lock = HeldLock()

    def pay():
        streamer.set_balance(5010, payout=10)

    def load():
        streamer.channel_points = 4990

    calls = [pay, load] if payout_first else [load, pay]
    first = threading.Thread(target=calls[0], daemon=True)
    first.start()
    assert inside.wait(5)
    # Nothing is published before the baseline is final.
    assert (streamer.channel_points, streamer.starting_balance) == (0, None)
    second = threading.Thread(target=calls[1], daemon=True)
    second.start()
    release.set()
    first.join(5)
    second.join(5)

    assert streamer.starting_balance == (5000 if payout_first else 4990)
    assert streamer.channel_points == (4990 if payout_first else 5010)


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
