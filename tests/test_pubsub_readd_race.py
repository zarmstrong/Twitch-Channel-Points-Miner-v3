"""A channel removed and added again at once keeps one subscription per topic.

WebSocketsPool changes a socket's topics under topic_lock and sends the LISTEN
or UNLISTEN after releasing it. Between the two, another thread can put the
topic back: a late UNLISTEN then ended its subscription (#673), or it was
listened to twice (#677).
"""

import importlib
import threading
import time
from types import SimpleNamespace

import pytest

from TwitchChannelPointsMiner.classes.entities.PubsubTopic import PubsubTopic
from TwitchChannelPointsMiner.classes.TwitchWebSocket import TwitchWebSocket
from TwitchChannelPointsMiner.classes.WebSocketsPool import WebSocketsPool

# The package exports the class under the module's name.
pool_module = importlib.import_module("TwitchChannelPointsMiner.classes.WebSocketsPool")

LIMIT = 5


class _Socket(TwitchWebSocket):
    """A socket that never connects. `wire` has every LISTEN and UNLISTEN
    sent, in order. A hook runs once: "is_opened" when that is next read, the
    others right before the next request of their type goes out."""

    def __init__(self, pool, opened=True):
        self.hooks = {}
        self.wire = []
        self.sent_under_topic_lock = []
        super().__init__(0, pool, "wss://pubsub.invalid")
        self.is_opened = opened
        # Ends on_open's thread before its ping loop.
        self.is_closed = True

    def _run_hook(self, name):
        self.hooks.pop(name, lambda: None)()

    @property
    def is_opened(self):
        self._run_hook("is_opened")
        return self.opened

    @is_opened.setter
    def is_opened(self, opened):
        self.opened = opened

    def send(self, request):
        self._run_hook(request["type"])
        if self.parent_pool.topic_lock._is_owned():
            self.sent_under_topic_lock.append(request)
        if request["type"] != "PING":
            self.wire.append(f"{request['type']} {request['data']['topics'][0]}")
        return True


class _InlineThread:
    def __init__(self, target):
        self.start = target


def _channel(channel_id):
    return SimpleNamespace(channel_id=channel_id)


def _raid(streamer):
    return PubsubTopic("raid", streamer=streamer)


def _started(target, *args):
    thread = threading.Thread(target=target, args=args, daemon=True)
    thread.start()
    return thread


def _join(*threads):
    for thread in threads:
        thread.join(timeout=LIMIT)
        assert not thread.is_alive()


def _wait_until(condition):
    deadline = time.monotonic() + LIMIT
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.001)


@pytest.fixture
def pool():
    twitch = SimpleNamespace(twitch_login=SimpleNamespace(get_auth_token=lambda: "t"))
    return WebSocketsPool(twitch, [], {})


@pytest.fixture
def subscribed(pool):
    """An open socket that listens to raid.1 and raid.2, and raid.1's channel."""
    socket = _Socket(pool)
    pool.ws.append(socket)
    channel = _channel(1)
    pool.submit(_raid(channel))
    pool.submit(_raid(_channel(2)))
    assert socket.wire == ["LISTEN raid.1", "LISTEN raid.2"]
    socket.wire.clear()
    return socket, channel


def test_a_removed_topic_is_unlistened_once(pool, subscribed):
    socket, channel = subscribed

    pool.remove_streamer_topics(channel)
    pool.remove_streamer_topics(channel)

    assert socket.wire == ["UNLISTEN raid.1"]
    assert [str(topic) for topic in socket.topics] == ["raid.2"]
    assert socket.sent_under_topic_lock == []


def test_a_topic_removed_then_added_is_listened_to_again(pool, subscribed):
    socket, channel = subscribed

    pool.remove_streamer_topics(channel)
    pool.submit(_raid(_channel(1)))

    assert socket.wire == ["UNLISTEN raid.1", "LISTEN raid.1"]
    assert [str(topic) for topic in socket.topics] == ["raid.2", "raid.1"]
    assert socket.sent_under_topic_lock == []


def test_a_topic_added_again_before_its_unlisten_is_decided(pool, subscribed):
    socket, channel = subscribed
    new = _raid(_channel(1))

    def add_again():
        # The removal has dropped the topic and released topic_lock.
        assert new not in socket.topics
        _join(_started(pool.submit, new))

    socket.hooks["is_opened"] = add_again
    _join(_started(pool.remove_streamer_topics, channel))

    assert socket.hooks == {}
    assert any(topic is new for topic in socket.topics)
    # Never unsubscribed, so nothing has to be sent.
    assert socket.wire == []
    assert socket.sent_under_topic_lock == []


