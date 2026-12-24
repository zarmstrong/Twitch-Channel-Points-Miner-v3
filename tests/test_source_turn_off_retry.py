"""Turning a source off is finished by the retry of the same file (#629).

refresh_followers and refresh_badge_drops switch the miner's own flag before
they retire the channels the source loaded, and both retire only when that
flag changes. When a retirement step raises, the config watcher calls them
again on its next poll of the same saved file, and they see the switch
already off. The channels must be gone by then all the same.
"""

import contextlib
import importlib

import pytest

from tests.test_badge_reload_revert import _counting
from tests.test_runner import _blacklist_config
from tests.test_source_switch_reload import (
    _badge,
    _badge_miner,
    _drive_follower_saves,
    _followed,
    _followers_twitch,
    _miner,
    _TopicPool,
)
from tests.test_wildcard_categories import FakeIrcChat
from TwitchChannelPointsMiner import runner
from TwitchChannelPointsMiner.classes.CopyOnWriteList import CopyOnWriteList
from TwitchChannelPointsMiner.classes.entities.PubsubTopic import PubsubTopic
from TwitchChannelPointsMiner.classes.Settings import Settings
from TwitchChannelPointsMiner.history import journal
from TwitchChannelPointsMiner.TwitchChannelPointsMiner import TwitchChannelPointsMiner

# The package exports the class under the module's name.
miner_module = importlib.import_module(
    "TwitchChannelPointsMiner.TwitchChannelPointsMiner"
)

# By source: its switch in MINE_CONFIG, and the miner's flag and method.
_SOURCES = {
    "followers": ("followers", "followers_enabled", "refresh_followers"),
    "badges": (
        "auto_mine_badge_drops",
        "auto_mine_badge_drops",
        "refresh_badge_drops",
    ),
}
# The message each failing step raises. Badge campaigns have no History step:
# a channel only they loaded isn't recorded there.
_ERRORS = {
    "History": "History failed",
    "topics": "offline injected websocket close failure",
    "chat": "chat failed",
    "report": "report failed",
    "hand-over-start": "hand-over-start failed",
    "hand-over": "hand-over failed",
    "streak": "streak failed",
}


def _record_steps(monkeypatch, step, target, kept):
    """Record each retirement step as (step, username) once it has run. The
    one named `step` then raises, the first time, for `target` (the hand-over
    and the streak for `kept`; the daily report covers all the channels
    leaving). "hand-over-start" and "streak" raise before the real step."""
    ran = []
    failing = {step}

    def done(name, streamer, raises):
        ran.append((name, streamer.username))
        if raises and name in failing:
            failing.discard(name)
            raise RuntimeError(_ERRORS[name])

    retire_history = journal.JOURNAL.retire
    eligibility_change = journal.JOURNAL.eligibility_change
    retire_chat = miner_module._retire_chat_after_unlock
    set_watch_streak = miner_module._set_watch_streak
    record_report = TwitchChannelPointsMiner._record_daily_report_retirements

    def history(streamer):
        retire_history(streamer)
        done("History", streamer, streamer is target)

    @contextlib.contextmanager
    def change(streamer):
        if "hand-over-start" in failing and streamer is kept:
            done("hand-over-start", streamer, True)
        with eligibility_change(streamer):
            yield
        done("hand-over", streamer, streamer is kept)

    def chat(miner, streamer):
        retire_chat(miner, streamer)
        done("chat", streamer, streamer is target)

    def streak(streamer, watch_streak):
        done("streak", streamer, streamer is kept)
        set_watch_streak(streamer, watch_streak)

    def report(self, retained):
        leaving = [
            streamer
            for streamer in self.streamers
            if not any(streamer is other for other in retained)
        ]
        record_report(self, retained)
        for streamer in leaving:
            done("report", streamer, streamer is leaving[-1])

    monkeypatch.setattr(journal.JOURNAL, "retire", history)
    monkeypatch.setattr(journal.JOURNAL, "eligibility_change", change)
    monkeypatch.setattr(miner_module, "_retire_chat_after_unlock", chat)
    monkeypatch.setattr(miner_module, "_set_watch_streak", streak)
    monkeypatch.setattr(
        TwitchChannelPointsMiner, "_record_daily_report_retirements", report
    )
    return ran


