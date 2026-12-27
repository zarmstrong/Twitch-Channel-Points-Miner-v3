"""A discovered channel whose loading raised is finished by the next check (#658).

Category, wildcard and badge discovery track a channel first, then record its
daily-report baseline and subscribe to its PubSub topics. When one of those
steps raises, the channel stays tracked, and the next check, which finds it
already tracked, must do what is missing instead of leaving it without (for
example) its stream-up and stream-down messages.

A channel whose loading raises before it is tracked is undone instead (#670):
its chat, which the online check may have joined, is stopped, and the next
check builds it from the start.
"""

import importlib
import logging
import threading
from types import SimpleNamespace

import pytest

from tests.test_source_switch_reload import (
    _badge_miner,
    _category,
    _drive_saves,
    _miner,
    _names,
    _switching_twitch,
)
from TwitchChannelPointsMiner.classes.CopyOnWriteList import CopyOnWriteList
from TwitchChannelPointsMiner.classes.Exceptions import CategoryLookupFailedException
from TwitchChannelPointsMiner.classes.Settings import Settings
from TwitchChannelPointsMiner.classes.TwitchWebSocket import TwitchWebSocket
from TwitchChannelPointsMiner.classes.WebSocketsPool import WebSocketsPool
from TwitchChannelPointsMiner.TwitchChannelPointsMiner import TwitchChannelPointsMiner

# The package exports the class under the module's name.
pool_module = importlib.import_module("TwitchChannelPointsMiner.classes.WebSocketsPool")

CONFIGS = {
    "category": {"categories": ["game"], "wildcard_categories": False},
    "wildcard": {"categories": [], "wildcard_categories": True},
}
CHANNEL_TOPICS = (
    "video-playback-by-id",
    "raid",
    "predictions-channel-v1",
    "community-moments-channel-v1",
    "community-points-channel-v1",
)
USER_TOPIC = "user-drop-events.viewer-1"

every_path = pytest.mark.parametrize("path", ["category", "wildcard", "badge"])
category_paths = pytest.mark.parametrize("path", ["category", "wildcard"])


class _Pool(WebSocketsPool):
    """The production pool over sockets that never connect: `listened` has
    every LISTEN sent. A submit raises, before it reaches the pool, while
    `failing` has the topic's name."""

    def __init__(self, twitch, streamers):
        super().__init__(twitch, streamers, {})
        self.failing = set()
        self.listened = []
        self.refused = []

    def submit(self, topic):
        if str(topic) in self.failing:
            self.refused.append(str(topic))
            raise RuntimeError(f"no thread for {topic}")
        super().submit(topic)

    def held(self):
        return sorted(str(topic) for websocket in self.ws for topic in websocket.topics)


@pytest.fixture(autouse=True)
def offline_sockets(monkeypatch):
    def start(pool, index):
        pool.ws[index].is_opened = True

    monkeypatch.setattr(WebSocketsPool, "_WebSocketsPool__start", start)
    monkeypatch.setattr(
        TwitchWebSocket,
        "listen",
        lambda self, topic, auth_token=None: self.parent_pool.listened.append(
            str(topic)
        ),
    )


def _discovering(path, live, worker=True):
    """A miner whose `path` discovery finds the channels in `live`, with every
    subscription switched on, and a function that runs one check."""
    if path == "badge":
        miner = _badge_miner(True)
        twitch = miner.twitch
        twitch.get_live_streamers_for_category = lambda selector, **kwargs: (
            [] if kwargs.get("restricted_campaigns") else list(live)
        )
        check = miner._TwitchChannelPointsMiner__auto_mine_badge_campaigns
    else:
        twitch = _switching_twitch()
        twitch.get_live_streamers_for_category = lambda *args, **kwargs: list(live)
        miner = _miner(twitch)

        def check():
            miner.refresh_categories(CONFIGS[path])

    twitch.sync_campaigns = lambda streamers: None
    miner.streamers = CopyOnWriteList()
    miner.original_streamers = CopyOnWriteList()
    miner.ws_pool = _Pool(twitch, miner.streamers)
    if not worker:
        miner.sync_campaigns_thread = None
    for name in (
        "follow_raid",
        "make_predictions",
        "claim_moments",
        "community_goals",
        "claim_drops",
    ):
        setattr(Settings.streamer_settings, name, True)
    return miner, check


