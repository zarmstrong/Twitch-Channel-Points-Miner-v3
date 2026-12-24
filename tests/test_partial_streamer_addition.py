"""A STREAMERS addition that raises partway through a config reload (#607).

add_streamers loads the channels one at a time, so one that raises can
leave the channels before it loaded (or a channel another source loaded
marked as configured). The config watcher then removes them when a save
takes them off again, also when it restores the exact bytes of the file
it last applied, and a retry of the same save loads what is missing
without loading anything twice. A channel whose own loading raises after
it was tracked is unloaded again, so that retry doesn't skip it as tracked.
"""

import logging
from types import SimpleNamespace

import pytest

from TwitchChannelPointsMiner import runner
from TwitchChannelPointsMiner.classes.CopyOnWriteList import CopyOnWriteList
from TwitchChannelPointsMiner.classes.entities.PubsubTopic import PubsubTopic
from TwitchChannelPointsMiner.classes.entities.Streamer import Streamer
from TwitchChannelPointsMiner.history import journal
from TwitchChannelPointsMiner.TwitchChannelPointsMiner import TwitchChannelPointsMiner
from tests.test_source_switch_reload import (
    _category,
    _followers_twitch,
    _miner,
    _names,
)


class _Pool:
    """Keeps each topic with the object it was submitted for. Submitting
    `fail_topic` for a channel named in `fail_for` raises once per name."""

    def __init__(self, miner, fail_for=(), fail_topic="video-playback-by-id"):
        self.miner = miner
        self.topics = []
        # Every topic submitted, also those already subscribed.
        self.submitted = []
        self.fail_for = set(fail_for)
        self.fail_topic = fail_topic
        # Whether each failing channel was tracked when its submit raised.
        self.tracked_at_failure = {}

    def submit(self, topic):
        self.submitted.append(str(topic))
        streamer = topic.streamer
        if (
            streamer is not None
            and topic.topic == self.fail_topic
            and streamer.username in self.fail_for
        ):
            self.fail_for.discard(streamer.username)
            self.tracked_at_failure[streamer.username] = any(
                tracked is streamer for tracked in self.miner.streamers
            )
            raise RuntimeError("Twitch is down")
        # As the real pool: a topic already subscribed is kept as it is.
        if topic not in self.topics:
            self.topics.append(topic)

    def remove_streamer_topics(self, streamer):
        self.topics = [topic for topic in self.topics if topic.streamer is not streamer]


def _real_miner(monkeypatch, streamers=(), fail_for=(), fail_topic=None):
    miner = _miner(_followers_twitch(followed=()), list(streamers))
    miner.streamers = CopyOnWriteList(list(miner.streamers))
    miner.original_streamers = CopyOnWriteList(list(miner.original_streamers))
    miner.badge_drop_blacklist = set()
    monkeypatch.setattr(journal, "JOURNAL", journal.Journal())
    kwargs = {} if fail_topic is None else {"fail_topic": fail_topic}
    miner.ws_pool = _Pool(miner, fail_for=fail_for, **kwargs)
    for streamer in streamers:
        streamer.channel_id = "id-" + streamer.username
        miner.ws_pool.submit(PubsubTopic("video-playback-by-id", streamer=streamer))
    return miner


def _playback_subscriptions(miner):
    return sorted(
        topic.streamer.username
        for topic in miner.ws_pool.topics
        if topic.topic == "video-playback-by-id"
    )


def _assert_consistent(miner):
    """Every tracked channel loaded once and fully; nothing else is."""
    current = list(miner.streamers)
    assert len(set(_names(miner))) == len(current)
    assert len(miner.original_streamers) == len(current)
    assert _playback_subscriptions(miner) == sorted(_names(miner))
    assert all(
        any(topic.streamer is streamer for streamer in current)
        for topic in miner.ws_pool.topics
        if topic.streamer is not None
    )
    # None is retired from History: each records as its source says.
    assert all(
        journal.JOURNAL.eligible(streamer) is journal.history_eligible(streamer)
        for streamer in current
    )


def _config(streamers, **mine):
    return SimpleNamespace(
        STREAMERS=[Streamer(name) for name in streamers],
        MINER_CONFIG={},
        ANALYTICS_CONFIG=None,
        MINE_CONFIG={"categories": [], "blacklist": [], **mine},
    )


def _watch(monkeypatch, miner, initial, files, mine=None):
    """Run the config watcher for one poll per (digest, STREAMERS) entry of
    `files`: the file saved at that poll; an entry may add a MINE_CONFIG
    dict, and `mine` is the initial file's. Each load builds new objects,
    as loading the file does. Returns the digests loaded and the add and
    remove calls."""
    initial = _config(initial, **(mine or {}))
    initial.__loaded_digest__ = b"d0"
    tick = [0]
    loads = []
    calls = []

    def sleep(_interval):
        tick[0] += 1
        # The poll after this sleep still runs: stop on the last file.
        if tick[0] >= len(files):
            miner.running = False

    def load_config(_path):
        digest, streamers, *saved_mine = files[tick[0] - 1]
        loads.append(digest)
        return _config(streamers, **(saved_mine[0] if saved_mine else {}))

    _record_calls(monkeypatch, calls)
    monkeypatch.setattr(runner.time, "sleep", sleep)
    monkeypatch.setattr(runner, "_config_digest", lambda _path: files[tick[0] - 1][0])
    monkeypatch.setattr(runner, "_load_config", load_config)
    runner._watch_config("config.py", miner, initial, 1)
    return loads, calls


