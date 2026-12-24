"""A category refresh retires a channel whole, whatever step of it fails (#628).

A category, wildcard or badge refresh takes the channels its discovery no
longer finds out of the shared lists. A retirement step that raises (closing
a websocket, for example) must not leave the channels of that refresh
tracked with their subscriptions gone, nor skip the rest of the refresh.
"""

import contextlib
import importlib
import itertools
import logging
import time

import pytest

from tests.test_source_switch_reload import (
    _badge,
    _badge_miner,
    _category,
    _drive_saves,
    _explicit,
    _miner,
    _names,
    _RealRemovalPool,
    _switching_twitch,
    _TopicPool,
)
from tests.test_wildcard_categories import FakeIrcChat
from TwitchChannelPointsMiner.classes.Chat import ChatPresence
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
# What each pass needs to find FakeTwitch's "game-streamer".
CATEGORY_CONFIG = {"categories": ["game"], "wildcard_categories": False}
WILDCARD_CONFIG = {"categories": [], "wildcard_categories": True}

both_passes = pytest.mark.parametrize(
    "wildcard", [False, True], ids=["category", "wildcard"]
)


def _discovered(username, wildcard=False, **flags):
    """A channel an earlier category (or wildcard) refresh loaded."""
    streamer = _category(username)
    streamer.from_wildcard_category = wildcard
    for name, value in flags.items():
        setattr(streamer, name, value)
    return streamer


def _track(monkeypatch, miner, streamers, pool):
    """Have `miner` track `streamers`, each with a subscription and a running
    chat, on the production CopyOnWriteList and a fresh Journal."""
    monkeypatch.setattr(journal, "JOURNAL", journal.Journal())
    miner.streamers = CopyOnWriteList(streamers)
    miner.original_streamers = CopyOnWriteList(
        [10 * (index + 1) for index in range(len(streamers))]
    )
    miner.ws_pool = pool
    for streamer in streamers:
        streamer.channel_id = "id-" + streamer.username
        streamer.irc_chat = FakeIrcChat()
        pool.submit(PubsubTopic("video-playback-by-id", streamer=streamer))
    return miner


def _warnings(caplog):
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING
    ]


_STEPS = ("topics", "chat", "report")


@both_passes
@pytest.mark.parametrize("position", [0, 1, 2], ids=["first", "middle", "last"])
@pytest.mark.parametrize(
    "failing",
    [
        frozenset(steps)
        for size in range(1, len(_STEPS) + 1)
        for steps in itertools.combinations(_STEPS, size)
    ],
    ids=lambda steps: "+".join(sorted(steps)),
)
def test_a_retirement_step_that_raises_still_retires_every_channel(
    monkeypatch, caplog, failing, position, wildcard
):
    # Whichever steps raise, for the first, middle or last retired channel,
    # every other step and channel still runs, the channels leave both lists
    # and the first error is raised.
    gone = [_discovered(name, wildcard) for name in ("a", "b", "c")]
    target = gone[position]
    kept = _discovered("kept", wildcard, explicitly_configured=True)
    stay = _explicit("stay")
    found = _discovered("game-streamer", wildcard, discovery_category_slugs={"game"})
    pool = _TopicPool(fail_for={target.username} if "topics" in failing else ())
    miner = _track(
        monkeypatch,
        _miner(_switching_twitch()),
        [gone[0], kept, gone[1], stay, gone[2], found],
        pool,
    )
    streamers, baselines = miner.streamers, miner.original_streamers
    retire_chat = miner_module._retire_chat_after_unlock

    def failing_chat(owner, streamer):
        retire_chat(owner, streamer)
        if "chat" in failing and streamer is target:
            raise RuntimeError("chat failed")

    monkeypatch.setattr(miner_module, "_retire_chat_after_unlock", failing_chat)
    reported = []

    def record_report(self, retained):
        leaving = [
            streamer.username
            for streamer in self.streamers
            if not any(streamer is other for other in retained)
        ]
        if leaving:
            reported.append(leaving)
            if "report" in failing:
                raise RuntimeError("report failed")

    monkeypatch.setattr(
        TwitchChannelPointsMiner, "_record_daily_report_retirements", record_report
    )
    messages = {
        "topics": CLOSE_FAILED,
        "chat": "chat failed",
        "report": "report failed",
    }
    expected = [messages[step] for step in _STEPS if step in failing]

    with caplog.at_level("INFO"), pytest.raises(RuntimeError) as raised:
        miner.refresh_categories(WILDCARD_CONFIG if wildcard else CATEGORY_CONFIG)

    assert str(raised.value) == expected[0]
    assert miner.streamers is streamers
    assert miner.original_streamers is baselines
    assert list(streamers) == [kept, stay, found]
    assert list(baselines) == [20, 40, 60]
    assert kept.from_category is False
    assert kept.from_wildcard_category is False
    assert kept.explicitly_configured is True
    assert reported == [["a", "b", "c"]]
    assert all(streamer.irc_chat.stopped for streamer in gone)
    assert not any(streamer.irc_chat.stopped for streamer in streamers)
    assert [topic.streamer for topic in pool.topics] == [kept, stay, found]
    # Every failed step is logged, also the ones that aren't raised.
    warnings = _warnings(caplog)
    assert len(warnings) == len(expected)
    for warning, message in zip(warnings, expected):
        assert warning.endswith(message)
        assert ("wildcard" if wildcard else "category") + " streamer" in warning
    assert "Category refresh complete" not in caplog.text