def _topics(*usernames):
    return sorted(
        [f"{topic}.id-{name}" for name in usernames for topic in CHANNEL_TOPICS]
        + [USER_TOPIC]
    )


def _run(path, check, message=None):
    """One check. A category refresh raises the first error (`message`); a
    badge check logs it."""
    if message is None or path == "badge":
        check()
    else:
        with pytest.raises(RuntimeError) as raised:
            check()
        assert str(raised.value) == message


def _join_worker(miner):
    worker = miner.sync_campaigns_thread
    assert worker is not None
    worker.join(timeout=5)
    assert not worker.is_alive()


def _warnings(caplog):
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING
    ]


def _reload_errors(caplog):
    prefix = "Unable to reload configuration: "
    return [
        record.getMessage()[len(prefix) :]
        for record in caplog.records
        if record.getMessage().startswith(prefix)
    ]


@every_path
@pytest.mark.parametrize(
    "failing", [f"{topic}.id-one" for topic in CHANNEL_TOPICS] + [USER_TOPIC]
)
def test_the_next_check_finishes_a_channel_whose_subscription_raised(path, failing):
    miner, check = _discovering(path, ["one"])
    miner.ws_pool.failing = {failing}

    _run(path, check, f"no thread for {failing}")

    (one,) = miner.streamers
    assert failing not in miner.ws_pool.held()

    miner.ws_pool.failing = set()
    check()

    assert list(miner.streamers) == [one]
    assert len(miner.original_streamers) == 1
    assert miner.ws_pool.held() == _topics("one")
    assert sorted(miner.ws_pool.listened) == _topics("one")


@every_path
def test_a_complete_channel_is_not_subscribed_again(path):
    miner, check = _discovering(path, ["one", "two"])
    check()
    streamers = list(miner.streamers)
    listened = list(miner.ws_pool.listened)
    assert sorted(listened) == _topics("one", "two")

    check()
    check()

    assert list(miner.streamers) == streamers
    assert miner.ws_pool.listened == listened


@every_path
def test_a_check_during_a_reconnect_subscribes_nothing_twice(path, monkeypatch):
    # The connection is lost: its replacement holds the topics before it is
    # open, and the reconnect replays them once it is. A check in between
    # leaves them to that replay.
    miner, check = _discovering(path, ["one", "two"])
    check()
    pool = miner.ws_pool
    (lost,) = pool.ws
    lost.close = lambda: None
    pool.listened.clear()
    monkeypatch.setattr(
        WebSocketsPool, "_WebSocketsPool__start", lambda pool, index: None
    )
    sleeps = []

    def sleep(_seconds):
        sleeps.append(True)
        if len(sleeps) != 2:
            return
        # Between the replacement and the replay.
        (replacement,) = pool.ws
        assert replacement is not lost and replacement.is_opened is False
        check()
        # What on_open does.
        replacement.is_opened = True
        pending = list(replacement.pending_topics)
        replacement.pending_topics.clear()
        for topic in pending:
            pool._WebSocketsPool__listen(replacement, topic)

    monkeypatch.setattr(pool_module, "time", SimpleNamespace(sleep=sleep))
    monkeypatch.setattr(pool_module, "internet_connection_available", lambda: True)

    WebSocketsPool.handle_reconnection(lost)

    assert len(sleeps) == 2
    assert pool.held() == _topics("one", "two")
    assert sorted(pool.listened) == _topics("one", "two")


@every_path
def test_a_check_keeps_the_daily_report_baseline(path):
    miner, check = _discovering(path, ["one"])
    Settings.logger.daily_report = True
    miner.daily_report_lock = threading.Lock()
    miner.daily_report_streamers = {}
    miner.daily_report_retired_streamers = {}
    miner.daily_report_state_dirty = False
    miner.twitch.load_channel_points_context = lambda streamer: setattr(
        streamer, "channel_points", 100
    )
    check()
    assert miner.daily_report_streamers == {"one": 100}

    miner.streamers[0].channel_points = 150
    check()

    assert miner.daily_report_streamers == {"one": 100}
    assert miner.daily_report_retired_streamers == {}