def _record_calls(monkeypatch, calls):
    """Record the miner's add_streamers and remove_streamers calls (on the
    class: the miner has __slots__)."""
    add = TwitchChannelPointsMiner.add_streamers
    remove = TwitchChannelPointsMiner.remove_streamers

    def add_streamers(self, streamers):
        calls.append(("add", [streamer.username for streamer in streamers]))
        return add(self, streamers)

    def remove_streamers(self, usernames):
        calls.append(("remove", sorted(usernames)))
        return remove(self, usernames)

    monkeypatch.setattr(TwitchChannelPointsMiner, "add_streamers", add_streamers)
    monkeypatch.setattr(TwitchChannelPointsMiner, "remove_streamers", remove_streamers)


def _reload_errors(caplog):
    return [
        record.getMessage()
        for record in caplog.records
        if "Unable to reload configuration" in record.getMessage()
    ]


def test_add_streamers_keeps_the_channels_loaded_before_one_that_fails(
    monkeypatch,
):
    # The production helper loads one channel at a time: "good" is tracked
    # before "bad" raises, which is why the watcher must reconcile.
    miner = _real_miner(monkeypatch)

    def get_channel_id(username):
        if username == "bad":
            raise RuntimeError("Twitch is down")
        return "id-" + username

    miner.twitch.get_channel_id = get_channel_id

    with pytest.raises(RuntimeError):
        miner.add_streamers([Streamer("good"), Streamer("bad")])

    assert _names(miner) == ["good"]
    _assert_consistent(miner)


def test_repeated_failures_before_a_channel_is_tracked_keep_nothing(monkeypatch):
    # Every retry builds a new object, and none of them was tracked: History
    # keeps no retired record of them, so retries can't grow it.
    miner = _real_miner(monkeypatch)

    def get_channel_id(_username):
        raise RuntimeError("Twitch is down")

    miner.twitch.get_channel_id = get_channel_id
    for _ in range(3):
        with pytest.raises(RuntimeError):
            miner.add_streamers([Streamer("bad")])

    assert _names(miner) == []
    assert journal.JOURNAL._retired == {}


class _StuckChat:
    """A chat that doesn't stop: its stop raises, or its join times out."""

    def __init__(self, stop_raises):
        self.stop_raises = stop_raises
        self.retired = False
        self.channel = "bad"
        self.stops = 0

    def is_alive(self):
        return True

    def stop(self):
        self.stops += 1
        if self.stop_raises:
            raise OSError("socket closed")

    def join(self, timeout=None):
        pass


def _fail_online_check(miner, failing="bad", go_live=False):
    """The online check raises for `failing`, after finding it live (which
    History records) when `go_live`; other channels go live."""

    def check_streamer_online(streamer):
        streamer.stream.broadcast_id = "b-" + streamer.username
        if streamer.username != failing or go_live:
            streamer.set_online()
        if streamer.username == failing:
            raise RuntimeError("Twitch is down")

    miner.twitch.check_streamer_online = check_streamer_online


@pytest.mark.parametrize("stop_raises", [True, False])
def test_the_chat_of_an_unloaded_channel_stays_pending_for_shutdown(
    monkeypatch, stop_raises
):
    # "bad" gets a chat, then its online check raises before it is tracked.
    # Its chat is stopped once the lock is free; one that doesn't stop stays
    # in chats_to_retire, where shutdown stops it again.
    from TwitchChannelPointsMiner.classes.Chat import ChatPresence
    from TwitchChannelPointsMiner.classes.Settings import Settings
    from tests.test_source_switch_reload import miner_module

    miner = _real_miner(monkeypatch)
    _fail_online_check(miner)
    monkeypatch.setattr(Settings.streamer_settings, "chat", ChatPresence.ONLINE)
    chats = []

    def thread_chat(*_args):
        chats.append(_StuckChat(stop_raises))
        return chats[-1]

    monkeypatch.setattr(miner_module, "ThreadChat", thread_chat)

    with pytest.raises(RuntimeError, match="Twitch is down"):
        miner.add_streamers([Streamer("bad")])

    assert _names(miner) == []
    assert len(chats) == 1
    assert chats[0].retired is True
    assert chats[0].stops == 1
    assert miner.chats_to_retire == chats


