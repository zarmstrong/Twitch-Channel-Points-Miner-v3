"""MINE_CONFIG["watch_event_transport"] (#564): minute-watched events sent to
the SendEvents GQL mutation (default) or to the spade URL."""

import base64
import copy
import gzip
import importlib
import inspect
import json
import logging
import os
from threading import Lock
from types import SimpleNamespace

import pytest

from TwitchChannelPointsMiner.TwitchChannelPointsMiner import (
    TwitchChannelPointsMiner,
    _normalize_watch_event_transport,
)
from TwitchChannelPointsMiner.classes import HttpSession
from TwitchChannelPointsMiner.classes.Settings import Priority, Settings
from TwitchChannelPointsMiner.classes.Twitch import (
    Twitch,
    _minute_watched_gql_request,
)
from TwitchChannelPointsMiner.classes.entities.Stream import Stream
from TwitchChannelPointsMiner.classes.gql.Errors import RetryError
from TwitchChannelPointsMiner.constants import GQLOperations
from TwitchChannelPointsMiner.history import journal as journal_module
from TwitchChannelPointsMiner.history.journal import Journal, list_segments

from tests.test_streams_watched import _watch_streamer

TWITCH_MODULE = importlib.import_module("TwitchChannelPointsMiner.classes.Twitch")
ACCEPTED = {"data": {"sendSpadeEvents": {"statusCode": 204}}}


def _payload(username, broadcast_id="b1"):
    return [
        {
            "event": "minute-watched",
            "properties": {
                "channel_id": f"id-{username}",
                "broadcast_id": broadcast_id,
                "player": "site",
                "user_id": "42",
                "live": True,
                "channel": username,
            },
        }
    ]


def _streamer(username):
    streamer = _watch_streamer(username, explicitly_configured=True)
    streamer.stream.broadcast_id = "b1"
    streamer.stream.watch_streak_broadcast_id = "b1"
    streamer.stream.payload = _payload(username)
    counted = []
    streamer.stream.update_minute_watched = lambda **kwargs: counted.append(kwargs)
    streamer.counted = counted
    return streamer


class FakeGQL:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.requests = []

    def send_spade_events(self, request):
        self.requests.append((request["operationName"], request))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


@pytest.fixture(autouse=True)
def no_analytics(monkeypatch, tmp_path):
    monkeypatch.setattr(Settings, "enable_analytics", False)
    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)


@pytest.fixture
def journal(tmp_path, monkeypatch):
    clock = {"mono": 0.0}
    writer = Journal(monotonic=lambda: clock["mono"])
    writer.clock_state = clock
    writer.start(str(tmp_path / "history"))
    monkeypatch.setattr(journal_module, "JOURNAL", writer)
    real_selection = writer.watch_selection

    def selection(selected):
        real_selection(selected)
        clock["mono"] += 20  # time passes before the request

    monkeypatch.setattr(writer, "watch_selection", selection)
    attempts = []
    real_attempt = writer.watch_attempt

    def attempt(streamer, success, **kwargs):
        attempts.append((streamer.username, success, kwargs.get("broadcast_id")))
        return real_attempt(streamer, success, **kwargs)

    monkeypatch.setattr(writer, "watch_attempt", attempt)
    writer.attempts = attempts
    yield writer
    writer.stop()


def _watches(journal):
    found = []
    for name in list_segments(journal.folder):
        with open(os.path.join(journal.folder, name), "rb") as handle:
            for raw in handle.read().split(b"\n"):
                if raw:
                    record = json.loads(raw)
                    if record["kind"] == "watch":
                        found.append(
                            (
                                record["streamer"],
                                record["broadcast_id"],
                                record["seconds"],
                            )
                        )
    return found


@pytest.fixture
def spade_posts(monkeypatch):
    posts = []

    def _post(url, **kwargs):
        posts.append((url, kwargs))
        return SimpleNamespace(status_code=204)

    monkeypatch.setattr(HttpSession, "post", _post)
    monkeypatch.setattr(
        Twitch, "_Twitch__chuncked_sleep", lambda self, *args, **kwargs: None
    )
    return posts