@pytest.mark.parametrize("position", [0, 1, 2], ids=["first", "middle", "last"])
@pytest.mark.parametrize(
    "source, step",
    [
        ("followers", "History"),
        ("followers", "topics"),
        ("followers", "chat"),
        ("followers", "report"),
        ("followers", "hand-over-start"),
        ("followers", "hand-over"),
        ("followers", "streak"),
        ("badges", "topics"),
        ("badges", "chat"),
        ("badges", "report"),
        ("badges", "hand-over-start"),
        ("badges", "hand-over"),
    ],
)
def test_a_source_turned_off_is_retired_when_a_step_raised_and_the_file_is_retried(
    monkeypatch, caplog, source, step, position
):
    # The save turns the source off and one step raises, once. The file stays
    # as it is: the next poll retries it, and the polls after that don't.
    switch, flag, method = _SOURCES[source]
    # Building a miner replaces it: put back after the test.
    monkeypatch.setattr(Settings, "streamer_settings", Settings.streamer_settings)
    if source == "followers":
        miner = _miner(_followers_twitch(), followers=True)
        build = _followed
    else:
        miner = _badge_miner(True)
        build = _badge
    gone = [build(name) for name in ("a", "b", "c")]
    target = gone[position]
    # Also in STREAMERS, which keeps it. Only a channel a category keeps
    # instead loses the Followers watch streak.
    kept = build("kept")
    listed = step != "streak"
    kept.explicitly_configured = listed
    kept.from_category = source == "badges" or not listed
    tracked = [gone[0], kept, gone[1], gone[2]]
    monkeypatch.setattr(journal, "JOURNAL", journal.Journal())
    streamers = miner.streamers = CopyOnWriteList(tracked)
    baselines = miner.original_streamers = CopyOnWriteList([10, 20, 30, 40])
    pool = miner.ws_pool = _TopicPool(
        fail_for={target.username} if step == "topics" else ()
    )
    for streamer in tracked:
        streamer.channel_id = "id-" + streamer.username
        streamer.irc_chat = FakeIrcChat()
        pool.submit(PubsubTopic("video-playback-by-id", streamer=streamer))
    ran = _record_steps(monkeypatch, step, target, kept)
    calls = []
    _counting(monkeypatch, method, calls)
    rechecks = []
    monkeypatch.setattr(
        TwitchChannelPointsMiner,
        "refresh_categories",
        lambda self, _config: rechecks.append(
            [streamer.username for streamer in self.streamers]
        ),
    )

    def config(on):
        return _blacklist_config(
            [], ("kept",) if listed else (), categories=["rust"], **{switch: on}
        )

    initial = config(True)

    with caplog.at_level("INFO", logger=runner.logger.name):
        _, loads = _drive_follower_saves(
            monkeypatch, miner, initial, [(b"off", config(False))] * 4
        )

    # One failed pass, its retry, then nothing more.
    assert loads == [1, 2]
    assert calls == [method] * 2
    messages = [
        record.getMessage()
        for record in caplog.records
        if record.name == runner.logger.name
    ]
    assert messages == [
        f"Unable to reload configuration: {_ERRORS[step]}",
        "Configuration reloaded from config.py",
    ]
    assert getattr(miner, flag) is False
    assert initial.MINE_CONFIG[switch] is False
    # Only the channel another source keeps is left, still working.
    assert miner.streamers is streamers
    assert miner.original_streamers is baselines
    assert list(streamers) == [kept]
    assert list(baselines) == [20]
    assert kept.from_followers is False
    assert kept.from_badge_campaign is False
    assert kept.explicitly_configured is listed
    assert kept.from_category is not listed
    assert kept.settings.watch_streak is (source == "followers" and listed)
    assert kept.irc_chat.stopped is False
    assert [topic.streamer for topic in pool.topics] == [kept]
    # The others were retired whole, and nothing twice: the retry found
    # nothing left to retire. It only sets the watch streak that failed.
    assert all(streamer.irc_chat.stopped for streamer in gone)
    assert not any(journal.JOURNAL.eligible(streamer) for streamer in gone)
    steps = ["chat", "report"] + (["History"] if source == "followers" else [])
    handed_over = [step if step == "hand-over-start" else "hand-over"]
    if not listed:
        handed_over += ["streak", "streak"]
    assert sorted(ran) == sorted(
        [(name, streamer.username) for name in steps for streamer in gone]
        + [(name, "kept") for name in handed_over]
    )
    # The retry looks for the retired channels in the mined categories, once.
    assert rechecks == [["kept"]]