@pytest.mark.parametrize("fail_topic", ["video-playback-by-id", "raid"])
def test_a_retry_finishes_a_channel_whose_subscription_failed(monkeypatch, fail_topic):
    # "bad"'s raid (or playback) subscription raises once it is tracked. It
    # stays tracked (a PubSub message for it is never dropped), without a
    # retired History record, and the retry (passing it again, then
    # finish_loading) finishes its subscriptions without loading anything
    # twice.
    from TwitchChannelPointsMiner.classes.Settings import Settings

    miner = _real_miner(monkeypatch, fail_for={"bad"}, fail_topic=fail_topic)
    monkeypatch.setattr(Settings.streamer_settings, "follow_raid", True)
    bad = Streamer("bad")

    with pytest.raises(RuntimeError):
        miner.add_streamers([Streamer("good"), bad])

    assert miner.ws_pool.tracked_at_failure == {"bad": True}
    assert _names(miner) == ["good", "bad"]
    assert bad.explicitly_configured is True
    assert journal.JOURNAL._retired == {}
    good = miner.streamers[0]

    # What the watcher does on the next poll.
    miner.add_streamers([Streamer("good"), Streamer("bad")])
    miner.finish_loading({"good", "bad"})

    assert _names(miner) == ["good", "bad"]
    assert miner.streamers[0] is good
    assert miner.streamers[1] is bad
    _assert_consistent(miner)
    raids = sorted(
        topic.streamer.username
        for topic in miner.ws_pool.topics
        if topic.topic == "raid"
    )
    assert raids == ["bad", "good"]


def test_a_channel_another_source_loaded_gets_no_extra_subscriptions(
    monkeypatch,
):
    # Listing a category channel only marks it configured: the steps a
    # failed load of a configured channel runs again don't run for it.
    found = _category("found")
    miner = _real_miner(monkeypatch, [found])
    miner.ws_pool.submitted.clear()

    miner.add_streamers([Streamer("found")])

    assert found.explicitly_configured is True
    assert miner.ws_pool.submitted == []


def test_history_stops_tracking_a_live_channel_whose_loading_fails(
    monkeypatch, tmp_path
):
    # The online check finds "bad" live, which History records, then
    # raises before it is tracked. History records it as untracked again and
    # keeps no retired record of the object.
    miner = _real_miner(monkeypatch)
    _fail_online_check(miner, go_live=True)
    running = journal.JOURNAL
    assert running.start(str(tmp_path)) is True
    try:
        with pytest.raises(RuntimeError):
            miner.add_streamers([Streamer("good"), Streamer("bad")])
        lifecycle = dict(running._lifecycle)
        retired = dict(running._retired)
    finally:
        running.stop()

    assert _names(miner) == ["good"]
    assert lifecycle["good"][0] == "live"
    assert lifecycle["bad"] == ("untracked",)
    assert retired == {}


def test_unloading_goes_on_when_a_step_raises(monkeypatch, caplog):
    # Closing History for the live channel being unloaded raises: its chat
    # is still retired, and the loading error is the one raised.
    miner = _real_miner(monkeypatch)
    _fail_online_check(miner, go_live=True)
    bad = Streamer("bad")
    chat = _StuckChat(stop_raises=False)
    bad.irc_chat = chat

    def record_untracked(_streamer, force=False):
        raise ValueError("journal is closed")

    monkeypatch.setattr(journal.JOURNAL, "record_untracked", record_untracked)

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(RuntimeError, match="Twitch is down"):
            miner.add_streamers([bad])

    assert _names(miner) == []
    assert list(miner.original_streamers) == []
    assert bad.explicitly_configured is False
    assert chat.retired is True
    assert "Undoing the loading of bad: ValueError" in caplog.text


@pytest.mark.parametrize("revert_digest", [b"d0", b"d2"])
@pytest.mark.parametrize("fail_topic", ["video-playback-by-id", "raid"])
def test_a_revert_removes_what_a_failed_addition_loaded(
    monkeypatch, caplog, revert_digest, fail_topic
):
    # d0 lists nothing; d1 adds "good" and "bad", and "bad" raises after
    # "good" loaded. Then d0 again: its exact bytes (b"d0") or the same
    # list saved differently (b"d2"). "good" goes, and the polls after the
    # repair load and change nothing.
    from TwitchChannelPointsMiner.classes.Settings import Settings

    miner = _real_miner(monkeypatch, fail_for={"bad"}, fail_topic=fail_topic)
    # _real_miner gave Settings fresh defaults: this changes only those.
    monkeypatch.setattr(Settings.streamer_settings, "follow_raid", fail_topic == "raid")

    with caplog.at_level(logging.ERROR, logger=runner.logger.name):
        loads, calls = _watch(
            monkeypatch,
            miner,
            [],
            [(b"d1", ["good", "bad"])] + [(revert_digest, [])] * 3,
        )

    assert _reload_errors(caplog) == ["Unable to reload configuration: Twitch is down"]
    assert loads == [b"d1", revert_digest]
    assert calls == [("add", ["good", "bad"]), ("remove", ["bad", "good"])]
    assert _names(miner) == []
    assert miner.ws_pool.topics == [] or all(
        topic.streamer is None for topic in miner.ws_pool.topics
    )
    _assert_consistent(miner)


def test_a_retry_of_the_same_save_loads_each_channel_once(monkeypatch, caplog):
    # d1's addition fails on "bad" after "good" loaded; the next poll of the
    # same file loads "bad" and keeps "good" as it is, and nothing repeats.
    miner = _real_miner(monkeypatch, fail_for={"bad"})

    with caplog.at_level(logging.ERROR, logger=runner.logger.name):
        loads, calls = _watch(monkeypatch, miner, [], [(b"d1", ["good", "bad"])] * 4)
    good = miner.streamers[0]

    assert _reload_errors(caplog) == ["Unable to reload configuration: Twitch is down"]
    assert loads == [b"d1", b"d1"]
    assert calls == [("add", ["good", "bad"]), ("add", ["good", "bad"])]
    assert _names(miner) == ["good", "bad"]
    assert good.explicitly_configured is True
    _assert_consistent(miner)