def _twitch(gql=None):
    twitch = Twitch.__new__(Twitch)
    twitch.analytics_mutex = Lock()
    twitch.user_agent = "test-agent"
    twitch.completed_drop_campaigns = set()
    twitch.category_campaign_eligibility = {}
    twitch.category_campaign_deadlines = {}
    twitch.last_category_drop_selection = None
    twitch.last_wildcard_category_drop_selection = None
    twitch.last_drop_pick_streamer = None
    twitch.twitchdrops_app_campaigns = {}
    twitch.last_watch_status = None
    twitch.last_watch_status_logged_at = 0
    twitch.drop_inventory_progress = {}
    twitch.drop_inventory_progress_updated_at = 0
    twitch.drop_watch_health = {}
    twitch.category_drops_override_streamers = False
    twitch.configured_category_slugs = set()
    twitch.drop_slot_covering_streamer = None
    if gql is not None:
        twitch.gql = gql
    return twitch


def _cycle(twitch, streamers, transport=None):
    state = (
        Twitch._MinuteWatchedLoopState()
        if transport is None
        else Twitch._MinuteWatchedLoopState(None, transport)
    )
    twitch._send_minute_watched_cycle(
        streamers,
        [Priority.ORDER],
        state,
        chunk_size=3,
        streams_watched=len(streamers),
        drop_progress_stall_minutes=10,
        drop_pick_stickiness_minutes=0,
        watch_status_interval_minutes=15,
        watch_streak_max_minutes=30,
    )
    return state


def _decoded(request):
    data = request["variables"]["input"]["data"]
    return json.loads(gzip.decompress(base64.b64decode(data, validate=True)))


# -- the request ---------------------------------------------------------------
def test_gql_request_is_the_web_clients_send_events_mutation():
    stream = SimpleNamespace(payload=_payload("alice"), broadcast_id="b1")
    original = copy.deepcopy(stream.payload)

    request, broadcast_id = _minute_watched_gql_request(stream)

    assert request["operationName"] == "SendEvents"
    assert request["query"] == (
        "mutation SendEvents($input: SendSpadeEventsInput!) "
        "{ sendSpadeEvents(input: $input) { statusCode } }"
    )
    assert "extensions" not in request
    assert request["variables"]["input"]["repository"] == "twilight"
    assert request["variables"]["input"]["encoding"] == "GZIP_B64"
    expected = copy.deepcopy(original)
    expected[0]["properties"]["logged_in"] = True
    assert _decoded(request) == expected
    assert _decoded(request)[0]["properties"]["player"] == "site"
    assert broadcast_id == "b1"
    # The stream's payload and the shared operation are left as they were.
    assert stream.payload == original
    assert "logged_in" not in stream.payload[0]["properties"]
    assert "variables" not in GQLOperations.SendSpadeEvents


def test_gql_request_names_the_broadcast_of_the_payload_it_sends():
    # A refresh may have moved broadcast_id on; the payload is what's sent.
    stream = SimpleNamespace(payload=_payload("alice", "b2"), broadcast_id="b3")

    request, broadcast_id = _minute_watched_gql_request(stream)

    assert broadcast_id == "b2"
    assert _decoded(request)[0]["properties"]["broadcast_id"] == "b2"


# -- sending ------------------------------------------------------------------
def test_accepted_gql_event_is_credited_like_a_spade_204(journal, spade_posts):
    gql = FakeGQL(ACCEPTED)
    alice = _streamer("alice")

    _cycle(_twitch(gql), [alice], "gql")

    assert spade_posts == []
    assert [name for name, _ in gql.requests] == ["SendEvents"]
    assert _decoded(gql.requests[0][1])[0]["properties"]["channel"] == "alice"
    assert journal.attempts == [("alice", True, "b1")]
    assert _watches(journal) == [("alice", "b1", 20.0)]
    assert alice.counted == [{"broadcast_id": "b1"}]


