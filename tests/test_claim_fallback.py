"""The bonus-claim fallback for when PubSub can't deliver claims (#565)."""

import importlib
import json
import logging
from types import SimpleNamespace

import pytest

from TwitchChannelPointsMiner.classes.entities.PubsubTopic import PubsubTopic
from TwitchChannelPointsMiner.classes.TwitchWebSocket import TwitchWebSocket
from TwitchChannelPointsMiner.classes.WebSocketsPool import WebSocketsPool
from tests.test_twitch_drop_claim import bare_twitch

twitch_module = importlib.import_module("TwitchChannelPointsMiner.classes.Twitch")
Twitch = twitch_module.Twitch


def _pool():
    # A refusal's ERR_BADAUTH log names the account.
    twitch = SimpleNamespace(twitch_login=SimpleNamespace(username="me"))
    return WebSocketsPool(twitch=twitch, streamers=[], events_predictions={})


def _socket(pool, *topics, opened=True):
    websocket = TwitchWebSocket(len(pool.ws), pool, "wss://example.invalid")
    websocket.topics.extend(topics)
    websocket.is_opened = opened
    websocket.send = lambda request: True
    pool.ws.append(websocket)
    return websocket


def _claims_topic():
    return PubsubTopic("community-points-user-v1", user_id="1")


def _channel_topic():
    return PubsubTopic(
        "video-playback-by-id", streamer=SimpleNamespace(channel_id="42")
    )


def _listen(websocket, topic):
    websocket.listen(topic, "token")
    return next(
        nonce for nonce, name in websocket.listen_nonces.items() if name == str(topic)
    )


def _respond(websocket, nonce, error=""):
    WebSocketsPool.on_message(
        websocket, json.dumps({"type": "RESPONSE", "nonce": nonce, "error": error})
    )


# --- WebSocketsPool.claims_push_available ---------------------------------


def test_claims_push_is_available_from_an_open_socket_holding_the_topic():
    pool = _pool()
    _socket(pool, _channel_topic())
    _socket(pool, _claims_topic())

    assert pool.claims_push_available() is True


def test_claims_push_is_available_while_no_socket_holds_the_topic():
    pool = _pool()
    _socket(pool, _channel_topic(), opened=False)

    assert pool.claims_push_available() is True


@pytest.mark.parametrize(
    "state",
    [
        {"is_opened": False},
        {"is_closed": True},
        {"is_reconnecting": True},
    ],
)
def test_claims_push_is_down_while_the_socket_holding_the_topic_is(state):
    pool = _pool()
    websocket = _socket(pool, _claims_topic())
    for name, value in state.items():
        setattr(websocket, name, value)

    assert pool.claims_push_available() is False


def test_a_refused_claims_topic_counts_as_down_until_it_is_accepted(caplog):
    pool = _pool()
    topic = _claims_topic()
    websocket = _socket(pool, topic)

    with caplog.at_level(logging.ERROR):
        _respond(websocket, _listen(websocket, topic), error="ERR_BADAUTH")
    assert pool.claims_push_available() is False

    _respond(websocket, _listen(websocket, topic))
    assert pool.claims_push_available() is True
    assert websocket.listen_nonces == {}


def test_a_response_to_an_unknown_nonce_changes_nothing():
    pool = _pool()
    websocket = _socket(pool, _claims_topic())

    _respond(websocket, "unknown", error="ERR_BADAUTH")

    assert pool.claims_push_available() is True


# --- Twitch._poll_bonus_claims_without_push --------------------------------


def _fallback(monkeypatch):
    twitch = bare_twitch(monkeypatch)
    twitch.running = True
    clock = {"now": 1000.0}
    monkeypatch.setattr(twitch_module.time, "monotonic", lambda: clock["now"])
    loaded = []
    monkeypatch.setattr(
        Twitch,
        "load_channel_points_context",
        lambda self, streamer, claim=True: loaded.append(streamer.username),
    )
    state = Twitch._MinuteWatchedLoopState()
    streamers = [
        SimpleNamespace(username="watched", is_watching=True, is_online=True),
        SimpleNamespace(username="idle", is_watching=False, is_online=True),
        SimpleNamespace(username="offline", is_watching=True, is_online=False),
    ]
    push = {"available": False}

    def poll(advance=0):
        clock["now"] += advance
        twitch._poll_bonus_claims_without_push(
            streamers, state, lambda: push["available"]
        )

    return poll, loaded, push, state


