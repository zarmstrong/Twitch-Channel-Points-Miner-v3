"""MINE_CONFIG["push_transport"] = "hermes" (#565): live events over the socket
Twitch's web client uses, handed to the pool's handlers as PubSub frames.

The connection is faked at WebSocketApp.send (what goes out) and at the
socket's own on_open/on_message callbacks (what comes in), so the pool, the
socket and the message handling are the real ones.
"""

import importlib
import inspect
import json
import logging
import socket
import threading
import time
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
TOKEN = "hermes-oauth-token-0123456789"
twitch_module = importlib.import_module("TwitchChannelPointsMiner.classes.Twitch")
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
    # Asking again can't help a refused login.
    websocket.ping()
    assert len(_frames(sent, "subscribe")) == 2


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


@pytest.mark.parametrize("wanted", [True, False])
def test_a_topic_hermes_still_sends_is_taken_over(sent, monkeypatch, caplog, wanted):
    # An unsubscribe Hermes didn't carry out, and the channel added again: it
    # refuses the new subscription and names the old one.
    topic = _channel_topic()
    _, websocket = _connected(sent, monkeypatch, topic)
    (first,) = _frames(sent, "subscribe")
    old_id = first["subscribe"]["id"]
    _answer(websocket, first)
    websocket.unlisten(topic, TOKEN)
    websocket.listen(topic, TOKEN)
    _, second = _frames(sent, "subscribe")
    if not wanted:
        websocket.unlisten(topic, TOKEN)
    sent.clear()
    delivered = []
    websocket.pool_on_message = lambda ws, message: delivered.append(
        json.loads(message)
    )

    _receive(
        websocket,
        "subscribeResponse",
        {
            "subscription": {"id": second["subscribe"]["id"]},
            "SUB004": {"existingSubscriptionId": old_id},
            "result": "error",
            "error": "duplicate subscription",
            "errorCode": "SUB004",
        },
        parentId=second["id"],
    )
    _notify(websocket, old_id, {"type": "viewcount"})

    if wanted:
        assert websocket.can_deliver(topic) is True
        assert [frame["type"] for frame in delivered] == ["RESPONSE", "MESSAGE"]
        assert delivered[0]["error"] == ""
        assert sent == []
    else:
        assert delivered == []
        (unsubscribe,) = _frames(sent, "unsubscribe")
        assert unsubscribe["unsubscribe"] == {"id": old_id}
    websocket.ping()
    assert _frames(sent, "subscribe") == []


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


def test_topics_refused_while_cancelled_ones_filled_the_connection_are_retried(
    sent, monkeypatch
):
    # A reload that swaps channels before Hermes answered the first ones: the
    # cancelled subscriptions still count there, up to 150 per connection.
    old = [_channel_topic(str(n)) for n in range(100)]
    pool, websocket = _connected(sent, monkeypatch, *old)
    for topic in old[1:]:
        pool.remove_streamer_topics(topic.streamer)
    new = [_channel_topic(str(n)) for n in range(1000, 1099)]
    for topic in new:
        pool.submit(topic)
    assert len(pool.ws) == 1

    held, seen = set(), 0

    def hermes_answers():
        nonlocal seen
        while seen < len(sent):
            frame = sent[seen][1]
            seen += 1
            if frame["type"] == "unsubscribe":
                held.discard(frame["unsubscribe"]["id"])
            elif frame["type"] == "subscribe":
                if len(held) >= 150:
                    _answer(websocket, frame, "error", "SUB006", "too many")
                else:
                    held.add(frame["subscribe"]["id"])
                    late.append(frame)
        while late:
            _answer(websocket, late.pop(0))

    late = []
    hermes_answers()
    hermes_answers()
    assert len(websocket.refused_topics) == 49

    websocket.ping()
    hermes_answers()

    assert websocket.refused_topics == set()
    assert {name for name, s in websocket.subscriptions.items() if s.confirmed} == {
        str(topic) for topic in [old[0], *new]
    }
    assert held == {s.id for s in websocket.subscriptions.values()}


def test_a_connection_that_stays_full_is_replaced(sent, monkeypatch):
    # Hermes didn't carry out the unsubscribes: the subscriptions it keeps
    # fill the connection, and asking again can't change that.
    kept, late = _channel_topic("1"), _channel_topic("2")
    _, websocket = _connected(sent, monkeypatch, kept, late)
    first, _ = _frames(sent, "subscribe")
    _answer(websocket, first)
    for _ in range(3):
        request = _frames(sent, "subscribe")[-1]
        _answer(websocket, request, "error", "SUB006", "too many subscriptions")
        websocket.last_ping = 0
        for _ in range(4):
            websocket.ping()
        # The main loop reconnects a socket whose last_ping gets old.
        assert websocket.last_ping == 0

    # Room again in time: healthy.
    _answer(websocket, _frames(sent, "subscribe")[-1])
    websocket.ping()
    assert websocket.last_ping > 0


def test_a_removed_topic_no_longer_makes_a_full_connection_unhealthy(sent, monkeypatch):
    topic = _channel_topic()
    pool, websocket = _connected(sent, monkeypatch, _user_topic(), topic)
    user, channel = _frames(sent, "subscribe")
    _answer(websocket, user)
    _answer(websocket, channel, "error", "SUB006", "too many subscriptions")
    pool.remove_streamer_topics(topic.streamer)
    websocket.last_ping = 0

    websocket.ping()

    assert websocket.last_ping > 0