@pytest.mark.parametrize("revert_digest", [b"d0", b"d2"])
def test_a_revert_gives_a_marked_channel_back_to_its_source(monkeypatch, revert_digest):
    # "found" was loaded from a category. d1 lists it with "bad", whose
    # loading fails after "found" was marked configured. The revert leaves
    # it tracked as the category's channel again, as before d1.
    found = _category("found")
    miner = _real_miner(monkeypatch, [found], fail_for={"bad"})

    _, calls = _watch(
        monkeypatch,
        miner,
        [],
        [(b"d1", ["found", "bad"]), (revert_digest, []), (revert_digest, [])],
    )

    assert calls == [("add", ["found", "bad"]), ("remove", ["bad", "found"])]
    assert _names(miner) == ["found"]
    assert miner.streamers[0] is found
    assert found.explicitly_configured is False
    assert found.from_category is True
    assert found.settings.watch_streak is False
    _assert_consistent(miner)


def test_a_failed_addition_blacklisted_by_the_next_save_is_not_removed_twice(
    monkeypatch,
):
    # The save after the failure blacklists "good": the blacklist retires
    # it, and the STREAMERS removals don't name it again.
    miner = _real_miner(monkeypatch, fail_for={"bad"})
    initial = _config([])
    initial.__loaded_digest__ = b"d0"
    blacklisted = _config(["good"])
    blacklisted.MINE_CONFIG["blacklist"] = ["good"]
    files = [(b"d1", _config(["good", "bad"])), (b"d2", blacklisted)] + [
        (b"d2", blacklisted)
    ]
    tick = [0]
    calls = []
    _record_calls(monkeypatch, calls)

    def sleep(_interval):
        tick[0] += 1
        if tick[0] >= len(files):
            miner.running = False

    monkeypatch.setattr(runner.time, "sleep", sleep)
    monkeypatch.setattr(runner, "_config_digest", lambda _path: files[tick[0] - 1][0])
    monkeypatch.setattr(runner, "_load_config", lambda _path: files[tick[0] - 1][1])
    runner._watch_config("config.py", miner, initial, 1)

    assert [call for call in calls if call[0] == "remove"] == [("remove", ["bad"])]
    assert _names(miner) == []
    _assert_consistent(miner)


def test_a_save_removes_entries_while_another_addition_keeps_failing(monkeypatch):
    # d1 adds "good" and "bad"; "bad" fails on every poll. d2 lists only
    # "bad": "good" is removed although the addition of "bad" still fails,
    # and the failure is retried on each poll.
    miner = _real_miner(monkeypatch)

    def get_channel_id(username):
        if username == "bad":
            raise RuntimeError("Twitch is down")
        return "id-" + username

    miner.twitch.get_channel_id = get_channel_id

    loads, calls = _watch(
        monkeypatch,
        miner,
        [],
        [(b"d1", ["good", "bad"]), (b"d2", ["bad"]), (b"d2", ["bad"])],
    )

    assert loads == [b"d1", b"d2", b"d2"]
    assert calls == [
        ("add", ["good", "bad"]),
        ("add", ["bad"]),
        ("remove", ["good"]),
        ("add", ["bad"]),
    ]
    assert _names(miner) == []
    _assert_consistent(miner)


def test_the_first_drops_channel_added_subscribes_to_user_drop_events(monkeypatch):
    # The channel is tracked only once its subscriptions went through, so
    # the user-drop-events check counts the channel being loaded too.
    from TwitchChannelPointsMiner.classes.Settings import Settings

    miner = _real_miner(monkeypatch)
    monkeypatch.setattr(Settings.streamer_settings, "claim_drops", True)

    miner.add_streamers([Streamer("drops")])

    assert _names(miner) == ["drops"]
    assert [str(topic) for topic in miner.ws_pool.topics if topic.streamer is None] == [
        "user-drop-events.viewer-1"
    ]


def test_a_followed_channel_leaving_streamers_stays_while_an_addition_fails(
    monkeypatch,
):
    # The save takes "old" out of STREAMERS, turns Followers on (which
    # follows "old") and adds "bad", whose loading fails. The follow list
    # still loads before the removals, so "old" stays, as the same object,
    # now as a followed channel.
    from tests.test_source_switch_reload import _explicit

    old = _explicit("old")
    twitch = _followers_twitch(followed=("old",))
    miner = _miner(twitch, [old])
    miner.streamers = CopyOnWriteList(list(miner.streamers))
    miner.original_streamers = CopyOnWriteList(list(miner.original_streamers))
    miner.badge_drop_blacklist = set()
    monkeypatch.setattr(journal, "JOURNAL", journal.Journal())
    miner.ws_pool = _Pool(miner)
    old.channel_id = "id-old"
    miner.ws_pool.submit(PubsubTopic("video-playback-by-id", streamer=old))

    def get_channel_id(username):
        if username == "bad":
            raise RuntimeError("Twitch is down")
        return "id-" + username

    twitch.get_channel_id = get_channel_id
    saved = (b"d1", ["bad"], {"followers": True})

    _, calls = _watch(
        monkeypatch, miner, ["old"], [saved, saved], mine={"followers": False}
    )

    assert _names(miner) == ["old"]
    assert miner.streamers[0] is old
    assert old.from_followers is True
    assert old.explicitly_configured is False
    assert calls == [("add", ["bad"]), ("remove", ["old"]), ("add", ["bad"])]