@category_paths
def test_one_failing_channel_does_not_abandon_the_refresh(path, caplog):
    # "one" and "three" fail once they are tracked. The other channels are
    # added, the stale one is retired, the worker starts, and only then is
    # the first error raised.
    names = ["one", "two", "three", "four"]
    miner, check = _discovering(path, names, worker=False)
    stale = _category("stale")
    stale.channel_id = "id-stale"
    stale.from_wildcard_category = path == "wildcard"
    miner.streamers.append(stale)
    miner.original_streamers.append(5)
    miner.ws_pool.failing = {"raid.id-one", "video-playback-by-id.id-three"}

    _run(path, check, "no thread for raid.id-one")

    assert _names(miner) == names
    assert len(miner.original_streamers) == 4
    _join_worker(miner)
    first, second = _warnings(caplog)
    assert "one" in first and "no thread for raid.id-one" in first
    assert "three" in second and "video-playback-by-id.id-three" in second

    miner.ws_pool.failing = set()
    check()

    assert _names(miner) == names
    assert miner.ws_pool.held() == _topics(*names)
    listened = [topic for topic in miner.ws_pool.listened if "stale" not in topic]
    assert sorted(listened) == _topics(*names)


@category_paths
def test_a_channel_that_does_not_load_keeps_the_ones_it_would_replace(path):
    # An error before the channel is tracked ends the refresh at once, so
    # nothing is retired for a replacement that isn't there. The next refresh
    # loads it, retires the channel it replaces and starts the worker for the
    # one the first refresh had already added.
    miner, check = _discovering(path, ["one", "two"], worker=False)
    old = _category("old")
    old.from_wildcard_category = path == "wildcard"
    old.settings.claim_drops = False
    miner.streamers.append(old)
    miner.original_streamers.append(5)
    get_channel_id = miner.twitch.get_channel_id

    def failing_channel_id(username):
        if username == "two":
            raise RuntimeError("no ID for two")
        return get_channel_id(username)

    miner.twitch.get_channel_id = failing_channel_id
    _run(path, check, "no ID for two")

    assert _names(miner) == ["old", "one"]
    assert miner.streamers[0] is old

    miner.twitch.get_channel_id = get_channel_id
    check()

    assert _names(miner) == ["one", "two"]
    assert miner.ws_pool.held() == _topics("one", "two")
    _join_worker(miner)


@category_paths
def test_the_worker_starts_for_a_channel_whose_report_step_raised(path, monkeypatch):
    # The step right after the channel is tracked: it counts as added, or no
    # later refresh would find one to add and start the worker.
    miner, check = _discovering(path, ["one"], worker=False)
    calls = []

    def record(self, streamers):
        calls.append([streamer.username for streamer in streamers])
        if len(calls) == 1:
            raise RuntimeError("report failed")

    monkeypatch.setattr(
        TwitchChannelPointsMiner, "_record_daily_report_streamers", record
    )

    _run(path, check, "report failed")

    assert _names(miner) == ["one"]
    _join_worker(miner)
    check()
    assert miner.ws_pool.held() == _topics("one")
    assert ["one"] in calls[1:]


@category_paths
def test_the_next_refresh_starts_a_worker_that_failed_to_start(path, monkeypatch):
    miner, check = _discovering(path, ["one"], worker=False)
    name = "_TwitchChannelPointsMiner__start_campaign_sync_worker"
    start = getattr(TwitchChannelPointsMiner, name)

    def failing_start(self):
        raise RuntimeError("no thread left")

    with monkeypatch.context() as patched:
        patched.setattr(TwitchChannelPointsMiner, name, failing_start)
        _run(path, check, "no thread left")
    assert getattr(TwitchChannelPointsMiner, name) is start
    assert miner.sync_campaigns_thread is None

    check()

    _join_worker(miner)


@every_path
def test_a_channel_that_keeps_failing_does_not_stop_the_others(path, caplog):
    live = ["one", "two"]
    miner, check = _discovering(path, live)
    failing = "video-playback-by-id.id-one"
    miner.ws_pool.failing = {failing}
    _run(path, check, f"no thread for {failing}")

    live.append("three")
    _run(path, check, f"no thread for {failing}")
    _run(path, check, f"no thread for {failing}")

    assert _names(miner) == ["one", "two", "three"]
    held = miner.ws_pool.held()
    assert [topic for topic in held if topic.endswith("id-one")] == []
    assert held == _topics("two", "three")
    # Tried once per check, and logged each time.
    assert miner.ws_pool.refused == [failing] * 3
    warnings = _warnings(caplog)
    assert len(warnings) == 3
    assert all("one" in line and failing in line for line in warnings)