@both_passes
def test_a_chat_that_fails_to_stop_after_the_refresh_does_not_fail_it(
    monkeypatch, caplog, wildcard
):
    # The refresh only marks and queues the chat; it is stopped once the
    # lock is free. A failure then is logged, not raised (so the watcher has
    # nothing to retry), and the chat stays queued for shutdown.
    class StuckChat(FakeIrcChat):
        def stop(self):
            raise RuntimeError("socket gone")

    gone = _discovered("gone", wildcard)
    miner = _track(monkeypatch, _miner(_switching_twitch()), [gone], _TopicPool())
    chat = gone.irc_chat = StuckChat()

    miner.refresh_categories(WILDCARD_CONFIG if wildcard else CATEGORY_CONFIG)

    assert _names(miner) == ["game-streamer"]
    assert miner.chats_to_retire == [chat]
    (warning,) = _warnings(caplog)
    assert "Unable to leave the chat" in warning and "socket gone" in warning


@pytest.mark.parametrize("when", ["entering", "leaving"])
@pytest.mark.parametrize("source", ["category", "wildcard", "badge"])
@pytest.mark.parametrize("keeper", ["explicitly_configured", "from_followers"])
def test_a_kept_channel_whose_hand_over_raises_stays_and_the_rest_retire(
    monkeypatch, caplog, keeper, source, when
):
    # Another source keeps the channel, and handing it over to that source
    # raises: it stays tracked as that source's, and the channels before and
    # after it are still retired.
    def build(username):
        if source == "badge":
            return _badge(username)
        return _discovered(username, wildcard=source == "wildcard")

    before, kept, after = (build(name) for name in ("before", "kept", "after"))
    setattr(kept, keeper, True)
    pool = _TopicPool()
    miner = _track(
        monkeypatch,
        _badge_miner(True) if source == "badge" else _miner(_switching_twitch()),
        [before, kept, after],
        pool,
    )
    streamers, baselines = miner.streamers, miner.original_streamers
    eligibility_change = journal.JOURNAL.eligibility_change

    @contextlib.contextmanager
    def failing_change(streamer):
        if when == "entering":
            raise RuntimeError("History failed")
        with eligibility_change(streamer):
            yield
        raise RuntimeError("History failed")

    monkeypatch.setattr(journal.JOURNAL, "eligibility_change", failing_change)

    with caplog.at_level("INFO"), pytest.raises(RuntimeError, match="History failed"):
        if source == "badge":
            miner.refresh_badge_drops({"auto_mine_badge_drops": False})
        else:
            miner.refresh_categories({"categories": []})

    assert miner.streamers is streamers
    assert miner.original_streamers is baselines
    assert list(streamers) == [kept]
    assert list(baselines) == [20]
    assert getattr(kept, keeper) is True
    assert kept.from_category is False
    assert kept.from_wildcard_category is False
    assert kept.from_badge_campaign is False
    assert kept.irc_chat.stopped is False
    assert before.irc_chat.stopped and after.irc_chat.stopped
    assert [topic.streamer for topic in pool.topics] == [kept]
    (warning,) = _warnings(caplog)
    assert "kept" in warning and "History failed" in warning