@pytest.mark.parametrize(
    "answer",
    [
        {"data": {"sendSpadeEvents": {"statusCode": 400}}},
        {
            "data": {"sendSpadeEvents": {"statusCode": 204}},
            "errors": [{"message": "service error"}],
        },
        {"errors": [{"message": "unknown mutation"}], "data": None},
        {"data": {"sendSpadeEvents": None}},
        {"data": {}},
        {},
        None,
    ],
    ids=[
        "status-400",
        "errors-with-204",
        "errors",
        "null-result",
        "no-result",
        "empty",
        "none",
    ],
)
def test_a_gql_event_twitch_did_not_accept_credits_nothing(
    journal, spade_posts, answer, caplog
):
    caplog.set_level(logging.DEBUG)
    alice = _streamer("alice")

    _cycle(_twitch(FakeGQL(answer)), [alice], "gql")

    assert journal.attempts == [("alice", False, "b1")]
    assert _watches(journal) == []
    assert alice.counted == []
    assert "Send minute watched request for " in caplog.text
    assert "(GQL) - Status code: " in caplog.text


def test_a_failed_gql_request_does_not_stop_the_next_streamers_event(
    journal, spade_posts, caplog
):
    gql = FakeGQL(RetryError("SendEvents", ["down"]), ACCEPTED)
    alice = _streamer("alice")
    bob = _streamer("bob")

    _cycle(_twitch(gql), [alice, bob], "gql")

    assert len(gql.requests) == 2
    assert journal.attempts == [("alice", False, "b1"), ("bob", True, "b1")]
    assert [watch[0] for watch in _watches(journal)] == ["bob"]
    assert alice.counted == []
    assert bob.counted == [{"broadcast_id": "b1"}]
    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING
    ]
    assert any(
        message.startswith("Error sending minute watched for")
        and "username='alice'" in message
        and "through GQL" in message
        for message in warnings
    )


def _real_gql(posts, answers):
    """The real GQL client with its default (three-attempt) strategy, over a
    post_request that answers from ``answers`` (an exception is raised)."""
    from TwitchChannelPointsMiner.classes.gql.Integration import GQL
    from TwitchChannelPointsMiner.classes.ClientSession import ClientSession

    def post(url, json, headers):
        posts.append(json.get("operationName"))
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return SimpleNamespace(
            status_code=200,
            text="{}",
            json=lambda: answer,
            raise_for_status=lambda: None,
        )

    login = SimpleNamespace(get_auth_token=lambda: "token", get_user_id=lambda: "1")
    return GQL(
        ClientSession(
            login=login,
            user_agent="test-agent",
            version="test-version",
            device_id="test-device",
            session_id="test-session",
        ),
        post_request=post,
    )


def test_a_failed_gql_event_is_sent_once(journal, spade_posts, monkeypatch):
    # A retry would hold up the minute watcher (and a stop) for up to three
    # request timeouts, and History would count the failed attempts' time
    # as watched once a retry got through.
    import requests

    strategy_module = importlib.import_module(
        "TwitchChannelPointsMiner.utils.AttemptStrategy"
    )
    # Retries would sleep between attempts; keep the test fast either way.
    monkeypatch.setattr(strategy_module.time, "sleep", lambda seconds: None)
    posts = []
    gql = _real_gql(posts, [requests.exceptions.Timeout("timed out"), ACCEPTED])
    alice = _streamer("alice")

    _cycle(_twitch(gql), [alice], "gql")

    assert posts == ["SendEvents"]
    assert journal.attempts == [("alice", False, "b1")]
    assert _watches(journal) == []
    assert alice.counted == []


@pytest.mark.parametrize("transport", [None, "gql"], ids=["default", "explicit-gql"])
def test_an_accepted_gql_event_through_the_real_client_counts(
    journal, spade_posts, transport
):
    posts = []
    gql = _real_gql(posts, [ACCEPTED])
    alice = _streamer("alice")

    alice.stream.spade_url = None
    state = _cycle(_twitch(gql), [alice], transport)

    assert state.watch_event_transport == "gql"
    assert spade_posts == []
    assert posts == ["SendEvents"]
    assert journal.attempts == [("alice", True, "b1")]
    assert alice.counted == [{"broadcast_id": "b1"}]