def test_a_wildcard_channel_is_finished_while_the_wildcard_pass_stands_down():
    # The preferred pass finds a channel, so the wildcard pass doesn't look
    # and its channel is kept without being found again.
    miner, check = _discovering("wildcard", ["wild"])
    miner.ws_pool.failing = {"video-playback-by-id.id-wild"}
    _run("wildcard", check, "no thread for video-playback-by-id.id-wild")
    miner.ws_pool.failing = set()

    miner.twitch.get_live_streamers_for_category = lambda *args, **kwargs: ["one"]
    miner.refresh_categories({"categories": ["game"], "wildcard_categories": True})

    assert len(miner.twitch.wildcard_calls) == 1
    assert sorted(_names(miner)) == ["one", "wild"]
    assert miner.ws_pool.held() == _topics("one", "wild")


@pytest.mark.parametrize("path", ["category", "badge"])
def test_a_channel_kept_through_a_failed_lookup_is_finished(path):
    miner, check = _discovering(path, ["one"])
    miner.ws_pool.failing = {"raid.id-one"}
    _run(path, check, "no thread for raid.id-one")
    miner.ws_pool.failing = set()

    def failed_lookup(*args, **kwargs):
        raise CategoryLookupFailedException("lookup failed")

    miner.twitch.get_live_streamers_for_category = failed_lookup
    check()

    assert _names(miner) == ["one"]
    assert miner.ws_pool.held() == _topics("one")


@every_path
@pytest.mark.parametrize("keeper", ["explicitly_configured", "from_followers"])
def test_a_channel_handed_to_another_source_unfinished_is_still_finished(path, keeper):
    # Another source has the channel too, so it stays when it leaves its
    # category, and no longer counts as discovered. The step still raises in
    # that check: the one after it tries again.
    live = ["one", "two"]
    miner, check = _discovering(path, live, worker=False)
    message = "no thread for raid.id-one"
    miner.ws_pool.failing = {"raid.id-one"}
    _run(path, check, message)
    one = miner.streamers[0]
    setattr(one, keeper, True)

    live.remove("one")
    _run(path, check, message)
    assert _names(miner) == ["one", "two"]
    assert one.from_category is False

    miner.ws_pool.failing = set()
    check()

    assert list(miner.streamers)[0] is one
    assert miner.ws_pool.held() == _topics("one", "two")
    assert sorted(miner.ws_pool.listened) == _topics("one", "two")


@every_path
def test_an_unfinished_channel_the_check_retires_keeps_no_topic(path):
    live = ["one", "two"]
    miner, check = _discovering(path, live)
    miner.ws_pool.failing = {"raid.id-one"}
    _run(path, check, "no thread for raid.id-one")

    live.remove("one")
    miner.ws_pool.failing = set()
    check()

    assert _names(miner) == ["two"]
    assert miner.ws_pool.held() == _topics("two")


def test_a_badge_channel_is_finished_while_the_badge_inventory_is_down():
    # The check then returns before it looks for channels.
    miner, check = _discovering("badge", ["one"])
    miner.ws_pool.failing = {"raid.id-one"}
    check()
    miner.ws_pool.failing = set()

    miner.twitch.get_earned_badge_names = lambda refresh=False: None
    check()

    assert miner.ws_pool.held() == _topics("one")


