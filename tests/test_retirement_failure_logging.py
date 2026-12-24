"""Every step that fails while channels are retired is logged (#653).

A retirement goes on when a step of it raises, and raises only the first
error once the lists are replaced. A later error must be in the log, or it
leaves no trace. Category and wildcard refreshes are covered by
test_category_retirement_failures.py.
"""

import contextlib
import importlib
import logging

import pytest

from tests.test_source_switch_reload import (
    _badge,
    _badge_miner,
    _explicit,
    _followed,
    _followers_twitch,
    _miner,
    _TopicPool,
)
from tests.test_wildcard_categories import FakeIrcChat
from TwitchChannelPointsMiner.classes.CopyOnWriteList import CopyOnWriteList
from TwitchChannelPointsMiner.classes.entities.PubsubTopic import PubsubTopic
from TwitchChannelPointsMiner.classes.Settings import Settings
from TwitchChannelPointsMiner.history import journal
from TwitchChannelPointsMiner.TwitchChannelPointsMiner import TwitchChannelPointsMiner

# The package exports the class under the module's name.
miner_module = importlib.import_module(
    "TwitchChannelPointsMiner.TwitchChannelPointsMiner"
)

CLOSE_FAILED = "offline injected websocket close failure"

# By source: a channel only it loaded, how it is retired, and the words its
# warnings name the channels with.
_RETIREMENTS = {
    "badges": (
        _badge,
        lambda miner: miner.refresh_badge_drops({"auto_mine_badge_drops": False}),
        "retired badge Drop streamers",
    ),
    "removed": (
        _explicit,
        lambda miner: miner.remove_streamers(["gone"]),
        "removed streamers",
    ),
    "blacklisted": (
        _explicit,
        lambda miner: miner.apply_blacklist(["gone"]),
        "blacklisted streamers",
    ),
    "followers": (
        _followed,
        lambda miner: miner.refresh_followers({"followers": False}),
        "retired followed channels",
    ),
}


def _track(monkeypatch, source, streamers, fail_topics_for=()):
    """A miner that tracks `streamers`, each with a subscription and a chat."""
    # Building a miner replaces it: put back after the test.
    monkeypatch.setattr(Settings, "streamer_settings", Settings.streamer_settings)
    monkeypatch.setattr(journal, "JOURNAL", journal.Journal())
    if source == "badges":
        miner = _badge_miner(True)
    else:
        miner = _miner(_followers_twitch(), followers=source == "followers")
    miner.streamers = CopyOnWriteList(streamers)
    miner.original_streamers = CopyOnWriteList(
        [10 * (index + 1) for index in range(len(streamers))]
    )
    miner.ws_pool = _TopicPool(fail_for=fail_topics_for)
    for streamer in streamers:
        streamer.channel_id = "id-" + streamer.username
        streamer.irc_chat = FakeIrcChat()
        miner.ws_pool.submit(PubsubTopic("video-playback-by-id", streamer=streamer))
    return miner


def _fail_the_daily_report(monkeypatch):
    def record_report(_miner, _retained):
        raise RuntimeError("report failed")

    monkeypatch.setattr(
        TwitchChannelPointsMiner, "_record_daily_report_retirements", record_report
    )


def _warnings(caplog):
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING
    ]


@pytest.mark.parametrize("topics_fail", [False, True], ids=["report", "topics+report"])
@pytest.mark.parametrize("source", list(_RETIREMENTS))
def test_a_failed_daily_report_record_is_logged(
    monkeypatch, caplog, source, topics_fail
):
    build, retire, described = _RETIREMENTS[source]
    gone, stay = build("gone"), _explicit("stay")
    miner = _track(
        monkeypatch, source, [gone, stay], {"gone"} if topics_fail else frozenset()
    )
    _fail_the_daily_report(monkeypatch)

    with pytest.raises(RuntimeError) as raised:
        retire(miner)

    # The first error is raised, and the channel is gone all the same.
    assert str(raised.value) == (CLOSE_FAILED if topics_fail else "report failed")
    assert list(miner.streamers) == [stay]
    assert list(miner.original_streamers) == [20]
    assert gone.irc_chat.stopped
    warnings = _warnings(caplog)
    if topics_fail:
        topics_warning = warnings.pop(0)
        assert "PubSub topics" in topics_warning and "gone" in topics_warning
        assert topics_warning.endswith(CLOSE_FAILED)
    assert warnings == [
        f"Unable to record the {described} for the daily report: report failed"
    ]


def test_every_error_of_turning_followers_off_is_logged(monkeypatch, caplog):
    # The topics of "gone" fail first and are what is raised. After it, the
    # History hand-over of a channel STREAMERS keeps, the daily report and
    # the watch streak of a channel a category keeps fail too.
    gone, kept, found = _followed("gone"), _followed("kept"), _followed("found")
    kept.explicitly_configured = True
    found.from_category = True
    miner = _track(monkeypatch, "followers", [gone, kept, found], {"gone"})
    _fail_the_daily_report(monkeypatch)
    eligibility_change = journal.JOURNAL.eligibility_change

    @contextlib.contextmanager
    def failing_change(streamer):
        with eligibility_change(streamer):
            yield
        if streamer is kept:
            raise RuntimeError("History failed")

    def failing_streak(_streamer, _watch_streak):
        raise RuntimeError("streak failed")

    monkeypatch.setattr(journal.JOURNAL, "eligibility_change", failing_change)
    monkeypatch.setattr(miner_module, "_set_watch_streak", failing_streak)

    with pytest.raises(RuntimeError, match=CLOSE_FAILED):
        miner.refresh_followers({"followers": False})

    assert list(miner.streamers) == [kept, found]
    assert list(miner.original_streamers) == [20, 30]
    assert kept.from_followers is False
    assert found.from_followers is False
    assert _warnings(caplog) == [
        f"Unable to retire the PubSub topics of followed channel gone: {CLOSE_FAILED}",
        "Unable to update the History of followed channel kept, kept for another "
        "source: History failed",
        "Unable to record the retired followed channels for the daily report: "
        "report failed",
        "Unable to apply the Followers watch streak setting: streak failed",
    ]
