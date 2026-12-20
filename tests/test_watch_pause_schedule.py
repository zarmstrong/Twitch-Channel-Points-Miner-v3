"""MINE_CONFIG["watch_pause_schedule"]: a daily window in which the minute
watcher sends no watch events (#566)."""

import logging
from datetime import datetime, time, timedelta, timezone

import pytest

from TwitchChannelPointsMiner.classes.Settings import Priority
from TwitchChannelPointsMiner.classes.Twitch import Twitch
from TwitchChannelPointsMiner.classes.WatchPauseSchedule import WatchPauseSchedule


def _utc(hour, minute=0):
    return datetime(2026, 12, 20, hour, minute, tzinfo=timezone.utc)


def _schedule(start, end, time_zone="UTC"):
    schedule = WatchPauseSchedule.from_config(
        {"start": start, "end": end, "time_zone": time_zone}
    )
    assert schedule is not None
    return schedule


@pytest.mark.parametrize(
    "now, paused",
    [
        (_utc(0, 59), False),
        (_utc(1, 0), True),
        (_utc(6, 59), True),
        (_utc(7, 0), False),
        (_utc(12, 0), False),
    ],
)
def test_a_window_within_one_day(now, paused):
    assert _schedule("01:00", "07:00").paused(now) is paused


@pytest.mark.parametrize(
    "now, paused",
    [
        (_utc(22, 59), False),
        (_utc(23, 0), True),
        (_utc(0, 0), True),
        (_utc(5, 59), True),
        (_utc(6, 0), False),
        (_utc(12, 0), False),
    ],
)
def test_a_window_that_crosses_midnight(now, paused):
    assert _schedule("23:00", "6:00").paused(now) is paused


def test_the_window_follows_its_time_zone():
    # 01:00-07:00 in Berlin (UTC+1 in December) is 00:00-06:00 UTC.
    schedule = _schedule("01:00", "07:00", "Europe/Berlin")

    assert schedule.paused(_utc(0, 30)) is True
    assert schedule.paused(_utc(6, 30)) is False
    assert schedule.describe() == "01:00-07:00 (Europe/Berlin)"


def test_without_a_time_zone_it_follows_local_time():
    schedule = WatchPauseSchedule.from_config({"start": "01:00", "end": "07:00"})

    assert schedule is not None
    assert schedule.zone is None
    local_one_thirty = (
        datetime.now().astimezone().replace(hour=1, minute=30, second=0, microsecond=0)
    )
    assert schedule.paused(local_one_thirty) is True
    assert schedule.paused(local_one_thirty + timedelta(hours=6)) is False
    assert schedule.describe() == "01:00-07:00 (local time)"


def test_none_is_no_pause(caplog):
    with caplog.at_level(logging.ERROR):
        assert WatchPauseSchedule.from_config(None) is None
    assert caplog.text == ""


@pytest.mark.parametrize(
    "value, message",
    [
        ("01:00-07:00", "must be None or a dict"),
        ({"start": "01:00"}, "needs 'start' and 'end'"),
        ({"start": "24:00", "end": "07:00"}, "needs 'start' and 'end'"),
        ({"start": "1:60", "end": "07:00"}, "needs 'start' and 'end'"),
        ({"start": "0100", "end": "07:00"}, "needs 'start' and 'end'"),
        ({"start": 1, "end": "07:00"}, "needs 'start' and 'end'"),
        ({"start": "07:00", "end": "7:00"}, "the same time"),
        (
            {"start": "01:00", "end": "07:00", "time_zone": "Mars/Base"},
            "not a known IANA time zone",
        ),
        ({"start": "01:00", "end": "07:00", "time_zone": ""}, "not a known"),
    ],
)
def test_a_value_that_cant_be_read_is_logged_and_gives_no_pause(value, message, caplog):
    with caplog.at_level(logging.ERROR):
        assert WatchPauseSchedule.from_config(value) is None
    assert message in caplog.text
    assert "watching without a pause" in caplog.text


