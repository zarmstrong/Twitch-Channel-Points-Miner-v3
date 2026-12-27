"""MINE_CONFIG["watch_streak_retry_rounds"] (#566): an unconfirmed watch streak
gets its watch_streak_max_minutes budget again after a rest, some rounds long,
and a broadcast still live a day later gets a new series of rounds."""

import inspect
import time
from types import SimpleNamespace

import pytest

from TwitchChannelPointsMiner.classes.Chat import ChatPresence
from TwitchChannelPointsMiner.classes.Settings import Events, Priority
from TwitchChannelPointsMiner.classes.Twitch import Twitch
from TwitchChannelPointsMiner.classes.entities import Stream as stream_module
from TwitchChannelPointsMiner.classes.entities.Streamer import Streamer
from TwitchChannelPointsMiner.TwitchChannelPointsMiner import TwitchChannelPointsMiner
from TwitchChannelPointsMiner.WatchStreakCache import WatchStreakCache

CAP = 20
REST = 30 * 60
DAY = 24 * 3600


@pytest.fixture
def clock(monkeypatch):
    state = {"now": 1_000.0}
    monkeypatch.setattr(
        stream_module,
        "time",
        SimpleNamespace(monotonic=lambda: state["now"], time=time.time),
    )
    return state


class Channel:
    """A real online streamer and the minute watcher's streak check on it."""

    def __init__(self, tmp_path, clock, rounds, **settings):
        self.clock = clock
        self.rounds = rounds
        self.streamer = Streamer(
            "channel",
            settings=SimpleNamespace(
                chat=ChatPresence.NEVER, watch_streak=True, **settings
            ),
        )
        self.streamer.channel_id = "channel-1"
        self.streamer.watch_streak_cache = WatchStreakCache.load(
            tmp_path / "watch-streak.json", "viewer"
        )
        self.stream = self.streamer.stream
        self.stream.broadcast_id = "broadcast-1"
        self.streamer.set_online()
        # The milestone checks sent. Twitch knows no stream, so none of them
        # confirms the streak.
        self.checks = []
        self.twitch = Twitch.__new__(Twitch)
        self.twitch.running = True
        self.twitch.gql = SimpleNamespace(
            get_stream_live_status=lambda channel_id: (
                self.checks.append(channel_id) or SimpleNamespace(stream=None)
            )
        )

    def reconcile(self):
        # The option is left out for one round, as the minute watcher does.
        kwargs = {}
        if self.rounds != 1 and "retry_rounds" in (
            inspect.signature(Twitch._reconcile_due_watch_streaks).parameters
        ):
            kwargs["retry_rounds"] = self.rounds
        self.twitch._reconcile_due_watch_streaks(
            [self.streamer], max_minutes=CAP, **kwargs
        )

    def watch(self, minutes):
        """Hold a watch slot for `minutes`, then lose it."""
        self.stream.hold_watch_slot()
        self.clock["now"] += minutes * 60
        self.stream.pause_minute_watched()

    def use_up_round(self):
        self.watch(CAP)
        self.reconcile()

    def rest(self):
        self.clock["now"] += REST
        self.reconcile()

    def give_up_all_rounds(self):
        for _ in range(self.rounds - 1):
            self.use_up_round()
            self.rest()
        self.use_up_round()

    def state(self):
        return {
            name: getattr(self.stream, f"watch_streak_{name}", "not there")
            for name in ("missing", "round", "round_baseline", "resting_until")
        }


@pytest.fixture
def make_channel(tmp_path, clock, caplog):
    caplog.set_level("INFO")

    def make(rounds, **settings):
        channel = Channel(tmp_path, clock, rounds, **settings)
        caplog.clear()
        return channel

    return make


def _failures(caplog):
    return [
        record.getMessage()
        for record in caplog.records
        if getattr(record, "event", None) is Events.WATCH_STREAK_FAILED
    ]


def _infos(caplog, text):
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelname == "INFO" and text in record.getMessage()
    ]


def _award(channel):
    channel.streamer.update_history("WATCH_STREAK", 450)


def _confirm(channel):
    assert Twitch._clear_pending_watch_streak(channel.stream, "broadcast-1") is True


