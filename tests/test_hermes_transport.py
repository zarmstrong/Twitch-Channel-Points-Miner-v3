"""MINE_CONFIG["push_transport"] = "hermes" (#565): live events over the socket
Twitch's web client uses, handed to the pool's handlers as PubSub frames.

The connection is faked at WebSocketApp.send (what goes out) and at the
socket's own on_open/on_message callbacks (what comes in), so the pool, the
socket and the message handling are the real ones.
"""

import base64
import hashlib
import importlib
import inspect
import json
import logging
import socket
import threading
import time
from queue import SimpleQueue
from types import SimpleNamespace

import pytest
from websocket import WebSocket, WebSocketApp, WebSocketConnectionClosedException

from TwitchChannelPointsMiner import TwitchChannelPointsMiner
from TwitchChannelPointsMiner.classes.entities.PubsubTopic import PubsubTopic
from TwitchChannelPointsMiner.classes.Twitch import Twitch
from TwitchChannelPointsMiner.classes.TwitchHermesWebSocket import (
    TwitchHermesWebSocket,
)
from TwitchChannelPointsMiner.classes.TwitchWebSocket import TwitchWebSocket
from TwitchChannelPointsMiner.classes.WebSocketsPool import WebSocketsPool
from TwitchChannelPointsMiner.TwitchChannelPointsMiner import _normalize_push_transport
from tests.test_twitch_drop_claim import bare_twitch

REAL_SEND = WebSocketApp.send
REAL_SEND_REQUESTS = TwitchHermesWebSocket._send_requests
EMPTY = SimpleQueue()
TOKEN = "hermes-oauth-token-0123456789"
twitch_module = importlib.import_module("TwitchChannelPointsMiner.classes.Twitch")
hermes_module = importlib.import_module(
    "TwitchChannelPointsMiner.classes.TwitchHermesWebSocket"
)
POOL_MODULE = "TwitchChannelPointsMiner.classes.WebSocketsPool"


class _Sent(list):
    """Every frame sent, as (socket, frame)."""

    def __init__(self):
        super().__init__()
        self.pools = []

    def flush(self):
        """Do the sending threads' work, at a moment the test picks."""
        for pool in self.pools:
            for websocket in pool.ws:
                while not getattr(websocket, "requests", EMPTY).empty():
                    websocket.send(websocket.requests.get())


@pytest.fixture
def sent(monkeypatch):
    """The frames sent; no thread connects or sends."""
    frames = _Sent()
    monkeypatch.setattr(
        WebSocketApp, "send", lambda self, data: frames.append((self, json.loads(data)))
    )
    monkeypatch.setattr(WebSocketApp, "close", lambda self, **kwargs: None)
    monkeypatch.setattr(
        WebSocketsPool,
        "_WebSocketsPool__start",
        lambda pool, _: frames.pools.append(pool),
    )
    monkeypatch.setattr(TwitchHermesWebSocket, "_send_requests", lambda self: None)
    return frames


def _pool(transport="hermes", streamers=()):
    claims = []
    twitch = SimpleNamespace(
        push_transport=transport,
        twitch_login=SimpleNamespace(
            username="me", client_id="client-1", get_auth_token=lambda: TOKEN
        ),
        claim_bonus=lambda streamer, claim_id: claims.append((streamer, claim_id)),
        claims=claims,
        cookies_file="/miner/cookies/me-android.pkl",
    )
    return WebSocketsPool(
        twitch=twitch, streamers=list(streamers), events_predictions={}
    )


def _user_topic(name="community-points-user-v1"):
    return PubsubTopic(name, user_id="1")


def _channel_topic(channel_id="42", name="video-playback-by-id"):
    return PubsubTopic(name, streamer=SimpleNamespace(channel_id=channel_id))


def _receive(websocket, kind, body=None, **fields):
    frame = {"type": kind, "id": "frame", **fields}
    if body is not None:
        frame[kind] = body
    websocket.on_message(websocket, json.dumps(frame))


def _frames(sent, kind):
    sent.flush()
    return [frame for _, frame in sent if frame["type"] == kind]


def _wait_until(condition):
    deadline = time.time() + 5
    while not condition():
        assert time.time() < deadline, "timed out"
        time.sleep(0.01)