def test_a_topic_added_again_while_its_unlisten_goes_out(pool, subscribed):
    socket, channel = subscribed
    new = _raid(_channel(1))
    adding = []

    def add_again():
        adding.append(_started(pool.submit, new))
        _wait_until(lambda: new in socket.topics)
        # Time for a LISTEN that doesn't wait for this UNLISTEN. Not until
        # submit() returns: it does wait.
        adding[0].join(timeout=0.2)

    socket.hooks["UNLISTEN"] = add_again
    _join(_started(pool.remove_streamer_topics, channel))
    _join(*adding)

    assert any(topic is new for topic in socket.topics)
    assert socket.wire == ["UNLISTEN raid.1", "LISTEN raid.1"]
    assert socket.sent_under_topic_lock == []


def test_a_topic_removed_while_its_listen_goes_out(pool, subscribed):
    socket, _ = subscribed
    channel = _channel(3)
    topic = _raid(channel)
    removing = []

    def remove():
        removing.append(_started(pool.remove_streamer_topics, channel))
        _wait_until(lambda: topic not in socket.topics)
        removing[0].join(timeout=0.2)

    socket.hooks["LISTEN"] = remove
    _join(_started(pool.submit, topic))
    _join(*removing)

    assert topic not in socket.topics
    assert socket.wire == ["LISTEN raid.3", "UNLISTEN raid.3"]
    assert socket.sent_under_topic_lock == []


@pytest.mark.parametrize("opens", ["before", "after", "after the replay"])
def test_a_topic_added_again_before_the_replay_is_listened_to_once(
    pool, monkeypatch, opens
):
    # `opens`: when the replacement opens, seen from the removal.
    channel = _channel(1)
    lost = _Socket(pool)
    lost.topics.extend([_raid(channel), _raid(_channel(2))])
    pool.ws.append(lost)
    replacement = _Socket(pool, opened=False)
    new = _raid(_channel(1))
    sleeps = []

    def sleep(_seconds):
        sleeps.append(True)
        if len(sleeps) != 2:
            return
        # Between the replacement and the replay.
        if opens == "before":
            WebSocketsPool.on_open(replacement)
        pool.remove_streamer_topics(channel)
        pool.submit(new)
        if opens == "after":
            WebSocketsPool.on_open(replacement)

    monkeypatch.setattr(pool_module, "Thread", _InlineThread)
    monkeypatch.setattr(WebSocketsPool, "_WebSocketsPool__new", lambda *_: replacement)
    monkeypatch.setattr(WebSocketsPool, "_WebSocketsPool__start", lambda *_: None)
    monkeypatch.setattr(pool_module, "time", SimpleNamespace(sleep=sleep))
    monkeypatch.setattr(pool_module, "internet_connection_available", lambda: True)

    WebSocketsPool.handle_reconnection(lost)
    if opens == "after the replay":
        assert replacement.wire == []
        WebSocketsPool.on_open(replacement)

    assert len(sleeps) == 2
    assert any(topic is new for topic in replacement.topics)
    assert sorted(replacement.wire) == ["LISTEN raid.1", "LISTEN raid.2"]
    assert replacement.pending_topics == []
    assert replacement.sent_under_topic_lock == []


def test_a_topic_added_again_while_the_socket_opens_is_listened_to_once(
    pool, monkeypatch
):
    channel = _channel(1)
    socket = _Socket(pool, opened=False)
    pool.ws.append(socket)
    pool.submit(_raid(channel))
    pool.submit(_raid(_channel(2)))
    new = _raid(_channel(1))

    def remove_and_add_again():
        # on_open has taken the pending topics and listened to none yet.
        assert socket.opened is True and socket.pending_topics == []
        pool.remove_streamer_topics(channel)
        pool.submit(new)

    socket.hooks["PING"] = remove_and_add_again
    monkeypatch.setattr(pool_module, "Thread", _InlineThread)

    WebSocketsPool.on_open(socket)

    assert socket.hooks == {}
    assert any(topic is new for topic in socket.topics)
    assert sorted(socket.wire) == ["LISTEN raid.1", "LISTEN raid.2"]
    assert socket.sent_under_topic_lock == []