def test_one_round_gives_up_with_the_same_warning_as_before(make_channel, caplog):
    # Passes on the code before rounds too: this is what must not change.
    channel = make_channel(rounds=1)

    channel.use_up_round()
    channel.reconcile()

    assert _failures(caplog) == [
        "[watch-streak] failed to earn watch streak for streamer=channel; "
        "broadcast=broadcast-1; the streak was not confirmed within "
        "watch_streak_max_minutes=20; no longer prioritizing it for this "
        "broadcast; watched=0.00m in a watch slot, counted toward the cap=20.00m"
    ]
    assert _infos(caplog, "round") == []
    assert channel.stream.watch_streak_missing is False
    channel.clock["now"] += DAY + REST
    channel.reconcile()
    assert channel.stream.watch_streak_missing is False
    assert len(_failures(caplog)) == 1


def test_one_round_never_asks_the_stream_for_a_next_round(make_channel, monkeypatch):
    channel = make_channel(rounds=1)
    for name in ("start_due_watch_streak_round", "finish_watch_streak_round"):
        assert hasattr(stream_module.Stream, name)
        monkeypatch.setattr(
            stream_module.Stream,
            name,
            lambda self, *args, **kwargs: pytest.fail("rounds are off"),
        )

    channel.use_up_round()
    channel.rest()

    assert channel.stream.watch_streak_missing is False


def test_a_round_before_the_last_rests_instead_of_failing(make_channel, caplog):
    channel = make_channel(rounds=3)

    channel.use_up_round()

    assert _failures(caplog) == []
    assert _infos(caplog, "round 1/3") == [
        "[watch-streak] streak not confirmed in round 1/3 for streamer=channel; "
        "broadcast=broadcast-1; watched=0.00m in a watch slot, counted toward "
        "the cap=20.00m; watch_streak_max_minutes=20; resting 30 minutes before "
        "the next round"
    ]
    # Not pending: the slot and the points_limit bypass are released.
    assert Twitch._has_pending_watch_streak(channel.streamer) is False
    assert channel.stream.watch_streak_missed_reported is False
    assert not [r for r in caplog.records if hasattr(r, "event")]

    caplog.clear()
    channel.reconcile()

    assert caplog.records == []


def test_the_next_round_starts_after_the_rest_with_a_full_budget(make_channel, caplog):
    channel = make_channel(rounds=3)
    channel.use_up_round()
    caplog.clear()

    channel.clock["now"] += REST - 1
    channel.reconcile()

    assert channel.stream.watch_streak_missing is False
    assert caplog.records == []

    assert channel.checks == []

    channel.clock["now"] += 1
    channel.reconcile()

    assert channel.stream.watch_streak_missing is True
    # No accepted minutes, so only the check the round queued is due.
    assert channel.checks == ["channel-1"]
    assert channel.stream.watch_streak_round == 2
    assert channel.stream.watch_streak_round_baseline == pytest.approx(CAP)
    assert _infos(caplog, "round") == [
        "[watch-streak] rest over for streamer=channel; broadcast=broadcast-1; "
        "starting round 2/3"
    ]

    caplog.clear()
    channel.watch(CAP - 1)
    channel.reconcile()

    assert channel.stream.watch_streak_missing is True
    assert caplog.records == []

    channel.watch(1)
    channel.reconcile()

    assert channel.stream.watch_streak_missing is False
    assert _failures(caplog) == []
    (line,) = _infos(caplog, "round 2/3")
    assert "counted toward the cap=20.00m" in line

    channel.rest()

    assert channel.stream.watch_streak_missing is True
    assert channel.stream.watch_streak_round == 3


def test_accepted_minutes_are_kept_across_rounds(make_channel):
    # minute_watched also times the milestone checks and the streak_only
    # window, so a new round must not start it over.
    channel = make_channel(rounds=2)
    channel.stream.minute_watched = 20
    channel.reconcile()

    channel.rest()

    assert channel.stream.watch_streak_missing is True
    assert channel.stream.minute_watched == 20
    assert channel.stream.stop_waiting_for_watch_streak(CAP) is False
    channel.stream.minute_watched = 40
    assert channel.stream.stop_waiting_for_watch_streak(CAP) is True


def test_the_last_round_gives_up_with_one_warning(make_channel, caplog):
    channel = make_channel(rounds=2)

    channel.give_up_all_rounds()

    assert _failures(caplog) == [
        "[watch-streak] failed to earn watch streak for streamer=channel; "
        "broadcast=broadcast-1; the streak was not confirmed within "
        "watch_streak_max_minutes=20 in round 2/2; no longer prioritizing it "
        "for this broadcast; watched=0.00m in a watch slot, counted toward the "
        "cap=20.00m"
    ]
    caplog.clear()
    channel.watch(CAP)
    channel.rest()
    channel.rest()

    assert channel.stream.watch_streak_missing is False
    assert caplog.records == []