def _shake_hands(websocket, sent, monkeypatch, result="ok"):
    """Connect: welcome, authenticate and the answer. The pool's on_open
    starts a thread that lists the pending topics and then pings; it ends
    after its first pass here."""
    monkeypatch.setattr(
        f"{POOL_MODULE}.time.sleep", lambda _: setattr(websocket, "stop", True)
    )
    websocket.on_open(websocket)
    _receive(websocket, "welcome", {"keepaliveSec": 15, "recoveryUrl": "wss://secret"})
    request = [f for w, f in sent if w is websocket and f["type"] == "authenticate"][-1]
    body = {"result": result}
    if result != "ok":
        body.update(errorCode="AUTH002", error="bad token")
    before = set(threading.enumerate())
    _receive(websocket, "authenticateResponse", body, parentId=request["id"])
    _wait_until(lambda: websocket.is_opened and not websocket.pending_topics)
    # Let the thread's topics go out, then end its ping loop.
    websocket.is_closed = True
    for thread in set(threading.enumerate()) - before:
        thread.join(5)
        assert not thread.is_alive()
    websocket.is_closed = False


def _connected(sent, monkeypatch, *topics, **kwargs):
    pool = _pool(**kwargs)
    for topic in topics:
        pool.submit(topic)
    websocket = pool.ws[0]
    _shake_hands(websocket, sent, monkeypatch)
    return pool, websocket


def _answer(websocket, request, result="ok", code=None, error=None):
    body = {"subscription": {"id": request["subscribe"]["id"]}, "result": result}
    if code is not None:
        body.update(errorCode=code, error=error)
    _receive(websocket, "subscribeResponse", body, parentId=request["id"])


def _notify(websocket, subscription_id, message):
    _receive(
        websocket,
        "notification",
        {
            "subscription": {"id": subscription_id},
            "type": "pubsub",
            "pubsub": json.dumps(message),
        },
    )


# --- which socket the pool makes ------------------------------------------


def test_the_default_transport_still_opens_pubsub(sent):
    pool = _pool("pubsub")
    pool.submit(_channel_topic())

    assert type(pool.ws[0]) is TwitchWebSocket
    assert pool.ws[0].url == "wss://pubsub-edge.twitch.tv/v1"


def test_a_twitch_without_the_setting_opens_pubsub(sent):
    pool = _pool()
    del pool.twitch.push_transport
    pool.submit(_channel_topic())

    assert type(pool.ws[0]) is TwitchWebSocket


def test_hermes_connects_with_the_logins_client_id_from_twitchs_origin(
    sent, monkeypatch
):
    pool = _pool()
    pool.submit(_channel_topic())
    websocket = pool.ws[0]
    connected = []
    monkeypatch.setattr(
        WebSocketApp, "run_forever", lambda self, **kwargs: connected.append(kwargs)
    )

    websocket.run_forever(sslopt={"cert_reqs": 0})

    assert type(websocket) is TwitchHermesWebSocket
    assert websocket.url == "wss://hermes.twitch.tv/v1?clientId=client-1"
    assert connected == [
        {"sslopt": {"cert_reqs": 0}, "origin": "https://www.twitch.tv"}
    ]


@pytest.mark.parametrize("transport, limit", [("pubsub", 50), ("hermes", 100)])
def test_topics_per_connection(sent, transport, limit):
    pool = _pool(transport)
    for channel in range(limit + 1):
        pool.submit(_channel_topic(str(channel)))

    assert [len(websocket.topics) for websocket in pool.ws] == [limit, 1]


# --- the handshake ---------------------------------------------------------


def test_topics_are_asked_for_only_once_authenticated(sent, monkeypatch):
    pool = _pool()
    pool.submit(_user_topic())
    websocket = pool.ws[0]

    websocket.on_open(websocket)
    assert sent == []
    _receive(websocket, "welcome", {"keepaliveSec": 15})
    # Not usable yet: a hanging handshake counts as down for bonus claims.
    assert [frame["type"] for _, frame in sent] == ["authenticate"]
    assert sent[0][1]["authenticate"] == {"token": TOKEN}
    assert pool.claims_push_available() is False

    # An answer to something else changes nothing.
    _receive(websocket, "authenticateResponse", {"result": "ok"}, parentId="other")
    assert websocket.is_opened is False

    _shake_hands(websocket, sent, monkeypatch)
    (request,) = _frames(sent, "subscribe")
    assert request["subscribe"]["type"] == "pubsub"
    assert request["subscribe"]["pubsub"] == {"topic": "community-points-user-v1.1"}
    assert TOKEN not in json.dumps(request)
    # Nor before Hermes has accepted the topic.
    assert pool.claims_push_available() is False
    _answer(websocket, request)
    assert pool.claims_push_available() is True


