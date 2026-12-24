"""MINE_CONFIG["push_transport"] = "hermes" (#565): live events over the socket
Twitch's web client uses, handed to the pool's handlers as PubSub frames.

The connection is faked at WebSocketApp.send (what goes out) and at the
socket's own on_open/on_message callbacks (what comes in), so the pool, the
socket and the message handling are the real ones.
"""

import inspect
import json
import logging
import threading
import time
from types import SimpleNamespace

import pytest
from websocket import WebSocketApp, WebSocketConnectionClosedException

from TwitchChannelPointsMiner import TwitchChannelPointsMiner
from TwitchChannelPointsMiner.classes.entities.PubsubTopic import PubsubTopic
from TwitchChannelPointsMiner.classes.Twitch import Twitch
from TwitchChannelPointsMiner.classes.TwitchHermesWebSocket import (
    TwitchHermesWebSocket,
)
from TwitchChannelPointsMiner.classes.TwitchWebSocket import TwitchWebSocket
from TwitchChannelPointsMiner.classes.WebSocketsPool import WebSocketsPool
from TwitchChannelPointsMiner.TwitchChannelPointsMiner import _normalize_push_transport

TOKEN = "hermes-oauth-token-0123456789"
POOL_MODULE = "TwitchChannelPointsMiner.classes.WebSocketsPool"


@pytest.fixture
def sent(monkeypatch):
    """Every frame sent, as (socket, frame); no thread connects."""
    frames = []
    monkeypatch.setattr(
        WebSocketApp, "send", lambda self, data: frames.append((self, json.loads(data)))
    )
    monkeypatch.setattr(WebSocketApp, "close", lambda self, **kwargs: None)
    monkeypatch.setattr(WebSocketsPool, "_WebSocketsPool__start", lambda *_: None)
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
    assert "most likely you have an outdated cookie file" in caplog.text
    assert websocket.refused_topics == {"community-points-user-v1.1"}
    assert pool.claims_push_available() is False


def test_a_socket_closed_before_it_connected_is_closed_on_connect(sent, monkeypatch):
    pool = _pool()
    pool.submit(_channel_topic())
    websocket = pool.ws[0]
    pool.end()
    closed = []
    monkeypatch.setattr(WebSocketApp, "close", lambda self, **_: closed.append(self))

    websocket.on_open(websocket)

    assert closed == [websocket]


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


def test_a_revoked_claims_topic_counts_as_down(sent, monkeypatch, caplog):
    pool, websocket = _connected(sent, monkeypatch, _user_topic())
    (request,) = _frames(sent, "subscribe")
    _answer(websocket, request)
    assert pool.claims_push_available() is True

    with caplog.at_level(logging.WARNING):
        _receive(
            websocket,
            "subscriptionRevocation",
            {"subscription": {"id": request["subscribe"]["id"]}},
        )

    assert pool.claims_push_available() is False
    assert "Hermes ended the subscription to community-points-user-v1.1" in caplog.text


# --- health and reconnects -------------------------------------------------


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