def test_turning_badges_off_finishes_a_channel_another_source_keeps(
    monkeypatch, caplog
):
    # No badge check runs any more, and there is no category to refresh. The
    # step still raises when the save is applied and on the retry after it:
    # the watcher goes on until the channel is finished, then goes quiet.
    from tests.test_runner import _blacklist_config

    miner, check = _discovering("badge", ["one", "two"])
    failing = "raid.id-one"
    miner.ws_pool.failing = {failing}
    check()
    one = miner.streamers[0]
    one.explicitly_configured = True
    applied = []
    refresh = TwitchChannelPointsMiner.refresh_badge_drops

    def recorded(self, mine_config, check=False):
        applied.append(mine_config["auto_mine_badge_drops"])
        if len(applied) == 3:
            self.ws_pool.failing = set()
        return refresh(self, mine_config, check=check)

    monkeypatch.setattr(TwitchChannelPointsMiner, "refresh_badge_drops", recorded)
    saved = _blacklist_config([], ("one",), auto_mine_badge_drops=False)

    with caplog.at_level("ERROR"):
        _drive_saves(
            monkeypatch,
            miner,
            _blacklist_config([], ("one",), auto_mine_badge_drops=True),
            [(b"saved", saved)] * 6,
        )

    assert applied == [False] * 3
    assert list(miner.streamers) == [one]
    assert one.from_badge_campaign is False
    assert miner.ws_pool.held() == _topics("one")
    assert _reload_errors(caplog) == [f"no thread for {failing}"] * 2


def test_an_unfinished_channel_does_not_block_the_save_that_retires_it(
    monkeypatch, caplog
):
    # One save turns Badge campaigns and Categories off while a category
    # channel's subscription keeps failing: both are applied. Badges come
    # first, so an error raised there would keep Categories on.
    from tests.test_runner import _blacklist_config

    miner, check = _discovering("category", ["one"])
    miner.auto_mine_badge_drops = True
    failing = "raid.id-one"
    miner.ws_pool.failing = {failing}
    _run("category", check, f"no thread for {failing}")
    on = {"categories": ["game"], "auto_mine_badge_drops": True}
    off = {"categories": [], "auto_mine_badge_drops": False}

    with caplog.at_level("ERROR"):
        _drive_saves(
            monkeypatch,
            miner,
            _blacklist_config([], (), **on),
            [(b"saved", _blacklist_config([], (), **off))] * 5,
        )

    assert miner.auto_mine_badge_drops is False
    assert _names(miner) == []
    assert miner.ws_pool.held() == []
    # The badge step and the category refresh each tried the channel once
    # more before it was retired; the retry of the save had none left to try.
    assert _reload_errors(caplog) == [f"no thread for {failing}"] * 2


@category_paths
def test_the_worker_starts_while_another_channel_never_loads(path):
    # Each refresh ends at "two", also the one that tracked "one".
    miner, check = _discovering(path, ["one", "two"], worker=False)
    get_channel_id = miner.twitch.get_channel_id

    def failing_channel_id(username):
        if username == "two":
            raise RuntimeError("no ID for two")
        return get_channel_id(username)

    miner.twitch.get_channel_id = failing_channel_id
    _run(path, check, "no ID for two")
    assert _names(miner) == ["one"]

    _run(path, check, "no ID for two")

    _join_worker(miner)


@category_paths
def test_a_channel_is_finished_while_another_one_never_loads(path):
    # An error before a channel is tracked ends each refresh early.
    live = ["one"]
    miner, check = _discovering(path, live)
    miner.ws_pool.failing = {"raid.id-one"}
    _run(path, check, "no thread for raid.id-one")
    miner.ws_pool.failing = set()

    live.append("two")

    def no_channel_id(username):
        raise RuntimeError(f"no ID for {username}")

    miner.twitch.get_channel_id = no_channel_id
    _run(path, check, "no ID for two")

    assert _names(miner) == ["one"]
    assert miner.ws_pool.held() == _topics("one")


@category_paths
def test_the_watcher_retries_the_save_until_the_channel_is_finished(
    monkeypatch, caplog, path
):
    # The retry of the same file finishes the channel, and the polls after
    # it refresh nothing.
    from tests.test_runner import _blacklist_config

    miner, _check = _discovering(path, ["one", "two"], worker=False)
    miner.ws_pool.failing = {"raid.id-one"}
    refreshes = []
    refresh = TwitchChannelPointsMiner.refresh_categories

    def recorded(self, mine_config):
        refreshes.append(True)
        if len(refreshes) == 3:
            self.ws_pool.failing = set()
        refresh(self, mine_config)

    monkeypatch.setattr(TwitchChannelPointsMiner, "refresh_categories", recorded)
    saved = (b"saved", _blacklist_config([], (), **CONFIGS[path]))

    with caplog.at_level("ERROR"):
        _drive_saves(
            monkeypatch,
            miner,
            _blacklist_config([], (), categories=["rust"]),
            [saved] * 6,
        )

    assert len(refreshes) == 3
    assert _names(miner) == ["one", "two"]
    assert miner.ws_pool.held() == _topics("one", "two")
    assert sorted(miner.ws_pool.listened) == _topics("one", "two")
    _join_worker(miner)
    assert [record.getMessage() for record in caplog.records] == [
        "Unable to reload configuration: no thread for raid.id-one"
    ] * 2