def test_a_refused_login_still_gets_the_channel_topics(sent, monkeypatch, caplog):
    # What Hermes does with a bad token: the connection stays, channel topics
    # are accepted, account topics answer SUB007.
    pool = _pool()
    pool.submit(_channel_topic())
    pool.submit(_user_topic())
    websocket = pool.ws[0]
    with caplog.at_level(logging.ERROR):
        _shake_hands(websocket, sent, monkeypatch, result="error")
        channel, user = _frames(sent, "subscribe")
        _answer(websocket, channel)
        _answer(websocket, user, "error", "SUB007", "unauthorized")

    assert "Hermes refused the login: AUTH002 bad token" in caplog.text
    assert "SUB007 unauthorized (community-points-user-v1.1)" in caplog.text
    # The Android login's own cookie file, not the TV login's.
    assert (
        "Received the SUB007 error, most likely you have an outdated cookie file "
        '"cookies\\me-android.pkl"'
    ) in caplog.text
    # Hermes's own code: PubSub's never came.
    assert "ERR_BADAUTH" not in caplog.text
    assert websocket.refused_topics == {"community-points-user-v1.1"}
    assert pool.claims_push_available() is False
    # A new connection would be refused too, so this one is kept.
    websocket.last_ping = 0
    websocket.ping()
    assert websocket.last_ping > 0


def test_a_socket_closed_before_it_connected_is_closed_on_connect(sent, monkeypatch):
    pool = _pool()
    pool.submit(_channel_topic())
    websocket = pool.ws[0]
    pool.end()
    closed = []
    monkeypatch.setattr(WebSocketApp, "close", lambda self, **_: closed.append(self))

    websocket.on_open(websocket)

    assert closed == [websocket]


def test_a_socket_closed_during_the_handshake_is_closed_after_it(sent, monkeypatch):
    pool = _pool()
    pool.submit(_channel_topic())
    websocket = pool.ws[0]
    websocket.on_open(websocket)
    _receive(websocket, "welcome", {})
    pool.end()
    closed = []
    monkeypatch.setattr(WebSocketApp, "close", lambda self, **_: closed.append(self))

    _receive(
        websocket,
        "authenticateResponse",
        {"result": "ok"},
        parentId=_frames(sent, "authenticate")[0]["id"],
    )

    assert closed == [websocket]
    assert websocket.is_opened is False
    assert _frames(sent, "subscribe") == []


def test_a_handshake_that_never_ends_is_reconnected_by_the_main_loop(
    sent, monkeypatch, caplog
):
    pool = _pool()
    pool.submit(_user_topic())
    websocket = pool.ws[0]
    websocket.on_open(websocket)
    # Keepalives don't make it usable.
    _receive(websocket, "keepalive")
    websocket.last_ping -= 11 * 60 + 1
    reconnected = threading.Event()
    monkeypatch.setattr(
        WebSocketsPool, "handle_reconnection", lambda ws: reconnected.set()
    )
    miner_module = importlib.import_module(
        "TwitchChannelPointsMiner.TwitchChannelPointsMiner"
    )
    monkeypatch.setattr(miner_module, "internet_connection_available", lambda: True)

    with caplog.at_level(logging.INFO):
        TwitchChannelPointsMiner._TwitchChannelPointsMiner__check_websockets(
            SimpleNamespace(ws_pool=pool)
        )

    assert reconnected.wait(5)
    assert "The Hermes connection hasn't worked properly" in caplog.text
    assert "PING" not in caplog.text


def test_neither_the_token_nor_the_resume_url_is_logged(sent, monkeypatch, caplog):
    with caplog.at_level(logging.DEBUG):
        _connected(sent, monkeypatch, _user_topic())

    assert _frames(sent, "authenticate")
    assert '"authenticate":{"token":"<redacted>"}' in caplog.text
    assert TOKEN not in caplog.text
    assert "wss://secret" not in caplog.text


# --- messages --------------------------------------------------------------