def test_a_refused_topic_is_retried_for_good_but_ever_less_often(sent, monkeypatch):
    _, websocket = _connected(sent, monkeypatch, _channel_topic())
    asked_at = []
    for ping in range(1, 95):
        requests = _frames(sent, "subscribe")
        if len(requests) > len(asked_at):
            asked_at.append(ping - 1)
            _answer(websocket, requests[-1], "error", "SUB006", "full")
        websocket.ping()

    # In pings: 1, 2, 4, 8, 16 and then 20 after the refusal before.
    assert asked_at == [0, 1, 3, 7, 15, 31, 51, 71, 91]


def test_each_revocation_after_a_recovery_is_retried_at_the_next_ping(
    sent, monkeypatch
):
    _, websocket = _connected(sent, monkeypatch, _channel_topic())
    for round_number in range(1, 5):
        requests = _frames(sent, "subscribe")
        assert len(requests) == round_number
        _answer(websocket, requests[-1])
        _receive(
            websocket,
            "subscriptionRevocation",
            {"subscription": {"id": requests[-1]["subscribe"]["id"]}},
        )
        websocket.ping()


def test_an_unanswered_subscribe_ends_in_a_reconnect(sent, monkeypatch):
    # Keepalives go on, so nothing else shows that the topic is missing.
    pool, websocket = _connected(sent, monkeypatch, _user_topic(), _channel_topic())
    user, channel = _frames(sent, "subscribe")
    _answer(websocket, channel)
    websocket.last_ping = 0
    websocket.ping()
    assert websocket.last_ping > 0

    websocket.subscriptions["community-points-user-v1.1"].asked_at -= 61
    websocket.last_ping = 0
    websocket.ping()
    # The main loop reconnects a socket whose last_ping gets old.
    assert websocket.last_ping == 0
    assert pool.claims_push_available() is False

    _answer(websocket, user)
    websocket.ping()
    assert websocket.last_ping > 0
    assert pool.claims_push_available() is True


def test_a_removed_topic_is_not_retried(sent, monkeypatch):
    topic = _channel_topic()
    pool, websocket = _connected(sent, monkeypatch, topic, _user_topic())
    _answer(websocket, _frames(sent, "subscribe")[0], "error", "SUB006", "full")

    pool.remove_streamer_topics(topic.streamer)
    websocket.ping()

    assert len(_frames(sent, "subscribe")) == 2


def test_a_revoked_claims_topic_counts_as_down_until_it_is_back(
    sent, monkeypatch, caplog
):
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
    assert (
        "Hermes ended the subscription to community-points-user-v1.1; "
        "the miner will ask for it again"
    ) in caplog.text

    websocket.ping()
    _, again = _frames(sent, "subscribe")
    _answer(websocket, again)
    assert pool.claims_push_available() is True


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


def test_a_hanging_send_holds_up_no_other_thread(sent, monkeypatch):
    # A send on a dead connection can hang until the socket is aborted. The
    # minute watcher asks about claims, the reader thread gets messages and
    # a reload retires channels meanwhile.
    gone = _channel_topic("2")
    pool, websocket = _connected(sent, monkeypatch, _user_topic(), gone)
    user, channel = _frames(sent, "subscribe")
    _answer(websocket, user)
    _answer(websocket, channel)
    delivered = []
    websocket.pool_on_message = lambda ws, message: delivered.append(message)
    hanging, release = threading.Event(), threading.Event()
    record = WebSocketApp.send

    def hang(self, data):
        if not hanging.is_set():
            hanging.set()
            assert release.wait(20)
        record(self, data)

    monkeypatch.setattr(WebSocketApp, "send", hang)
    sent.clear()
    sender = threading.Thread(target=websocket.listen, args=(_channel_topic("3"),))
    sender.start()
    assert hanging.wait(5)
    results = []

    def others():
        results.append(pool.claims_push_available())
        _notify(websocket, user["subscribe"]["id"], {"type": "points-earned"})
        pool.remove_streamer_topics(gone.streamer)
        websocket.ping()
        results.append("done")

    other = threading.Thread(target=others, daemon=True)
    other.start()
    other.join(5)
    finished = list(results)
    release.set()
    sender.join(5)
    other.join(5)

    assert finished == [True, "done"]
    assert len(delivered) == 1
    # What was decided meanwhile goes out after it, in order.
    assert [frame["type"] for _, frame in sent] == ["subscribe", "unsubscribe"]
    assert list(websocket.requests) == []


def test_a_send_that_hangs_too_long_is_cut_off(sent, monkeypatch, caplog):
    # A real socket whose other end reads nothing: the unsubscribe blocks in
    # it, on the thread that retires the channel.
    topic = _channel_topic()
    pool, websocket = _connected(sent, monkeypatch, _user_topic(), topic)
    for request in _frames(sent, "subscribe"):
        _answer(websocket, request)
    near, far = socket.socketpair()
    connection = WebSocket()
    connection.sock, connection.connected = near, True
    websocket.sock = connection
    # The id is what an unsubscribe carries.
    websocket.subscriptions[str(topic)].id = "7" * 8_000_000
    monkeypatch.setattr(WebSocketApp, "send", REAL_SEND)
    retiring = threading.Thread(
        target=pool.remove_streamer_topics, args=(topic.streamer,), daemon=True
    )
    try:
        retiring.start()
        _wait_until(lambda: websocket.send_started is not None)
        retiring.join(0.3)
        assert retiring.is_alive()

        websocket.ping()
        retiring.join(0.3)
        # Not while it may still get through.
        assert retiring.is_alive()

        websocket.send_started -= 61
        with caplog.at_level(logging.WARNING):
            websocket.ping()
        retiring.join(5)
        assert not retiring.is_alive()
    finally:
        near.close()
        far.close()

    assert websocket.is_closed is True
    assert websocket.send_started is None
    assert "A send to Hermes hangs; reconnecting" in caplog.text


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
