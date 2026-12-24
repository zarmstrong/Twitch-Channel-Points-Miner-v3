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
from test_source_switch_reload import _followers_twitch, _miner
from test_websockets_pool_on_message import (
    POOL_MODULE,
    _points_earned,
    _pubsub,
    _websocket,
)
from test_wildcard_categories import _bare_miner

from TwitchChannelPointsMiner.classes.Chat import ChatPresence
from TwitchChannelPointsMiner.classes.entities.Streamer import Streamer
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


@pytest.mark.parametrize(
    "add", [_add_configured, _add_followed, _add_category], ids=lambda add: add.__name__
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


class _Loaded(Exception):
    """Raised once startup has recorded its baselines."""


@pytest.mark.parametrize("first_report", [True, False])
def test_startup_takes_no_baseline_from_a_balance_that_did_not_load(
    monkeypatch, first_report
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
    with (
        patch(f"{MODULE}._save_daily_report_state", return_value=True),
        pytest.raises(_Loaded),
    ):
        miner.run(streamers=["alpha", "beta"], drop_badge_catalog=False)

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