def test_a_notification_reaches_the_pools_handler_as_a_pubsub_message(
    sent, monkeypatch
):
    streamer = SimpleNamespace(
        channel_id="42", username="alice", explicitly_configured=True
    )
    pool, websocket = _connected(sent, monkeypatch, _user_topic(), streamers=[streamer])
    (request,) = _frames(sent, "subscribe")
    _answer(websocket, request)

    _notify(
        websocket,
        request["subscribe"]["id"],
        {
            "type": "claim-available",
            "data": {
                "timestamp": "2026-12-24T17:00:00Z",
                "claim": {"id": "claim-1", "channel_id": "42"},
            },
        },
    )

    assert pool.twitch.claims == [(streamer, "claim-1")]


def test_unknown_and_malformed_frames_are_ignored(sent, monkeypatch):
    _, websocket = _connected(sent, monkeypatch, _channel_topic())
    delivered = []
    websocket.pool_on_message = lambda ws, message: delivered.append(message)

    for raw in ("not json", "[]", "null", "{}", '{"type": "welcome", "welcome": [1]}'):
        websocket.on_message(websocket, raw)
    _notify(websocket, "unknown", {"type": "viewcount"})
    _receive(websocket, "notification", {"subscription": None, "pubsub": "{}"})
    _receive(
        websocket,
        "notification",
        {"subscription": {"id": _frames(sent, "subscribe")[0]["subscribe"]["id"]}},
    )
    _receive(websocket, "something-new", {"a": 1})

    assert delivered == []


def test_an_error_in_the_pools_handler_does_not_end_the_socket(sent, monkeypatch):
    _, websocket = _connected(sent, monkeypatch, _channel_topic())
    (request,) = _frames(sent, "subscribe")
    _answer(websocket, request)

    def failing(ws, message):
        raise RuntimeError("handler")

    websocket.pool_on_message = failing
    frame = json.dumps(
        {
            "type": "notification",
            "notification": {
                "subscription": {"id": request["subscribe"]["id"]},
                "pubsub": "{}",
            },
        }
    )
    # As websocket-client calls it, on the reader thread.
    websocket._callback(websocket.on_message, frame)

    assert websocket.is_closed is False


def test_any_frame_counts_as_a_sign_of_life(sent, monkeypatch, caplog):
    _, websocket = _connected(sent, monkeypatch, _channel_topic())
    websocket.last_pong = 0

    with caplog.at_level(logging.DEBUG):
        _receive(websocket, "keepalive")

    assert websocket.elapsed_last_pong() == 0
    assert caplog.text == ""


def test_a_reconnect_frame_reconnects(sent, monkeypatch):
    _, websocket = _connected(sent, monkeypatch, _channel_topic())
    reconnected = []
    monkeypatch.setattr(
        WebSocketsPool, "handle_reconnection", staticmethod(reconnected.append)
    )

    _receive(websocket, "reconnect", {"url": "wss://elsewhere"})

    assert reconnected == [websocket]


@pytest.mark.parametrize(
    "transport, server_name", [("pubsub", "PubSub"), ("hermes", "Hermes")]
)
def test_drop_claim_lines_name_the_server_the_event_came_from(
    monkeypatch, caplog, transport, server_name
):
    twitch = bare_twitch(monkeypatch)
    twitch.push_transport = transport
    twitch.prompt_claim_pass_lock = threading.Lock()
    started = []
    monkeypatch.setattr(
        Twitch,
        "_Twitch__start_drop_claim_thread",
        lambda self, target, name: started.append((target, name)),
    )
    monkeypatch.setattr(Twitch, "_Twitch__pause_claims", lambda self, seconds: False)
    monkeypatch.setattr(Twitch, "_Twitch__claims_stopping", lambda self: False)

    def failing(self):
        raise RuntimeError("inventory")

    monkeypatch.setattr(Twitch, "claim_all_drops_from_inventory", failing)

    with caplog.at_level(logging.DEBUG):
        twitch.claim_drops_from_event({"drop_instance_id": "i-1"})
        ((worker, name),) = started
        worker()
        # A claim pass that never ends.
        monkeypatch.setattr(twitch_module, "DROP_CLAIM_LOCK_WAIT_SECONDS", 0)
        monkeypatch.setattr(twitch_module, "DROP_CLAIM_LOCK_POLL_SECONDS", 0.01)
        with twitch.prompt_claim_pass_lock:
            worker()

    assert name == f"Drop claim ({server_name})"
    assert f"{server_name} drop-claim received: " in caplog.text
    assert (
        f"Claim after {server_name} drop-claim event failed; "
        "the sync cycle will retry"
    ) in caplog.text
    assert (
        f"Drop claim after {server_name} event timed out waiting for a running "
        "claim pass"
    ) in caplog.text