def test_the_real_pool_retries_a_socket_whose_thread_did_not_start(monkeypatch):
    # The failure as it happens in production: the pool takes back the socket
    # it couldn't start, so the next check opens one for the same topics.
    miner, check = _discovering("category", ["one"])
    started = []

    def start(pool, index):
        started.append(index)
        if len(started) == 1:
            raise RuntimeError("can't start new thread")
        pool.ws[index].is_opened = True

    monkeypatch.setattr(WebSocketsPool, "_WebSocketsPool__start", start)

    _run("category", check, "can't start new thread")
    assert miner.ws_pool.held() == []
    check()

    assert len(miner.ws_pool.ws) == 1
    assert miner.ws_pool.held() == _topics("one")
    assert sorted(miner.ws_pool.listened) == _topics("one")


def test_errors_keep_their_order_and_the_first_is_raised(monkeypatch):
    # An addition's error comes before a retirement's.
    miner, check = _discovering("category", ["one"])
    stale = _category("stale")
    stale.irc_chat = SimpleNamespace()
    miner.streamers.append(stale)
    miner.original_streamers.append(5)
    miner.ws_pool.failing = {"raid.id-one"}

    def failing_removal(self, streamer):
        raise RuntimeError("close failed")

    monkeypatch.setattr(_Pool, "remove_streamer_topics", failing_removal, raising=False)

    _run("category", check, "no thread for raid.id-one")

    assert _names(miner) == ["one"]


class _Chat:
    """A ThreadChat that runs nothing: start() joins it, stop() ends it."""

    def __init__(self, *_args):
        self.retired = False
        self.ident = None
        self.running = False

    def start(self):
        self.ident = 1
        self.running = True

    def is_alive(self):
        return self.running

    def stop(self):
        self.running = False

    def join(self, timeout=None):
        pass


def _online_check_joins_then_raises(miner, path, monkeypatch):
    """Each channel built gets a _Chat (returned in a list), and its online
    check finds it live, which joins that chat, then raises."""
    from tests.test_source_switch_reload import miner_module
    from TwitchChannelPointsMiner.classes.Chat import ChatPresence

    chats = []

    def thread_chat(*_args):
        chats.append(_Chat())
        return chats[-1]

    monkeypatch.setattr(miner_module, "ThreadChat", thread_chat)
    monkeypatch.setattr(Settings.streamer_settings, "chat", ChatPresence.ONLINE)
    if path == "badge":
        miner.badge_drop_category_chat = ChatPresence.ONLINE

    def check_streamer_online(streamer):
        streamer.stream.broadcast_id = "b-" + streamer.username
        streamer.set_online()
        raise RuntimeError("online check failed")

    miner.twitch.check_streamer_online = check_streamer_online
    return chats


@every_path
def test_a_channel_whose_online_check_raises_leaves_no_chat_running(path, monkeypatch):
    # #670: the online check finds "one" live, which joins its chat, then
    # raises before the channel is tracked. Its chat is stopped and nothing
    # tracks it; each later check that fails the same way stops the new chat
    # it built too. Once the check works, the channel loads with one chat.
    miner, check = _discovering(path, ["one"])
    chats = _online_check_joins_then_raises(miner, path, monkeypatch)

    for attempt in range(1, 4):
        _run(path, check, "online check failed")

        assert len(chats) == attempt
        # The setup did what it claims: the online check joined this chat.
        assert chats[-1].ident == 1
        assert [chat.running for chat in chats] == [False] * attempt
        assert all(chat.retired for chat in chats)
        assert _names(miner) == []
        assert list(miner.original_streamers) == []
        assert not getattr(miner, "chats_to_retire", None)
        assert miner.ws_pool.held() == []

    miner.twitch.check_streamer_online = lambda streamer: streamer.set_online()
    check()

    (one,) = miner.streamers
    assert len(chats) == 4
    assert one.irc_chat is chats[-1]
    assert [chat.running for chat in chats] == [False] * 3 + [True]