def _refresh_with_a_failing_category_retirement(monkeypatch):
    """A miner with no campaign sync worker, whose next wildcard refresh
    retires "old" (its topics raise) in the category pass, then retires
    "old-wild" and has added "game-streamer" in the wildcard pass."""
    old = _discovered("old")
    old_wild = _discovered("old-wild", wildcard=True)
    miner = _track(
        monkeypatch,
        _miner(_switching_twitch()),
        [old, old_wild],
        _TopicPool(fail_for={"old"}),
    )
    miner.sync_campaigns_thread = None
    miner.wildcard_discovery_scope = None
    return miner, old, old_wild


def test_a_category_step_error_still_runs_the_wildcard_pass_and_the_worker(
    monkeypatch,
):
    # The error is raised only once the refresh is done: a retry has no
    # channel left to add, and would never start the worker for this one.
    miner, old, old_wild = _refresh_with_a_failing_category_retirement(monkeypatch)

    with pytest.raises(RuntimeError, match=CLOSE_FAILED):
        miner.refresh_categories(WILDCARD_CONFIG)

    assert _names(miner) == ["game-streamer"]
    assert len(miner.original_streamers) == 1
    assert old.irc_chat.stopped and old_wild.irc_chat.stopped
    assert miner.wildcard_discovery_scope == "all"
    worker = miner.sync_campaigns_thread
    assert worker is not None
    worker.join(timeout=5)
    assert not worker.is_alive()

    # The retry has nothing left to do.
    (added,) = miner.streamers
    topics = list(miner.ws_pool.topics)
    miner.refresh_categories(WILDCARD_CONFIG)
    assert list(miner.streamers) == [added]
    assert miner.ws_pool.topics == topics
    assert miner.sync_campaigns_thread is worker


def test_a_worker_that_fails_to_start_does_not_hide_the_step_error(monkeypatch, caplog):
    miner, _old, _old_wild = _refresh_with_a_failing_category_retirement(monkeypatch)

    def failing_start(_self):
        raise RuntimeError("no thread left")

    monkeypatch.setattr(
        TwitchChannelPointsMiner,
        "_TwitchChannelPointsMiner__start_campaign_sync_worker",
        failing_start,
    )

    with pytest.raises(RuntimeError, match="no thread left"):
        miner.refresh_categories(WILDCARD_CONFIG)

    (warning,) = _warnings(caplog)
    assert "old" in warning and CLOSE_FAILED in warning
    assert _names(miner) == ["game-streamer"]


@both_passes
@pytest.mark.parametrize("real_pool", [False, True], ids=["topic-pool", "real-pool"])
def test_a_channel_found_again_after_a_partial_retirement_is_built_anew(
    monkeypatch, real_pool, wildcard
):
    # "two" goes offline and its retirement raises with its topics gone.
    # Live again, it is loaded as a new channel instead of being skipped as
    # already tracked.
    twitch = _switching_twitch()
    live = ["one", "two"]
    twitch.get_live_streamers_for_category = lambda *args, **kwargs: list(live)
    pool = _RealRemovalPool() if real_pool else _TopicPool()
    miner = _track(monkeypatch, _miner(twitch), [], pool)
    # Leaves each channel its own topics only, so the retired channel's
    # websockets are the last ones, which the real pool closes.
    Settings.streamer_settings.claim_drops = False
    config = WILDCARD_CONFIG if wildcard else CATEGORY_CONFIG
    config = {**config, "category_chat": ChatPresence.NEVER}
    miner.refresh_categories(config)
    one, two = miner.streamers
    one.irc_chat, two.irc_chat = old_chats = [FakeIrcChat(), FakeIrcChat()]
    subscribed = sorted(str(topic) for topic in pool.topics)

    live[:] = ["one"]
    pool.fail_for = {"two"}
    with pytest.raises(RuntimeError, match=CLOSE_FAILED):
        miner.refresh_categories(config)
    live[:] = ["one", "two"]
    miner.refresh_categories(config)

    assert _names(miner) == ["one", "two"]
    assert miner.streamers[0] is one
    again = miner.streamers[1]
    assert again is not two
    assert len(miner.original_streamers) == 2
    assert old_chats[0].stopped is False
    assert old_chats[1].stopped is True
    assert again.irc_chat is None
    # One subscription each, all bound to the channels tracked now.
    assert sorted(str(topic) for topic in pool.topics) == subscribed
    assert all(
        any(topic.streamer is streamer for streamer in (one, again))
        for topic in pool.topics
    )
    if real_pool:
        assert all(websocket.topics for websocket in pool.ws)


