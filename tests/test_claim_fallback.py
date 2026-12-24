"""The bonus-claim fallback for when PubSub can't deliver claims (#565)."""

import importlib
import json
import logging
import threading
from types import SimpleNamespace

import pytest

from TwitchChannelPointsMiner.classes.CopyOnWriteList import CopyOnWriteList
from TwitchChannelPointsMiner.classes.entities.PubsubTopic import PubsubTopic
from TwitchChannelPointsMiner.classes.TwitchWebSocket import TwitchWebSocket
from TwitchChannelPointsMiner.classes.WebSocketsPool import WebSocketsPool
from tests.test_twitch_drop_claim import bare_twitch

twitch_module = importlib.import_module("TwitchChannelPointsMiner.classes.Twitch")
Twitch = twitch_module.Twitch


class _BalanceNamespace(SimpleNamespace):
    def set_balance(self, balance, era=None):
        self.channel_points = balance
        return True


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
        "_Twitch__claim_bonus_without_push",
        lambda self, streamer, _streamers: loaded.append(streamer.username),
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

    def load(self, streamer, _streamers):
        if streamer.username == "first":
            raise RuntimeError("Twitch is down")
        loaded.append(streamer.username)

    monkeypatch.setattr(Twitch, "_Twitch__claim_bonus_without_push", load)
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


# --- The fallback's read, through the real GQL class -----------------------


def _context_payload(available_claim):
    return {
        "data": {
            "community": {
                "channel": {
                    "self": {
                        "communityPoints": {
                            "balance": 1234,
                            "activeMultipliers": [],
                            "availableClaim": available_claim,
                        }
                    },
                    "communityPointsSettings": {"goals": []},
                }
            }
        },
        "extensions": {"operationName": "ChannelPointsContext"},
    }


def _real_gql_fallback(monkeypatch, post):
    from TwitchChannelPointsMiner.classes.gql.Integration import GQL
    from tests.test_gql import client_session

    twitch = bare_twitch(monkeypatch)
    twitch.running = True
    twitch.gql = GQL(client_session(), post_request=post)
    clock = {"now": 1000.0}
    monkeypatch.setattr(twitch_module.time, "monotonic", lambda: clock["now"])
    claims = []
    contributions = []
    monkeypatch.setattr(
        Twitch,
        "claim_bonus",
        lambda self, streamer, claim_id, **_retries: claims.append(
            (streamer.username, claim_id)
        ),
    )
    monkeypatch.setattr(
        Twitch,
        "contribute_to_community_goals",
        lambda self, streamer: contributions.append(streamer.username),
    )
    # The miner shares a CopyOnWriteList, which retirement shrinks in place.
    streamers = CopyOnWriteList(
        _BalanceNamespace(
            username=name,
            channel_id=f"id-{name}",
            is_watching=True,
            is_online=True,
            channel_points=0,
            settings=SimpleNamespace(community_goals=True),
            explicitly_configured=True,
            from_followers=False,
            from_category=False,
            from_badge_campaign=False,
            mark_chat_retired=lambda: None,
            retire_chat=lambda: None,
        )
        for name in ("first", "second")
    )
    state = Twitch._MinuteWatchedLoopState()

    def poll():
        twitch._poll_bonus_claims_without_push(streamers, state, lambda: False)
        clock["now"] += twitch_module.BONUS_POLL_AFTER_SECONDS
        twitch._poll_bonus_claims_without_push(streamers, state, lambda: False)

    return twitch, streamers, claims, contributions, poll


def test_a_stalled_read_is_not_retried_after_the_miner_stops(monkeypatch, caplog):
    import requests

    requests_sent = []
    holder = {}

    def post(url, json, headers):
        requests_sent.append(json["variables"]["channelLogin"])
        holder["twitch"].running = False
        raise requests.Timeout("read timed out")

    twitch, _streamers, claims, contributions, poll = _real_gql_fallback(
        monkeypatch, post
    )
    holder["twitch"] = twitch

    with caplog.at_level(logging.DEBUG):
        poll()

    # One request in all: no retry, no claim, no goal, no next channel.
    assert requests_sent == ["first"]
    assert claims == []
    assert contributions == []
    # A failed read is not an error: the next pass reads it again.
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