# --- subscribing and unsubscribing -----------------------------------------


def test_a_held_topic_is_not_asked_for_twice(sent, monkeypatch):
    # Hermes refuses a second subscription to a topic (SUB004).
    topic = _channel_topic()
    _, websocket = _connected(sent, monkeypatch, topic)

    websocket.listen(topic, TOKEN)

    assert len(_frames(sent, "subscribe")) == 1


def test_a_refused_topic_can_be_asked_for_again(sent, monkeypatch):
    topic = _channel_topic()
    _, websocket = _connected(sent, monkeypatch, topic)
    _answer(websocket, _frames(sent, "subscribe")[0], "error", "SUB006", "too many")
    assert websocket.refused_topics == {str(topic)}

    websocket.listen(topic, TOKEN)
    first, second = _frames(sent, "subscribe")
    _answer(websocket, second)

    assert first["subscribe"]["id"] != second["subscribe"]["id"]
    assert websocket.refused_topics == set()
    assert websocket.listen_nonces == {}


def test_removing_a_channel_unsubscribes_by_the_subscriptions_id(sent, monkeypatch):
    kept, gone = _channel_topic("1"), _channel_topic("2")
    pool, websocket = _connected(sent, monkeypatch, kept, gone)
    requests = {
        frame["subscribe"]["pubsub"]["topic"]: frame
        for frame in _frames(sent, "subscribe")
    }
    for request in requests.values():
        _answer(websocket, request)

    pool.remove_streamer_topics(gone.streamer)

    (unsubscribe,) = _frames(sent, "unsubscribe")
    assert unsubscribe["unsubscribe"] == {"id": requests[str(gone)]["subscribe"]["id"]}
    assert list(websocket.subscriptions) == [str(kept)]


def test_an_unsubscribe_waits_for_the_subscriptions_answer(sent, monkeypatch):
    # Hermes answers UNSUB001 to an unsubscribe it gets before it has settled
    # the subscribe, and keeps the subscription.
    topic = _channel_topic()
    _, websocket = _connected(sent, monkeypatch, topic)
    (request,) = _frames(sent, "subscribe")
    delivered = []
    websocket.pool_on_message = lambda ws, message: delivered.append(message)

    websocket.unlisten(topic, TOKEN)
    assert _frames(sent, "unsubscribe") == []
    _notify(websocket, request["subscribe"]["id"], {"type": "viewcount"})
    _answer(websocket, request)

    (unsubscribe,) = _frames(sent, "unsubscribe")
    assert unsubscribe["unsubscribe"] == {"id": request["subscribe"]["id"]}
    assert websocket.subscriptions == {}
    assert websocket.listen_nonces == {}
    assert delivered == []


def test_a_topic_wanted_again_before_the_answer_keeps_its_subscription(
    sent, monkeypatch
):
    topic = _channel_topic()
    _, websocket = _connected(sent, monkeypatch, topic)
    (request,) = _frames(sent, "subscribe")

    websocket.unlisten(topic, TOKEN)
    websocket.listen(topic, TOKEN)
    _answer(websocket, request)

    assert len(_frames(sent, "subscribe")) == 1
    assert _frames(sent, "unsubscribe") == []
    assert websocket.subscriptions[str(topic)].confirmed is True


def test_cancelled_topics_take_room_until_hermes_has_answered(sent, monkeypatch):
    # A reload that swaps channels before Hermes answered the first ones:
    # their subscriptions are still made, up to 150 fit on a connection.
    old = [_channel_topic(str(n)) for n in range(100)]
    pool, websocket = _connected(sent, monkeypatch, *old)
    requests = _frames(sent, "subscribe")
    for topic in old[1:]:
        pool.remove_streamer_topics(topic.streamer)

    pool.submit(_channel_topic("1000"))
    assert [len(ws.topics) for ws in pool.ws] == [1, 1]

    for request in requests:
        _answer(websocket, request)
    for n in range(1001, 1100):
        pool.submit(_channel_topic(str(n)))
    assert [len(ws.topics) for ws in pool.ws] == [100, 1]
    assert len(_frames(sent, "unsubscribe")) == 99