def test_a_websocket_whose_thread_fails_to_start_leaves_the_pool(monkeypatch):
    # The real pool: the thread of the websocket a topic needs fails to
    # start. The socket isn't kept, so the retry opens and starts a new one
    # instead of queueing the topic on a socket that never connects (#635).
    from TwitchChannelPointsMiner.classes.WebSocketsPool import WebSocketsPool

    pool = WebSocketsPool(
        SimpleNamespace(twitch_login=SimpleNamespace(get_auth_token=lambda: "t")),
        [],
        {},
    )
    started = []

    def start(self, index):
        started.append(self.ws[index])
        if len(started) == 1:
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(WebSocketsPool, "_WebSocketsPool__start", start)
    bad = Streamer("bad")
    bad.channel_id = "id-bad"
    topic = PubsubTopic("video-playback-by-id", streamer=bad)

    with pytest.raises(RuntimeError, match="can't start new thread"):
        pool.submit(topic)

    assert list(pool.ws) == []

    pool.submit(PubsubTopic("video-playback-by-id", streamer=bad))

    assert len(started) == 2
    assert list(pool.ws) == [started[1]]
    assert [str(queued) for queued in started[1].topics] == [
        "video-playback-by-id.id-bad"
    ]


def test_a_retry_subscribes_a_channel_on_a_started_websocket(monkeypatch):
    # The real pool under the real addition: the first websocket's thread
    # fails to start while "bad" is subscribed. The retry of the same
    # addition queues its topics on a socket whose thread did start.
    from TwitchChannelPointsMiner.classes.WebSocketsPool import WebSocketsPool

    miner = _real_miner(monkeypatch)
    pool = miner.ws_pool = WebSocketsPool(miner.twitch, miner.streamers, {})
    started = []

    def start(self, index):
        if not started:
            started.append(None)
            raise RuntimeError("can't start new thread")
        started.append(self.ws[index])

    monkeypatch.setattr(WebSocketsPool, "_WebSocketsPool__start", start)

    with pytest.raises(RuntimeError, match="can't start new thread"):
        miner.add_streamers([Streamer("bad")])
    # What the watcher does on the next poll.
    miner.add_streamers([Streamer("bad")])
    miner.finish_loading({"bad"})

    assert _names(miner) == ["bad"]
    assert list(pool.ws) == started[1:]
    assert "video-playback-by-id.id-bad" in [str(topic) for topic in started[1].topics]


def test_a_retry_starts_the_drops_worker_an_earlier_addition_could_not(
    monkeypatch, caplog
):
    # The first Drops channel is added while no campaign sync worker runs;
    # the worker's thread fails to start once. The retry of the same file
    # starts it, and the reload then goes through.
    from TwitchChannelPointsMiner.classes.Settings import Settings
    from tests.test_source_switch_reload import miner_module

    miner = _real_miner(monkeypatch)
    miner.sync_campaigns_thread = None
    monkeypatch.setattr(Settings.streamer_settings, "claim_drops", True)
    started = []

    class FakeThread:
        def __init__(self, target=None, args=(), name=None, **_kwargs):
            self.name = name

        def start(self):
            started.append(self)
            if len(started) == 1:
                raise RuntimeError("can't start new thread")

        def is_alive(self):
            return True

    monkeypatch.setattr(miner_module.threading, "Thread", FakeThread)

    with caplog.at_level(logging.INFO, logger=runner.logger.name):
        loads, calls = _watch(monkeypatch, miner, [], [(b"d1", ["drops"])] * 4)

    assert _reload_errors(caplog) == [
        "Unable to reload configuration: can't start new thread"
    ]
    assert loads == [b"d1", b"d1"]
    assert _names(miner) == ["drops"]
    assert len(started) == 2
    assert miner.sync_campaigns_thread is started[1]


def _failing_worker_thread(monkeypatch, failures):
    """Threads whose start raises for the first `failures` started. Returns
    the threads started, those that raised included."""
    from tests.test_source_switch_reload import miner_module

    started = []

    class FakeThread:
        def __init__(self, target=None, args=(), name=None, **_kwargs):
            self.name = name

        def start(self):
            started.append(self)
            if len(started) <= failures:
                raise RuntimeError("can't start new thread")

        def is_alive(self):
            return True

    monkeypatch.setattr(miner_module.threading, "Thread", FakeThread)
    return started


def _worker_warnings(caplog):
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING
        and "Unable to start the Drops campaign sync" in record.getMessage()
    ]