@pytest.mark.parametrize("earn", [_award, _confirm])
def test_a_streak_earned_during_the_rest_is_not_farmed_again(
    make_channel, caplog, earn
):
    channel = make_channel(rounds=3)
    channel.use_up_round()
    assert _failures(caplog) == []

    earn(channel)
    caplog.clear()
    channel.rest()

    assert channel.stream.watch_streak_missing is False
    assert caplog.records == []


@pytest.mark.parametrize("earn", [_award, _confirm])
def test_a_streak_earned_after_the_last_round_gets_no_new_series(
    make_channel, caplog, earn
):
    channel = make_channel(rounds=2)
    channel.give_up_all_rounds()
    assert "in round 2/2" in _failures(caplog)[0]

    earn(channel)
    caplog.clear()
    channel.clock["now"] += 2 * DAY
    channel.reconcile()

    assert channel.stream.watch_streak_missing is False
    assert caplog.records == []


def test_a_new_broadcast_during_the_rest_starts_over(make_channel, caplog):
    channel = make_channel(rounds=3)
    channel.use_up_round()
    channel.rest()
    channel.use_up_round()
    assert _failures(caplog) == []

    # Refreshed, but its transition hasn't reset the state yet.
    channel.stream.broadcast_id = "broadcast-2"
    caplog.clear()
    channel.rest()
    assert channel.stream.watch_streak_missing is False
    assert caplog.records == []

    channel.streamer.set_offline()
    channel.streamer.set_online()

    assert channel.state() == {
        "missing": True,
        "round": 1,
        "round_baseline": 0,
        "resting_until": None,
    }
    caplog.clear()
    channel.use_up_round()
    assert len(_infos(caplog, "round 1/3")) == 1


def test_a_brief_offline_during_the_rest_keeps_the_round(make_channel, caplog):
    channel = make_channel(rounds=3)
    channel.use_up_round()
    channel.rest()
    channel.use_up_round()
    before = channel.state()
    assert before["round"] == 2
    assert before["resting_until"] == channel.clock["now"] + REST

    channel.streamer.set_offline()
    channel.clock["now"] += 60
    channel.streamer.set_online()

    assert channel.state() == before
    channel.clock["now"] += REST - 61
    channel.reconcile()
    assert channel.stream.watch_streak_missing is False
    channel.clock["now"] += 1
    channel.reconcile()
    assert channel.stream.watch_streak_missing is True
    assert len(_infos(caplog, "starting round 3/3")) == 1


def test_a_rest_does_not_end_while_the_channel_is_offline(make_channel, caplog):
    channel = make_channel(rounds=2)
    channel.use_up_round()
    assert _failures(caplog) == []
    channel.streamer.set_offline()

    channel.rest()

    assert channel.stream.watch_streak_missing is False
    assert _infos(caplog, "rest over") == []
    channel.streamer.set_online()
    channel.reconcile()
    assert channel.stream.watch_streak_missing is True
    assert len(_infos(caplog, "rest over")) == 1


def test_a_broadcast_still_live_after_a_day_gets_a_new_series(make_channel, caplog):
    channel = make_channel(rounds=2)
    started = channel.clock["now"]
    channel.give_up_all_rounds()
    caplog.clear()

    channel.clock["now"] = started + DAY - 1
    channel.reconcile()
    assert channel.stream.watch_streak_missing is False
    assert caplog.records == []

    channel.clock["now"] = started + DAY
    channel.streamer.set_offline()
    channel.reconcile()
    assert channel.stream.watch_streak_missing is False

    channel.streamer.set_online()
    caplog.clear()
    channel.checks.clear()
    channel.reconcile()

    assert channel.state() == {
        "missing": True,
        "round": 1,
        "round_baseline": pytest.approx(2 * CAP),
        "resting_until": None,
    }
    assert channel.stream.watch_streak_missed_reported is False
    assert channel.checks == ["channel-1"]
    assert _infos(caplog, "round") == [
        "[watch-streak] 24 hours since the first round, trying again for "
        "streamer=channel; broadcast=broadcast-1; starting round 1/2"
    ]

    channel.give_up_all_rounds()

    assert len(_failures(caplog)) == 1
    # The day counts from this series' own first round.
    caplog.clear()
    channel.clock["now"] = started + 2 * DAY - 1
    channel.reconcile()
    assert channel.stream.watch_streak_missing is False
    channel.clock["now"] += 1
    channel.reconcile()
    assert channel.stream.watch_streak_missing is True