def test_the_watched_channels_are_checked_once_pubsub_is_down_long_enough(
    monkeypatch, caplog
):
    poll, loaded, _push, _state = _fallback(monkeypatch)

    with caplog.at_level(logging.WARNING):
        poll()
        # A routine reconnect takes about a minute: nothing yet.
        poll(advance=twitch_module.BONUS_POLL_AFTER_SECONDS - 1)
        assert loaded == []
        poll(advance=1)

    # Only the channel being watched and online.
    assert loaded == ["watched"]
    assert "checking the watched channels for a bonus every minute" in caplog.text


def test_the_watched_channels_are_checked_once_a_minute(monkeypatch):
    poll, loaded, _push, _state = _fallback(monkeypatch)
    poll()
    poll(advance=twitch_module.BONUS_POLL_AFTER_SECONDS)

    # The watcher's cycles come about every 20 seconds.
    poll(advance=20)
    poll(advance=20)
    assert loaded == ["watched"]
    poll(advance=20)
    assert loaded == ["watched", "watched"]


def test_the_check_stops_once_pubsub_delivers_claims_again(monkeypatch, caplog):
    poll, loaded, push, state = _fallback(monkeypatch)
    poll()
    poll(advance=twitch_module.BONUS_POLL_AFTER_SECONDS)
    assert loaded == ["watched"]

    push["available"] = True
    with caplog.at_level(logging.INFO):
        poll(advance=twitch_module.BONUS_POLL_SECONDS)

    assert loaded == ["watched"]
    assert state.bonus_polling is False
    assert "PubSub delivers bonus claims again" in caplog.text

    # Down again: it waits the whole delay again.
    push["available"] = False
    poll(advance=1)
    poll(advance=twitch_module.BONUS_POLL_AFTER_SECONDS - 1)
    assert loaded == ["watched"]


def test_a_short_outage_is_not_polled(monkeypatch):
    poll, loaded, push, _state = _fallback(monkeypatch)
    poll()
    push["available"] = True
    poll(advance=60)
    push["available"] = False
    poll(advance=1)
    poll(advance=twitch_module.BONUS_POLL_AFTER_SECONDS - 1)

    assert loaded == []


def test_a_failed_check_does_not_stop_the_others(monkeypatch):
    twitch = bare_twitch(monkeypatch)
    twitch.running = True
    clock = {"now": 1000.0}
    monkeypatch.setattr(twitch_module.time, "monotonic", lambda: clock["now"])
    loaded = []

    def load(self, streamer, claim=True):
        if streamer.username == "first":
            raise RuntimeError("Twitch is down")
        loaded.append(streamer.username)

    monkeypatch.setattr(Twitch, "load_channel_points_context", load)
    state = Twitch._MinuteWatchedLoopState()
    streamers = [
        SimpleNamespace(username=name, is_watching=True, is_online=True)
        for name in ("first", "second")
    ]
    twitch._poll_bonus_claims_without_push(streamers, state, lambda: False)
    clock["now"] += twitch_module.BONUS_POLL_AFTER_SECONDS
    twitch._poll_bonus_claims_without_push(streamers, state, lambda: False)

    assert loaded == ["second"]


def test_without_a_push_check_nothing_is_polled(monkeypatch):
    poll, loaded, _push, state = _fallback(monkeypatch)
    twitch = bare_twitch(monkeypatch)

    twitch._poll_bonus_claims_without_push([], state, None)

    assert loaded == []
    assert state.claims_push_down_since is None


def test_the_minute_watcher_runs_the_fallback_each_cycle(monkeypatch):
    twitch = bare_twitch(monkeypatch)
    twitch.running = True
    checks = []
    monkeypatch.setattr(
        Twitch, "_send_minute_watched_cycle", lambda self, *a, **k: None
    )

    def sleep(self, seconds, chunk_size=3):
        self.running = False

    monkeypatch.setattr(Twitch, "_Twitch__chuncked_sleep", sleep)

    twitch.send_minute_watched_events(
        [], [], claims_push_available=lambda: checks.append(True) or True
    )

    assert checks == [True]