def test_a_failed_worker_start_does_not_replace_the_loading_error(monkeypatch, caplog):
    # "good" claims Drops and is tracked, "bad" then fails to load, and the
    # campaign sync worker "good" needs fails to start: the loading error is
    # the one raised, and the worker's is logged (#630).
    from TwitchChannelPointsMiner.classes.Settings import Settings

    miner = _real_miner(monkeypatch)
    miner.sync_campaigns_thread = None
    monkeypatch.setattr(Settings.streamer_settings, "claim_drops", True)
    _fail_online_check(miner)
    started = _failing_worker_thread(monkeypatch, failures=1)

    with caplog.at_level(logging.WARNING):
        with pytest.raises(RuntimeError, match="Twitch is down"):
            miner.add_streamers([Streamer("good"), Streamer("bad")])

    assert [thread.name for thread in started] == ["Sync campaigns/inventory"]
    assert _names(miner) == ["good"]
    assert miner.sync_campaigns_thread is None
    assert _worker_warnings(caplog) == [
        "Unable to start the Drops campaign sync for added channels: "
        "RuntimeError: can't start new thread"
    ]


def test_a_failed_worker_start_alone_is_raised(monkeypatch, caplog):
    # Every channel loaded: the worker's error is the only one, and the
    # watcher needs it raised to try again.
    from TwitchChannelPointsMiner.classes.Settings import Settings

    miner = _real_miner(monkeypatch)
    miner.sync_campaigns_thread = None
    monkeypatch.setattr(Settings.streamer_settings, "claim_drops", True)
    started = _failing_worker_thread(monkeypatch, failures=1)

    with caplog.at_level(logging.WARNING):
        with pytest.raises(RuntimeError, match="can't start new thread"):
            miner.add_streamers([Streamer("good")])

    assert len(started) == 1
    assert _names(miner) == ["good"]
    assert miner.sync_campaigns_thread is None
    assert _worker_warnings(caplog) == []


def test_the_watcher_reports_the_loading_error_and_retries_the_worker(
    monkeypatch, caplog
):
    # Both fail on the first poll: the reload error names what kept "bad"
    # from loading. The next poll starts the worker although "bad" still
    # fails.
    from TwitchChannelPointsMiner.classes.Settings import Settings

    miner = _real_miner(monkeypatch)
    miner.sync_campaigns_thread = None
    monkeypatch.setattr(Settings.streamer_settings, "claim_drops", True)
    _fail_online_check(miner)
    started = _failing_worker_thread(monkeypatch, failures=1)

    with caplog.at_level(logging.WARNING):
        # The third poll finds the miner stopped, which refuses the addition.
        _watch(monkeypatch, miner, [], [(b"d1", ["good", "bad"])] * 3)

    assert _reload_errors(caplog)[:2] == [
        "Unable to reload configuration: Twitch is down",
        "Unable to reload configuration: Twitch is down",
    ]
    assert len(_worker_warnings(caplog)) == 1
    assert _names(miner) == ["good"]
    assert len(started) == 2
    assert miner.sync_campaigns_thread is started[1]


def test_saves_after_an_addition_report_no_settings_change(monkeypatch, caplog):
    # Loading "good" fills in its settings' defaults. Neither the retry of a
    # failed addition nor a later save that leaves "good" as it is reports a
    # change that needs a restart.
    miner = _real_miner(monkeypatch, fail_for={"bad"})

    with caplog.at_level(logging.WARNING, logger=runner.logger.name):
        _watch(
            monkeypatch,
            miner,
            [],
            [(b"d1", ["good", "bad"]), (b"d1", ["good", "bad"])]
            + [(b"d2", ["good", "bad", "other"])] * 2,
        )

    assert _names(miner) == ["good", "bad", "other"]
    assert not [
        record
        for record in caplog.records
        if "require a restart" in record.getMessage()
    ]


def test_add_streamers_loads_from_a_one_shot_iterator(monkeypatch):
    miner = _real_miner(monkeypatch)

    miner.add_streamers(iter([Streamer("one"), Streamer("two")]))

    assert _names(miner) == ["one", "two"]
    _assert_consistent(miner)


def test_an_entry_a_failed_addition_never_reached_loads_without_a_warning(
    monkeypatch, caplog
):
    # d1 lists "bad" then "later"; "bad" fails first, so "later" isn't
    # loaded. d2 drops "bad" and changes "later"'s settings: "later" loads
    # with them, and no restart is asked for.
    from TwitchChannelPointsMiner.classes.entities.Streamer import StreamerSettings

    miner = _real_miner(monkeypatch)

    def get_channel_id(username):
        if username == "bad":
            raise RuntimeError("Twitch is down")
        return "id-" + username

    miner.twitch.get_channel_id = get_channel_id

    def config(streamers, raid):
        loaded = _config([])
        loaded.STREAMERS = [
            Streamer(name, settings=StreamerSettings(follow_raid=raid))
            for name in streamers
        ]
        return loaded

    files = [
        (b"d1", config(["bad", "later"], False)),
        (b"d2", config(["later"], True)),
        (b"d2", config(["later"], True)),
        (b"d2", config(["later"], True)),
    ]
    initial = _config([])
    initial.__loaded_digest__ = b"d0"
    tick = [0]

    def sleep(_interval):
        tick[0] += 1
        if tick[0] >= len(files):
            miner.running = False

    monkeypatch.setattr(runner.time, "sleep", sleep)
    monkeypatch.setattr(runner, "_config_digest", lambda _path: files[tick[0] - 1][0])
    monkeypatch.setattr(runner, "_load_config", lambda _path: files[tick[0] - 1][1])
    with caplog.at_level(logging.WARNING, logger=runner.logger.name):
        runner._watch_config("config.py", miner, initial, 1)

    assert _names(miner) == ["later"]
    assert miner.streamers[0].settings.follow_raid is True
    assert not [
        record
        for record in caplog.records
        if "require a restart" in record.getMessage()
    ]