def test_answers_may_come_in_any_order(sent, monkeypatch):
    topics = [_channel_topic("1"), _channel_topic("2"), _user_topic()]
    _, websocket = _connected(sent, monkeypatch, *topics)
    first, second, third = _frames(sent, "subscribe")

    _answer(websocket, third)
    _answer(websocket, first, "error", "SUB006", "too many subscriptions")
    _answer(websocket, second)

    assert websocket.refused_topics == {str(topics[0])}
    assert {name for name, s in websocket.subscriptions.items() if s.confirmed} == {
        str(topics[1]),
        str(topics[2]),
    }


# --- health and reconnects -------------------------------------------------


@pytest.mark.parametrize("trouble", ["full", "duplicate", "revoked", "unanswered"])
def test_a_missing_topic_makes_the_connection_unhealthy(
    sent, monkeypatch, caplog, trouble
):
    # The main loop replaces a socket whose last_ping gets old, and the new
    # one asks for every topic again.
    channel = _channel_topic()
    pool, websocket = _connected(sent, monkeypatch, _user_topic(), channel)
    user, request = _frames(sent, "subscribe")
    _answer(websocket, user)
    websocket.last_ping = 0
    websocket.ping()
    # Hermes may still answer.
    assert websocket.last_ping > 0

    if trouble == "full":
        _answer(websocket, request, "error", "SUB006", "too many subscriptions")
    elif trouble == "duplicate":
        _answer(websocket, request, "error", "SUB004", "duplicate subscription")
    elif trouble == "revoked":
        _answer(websocket, request)
        _receive(
            websocket,
            "subscriptionRevocation",
            {"subscription": {"id": request["subscribe"]["id"]}},
        )
        assert f"Hermes ended the subscription to {channel}" in caplog.text
    else:
        websocket.subscriptions[str(channel)].asked_at -= 61
    websocket.last_ping = 0
    websocket.ping()
    assert websocket.last_ping == 0
    # The others go on meanwhile.
    assert websocket.can_deliver(channel) is False
    assert pool.claims_push_available() is True

    # A topic nobody wants any more is no reason to reconnect.
    pool.remove_streamer_topics(channel.streamer)
    websocket.ping()
    assert websocket.last_ping > 0


def test_a_revoked_claims_topic_counts_as_down(sent, monkeypatch):
    pool, websocket = _connected(sent, monkeypatch, _user_topic())
    (request,) = _frames(sent, "subscribe")
    _answer(websocket, request)
    assert pool.claims_push_available() is True

    _receive(
        websocket,
        "subscriptionRevocation",
        {"subscription": {"id": request["subscribe"]["id"]}},
    )

    assert pool.claims_push_available() is False


def test_a_send_that_hangs_holds_up_nothing_and_ends_in_a_reconnect(sent, monkeypatch):
    # A real socket whose other end reads nothing, and the real sending thread.
    pool, websocket = _connected(sent, monkeypatch, _user_topic(), _channel_topic())
    for request in _frames(sent, "subscribe"):
        _answer(websocket, request)
    near, far = socket.socketpair()
    connection = WebSocket()
    connection.sock, connection.connected = near, True
    websocket.sock = connection
    monkeypatch.setattr(WebSocketApp, "send", REAL_SEND)
    sender = threading.Thread(target=REAL_SEND_REQUESTS, args=(websocket,), daemon=True)
    results = []

    def others():
        pool.submit(_channel_topic("7" * 8_000_000))
        _wait_until(lambda: websocket.sending_since is not None)
        pool.remove_streamer_topics(websocket.topics[1].streamer)
        results.append(pool.claims_push_available())
        websocket.last_ping = 0
        websocket.ping()
        # It may still get through.
        results.append(websocket.last_ping > 0)
        websocket.sending_since -= 61
        websocket.last_ping = 0
        websocket.ping()
        results.append(websocket.last_ping)

    other = threading.Thread(target=others, daemon=True)
    try:
        sender.start()
        other.start()
        other.join(10)
        assert results == [True, True, 0]
        assert sender.is_alive()

        monkeypatch.setattr(f"{POOL_MODULE}.time.sleep", lambda _: None)
        monkeypatch.setattr(
            f"{POOL_MODULE}.internet_connection_available", lambda: True
        )
        WebSocketsPool.handle_reconnection(websocket)
        sender.join(10)
        assert not sender.is_alive()
    finally:
        near.close()
        far.close()
    assert pool.ws[0] is not websocket