def test_a_stalled_claim_is_not_retried_after_the_miner_stops(monkeypatch, caplog):
    # The read offers a bonus; the claim stalls while the miner stops. The
    # real claim_bonus and GQL send one claim, and no read follows it.
    import requests

    from tests.test_gql import FakeResponse

    real_claim_bonus = Twitch.claim_bonus
    holder, sent = {}, []

    def post(url, json, headers):
        operation = json["operationName"]
        sent.append(operation)
        if operation == "ChannelPointsContext":
            return FakeResponse(_context_payload({"id": "bonus"}))
        holder["twitch"].running = False
        raise requests.Timeout("claim timed out")

    twitch, streamers, _claims, _contributions, poll = _real_gql_fallback(
        monkeypatch, post
    )
    holder["twitch"] = twitch
    for streamer in streamers:
        streamer.channel_id = "42"
    monkeypatch.setattr(Twitch, "claim_bonus", real_claim_bonus)
    monkeypatch.setattr(twitch_module.time, "sleep", lambda _seconds: None)

    with caplog.at_level(logging.DEBUG):
        poll()

    assert sent == ["ChannelPointsContext", "ClaimCommunityPoints"]


def test_other_bonus_claims_keep_the_shared_retries(monkeypatch):
    # Only the fallback passes its own strategy: PubSub's claim doesn't.
    twitch = bare_twitch(monkeypatch)
    calls = []
    twitch.gql = SimpleNamespace(
        claim_community_points=lambda *args, **kwargs: calls.append((args, kwargs))
    )

    twitch.claim_bonus(SimpleNamespace(channel_id="42"), "bonus")

    assert calls == [(("42", "bonus"), {})]


def test_a_failed_read_is_logged_at_debug_and_the_next_channel_is_read(
    monkeypatch, caplog
):
    import requests

    from tests.test_gql import FakeResponse

    requests_sent = []

    def post(url, json, headers):
        login = json["variables"]["channelLogin"]
        requests_sent.append(login)
        if login == "first":
            raise requests.Timeout("read timed out")
        return FakeResponse(_context_payload({"id": "claim-2"}))

    _twitch, streamers, claims, _contributions, poll = _real_gql_fallback(
        monkeypatch, post
    )

    with caplog.at_level(logging.DEBUG):
        poll()

    assert requests_sent == ["first", "second"]
    assert claims == [("second", "claim-2")]
    assert streamers[1].channel_points == 1234
    assert "Unable to check first for a bonus" in caplog.text
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


def test_a_channel_retired_during_its_read_is_not_claimed(monkeypatch, caplog):
    # #612: the read is in flight when the channel is retired. Its answer
    # offers a bonus, but the channel gets no claim and no balance update.
    from tests.test_gql import FakeResponse

    holder, requests_sent = {}, []

    def post(url, json, headers):
        login = json["variables"]["channelLogin"]
        requests_sent.append(login)
        streamers = holder["streamers"]
        if login == "first":
            streamers.remove(streamers[0])
        return FakeResponse(_context_payload({"id": f"claim-{login}"}))

    _twitch, streamers, claims, _contributions, poll = _real_gql_fallback(
        monkeypatch, post
    )
    holder["streamers"] = streamers
    first = streamers[0]

    with caplog.at_level(logging.DEBUG):
        poll()

    assert first not in streamers
    assert requests_sent == ["first", "second"]
    assert claims == [("second", "claim-second")]
    assert first.channel_points == 0
    assert "first was removed during its bonus check" in caplog.text


def test_a_channel_retired_before_its_turn_in_the_pass_is_not_read(monkeypatch):
    # #612: the pass's snapshot still holds a channel retired while an
    # earlier channel was being read; it gets no read and no claim.
    from tests.test_gql import FakeResponse

    holder, requests_sent = {}, []

    def post(url, json, headers):
        login = json["variables"]["channelLogin"]
        requests_sent.append(login)
        streamers = holder["streamers"]
        if login == "first":
            streamers.remove(streamers[1])
        return FakeResponse(_context_payload({"id": f"claim-{login}"}))

    _twitch, streamers, claims, _contributions, poll = _real_gql_fallback(
        monkeypatch, post
    )
    holder["streamers"] = streamers
    second = streamers[1]

    poll()

    assert second not in streamers
    # The retired object keeps is_watching, so only the list says it's gone.
    assert second.is_watching is True
    assert requests_sent == ["first"]
    assert claims == [("first", "claim-first")]