def test_a_followed_channel_whose_addition_failed_is_finished_once_it_leaves(
    monkeypatch,
):
    # The save lists "drops" and turns Followers on (which follows it). It is
    # tracked, but the campaign sync worker fails to start; Followers then
    # adopts it. The next save takes it out of STREAMERS: Followers keeps it,
    # and the worker its addition couldn't start is started then.
    from TwitchChannelPointsMiner.classes.Settings import Settings
    from tests.test_source_switch_reload import miner_module

    twitch = _followers_twitch(followed=("drops",))
    miner = _miner(twitch, [])
    miner.streamers = CopyOnWriteList([])
    miner.original_streamers = CopyOnWriteList([])
    miner.badge_drop_blacklist = set()
    miner.sync_campaigns_thread = None
    monkeypatch.setattr(journal, "JOURNAL", journal.Journal())
    miner.ws_pool = _Pool(miner)
    monkeypatch.setattr(Settings.streamer_settings, "claim_drops", True)
    started = []

    class FakeThread:
        def __init__(self, target=None, args=(), name=None, **_kwargs):
            self.name = name

        def start(self):
            started.append(self)
            if len(started) == 1:
                raise RuntimeError("can't start new thread")

        def is_alive(self):
            return True

    monkeypatch.setattr(miner_module.threading, "Thread", FakeThread)
    listed = (b"d1", ["drops"], {"followers": True})
    left = (b"d2", [], {"followers": True})

    _, calls = _watch(
        monkeypatch, miner, [], [listed, left, left], mine={"followers": False}
    )

    drops = miner.streamers[0]
    assert _names(miner) == ["drops"]
    assert drops.from_followers is True
    assert drops.explicitly_configured is False
    assert calls == [("add", ["drops"]), ("remove", ["drops"])]
    assert len(started) == 2
    assert miner.sync_campaigns_thread is started[1]


def test_a_failed_addition_followers_took_over_still_gets_its_drops_worker(
    monkeypatch,
):
    # The save lists "drops" and turns Followers on (which follows it). Its
    # addition fails before it is tracked; Followers loads it, and the
    # campaign sync worker fails to start there. The next poll lists it
    # again: it is marked configured and the worker is started.
    from TwitchChannelPointsMiner.classes.Settings import Settings
    from tests.test_source_switch_reload import miner_module

    twitch = _followers_twitch(followed=("drops",))
    miner = _miner(twitch, [])
    miner.streamers = CopyOnWriteList([])
    miner.original_streamers = CopyOnWriteList([])
    miner.badge_drop_blacklist = set()
    miner.sync_campaigns_thread = None
    monkeypatch.setattr(journal, "JOURNAL", journal.Journal())
    miner.ws_pool = _Pool(miner)
    monkeypatch.setattr(Settings.streamer_settings, "claim_drops", True)
    lookups = []

    def get_channel_id(username):
        lookups.append(username)
        if len(lookups) == 1:
            raise RuntimeError("Twitch is down")
        return "id-" + username

    twitch.get_channel_id = get_channel_id
    started = []

    class FakeThread:
        def __init__(self, target=None, args=(), name=None, **_kwargs):
            self.name = name

        def start(self):
            started.append(self)
            if len(started) == 1:
                raise RuntimeError("can't start new thread")

        def is_alive(self):
            return True

    monkeypatch.setattr(miner_module.threading, "Thread", FakeThread)
    listed = (b"d1", ["drops"], {"followers": True})

    _watch(monkeypatch, miner, [], [listed] * 4, mine={"followers": False})

    assert _names(miner) == ["drops"]
    assert miner.streamers[0].explicitly_configured is True
    assert miner.sync_campaigns_thread is started[-1]
    assert len(started) == 2


