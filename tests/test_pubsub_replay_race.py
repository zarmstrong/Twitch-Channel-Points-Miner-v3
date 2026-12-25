"""One LISTEN per topic when a socket opens during a reconnect's replay (#671).

After a lost connection, WebSocketsPool.handle_reconnection replays the topics
on the replacement socket: a topic goes to the pending ones while that socket
isn't open, and is listened to at once when it is. on_open takes the pending
topics as the socket opens, on another thread.
"""

import importlib
import threading
from types import SimpleNamespace

import pytest

from TwitchChannelPointsMiner.classes.entities.PubsubTopic import PubsubTopic
from TwitchChannelPointsMiner.classes.TwitchWebSocket import TwitchWebSocket
from TwitchChannelPointsMiner.classes.WebSocketsPool import WebSocketsPool

# The package exports the class under the module's name.
pool_module = importlib.import_module("TwitchChannelPointsMiner.classes.WebSocketsPool")

TOPICS = 3


class _TopicLock:
    """The pool's lock, which sets `waited_for` once a thread has to wait."""

    def __init__(self):
        self.lock = threading.RLock()
        self.holder = None
        self.waited_for = threading.Event()

    def __enter__(self):
        if not self.lock.acquire(blocking=False):
            self.waited_for.set()
            self.lock.acquire()
        self.holder = threading.current_thread()

    def __exit__(self, *_args):
        self.holder = None
        self.lock.release()


class _OpeningSocket(TwitchWebSocket):
    """A socket that never connects. It opens right after the replay has read
    `is_opened` for the `opens_after`-th time, and the replay goes on once
    on_open's thread has either marked it open or has to wait for the lock."""

    def __init__(self, pool, opens_after):
        self.opened = False
        self.opened_under_lock = False
        self.reads = 0
        self.opens_after = opens_after
        self.replaying = threading.current_thread()
        self.listened = []
        super().__init__(0, pool, "wss://pubsub.invalid")
        # Ends on_open's thread before its ping loop.
        self.is_closed = True

    @property
    def is_opened(self):
        opened = self.opened
        if threading.current_thread() is self.replaying:
            self.reads += 1
            if self.reads == self.opens_after:
                WebSocketsPool.on_open(self)
                assert self.parent_pool.topic_lock.waited_for.wait(timeout=5)
        return opened

    @is_opened.setter
    def is_opened(self, opened):
        self.opened = opened
        if opened:
            lock = self.parent_pool.topic_lock
            self.opened_under_lock = lock.holder is threading.current_thread()
            lock.waited_for.set()

    def ping(self):
        pass

    def listen(self, topic, auth_token=None):
        self.listened.append(str(topic))

    def unlisten(self, topic, auth_token=None):
        pytest.fail(f"unexpected UNLISTEN for {topic}")


# The replay reads is_opened twice for a topic while the socket isn't open:
# odd numbers open it between the two, even ones after the second.
@pytest.mark.parametrize("opens_after", range(1, 2 * TOPICS + 1))
def test_a_socket_opening_during_the_replay_listens_to_each_topic_once(
    monkeypatch, opens_after
):
    twitch = SimpleNamespace(twitch_login=SimpleNamespace(get_auth_token=lambda: "t"))
    pool = WebSocketsPool(twitch, [], {})
    pool.topic_lock = _TopicLock()
    topics = [
        PubsubTopic("video-playback-by-id", streamer=SimpleNamespace(channel_id=number))
        for number in range(TOPICS)
    ]
    lost = TwitchWebSocket(0, pool, "wss://pubsub.invalid")
    lost.topics.extend(topics)
    pool.ws.append(lost)
    replacement = _OpeningSocket(pool, opens_after)
    threads = []

    def thread(**kwargs):
        threads.append(threading.Thread(**kwargs))
        return threads[-1]

    monkeypatch.setattr(pool_module, "Thread", thread)
    monkeypatch.setattr(WebSocketsPool, "_WebSocketsPool__new", lambda *_: replacement)
    monkeypatch.setattr(WebSocketsPool, "_WebSocketsPool__start", lambda *_: None)
    monkeypatch.setattr(pool_module, "time", SimpleNamespace(sleep=lambda _: None))
    monkeypatch.setattr(pool_module, "internet_connection_available", lambda: True)

    WebSocketsPool.handle_reconnection(lost)

    (on_open,) = threads
    on_open.join(timeout=5)
    assert not on_open.is_alive()
    assert replacement.opened is True
    assert replacement.pending_topics == []
    assert sorted(replacement.listened) == [str(topic) for topic in topics]
    # Marked open after the lock is released, a topic registered in between
    # would stay pending with nobody left to listen to it.
    assert replacement.opened_under_lock is True