class _StuckPool(_TopicPool):
    """A pool whose removal raises every time for a name in `fail_for`."""

    def remove_streamer_topics(self, streamer):
        fail_for = set(self.fail_for)
        try:
            super().remove_streamer_topics(streamer)
        finally:
            self.fail_for = fail_for


class _Save(tuple):
    """A `(digest, config)` save that notes when its config is loaded."""

    loads: list

    def __getitem__(self, index):
        if index == 1:
            self.loads.append(super().__getitem__(0))
        return super().__getitem__(index)


def test_the_watcher_retries_a_failed_retirement_once_and_goes_quiet(
    monkeypatch, caplog
):
    # A removal that fails every time it is tried: the pass that hits it is
    # retried on the same file, with nothing left to retire, and that is it.
    from tests.test_runner import _blacklist_config

    stale = _discovered("stale")
    miner = _track(
        monkeypatch,
        _miner(_switching_twitch()),
        [stale],
        _StuckPool(fail_for={"stale"}),
    )
    tracked = []
    refresh_categories = TwitchChannelPointsMiner.refresh_categories

    def recorded(self, mine_config):
        try:
            refresh_categories(self, mine_config)
        finally:
            tracked.append(list(self.streamers))

    monkeypatch.setattr(TwitchChannelPointsMiner, "refresh_categories", recorded)
    loads = []

    def save():
        entry = _Save((b"saved", _blacklist_config([], (), categories=["game"])))
        entry.loads = loads
        return entry

    with caplog.at_level("ERROR"):
        _drive_saves(
            monkeypatch,
            miner,
            _blacklist_config([], (), categories=["rust"]),
            [save() for _ in range(5)],
        )

    assert _names(miner) == ["game-streamer"]
    found = miner.streamers[0]
    # The retry kept the channel the failed pass added.
    assert tracked == [[found], [found]]
    assert len(loads) == 2
    errors = [record.getMessage() for record in caplog.records]
    assert errors == [f"Unable to reload configuration: {CLOSE_FAILED}"]


def test_a_scheduled_refresh_logs_the_error_and_waits_for_its_next_slot(
    monkeypatch, caplog
):
    twitch = _switching_twitch()
    twitch.retry_unevaluated_watch_reward_opening = lambda: None
    twitch.twitchdrops_app_campaigns = {}
    twitch.next_upcoming_drop_start = lambda: None
    miner = _track(
        monkeypatch,
        _miner(twitch),
        [_discovered("stale")],
        _TopicPool(fail_for={"stale"}),
    )
    miner.wildcard_categories = False
    miner.wildcard_category_limit = 10
    miner.wildcard_category_streamer_limit = 1
    miner.wildcard_category_pin_active = True

    def main_loop_step(due_at):
        return miner._TwitchChannelPointsMiner__refresh_categories_when_due(
            due_at,
            3600,
            ["game"],
            blacklist=[],
            drops_enabled=True,
            limit=30,
            sort_by="VIEWERS_DESC",
            campaign_order="ORDER",
            category_chat=ChatPresence.NEVER,
            category_log_level=logging.INFO,
        )

    started = time.time()
    with caplog.at_level("ERROR"):
        due_at = main_loop_step(started - 1)

    (record,) = caplog.records
    assert "Error in the main loop" in record.getMessage()
    assert str(record.exc_info[1]) == CLOSE_FAILED
    assert _names(miner) == ["game-streamer"]
    assert due_at >= started + 3600
    assert twitch.inventory_fetch_count == 1

    # Not due yet: no refresh. Due again: nothing left to retire.
    assert main_loop_step(due_at) == due_at
    assert twitch.inventory_fetch_count == 1
    main_loop_step(time.time() - 1)
    assert twitch.inventory_fetch_count == 2
    assert _names(miner) == ["game-streamer"]
    assert len(caplog.records) == 1