def test_a_channel_without_watch_streak_starts_no_round(make_channel, caplog):
    channel = make_channel(rounds=2)
    channel.use_up_round()
    assert _failures(caplog) == []
    channel.streamer.settings.watch_streak = False

    channel.rest()

    assert channel.stream.watch_streak_missing is False
    assert _infos(caplog, "rest over") == []


def test_a_closed_streak_only_window_gets_no_rounds(make_channel, caplog):
    # The cap comes first, so that ends in a rest; the window counts on.
    channel = make_channel(rounds=3, streak_only=30)
    channel.stream.minute_watched = 20
    channel.reconcile()
    assert _failures(caplog) == []
    assert len(_infos(caplog, "round 1/3")) == 1
    channel.rest()
    assert channel.twitch._streak_worth_watching(channel.streamer) is True

    channel.stream.minute_watched = 30
    assert channel.twitch._streak_worth_watching(channel.streamer) is False
    channel.stream.watch_streak_final_checks = 3
    channel.reconcile()

    (failure,) = _failures(caplog)
    assert "its streak_only window closed" in failure
    assert "round" not in failure
    caplog.clear()
    channel.clock["now"] += 2 * DAY
    channel.reconcile()
    assert caplog.records == []


def test_a_stream_without_rounds_gives_up_at_the_cap(caplog):
    # A stand-in with only what the reconcile called before rounds.
    stream = SimpleNamespace(
        watch_streak_missing=True,
        watch_streak_check_snapshot=lambda: ("broadcast-1", 20, 0),
        watch_streak_minutes=lambda: 20,
        take_missed_watch_streak=lambda broadcast_id, max_minutes: (
            broadcast_id,
            20,
            20,
            0,
        ),
    )
    streamer = SimpleNamespace(
        username="channel",
        is_online=True,
        stream=stream,
        settings=SimpleNamespace(watch_streak=True),
    )
    twitch = Twitch.__new__(Twitch)
    twitch.running = True
    assert "retry_rounds" in (
        inspect.signature(Twitch._reconcile_due_watch_streaks).parameters
    )

    twitch._reconcile_due_watch_streaks([streamer], max_minutes=CAP, retry_rounds=3)

    (failure,) = _failures(caplog)
    assert "round" not in failure


def test_mine_passes_the_rounds_to_run(monkeypatch):
    received = {}
    miner = TwitchChannelPointsMiner.__new__(TwitchChannelPointsMiner)
    miner.running = False
    miner.twitch = SimpleNamespace(restart_requested=None)
    monkeypatch.setattr(
        TwitchChannelPointsMiner, "run", lambda self, **kwargs: received.update(kwargs)
    )

    miner.mine()
    assert received.get("watch_streak_retry_rounds") == 1
    miner.mine(watch_streak_retry_rounds=4)
    assert received["watch_streak_retry_rounds"] == 4


def test_run_normalizes_the_rounds_and_hands_them_to_the_minute_watcher():
    source = "".join(inspect.getsource(TwitchChannelPointsMiner.run).split())

    normalized = source.find(
        "watch_streak_retry_rounds=_normalize_watch_streak_retry_rounds("
        "watch_streak_retry_rounds)"
    )
    handed_over = source.find('"watch_streak_retry_rounds":watch_streak_retry_rounds,')
    assert 0 < normalized < handed_over


@pytest.mark.parametrize("rounds, expected", [(1, {}), (3, {"retry_rounds": 3})])
def test_the_minute_watcher_carries_the_rounds_to_the_reconcile(
    monkeypatch, rounds, expected
):
    seen = []

    def reconcile(self, streamers, now, max_minutes, **kwargs):
        seen.append(kwargs)
        self.running = False
        raise RuntimeError("stop here")

    monkeypatch.setattr(Twitch, "_reconcile_due_watch_streaks", reconcile)
    monkeypatch.setattr(Twitch, "_Twitch__chuncked_sleep", lambda *a, **k: None)
    twitch = Twitch.__new__(Twitch)
    twitch.running = True
    assert "watch_streak_retry_rounds" in (
        inspect.signature(Twitch.send_minute_watched_events).parameters
    )

    twitch.send_minute_watched_events(
        [], [Priority.ORDER], watch_streak_retry_rounds=rounds
    )

    assert seen == [expected]