class _StalledHermes:
    """A real WebSocket server on this machine: it accepts the login and then
    reads nothing more, so that a large enough send blocks."""

    def __init__(self):
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.url = f"ws://127.0.0.1:{self.listener.getsockname()[1]}/v1"
        self.client = None
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self):
        self.client, _ = self.listener.accept()
        stream = self.client.makefile("rb")
        key = b""
        while (line := stream.readline().strip()) != b"":
            name, _, value = line.partition(b": ")
            if name.lower() == b"sec-websocket-key":
                key = value
        magic = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
        accept = base64.b64encode(hashlib.sha1(key + magic).digest())
        self.client.sendall(
            b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
            b"Connection: Upgrade\r\nSec-WebSocket-Accept: " + accept + b"\r\n\r\n"
        )
        self.send({"type": "welcome", "welcome": {}})
        _, length = stream.read(2)
        length &= 127
        if length == 126:
            length = int.from_bytes(stream.read(2), "big")
        mask = stream.read(4)
        data = bytes(b ^ mask[n % 4] for n, b in enumerate(stream.read(length)))
        self.send(
            {
                "type": "authenticateResponse",
                "parentId": json.loads(data)["id"],
                "authenticateResponse": {"result": "ok"},
            }
        )

    def send(self, frame):
        payload = json.dumps(frame).encode()
        self.client.sendall(b"\x81\x7e" + len(payload).to_bytes(2, "big") + payload)

    def send_close(self):
        self.client.sendall(b"\x88\x02\x03\xe8")

    def stop(self):
        self.listener.close()
        if self.client is not None:
            self.client.close()


@pytest.fixture
def blocked(monkeypatch):
    """Nothing faked but the address: a pool whose only connection is stuck in
    a send, with its sending and reading threads."""
    server = _StalledHermes()
    monkeypatch.setattr(hermes_module, "HERMES_WEBSOCKET", server.url)
    monkeypatch.setattr(hermes_module, "ANSWER_SECONDS", 60)
    pool = _pool()

    def block(answer_seconds=60):
        monkeypatch.setattr(hermes_module, "ANSWER_SECONDS", answer_seconds)
        before = set(threading.enumerate())
        # The name is what a subscribe carries. More than one: Windows takes
        # any single send whole, and blocks on the next.
        topic = _channel_topic("7" * 8_000_000)
        pool.submit(topic)
        websocket = pool.ws[0]
        for digit in "123":
            websocket.listen(digit * 8_000_000)

        def hangs():
            since = websocket.sending_since
            time.sleep(0.3)
            return since is not None and websocket.sending_since == since

        _wait_until(hangs)
        threads = [
            thread
            for thread in set(threading.enumerate()) - before
            if thread.name in ("WebSocket #0", "WebSocket #0 sender")
        ]
        assert len(threads) == 2
        return SimpleNamespace(
            pool=pool, server=server, topic=topic, websocket=websocket, threads=threads
        )

    yield block
    pool.end()
    server.stop()


@pytest.mark.parametrize("reader", ["reading", "answering a close", "closing"])
@pytest.mark.parametrize("how", ["shutdown", "retirement"])
def test_closing_is_not_held_up_by_a_send_that_hangs(blocked, how, reader):
    stuck = blocked()
    assert all(thread.is_alive() for thread in stuck.threads)
    # Both of these wait for the hanging send, in states in which
    # websocket-client's own close() and abort() do nothing.
    connection = stuck.websocket.sock
    if reader == "answering a close":
        stuck.server.send_close()
        _wait_until(lambda: connection.connected is False)
    elif reader == "closing":
        # close() on another thread got as far as this.
        stuck.websocket.keep_running = False
        stuck.server.send({"type": "keepalive"})
        _wait_until(lambda: connection.connected is False)

    if how == "shutdown":
        closing = threading.Thread(target=stuck.pool.end, daemon=True)
    else:
        closing = threading.Thread(
            target=stuck.pool.remove_streamer_topics,
            args=(stuck.topic.streamer,),
            daemon=True,
        )
    closing.start()

    for thread in [closing, *stuck.threads]:
        thread.join(5)
        assert not thread.is_alive()


def test_a_send_that_hangs_fails_by_itself(blocked):
    stuck = blocked(answer_seconds=1)
    sender = next(t for t in stuck.threads if t.name.endswith("sender"))

    sender.join(10)

    assert not sender.is_alive()
    assert stuck.websocket.is_closed is True