@every_path
def test_undoing_a_discovered_channel_writes_nothing_to_history(
    path, monkeypatch, tmp_path
):
    # History doesn't record a channel discovered only for Drops
    # (history_eligible), so the undo's History step must not write an
    # `untracked` row for one it never recorded live.
    from TwitchChannelPointsMiner.history import journal

    monkeypatch.setattr(journal, "JOURNAL", journal.Journal())
    miner, check = _discovering(path, ["one"])
    chats = _online_check_joins_then_raises(miner, path, monkeypatch)
    running = journal.JOURNAL
    assert running.start(str(tmp_path)) is True
    try:
        _run(path, check, "online check failed")
        lifecycle = dict(running._lifecycle)
        retired = dict(running._retired)
    finally:
        running.stop()

    assert _names(miner) == []
    (chat,) = chats
    assert chat.ident == 1 and chat.running is False
    assert "one" not in lifecycle
    assert retired == {}


@every_path
def test_a_tracked_channel_whose_subscription_raises_keeps_its_chat(path, monkeypatch):
    # The undo covers only a channel not yet tracked: "one" is tracked, with
    # its chat joined, before a subscription raises. It stays tracked with
    # that chat running, and the next check finishes it (#658), still with
    # the same chat.
    miner, check = _discovering(path, ["one"])
    chats = _online_check_joins_then_raises(miner, path, monkeypatch)
    miner.twitch.check_streamer_online = lambda streamer: streamer.set_online()
    failing = "raid.id-one"
    miner.ws_pool.failing = {failing}

    _run(path, check, f"no thread for {failing}")

    (one,) = miner.streamers
    (chat,) = chats
    assert miner.ws_pool.refused == [failing]
    assert one.irc_chat is chat
    assert chat.ident == 1 and chat.running is True
    assert chat.retired is False
    assert not getattr(miner, "chats_to_retire", None)

    miner.ws_pool.failing = set()
    check()

    assert list(miner.streamers) == [one]
    assert chats == [chat] and one.irc_chat is chat
    assert chat.running is True and chat.retired is False
    assert miner.ws_pool.held() == _topics("one")


@every_path
@pytest.mark.parametrize("raised_by", ["get_channel_id", "check_streamer_online"])
def test_a_channel_that_does_not_exist_leaves_no_chat_running(
    path, raised_by, monkeypatch, caplog
):
    # StreamerDoesNotExistException from the channel-id lookup (before the
    # channel has a chat) or from the online check (after it joined the
    # chat): "gone" is logged as missing, its chat (if any) is stopped,
    # nothing tracks it, and "one" still loads.
    from TwitchChannelPointsMiner.classes.Exceptions import (
        StreamerDoesNotExistException,
    )

    miner, check = _discovering(path, ["gone", "one"])
    chats = _online_check_joins_then_raises(miner, path, monkeypatch)
    lookup = miner.twitch.get_channel_id

    def get_channel_id(username):
        if raised_by == "get_channel_id" and username == "gone":
            raise StreamerDoesNotExistException
        return lookup(username)

    def check_streamer_online(streamer):
        streamer.set_online()
        if raised_by == "check_streamer_online" and streamer.username == "gone":
            raise StreamerDoesNotExistException

    miner.twitch.get_channel_id = get_channel_id
    miner.twitch.check_streamer_online = check_streamer_online

    with caplog.at_level(logging.INFO):
        check()

    assert "Streamer gone does not exist" in [
        record.getMessage() for record in caplog.records
    ]
    assert _names(miner) == ["one"]
    (one,) = miner.streamers
    assert one.irc_chat is chats[-1] and chats[-1].running is True
    if raised_by == "get_channel_id":
        assert len(chats) == 1
    else:
        gone_chat, _ = chats
        # The setup did what it claims: the online check joined this chat.
        assert gone_chat.ident == 1
        assert gone_chat.running is False and gone_chat.retired is True
    assert not getattr(miner, "chats_to_retire", None)
    assert miner.ws_pool.held() == _topics("one")