def test_a_channel_removed_by_a_reload_during_its_read_is_not_claimed(monkeypatch):
    # #612 through a real retirement path: remove_streamers on a reload,
    # sharing the miner's list with the minute watcher as the miner does.
    from tests.test_gql import FakeResponse
    from TwitchChannelPointsMiner.TwitchChannelPointsMiner import (
        TwitchChannelPointsMiner,
    )

    holder, requests_sent = {}, []

    def post(url, json, headers):
        login = json["variables"]["channelLogin"]
        requests_sent.append(login)
        if login == "first":
            TwitchChannelPointsMiner.remove_streamers(holder["miner"], ["first"])
        return FakeResponse(_context_payload({"id": f"claim-{login}"}))

    _twitch, streamers, claims, _contributions, poll = _real_gql_fallback(
        monkeypatch, post
    )
    removed_topics = []
    holder["miner"] = SimpleNamespace(
        running=True,
        ws_pool=SimpleNamespace(remove_streamer_topics=removed_topics.append),
        config_reload_lock=threading.Lock(),
        streamers=streamers,
        original_streamers=[0, 0],
        _record_daily_report_retirements=lambda retained: None,
    )
    first = streamers[0]

    poll()

    # The reload really retired it, from the very list the pass iterates.
    assert removed_topics == [first]
    assert [streamer.username for streamer in streamers] == ["second"]
    assert requests_sent == ["first", "second"]
    assert claims == [("second", "claim-second")]


def test_a_channel_retired_while_waiting_for_a_read_slot_is_not_read(monkeypatch):
    # #612 review round 1: the read slots (channel_points_semaphore) are
    # busy, and the channel is retired while its read waits for one.
    from tests.test_gql import FakeResponse

    requests_sent = []

    def post(url, json, headers):
        login = json["variables"]["channelLogin"]
        requests_sent.append(login)
        return FakeResponse(_context_payload({"id": f"claim-{login}"}))

    twitch, streamers, claims, _contributions, poll = _real_gql_fallback(
        monkeypatch, post
    )
    first = streamers[0]

    class _SlotFreedAfterRetirement:
        def __enter__(self):
            # The first acquire waits while first is retired.
            if first in streamers:
                streamers.remove(first)
            return self

        def __exit__(self, *exc):
            return False

    twitch.channel_points_semaphore = _SlotFreedAfterRetirement()

    poll()

    assert first not in streamers
    assert requests_sent == ["second"]
    assert claims == [("second", "claim-second")]


class _RetiredOnBalanceUpdate:
    """A channel retired by another thread just as its balance is stored:
    after the post-read check, before the claim."""

    def __init__(self, streamers, **fields):
        self.__dict__.update(fields)
        self._streamers = streamers
        self._points = 0

    @property
    def channel_points(self):
        return self._points

    @channel_points.setter
    def channel_points(self, value):
        self._points = value
        if self in self._streamers:
            self._streamers.remove(self)

    def set_balance(self, balance, era=None):
        self.channel_points = balance
        return True


def test_a_channel_retired_after_the_read_check_is_still_not_claimed(monkeypatch):
    # #612 review round 1: the retirement check is repeated as late as
    # possible, right before the claim request.
    from tests.test_gql import FakeResponse

    def post(url, json, headers):
        login = json["variables"]["channelLogin"]
        return FakeResponse(_context_payload({"id": f"claim-{login}"}))

    _twitch, streamers, claims, _contributions, poll = _real_gql_fallback(
        monkeypatch, post
    )
    template = streamers[0]
    first = _RetiredOnBalanceUpdate(
        streamers,
        username="first",
        channel_id="id-first",
        is_watching=True,
        is_online=True,
        settings=template.settings,
    )
    streamers[:] = [first, streamers[1]]

    poll()

    assert first not in streamers
    assert first.channel_points == 1234
    assert claims == [("second", "claim-second")]


def test_the_fallback_claims_the_bonus_and_leaves_the_goals_alone(monkeypatch):
    from tests.test_gql import FakeResponse

    def post(url, json, headers):
        return FakeResponse(_context_payload({"id": "claim-1"}))

    _twitch, _streamers, claims, contributions, poll = _real_gql_fallback(
        monkeypatch, post
    )

    poll()

    assert claims == [("first", "claim-1"), ("second", "claim-1")]
    assert contributions == []


def test_the_fallback_runs_and_the_loop_sleeps_when_the_cycle_raises(monkeypatch):
    twitch = bare_twitch(monkeypatch)
    twitch.running = True
    order = []

    def cycle(self, *a, **k):
        order.append("cycle")
        raise RuntimeError("cycle failed")

    def fallback(self, streamers, state, check):
        order.append("fallback")
        raise RuntimeError("fallback failed")

    def sleep(self, seconds, chunk_size=3):
        order.append("sleep")
        self.running = False

    monkeypatch.setattr(Twitch, "_send_minute_watched_cycle", cycle)
    monkeypatch.setattr(Twitch, "_poll_bonus_claims_without_push", fallback)
    monkeypatch.setattr(Twitch, "_Twitch__chuncked_sleep", sleep)

    twitch.send_minute_watched_events([], [], claims_push_available=lambda: True)

    assert order == ["cycle", "fallback", "sleep"]