def test_the_sending_thread_keeps_the_order_and_ends_with_the_socket(sent, monkeypatch):
    _, websocket = _connected(sent, monkeypatch, _user_topic())
    sent.flush()
    sent.clear()
    sender = threading.Thread(target=REAL_SEND_REQUESTS, args=(websocket,), daemon=True)
    sender.start()

    for channel in range(20):
        websocket.listen(_channel_topic(str(channel)), TOKEN)
    _wait_until(lambda: len(sent) == 20)

    assert [frame["subscribe"]["pubsub"]["topic"] for _, frame in sent] == [
        f"video-playback-by-id.{channel}" for channel in range(20)
    ]
    websocket.is_closed = True
    sender.join(5)
    assert not sender.is_alive()


def test_a_failed_send_stops_the_ping_clock(sent, monkeypatch):
    _, websocket = _connected(sent, monkeypatch, _channel_topic())
    websocket.last_ping = 0
    websocket.ping()
    assert websocket.last_ping > 0

    def failing_send(self, data):
        raise WebSocketConnectionClosedException("closed")

    monkeypatch.setattr(WebSocketApp, "send", failing_send)
    websocket.last_ping = 0
    websocket.listen(_channel_topic("43"), TOKEN)
    sent.flush()
    websocket.ping()

    assert websocket.is_closed is True
    assert websocket.last_ping == 0


def test_a_reconnect_opens_hermes_again_and_asks_for_every_topic(
    sent, monkeypatch, caplog
):
    topics = [_user_topic(), _channel_topic()]
    pool, old = _connected(sent, monkeypatch, *topics)
    monkeypatch.setattr(f"{POOL_MODULE}.time.sleep", lambda _: None)
    monkeypatch.setattr(f"{POOL_MODULE}.internet_connection_available", lambda: True)
    sent.clear()

    with caplog.at_level(logging.INFO):
        WebSocketsPool.handle_reconnection(old)
    replacement = pool.ws[0]
    assert type(replacement) is TwitchHermesWebSocket and replacement is not old
    # The handshake isn't done: the topics wait for it.
    assert sent == []
    _shake_hands(replacement, sent, monkeypatch)

    assert [f["subscribe"]["pubsub"]["topic"] for f in _frames(sent, "subscribe")] == [
        str(topic) for topic in topics
    ]
    assert "Reconnecting to Twitch Hermes server" in caplog.text


# --- the option ------------------------------------------------------------


@pytest.mark.parametrize(
    "value, expected",
    [("pubsub", "pubsub"), ("hermes", "hermes"), (" Hermes\n", "hermes")],
)
def test_push_transport_values_are_normalized(caplog, value, expected):
    assert _normalize_push_transport(value) == expected
    assert caplog.text == ""


@pytest.mark.parametrize("value", ["", "irc", None, 1, True, ["hermes"]])
def test_an_invalid_push_transport_uses_pubsub(caplog, value):
    assert _normalize_push_transport(value) == "pubsub"
    assert (
        'push_transport must be "pubsub" or "hermes"; '
        'using the default value "pubsub"'
    ) in caplog.text


@pytest.mark.parametrize("transport", [None, "pubsub", "hermes"])
def test_mine_passes_push_transport_to_run(monkeypatch, transport):
    received = {}
    miner = TwitchChannelPointsMiner.__new__(TwitchChannelPointsMiner)
    miner.running = False
    miner.twitch = SimpleNamespace(restart_requested=None)
    monkeypatch.setattr(
        TwitchChannelPointsMiner, "run", lambda self, **kwargs: received.update(kwargs)
    )

    miner.mine(**({} if transport is None else {"push_transport": transport}))

    assert received["push_transport"] == (transport or "pubsub")


def test_run_sets_the_transport_before_it_makes_the_pool():
    source = inspect.getsource(TwitchChannelPointsMiner.run)

    set_at = source.index(
        "self.twitch.push_transport = _normalize_push_transport(push_transport)"
    )
    assert set_at < source.index("self.ws_pool = WebSocketsPool(")


def test_twitch_starts_with_pubsub(monkeypatch, tmp_path):
    # Twitch creates its cookie directory relative to the working directory.
    monkeypatch.chdir(tmp_path)
    factory = SimpleNamespace(create=lambda session: SimpleNamespace())

    assert Twitch("me", "agent", gql_factory=factory).push_transport == "pubsub"