def test_a_settings_change_to_a_loaded_member_of_a_failed_batch_warns(
    monkeypatch, caplog
):
    # d1 adds "good" (raids off) and "bad", which fails. Before the retry,
    # d2 turns raids on for "good": it is loaded already, so the change
    # needs a restart and the watcher says so.
    from TwitchChannelPointsMiner.classes.entities.Streamer import StreamerSettings

    miner = _real_miner(monkeypatch)

    def get_channel_id(username):
        if username == "bad":
            raise RuntimeError("Twitch is down")
        return "id-" + username

    miner.twitch.get_channel_id = get_channel_id

    def config(raid):
        loaded = _config([])
        loaded.STREAMERS = [
            Streamer("good", settings=StreamerSettings(follow_raid=raid)),
            Streamer("bad"),
        ]
        return loaded

    files = [(b"d1", config(False)), (b"d2", config(True)), (b"d2", config(True))]
    initial = _config([])
    initial.__loaded_digest__ = b"d0"
    tick = [0]

    def sleep(_interval):
        tick[0] += 1
        if tick[0] >= len(files):
            miner.running = False

    monkeypatch.setattr(runner.time, "sleep", sleep)
    monkeypatch.setattr(runner, "_config_digest", lambda _path: files[tick[0] - 1][0])
    monkeypatch.setattr(runner, "_load_config", lambda _path: files[tick[0] - 1][1])
    with caplog.at_level(logging.WARNING, logger=runner.logger.name):
        runner._watch_config("config.py", miner, initial, 1)

    assert miner.streamers[0].settings.follow_raid is False
    assert [
        record
        for record in caplog.records
        if "require a restart" in record.getMessage()
    ]


def test_a_tracked_channel_is_finished_while_another_entry_keeps_failing(
    monkeypatch,
):
    # "good" is tracked, then its subscription fails once. "bad" fails its
    # lookup on every poll. The next poll still finishes "good".
    miner = _real_miner(monkeypatch, fail_for={"good"})

    def get_channel_id(username):
        if username == "bad":
            raise RuntimeError("Twitch is down")
        return "id-" + username

    miner.twitch.get_channel_id = get_channel_id

    _watch(monkeypatch, miner, [], [(b"d1", ["good", "bad"])] * 3)

    assert _names(miner) == ["good"]
    assert miner.ws_pool.tracked_at_failure == {"good": True}
    _assert_consistent(miner)


def test_a_failed_addition_is_logged_when_the_follow_list_then_raises(
    monkeypatch, caplog
):
    # d1 adds "good" and "bad" and turns Followers on. "bad"'s lookup fails
    # after "good" loaded; the follow list, which runs next, raises too and
    # ends the pass. Both errors are logged, once each; the retry of the
    # same file then goes through.
    miner = _real_miner(monkeypatch)
    lookups = []

    def get_channel_id(username):
        lookups.append(username)
        if username == "bad" and lookups.count("bad") == 1:
            raise RuntimeError("lookup failed")
        return "id-" + username

    miner.twitch.get_channel_id = get_channel_id
    refresh = TwitchChannelPointsMiner.refresh_followers
    refreshes = []

    def refresh_followers(self, mine_config, reload=False):
        refreshes.append(reload)
        if len(refreshes) == 1:
            raise RuntimeError("Followers down")
        return refresh(self, mine_config, reload=reload)

    monkeypatch.setattr(
        TwitchChannelPointsMiner, "refresh_followers", refresh_followers
    )
    saved = (b"d1", ["good", "bad"], {"followers": True})

    with caplog.at_level(logging.ERROR, logger=runner.logger.name):
        loads, calls = _watch(
            monkeypatch, miner, [], [saved] * 4, mine={"followers": False}
        )

    # The first pass failed in both steps; the second went through.
    assert lookups.count("bad") == 2
    assert len(refreshes) == 2
    assert loads == [b"d1", b"d1"]
    assert calls == [("add", ["good", "bad"]), ("add", ["good", "bad"])]
    assert _reload_errors(caplog) == [
        "Unable to reload configuration: lookup failed",
        "Unable to reload configuration: Followers down",
    ]
    assert _names(miner) == ["good", "bad"]
    _assert_consistent(miner)


def test_a_failed_finish_loading_is_logged_with_the_failed_addition(
    monkeypatch, caplog
):
    # d1 adds "good" and "bad"; "bad"'s lookup fails after "good" loaded.
    # The retry's addition fails on "bad" again, and finishing the loading
    # of the entries the first one failed on raises too: both are logged,
    # once each. The third poll loads "bad" and finishes both.
    miner = _real_miner(monkeypatch)
    lookups = []

    def get_channel_id(username):
        if username == "bad":
            lookups.append(username)
            if len(lookups) <= 2:
                raise RuntimeError(f"lookup {len(lookups)} failed")
        return "id-" + username

    miner.twitch.get_channel_id = get_channel_id
    finish = TwitchChannelPointsMiner.finish_loading
    finished = []

    def finish_loading(self, usernames):
        finished.append(sorted(usernames))
        if len(finished) == 1:
            raise RuntimeError("finish failed")
        return finish(self, usernames)

    monkeypatch.setattr(TwitchChannelPointsMiner, "finish_loading", finish_loading)

    with caplog.at_level(logging.ERROR, logger=runner.logger.name):
        loads, calls = _watch(monkeypatch, miner, [], [(b"d1", ["good", "bad"])] * 5)

    # The second pass failed in both steps; the third went through.
    assert len(lookups) == 3
    assert finished == [["bad", "good"], ["bad", "good"]]
    assert loads == [b"d1", b"d1", b"d1"]
    assert calls == [("add", ["good", "bad"])] * 3
    assert _reload_errors(caplog) == [
        "Unable to reload configuration: lookup 1 failed",
        "Unable to reload configuration: lookup 2 failed",
        "Unable to reload configuration: finish failed",
    ]
    assert _names(miner) == ["good", "bad"]
    _assert_consistent(miner)