def test_gql_transport_sends_without_a_spade_url(journal, spade_posts, caplog):
    gql = FakeGQL(ACCEPTED)
    alice = _streamer("alice")
    alice.stream.spade_url = None

    state = _cycle(_twitch(gql), [alice], "gql")

    assert len(gql.requests) == 1
    assert spade_posts == []
    assert alice.counted == [{"broadcast_id": "b1"}]
    assert "spade URL not loaded yet" not in caplog.text
    assert state.spade_url_warned == set()


def test_spade_transport_still_skips_without_a_spade_url(journal, spade_posts, caplog):
    gql = FakeGQL()
    alice = _streamer("alice")
    alice.stream.spade_url = None

    state = _cycle(_twitch(gql), [alice], "spade")

    assert gql.requests == []
    assert spade_posts == []
    assert alice.counted == []
    assert "spade URL not loaded yet" in caplog.text
    assert state.spade_url_warned == {"alice"}


def test_explicit_spade_posts_as_before(journal, spade_posts):
    gql = FakeGQL()
    alice = _streamer("alice")

    state = _cycle(_twitch(gql), [alice], "spade")

    assert state.watch_event_transport == "spade"
    assert gql.requests == []
    assert spade_posts == [
        (
            "https://spade.test/alice",
            {
                "data": Stream.encode(_payload("alice")),
                "headers": {"User-Agent": "test-agent"},
                "timeout": 20,
            },
        )
    ]
    assert journal.attempts == [("alice", True, "b1")]
    assert alice.counted == [{"broadcast_id": "b1"}]


# -- the option ---------------------------------------------------------------
@pytest.mark.parametrize(
    "value, expected",
    [("spade", "spade"), ("gql", "gql"), (" GQL ", "gql"), ("Spade\n", "spade")],
)
def test_watch_event_transport_values_are_normalized(caplog, value, expected):
    assert _normalize_watch_event_transport(value) == expected
    assert caplog.text == ""


@pytest.mark.parametrize("value", ["http", "", "spade gql", None, 1, True, ["gql"]])
def test_invalid_watch_event_transport_uses_the_default(caplog, value):
    assert _normalize_watch_event_transport(value) == "gql"
    assert (
        'watch_event_transport must be "spade" or "gql"; '
        'using the default value "gql"'
    ) in caplog.text
    assert any(record.levelno == logging.ERROR for record in caplog.records)


def test_watch_event_transport_defaults_to_gql():
    for function in (
        TwitchChannelPointsMiner.mine,
        TwitchChannelPointsMiner.run,
        Twitch.send_minute_watched_events,
    ):
        parameter = inspect.signature(function).parameters["watch_event_transport"]
        assert parameter.default == "gql"
    assert Twitch._MinuteWatchedLoopState().watch_event_transport == "gql"


def test_twitch_initializes_with_gql_transport(monkeypatch, tmp_path):
    # Twitch creates its cookie directory relative to the working directory.
    monkeypatch.chdir(tmp_path)
    factory = SimpleNamespace(create=lambda session: FakeGQL())

    twitch = Twitch("someone", "test-agent", gql_factory=factory)

    assert twitch.watch_event_transport == "gql"
    assert twitch._spade_url_needed() is False


@pytest.mark.parametrize("transport", [None, "spade", "gql"])
def test_mine_passes_watch_event_transport_to_run(monkeypatch, transport):
    received = {}
    miner = TwitchChannelPointsMiner.__new__(TwitchChannelPointsMiner)
    miner.running = False
    miner.twitch = SimpleNamespace(restart_requested=None)
    monkeypatch.setattr(
        TwitchChannelPointsMiner,
        "run",
        lambda self, **kwargs: received.update(kwargs),
    )

    kwargs = {} if transport is None else {"watch_event_transport": transport}
    miner.mine(**kwargs)

    assert received["watch_event_transport"] == (transport or "gql")