def test_start_and_end_are_read_as_given():
    schedule = _schedule(" 9:05 ", "17:30")

    assert (schedule.start, schedule.end) == (time(9, 5), time(17, 30))


class _Clock:
    """A pause schedule driven by the test: paused on the passes listed."""

    def __init__(self, paused_passes):
        self.paused_passes = list(paused_passes)

    def paused(self, now=None):
        return self.paused_passes.pop(0)

    def describe(self):
        return "01:00-07:00 (UTC)"


def test_the_minute_watcher_sends_nothing_while_paused(monkeypatch, caplog):
    twitch = object.__new__(Twitch)
    twitch.running = True
    cycles = []
    sleeps = []
    schedule = _Clock([False, True, True, False])

    def cycle(self, *args, **kwargs):
        cycles.append(len(sleeps))

    def sleep(self, delay, chunk_size=None):
        sleeps.append(delay)
        if not schedule.paused_passes:
            self.running = False

    monkeypatch.setattr(Twitch, "_send_minute_watched_cycle", cycle)
    monkeypatch.setattr(Twitch, "_Twitch__chuncked_sleep", sleep)

    with caplog.at_level(logging.INFO):
        twitch.send_minute_watched_events([], [Priority.ORDER], pause_schedule=schedule)

    # The first and last passes watch; the two paused ones send nothing but
    # still wait out the cycle, so the loop doesn't spin.
    assert cycles == [0, 3]
    assert len(sleeps) == 4
    messages = [record.getMessage() for record in caplog.records]
    assert [message for message in messages if "Watch pause schedule" in message] == [
        "Watch pause schedule 01:00-07:00 (UTC): no watch events until it ends; "
        "bonus claims, predictions and Drop claims keep running",
        "Watch pause schedule 01:00-07:00 (UTC) ended: watching again",
    ]


def test_without_a_schedule_every_pass_watches(monkeypatch):
    twitch = object.__new__(Twitch)
    twitch.running = True
    cycles = []

    def sleep(self, delay, chunk_size=None):
        if len(cycles) == 2:
            self.running = False

    monkeypatch.setattr(
        Twitch, "_send_minute_watched_cycle", lambda self, *a, **k: cycles.append(1)
    )
    monkeypatch.setattr(Twitch, "_Twitch__chuncked_sleep", sleep)

    twitch.send_minute_watched_events([], [Priority.ORDER])

    assert cycles == [1, 1]


def test_the_option_defaults_to_no_pause():
    import inspect

    from TwitchChannelPointsMiner.TwitchChannelPointsMiner import (
        TwitchChannelPointsMiner,
    )

    for function in (TwitchChannelPointsMiner.mine, TwitchChannelPointsMiner.run):
        assert (
            inspect.signature(function).parameters["watch_pause_schedule"].default
            is None
        )
    assert (
        inspect.signature(Twitch.send_minute_watched_events)
        .parameters["pause_schedule"]
        .default
        is None
    )


def test_mine_passes_the_pause_schedule_to_run(monkeypatch):
    from types import SimpleNamespace

    from TwitchChannelPointsMiner.TwitchChannelPointsMiner import (
        TwitchChannelPointsMiner,
    )

    received = {}
    miner = TwitchChannelPointsMiner.__new__(TwitchChannelPointsMiner)
    miner.running = False
    miner.twitch = SimpleNamespace(restart_requested=None)
    monkeypatch.setattr(
        TwitchChannelPointsMiner, "run", lambda self, **kwargs: received.update(kwargs)
    )
    value = {"start": "01:00", "end": "07:00"}

    miner.mine(watch_pause_schedule=value)

    assert received["watch_pause_schedule"] is value


def test_run_reads_the_schedule_and_hands_it_to_the_minute_watcher():
    import inspect

    from TwitchChannelPointsMiner.TwitchChannelPointsMiner import (
        TwitchChannelPointsMiner,
    )

    source = inspect.getsource(TwitchChannelPointsMiner.run)

    assert (
        "pause_schedule = WatchPauseSchedule.from_config(watch_pause_schedule)"
        in source
    )
    assert '"pause_schedule": pause_schedule,' in source