def test_run_normalizes_the_transport_and_hands_it_to_the_minute_watcher():
    # run() normalizes the value and passes it to the minute watcher thread
    # with the other watcher settings.
    source = inspect.getsource(TwitchChannelPointsMiner.run)

    assert (
        "watch_event_transport = _normalize_watch_event_transport(\n"
        "                watch_event_transport\n"
        "            )"
    ) in source
    assert '"watch_event_transport": watch_event_transport,' in source
    # Set on Twitch before the streamers load (initialize_streamers_context
    # checks them online), so check_streamer_online() knows whether to scrape spade URLs from the first check on.
    set_at = source.index("self.twitch.watch_event_transport = watch_event_transport")
    assert set_at < source.index("self.twitch.initialize_streamers_context(")


class _TwitchWithTransport(Twitch):
    """Twitch whose instances take any attribute (no __slots__), so a test
    can set watch_event_transport whether or not Twitch has that slot."""


def _offline_streamer():
    from TwitchChannelPointsMiner.classes.entities.Streamer import Streamer

    streamer = Streamer("example")
    streamer.channel_id = "1"
    return streamer


@pytest.mark.parametrize("online", [False, True], ids=["going-online", "online"])
@pytest.mark.parametrize("transport", [None, "gql"], ids=["default", "explicit-gql"])
def test_gql_transport_does_not_scrape_the_spade_url(monkeypatch, online, transport):
    twitch = object.__new__(_TwitchWithTransport)
    if transport is not None:
        twitch.watch_event_transport = transport
    streamer = _offline_streamer()
    streamer.is_online = online
    calls = []
    monkeypatch.setattr(
        Twitch, "get_spade_url", lambda self, s: calls.append(s.username)
    )
    monkeypatch.setattr(Twitch, "get_stream_info", lambda self, s: None)
    monkeypatch.setattr(Twitch, "_fetch_stream_update", lambda self, s: None)

    twitch.check_streamer_online(streamer)

    assert calls == []


@pytest.mark.parametrize("online", [False, True], ids=["going-online", "online"])
def test_spade_transport_still_scrapes_the_spade_url(monkeypatch, online):
    twitch = object.__new__(_TwitchWithTransport)
    twitch.watch_event_transport = "spade"
    streamer = _offline_streamer()
    streamer.is_online = online
    calls = []
    monkeypatch.setattr(
        Twitch, "get_spade_url", lambda self, s: calls.append(s.username)
    )
    monkeypatch.setattr(Twitch, "get_stream_info", lambda self, s: None)
    monkeypatch.setattr(Twitch, "_fetch_stream_update", lambda self, s: None)

    twitch.check_streamer_online(streamer)

    assert calls == ["example"]


@pytest.mark.parametrize("transport", [None, "spade", "gql"])
def test_minute_watcher_carries_the_transport_to_the_post_step(monkeypatch, transport):
    seen = []
    twitch = Twitch.__new__(Twitch)
    twitch.running = True

    def _select(self, streamers, priority, state, **kwargs):
        return "selection"

    def _post(self, selection, state, **kwargs):
        seen.append((selection, state.watch_event_transport, kwargs))
        self.running = False

    monkeypatch.setattr(Twitch, "_select_minute_watched_streamers", _select)
    monkeypatch.setattr(Twitch, "_post_minute_watched", _post)
    monkeypatch.setattr(
        Twitch, "_Twitch__chuncked_sleep", lambda self, *args, **kwargs: None
    )

    kwargs = {} if transport is None else {"watch_event_transport": transport}
    twitch.send_minute_watched_events([], [Priority.ORDER], **kwargs)

    assert seen == [
        (
            "selection",
            transport or "gql",
            {"chunk_size": 3, "watch_status_interval_minutes": 15},
        )
    ]
