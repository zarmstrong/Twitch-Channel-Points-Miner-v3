import copy
import importlib
import logging
import time
from datetime import datetime
from types import SimpleNamespace
from threading import Condition, Event, Lock, Thread

import pytest
import requests

from TwitchChannelPointsMiner.classes.ClientSession import ClientSession
from TwitchChannelPointsMiner.classes.Exceptions import (
    CategoryLookupFailedException,
    StreamerDoesNotExistException,
    StreamerIsOfflineException,
)
from TwitchChannelPointsMiner.classes.gql.Errors import (
    InvalidJsonShapeException,
    RetryError,
    is_persisted_query_not_found,
)
from TwitchChannelPointsMiner.classes.gql.Integration import (
    GQL,
    error_context,
    is_recoverable_error,
)
from TwitchChannelPointsMiner.classes.gql.data.Parser import (
    Parser,
    expect_int,
    expect_number,
)
from TwitchChannelPointsMiner.classes.gql.data.response.PlaybackAccessToken import (
    Authorization,
    PlaybackAccessTokenResponse,
)
from TwitchChannelPointsMiner.classes.Twitch import Twitch, _drops_dashboard_state
from TwitchChannelPointsMiner.constants import (
    ANDROID_CLIENT_ID,
    CLIENT_ID,
    GQLOperations,
)
from TwitchChannelPointsMiner.utils import AttemptStrategy


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self.payload = payload
        self.status_code = status_code
        self.text = str(payload)

    def raise_for_status(self):
        if self.status_code >= 400:
            error = requests.HTTPError(str(self.status_code))
            error.response = self
            raise error

    def json(self):
        return self.payload


def client_session():
    login = SimpleNamespace(get_auth_token=lambda: "token", get_user_id=lambda: "1")
    return ClientSession(
        login=login,
        user_agent="test-agent",
        version="test-version",
        device_id="test-device",
        session_id="test-session",
    )


@pytest.mark.parametrize("value", [True, False, 1.0, "1"])
def test_expect_int_rejects_non_integer_json_values(value):
    with pytest.raises(InvalidJsonShapeException):
        expect_int(value)


@pytest.mark.parametrize("value", [True, False, "1.5", None])
def test_expect_number_rejects_non_numeric_json_values(value):
    with pytest.raises(InvalidJsonShapeException):
        expect_number(value)


def test_expect_number_accepts_json_ints_and_floats():
    assert expect_number(2) == 2.0
    assert expect_number(1.5) == 1.5


def test_playback_access_token_repr_uses_class_name():
    response = PlaybackAccessTokenResponse(
        "value", "signature", Authorization(False, None)
    )

    assert repr(response).startswith("PlaybackAccessTokenResponse(")


def test_drop_campaign_details_parser_reads_drop_campaign_field():
    payload = {
        "data": {
            "user": {
                "dropCampaign": {
                    "id": "campaign-1",
                    "name": "Campaign",
                    "status": "ACTIVE",
                    "game": {
                        "id": "game-1",
                        "slug": "game",
                        "displayName": "Game",
                    },
                    "allow": {"channels": None},
                    "startAt": "2020-01-01T00:00:00Z",
                    "endAt": "2099-01-01T00:00:00Z",
                    "timeBasedDrops": [],
                }
            }
        }
    }

    response = Parser().parse_drop_campaign_details_response(payload)

    assert response.campaign.id == "campaign-1"


def test_claim_drop_rewards_parser_reads_account_link_flag():
    response = Parser().parse_drop_page_claim_drop_rewards(
        {
            "data": {
                "claimDropRewards": {
                    "status": "ELIGIBLE_FOR_ALL",
                    "isUserAccountConnected": False,
                }
            }
        }
    )

    assert response.status == "ELIGIBLE_FOR_ALL"
    assert response.is_user_account_connected is False


def test_claim_drop_rewards_parser_without_account_link_flag():
    response = Parser().parse_drop_page_claim_drop_rewards(
        {"data": {"claimDropRewards": {"status": "ELIGIBLE_FOR_ALL"}}}
    )

    assert response.status == "ELIGIBLE_FOR_ALL"
    assert response.is_user_account_connected is None


@pytest.mark.parametrize(
    "payload", [{"isUserAccountConnected": True}, {"status": None}]
)
def test_claim_drop_rewards_parser_still_needs_a_status(payload):
    # A Drop claim's answer must say its status, as before: the request
    # fails.
    with pytest.raises(InvalidJsonShapeException):
        Parser().parse_drop_page_claim_drop_rewards(
            {"data": {"claimDropRewards": payload}}
        )


def test_claim_drop_rewards_parser_says_whether_the_payload_was_there():
    parser = Parser()
    present = parser.parse_drop_page_claim_drop_rewards(
        {"data": {"claimDropRewards": {"status": "ELIGIBLE_FOR_ALL"}}}
    )
    null = parser.parse_drop_page_claim_drop_rewards(
        {"data": {"claimDropRewards": None}}
    )

    assert (present.status, present.claim_present) == ("ELIGIBLE_FOR_ALL", True)
    assert (null.status, null.claim_present) == (None, False)


@pytest.mark.parametrize(
    "payload", [{"isUserAccountConnected": True}, {"status": None}]
)
def test_reward_group_claim_parser_reads_a_payload_without_a_status(payload):
    response = Parser().parse_reward_group_claim_drop_rewards(
        {"data": {"claimDropRewards": payload}}
    )

    assert response.status is None
    assert response.claim_present is True
    assert response.errors is None


def test_reward_group_claim_parser_tells_a_null_payload_apart():
    response = Parser().parse_reward_group_claim_drop_rewards(
        {"data": {"claimDropRewards": None}}
    )

    assert response.status is None
    assert response.claim_present is False


def test_reward_group_claim_parser_reads_a_status_like_the_drop_parser():
    response = Parser().parse_reward_group_claim_drop_rewards(
        {
            "data": {
                "claimDropRewards": {
                    "status": "LIMITED",
                    "isUserAccountConnected": False,
                }
            }
        }
    )

    assert response.status == "LIMITED"
    assert response.is_user_account_connected is False
    assert response.claim_present is True
    # A status that isn't text is still malformed.
    with pytest.raises(InvalidJsonShapeException):
        Parser().parse_reward_group_claim_drop_rewards(
            {"data": {"claimDropRewards": {"status": 1}}}
        )


def test_only_the_reward_group_claim_reads_an_answer_without_a_status():
    payload = {
        "data": {"claimDropRewards": {"isUserAccountConnected": True}},
        "extensions": {"operationName": "DropsPage_ClaimDropRewards"},
    }
    posts = []

    def post(url, json, headers):
        posts.append(json["variables"])
        return FakeResponse(payload)

    gql = GQL(
        client_session(),
        attempt_strategy=AttemptStrategy(attempts=2, attempt_interval_seconds=0),
        post_request=post,
    )
    gql.claims_cancelled = lambda: False

    response = gql.claim_reward_group_rewards("1#quest-1#group-1")

    assert (response.status, response.claim_present) == (None, True)
    assert posts == [{"input": {"dropInstanceID": "1#quest-1#group-1"}}]
    # The Drop claim is unchanged: the answer is malformed, and the request
    # fails.
    with pytest.raises(RetryError):
        gql.claim_drop_rewards("instance-1")
    assert len(posts) == 2


def test_available_drops_parser_preserves_channel_campaign_data():
    campaign = {
        "id": "campaign-1",
        "name": "Campaign",
        "game": {"id": "game-1", "name": "Example Game"},
        "timeBasedDrops": [{"id": "drop-1", "name": "Reward"}],
    }
    response = Parser().parse_drops_highlight_service_available_drops(
        {
            "data": {"channel": {"viewerDropCampaigns": [campaign]}},
            "extensions": {"operationName": "DropsHighlightService_AvailableDrops"},
        }
    )

    assert response.ids == ["campaign-1"]
    assert response.campaigns == [campaign]
    assert response.campaigns_available is True


def test_available_drops_parser_preserves_earn_requirement_fields():
    # The shape of Twitch's 782dad0f... DropsHighlightService_AvailableDrops
    # response for Hunt: Showdown 1896's "HS 1896 Halloween 2026" campaign.
    campaign = {
        "id": "campaign-1",
        "name": "HS 1896 Halloween 2026",
        "game": {"id": "500188", "name": "Hunt: Showdown 1896"},
        "summary": {
            "includesMWRequirement": True,
            "includesSubRequirement": True,
            "isSitewide": False,
            "isRewardCampaign": False,
            "isPermanentlyDismissible": False,
        },
        "localizedContent": {
            "title": "HS 1896 Halloween 2026",
            "actionItems": [
                "Purchasing or gifting subscriptions to {Channel} while "
                "they're live in <x:bold>{Category}</x:bold>"
            ],
        },
        "timeBasedDrops": [
            {
                "id": "drop-red",
                "name": "Hunt Red",
                "requiredSubs": 1,
                "requiredMinutesWatched": 0,
            },
            {
                "id": "drop-white",
                "name": "Hunt White",
                "requiredSubs": 0,
                "requiredMinutesWatched": 15,
            },
        ],
    }
    response = Parser().parse_drops_highlight_service_available_drops(
        {
            "data": {"channel": {"viewerDropCampaigns": [campaign]}},
            "extensions": {"operationName": "DropsHighlightService_AvailableDrops"},
        }
    )

    assert response.ids == ["campaign-1"]
    assert response.campaigns == [campaign]
    assert response.campaigns[0] is not campaign


def test_available_drops_parser_distinguishes_null_campaign_data():
    response = Parser().parse_drops_highlight_service_available_drops(
        {
            "data": {"channel": {"viewerDropCampaigns": None}},
            "extensions": {"operationName": "DropsHighlightService_AvailableDrops"},
        }
    )

    assert response.ids == []
    assert response.campaigns == []
    assert response.campaigns_available is False


def test_get_id_from_login_parses_typed_response_and_session_headers():
    calls = []

    def post(url, json, headers):
        calls.append((url, json, headers))
        return FakeResponse(
            {
                "data": {"user": {"id": "123"}},
                "extensions": {"operationName": "GetIDFromLogin"},
            }
        )

    response = GQL(client_session(), post_request=post).get_id_from_login("example")

    assert response.id == "123"
    assert calls[0][2]["Client-Session-Id"] == "test-session"
    assert calls[0][2]["Client-Version"] == "test-version"


def test_get_id_from_login_returns_empty_id_for_unknown_login():
    payload = {
        "data": {"user": None},
        "extensions": {"operationName": "GetIDFromLogin"},
    }
    gql = GQL(
        client_session(), post_request=lambda *args, **kwargs: FakeResponse(payload)
    )

    assert gql.get_id_from_login("does-not-exist").id == ""


def test_multiplier_shape_error_includes_full_json_path():
    payload = {
        "data": {
            "community": {
                "channel": {
                    "self": {
                        "communityPoints": {
                            "balance": 10,
                            "activeMultipliers": [{"factor": "1.5"}],
                            "availableClaim": None,
                        }
                    },
                    "communityPointsSettings": {"goals": []},
                }
            }
        },
        "extensions": {"operationName": "ChannelPointsContext"},
    }
    gql = GQL(
        client_session(), post_request=lambda *args, **kwargs: FakeResponse(payload)
    )

    with pytest.raises(RetryError) as error:
        gql.get_channel_points_context("example")

    assert (
        'JSON at ["data", "community", "channel", "self", '
        '"communityPoints", "activeMultipliers", 0, "factor"]' in str(error.value)
    )


def test_retries_transport_errors_then_returns_typed_response():
    attempts = 0

    def post(url, json, headers):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise requests.ConnectionError("temporary")
        return FakeResponse(
            {
                "data": {"user": {"id": "123"}},
                "extensions": {"operationName": "GetIDFromLogin"},
            }
        )

    gql = GQL(
        client_session(),
        attempt_strategy=AttemptStrategy(attempts=2, attempt_interval_seconds=0),
        post_request=post,
    )

    assert gql.get_id_from_login("example").id == "123"
    assert attempts == 2


def test_retries_live_service_error_then_returns_typed_response():
    attempts = 0

    def post(url, json, headers):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return FakeResponse(
                {
                    "data": {},
                    "errors": [
                        {
                            "message": "service error",
                            "path": ["users", 0, "id"],
                        }
                    ],
                    "extensions": {"operationName": "GetIDFromLogin"},
                }
            )
        return FakeResponse(
            {
                "data": {"user": {"id": "123"}},
                "extensions": {"operationName": "GetIDFromLogin"},
            }
        )

    gql = GQL(
        client_session(),
        attempt_strategy=AttemptStrategy(attempts=2, attempt_interval_seconds=0),
        post_request=post,
    )

    assert gql.get_id_from_login("example").id == "123"
    assert attempts == 2


def test_retries_service_error_when_graphql_data_is_null():
    attempts = 0

    def post(url, json, headers):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return FakeResponse(
                {
                    "data": None,
                    "errors": [{"message": "service unavailable"}],
                    "extensions": {"operationName": "GetIDFromLogin"},
                }
            )
        return FakeResponse(
            {
                "data": {"user": {"id": "123"}},
                "extensions": {"operationName": "GetIDFromLogin"},
            }
        )

    gql = GQL(
        client_session(),
        attempt_strategy=AttemptStrategy(attempts=2, attempt_interval_seconds=0),
        post_request=post,
    )

    assert gql.get_id_from_login("example").id == "123"
    assert attempts == 2


def test_retries_service_error_without_response_extensions():
    attempts = 0

    def post(url, json, headers):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return FakeResponse(
                {
                    "data": None,
                    "errors": [{"message": "service timeout"}],
                }
            )
        return FakeResponse(
            {
                "data": {"user": {"id": "123"}},
                "extensions": {"operationName": "GetIDFromLogin"},
            }
        )

    gql = GQL(
        client_session(),
        attempt_strategy=AttemptStrategy(attempts=2, attempt_interval_seconds=0),
        post_request=post,
    )

    assert gql.get_id_from_login("example").id == "123"
    assert attempts == 2


def test_exhausted_transport_retries_raise_retry_error():
    def post(url, json, headers):
        raise requests.ConnectionError("offline")

    gql = GQL(
        client_session(),
        attempt_strategy=AttemptStrategy(attempts=2, attempt_interval_seconds=0),
        post_request=post,
    )

    with pytest.raises(RetryError) as error:
        gql.get_id_from_login("example")

    assert len(error.value.errors) == 2


@pytest.mark.parametrize("status_code", [408, 425, 429, 500, 503])
def test_retries_transient_http_statuses(status_code):
    attempts = 0

    def post(url, json, headers):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return FakeResponse({}, status_code=status_code)
        return FakeResponse(
            {
                "data": {"user": {"id": "123"}},
                "extensions": {"operationName": "GetIDFromLogin"},
            }
        )

    gql = GQL(
        client_session(),
        attempt_strategy=AttemptStrategy(attempts=2, attempt_interval_seconds=0),
        post_request=post,
    )

    assert gql.get_id_from_login("example").id == "123"
    assert attempts == 2


@pytest.mark.parametrize("status_code", [400, 401, 403, 404, 422])
def test_does_not_retry_permanent_http_statuses(status_code):
    attempts = 0

    def post(url, json, headers):
        nonlocal attempts
        attempts += 1
        return FakeResponse({}, status_code=status_code)

    gql = GQL(
        client_session(),
        attempt_strategy=AttemptStrategy(attempts=3, attempt_interval_seconds=0),
        post_request=post,
    )

    with pytest.raises(RetryError):
        gql.get_id_from_login("example")

    assert attempts == 1


def test_transport_errors_do_not_capture_noisy_traceback():
    assert error_context(requests.ConnectionError("offline")) is None


def test_permanent_http_errors_keep_debugging_traceback():
    try:
        FakeResponse({}, status_code=404).raise_for_status()
    except requests.HTTPError as error:
        context = error_context(error)

    assert context is not None
    assert "requests.exceptions.HTTPError: 404" in context


def test_request_construction_errors_keep_debugging_traceback():
    try:
        raise requests.exceptions.InvalidURL("invalid")
    except requests.exceptions.InvalidURL as error:
        context = error_context(error)

    assert context is not None
    assert "requests.exceptions.InvalidURL: invalid" in context


def test_non_transport_errors_keep_debugging_traceback():
    try:
        raise ValueError("bad parser")
    except ValueError as error:
        context = error_context(error)

    assert context is not None
    assert "ValueError: bad parser" in context


@pytest.mark.parametrize(
    "error",
    [
        requests.ConnectionError("offline"),
        requests.ReadTimeout("slow"),
        requests.exceptions.ChunkedEncodingError("truncated"),
    ],
)
def test_recoverable_transport_errors(error):
    assert is_recoverable_error(error) is True


def test_non_transport_request_errors_are_not_retried():
    assert is_recoverable_error(requests.exceptions.InvalidURL("invalid")) is False


def test_unauthorized_response_invokes_recovery_callback():
    recovered = []
    gql = GQL(
        client_session(),
        attempt_strategy=AttemptStrategy(attempts=3, attempt_interval_seconds=0),
        post_request=lambda *args, **kwargs: FakeResponse({}, status_code=401),
        on_unauthorized=lambda: recovered.append(True),
    )

    with pytest.raises(RetryError):
        gql.get_id_from_login("example")

    assert recovered == [True]


def test_unauthorized_json_body_invokes_recovery_callback():
    recovered = []
    gql = GQL(
        client_session(),
        attempt_strategy=AttemptStrategy(attempts=3, attempt_interval_seconds=0),
        post_request=lambda *args, **kwargs: FakeResponse(
            {"status": 401, "message": "Unauthorized"}
        ),
        on_unauthorized=lambda: recovered.append(True),
    )

    with pytest.raises(RetryError):
        gql.get_id_from_login("example")

    assert recovered == [True]


def test_authentication_recovery_clears_cookie_and_requests_restart(tmp_path):
    cookie = tmp_path / "cookies.json"
    cookie.write_text("cached", encoding="utf-8")
    twitch = Twitch.__new__(Twitch)
    twitch.campaign_lookup_unavailable = False
    twitch.unevaluated_category_slugs = set()
    twitch.cookies_file = str(cookie)
    twitch.twitch_login = SimpleNamespace(username="example")
    twitch.restart_requested = Event()
    twitch.running = True

    twitch._Twitch__request_authentication_restart()

    assert cookie.exists() is False
    assert twitch.restart_requested.is_set() is True
    assert twitch.running is False


@pytest.mark.parametrize("cookie_cleared", [True, False])
def test_an_authentication_restart_ends_a_drop_claim_retry_wait(
    tmp_path, monkeypatch, cookie_cleared
):
    # Twitch rejected the token: the miner restarts (or, when the cached
    # login can't be cleared, stops). A claim waiting to retry ends at once,
    # as on Stop, instead of waiting out the interval.
    import threading
    from unittest.mock import MagicMock

    twitch = Twitch("someone", "agent", gql_factory=MagicMock())
    cookie = tmp_path / "cookies.json"
    cookie.write_text("cached", encoding="utf-8")
    twitch.cookies_file = str(cookie)
    if not cookie_cleared:

        def unlink(self, missing_ok=False):
            raise OSError("read-only")

        monkeypatch.setattr("pathlib.Path.unlink", unlink)
    posts = []
    waiting = threading.Event()

    def post(url, json, headers):
        posts.append(json["operationName"])
        raise requests.exceptions.ConnectionError("down")

    def claims_wait(seconds):
        waiting.set()
        return twitch.gql.claims_wait(seconds)

    gql = GQL(
        client_session(),
        attempt_strategy=AttemptStrategy(attempts=3, attempt_interval_seconds=60),
        post_request=post,
    )
    gql.claims_cancelled = twitch.gql.claims_cancelled
    gql.claims_wait = claims_wait
    raised = []

    def claim():
        try:
            gql.claim_drop_rewards("instance-1")
        except RetryError as error:
            raised.append(error)

    thread = threading.Thread(target=claim, daemon=True)
    thread.start()
    assert waiting.wait(5)
    thread.join(0.2)
    assert thread.is_alive()

    twitch._Twitch__request_authentication_restart()

    thread.join(5)
    assert not thread.is_alive()
    assert len(raised) == 1
    assert posts == ["DropsPage_ClaimDropRewards"]
    assert twitch.restart_requested.is_set() is cookie_cleared
    assert twitch.running is False


def test_raw_batch_transport_preserves_variable_response_shapes():
    payload = [
        {"data": {"user": {"dropCampaign": {"id": "campaign-1"}}}},
        {"data": {"currentUser": {"dropCampaign": None}}, "errors": []},
    ]
    gql = GQL(
        client_session(), post_request=lambda *args, **kwargs: FakeResponse(payload)
    )

    response = gql.post_gql_request_batch_raw(
        "DropCampaignDetails", [{"operationName": "one"}, {"operationName": "two"}]
    )

    assert response == payload


def test_raw_batch_transport_rejects_response_count_mismatch():
    gql = GQL(
        client_session(),
        post_request=lambda *args, **kwargs: FakeResponse([{"data": {}}]),
    )

    with pytest.raises(RetryError) as error:
        gql.post_gql_request_batch_raw(
            "DropCampaignDetails",
            [{"operationName": "one"}, {"operationName": "two"}],
        )

    assert "Expected 2 batched responses, got 1" in str(error.value)


def test_empty_batch_returns_without_making_http_request():
    gql = GQL(
        client_session(),
        post_request=lambda *args, **kwargs: pytest.fail("unexpected HTTP request"),
    )

    assert gql.post_gql_request_batch_raw("EmptyBatch", []) == []


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"attempts": 0}, "attempts must be a positive integer"),
        ({"attempts": True}, "attempts must be a positive integer"),
        (
            {"attempt_interval_seconds": -1},
            "attempt_interval_seconds must be a non-negative number",
        ),
        (
            {"backoff_multiplier": 0.5},
            "backoff_multiplier must be a number greater than or equal to 1",
        ),
        (
            {"max_interval_seconds": -1},
            "max_interval_seconds must be a non-negative number or None",
        ),
        ({"jitter_ratio": -0.1}, "jitter_ratio must be a number between 0 and 1"),
        ({"jitter_ratio": 1.1}, "jitter_ratio must be a number between 0 and 1"),
        ({"jitter_ratio": True}, "jitter_ratio must be a number between 0 and 1"),
    ],
)
def test_attempt_strategy_rejects_invalid_configuration(kwargs, message):
    with pytest.raises(ValueError, match=message):
        AttemptStrategy(**kwargs)


def test_attempt_strategy_applies_bounded_exponential_backoff(monkeypatch):
    sleeps = []
    attempts = 0

    def fail():
        nonlocal attempts
        attempts += 1
        raise requests.ConnectionError("offline")

    attempt_strategy_module = importlib.import_module(
        "TwitchChannelPointsMiner.utils.AttemptStrategy"
    )
    monkeypatch.setattr(attempt_strategy_module.time, "sleep", sleeps.append)
    strategy = AttemptStrategy(
        attempts=4,
        attempt_interval_seconds=1,
        backoff_multiplier=3,
        max_interval_seconds=5,
    )

    result = strategy.make_attempts(
        fail,
        lambda value: None,
        lambda error: True,
        lambda error: None,
    )

    assert result.attempts == 4
    assert sleeps == [1, 3, 5]


def test_attempt_strategy_applies_bounded_retry_jitter(monkeypatch):
    sleeps = []

    def fail():
        raise requests.ConnectionError("offline")

    attempt_strategy_module = importlib.import_module(
        "TwitchChannelPointsMiner.utils.AttemptStrategy"
    )
    monkeypatch.setattr(attempt_strategy_module.time, "sleep", sleeps.append)
    monkeypatch.setattr(
        attempt_strategy_module.random,
        "uniform",
        lambda minimum, maximum: maximum,
    )
    strategy = AttemptStrategy(
        attempts=4,
        attempt_interval_seconds=1,
        backoff_multiplier=3,
        max_interval_seconds=5,
        jitter_ratio=0.2,
    )

    result = strategy.make_attempts(
        fail,
        lambda value: None,
        lambda error: True,
        lambda error: None,
    )

    assert result.attempts == 4
    assert sleeps == pytest.approx([1.2, 3.6, 5])


def test_default_gql_retries_use_jitter():
    gql = GQL(client_session())

    assert gql.attempt_strategy.jitter_ratio == 0.25


def test_channel_follows_stops_when_next_page_has_no_new_cursor(caplog):
    gql = GQL(client_session())
    calls = 0
    page = SimpleNamespace(
        follows=SimpleNamespace(
            edges=[
                SimpleNamespace(cursor="edge-cursor", node=SimpleNamespace(login="one"))
            ],
            page_info=SimpleNamespace(has_next_page=True, end_cursor=None),
        )
    )

    def post(*args, **kwargs):
        nonlocal calls
        calls += 1
        return page

    gql.post_gql_request_single = post

    assert gql.channel_follows() == ["one"]
    assert calls == 1
    assert "without a new end cursor" in caplog.text


def twitch_with_gql(gql):
    twitch = Twitch.__new__(Twitch)
    twitch.campaign_lookup_unavailable = False
    twitch.unevaluated_category_slugs = set()
    twitch.gql = gql
    return twitch


def test_get_channel_id_only_classifies_empty_id_as_missing_streamer():
    twitch = twitch_with_gql(
        SimpleNamespace(get_id_from_login=lambda username: SimpleNamespace(id=""))
    )

    with pytest.raises(StreamerDoesNotExistException):
        twitch.get_channel_id("does-not-exist")


def test_get_channel_id_preserves_transient_gql_failure():
    retry_error = RetryError("GetIDFromLogin", [])

    def fail(username):
        raise retry_error

    twitch = twitch_with_gql(SimpleNamespace(get_id_from_login=fail))

    with pytest.raises(RetryError) as error:
        twitch.get_channel_id("example")

    assert error.value is retry_error


def test_login_refreshes_shared_gql_client_version(monkeypatch, tmp_path):
    twitch = Twitch.__new__(Twitch)
    twitch.campaign_lookup_unavailable = False
    twitch.unevaluated_category_slugs = set()
    twitch.cookies_file = str(tmp_path / "missing-cookies.json")
    twitch.twitch_login = SimpleNamespace(
        login_flow=lambda: True, save_cookies=lambda cookies_file: None
    )
    refreshed = []
    monkeypatch.setattr(
        Twitch,
        "update_client_version",
        lambda self: refreshed.append(True) or "current-version",
    )

    twitch.login()

    assert refreshed == [True]


def test_load_channel_points_context_adapts_typed_response(monkeypatch):
    claim = SimpleNamespace(id="claim-1")
    points = SimpleNamespace(
        balance=120,
        active_multipliers=[SimpleNamespace(factor=1.2)],
        available_claim=claim,
    )
    goal = SimpleNamespace(
        id="goal-1",
        title="Goal",
        is_in_stock=True,
        points_contributed=10,
        amount_needed=100,
        per_stream_user_maximum_contribution=20,
        status="STARTED",
    )
    channel = SimpleNamespace(
        edge=SimpleNamespace(community_points=points),
        community_points_settings=SimpleNamespace(goals=[goal]),
    )
    gql = SimpleNamespace(
        get_channel_points_context=lambda username: SimpleNamespace(
            community=SimpleNamespace(channel=channel)
        )
    )
    twitch = twitch_with_gql(gql)
    claimed = []
    contributed = []
    monkeypatch.setattr(
        Twitch,
        "claim_bonus",
        lambda self, streamer, claim_id: claimed.append(claim_id),
    )
    monkeypatch.setattr(
        Twitch,
        "contribute_to_community_goals",
        lambda self, streamer: contributed.append(streamer),
    )
    streamer = SimpleNamespace(
        username="example",
        channel_points=0,
        activeMultipliers=None,
        community_goals={},
        settings=SimpleNamespace(community_goals=True),
    )

    twitch.load_channel_points_context(streamer)

    assert streamer.channel_points == 120
    assert streamer.activeMultipliers == [{"factor": 1.2}]
    assert streamer.community_goals["goal-1"].title == "Goal"
    assert claimed == ["claim-1"]
    assert contributed == [streamer]


def test_get_followers_keeps_legacy_empty_list_on_retry_failure():
    retry_error = RetryError("ChannelFollows", [])

    def fail(limit, order):
        raise retry_error

    twitch = twitch_with_gql(SimpleNamespace(channel_follows=fail))

    assert twitch.get_followers() == []


def test_get_followers_can_tell_a_failure_from_an_empty_list():
    # A config reload turning Followers on must not treat a failed request
    # as "follows nobody".
    def fail(limit, order):
        raise RetryError("ChannelFollows", [])

    failing = twitch_with_gql(SimpleNamespace(channel_follows=fail))
    empty = twitch_with_gql(SimpleNamespace(channel_follows=lambda limit, order: []))
    some = twitch_with_gql(
        SimpleNamespace(channel_follows=lambda limit, order: ["Alpha"])
    )

    assert failing.get_followers(none_on_error=True) is None
    assert empty.get_followers(none_on_error=True) == []
    assert some.get_followers(none_on_error=True) == ["alpha"]


def test_get_stream_info_adapts_typed_game_and_tags_for_stream_entity():
    typed_game = SimpleNamespace(
        id="game-1", display_name="Example Game", name="Example Game"
    )
    typed_stream = SimpleNamespace(
        id="broadcast-1",
        viewers_count=42,
        tags=[SimpleNamespace(id="tag-1", localized_name="Drops Enabled")],
    )
    typed_user = SimpleNamespace(
        stream=typed_stream,
        broadcast_settings=SimpleNamespace(title="Example", game=typed_game),
    )
    twitch = twitch_with_gql(
        SimpleNamespace(
            video_player_stream_info_overlay_channel=lambda username: SimpleNamespace(
                user=typed_user
            )
        )
    )

    stream_info = twitch.get_stream_info(SimpleNamespace(username="example"))

    assert stream_info["broadcastSettings"]["game"] == {
        "id": "game-1",
        "displayName": "Example Game",
        "name": "Example Game",
    }
    assert stream_info["stream"]["tags"] == [
        {"id": "tag-1", "localizedName": "Drops Enabled"}
    ]


def test_get_stream_info_treats_null_user_as_offline():
    twitch = twitch_with_gql(
        SimpleNamespace(
            video_player_stream_info_overlay_channel=lambda username: SimpleNamespace(
                user=None
            )
        )
    )

    with pytest.raises(StreamerIsOfflineException):
        twitch.get_stream_info(SimpleNamespace(username="deleted-channel"))


def test_get_stream_info_returns_none_on_retry_failure():
    retry_error = RetryError("VideoPlayerStreamInfoOverlayChannel", [])

    def fail(username):
        raise retry_error

    twitch = twitch_with_gql(
        SimpleNamespace(video_player_stream_info_overlay_channel=fail)
    )

    assert twitch.get_stream_info(SimpleNamespace(username="example")) is None


def test_stream_info_parser_accepts_null_user():
    payload = {
        "data": {"user": None},
        "extensions": {"operationName": "VideoPlayerStreamInfoOverlayChannel"},
    }
    gql = GQL(
        client_session(), post_request=lambda *args, **kwargs: FakeResponse(payload)
    )

    assert gql.video_player_stream_info_overlay_channel("deleted-channel").user is None


def test_stream_live_status_parser_reads_broadcast_creation_time():
    payload = {
        "data": {
            "user": {
                "id": "channel-1",
                "stream": {
                    "id": "broadcast-1",
                    "createdAt": "2026-10-26T17:45:07Z",
                },
            }
        },
        "extensions": {"operationName": "WithIsStreamLiveQuery"},
    }

    response = Parser().parse_stream_live_status_response(payload)

    assert response.channel_id == "channel-1"
    assert response.stream.id == "broadcast-1"
    assert response.stream.created_at == datetime(2026, 10, 26, 17, 45, 7)


def test_stream_live_status_parser_accepts_offline_user():
    payload = {
        "data": {"user": {"id": "channel-1", "stream": None}},
        "extensions": {"operationName": "WithIsStreamLiveQuery"},
    }

    response = Parser().parse_stream_live_status_response(payload)

    assert response.channel_id == "channel-1"
    assert response.stream is None


def test_reward_list_parser_reads_watch_streak_milestone():
    payload = {
        "data": {
            "channel": {
                "self": {
                    "watchStreakMilestone": {
                        "watchStreakMilestone": {
                            "value": "5",
                            "achievementTimestamp": "2026-10-26T18:00:00Z",
                        },
                        "expiresAt": "2026-10-27T18:00:00Z",
                    }
                }
            }
        },
        "extensions": {"operationName": "RewardList"},
    }

    response = Parser().parse_reward_list_response(payload)

    milestone = response.watch_streak_milestone
    assert milestone.value == "5"
    assert milestone.achievement_timestamp == datetime(2026, 10, 26, 18, 0, 0)
    assert milestone.expires_at == datetime(2026, 10, 27, 18, 0, 0)


def test_reward_list_parser_accepts_null_optional_milestone_fields():
    payload = {
        "data": {
            "channel": {
                "self": {
                    "watchStreakMilestone": {
                        "watchStreakMilestone": {
                            "value": None,
                            "achievementTimestamp": "2026-10-26T18:00:00Z",
                        },
                        "expiresAt": None,
                    }
                }
            }
        },
        "extensions": {"operationName": "RewardList"},
    }

    response = Parser().parse_reward_list_response(payload)

    milestone = response.watch_streak_milestone
    assert milestone.value is None
    assert milestone.expires_at is None
    assert milestone.achievement_timestamp == datetime(2026, 10, 26, 18, 0, 0)


def test_reward_list_parser_ignores_milestone_without_achievement_time():
    payload = {
        "data": {
            "channel": {
                "self": {
                    "watchStreakMilestone": {
                        "watchStreakMilestone": {
                            "value": "5",
                            "achievementTimestamp": None,
                        },
                        "expiresAt": "2026-10-27T18:00:00Z",
                    }
                }
            }
        },
        "extensions": {"operationName": "RewardList"},
    }

    response = Parser().parse_reward_list_response(payload)

    assert response.watch_streak_milestone is None


def test_reward_list_parser_accepts_missing_milestone():
    payload = {
        "data": {"channel": {"self": {"watchStreakMilestone": None}}},
        "extensions": {"operationName": "RewardList"},
    }

    response = Parser().parse_reward_list_response(payload)

    assert response.watch_streak_milestone is None


def test_watch_streak_operations_use_current_persisted_queries():
    calls = []

    def post(url, json, headers):
        calls.append(json)
        return FakeResponse({})

    gql = GQL(client_session(), post_request=post)
    gql.parser = SimpleNamespace(
        parse_stream_live_status_response=lambda response: response,
        parse_reward_list_response=lambda response: response,
    )

    gql.get_stream_live_status("channel-1")
    gql.get_reward_list("channel-1")

    assert calls[0]["variables"] == {"id": "channel-1"}
    assert (
        calls[0]["extensions"]["persistedQuery"]["sha256Hash"]
        == "04e46329a6786ff3a81c01c50bfa5d725902507a0deb83b0edbf7abe7a3716ea"
    )
    assert calls[1]["variables"] == {
        "channelID": "channel-1",
        "shouldIncludeAllSuspendedStreaks": False,
    }
    assert (
        calls[1]["extensions"]["persistedQuery"]["sha256Hash"]
        == "0b1471876d7647993731b9e3c6a13bf304c67fb31d07f06a945d42286ee377c4"
    )


@pytest.mark.parametrize("operation", ["get_stream_live_status", "get_reward_list"])
def test_watch_streak_operations_do_not_retry(operation):
    # Both run on the minute watcher; a failed check is retried minutes later,
    # so retries would only hold up minute-watched events.
    calls = []

    def post(url, json, headers):
        calls.append(json["operationName"])
        raise requests.ConnectionError("offline")

    gql = GQL(client_session(), post_request=post)

    with pytest.raises(RetryError):
        getattr(gql, operation)("channel-1")

    assert len(calls) == 1


def test_playback_authorization_accepts_null_forbidden_reason():
    payload = {
        "data": {
            "streamPlaybackAccessToken": {
                "value": "token-value",
                "signature": "token-signature",
                "authorization": {
                    "isForbidden": False,
                    "forbiddenReasonCode": None,
                },
            }
        },
        "extensions": {"operationName": "PlaybackAccessToken"},
    }
    gql = GQL(
        client_session(), post_request=lambda *args, **kwargs: FakeResponse(payload)
    )

    response = gql.get_playback_access_token("example")

    assert response.authorization.is_forbidden is False
    assert response.authorization.forbidden_reason_code is None


def test_playback_access_token_uses_current_persisted_query_and_platform():
    payload = {
        "data": {
            "streamPlaybackAccessToken": {
                "value": "token-value",
                "signature": "token-signature",
                "authorization": {
                    "isForbidden": False,
                    "forbiddenReasonCode": None,
                },
            }
        },
        "extensions": {"operationName": "PlaybackAccessToken"},
    }
    calls = []

    def post(url, json, headers):
        calls.append(json)
        return FakeResponse(payload)

    GQL(client_session(), post_request=post).get_playback_access_token("example")

    request = calls[0]
    assert (
        request["extensions"]["persistedQuery"]["sha256Hash"]
        == "ed230aa1e33e07eebb8928504583da78a5173989fadfb1ac94be06a04f3cdbe9"
    )
    assert request["variables"]["platform"] == "web"
    assert request["variables"]["login"] == "example"


def test_playback_access_token_response_is_redacted_from_debug_log(caplog):
    payload = {
        "data": {
            "streamPlaybackAccessToken": {
                "value": "secret-token-value",
                "signature": "secret-signature",
                "authorization": {"isForbidden": False, "forbiddenReasonCode": None},
            }
        },
        "extensions": {"operationName": "PlaybackAccessToken"},
    }

    with caplog.at_level("DEBUG"):
        GQL(
            client_session(), post_request=lambda *a, **k: FakeResponse(payload)
        ).get_playback_access_token("example")

    assert "secret-token-value" not in caplog.text
    assert "secret-signature" not in caplog.text
    assert "<redacted" in caplog.text


def test_channel_points_context_accepts_current_query_shape_without_user_ids():
    payload = {
        "data": {
            "community": {
                "channel": {
                    "self": {
                        "communityPoints": {
                            "balance": 100,
                            "activeMultipliers": [],
                            "availableClaim": None,
                        }
                    },
                    "communityPointsSettings": {"goals": []},
                }
            }
        },
        "extensions": {"operationName": "ChannelPointsContext"},
    }
    gql = GQL(
        client_session(), post_request=lambda *args, **kwargs: FakeResponse(payload)
    )

    response = gql.get_channel_points_context("example")

    assert response.community.id is None
    assert response.community.display_name is None
    assert response.community.channel.id is None
    assert response.community.channel.edge.community_points.balance == 100


def test_channel_points_context_accepts_unavailable_community_points():
    payload = {
        "data": {
            "community": {
                "channel": {
                    "self": {"communityPoints": None},
                    "communityPointsSettings": None,
                }
            }
        },
        "extensions": {"operationName": "ChannelPointsContext"},
    }
    gql = GQL(
        client_session(), post_request=lambda *args, **kwargs: FakeResponse(payload)
    )

    response = gql.get_channel_points_context("example")

    assert response.community.channel.edge.community_points is None
    assert response.community.channel.community_points_settings is None


def test_load_channel_points_keeps_state_when_points_are_unavailable():
    gql = SimpleNamespace(
        get_channel_points_context=lambda username: SimpleNamespace(
            community=SimpleNamespace(
                channel=SimpleNamespace(
                    edge=SimpleNamespace(community_points=None),
                    community_points_settings=None,
                )
            )
        )
    )
    twitch = twitch_with_gql(gql)
    streamer = SimpleNamespace(
        username="example",
        channel_points=55,
        activeMultipliers=[{"factor": 2}],
        community_goals={"existing": object()},
        settings=SimpleNamespace(community_goals=True),
    )

    twitch.load_channel_points_context(streamer)

    assert streamer.channel_points == 55
    assert streamer.activeMultipliers == [{"factor": 2}]


def test_partial_channel_points_without_balance_preserves_state():
    payload = {
        "data": {
            "community": {
                "channel": {
                    "self": {"communityPoints": {}},
                }
            }
        },
        "extensions": {"operationName": "ChannelPointsContext"},
    }
    gql = GQL(
        client_session(), post_request=lambda *args, **kwargs: FakeResponse(payload)
    )
    twitch = twitch_with_gql(gql)
    streamer = SimpleNamespace(
        username="example",
        channel_points=55,
        activeMultipliers=[{"factor": 2}],
        community_goals={},
        settings=SimpleNamespace(community_goals=True),
    )

    twitch.load_channel_points_context(streamer)

    assert streamer.channel_points == 55
    assert streamer.activeMultipliers == [{"factor": 2}]


def test_claim_drop_uses_typed_claim_status(monkeypatch):
    drop = SimpleNamespace(
        has_code_reward=lambda: False,
        drop_instance_id="instance-1",
        id="drop-1",
        dt_match=True,
        is_claimed=False,
    )
    gql = SimpleNamespace(
        claim_drop_rewards=lambda drop_instance_id: SimpleNamespace(
            status="ELIGIBLE_FOR_ALL", errors=[]
        )
    )
    twitch = twitch_with_gql(gql)
    twitch.completed_drop_campaigns = set()
    saved = []
    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: [{}]
    )
    monkeypatch.setattr(
        Twitch,
        "_Twitch__save_drop_claim_analytics",
        lambda self, drop, **kwargs: saved.append(drop.id),
    )

    assert twitch.claim_drop(drop) is True
    assert saved == ["drop-1"]


def test_claim_drop_returns_false_for_typed_errors():
    drop = SimpleNamespace(has_code_reward=lambda: False, drop_instance_id="instance-1")
    twitch = twitch_with_gql(
        SimpleNamespace(
            claim_drop_rewards=lambda drop_instance_id: SimpleNamespace(
                status=None, errors=["not eligible"]
            )
        )
    )

    assert twitch.claim_drop(drop) is False


def test_get_broadcast_id_uses_typed_stream_info(monkeypatch):
    twitch = twitch_with_gql(SimpleNamespace())
    monkeypatch.setattr(
        Twitch,
        "get_stream_info",
        lambda self, streamer: {"stream": {"id": "broadcast-1"}},
    )

    assert twitch.get_broadcast_id(SimpleNamespace(username="example")) == "broadcast-1"


def test_get_broadcast_id_returns_none_when_stream_info_is_unavailable(monkeypatch):
    twitch = twitch_with_gql(SimpleNamespace())
    monkeypatch.setattr(Twitch, "get_stream_info", lambda self, streamer: None)

    assert twitch.get_broadcast_id(SimpleNamespace(username="example")) is None


def test_inventory_typed_response_retains_richer_raw_payload():
    inventory = {
        "dropCampaignsInProgress": None,
        "gameEventDrops": [{"id": "reward-1", "name": "Reward"}],
        "completedRewardCampaigns": [{"id": "campaign-1"}],
    }
    payload = {
        "data": {"currentUser": {"inventory": inventory}},
        "extensions": {"operationName": "Inventory"},
    }
    gql = GQL(
        client_session(), post_request=lambda *args, **kwargs: FakeResponse(payload)
    )

    response = gql.get_inventory()

    assert response.campaigns is None
    assert response.inventory == inventory


def test_drop_campaign_data_retains_badge_distribution_type():
    campaign = {
        "id": "campaign-1",
        "name": "Badge Campaign",
        "status": "ACTIVE",
        "game": {"id": "game-1", "slug": "game", "displayName": "Game"},
        "allow": {"channels": None},
        "startAt": "2026-01-01T00:00:00Z",
        "endAt": "2026-02-01T00:00:00Z",
        "timeBasedDrops": [
            {
                "id": "drop-1",
                "name": "Badge Drop",
                "startAt": "2026-01-01T00:00:00Z",
                "endAt": "2026-02-01T00:00:00Z",
                "requiredMinutesWatched": 15,
                "requiredSubs": 0,
                "benefitEdges": [
                    {
                        "benefit": {
                            "id": "benefit-1",
                            "name": "Chat Badge",
                            "distributionType": "BADGE",
                            "imageAssetURL": "https://example/badge.png",
                        },
                        "entitlementLimit": 1,
                    }
                ],
            }
        ],
    }
    payload = [
        {
            "data": {"user": {"dropCampaign": campaign}},
            "extensions": {"operationName": "DropCampaignDetails"},
        }
    ]
    gql = GQL(
        client_session(), post_request=lambda *args, **kwargs: FakeResponse(payload)
    )

    result = gql.get_drop_campaign_data(["campaign-1"])

    benefit = result[0]["timeBasedDrops"][0]["benefitEdges"][0]["benefit"]
    assert benefit["distributionType"] == "BADGE"
    assert benefit["id"] == "benefit-1"
    assert result[0] is not campaign


def test_inventory_typed_parsing_does_not_replace_raw_campaign_dicts():
    campaign = {
        "id": "campaign-1",
        "name": "Campaign",
        "game": {"id": "game-1", "displayName": "Game"},
        "timeBasedDrops": [
            {
                "id": "drop-1",
                "name": "Reward",
                "endAt": "2099-01-01T00:00:00Z",
                "startAt": "2020-01-01T00:00:00Z",
                "benefitEdges": [{"benefit": {"name": "Badge"}}],
                "requiredMinutesWatched": 10,
                "requiredSubs": 0,
                "self": {
                    "hasPreconditionsMet": True,
                    "currentMinutesWatched": 5,
                    "currentSubs": 0,
                    "dropInstanceID": "instance-1",
                    "isClaimed": False,
                },
            }
        ],
    }
    payload = {
        "data": {"currentUser": {"inventory": {"dropCampaignsInProgress": [campaign]}}},
        "extensions": {"operationName": "Inventory"},
    }
    gql = GQL(
        client_session(), post_request=lambda *args, **kwargs: FakeResponse(payload)
    )

    response = gql.get_inventory()

    assert response.campaigns[0].id == "campaign-1"
    assert isinstance(response.inventory["dropCampaignsInProgress"][0], dict)
    assert (
        response.inventory["dropCampaignsInProgress"][0]["game"]["displayName"]
        == "Game"
    )
    assert isinstance(
        payload["data"]["currentUser"]["inventory"]["dropCampaignsInProgress"][0],
        dict,
    )


def test_inventory_uses_partial_data_when_optional_field_returns_gql_error():
    inventory = {
        "dropCampaignsInProgress": None,
        "gameEventDrops": None,
        "completedRewardCampaigns": [],
    }
    payload = {
        "data": {"currentUser": {"inventory": inventory}},
        "errors": [
            {
                "message": "service error",
                "path": ["currentUser", "inventory", "gameEventDrops"],
            }
        ],
        "extensions": {"operationName": "Inventory"},
    }
    gql = GQL(
        client_session(), post_request=lambda *args, **kwargs: FakeResponse(payload)
    )

    response = gql.get_inventory()

    assert response.inventory == inventory
    assert len(response.errors) == 1
    assert response.errors[0].message == "service error"


def test_dashboard_typed_response_retains_full_raw_payload():
    payload = {
        "data": {
            "currentUser": {
                "dropCampaigns": None,
                "rewardCampaigns": [{"id": "campaign-1", "status": "ACTIVE"}],
            },
            "rewardCampaignsAvailableToUser": [{"id": "campaign-2"}],
        },
        "extensions": {"operationName": "ViewerDropsDashboard"},
    }
    gql = GQL(
        client_session(), post_request=lambda *args, **kwargs: FakeResponse(payload)
    )

    response = gql.get_viewer_drops_dashboard()

    assert response.campaigns is None
    assert response.raw_response == payload


def test_dashboard_extraction_ignores_non_campaign_values():
    twitch = twitch_with_gql(
        SimpleNamespace(
            get_viewer_drops_dashboard=lambda: SimpleNamespace(
                raw_response={
                    "data": {
                        "currentUser": {
                            "dropCampaigns": [None, "invalid", {"id": "campaign-1"}]
                        }
                    }
                }
            )
        )
    )

    assert twitch._Twitch__get_drops_dashboard() == [
        {"id": "campaign-1", "_is_reward_campaign": False}
    ]


def test_campaign_details_retries_viewer_context_after_null_user():
    calls = []

    def post_batch(operation_name, requests):
        calls.append(requests)
        if len(calls) == 1:
            return [{"data": {"user": None}}]
        return [
            {"data": {"user": {"dropCampaign": {"id": "campaign-1", "name": "Drop"}}}}
        ]

    twitch = twitch_with_gql(SimpleNamespace(post_gql_request_batch_raw=post_batch))
    twitch.twitch_login = SimpleNamespace(
        get_user_id=lambda: "viewer-id", username="viewer"
    )
    twitch.log_drop_checks = False

    campaigns = twitch._Twitch__get_campaigns_details(
        [{"id": "campaign-1"}],
        campaign_channel_id_by_id={"campaign-1": "restricted-channel-id"},
    )

    assert campaigns == [{"id": "campaign-1", "name": "Drop"}]
    assert calls[0][0]["variables"]["channelLogin"] == "restricted-channel-id"
    assert calls[1][0]["variables"]["channelLogin"] == "viewer-id"


def campaign_details_twitch(post_batch):
    twitch = twitch_with_gql(SimpleNamespace(post_gql_request_batch_raw=post_batch))
    twitch.twitch_login = SimpleNamespace(
        get_user_id=lambda: "viewer-id", username="viewer"
    )
    twitch.log_drop_checks = False
    twitch.campaign_details_withheld_logged = False
    twitch.campaign_details_withheld_streak = 0
    return twitch


WITHHELD_CAMPAIGN = {"data": {"user": {"id": "viewer-id", "dropCampaign": None}}}
LOADED_CAMPAIGN = {"data": {"user": {"dropCampaign": {"id": "b", "name": "Drop"}}}}


@pytest.mark.parametrize(
    "withheld_response",
    [
        WITHHELD_CAMPAIGN,
        {"data": {"currentUser": {"id": "viewer-id", "dropCampaign": None}}},
        {"data": {"dropCampaign": None}},
    ],
    ids=["user", "current-user", "top-level"],
)
def test_campaign_details_warns_once_when_twitch_withholds_every_campaign(
    caplog, withheld_response
):
    # Twitch answers a TV-client login with a null dropCampaign and no errors.
    twitch = campaign_details_twitch(
        lambda operation_name, requests: [withheld_response for _ in requests]
    )

    with caplog.at_level(logging.WARNING):
        for campaigns in ([{"id": "a"}, {"id": "b"}], [{"id": "c"}, {"id": "d"}]):
            assert twitch._Twitch__get_campaigns_details(campaigns) == []
        assert "withholds campaign details" not in caplog.text

        assert twitch._Twitch__get_campaigns_details([{"id": "e"}]) == []
        assert twitch._Twitch__get_campaigns_details([{"id": "f"}]) == []

    warnings = [r for r in caplog.records if "withholds campaign details" in r.message]
    assert len(warnings) == 1
    assert "no details for 5 Drop campaign requests" in warnings[0].message
    # The TV login points users at the opt-in Android login.
    assert '"android_login": True' in warnings[0].message


def test_campaign_details_withheld_warning_under_android_login_has_no_hint(caplog):
    twitch = campaign_details_twitch(
        lambda operation_name, requests: [WITHHELD_CAMPAIGN for _ in requests]
    )
    twitch.twitch_login.client_id = ANDROID_CLIENT_ID

    with caplog.at_level(logging.WARNING):
        for index in range(5):
            twitch._Twitch__get_campaigns_details([{"id": f"campaign-{index}"}])

    warnings = [r for r in caplog.records if "no details for 5" in r.message]
    assert len(warnings) == 1
    assert "from the Android app login too" in warnings[0].message
    assert "android_login" not in warnings[0].message


def test_campaign_details_stale_campaign_does_not_warn_when_others_load(caplog):
    # A working login gets a null campaign for a stale ID, but each sync's
    # other lookups load campaigns.
    twitch = campaign_details_twitch(
        lambda operation_name, requests: [
            (
                LOADED_CAMPAIGN
                if request["variables"]["dropID"] == "b"
                else WITHHELD_CAMPAIGN
            )
            for request in requests
        ]
    )

    with caplog.at_level(logging.WARNING):
        for _ in range(6):
            assert twitch._Twitch__get_campaigns_details([{"id": "stale"}]) == []
            assert twitch._Twitch__get_campaigns_details([{"id": "b"}]) != []

    assert "withholds campaign details" not in caplog.text
    assert twitch.campaign_details_withheld_logged is False


def test_campaign_details_finished_campaign_lookups_do_not_count(caplog):
    # A working login with no open campaign can still resolve many finished
    # campaign IDs from its inventory, and Twitch nulls each stale one.
    twitch = campaign_details_twitch(
        lambda operation_name, requests: [WITHHELD_CAMPAIGN for _ in requests]
    )
    stale = [{"id": f"finished-{index}"} for index in range(6)]

    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            assert twitch._Twitch__get_campaigns_details(stale, may_be_stale=True) == []

    assert "withholds campaign details" not in caplog.text
    assert twitch.campaign_details_withheld_streak == 0


@pytest.mark.parametrize(
    "response_item",
    [
        {"errors": [{"message": "failed integrity check"}], "data": None},
        {"data": {"user": None}},
        {"data": {"user": {"id": "viewer-id"}}},
    ],
    ids=["graphql-error", "null-user", "no-campaign-field"],
)
def test_campaign_details_does_not_blame_the_login_for_other_misses(
    caplog, response_item
):
    twitch = campaign_details_twitch(
        lambda operation_name, requests: [response_item for _ in requests]
    )

    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            twitch._Twitch__get_campaigns_details([{"id": "a"}, {"id": "b"}])

    assert "withholds campaign details" not in caplog.text
    assert twitch.campaign_details_withheld_streak == 0


def test_campaign_sync_accepts_partial_inventory_without_progress(monkeypatch):
    twitch = twitch_with_gql(SimpleNamespace())
    twitch.log_drop_checks = False
    monkeypatch.setattr(
        Twitch,
        "_Twitch__get_inventory",
        lambda self: {"gameEventDrops": []},
    )

    twitch._Twitch__sync_campaigns([])


def test_category_filter_bypasses_campaign_lookup_when_drops_are_disabled():
    twitch = twitch_with_gql(SimpleNamespace())

    assert twitch.filter_categories_with_active_drops(
        ["Just Chatting"], drops_enabled=False
    ) == ["Just Chatting"]


@pytest.mark.parametrize("inventory", [None, {}])
def test_category_filter_skips_discovery_when_inventory_is_unavailable(
    monkeypatch, inventory
):
    twitch = twitch_with_gql(SimpleNamespace())
    monkeypatch.setattr(
        Twitch,
        "_Twitch__get_inventory",
        lambda self: inventory,
    )

    assert twitch.filter_categories_with_active_drops(["Rust", "Diablo IV"]) == []


def test_category_filter_does_not_resurrect_completed_twitch_category(monkeypatch):
    twitch = twitch_with_gql(SimpleNamespace())
    twitch.category_campaign_eligibility = {}
    monkeypatch.setattr(
        Twitch,
        "_Twitch__get_inventory",
        lambda self: {"completedRewardCampaigns": [{"id": "campaign-1"}]},
    )
    monkeypatch.setattr(
        Twitch,
        "_Twitch__active_drop_category_slugs_from_campaigns",
        lambda self, inventory, requested: ({}, {"two-point-museum"}),
    )
    fallback_calls = []
    monkeypatch.setattr(
        Twitch,
        "_Twitch__awarded_benefits",
        lambda self, inventory: pytest.fail(
            "fallback discovery should not inspect awarded benefits"
        ),
    )

    def fallback(self, categories, known_slugs, inventory=None):
        fallback_calls.append(known_slugs)
        return {"two-point-museum": datetime(2099, 1, 1)}

    monkeypatch.setattr(Twitch, "_Twitch__twitchdrops_app_fallback", fallback)
    monkeypatch.setattr(
        Twitch,
        "_Twitch__replace_category_campaign_eligibility",
        lambda self, slug, eligibility: None,
    )
    monkeypatch.setattr(Twitch, "_Twitch__log_category", lambda *args, **kwargs: None)

    assert twitch.filter_categories_with_active_drops(["two-point-museum"]) == []
    assert fallback_calls == [{"two-point-museum"}]


def test_category_filter_merges_campaign_filtered_fallback_for_twitch_game(
    monkeypatch,
):
    # Twitch reported only a completed Rust campaign, and its Albion campaign
    # has a later deadline than a campaign Twitch omitted. Once the fallback
    # filtered each game's gist campaigns against Twitch's, the remaining gist
    # deadlines are real, unreported campaigns and must be merged.
    twitch = twitch_with_gql(SimpleNamespace())
    twitch.category_campaign_eligibility = {}
    monkeypatch.setattr(
        Twitch,
        "_Twitch__get_inventory",
        lambda self: {"gameEventDrops": []},
    )
    monkeypatch.setattr(
        Twitch,
        "_Twitch__active_drop_category_slugs_from_campaigns",
        lambda self, inventory, requested: (
            {"albion-online": datetime(2099, 2, 1)},
            {"rust", "albion-online"},
        ),
    )

    def fallback(self, categories, known_slugs, inventory=None):
        self.twitchdrops_app_campaign_filtered_slugs = {"rust", "albion-online"}
        return {
            "rust": datetime(2099, 1, 1),
            "albion-online": datetime(2098, 1, 1),
        }

    monkeypatch.setattr(Twitch, "_Twitch__twitchdrops_app_fallback", fallback)

    assert twitch.filter_categories_with_active_drops(["rust", "albion-online"]) == [
        "rust",
        "albion-online",
    ]
    assert twitch.category_campaign_deadlines["rust"] == datetime(2099, 1, 1)
    assert twitch.category_campaign_deadlines["albion-online"] == datetime(2098, 1, 1)


def test_category_filter_uses_fallback_for_game_twitch_did_not_expose(monkeypatch):
    twitch = twitch_with_gql(SimpleNamespace())
    twitch.category_campaign_eligibility = {}
    monkeypatch.setattr(
        Twitch,
        "_Twitch__get_inventory",
        lambda self: {"gameEventDrops": []},
    )
    monkeypatch.setattr(
        Twitch,
        "_Twitch__active_drop_category_slugs_from_campaigns",
        lambda self, inventory, requested: ({}, set()),
    )

    def fallback(self, categories, known_slugs, inventory=None):
        known_slugs.add("two-point-museum")
        return {"two-point-museum": datetime(2099, 1, 1)}

    monkeypatch.setattr(Twitch, "_Twitch__twitchdrops_app_fallback", fallback)

    assert twitch.filter_categories_with_active_drops(["two-point-museum"]) == [
        "two-point-museum"
    ]


def test_category_filter_preserves_unconfigured_wildcard_deadlines(monkeypatch):
    twitch = twitch_with_gql(SimpleNamespace())
    twitch.category_campaign_eligibility = {}
    twitch.category_campaign_deadlines = {
        "predecessor": datetime(2099, 1, 1),
        "expired-game": datetime(2000, 1, 1),
    }
    monkeypatch.setattr(
        Twitch,
        "_Twitch__get_inventory",
        lambda self: {"gameEventDrops": []},
    )
    monkeypatch.setattr(
        Twitch,
        "_Twitch__active_drop_category_slugs_from_campaigns",
        lambda self, inventory, requested: (
            {"inventory-game": datetime(2099, 2, 1)},
            {"inventory-game"},
        ),
    )
    monkeypatch.setattr(
        Twitch,
        "_Twitch__twitchdrops_app_fallback",
        lambda self, categories, known_slugs, inventory=None: {},
    )

    assert twitch.filter_categories_with_active_drops(["inventory-game"]) == [
        "inventory-game"
    ]

    # Wildcard deadlines the configured evaluation didn't cover survive the
    # preferred pass (so the drop pick keeps real deadlines between wildcard
    # cycles), expired ones are pruned, and the fresh evaluation wins for the
    # games it did evaluate.
    assert twitch.category_campaign_deadlines["predecessor"] == datetime(2099, 1, 1)
    assert twitch.category_campaign_deadlines["inventory-game"] == datetime(2099, 2, 1)
    assert "expired-game" not in twitch.category_campaign_deadlines


def test_category_filter_prunes_requested_category_whose_campaign_ended(monkeypatch):
    twitch = twitch_with_gql(SimpleNamespace())
    twitch.category_campaign_eligibility = {}
    twitch.category_log_level = logging.INFO
    twitch.category_campaign_deadlines = {
        # "ended-game" is still configured (requested) but Twitch no longer
        # reports an active campaign for it this cycle -- its old, not-yet-
        # elapsed deadline must not linger just because the timestamp itself
        # hasn't passed.
        "ended-game": datetime(2099, 1, 1),
        "unrequested-game": datetime(2099, 1, 1),
    }
    monkeypatch.setattr(
        Twitch,
        "_Twitch__get_inventory",
        lambda self: {"gameEventDrops": []},
    )
    monkeypatch.setattr(
        Twitch,
        "_Twitch__active_drop_category_slugs_from_campaigns",
        lambda self, inventory, requested: ({}, set()),
    )
    monkeypatch.setattr(
        Twitch,
        "_Twitch__twitchdrops_app_fallback",
        lambda self, categories, known_slugs, inventory=None: {},
    )

    twitch.filter_categories_with_active_drops(["ended-game"])

    assert "ended-game" not in twitch.category_campaign_deadlines
    assert twitch.category_campaign_deadlines["unrequested-game"] == datetime(
        2099, 1, 1
    )


@pytest.mark.parametrize(
    ("order", "categories", "expected"),
    [
        (
            "ORDER",
            ["fallback-game", "inventory-game"],
            ["fallback-game", "inventory-game"],
        ),
        (
            "EXPIRATION",
            ["inventory-game", "fallback-game"],
            ["fallback-game", "inventory-game"],
        ),
    ],
)
def test_category_filter_orders_campaigns_across_inventory_and_fallback(
    monkeypatch, order, categories, expected
):
    twitch = twitch_with_gql(SimpleNamespace())
    twitch.category_campaign_eligibility = {}
    monkeypatch.setattr(
        Twitch,
        "_Twitch__get_inventory",
        lambda self: {"gameEventDrops": []},
    )
    monkeypatch.setattr(
        Twitch,
        "_Twitch__active_drop_category_slugs_from_campaigns",
        lambda self, inventory, requested: (
            {"inventory-game": datetime(2099, 2, 1)},
            {"inventory-game"},
        ),
    )
    monkeypatch.setattr(
        Twitch,
        "_Twitch__twitchdrops_app_fallback",
        lambda self, categories, known_slugs, inventory=None: {
            "fallback-game": datetime(2099, 1, 1)
        },
    )

    assert (
        twitch.filter_categories_with_active_drops(categories, order=order) == expected
    )


def test_wildcard_catalog_keeps_external_gist_candidates_despite_slug_mutation(
    monkeypatch,
):
    twitch = twitch_with_gql(SimpleNamespace())
    monkeypatch.setattr(
        Twitch,
        "_Twitch__get_inventory",
        lambda self: {"gameEventDrops": []},
    )
    monkeypatch.setattr(
        Twitch,
        "_Twitch__active_drop_category_slugs_from_campaigns",
        lambda self, inventory, requested: (
            {"inventory-game": datetime(2099, 2, 1)},
            {"inventory-game"},
        ),
    )

    def fallback(self, categories, known_slugs, inventory=None):
        known_slugs.add("predecessor")
        return {"predecessor": datetime(2099, 1, 1)}

    monkeypatch.setattr(Twitch, "_Twitch__twitchdrops_app_fallback", fallback)
    monkeypatch.setattr(Twitch, "_Twitch__log_category", lambda *args, **kwargs: None)

    assert twitch.get_wildcard_categories_with_active_drops() == [
        "predecessor",
        "inventory-game",
    ]


def test_category_streamer_keeps_fallback_eligibility_when_twitch_omits_campaign():
    twitch = twitch_with_gql(
        SimpleNamespace(
            get_available_drops=lambda channel_id: SimpleNamespace(
                campaigns=[], campaigns_available=True
            )
        )
    )
    twitch.log_drop_checks = False
    twitch.category_campaign_eligibility = {("djs", "example-dj"): (1, 1)}
    twitch.twitchdrops_app_campaigns = {
        "djs": [{"id": "fallback-campaign", "channels": [], "game_name": "DJs"}]
    }
    twitch.discovered_open_drop_campaigns = []
    streamer = SimpleNamespace(
        channel_id="channel-1",
        username="example-dj",
        from_category=True,
        from_badge_campaign=False,
        stream=SimpleNamespace(game_name=lambda: "DJs"),
    )

    campaign_ids = twitch._Twitch__get_campaign_ids_from_streamer(streamer)

    assert campaign_ids == ["fallback-campaign"]
    assert twitch.category_campaign_eligibility[("djs", "example-dj")] == (1, 1)


def test_wildcard_streamer_requires_twitch_to_advertise_external_campaign():
    twitch = twitch_with_gql(
        SimpleNamespace(
            get_available_drops=lambda channel_id: SimpleNamespace(
                campaigns=[], campaigns_available=True
            )
        )
    )
    twitch.log_drop_checks = False
    twitch.category_campaign_eligibility = {("djs", "example-dj"): (1, 1)}
    twitch.twitchdrops_app_campaigns = {
        "djs": [{"id": "fallback-campaign", "channels": [], "game_name": "DJs"}]
    }
    twitch.active_drop_campaigns = {}
    twitch.discovered_open_drop_campaigns = []
    streamer = SimpleNamespace(
        channel_id="channel-1",
        username="example-dj",
        from_category=True,
        from_wildcard_category=True,
        from_badge_campaign=False,
        stream=SimpleNamespace(game_name=lambda: "DJs"),
    )

    campaign_ids = twitch._Twitch__get_campaign_ids_from_streamer(streamer)

    assert campaign_ids == []
    assert twitch.category_campaign_eligibility[("djs", "example-dj")] == (0, 1)


def test_category_streamer_honors_empty_twitch_campaign_response_without_fallback():
    twitch = twitch_with_gql(
        SimpleNamespace(
            get_available_drops=lambda channel_id: SimpleNamespace(
                campaigns=[], campaigns_available=True
            )
        )
    )
    twitch.log_drop_checks = False
    twitch.category_campaign_eligibility = {("game", "example"): (1, 1)}
    twitch.twitchdrops_app_campaigns = {}
    streamer = SimpleNamespace(
        channel_id="channel-1",
        username="example",
        from_category=True,
        stream=SimpleNamespace(game_name=lambda: "Game"),
    )

    campaign_ids = twitch._Twitch__get_campaign_ids_from_streamer(streamer)

    assert campaign_ids == []
    assert twitch.category_campaign_eligibility[("game", "example")] == (0, 0)


def test_category_eligibility_replacement_preserves_other_games():
    twitch = twitch_with_gql(SimpleNamespace())
    twitch.category_campaign_eligibility = {
        ("old-game", "stale"): (1, 1),
        ("other-game", "keep"): (1, 2),
    }

    twitch._Twitch__replace_category_campaign_eligibility("old-game", {"fresh": (2, 2)})

    assert twitch.category_campaign_eligibility == {
        ("old-game", "fresh"): (2, 2),
        ("other-game", "keep"): (1, 2),
    }


def test_category_search_uses_fallback_game_name_for_directory_slug(monkeypatch):
    twitch = twitch_with_gql(SimpleNamespace())
    twitch.twitchdrops_app_campaigns = {"bitcraft": [{"channels": []}]}
    twitch.twitchdrops_app_game_names = {"bitcraft": "BitCraft Online"}
    twitch.category_campaign_eligibility = {}
    calls = []

    def helix_get(endpoint, params):
        calls.append((endpoint, params))
        if endpoint == "search/categories":
            return {
                "data": [
                    {"id": "wrong", "name": "BIT RAT : Singularity"},
                    {"id": "bitcraft-id", "name": "BitCraft Online"},
                ]
            }
        return {"data": []}

    monkeypatch.setattr(
        Twitch, "_Twitch__helix_get", lambda self, *args: helix_get(*args)
    )
    monkeypatch.setattr(Twitch, "_Twitch__log_category", lambda *args, **kwargs: None)

    assert twitch.get_live_streamers_for_category("bitcraft") == []
    assert calls[0] == (
        "search/categories",
        {"query": "BitCraft Online", "first": 100},
    )
    assert calls[1][1]["game_id"] == "bitcraft-id"


def test_category_search_prefers_resolved_game_campaign_allowlist(monkeypatch):
    twitch = twitch_with_gql(SimpleNamespace())
    twitch.active_drop_campaigns = {
        "actual-game": [{"id": "campaign-1", "channels": ["allowed_channel"]}]
    }
    twitch.twitchdrops_app_campaigns = {}
    twitch.twitchdrops_app_game_names = {}
    twitch.category_campaign_eligibility = {}
    calls = []

    def helix_get(endpoint, params):
        calls.append((endpoint, params))
        if endpoint == "search/categories":
            return {"data": [{"id": "actual-id", "name": "Actual Game"}]}
        assert params["user_login"] == ["allowed_channel"]
        return {
            "data": [
                {
                    "user_login": "allowed_channel",
                    "game_id": "actual-id",
                    "viewer_count": 10,
                }
            ]
        }

    monkeypatch.setattr(
        Twitch, "_Twitch__helix_get", lambda self, *args: helix_get(*args)
    )
    monkeypatch.setattr(Twitch, "_Twitch__log_category", lambda *args, **kwargs: None)

    assert twitch.get_live_streamers_for_category(
        "configured-alias", drops_enabled=False
    ) == ["allowed_channel"]
    assert [endpoint for endpoint, _ in calls] == ["search/categories", "streams"]
    assert twitch.category_campaign_eligibility == {
        ("actual-game", "allowed_channel"): (1, 1)
    }


def _mixed_campaign_twitch(
    monkeypatch,
    live,
    allow_listed=("grayzonewarfare",),
    campaigns=None,
    calls=None,
    directory_logins=None,
    fail_batch_lookup=False,
    catalog=False,
    directory_has_next_page=False,
    game_name="Gray Zone Warfare",
    directory_response=None,
):
    # Gray Zone Warfare, 2026-10-25: "Rogue Ops - Stage 1" was open to every
    # channel while "Rogue Ops - MADFINGER" was limited to grayzonewarfare.
    # `live` maps every live login to its viewer count; allow-listed channels
    # are only found through the per-login lookup, the rest through the
    # category's stream list. Every live channel has Drops enabled (is in the
    # Drops-enabled directory) unless `directory_logins` says otherwise. Like
    # Twitch, the directory reports whether another page follows
    # (`directory_has_next_page`; None leaves page info out).
    # Every Helix and GQL request is appended to `calls` when one is given.
    calls = [] if calls is None else calls
    discovered = [login for login in live if login not in allow_listed]
    game_slug = game_name.lower().replace(" ", "-")
    streams = {
        "edges": [
            {"node": {"broadcaster": {"login": login}}}
            for login in (live if directory_logins is None else directory_logins)
        ]
    }
    if directory_has_next_page is not None:
        streams["pageInfo"] = {"hasNextPage": directory_has_next_page}
    directory = directory_response or {
        "data": {"game": {"id": "gzw-id", "streams": streams}}
    }

    def post_gql_request_raw(operation, request):
        calls.append(("gql", operation))
        return directory

    twitch = twitch_with_gql(SimpleNamespace(post_gql_request_raw=post_gql_request_raw))
    campaigns = campaigns or [
        {"id": "stage-1", "channels": []},
        {"id": "madfinger", "channels": list(allow_listed)},
    ]
    # Twitch's own campaigns normally; `catalog` seeds twitchdrops.app records
    # instead, which discovery only consults when Twitch lists none.
    twitch.active_drop_campaigns = {} if catalog else {game_slug: campaigns}
    twitch.twitchdrops_app_campaigns = {game_slug: campaigns} if catalog else {}
    twitch.twitchdrops_app_game_names = {}
    twitch.category_campaign_eligibility = {}

    def stream(login):
        return {
            "user_login": login,
            "user_id": f"{login}-id",
            "game_id": "gzw-id",
            "viewer_count": live[login],
        }

    def helix_get(endpoint, params):
        calls.append((endpoint, params))
        if endpoint == "search/categories":
            return {"data": [{"id": "gzw-id", "name": game_name}]}
        if "user_login" in params:
            logins = params["user_login"]
            if isinstance(logins, str):
                logins = [logins]
            elif fail_batch_lookup:
                return {}  # what __helix_get returns on a request failure
            return {"data": [stream(login) for login in logins if login in live]}
        assert params["game_id"] == "gzw-id"
        if "after" in params:
            # The second page is always empty; the first advertises it.
            return {"data": []}
        return {
            "data": sorted(
                (stream(login) for login in discovered),
                key=lambda entry: -entry["viewer_count"],
            ),
            "pagination": {"cursor": "next-page"},
        }

    monkeypatch.setattr(
        Twitch, "_Twitch__helix_get", lambda self, *args: helix_get(*args)
    )
    monkeypatch.setattr(Twitch, "_Twitch__log_category", lambda *args, **kwargs: None)
    return twitch


def test_category_search_discovers_channels_for_an_all_channel_campaign(
    monkeypatch,
):
    # The allow-listed channel was offline, so only searching allow-lists found
    # nothing and the all-channel campaign was never mined.
    twitch = _mixed_campaign_twitch(
        monkeypatch, live={"big": 300, "mid": 200, "small": 100}
    )

    usernames = twitch.get_live_streamers_for_category(
        "Gray Zone Warfare", drops_enabled=False, limit=2
    )

    assert usernames == ["big", "mid"]


@pytest.mark.parametrize(
    "watch_rewards,catalog_campaigns,expected",
    [
        # Any channel of the category counts toward a reward campaign (#348).
        ({"quest-1": {}}, [], ["big", "mid"]),
        # An ordinary Drop campaign needs the Drops tag, as before.
        ({}, [], []),
        # One the catalog lists beside the reward campaign is searched for
        # first; with no tagged channel live, the others still earn the reward.
        ({"quest-1": {}}, [{"id": "gist-1", "channels": []}], ["big", "mid"]),
    ],
)
def test_category_search_ignores_the_drops_tag_for_a_reward_campaign_category(
    monkeypatch, watch_rewards, catalog_campaigns, expected
):
    twitch = _mixed_campaign_twitch(
        monkeypatch,
        live={"big": 300, "mid": 200},
        allow_listed=(),
        campaigns=[
            {"id": "quest-1", "name": "Quest", "all_channels": True, "channels": []}
        ],
        # No live channel carries the Drops tag.
        directory_logins=[],
    )
    twitch.watch_reward_campaigns = watch_rewards
    twitch.twitchdrops_app_campaigns = {"gray-zone-warfare": catalog_campaigns}

    usernames = twitch.get_live_streamers_for_category(
        "Gray Zone Warfare", drops_enabled=True, limit=2
    )

    assert usernames == expected
    # The channels found are also the ones watched for the reward: the
    # watcher asks this record, which a search without the tag otherwise
    # leaves empty.
    assert twitch.category_campaign_eligibility == {
        ("gray-zone-warfare", login): (1, 1) for login in expected
    }


@pytest.mark.parametrize(
    "directory_logins,expected", [(["tagged"], ["tagged"]), ([], [])]
)
def test_search_for_a_badge_drop_keeps_to_tagged_channels_beside_a_reward_campaign(
    monkeypatch, directory_logins, expected
):
    # The account's campaign list names only the quest in this game; the
    # badge Drop the search is for comes from the badge catalog. Only a
    # Drops-tagged channel earns it, however many others are live.
    twitch = _mixed_campaign_twitch(
        monkeypatch,
        live={"big": 300, "mid": 200, "tagged": 5},
        allow_listed=(),
        campaigns=[
            {"id": "quest-1", "name": "Quest", "all_channels": True, "channels": []}
        ],
        directory_logins=directory_logins,
    )
    twitch.watch_reward_campaigns = {"quest-1": {}}

    usernames = twitch.get_live_streamers_for_category(
        "Gray Zone Warfare",
        drops_enabled=True,
        limit=1,
        respect_campaign_restrictions=False,
        include_watch_rewards=False,
    )

    assert usernames == expected


def _quest_beside_a_drop_campaign(monkeypatch, directory_logins):
    twitch = _mixed_campaign_twitch(
        monkeypatch,
        live={"big": 300, "mid": 200, "tagged": 5},
        allow_listed=(),
        campaigns=[
            {"id": "quest-1", "name": "Quest", "all_channels": True, "channels": []},
            {"id": "drop-1", "name": "Drop", "all_channels": True, "channels": []},
        ],
        directory_logins=directory_logins,
    )
    twitch.watch_reward_campaigns = {
        "quest-1": {
            "id": "quest-1",
            "_watch_reward": {"categories": [{"id": "gzw-id", "displayName": "GZW"}]},
        }
    }
    return twitch


@pytest.mark.parametrize(
    "directory_logins,expected",
    [
        # Drops-tagged channels earn the Drop campaign and the reward both.
        (["tagged"], ["tagged"]),
        # None is live: every other channel still earns the reward (#348).
        ([], ["big", "mid"]),
    ],
)
def test_category_search_falls_back_to_untagged_channels_for_a_reward_campaign(
    monkeypatch, directory_logins, expected
):
    twitch = _quest_beside_a_drop_campaign(monkeypatch, directory_logins)

    usernames = twitch.get_live_streamers_for_category(
        "Gray Zone Warfare", drops_enabled=True, limit=2
    )

    assert usernames == expected
    assert set(twitch.category_campaign_eligibility) == {
        ("gray-zone-warfare", login) for login in expected
    }


@pytest.mark.parametrize(
    "channel_campaign_ids,expected", [(["quest-1"], ["big"]), ([], [])]
)
def test_forced_streamer_without_the_drops_tag_is_kept_for_a_reward_campaign(
    monkeypatch, channel_campaign_ids, expected
):
    # The complete Drops directory does not list the channel. It is asked
    # for its own campaigns instead, and kept when the reward campaign is
    # among them.
    twitch = _quest_beside_a_drop_campaign(monkeypatch, directory_logins=[])
    helix_get = Twitch._Twitch__helix_get

    def with_user_ids(self, *args):
        response = helix_get(self, *args)
        for stream in response.get("data") or []:
            stream.setdefault("user_id", "4242")
        return response

    monkeypatch.setattr(Twitch, "_Twitch__helix_get", with_user_ids)
    monkeypatch.setattr(
        Twitch,
        "_Twitch__get_campaigns_from_channel_id",
        lambda self, channel_id, login=None, absent_game_id=None: (
            [twitch.watch_reward_campaigns[key] for key in channel_campaign_ids],
            True,
            True,
        ),
    )

    assert (
        twitch.get_live_streamers_for_category(
            "Gray Zone Warfare|big", drops_enabled=True
        )
        == expected
    )


def test_category_search_puts_allow_listed_channels_first_for_mixed_campaigns(
    monkeypatch,
):
    twitch = _mixed_campaign_twitch(
        monkeypatch, live={"grayzonewarfare": 5, "big": 300, "mid": 200}
    )

    usernames = twitch.get_live_streamers_for_category(
        "Gray Zone Warfare", drops_enabled=True, limit=2
    )

    # The allow-listed channel earns both campaigns, so it goes first and the
    # rest of the limit is filled from regular discovery.
    assert usernames == ["grayzonewarfare", "big"]
    assert twitch.category_campaign_eligibility == {
        ("gray-zone-warfare", "grayzonewarfare"): (2, 2),
        ("gray-zone-warfare", "big"): (1, 2),
    }


def test_category_search_keeps_the_drop_pick_for_mixed_campaigns(monkeypatch):
    # Merging the allow-listed channels in after __keep_drop_pick had already
    # appended the pick trimmed the pick off, so a mixed game retired and
    # replaced its pick on every refresh.
    twitch = _mixed_campaign_twitch(
        monkeypatch, live={"grayzonewarfare": 5, "big": 300, "small": 100}
    )
    twitch.last_drop_pick_streamer = "small"

    usernames = twitch.get_live_streamers_for_category(
        "Gray Zone Warfare", drops_enabled=True, limit=2
    )

    assert usernames == ["grayzonewarfare", "small"]
    assert twitch.category_campaign_eligibility[("gray-zone-warfare", "small")] == (
        1,
        2,
    )


def test_category_search_caps_allow_listed_channels_at_the_limit(monkeypatch):
    twitch = _mixed_campaign_twitch(
        monkeypatch,
        live={"a1": 40, "a2": 30, "a3": 20, "a4": 10, "big": 300},
        allow_listed=("a1", "a2", "a3", "a4"),
    )

    usernames = twitch.get_live_streamers_for_category(
        "Gray Zone Warfare", drops_enabled=True, limit=2
    )

    assert usernames == ["a1", "a2"]


def test_category_search_records_allow_listed_eligibility_without_drops_filter(
    monkeypatch,
):
    # Twitch's allow-list vouches for its channels even when the Drops-enabled
    # directory filter is off; discovered channels stay unrecorded as before.
    twitch = _mixed_campaign_twitch(
        monkeypatch, live={"grayzonewarfare": 5, "big": 300}
    )

    usernames = twitch.get_live_streamers_for_category(
        "Gray Zone Warfare", drops_enabled=False, limit=2
    )

    assert usernames == ["grayzonewarfare", "big"]
    assert twitch.category_campaign_eligibility == {
        ("gray-zone-warfare", "grayzonewarfare"): (2, 2)
    }


def test_category_search_keeps_an_allow_listed_drop_pick_without_a_lookup(
    monkeypatch,
):
    # The pick is allow-listed but outside the allow-listed share of the limit.
    twitch = _mixed_campaign_twitch(
        monkeypatch,
        live={"a1": 40, "a2": 30, "a3": 20, "a4": 10, "big": 300},
        allow_listed=("a1", "a2", "a3", "a4"),
    )
    twitch.last_drop_pick_streamer = "a4"
    helix_get = Twitch._Twitch__helix_get
    single_lookups = []

    def counting_helix_get(self, endpoint, params):
        if endpoint == "streams" and params.get("first") == 1:
            single_lookups.append(params["user_login"])
        return helix_get(self, endpoint, params)

    monkeypatch.setattr(Twitch, "_Twitch__helix_get", counting_helix_get)

    usernames = twitch.get_live_streamers_for_category(
        "Gray Zone Warfare", drops_enabled=True, limit=2
    )

    # The restricted lookup already confirmed the pick live in the game, so
    # the merge keeps it in place of the last allow-listed channel without
    # asking Helix about it again.
    assert usernames == ["a1", "a4"]
    assert single_lookups == []
    assert twitch.category_campaign_eligibility[("gray-zone-warfare", "a4")] == (2, 2)


def _discovery_requests(calls):
    return [
        call
        for call in calls
        if call[0] == "gql" or (call[0] == "streams" and "game_id" in call[1])
    ]


def test_category_search_skips_discovery_when_allow_listed_channels_fill_limit(
    monkeypatch,
):
    # Nothing discovery finds can be used once the allow-listed channels fill
    # the limit, so the paginated stream search is not sent at all. The
    # Drops-enabled directory is, to vet the allow-listed channels.
    calls = []
    twitch = _mixed_campaign_twitch(
        monkeypatch,
        live={"a1": 40, "a2": 30, "big": 300},
        allow_listed=("a1", "a2"),
        calls=calls,
    )

    usernames = twitch.get_live_streamers_for_category(
        "Gray Zone Warfare", drops_enabled=True, limit=2
    )

    assert usernames == ["a1", "a2"]
    assert _discovery_requests(calls) == [("gql", "DirectoryPage_Game")]


def _helix_login_lookups(calls):
    return [
        login
        for endpoint, params in calls
        if endpoint == "streams" and "user_login" in params
        for login in (
            [params["user_login"]]
            if isinstance(params["user_login"], str)
            else params["user_login"]
        )
    ]


def test_allow_listed_channel_without_drops_does_not_take_a_mixed_limit(
    monkeypatch,
):
    # Issue #184: grayzonewarfare is allow-listed and live in the game, but its
    # stream is not in the Drops-enabled directory, so it earns neither
    # campaign. Placed first, it filled the limit of 1, discovery was skipped,
    # and the all-channel campaign got no channel.
    calls = []
    twitch = _mixed_campaign_twitch(
        monkeypatch,
        live={"grayzonewarfare": 5, "big": 300},
        directory_logins=("big",),
        calls=calls,
    )

    usernames = twitch.get_live_streamers_for_category(
        "Gray Zone Warfare", drops_enabled=True, limit=1
    )

    assert usernames == ["big"]
    assert twitch.category_campaign_eligibility == {
        ("gray-zone-warfare", "big"): (1, 2)
    }
    # Vetting left no allow-listed channel, so none is looked up, and the
    # directory is requested only once.
    assert _helix_login_lookups(calls) == []
    assert [call for call in calls if call[0] == "gql"] == [
        ("gql", "DirectoryPage_Game")
    ]


def test_allow_listed_channel_without_drops_is_left_out_with_room_to_spare(
    monkeypatch,
):
    # Kept with its allow-list eligibility it would read as Drops-eligible,
    # and the per-channel check keeps an allow-listed channel's eligibility,
    # so it could hold the Drops slot while earning nothing.
    twitch = _mixed_campaign_twitch(
        monkeypatch,
        live={"grayzonewarfare": 5, "big": 300},
        directory_logins=("big",),
    )

    usernames = twitch.get_live_streamers_for_category(
        "Gray Zone Warfare", drops_enabled=True, limit=3
    )

    assert usernames == ["big"]


def test_drops_enabled_allow_listed_channel_keeps_the_slot(monkeypatch):
    # The restricted lookup caps at the limit, so filtering after it let a
    # busier allow-listed channel without Drops take the only slot from one
    # with them, which then lost to discovery's bigger channel.
    twitch = _mixed_campaign_twitch(
        monkeypatch,
        live={"nodrops": 50, "withdrops": 10, "big": 300},
        allow_listed=("nodrops", "withdrops"),
        directory_logins=("withdrops", "big"),
    )

    usernames = twitch.get_live_streamers_for_category(
        "Gray Zone Warfare", drops_enabled=True, limit=1
    )

    assert usernames == ["withdrops"]
    assert twitch.category_campaign_eligibility == {
        ("gray-zone-warfare", "withdrops"): (2, 2)
    }


GZW_CAMPAIGN = {"id": "madfinger", "game": {"id": "gzw-id"}}


def _unvetted_pick_twitch(
    monkeypatch,
    live,
    channel_campaigns=([GZW_CAMPAIGN], True, True),
    allow_listed=("a1", "a2", "pick"),
    directory_logins=("a1", "a2", "big"),
    calls=None,
):
    # Issue #494: a complete Drops-enabled directory that omits the current
    # pick, while the vetted allow-listed channels fill the limit. The pick's
    # channel answers its campaign query with `channel_campaigns`, a
    # __get_campaigns_from_channel_id result; the channel IDs it is asked
    # about are returned with the miner.
    twitch = _mixed_campaign_twitch(
        monkeypatch,
        live=live,
        allow_listed=allow_listed,
        directory_logins=directory_logins,
        calls=calls,
    )
    twitch.last_drop_pick_streamer = "pick"
    channel_queries = []

    def get_campaigns_from_channel_id(
        self, channel_id, login=None, absent_game_id=None
    ):
        channel_queries.append(channel_id)
        return channel_campaigns

    monkeypatch.setattr(
        Twitch, "_Twitch__get_campaigns_from_channel_id", get_campaigns_from_channel_id
    )
    return twitch, channel_queries


def test_pick_left_out_of_a_complete_directory_keeps_its_slot(monkeypatch):
    # Albion Online: the pick was allow-listed, live and earning, but the
    # Drops-enabled directory's pages left it out, so vetting dropped it, the
    # vetted channels filled the limit and the live pick was retired.
    twitch, channel_queries = _unvetted_pick_twitch(
        monkeypatch, live={"a1": 50, "a2": 40, "pick": 10, "big": 300}
    )

    usernames = twitch.get_live_streamers_for_category(
        "Gray Zone Warfare", drops_enabled=True, limit=2
    )

    assert usernames == ["a1", "pick"]
    assert twitch.category_campaign_eligibility[("gray-zone-warfare", "pick")] == (
        2,
        2,
    )
    assert channel_queries == ["pick-id"]


def test_offline_pick_left_out_of_a_complete_directory_is_not_kept(monkeypatch):
    twitch, channel_queries = _unvetted_pick_twitch(
        monkeypatch, live={"a1": 50, "a2": 40, "big": 300}
    )

    usernames = twitch.get_live_streamers_for_category(
        "Gray Zone Warfare", drops_enabled=True, limit=2
    )

    assert usernames == ["a1", "a2"]
    assert channel_queries == []


def test_pick_without_a_campaign_on_its_channel_is_left_out(monkeypatch):
    # Issue #184: being allow-listed does not mean the stream has Drops on;
    # kept, the pick would hold the Drops slot while earning nothing.
    twitch, channel_queries = _unvetted_pick_twitch(
        monkeypatch,
        live={"a1": 50, "a2": 40, "pick": 10, "big": 300},
        channel_campaigns=([{"id": "other", "game": {"id": "other-id"}}], True, True),
    )
    twitch.category_campaign_eligibility = {("gray-zone-warfare", "pick"): (2, 2)}

    usernames = twitch.get_live_streamers_for_category(
        "Gray Zone Warfare", drops_enabled=True, limit=2
    )

    assert usernames == ["a1", "a2"]
    assert ("gray-zone-warfare", "pick") not in twitch.category_campaign_eligibility
    assert twitch.unverified_drop_picks == set()
    assert channel_queries == ["pick-id"]


def test_pick_whose_channel_lists_only_a_quest_is_left_out(monkeypatch):
    # The channel-campaign lookup can append the stored quests for the game,
    # which any channel in the category earns, so a quest says nothing about
    # whether the pick's stream has Drops enabled.
    quest = {
        "id": "quest-1",
        "_watch_reward": {"categories": [{"id": "gzw-id", "displayName": "GZW"}]},
    }
    twitch, channel_queries = _unvetted_pick_twitch(
        monkeypatch,
        live={"a1": 50, "a2": 40, "pick": 10, "big": 300},
        channel_campaigns=([quest], True, True),
    )
    # The quest does belong to this game, so only being a quest leaves it out.
    assert twitch._Twitch__campaign_is_for_game(quest, "gzw-id", "gray-zone-warfare")
    twitch.category_campaign_eligibility = {("gray-zone-warfare", "pick"): (2, 2)}

    usernames = twitch.get_live_streamers_for_category(
        "Gray Zone Warfare", drops_enabled=True, limit=2
    )

    assert usernames == ["a1", "a2"]
    assert ("gray-zone-warfare", "pick") not in twitch.category_campaign_eligibility
    assert twitch.unverified_drop_picks == set()
    assert channel_queries == ["pick-id"]


def test_pick_whose_campaign_check_fails_is_kept_one_refresh(monkeypatch):
    twitch, channel_queries = _unvetted_pick_twitch(
        monkeypatch,
        live={"a1": 50, "a2": 40, "pick": 10, "big": 300},
        channel_campaigns=([], False, False),
    )
    twitch.category_campaign_eligibility = {("gray-zone-warfare", "pick"): (2, 2)}

    assert twitch.get_live_streamers_for_category(
        "Gray Zone Warfare", drops_enabled=True, limit=2
    ) == ["a1", "a2", "pick"]
    assert twitch.category_campaign_eligibility[("gray-zone-warfare", "pick")] == (
        2,
        2,
    )
    assert twitch.unverified_drop_picks == {("gray-zone-warfare", "pick")}
    # A second failure in a row no longer keeps it.
    assert twitch.get_live_streamers_for_category(
        "Gray Zone Warfare", drops_enabled=True, limit=2
    ) == ["a1", "a2"]
    assert ("gray-zone-warfare", "pick") not in twitch.category_campaign_eligibility
    assert channel_queries == ["pick-id", "pick-id"]


def test_pick_whose_live_check_fails_is_kept_one_refresh(monkeypatch):
    # The vetted channels fill the cap in the first batch, so the pick, in the
    # second, gets its own live check, which fails.
    fillers = [f"filler_{index}" for index in range(98)]
    twitch, channel_queries = _unvetted_pick_twitch(
        monkeypatch,
        live={"a1": 50, "a2": 40, "big": 300},
        allow_listed=("a1", "a2", *fillers, "pick"),
        directory_logins=("a1", "a2", *fillers, "big"),
    )
    twitch.category_campaign_eligibility = {("gray-zone-warfare", "pick"): (2, 2)}
    fixture_helix_get = Twitch._Twitch__helix_get

    def helix_get(self, endpoint, params):
        if params.get("user_login") == "pick":
            return {}  # what __helix_get returns on a request failure
        return fixture_helix_get(self, endpoint, params)

    monkeypatch.setattr(Twitch, "_Twitch__helix_get", helix_get)

    assert twitch.get_live_streamers_for_category(
        "Gray Zone Warfare", drops_enabled=True, limit=2
    ) == ["a1", "a2", "pick"]
    assert twitch.unverified_drop_picks == {("gray-zone-warfare", "pick")}
    assert twitch.get_live_streamers_for_category(
        "Gray Zone Warfare", drops_enabled=True, limit=2
    ) == ["a1", "a2"]
    assert ("gray-zone-warfare", "pick") not in twitch.category_campaign_eligibility
    assert channel_queries == []


def test_pick_listed_by_the_directory_needs_no_campaign_check(monkeypatch):
    twitch, channel_queries = _unvetted_pick_twitch(
        monkeypatch,
        live={"a1": 50, "a2": 40, "pick": 10, "big": 300},
        directory_logins=("a1", "a2", "pick", "big"),
    )

    usernames = twitch.get_live_streamers_for_category(
        "Gray Zone Warfare", drops_enabled=True, limit=2
    )

    assert usernames == ["a1", "pick"]
    assert channel_queries == []


@pytest.mark.parametrize(
    "channel_campaigns, expected",
    [
        (([GZW_CAMPAIGN], True, True), ["a1", "pick"]),
        (([], True, True), ["a1"]),
    ],
)
def test_partial_lookup_returns_the_pick_only_once_confirmed(
    monkeypatch, channel_campaigns, expected
):
    # The pick's campaigns are checked as soon as its batch comes back, so
    # when a later batch fails the partial channels hold the pick only when
    # its channel lists a campaign for the game.
    fillers = [f"filler_{index}" for index in range(99)]
    twitch, channel_queries = _unvetted_pick_twitch(
        monkeypatch,
        live={"a1": 50, "pick": 10, "b1": 20, "big": 300},
        allow_listed=("pick", "a1", *fillers, "b1"),
        directory_logins=("a1", *fillers, "b1", "big"),
        channel_campaigns=channel_campaigns,
    )
    fixture_helix_get = Twitch._Twitch__helix_get

    def helix_get(self, endpoint, params):
        logins = params.get("user_login")
        if isinstance(logins, list) and "b1" in logins:
            return {}  # what __helix_get returns on a request failure
        return fixture_helix_get(self, endpoint, params)

    monkeypatch.setattr(Twitch, "_Twitch__helix_get", helix_get)

    with pytest.raises(CategoryLookupFailedException) as error:
        twitch.get_live_streamers_for_category(
            "Gray Zone Warfare", drops_enabled=True, limit=5
        )

    assert error.value.usernames == expected
    assert channel_queries == ["pick-id"]


@pytest.mark.parametrize(
    "channel_campaigns, pick_carried",
    [
        # Answered, with no campaign for the game: left out.
        (([], True, True), False),
        # Unanswered: carried for this refresh, outside the limit.
        (([], False, False), True),
    ],
)
def test_pick_left_out_does_not_stop_the_allow_list_lookup_early(
    monkeypatch, channel_campaigns, pick_carried
):
    # The pick leads the allow-list and 100 vetted channels follow it, so the
    # first batch reaches the cap only by counting the pick. Checked after
    # the batching had stopped, a pick left out cost the last vetted channel
    # its slot, which went to a channel discovered for the open campaign.
    allowed = [f"a{index:03d}" for index in range(100)]
    calls = []
    twitch, channel_queries = _unvetted_pick_twitch(
        monkeypatch,
        live={"pick": 1, **{login: 100 for login in allowed}, "big": 1000},
        allow_listed=("pick", *allowed),
        directory_logins=(*allowed, "big"),
        channel_campaigns=channel_campaigns,
        calls=calls,
    )
    twitch.category_campaign_eligibility = {("gray-zone-warfare", "pick"): (2, 2)}

    usernames = twitch.get_live_streamers_for_category(
        "Gray Zone Warfare", drops_enabled=True, limit=100
    )

    assert sorted(set(usernames) - {"pick"}) == allowed
    assert ("pick" in usernames) is pick_carried
    assert "big" not in usernames
    assert allowed[-1] in _helix_login_lookups(calls)
    assert channel_queries == ["pick-id"]


@pytest.mark.parametrize(
    "directory_logins, has_next_page",
    [
        # Rust, 2026-10-29: Twitch returned 98 of the 100 channels requested
        # and said more followed, so a short page is not a complete one.
        (["big"] + [f"other{index:02d}" for index in range(97)], True),
        # Without page info nothing says the list is complete.
        (["big"], None),
    ],
)
def test_incomplete_drops_directory_leaves_the_allow_list_alone(
    monkeypatch, directory_logins, has_next_page
):
    # A directory that may have left the channel out proves nothing about it.
    twitch = _mixed_campaign_twitch(
        monkeypatch,
        live={"grayzonewarfare": 5, "big": 300},
        directory_logins=directory_logins,
        directory_has_next_page=has_next_page,
    )

    usernames = twitch.get_live_streamers_for_category(
        "Gray Zone Warfare", drops_enabled=True, limit=1
    )

    assert usernames == ["grayzonewarfare"]


@pytest.mark.parametrize(
    "directory_response",
    [
        # The locally built slug is not one Twitch knows.
        {"data": {"game": None}},
        # The slug belongs to another game, whose list proves nothing here.
        {
            "data": {
                "game": {
                    "id": "other-game-id",
                    "streams": {
                        "edges": [{"node": {"broadcaster": {"login": "big"}}}],
                        "pageInfo": {"hasNextPage": False},
                    },
                }
            }
        },
        # A partial outage: errors next to an empty list.
        {
            "errors": [{"message": "service timeout"}],
            "data": {
                "game": {"streams": {"edges": [], "pageInfo": {"hasNextPage": False}}}
            },
        },
        # Nothing to vet against.
        {
            "data": {
                "game": {"streams": {"edges": [], "pageInfo": {"hasNextPage": False}}}
            }
        },
    ],
)
def test_unusable_drops_directory_leaves_the_allow_list_alone(
    monkeypatch, directory_response
):
    # Each looks like a complete page, but filtering by it would drop every
    # allow-listed channel, Drops or not.
    twitch = _mixed_campaign_twitch(
        monkeypatch,
        live={"grayzonewarfare": 5, "big": 300},
        directory_response=directory_response,
    )

    usernames = twitch.get_live_streamers_for_category(
        "Gray Zone Warfare", drops_enabled=True, limit=1
    )

    assert usernames == ["grayzonewarfare"]


def test_selection_log_counts_the_directory_loaded_for_vetting(monkeypatch):
    # The directory loaded to vet the allow-list, then discovery stopped on an
    # empty stream page: the summary counted 0 Drops-enabled channels.
    twitch = _mixed_campaign_twitch(
        monkeypatch,
        live={"grayzonewarfare": 5},
        directory_logins=("grayzonewarfare", "elsewhere"),
    )
    messages = []
    monkeypatch.setattr(
        Twitch,
        "_Twitch__log_category",
        lambda self, message, **kwargs: messages.append(message),
    )

    usernames = twitch.get_live_streamers_for_category(
        "Gray Zone Warfare", drops_enabled=True, limit=2
    )

    assert usernames == ["grayzonewarfare"]
    assert any(
        "1 allow-listed plus 0 of 2 Drops-enabled" in message for message in messages
    )


def test_special_events_allow_list_is_not_vetted_by_its_directory(monkeypatch):
    # Special-events allow-lists name channels streaming other games, which
    # that category's directory cannot list.
    twitch = _mixed_campaign_twitch(
        monkeypatch,
        live={"grayzonewarfare": 5, "big": 300},
        directory_logins=("big",),
        game_name="Special Events",
    )

    usernames = twitch.get_live_streamers_for_category(
        "Special Events", drops_enabled=True, limit=1
    )

    assert usernames == ["grayzonewarfare"]


def test_failed_drops_directory_still_places_allow_listed_channels(monkeypatch):
    # Allow-listed channels filling the limit needed no directory before, so a
    # failed directory request must not turn that refresh into a failed one.
    twitch = _mixed_campaign_twitch(
        monkeypatch,
        live={"a1": 40, "a2": 30, "big": 300},
        allow_listed=("a1", "a2"),
    )

    def failed_directory(self, game_slug, game_id=None):
        raise CategoryLookupFailedException("directory down", game_slug=game_slug)

    monkeypatch.setattr(
        Twitch, "_Twitch__get_drops_enabled_directory", failed_directory
    )

    usernames = twitch.get_live_streamers_for_category(
        "Gray Zone Warfare", drops_enabled=True, limit=2
    )

    assert usernames == ["a1", "a2"]
    assert "gray-zone-warfare" in twitch.evaluated_category_campaigns


def test_category_search_never_evicts_an_allow_listed_channel_for_a_pick(
    monkeypatch,
):
    # A discovered pick earns only the all-channel campaigns, while every
    # allow-listed channel earns those and its own, so the pick is dropped
    # rather than an allow-listed channel, and it is not looked up again.
    calls = []
    twitch = _mixed_campaign_twitch(
        monkeypatch,
        live={"a1": 40, "a2": 30, "big": 300},
        allow_listed=("a1", "a2"),
        calls=calls,
    )
    twitch.last_drop_pick_streamer = "big"
    twitch.category_campaign_eligibility = {("gray-zone-warfare", "big"): (1, 2)}

    usernames = twitch.get_live_streamers_for_category(
        "Gray Zone Warfare", drops_enabled=True, limit=2
    )

    assert usernames == ["a1", "a2"]
    assert not any(
        call[0] == "streams" and call[1].get("user_login") in ("big", ["big"])
        for call in calls
    )
    assert ("gray-zone-warfare", "big") not in twitch.category_campaign_eligibility


def test_category_search_keeps_an_unpopulated_catalog_campaign_restricted(
    monkeypatch,
):
    # A twitchdrops.app record whose channel list was not scraped says
    # all_channels: false with no channels. That is a restricted campaign with
    # unknown channels, not one open to everyone, so it must not turn the game
    # into a mixed one and get Drops-directory channels mined for it.
    calls = []
    twitch = _mixed_campaign_twitch(
        monkeypatch,
        live={"x": 5, "big": 300},
        allow_listed=("x",),
        campaigns=[
            {"id": "x-only", "all_channels": False, "channels": ["x"]},
            {"id": "unknown", "all_channels": False, "channels": []},
        ],
        calls=calls,
        catalog=True,
    )

    usernames = twitch.get_live_streamers_for_category(
        "Gray Zone Warfare", drops_enabled=True, limit=5
    )

    assert usernames == ["x"]
    assert _discovery_requests(calls) == []
    # The unpopulated record is left out entirely, as the badge flow does.
    assert twitch.category_campaign_eligibility == {("gray-zone-warfare", "x"): (1, 1)}


def test_category_search_ignores_unpopulated_catalog_campaigns(monkeypatch):
    # With every campaign an unpopulated catalog record there is nothing to
    # match channels against, so the game is searched as if the catalog had
    # no campaign data for it, the same as before mixed games were handled.
    twitch = _mixed_campaign_twitch(
        monkeypatch,
        live={"big": 300},
        allow_listed=(),
        campaigns=[{"id": "unknown", "all_channels": False, "channels": []}],
        catalog=True,
    )

    usernames = twitch.get_live_streamers_for_category(
        "Gray Zone Warfare", drops_enabled=True, limit=5
    )

    assert usernames == ["big"]
    assert twitch.category_campaign_eligibility == {
        ("gray-zone-warfare", "big"): (1, 1)
    }


def test_category_search_stops_paging_once_admissible_directory_is_exhausted(
    monkeypatch,
):
    # Allow-listed channels that are also in the Drops directory can never
    # become discovery candidates, so a window sized by the raw directory kept
    # requesting further stream pages that could not admit anyone.
    calls = []
    twitch = _mixed_campaign_twitch(
        monkeypatch,
        live={"a1": 40, "a2": 30, "big": 300, "mid": 200},
        allow_listed=("a1", "a2"),
        directory_logins=("a1", "a2", "big", "mid"),
        calls=calls,
    )

    usernames = twitch.get_live_streamers_for_category(
        "Gray Zone Warfare", drops_enabled=True, limit=30
    )

    assert usernames == ["a1", "a2", "big", "mid"]
    stream_pages = [
        call for call in calls if call[0] == "streams" and "game_id" in call[1]
    ]
    assert len(stream_pages) == 1


def test_category_search_keeps_allow_listed_channels_with_a_zero_limit(monkeypatch):
    twitch = _mixed_campaign_twitch(
        monkeypatch, live={"a1": 40, "big": 300}, allow_listed=("a1",)
    )

    usernames = twitch.get_live_streamers_for_category(
        "Gray Zone Warfare", drops_enabled=True, limit=0
    )

    assert usernames == ["a1"]


def test_category_search_reports_a_failed_batch_lookup_instead_of_dropping_the_pick(
    monkeypatch,
):
    # A failed chunk request must not count its logins as checked-and-offline,
    # or the watched pick (and every other allow-listed channel) gets retired.
    # The lookup reports the failure instead, so the category stays
    # unevaluated and its tracked streamers, the pick included, are kept
    # (issue #175).
    calls = []
    twitch = _mixed_campaign_twitch(
        monkeypatch,
        live={"gz": 5, "big": 300},
        allow_listed=("a1", "gz"),
        calls=calls,
        fail_batch_lookup=True,
    )
    twitch.last_drop_pick_streamer = "gz"

    with pytest.raises(CategoryLookupFailedException) as error:
        twitch.get_live_streamers_for_category(
            "Gray Zone Warfare", drops_enabled=True, limit=2
        )

    assert error.value.game_slug == "gray-zone-warfare"
    assert error.value.usernames == []


def test_failed_discovery_page_keeps_allow_listed_channels_in_a_mixed_game(
    monkeypatch,
):
    # The allow-list lookup worked but the category's stream list failed: the
    # allow-listed channel already found live is still reported (and its
    # eligibility seeded) instead of being lost with the failed page.
    twitch = _mixed_campaign_twitch(
        monkeypatch, live={"grayzonewarfare": 5, "big": 300}
    )
    helix_get = Twitch._Twitch__helix_get

    def failing_category_page(self, endpoint, params):
        if endpoint == "streams" and "game_id" in params:
            return {}
        return helix_get(self, endpoint, params)

    monkeypatch.setattr(Twitch, "_Twitch__helix_get", failing_category_page)

    with pytest.raises(CategoryLookupFailedException) as error:
        twitch.get_live_streamers_for_category(
            "Gray Zone Warfare", drops_enabled=True, limit=2
        )

    assert error.value.usernames == ["grayzonewarfare"]
    assert twitch.category_campaign_eligibility[
        ("gray-zone-warfare", "grayzonewarfare")
    ] == (2, 2)


def test_failed_drops_directory_keeps_allow_listed_channels_in_a_mixed_game(
    monkeypatch,
):
    # The allow-list lookup worked but the Drops-enabled directory query
    # failed: the allow-listed channel already found live is still reported,
    # as for a failed stream page.
    twitch = _mixed_campaign_twitch(
        monkeypatch, live={"grayzonewarfare": 5, "big": 300}
    )

    def failed_directory(self, game_slug, game_id=None):
        raise CategoryLookupFailedException("directory down", game_slug=game_slug)

    monkeypatch.setattr(
        Twitch, "_Twitch__get_drops_enabled_directory", failed_directory
    )

    with pytest.raises(CategoryLookupFailedException) as error:
        twitch.get_live_streamers_for_category(
            "Gray Zone Warfare", drops_enabled=True, limit=2
        )

    assert error.value.usernames == ["grayzonewarfare"]
    assert twitch.category_campaign_eligibility[
        ("gray-zone-warfare", "grayzonewarfare")
    ] == (2, 2)
    # A failed lookup does not mark the game as evaluated.
    assert "gray-zone-warfare" not in (
        getattr(twitch, "evaluated_category_campaigns", None) or set()
    )


def _restricted_partial_twitch(monkeypatch):
    # Campaign A allow-lists 150 busy channels, campaign B one quiet channel
    # and campaign C 120 offline ones. The first 100-login batch finds A's
    # channels and B's; C has none live yet, so the search goes on, and the
    # second batch fails.
    twitch = twitch_with_gql(SimpleNamespace())
    twitch.category_campaign_eligibility = {}
    twitch.last_drop_pick_streamer = None
    batches = []

    def helix_get(self, endpoint, params):
        batches.append(params["user_login"])
        if len(batches) > 1:
            return {}
        return {
            "data": [
                {
                    "user_login": login,
                    "game_id": "game-id",
                    "viewer_count": 1 if login == "b_0" else 1000 - index,
                }
                for index, login in enumerate(params["user_login"])
                if not login.startswith("c_")
            ]
        }

    monkeypatch.setattr(Twitch, "_Twitch__helix_get", helix_get)
    monkeypatch.setattr(Twitch, "_Twitch__log_category", lambda *args, **kwargs: None)
    campaigns = [
        {"channels": [f"a_{index}" for index in range(150)]},
        {"channels": ["b_0"]},
        {"channels": [f"c_{index}" for index in range(120)]},
    ]
    return twitch, campaigns


@pytest.mark.parametrize(
    "max_total, expected_count",
    [
        # Capped: one slot per campaign before any campaign gets a second.
        (2, 2),
        # Uncapped: at most target_per_campaign per campaign, not every live
        # channel found so far.
        (None, 21),
    ],
)
def test_restricted_partial_failure_selects_like_a_complete_lookup(
    monkeypatch, max_total, expected_count
):
    twitch, campaigns = _restricted_partial_twitch(monkeypatch)

    with pytest.raises(CategoryLookupFailedException) as error:
        twitch._Twitch__get_live_restricted_campaign_streamers(
            campaigns, "game-id", "Game", max_total=max_total
        )

    assert len(error.value.usernames) == expected_count
    assert "b_0" in error.value.usernames


def test_category_search_lets_allow_listed_channels_fill_a_mixed_limit(monkeypatch):
    # The per-campaign target of 20 is for restricted-only games; in a mixed
    # game allow-listed channels come first and may fill the whole limit.
    partners = [f"p{index:02d}" for index in range(22)]
    live = {login: 100 - index for index, login in enumerate(partners)}
    live["big"] = 300
    twitch = _mixed_campaign_twitch(monkeypatch, live=live, allow_listed=partners)

    usernames = twitch.get_live_streamers_for_category(
        "Gray Zone Warfare", drops_enabled=True, limit=25
    )

    assert usernames == partners + ["big"]


# a1 fills the first 100-login batch with offline fillers, so the pick falls
# in the second batch, which the tests below have Helix reject.
PICK_IN_SECOND_BATCH = ["a1"] + [f"filler_{index}" for index in range(99)] + ["pick"]


def test_unverified_allow_listed_pick_takes_no_discovery_slot_in_a_mixed_game(
    monkeypatch,
):
    # The allow-list batch holding the pick was rejected and the pick's own
    # live check failed. Kept as unknown, it must not count as an allow-listed
    # channel and shrink the room left for the all-channel campaign: those
    # discovered channels are confirmed live, and the pick only rides along.
    twitch = _mixed_campaign_twitch(
        monkeypatch,
        live={"a1": 40, "big": 300, "mid": 200, "small": 100},
        campaigns=[
            {"id": "stage-1", "channels": []},
            {"id": "madfinger", "channels": PICK_IN_SECOND_BATCH},
        ],
        allow_listed=PICK_IN_SECOND_BATCH,
        # A directory that may continue leaves the allow-list, and so the
        # batch the pick falls in, as it is.
        directory_has_next_page=True,
    )
    twitch.last_drop_pick_streamer = "pick"
    twitch.category_campaign_eligibility = {("gray-zone-warfare", "pick"): (2, 2)}
    fixture_helix_get = Twitch._Twitch__helix_get

    def helix_get(self, endpoint, params):
        logins = params.get("user_login")
        if logins == "pick":
            return {}
        if isinstance(logins, list) and "pick" in logins:
            # What __helix_get returns for a batch Helix rejected (HTTP 400).
            return {"data": [], "rejected_status": 400}
        return fixture_helix_get(self, endpoint, params)

    monkeypatch.setattr(Twitch, "_Twitch__helix_get", helix_get)

    usernames = twitch.get_live_streamers_for_category(
        "Gray Zone Warfare", drops_enabled=True, limit=3
    )

    assert usernames == ["a1", "big", "mid", "pick"]
    assert twitch.category_campaign_eligibility[("gray-zone-warfare", "pick")] == (
        2,
        2,
    )
    assert twitch.unverified_drop_picks == {("gray-zone-warfare", "pick")}


def test_unverified_pick_in_a_restricted_only_game_is_kept_one_refresh(monkeypatch):
    twitch = _mixed_campaign_twitch(
        monkeypatch,
        live={"a1": 40},
        campaigns=[{"id": "madfinger", "channels": PICK_IN_SECOND_BATCH}],
        allow_listed=PICK_IN_SECOND_BATCH,
    )
    twitch.last_drop_pick_streamer = "pick"
    twitch.category_campaign_eligibility = {("gray-zone-warfare", "pick"): (1, 1)}
    fixture_helix_get = Twitch._Twitch__helix_get

    def helix_get(self, endpoint, params):
        logins = params.get("user_login")
        if logins == "pick":
            return {}
        if isinstance(logins, list) and "pick" in logins:
            # What __helix_get returns for a batch Helix rejected (HTTP 400).
            return {"data": [], "rejected_status": 400}
        return fixture_helix_get(self, endpoint, params)

    monkeypatch.setattr(Twitch, "_Twitch__helix_get", helix_get)

    assert twitch.get_live_streamers_for_category("Gray Zone Warfare") == [
        "a1",
        "pick",
    ]
    # A second failure in a row: its carried eligibility no longer keeps it.
    assert twitch.get_live_streamers_for_category("Gray Zone Warfare") == ["a1"]
    assert ("gray-zone-warfare", "pick") not in twitch.category_campaign_eligibility


def test_badge_restricted_lookup_keeps_a_zero_limit_empty(monkeypatch):
    twitch = _mixed_campaign_twitch(
        monkeypatch, live={"a1": 40, "big": 300}, allow_listed=("a1",)
    )
    # Even a live current pick cannot push past a zero limit.
    twitch.last_drop_pick_streamer = "a1"

    usernames = twitch.get_live_streamers_for_category(
        "Gray Zone Warfare",
        drops_enabled=True,
        limit=0,
        restricted_campaigns=[{"id": "badge", "channels": ["a1"]}],
    )

    assert usernames == []


def test_category_search_keeps_every_restricted_campaign_in_a_mixed_game(
    monkeypatch,
):
    # A big allow-list ranked first used to fill the cap, so the lookup either
    # stopped before reaching a later campaign's allow-list or trimmed that
    # campaign's channels off the end. Each campaign with a live channel keeps
    # at least one slot.
    big = [f"a{index:02d}" for index in range(40)]
    live = {login: 100 + index for index, login in enumerate(big)}
    live.update({"b1": 50, "b2": 40, "open": 999})
    for chunk_size in (120, 30):
        allow_a = big + [f"off{index}" for index in range(chunk_size - len(big))]
        twitch = _mixed_campaign_twitch(
            monkeypatch,
            live=live,
            allow_listed=tuple(allow_a + ["b1", "b2"]),
            campaigns=[
                {"id": "stage-1", "channels": []},
                {"id": "a", "channels": allow_a},
                {"id": "b", "channels": ["b1", "b2"]},
            ],
        )

        usernames = twitch.get_live_streamers_for_category(
            "Gray Zone Warfare", drops_enabled=True, limit=30
        )

        assert len(usernames) == 30
        assert "b1" in usernames


def test_category_search_does_not_page_one_stream_at_a_time(monkeypatch):
    # The allow-listed channel is the top stream; a page sized only by the
    # discovered room returned just that channel and forced extra requests.
    calls = []
    twitch = _mixed_campaign_twitch(
        monkeypatch,
        live={"gz": 999, "big": 300},
        allow_listed=("gz",),
        calls=calls,
    )

    usernames = twitch.get_live_streamers_for_category(
        "Gray Zone Warfare", drops_enabled=True, limit=2
    )

    assert usernames == ["gz", "big"]
    stream_pages = [
        call for call in calls if call[0] == "streams" and "game_id" in call[1]
    ]
    assert stream_pages[0][1]["first"] >= 2


def test_capped_restricted_lookup_does_not_page_a_whole_offline_allow_list(
    monkeypatch,
):
    # Badge flow: a 3,000-login allow-list with almost everyone offline. Once
    # the cap is met the lookup may look a little further for unrepresented
    # campaigns, but must not request every chunk on each refresh.
    calls = []
    big = [f"off{index:04d}" for index in range(3000)]
    live = {f"on{index:02d}": 100 - index for index in range(30)}
    twitch = _mixed_campaign_twitch(
        monkeypatch,
        live=live,
        allow_listed=tuple(list(live) + big),
        calls=calls,
    )

    usernames = twitch.get_live_streamers_for_category(
        "Gray Zone Warfare",
        drops_enabled=True,
        limit=30,
        restricted_campaigns=[
            {"id": "badge", "channels": list(live)},
            {"id": "huge", "channels": big},
        ],
    )

    assert len(usernames) == 30
    batch_lookups = [
        call
        for call in calls
        if call[0] == "streams" and isinstance(call[1].get("user_login"), list)
    ]
    assert len(batch_lookups) <= 3


def test_restricted_lookup_keeps_each_campaign_when_adding_the_pick(monkeypatch):
    # Round-robin gives campaigns a and b one channel each; keeping the pick
    # (also on a's list) must evict a's other channel, not b's only one.
    twitch = _mixed_campaign_twitch(
        monkeypatch,
        live={"a1": 90, "b1": 80, "pick": 10},
        allow_listed=("a1", "pick", "b1"),
        campaigns=[
            {"id": "a", "channels": ["a1", "pick"]},
            {"id": "b", "channels": ["b1"]},
        ],
    )
    twitch.last_drop_pick_streamer = "pick"

    usernames = twitch.get_live_streamers_for_category(
        "Gray Zone Warfare",
        drops_enabled=True,
        limit=2,
        restricted_campaigns=[
            {"id": "a", "channels": ["a1", "pick"]},
            {"id": "b", "channels": ["b1"]},
        ],
    )

    assert sorted(usernames) == ["b1", "pick"]


def test_category_search_looks_up_an_offline_allow_listed_pick_only_once(
    monkeypatch,
):
    # The restricted lookup already asked Helix about every allow-listed login
    # (including the offline pick); the merge must not ask again just because
    # the pick's eligibility from the previous refresh is still cached.
    calls = []
    twitch = _mixed_campaign_twitch(
        monkeypatch,
        live={"a1": 40, "big": 300},
        allow_listed=("a1", "gz"),
        calls=calls,
        # A directory that may continue cannot vet the allow-list, so the
        # restricted lookup still checks gz; a complete one would leave it out.
        directory_has_next_page=True,
    )
    twitch.last_drop_pick_streamer = "gz"
    twitch.category_campaign_eligibility = {("gray-zone-warfare", "gz"): (2, 2)}

    usernames = twitch.get_live_streamers_for_category(
        "Gray Zone Warfare", drops_enabled=True, limit=2
    )

    assert usernames == ["a1", "big"]
    pick_lookups = [
        call
        for call in calls
        if call[0] == "streams" and "gz" in (call[1].get("user_login") or [])
    ]
    assert len(pick_lookups) == 1


def test_category_search_stops_at_drops_directory_result_count(monkeypatch):
    gql = SimpleNamespace(
        post_gql_request_raw=lambda operation, request: {
            "data": {
                "game": {
                    "streams": {
                        "edges": [
                            {"node": {"broadcaster": {"login": "one"}}},
                            {"node": {"broadcaster": {"login": "two"}}},
                        ]
                    }
                }
            }
        }
    )
    twitch = twitch_with_gql(gql)
    twitch.twitchdrops_app_campaigns = {}
    twitch.twitchdrops_app_game_names = {}
    twitch.category_campaign_eligibility = {}
    stream_calls = []

    def helix_get(endpoint, params):
        if endpoint == "search/categories":
            return {"data": [{"id": "game-id", "name": "Game"}]}
        stream_calls.append(params)
        return {
            "data": [
                {
                    "user_login": login,
                    "game_id": "game-id",
                    "viewer_count": viewers,
                }
                for login, viewers in (("one", 2), ("two", 1))
            ],
            "pagination": {"cursor": "more"},
        }

    monkeypatch.setattr(
        Twitch, "_Twitch__helix_get", lambda self, *args: helix_get(*args)
    )
    monkeypatch.setattr(Twitch, "_Twitch__log_category", lambda *args, **kwargs: None)

    assert twitch.get_live_streamers_for_category("game", limit=300) == [
        "one",
        "two",
    ]
    assert len(stream_calls) == 1


def test_category_search_finds_drops_channel_beyond_first_directory_page(
    monkeypatch,
):
    # Issue #211: "beyond" is Drops-enabled but only on the directory's
    # second page; discovery must still be able to pick it.
    def directory_page(login, has_next_page):
        return {
            "data": {
                "game": {
                    "id": "game-id",
                    "streams": {
                        "edges": [
                            {
                                "cursor": f"after-{login}",
                                "node": {"broadcaster": {"login": login}},
                            }
                        ],
                        "pageInfo": {"hasNextPage": has_next_page},
                    },
                }
            }
        }

    pages = [directory_page("top", True), directory_page("beyond", False)]
    gql = SimpleNamespace(post_gql_request_raw=lambda operation, request: pages.pop(0))
    twitch = twitch_with_gql(gql)
    twitch.twitchdrops_app_campaigns = {}
    twitch.twitchdrops_app_game_names = {}
    twitch.category_campaign_eligibility = {}

    def helix_get(endpoint, params):
        if endpoint == "search/categories":
            return {"data": [{"id": "game-id", "name": "Game"}]}
        return {
            "data": [
                {"user_login": login, "game_id": "game-id", "viewer_count": viewers}
                for login, viewers in (("beyond", 9), ("other", 5), ("top", 1))
            ]
        }

    monkeypatch.setattr(
        Twitch, "_Twitch__helix_get", lambda self, *args: helix_get(*args)
    )
    monkeypatch.setattr(Twitch, "_Twitch__log_category", lambda *args, **kwargs: None)

    assert twitch.get_live_streamers_for_category("game", limit=300) == [
        "beyond",
        "top",
    ]
    assert pages == []


def _drop_pick_search_twitch(
    monkeypatch, directory, pick_game_id="game-id", pick_lookup_fails=False
):
    # The streams page lists "one" and "two"; the current Drops pick is only
    # found by looking it up directly.
    gql = SimpleNamespace(
        post_gql_request_raw=lambda operation, request: {
            "data": {
                "game": {
                    "streams": {
                        "edges": [
                            {"node": {"broadcaster": {"login": login}}}
                            for login in directory
                        ]
                    }
                }
            }
        }
    )
    twitch = twitch_with_gql(gql)
    twitch.twitchdrops_app_campaigns = {}
    twitch.twitchdrops_app_game_names = {}
    twitch.category_campaign_eligibility = {}
    twitch.last_drop_pick_streamer = "pick"
    lookups = []

    def helix_get(endpoint, params):
        if endpoint == "search/categories":
            return {"data": [{"id": "game-id", "name": "Game"}]}
        if params.get("user_login") == "pick":
            lookups.append(params)
            if pick_lookup_fails:
                return {}
            return {"data": [{"user_login": "pick", "game_id": pick_game_id}]}
        return {
            "data": [
                {"user_login": login, "game_id": "game-id", "viewer_count": viewers}
                for login, viewers in (("one", 2), ("two", 1))
            ]
        }

    monkeypatch.setattr(
        Twitch, "_Twitch__helix_get", lambda self, *args: helix_get(*args)
    )
    monkeypatch.setattr(Twitch, "_Twitch__log_category", lambda *args, **kwargs: None)
    return twitch, lookups


def test_category_search_keeps_live_drop_pick_within_limit(monkeypatch):
    # Discovery's top results rotate between refreshes; the current Drops pick
    # must stay among them while it is live and Drops-enabled in the game.
    twitch, lookups = _drop_pick_search_twitch(monkeypatch, ["one", "two", "pick"])

    assert twitch.get_live_streamers_for_category("game", limit=2) == ["one", "pick"]
    assert len(lookups) == 1
    assert twitch.category_campaign_eligibility == {
        ("game", "one"): (1, 1),
        ("game", "pick"): (1, 1),
    }


def test_category_search_keeps_directory_listed_pick_when_its_live_check_fails(
    monkeypatch,
):
    # The game's Drops-enabled directory lists the pick, which already shows
    # it live here, so a failed live check changes nothing: it is kept within
    # the limit like a verified pick.
    twitch, lookups = _drop_pick_search_twitch(
        monkeypatch, ["one", "two", "pick"], pick_lookup_fails=True
    )

    assert twitch.get_live_streamers_for_category("game", limit=2) == ["one", "pick"]
    assert len(lookups) == 1
    assert twitch.category_campaign_eligibility == {
        ("game", "one"): (1, 1),
        ("game", "pick"): (1, 1),
    }
    assert twitch.unverified_drop_picks == set()


def test_category_search_keeps_unverified_pick_for_one_refresh_only(monkeypatch):
    # A failed lookup is "unknown", not "offline": dropping the pick on it is
    # the re-pick churn __keep_drop_pick exists to prevent. It is kept beside
    # the channels confirmed live, not in place of one, carrying the
    # eligibility it had. That eligibility is what admits it to this fallback,
    # so a second failure in a row must not keep (and re-seed) it again.
    twitch, lookups = _drop_pick_search_twitch(
        monkeypatch, ["one", "two"], pick_lookup_fails=True
    )
    twitch.category_campaign_eligibility = {("game", "pick"): (1, 1)}

    assert twitch.get_live_streamers_for_category("game", limit=2) == [
        "one",
        "two",
        "pick",
    ]
    assert twitch.category_campaign_eligibility == {
        ("game", "one"): (1, 1),
        ("game", "two"): (1, 1),
        ("game", "pick"): (1, 1),
    }
    assert twitch.unverified_drop_picks == {("game", "pick")}

    assert twitch.get_live_streamers_for_category("game", limit=2) == ["one", "two"]
    assert len(lookups) == 2
    assert ("game", "pick") not in twitch.category_campaign_eligibility
    # Still unresolved, so the record stays until a lookup settles it.
    assert twitch.unverified_drop_picks == {("game", "pick")}


def test_unverified_pick_stays_refused_while_its_check_keeps_failing(monkeypatch):
    # Other lookups of the same game (the badge flow, a second category
    # resolving to it) run between refreshes, and the pick's own stream
    # refresh can re-seed its eligibility. None of that may let a check that
    # keeps failing keep the pick again.
    twitch, _lookups = _drop_pick_search_twitch(
        monkeypatch, ["one", "two"], pick_lookup_fails=True
    )
    twitch.category_campaign_eligibility = {("game", "pick"): (1, 1)}

    assert twitch.get_live_streamers_for_category("game", limit=2)[-1] == "pick"
    assert twitch.get_live_streamers_for_category("game", limit=2) == ["one", "two"]
    twitch.category_campaign_eligibility[("game", "pick")] = (1, 1)

    assert twitch.get_live_streamers_for_category("game", limit=2) == ["one", "two"]
    assert twitch.unverified_drop_picks == {("game", "pick")}


def test_category_search_unverified_pick_mark_clears_once_its_check_succeeds(
    monkeypatch,
):
    twitch, _lookups = _drop_pick_search_twitch(
        monkeypatch, ["one", "two"], pick_lookup_fails=True
    )
    twitch.category_campaign_eligibility = {("game", "pick"): (1, 1)}
    twitch.get_live_streamers_for_category("game", limit=2)
    assert twitch.unverified_drop_picks == {("game", "pick")}

    recovered, _lookups = _drop_pick_search_twitch(monkeypatch, ["one", "two"])
    recovered.category_campaign_eligibility = twitch.category_campaign_eligibility
    recovered.unverified_drop_picks = twitch.unverified_drop_picks

    assert recovered.get_live_streamers_for_category("game", limit=2) == [
        "one",
        "pick",
    ]
    assert recovered.unverified_drop_picks == set()


def test_category_search_drops_pick_that_moved_to_another_game(monkeypatch):
    twitch, _lookups = _drop_pick_search_twitch(
        monkeypatch, ["one", "two", "pick"], pick_game_id="other-game"
    )

    assert twitch.get_live_streamers_for_category("game", limit=2) == ["one", "two"]


def test_category_search_keeps_eligible_pick_missing_from_capped_directory(monkeypatch):
    # The Drops-enabled directory lists at most 100 channels; a pick the
    # per-channel check still finds eligible is kept while live in the game.
    twitch, lookups = _drop_pick_search_twitch(monkeypatch, ["one", "two"])
    twitch.category_campaign_eligibility = {("game", "pick"): (1, 1)}

    assert twitch.get_live_streamers_for_category("game", limit=1) == ["pick"]
    assert len(lookups) == 1
    assert twitch.category_campaign_eligibility == {("game", "pick"): (1, 1)}


def test_category_search_does_not_look_up_pick_outside_drops_directory(monkeypatch):
    twitch, lookups = _drop_pick_search_twitch(monkeypatch, ["one", "two"])

    assert twitch.get_live_streamers_for_category("game", limit=2) == ["one", "two"]
    assert lookups == []


def _restricted_pick_twitch(monkeypatch, pick_lookup_fails=False):
    twitch = twitch_with_gql(SimpleNamespace())
    twitch.category_campaign_eligibility = {}
    twitch.last_drop_pick_streamer = "pick"

    def helix_get(endpoint, params):
        if pick_lookup_fails and params["user_login"] == "pick":
            return {}
        return {
            "data": [
                {"user_login": login, "game_id": "game-id", "viewer_count": viewers}
                for login, viewers in (("big", 100), ("pick", 5), ("other", 1))
                if login in params["user_login"]
            ]
        }

    monkeypatch.setattr(
        Twitch, "_Twitch__helix_get", lambda self, *args: helix_get(*args)
    )
    monkeypatch.setattr(Twitch, "_Twitch__log_category", lambda *args, **kwargs: None)
    return twitch


def test_restricted_search_keeps_allowlisted_drop_pick(monkeypatch):
    twitch = _restricted_pick_twitch(monkeypatch)

    usernames, eligibility, _unverified = (
        twitch._Twitch__get_live_restricted_campaign_streamers(
            [{"channels": ["big", "pick"]}], "game-id", "Game", max_total=1
        )
    )

    assert usernames == ["pick"]
    # Recording is the caller's job now; the helper hands back the counts.
    assert eligibility == {"pick": (1, 1)}


def test_restricted_search_keeps_pick_when_its_live_check_fails(monkeypatch):
    # The pick is allow-listed after 100 other channels, so the first chunk
    # (where big alone fills max_total) never reaches it and its own live
    # check runs, and fails. It is kept as unknown beside big, beyond
    # max_total for this cycle, instead of displacing the live channel.
    twitch = _restricted_pick_twitch(monkeypatch, pick_lookup_fails=True)
    # The pick was already eligible in this game.
    twitch.category_campaign_eligibility = {("game", "pick"): (1, 1)}
    channels = ["big"] + [f"filler_{index}" for index in range(99)] + ["pick"]

    usernames, eligibility, unverified = (
        twitch._Twitch__get_live_restricted_campaign_streamers(
            [{"channels": channels}], "game-id", "Game", max_total=1
        )
    )

    # Returned apart from the channels, so it takes none of their slots; the
    # caller appends it with the eligibility it already had.
    assert usernames == ["big"]
    assert eligibility == {"big": (1, 1)}
    assert unverified == ("pick", (1, 1))


def test_restricted_search_drops_an_unverified_pick_from_another_game(monkeypatch):
    # The pick is global: on this game's allow-list, but never eligible here
    # (it is being watched for another game). A failed live check must not
    # pull it into this game.
    twitch = _restricted_pick_twitch(monkeypatch, pick_lookup_fails=True)
    channels = ["big"] + [f"filler_{index}" for index in range(99)] + ["pick"]

    usernames, eligibility, unverified = (
        twitch._Twitch__get_live_restricted_campaign_streamers(
            [{"channels": channels}], "game-id", "Game", max_total=1
        )
    )

    assert usernames == ["big"]
    assert "pick" not in eligibility
    # Reported as unresolved, but not kept.
    assert unverified == ("pick", None)


def test_restricted_search_skips_malformed_logins_and_rereads_a_rejected_batch(
    monkeypatch,
):
    # A display name with a space, or a catalog slug with hyphens, is left
    # out of the batched lookup: neither can be a Twitch login. A batch
    # Helix still rejects is not counted as checked, so the pick in it gets
    # its own lookup instead of being taken for offline.
    twitch = twitch_with_gql(SimpleNamespace())
    twitch.category_campaign_eligibility = {}
    twitch.last_drop_pick_streamer = "pick"
    batches = []

    def helix_get(self, endpoint, params):
        logins = params["user_login"]
        if isinstance(logins, list):
            batches.append(list(logins))
            return {"data": [], "rejected_status": 400}
        return {
            "data": [{"user_login": logins, "game_id": "game-id", "viewer_count": 5}]
        }

    monkeypatch.setattr(Twitch, "_Twitch__helix_get", helix_get)
    monkeypatch.setattr(Twitch, "_Twitch__log_category", lambda *args, **kwargs: None)

    usernames, _, _unverified = twitch._Twitch__get_live_restricted_campaign_streamers(
        [{"channels": ["Gray Zone Warfare", "gray-zone-warfare", "pick", "other"]}],
        "game-id",
        "Game",
        max_total=1,
    )

    assert batches == [["pick", "other"]]
    assert usernames == ["pick"]


def test_restricted_search_verified_pick_still_takes_the_last_slot(monkeypatch):
    # Same layout with a working live check: the pick is confirmed live and
    # takes the last slot within max_total, as before.
    twitch = _restricted_pick_twitch(monkeypatch)
    channels = ["big"] + [f"filler_{index}" for index in range(99)] + ["pick"]

    usernames, _, _unverified = twitch._Twitch__get_live_restricted_campaign_streamers(
        [{"channels": channels}], "game-id", "Game", max_total=1
    )

    assert usernames == ["pick"]


def test_restricted_search_drops_pick_missing_from_allowlists(monkeypatch):
    # The pick's campaign ended; the remaining one is restricted to others.
    twitch = _restricted_pick_twitch(monkeypatch)

    usernames, eligibility, _unverified = (
        twitch._Twitch__get_live_restricted_campaign_streamers(
            [{"channels": ["big", "other"]}], "game-id", "Game", max_total=1
        )
    )

    assert usernames == ["big"]
    assert "pick" not in eligibility


def _category_search_twitch(monkeypatch, logins, eligibility, verdicts):
    gql = SimpleNamespace(
        post_gql_request_raw=lambda operation, request: {
            "data": {
                "game": {
                    "streams": {
                        "edges": [
                            {"node": {"broadcaster": {"login": login}}}
                            for login in logins
                        ]
                    }
                }
            }
        }
    )
    twitch = twitch_with_gql(gql)
    twitch.twitchdrops_app_campaigns = {}
    twitch.twitchdrops_app_game_names = {}
    twitch.category_campaign_eligibility = dict(eligibility)
    twitch.category_channel_verdicts = dict(verdicts)

    def helix_get(endpoint, params):
        if endpoint == "search/categories":
            return {"data": [{"id": "game-id", "name": "Game"}]}
        return {
            "data": [
                {"user_login": login, "game_id": "game-id", "viewer_count": 1}
                for login in logins
            ]
        }

    monkeypatch.setattr(
        Twitch, "_Twitch__helix_get", lambda self, *args: helix_get(*args)
    )
    monkeypatch.setattr(Twitch, "_Twitch__log_category", lambda *args, **kwargs: None)
    twitch_module = importlib.import_module("TwitchChannelPointsMiner.classes.Twitch")
    monkeypatch.setattr(twitch_module.time, "time", lambda: 10_000)
    return twitch


def test_category_search_keeps_fresh_channel_verdicts(monkeypatch, caplog):
    # Regression (#144): re-seeding every rediscovered channel as eligible
    # undid the per-channel check's "advertises no active campaign" verdict,
    # so after each category refresh those channels briefly took the Drops
    # slot until their next stream refresh ruled them out again.
    logins = ("verified-out", "verified-in", "stale", "new")
    twitch = _category_search_twitch(
        monkeypatch,
        logins,
        eligibility={
            ("game", "verified-out"): (0, 0),
            ("game", "verified-in"): (2, 3),
            ("game", "stale"): (0, 0),
            ("game", "retired"): (0, 0),
            ("other-game", "verified-out"): (1, 1),
        },
        verdicts={
            ("game", "verified-out"): ((0, 0), 9_900),
            # Older than the freshness window: discovery re-seeds it.
            ("game", "stale"): ((0, 0), 1_000),
            ("game", "retired"): ((0, 0), 9_900),
        },
    )

    twitch.log_drop_checks = True
    with caplog.at_level(logging.DEBUG):
        assert twitch.get_live_streamers_for_category("game") == list(logins)
    assert (
        "[drops-check] Category refresh kept channel check results for game: "
        "verified-out (0, 0) checked 100s ago"
    ) in caplog.messages
    # Only negative verdicts are stored, so a positive check result such as
    # verified-in's is re-seeded like any other discovered channel.
    assert twitch.category_campaign_eligibility == {
        ("game", "verified-out"): (0, 0),
        ("game", "verified-in"): (1, 1),
        ("game", "stale"): (1, 1),
        ("game", "new"): (1, 1),
        ("other-game", "verified-out"): (1, 1),
    }
    assert twitch.category_channel_verdicts == {
        ("game", "verified-out"): ((0, 0), 9_900),
    }


def test_restricted_category_search_keeps_fresh_channel_verdicts(monkeypatch):
    twitch = _category_search_twitch(
        monkeypatch,
        ("verified-out", "allowed"),
        eligibility={("game", "verified-out"): (0, 0)},
        verdicts={("game", "verified-out"): ((0, 0), 9_900)},
    )
    twitch.active_drop_campaigns = {
        "game": [
            {
                "id": "restricted",
                "name": "Restricted",
                "channels": ["verified-out", "allowed"],
            }
        ]
    }

    assert sorted(twitch.get_live_streamers_for_category("game")) == [
        "allowed",
        "verified-out",
    ]
    assert twitch.category_campaign_eligibility == {
        ("game", "verified-out"): (0, 0),
        ("game", "allowed"): (1, 1),
    }


def test_category_search_rejects_user_created_drops_lookalike(monkeypatch):
    gql = SimpleNamespace(
        post_gql_request_raw=lambda operation, request: {
            "data": {"game": {"streams": {"edges": []}}}
        }
    )
    twitch = twitch_with_gql(gql)
    twitch.twitchdrops_app_campaigns = {}
    twitch.twitchdrops_app_game_names = {}
    twitch.category_campaign_eligibility = {}

    def helix_get(endpoint, params):
        if endpoint == "search/categories":
            return {"data": [{"id": "game-id", "name": "Game"}]}
        return {
            "data": [
                {
                    "user_login": "lookalike",
                    "game_id": "game-id",
                    "viewer_count": 1,
                    "tags": ["DropsSoon"],
                }
            ]
        }

    monkeypatch.setattr(
        Twitch, "_Twitch__helix_get", lambda self, *args: helix_get(*args)
    )
    monkeypatch.setattr(Twitch, "_Twitch__log_category", lambda *args, **kwargs: None)

    assert twitch.get_live_streamers_for_category("game") == []


def test_campaign_inventory_merge_keeps_new_drop_and_existing_progress():
    twitch = twitch_with_gql(SimpleNamespace())
    fresh = {
        "id": "campaign-1",
        "timeBasedDrops": [
            {"id": "old-drop", "self": None},
            {"id": "new-drop", "self": None},
        ],
    }
    inventory = {
        "id": "campaign-1",
        "timeBasedDrops": [
            {
                "id": "old-drop",
                "self": {"currentMinutesWatched": 30, "isClaimed": True},
            }
        ],
    }

    merged = twitch._Twitch__merge_campaign_inventory_progress(fresh, inventory)

    assert [drop["id"] for drop in merged["timeBasedDrops"]] == [
        "old-drop",
        "new-drop",
    ]
    assert merged["timeBasedDrops"][0]["self"]["currentMinutesWatched"] == 30
    assert fresh["timeBasedDrops"][0]["self"] is None


def test_campaign_inventory_merge_keeps_inventory_channel_allowlist():
    twitch = twitch_with_gql(SimpleNamespace())
    fresh = {
        "id": "campaign-1",
        "allow": {"channels": None},
        "timeBasedDrops": [{"id": "drop-1", "self": None}],
    }
    inventory = {
        "id": "campaign-1",
        "allow": {
            "channels": [
                {"id": "100", "name": "AllowedOne"},
                {"id": "200", "name": "AllowedTwo"},
            ]
        },
        "timeBasedDrops": [],
    }

    merged = twitch._Twitch__merge_campaign_inventory_progress(fresh, inventory)

    assert merged["allow"] == inventory["allow"]
    assert fresh["allow"] == {"channels": None}


def test_inventory_progress_cache_tracks_only_incomplete_eligible_drops():
    twitch = twitch_with_gql(SimpleNamespace())
    inventory = {
        "dropCampaignsInProgress": [
            {
                "id": "campaign-1",
                "name": "Example campaign",
                "game": {"displayName": "Example Game"},
                "timeBasedDrops": [
                    {
                        "id": "active-drop",
                        "name": "Active reward",
                        "requiredMinutesWatched": 15,
                        "self": {
                            "currentMinutesWatched": 5,
                            "hasPreconditionsMet": True,
                            "isClaimed": False,
                        },
                    },
                    {
                        "id": "claimed-drop",
                        "name": "Claimed reward",
                        "requiredMinutesWatched": 10,
                        "self": {
                            "currentMinutesWatched": 10,
                            "hasPreconditionsMet": True,
                            "isClaimed": True,
                        },
                    },
                ],
            }
        ]
    }

    twitch._Twitch__cache_drop_inventory_progress(inventory)

    assert twitch.drop_inventory_progress == {
        "example-game": (
            (
                "campaign-1",
                "Example campaign",
                "active-drop",
                "Active reward",
                5,
                15,
                None,
            ),
        )
    }


def _restricted_game_inventory():
    return {
        "dropCampaignsInProgress": [
            {
                "id": "restricted-campaign",
                "name": "Restricted campaign",
                "game": {"displayName": "Example Game"},
                "allow": {"channels": [{"id": "999", "name": "otherstreamer"}]},
                "timeBasedDrops": [
                    {
                        "id": "restricted-drop",
                        "name": "Restricted reward",
                        "requiredMinutesWatched": 20,
                        "self": {
                            "currentMinutesWatched": 15,
                            "hasPreconditionsMet": True,
                            "isClaimed": False,
                        },
                    },
                ],
            },
            {
                "id": "open-campaign",
                "name": "Open campaign",
                "game": {"displayName": "Example Game"},
                "timeBasedDrops": [
                    {
                        "id": "open-drop",
                        "name": "Open reward",
                        "requiredMinutesWatched": 30,
                        "self": {
                            "currentMinutesWatched": 10,
                            "hasPreconditionsMet": True,
                            "isClaimed": False,
                        },
                    },
                ],
            },
        ]
    }


def test_inventory_progress_cache_captures_channel_allowlist():
    twitch = twitch_with_gql(SimpleNamespace())

    twitch._Twitch__cache_drop_inventory_progress(_restricted_game_inventory())

    progress = twitch.drop_inventory_progress["example-game"]
    by_campaign = {entry[0]: entry for entry in progress}
    assert by_campaign["restricted-campaign"][-1] == ("otherstreamer",)
    assert by_campaign["open-campaign"][-1] is None


def test_in_progress_drop_needs_excludes_channel_ineligible_campaign():
    # The restricted campaign needs fewer minutes (5m) than the open one
    # (20m), so an unfiltered lookup would prefer it. A channel that isn't on
    # its allowlist must not have its feasibility computed from those
    # numbers - it can only ever contribute to the open campaign.
    twitch = twitch_with_gql(SimpleNamespace())
    twitch._Twitch__cache_drop_inventory_progress(_restricted_game_inventory())
    twitch.drop_inventory_progress_updated_at = time.time()

    needs = twitch._Twitch__in_progress_drop_needs("example-game", "mystreamer")

    assert needs == (20, "Open reward")


def test_in_progress_drop_needs_without_username_is_unfiltered():
    # A caller that doesn't have a channel handy (no username argument) keeps
    # the previous behavior: the closest-to-completion drop across every
    # in-progress campaign for the game, restricted or not.
    twitch = twitch_with_gql(SimpleNamespace())
    twitch._Twitch__cache_drop_inventory_progress(_restricted_game_inventory())
    twitch.drop_inventory_progress_updated_at = time.time()

    needs = twitch._Twitch__in_progress_drop_needs("example-game")

    assert needs == (5, "Restricted reward")


def test_previous_pick_hold_applies_to_category_tier_not_badge_streamers():
    # Badge-campaign streamers carry from_category=True too, but their drops
    # are not the game's category campaigns: the transient-eligibility hold
    # keyed on the game's in-progress inventory drop must not keep them.
    twitch = twitch_with_gql(SimpleNamespace())
    twitch._Twitch__cache_drop_inventory_progress(_restricted_game_inventory())
    twitch.drop_inventory_progress_updated_at = time.time()
    twitch.last_drop_pick_streamer = "mystreamer"

    def streamer(**flags):
        return SimpleNamespace(
            username="mystreamer",
            is_online=True,
            settings=SimpleNamespace(claim_drops=True),
            stream=SimpleNamespace(game_name=lambda: "Example Game"),
            **flags,
        )

    assert (
        twitch._Twitch__previous_pick_still_farming(streamer(from_category=True))
        is True
    )
    assert (
        twitch._Twitch__previous_pick_still_farming(
            streamer(from_category=True, from_wildcard_category=True)
        )
        is True
    )
    assert (
        twitch._Twitch__previous_pick_still_farming(
            streamer(from_category=True, from_badge_campaign=True)
        )
        is False
    )


def test_category_search_uses_active_twitch_campaign_allowlist(monkeypatch):
    twitch = twitch_with_gql(SimpleNamespace())
    twitch.active_drop_campaigns = {
        "naraka-bladepoint": [
            {
                "id": "campaign-1",
                "channels": [
                    "narakabladepoint",
                    "naraka_asia",
                    "narakaesports",
                ],
            }
        ]
    }
    twitch.twitchdrops_app_campaigns = {}
    twitch.twitchdrops_app_game_names = {}
    twitch.category_campaign_eligibility = {}
    calls = []

    def helix_get(endpoint, params):
        calls.append((endpoint, params))
        if endpoint == "search/categories":
            return {"data": [{"id": "naraka-id", "name": "NARAKA: BLADEPOINT"}]}
        assert params["user_login"] == [
            "narakabladepoint",
            "naraka_asia",
            "narakaesports",
        ]
        return {
            "data": [
                {
                    "user_login": "narakabladepoint",
                    "game_id": "naraka-id",
                    "viewer_count": 100,
                }
            ]
        }

    monkeypatch.setattr(
        Twitch, "_Twitch__helix_get", lambda self, *args: helix_get(*args)
    )
    monkeypatch.setattr(Twitch, "_Twitch__log_category", lambda *args, **kwargs: None)

    assert twitch.get_live_streamers_for_category("naraka-bladepoint") == [
        "narakabladepoint"
    ]
    assert [endpoint for endpoint, _ in calls] == ["search/categories", "streams"]
    assert twitch.category_campaign_eligibility == {
        ("naraka-bladepoint", "narakabladepoint"): (1, 1)
    }


def test_category_search_uses_nested_campaign_allowlist(monkeypatch):
    twitch = twitch_with_gql(SimpleNamespace())
    twitch.active_drop_campaigns = {
        "naraka-bladepoint": [
            {
                "id": "campaign-1",
                "allow": {"channels": [{"name": " NARAKABladepoint "}]},
            }
        ]
    }
    twitch.twitchdrops_app_campaigns = {}
    twitch.twitchdrops_app_game_names = {}
    twitch.category_campaign_eligibility = {}
    calls = []

    def helix_get(endpoint, params):
        calls.append((endpoint, params))
        if endpoint == "search/categories":
            return {"data": [{"id": "naraka-id", "name": "NARAKA: BLADEPOINT"}]}
        assert params["user_login"] == ["narakabladepoint"]
        return {
            "data": [
                {
                    "user_login": "narakabladepoint",
                    "game_id": "naraka-id",
                    "viewer_count": 100,
                }
            ]
        }

    monkeypatch.setattr(
        Twitch, "_Twitch__helix_get", lambda self, *args: helix_get(*args)
    )
    monkeypatch.setattr(Twitch, "_Twitch__log_category", lambda *args, **kwargs: None)

    assert twitch.get_live_streamers_for_category("naraka-bladepoint") == [
        "narakabladepoint"
    ]
    assert [endpoint for endpoint, _ in calls] == ["search/categories", "streams"]
    assert twitch.category_campaign_eligibility == {
        ("naraka-bladepoint", "narakabladepoint"): (1, 1)
    }


def test_forced_category_streamer_must_match_active_campaign_allowlist(monkeypatch):
    twitch = twitch_with_gql(SimpleNamespace())
    twitch.active_drop_campaigns = {
        "naraka-bladepoint": [{"id": "campaign-1", "channels": ["narakabladepoint"]}]
    }
    twitch.twitchdrops_app_campaigns = {}
    twitch.twitchdrops_app_game_names = {}
    twitch.category_campaign_eligibility = {}
    calls = []

    def helix_get(endpoint, params):
        calls.append(endpoint)
        return {"data": [{"id": "naraka-id", "name": "NARAKA: BLADEPOINT"}]}

    monkeypatch.setattr(
        Twitch, "_Twitch__helix_get", lambda self, *args: helix_get(*args)
    )
    monkeypatch.setattr(Twitch, "_Twitch__log_category", lambda *args, **kwargs: None)

    assert (
        twitch.get_live_streamers_for_category("naraka-bladepoint|generic-streamer")
        == []
    )
    assert calls == ["search/categories"]


def test_points_only_forced_streamer_ignores_campaign_allowlist(monkeypatch):
    twitch = twitch_with_gql(SimpleNamespace())
    twitch.active_drop_campaigns = {
        "naraka-bladepoint": [{"id": "campaign-1", "channels": ["narakabladepoint"]}]
    }
    twitch.twitchdrops_app_campaigns = {}
    twitch.twitchdrops_app_game_names = {}
    twitch.category_campaign_eligibility = {}

    def helix_get(endpoint, params):
        if endpoint == "search/categories":
            return {"data": [{"id": "naraka-id", "name": "NARAKA: BLADEPOINT"}]}
        return {
            "data": [
                {
                    "user_login": "generic-streamer",
                    "game_id": "naraka-id",
                    "viewer_count": 100,
                }
            ]
        }

    monkeypatch.setattr(
        Twitch, "_Twitch__helix_get", lambda self, *args: helix_get(*args)
    )
    monkeypatch.setattr(Twitch, "_Twitch__log_category", lambda *args, **kwargs: None)

    assert twitch.get_live_streamers_for_category(
        "naraka-bladepoint|generic-streamer", drops_enabled=False
    ) == ["generic-streamer"]
    assert twitch.category_campaign_eligibility == {}


def test_forced_category_streamer_normalizes_campaign_allowlist(monkeypatch):
    twitch = twitch_with_gql(SimpleNamespace())
    twitch.active_drop_campaigns = {
        "naraka-bladepoint": [{"id": "campaign-1", "channels": [" NARAKABladepoint "]}]
    }
    twitch.twitchdrops_app_campaigns = {}
    twitch.twitchdrops_app_game_names = {}
    twitch.category_campaign_eligibility = {}

    def helix_get(endpoint, params):
        if endpoint == "search/categories":
            return {"data": [{"id": "naraka-id", "name": "NARAKA: BLADEPOINT"}]}
        return {
            "data": [
                {
                    "user_login": "narakabladepoint",
                    "game_id": "naraka-id",
                    "viewer_count": 100,
                }
            ]
        }

    monkeypatch.setattr(
        Twitch, "_Twitch__helix_get", lambda self, *args: helix_get(*args)
    )
    monkeypatch.setattr(Twitch, "_Twitch__log_category", lambda *args, **kwargs: None)

    assert twitch.get_live_streamers_for_category(
        "naraka-bladepoint|NARAKABladepoint", drops_enabled=False
    ) == ["narakabladepoint"]


def test_mod_view_channel_parses_moderator_status():
    payload = {
        "data": {"user": {"self": {"isModerator": True}}},
        "extensions": {"operationName": "ModViewChannelQuery"},
    }
    gql = GQL(
        client_session(), post_request=lambda *args, **kwargs: FakeResponse(payload)
    )

    assert gql.mod_view_channel("example").is_moderator is True


def _category_lookup_twitch(gql=None):
    twitch = twitch_with_gql(gql if gql is not None else SimpleNamespace())
    twitch.active_drop_campaigns = {}
    twitch.twitchdrops_app_campaigns = {}
    twitch.twitchdrops_app_game_names = {}
    twitch.category_campaign_eligibility = {}
    twitch.category_log_level = logging.INFO
    return twitch


def _helix_with_category(streams_response):
    def helix_get(endpoint, params):
        if endpoint == "search/categories":
            return {"data": [{"id": "ow-id", "name": "Overwatch 2"}]}
        return streams_response

    return helix_get


def test_category_search_request_failure_raises_instead_of_no_category(
    monkeypatch, caplog
):
    # Issue #175: __helix_get returns {} when the request fails, which used
    # to be reported as "No category found" plus an empty, stale-looking
    # result that retired the category's tracked streamers.
    twitch = _category_lookup_twitch()
    monkeypatch.setattr(Twitch, "_Twitch__helix_get", lambda self, *args: {})

    with caplog.at_level(logging.WARNING):
        with pytest.raises(CategoryLookupFailedException) as error:
            twitch.get_live_streamers_for_category("overwatch-2")

    # Unresolved category: the slug of the name it was about to be searched by.
    assert error.value.game_slug == "overwatch-2"
    assert error.value.usernames == []
    assert "No category found" not in caplog.text


def test_category_search_request_failure_carries_catalog_alias_slug(monkeypatch):
    # The tracked stream reports the Twitch game ('bitcraft-online'), not the
    # configured alias ('bitcraft'); the exception must cover the former.
    twitch = _category_lookup_twitch()
    twitch.twitchdrops_app_game_names = {"bitcraft": "BitCraft Online"}
    monkeypatch.setattr(Twitch, "_Twitch__helix_get", lambda self, *args: {})

    with pytest.raises(CategoryLookupFailedException) as error:
        twitch.get_live_streamers_for_category("bitcraft")

    assert error.value.game_slug == "bitcraft-online"


def test_category_search_genuinely_empty_still_reports_no_category(monkeypatch, caplog):
    twitch = _category_lookup_twitch()
    monkeypatch.setattr(Twitch, "_Twitch__helix_get", lambda self, *args: {"data": []})

    with caplog.at_level(logging.WARNING):
        assert twitch.get_live_streamers_for_category("overwatch-2") == []

    assert "No category found for 'overwatch-2'" in caplog.text


def test_live_streams_request_failure_raises_with_resolved_game_slug(monkeypatch):
    twitch = _category_lookup_twitch()
    helix_get = _helix_with_category({})
    monkeypatch.setattr(
        Twitch, "_Twitch__helix_get", lambda self, *args: helix_get(*args)
    )

    with pytest.raises(CategoryLookupFailedException) as error:
        twitch.get_live_streamers_for_category("overwatch-2", drops_enabled=False)

    assert error.value.game_slug == "overwatch-2"


def test_live_streams_genuinely_empty_page_returns_no_streamers(monkeypatch):
    twitch = _category_lookup_twitch()
    helix_get = _helix_with_category({"data": [], "pagination": {}})
    monkeypatch.setattr(
        Twitch, "_Twitch__helix_get", lambda self, *args: helix_get(*args)
    )

    assert (
        twitch.get_live_streamers_for_category("overwatch-2", drops_enabled=False) == []
    )


def test_drops_directory_request_failure_raises_instead_of_empty_result(
    monkeypatch,
):
    def post_gql_request_raw(operation, request):
        raise RetryError("DirectoryPage_Game", [])

    twitch = _category_lookup_twitch(
        SimpleNamespace(post_gql_request_raw=post_gql_request_raw)
    )
    helix_get = _helix_with_category(
        {"data": [{"user_login": "ow_esports", "game_id": "ow-id", "viewer_count": 5}]}
    )
    monkeypatch.setattr(
        Twitch, "_Twitch__helix_get", lambda self, *args: helix_get(*args)
    )

    with pytest.raises(CategoryLookupFailedException) as error:
        twitch.get_live_streamers_for_category("overwatch-2")

    assert error.value.game_slug == "overwatch-2"


@pytest.mark.parametrize("selector", ["overwatch-2", "overwatch-2|ow_esports"])
@pytest.mark.parametrize(
    "data",
    [
        None,
        {"game": None},
        {"game": {"streams": {"edges": None}}},
        # The error nulled one of the listed channels.
        {
            "game": {
                "streams": {
                    "edges": [
                        {"node": {"broadcaster": {"login": "ow_esports"}}},
                        {"node": None},
                    ]
                }
            }
        },
    ],
)
def test_drops_directory_graphql_errors_preserve_category_eligibility(
    monkeypatch, selector, data
):
    # Raw GQL requests return HTTP 200 error envelopes without raising RetryError.
    gql = GQL(
        client_session(),
        post_request=lambda *args, **kwargs: FakeResponse(
            {"data": data, "errors": [{"message": "service unavailable"}]}
        ),
    )
    twitch = _category_lookup_twitch(gql)
    eligibility = {("overwatch-2", "previous"): (1, 1)}
    twitch.category_campaign_eligibility = dict(eligibility)
    helix_get = _helix_with_category(
        {"data": [{"user_login": "ow_esports", "game_id": "ow-id"}]}
    )
    monkeypatch.setattr(
        Twitch, "_Twitch__helix_get", lambda self, *args: helix_get(*args)
    )

    with pytest.raises(CategoryLookupFailedException) as error:
        twitch.get_live_streamers_for_category(selector)

    assert error.value.game_slug == "overwatch-2"
    assert twitch.category_campaign_eligibility == eligibility


def test_drops_directory_non_fatal_graphql_error_beside_a_complete_list_is_used(
    monkeypatch,
):
    # Twitch often reports a non-fatal error next to usable data. When every
    # listed channel came back intact, the directory is still authoritative.
    gql = GQL(
        client_session(),
        post_request=lambda *args, **kwargs: FakeResponse(
            {
                "data": {
                    "game": {
                        "streams": {
                            "edges": [
                                {"node": {"broadcaster": {"login": "ow_esports"}}}
                            ]
                        }
                    }
                },
                "errors": [{"message": "timeout", "path": ["game", "tags"]}],
            }
        ),
    )
    twitch = _category_lookup_twitch(gql)
    helix_get = _helix_with_category(
        {"data": [{"user_login": "ow_esports", "game_id": "ow-id", "viewer_count": 5}]}
    )
    monkeypatch.setattr(
        Twitch, "_Twitch__helix_get", lambda self, *args: helix_get(*args)
    )

    assert twitch.get_live_streamers_for_category("overwatch-2") == ["ow_esports"]


def test_forced_category_streamer_lookup_failure_raises_instead_of_not_live(
    monkeypatch, caplog
):
    twitch = _category_lookup_twitch()
    helix_get = _helix_with_category({})
    monkeypatch.setattr(
        Twitch, "_Twitch__helix_get", lambda self, *args: helix_get(*args)
    )

    with caplog.at_level(logging.INFO):
        with pytest.raises(CategoryLookupFailedException) as error:
            twitch.get_live_streamers_for_category("overwatch-2|forced_streamer")

    assert error.value.game_slug == "overwatch-2"
    assert "is not live" not in caplog.text


def test_forced_category_streamer_genuinely_offline_logs_not_live(monkeypatch, caplog):
    twitch = _category_lookup_twitch()
    helix_get = _helix_with_category({"data": []})
    monkeypatch.setattr(
        Twitch, "_Twitch__helix_get", lambda self, *args: helix_get(*args)
    )

    with caplog.at_level(logging.INFO):
        assert (
            twitch.get_live_streamers_for_category("overwatch-2|forced_streamer") == []
        )

    assert "Forced category streamer 'forced_streamer' is not live" in caplog.text


HUNT_GAME_ID = "500188"


def _hunt_directory(logins, has_next_page=False):
    return {
        "data": {
            "game": {
                "id": HUNT_GAME_ID,
                "streams": {
                    "edges": [
                        {"node": {"broadcaster": {"login": login}}} for login in logins
                    ],
                    "pageInfo": {"hasNextPage": has_next_page},
                },
            }
        }
    }


def _hunt_twitch(
    monkeypatch, directories, slug_lookup=None, channel_campaigns=None, calls=None
):
    """A renamed game: Twitch lists 'Hunt: Showdown 1896' under the slug
    'hunt-showdown', not the 'hunt-showdown-1896' its name slugifies to (#210).
    directories maps a requested slug to its DirectoryPage_Game response."""
    calls = [] if calls is None else calls

    def post_gql_request_raw(operation, request):
        if operation == "GameSlug":
            calls.append((operation, request["variables"]["id"]))
            if isinstance(slug_lookup, Exception):
                raise slug_lookup
            return slug_lookup or {
                "data": {"game": {"id": HUNT_GAME_ID, "slug": "hunt-showdown"}}
            }
        slug = request["variables"]["slug"]
        calls.append((operation, slug))
        return directories.get(slug, {"data": {"game": None}})

    def get_available_drops(channel_id):
        calls.append(("DropsHighlightService_AvailableDrops", channel_id))
        if channel_campaigns is None:
            raise AssertionError("the channel's campaigns were not expected")
        if isinstance(channel_campaigns, Exception):
            raise channel_campaigns
        return SimpleNamespace(campaigns=channel_campaigns, campaigns_available=True)

    twitch = _category_lookup_twitch(
        SimpleNamespace(
            post_gql_request_raw=post_gql_request_raw,
            get_available_drops=get_available_drops,
        )
    )

    def helix_get(endpoint, params):
        if endpoint == "search/categories":
            return {"data": [{"id": HUNT_GAME_ID, "name": "Hunt: Showdown 1896"}]}
        return {
            "data": [
                {
                    "user_login": "psychoghost",
                    "user_id": "39067173",
                    "game_id": HUNT_GAME_ID,
                }
            ]
        }

    monkeypatch.setattr(
        Twitch, "_Twitch__helix_get", lambda self, *args: helix_get(*args)
    )
    return twitch, calls


def test_drops_directory_retries_under_the_slug_twitch_lists_a_renamed_game_by(
    monkeypatch,
):
    twitch, calls = _hunt_twitch(
        monkeypatch, {"hunt-showdown": _hunt_directory(["psychoghost"])}
    )

    assert twitch.get_live_streamers_for_category("hunt-showdown|psychoghost") == [
        "psychoghost"
    ]
    assert calls == [
        ("DirectoryPage_Game", "hunt-showdown-1896"),
        ("GameSlug", HUNT_GAME_ID),
        ("DirectoryPage_Game", "hunt-showdown"),
    ]
    # Each tracked category streamer keeps the game's slug-derived key.
    assert twitch.category_campaign_eligibility == {
        ("hunt-showdown-1896", "psychoghost"): (1, 1)
    }

    # The resolved slug is remembered, so later refreshes go straight to it.
    calls.clear()
    assert twitch.get_live_streamers_for_category("hunt-showdown|psychoghost") == [
        "psychoghost"
    ]
    assert calls == [("DirectoryPage_Game", "hunt-showdown")]


def test_drops_directory_slug_lookup_failure_is_not_cached(monkeypatch):
    twitch, calls = _hunt_twitch(
        monkeypatch,
        {"hunt-showdown": _hunt_directory(["psychoghost"])},
        slug_lookup=RetryError("GameSlug", []),
    )

    for _ in range(2):
        assert twitch._Twitch__get_drops_enabled_directory(
            "hunt-showdown-1896", game_id=HUNT_GAME_ID
        ) == (set(), False)

    assert calls.count(("GameSlug", HUNT_GAME_ID)) == 2
    assert twitch.game_directory_slugs == {}


def test_drops_directory_looks_up_a_remembered_slug_that_stopped_matching(
    monkeypatch,
):
    twitch, calls = _hunt_twitch(
        monkeypatch, {"hunt-showdown": _hunt_directory(["psychoghost"])}
    )
    twitch.game_directory_slugs = {HUNT_GAME_ID: "retired-slug"}

    assert twitch._Twitch__get_drops_enabled_directory(
        "hunt-showdown-1896", game_id=HUNT_GAME_ID
    ) == ({"psychoghost"}, True)
    assert calls == [
        ("DirectoryPage_Game", "retired-slug"),
        ("GameSlug", HUNT_GAME_ID),
        ("DirectoryPage_Game", "hunt-showdown"),
    ]
    assert twitch.game_directory_slugs == {HUNT_GAME_ID: "hunt-showdown"}


def test_drops_directory_does_not_look_up_a_slug_that_already_matches(monkeypatch):
    twitch, calls = _hunt_twitch(
        monkeypatch, {"hunt-showdown-1896": _hunt_directory(["psychoghost"])}
    )

    assert twitch._Twitch__get_drops_enabled_directory(
        "hunt-showdown-1896", game_id=HUNT_GAME_ID
    ) == ({"psychoghost"}, True)
    assert calls == [("DirectoryPage_Game", "hunt-showdown-1896")]


def test_drops_directory_ignores_a_slug_answer_for_another_game(monkeypatch):
    twitch, calls = _hunt_twitch(
        monkeypatch,
        {"hunt-showdown": _hunt_directory(["psychoghost"])},
        slug_lookup={"data": {"game": {"id": "other-id", "slug": "hunt-showdown"}}},
    )

    assert twitch._Twitch__get_drops_enabled_directory(
        "hunt-showdown-1896", game_id=HUNT_GAME_ID
    ) == (set(), False)
    assert ("DirectoryPage_Game", "hunt-showdown") not in calls


def test_forced_streamer_missing_from_partial_directory_uses_channel_campaigns(
    monkeypatch, caplog
):
    # The directory returns one page; in a busy category a Drops-enabled
    # channel can be missing from it (#210).
    twitch, calls = _hunt_twitch(
        monkeypatch,
        {"hunt-showdown": _hunt_directory(["someone_else"], has_next_page=True)},
        channel_campaigns=[
            {
                "id": "halloween",
                "game": {"id": HUNT_GAME_ID, "name": "Hunt: Showdown 1896"},
            }
        ],
    )

    with caplog.at_level(logging.INFO):
        assert twitch.get_live_streamers_for_category("hunt-showdown|psychoghost") == [
            "psychoghost"
        ]

    assert ("DropsHighlightService_AvailableDrops", "39067173") in calls
    assert "Using forced category streamer 'psychoghost'" in caplog.text


def test_forced_streamer_missing_from_partial_directory_needs_a_campaign_for_the_game(
    monkeypatch, caplog
):
    twitch, _ = _hunt_twitch(
        monkeypatch,
        {"hunt-showdown": _hunt_directory(["someone_else"], has_next_page=True)},
        channel_campaigns=[{"id": "other", "game": {"id": "other-game-id"}}],
    )

    with caplog.at_level(logging.INFO):
        assert twitch.get_live_streamers_for_category("hunt-showdown|psychoghost") == []

    assert (
        "Twitch lists no 'Hunt: Showdown 1896' Drops campaign on that channel"
        in caplog.text
    )


def test_forced_streamer_channel_campaign_lookup_failure_raises(monkeypatch):
    twitch, _ = _hunt_twitch(
        monkeypatch,
        {"hunt-showdown": _hunt_directory(["someone_else"], has_next_page=True)},
        channel_campaigns=RetryError("DropsHighlightService_AvailableDrops", []),
    )
    eligibility = {("hunt-showdown-1896", "previous"): (1, 1)}
    twitch.category_campaign_eligibility = dict(eligibility)

    with pytest.raises(CategoryLookupFailedException) as error:
        twitch.get_live_streamers_for_category("hunt-showdown|psychoghost")

    assert error.value.game_slug == "hunt-showdown-1896"
    assert twitch.category_campaign_eligibility == eligibility


def test_forced_streamer_missing_from_complete_directory_is_rejected(
    monkeypatch, caplog
):
    # channel_campaigns is None: asking the channel would fail the test.
    twitch, _ = _hunt_twitch(
        monkeypatch, {"hunt-showdown": _hunt_directory(["someone_else"])}
    )

    with caplog.at_level(logging.INFO):
        assert twitch.get_live_streamers_for_category("hunt-showdown|psychoghost") == []

    assert "not listed in Twitch's Drops-enabled directory" in caplog.text


def test_restricted_campaign_channel_lookup_failure_raises(monkeypatch):
    twitch = _category_lookup_twitch()
    twitch.active_drop_campaigns = {
        "overwatch-2": [{"id": "campaign-1", "channels": ["allowed_channel"]}]
    }
    helix_get = _helix_with_category({})
    monkeypatch.setattr(
        Twitch, "_Twitch__helix_get", lambda self, *args: helix_get(*args)
    )

    with pytest.raises(CategoryLookupFailedException) as error:
        twitch.get_live_streamers_for_category("overwatch-2", drops_enabled=False)

    assert error.value.game_slug == "overwatch-2"


def test_drops_dashboard_failure_is_recorded_for_category_discovery(monkeypatch):
    monkeypatch.setattr(_drops_dashboard_state, "unavailable", False, raising=False)

    def fail():
        raise RetryError("ViewerDropsDashboard", [])

    twitch = twitch_with_gql(SimpleNamespace(get_viewer_drops_dashboard=fail))

    assert twitch._Twitch__get_drops_dashboard(status="OPEN") == []
    assert _drops_dashboard_state.unavailable is True

    twitch.gql = SimpleNamespace(
        get_viewer_drops_dashboard=lambda: SimpleNamespace(
            raw_response={"data": {"currentUser": {"dropCampaigns": []}}}
        )
    )

    assert twitch._Twitch__get_drops_dashboard(status="OPEN") == []
    assert _drops_dashboard_state.unavailable is False


DASHBOARD_NULL_LIST_REPLY = {"data": {"currentUser": {"dropCampaigns": None}}}
DASHBOARD_LIST_REPLY = {"data": {"currentUser": {"dropCampaigns": []}}}
DASHBOARD_ERROR_REPLY = {
    "data": {"currentUser": {"dropCampaigns": None}},
    "errors": [{"message": "service error"}],
}


def android_dashboard_twitch(replies, client_id=ANDROID_CLIENT_ID):
    # An exception in replies is raised by that request instead.
    replies = iter(replies)

    def get_viewer_drops_dashboard():
        reply = next(replies)
        if isinstance(reply, BaseException):
            raise reply
        return SimpleNamespace(raw_response=reply)

    twitch = twitch_with_gql(
        SimpleNamespace(get_viewer_drops_dashboard=get_viewer_drops_dashboard)
    )
    twitch.twitch_login = SimpleNamespace(client_id=client_id)
    twitch.log_drop_checks = False
    return twitch


def test_drops_dashboard_android_withheld_list_logs_error_once_then_warns_once(
    monkeypatch, caplog
):
    monkeypatch.setattr(_drops_dashboard_state, "unavailable", False, raising=False)
    twitch = android_dashboard_twitch([DASHBOARD_NULL_LIST_REPLY] * 5)
    unavailable = []

    with caplog.at_level(logging.DEBUG):
        for _ in range(5):
            twitch._Twitch__get_drops_dashboard(status="OPEN")
            unavailable.append(_drops_dashboard_state.unavailable)

    errors = [
        r
        for r in caplog.records
        if r.levelno == logging.ERROR and "carried no campaign data" in r.getMessage()
    ]
    warnings = [
        r
        for r in caplog.records
        if r.levelno == logging.WARNING
        and "withheld the Drops campaign list" in r.getMessage()
    ]
    assert len(errors) == 1
    assert len(warnings) == 1
    assert "for 3 refreshes in a row" in warnings[0].getMessage()
    assert warnings[0].emoji == ":warning:"
    assert unavailable == [True, True, False, False, False]


def test_drops_dashboard_android_withheld_streak_resets_on_list_reply(
    monkeypatch, caplog
):
    monkeypatch.setattr(_drops_dashboard_state, "unavailable", False, raising=False)
    twitch = android_dashboard_twitch(
        [
            DASHBOARD_NULL_LIST_REPLY,
            DASHBOARD_NULL_LIST_REPLY,
            DASHBOARD_LIST_REPLY,
            DASHBOARD_NULL_LIST_REPLY,
        ]
    )
    unavailable = []

    with caplog.at_level(logging.DEBUG):
        for _ in range(4):
            twitch._Twitch__get_drops_dashboard(status="OPEN")
            unavailable.append(_drops_dashboard_state.unavailable)

    errors = [
        r
        for r in caplog.records
        if r.levelno == logging.ERROR and "carried no campaign data" in r.getMessage()
    ]
    warnings = [
        r
        for r in caplog.records
        if r.levelno == logging.WARNING
        and "withheld the Drops campaign list" in r.getMessage()
    ]
    assert len(errors) == 2
    assert warnings == []
    assert unavailable == [True, True, False, True]


def test_drops_dashboard_android_reply_with_errors_logs_error_every_time(
    monkeypatch, caplog
):
    monkeypatch.setattr(_drops_dashboard_state, "unavailable", False, raising=False)
    twitch = android_dashboard_twitch([DASHBOARD_ERROR_REPLY] * 4)
    unavailable = []

    with caplog.at_level(logging.DEBUG):
        for _ in range(4):
            twitch._Twitch__get_drops_dashboard(status="OPEN")
            unavailable.append(_drops_dashboard_state.unavailable)

    errors = [
        r
        for r in caplog.records
        if r.levelno == logging.ERROR and "carried no campaign data" in r.getMessage()
    ]
    warnings = [
        r
        for r in caplog.records
        if r.levelno == logging.WARNING
        and "withheld the Drops campaign list" in r.getMessage()
    ]
    assert len(errors) == 4
    assert warnings == []
    assert unavailable == [True, True, True, True]
    assert getattr(twitch, "drops_dashboard_withheld_streak", 0) == 0


def test_drops_dashboard_android_withheld_streak_is_updated_under_a_lock(
    monkeypatch,
):
    # The sync and discovery threads share the streak, so each update must
    # happen under the lock; otherwise two threads can both see the limit and
    # warn twice, or step past it and never warn.
    monkeypatch.setattr(_drops_dashboard_state, "unavailable", False, raising=False)
    twitch = android_dashboard_twitch([DASHBOARD_NULL_LIST_REPLY] * 3)
    seen = []

    class RecordingLock:
        def __enter__(self):
            seen.append(("enter", twitch.drops_dashboard_withheld_streak))

        def __exit__(self, *exc):
            seen.append(("exit", twitch.drops_dashboard_withheld_streak))

    twitch.drops_dashboard_withheld_streak = 0
    twitch.drops_dashboard_withheld_lock = RecordingLock()

    for _ in range(3):
        twitch._Twitch__get_drops_dashboard(status="OPEN")

    assert seen == [
        ("enter", 0),
        ("exit", 1),
        ("enter", 1),
        ("exit", 2),
        ("enter", 2),
        ("exit", 3),
    ]


def dashboard_null_list_errors(records):
    return [
        r
        for r in records
        if r.levelno == logging.ERROR and "carried no campaign data" in r.getMessage()
    ]


def dashboard_withheld_warnings(records):
    return [
        r
        for r in records
        if r.levelno == logging.WARNING
        and "withheld the Drops campaign list" in r.getMessage()
    ]


def test_drops_dashboard_android_streak_ignores_failures_and_malformed_viewers(
    monkeypatch, caplog
):
    # Request failures, replies with errors and replies without a usable
    # viewer neither extend nor reset the streak, and keep logging as before.
    monkeypatch.setattr(_drops_dashboard_state, "unavailable", False, raising=False)
    replies = [
        DASHBOARD_NULL_LIST_REPLY,
        RetryError("ViewerDropsDashboard", []),
        DASHBOARD_NULL_LIST_REPLY,
        DASHBOARD_ERROR_REPLY,
        {"data": {"currentUser": None}},
        {"data": {"currentUser": ["not", "a", "viewer"]}},
        DASHBOARD_NULL_LIST_REPLY,
        DASHBOARD_NULL_LIST_REPLY,
    ]
    twitch = android_dashboard_twitch(replies)
    calls = []

    with caplog.at_level(logging.DEBUG):
        for _ in replies:
            caplog.clear()
            twitch._Twitch__get_drops_dashboard(status="OPEN")
            calls.append(
                (
                    twitch.drops_dashboard_withheld_streak,
                    _drops_dashboard_state.unavailable,
                    len(dashboard_null_list_errors(caplog.records)),
                    len(dashboard_withheld_warnings(caplog.records)),
                )
            )
            if len(calls) == 2:
                # The request failure logs its own error instead.
                assert [r.levelno for r in caplog.records] == [logging.ERROR]
                assert "carried no campaign data" not in caplog.records[0].getMessage()

    # (streak, unavailable, null-list errors, withheld warnings) per call.
    assert calls == [
        (1, True, 1, 0),
        (1, True, 0, 0),
        (2, True, 0, 0),
        (2, True, 1, 0),
        (2, True, 1, 0),
        (2, True, 1, 0),
        (3, False, 0, 1),
        (4, False, 0, 0),
    ]


def test_drops_dashboard_android_warns_again_after_a_reset_streak_reaches_limit(
    monkeypatch, caplog
):
    monkeypatch.setattr(_drops_dashboard_state, "unavailable", False, raising=False)
    replies = [DASHBOARD_NULL_LIST_REPLY] * 3
    replies += [DASHBOARD_LIST_REPLY]
    replies += [DASHBOARD_NULL_LIST_REPLY] * 3
    twitch = android_dashboard_twitch(replies)
    unavailable = []

    with caplog.at_level(logging.DEBUG):
        for _ in replies:
            twitch._Twitch__get_drops_dashboard(status="OPEN")
            unavailable.append(_drops_dashboard_state.unavailable)

    assert len(dashboard_null_list_errors(caplog.records)) == 2
    assert len(dashboard_withheld_warnings(caplog.records)) == 2
    assert unavailable == [True, True, False, False, True, True, False]


@pytest.mark.parametrize(
    "client_id",
    [CLIENT_ID, "kimne78kx3ncx6brgo4mv6wki5h1ko"],
    ids=["tv", "browser"],
)
def test_drops_dashboard_withheld_streak_is_android_only(
    monkeypatch, caplog, client_id
):
    # Other logins keep master's handling: a null list without errors is
    # loaded and silent, and a reply with errors is unavailable and an ERROR.
    monkeypatch.setattr(_drops_dashboard_state, "unavailable", True, raising=False)
    replies = [DASHBOARD_NULL_LIST_REPLY] * 3
    replies += [DASHBOARD_ERROR_REPLY, DASHBOARD_NULL_LIST_REPLY]
    twitch = android_dashboard_twitch(replies, client_id=client_id)
    unavailable = []

    with caplog.at_level(logging.DEBUG):
        for _ in replies:
            twitch._Twitch__get_drops_dashboard(status="OPEN")
            unavailable.append(_drops_dashboard_state.unavailable)

    assert len(dashboard_null_list_errors(caplog.records)) == 1
    assert dashboard_withheld_warnings(caplog.records) == []
    assert unavailable == [False, False, False, True, False]
    assert getattr(twitch, "drops_dashboard_withheld_streak", 0) == 0


def test_drops_dashboard_android_concurrent_calls_warn_once_without_losing_counts(
    monkeypatch, caplog
):
    # Two threads reach the limit together. The first read of the streak
    # holds its thread until the other thread either reads the streak too
    # (no lock: both read 2, both write 3 and both warn) or reaches the lock
    # (it then reads only after the first thread is done: 3, then 4). Not
    # seeing either within the timeout fails the test.
    monkeypatch.setattr(_drops_dashboard_state, "unavailable", False, raising=False)
    arrivals = Condition()
    seen = {"reads": 0, "lock_entries": 0}

    def arrive(kind):
        with arrivals:
            seen[kind] += 1
            arrivals.notify_all()
            return seen[kind]

    class SignallingLock:
        def __init__(self):
            self.lock = Lock()

        def __enter__(self):
            arrive("lock_entries")
            self.lock.acquire()

        def __exit__(self, *exc):
            self.lock.release()

    class SignallingTwitch(Twitch):
        @property
        def drops_dashboard_withheld_streak(self):
            value = self._streak
            if arrive("reads") == 1:
                with arrivals:
                    if not arrivals.wait_for(
                        lambda: seen["reads"] > 1 or seen["lock_entries"] > 1,
                        timeout=5,
                    ):
                        raise AssertionError("the second call never arrived")
            return value

        @drops_dashboard_withheld_streak.setter
        def drops_dashboard_withheld_streak(self, value):
            self._streak = value

    twitch = SignallingTwitch.__new__(SignallingTwitch)
    twitch.campaign_lookup_unavailable = False
    twitch.unevaluated_category_slugs = set()
    twitch.gql = SimpleNamespace(
        get_viewer_drops_dashboard=lambda: SimpleNamespace(
            raw_response=DASHBOARD_NULL_LIST_REPLY
        )
    )
    twitch.twitch_login = SimpleNamespace(client_id=ANDROID_CLIENT_ID)
    twitch.log_drop_checks = False
    twitch.drops_dashboard_withheld_lock = SignallingLock()
    twitch._streak = 2
    failures = []

    def call():
        try:
            twitch._Twitch__get_drops_dashboard(status="OPEN")
        except BaseException as error:  # surfaced by the assert below
            failures.append(error)

    with caplog.at_level(logging.DEBUG):
        # Daemon threads, so a deadlock can't keep the test run alive.
        threads = [Thread(target=call, daemon=True) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

    assert not any(thread.is_alive() for thread in threads)
    assert failures == []
    assert twitch._streak == 4
    assert len(dashboard_withheld_warnings(caplog.records)) == 1


def test_live_streams_failure_after_first_page_carries_found_channels(monkeypatch):
    # The category stays unevaluated, but page one's channels are reported on
    # the exception so the caller can still add them this cycle.
    # Three Drops-enabled channels keep the search window above page one's
    # two results, so the second page is actually requested.
    gql = SimpleNamespace(
        post_gql_request_raw=lambda operation, request: {
            "data": {
                "game": {
                    "streams": {
                        "edges": [
                            {"node": {"broadcaster": {"login": login}}}
                            for login in ("one", "two", "three")
                        ]
                    }
                }
            }
        }
    )
    twitch = _category_lookup_twitch(gql)
    pages = []

    def helix_get(endpoint, params):
        if endpoint == "search/categories":
            return {"data": [{"id": "ow-id", "name": "Overwatch 2"}]}
        pages.append(params.get("after"))
        if params.get("after") == "page-2":
            return {}
        return {
            "data": [
                {"user_login": "one", "game_id": "ow-id", "viewer_count": 2},
                {"user_login": "two", "game_id": "ow-id", "viewer_count": 1},
            ],
            "pagination": {"cursor": "page-2"},
        }

    monkeypatch.setattr(
        Twitch, "_Twitch__helix_get", lambda self, *args: helix_get(*args)
    )

    with pytest.raises(CategoryLookupFailedException) as error:
        twitch.get_live_streamers_for_category("overwatch-2", limit=5)

    assert pages == [None, "page-2"]
    assert error.value.game_slug == "overwatch-2"
    assert error.value.usernames == ["one", "two"]
    assert "after 2 live channels were found" in str(error.value)
    # The partial channels get the discovery seed so they can be watched.
    assert twitch.category_campaign_eligibility == {
        ("overwatch-2", "one"): (1, 1),
        ("overwatch-2", "two"): (1, 1),
    }


def _helix_twitch(monkeypatch, response_factory):
    twitch = twitch_with_gql(SimpleNamespace())
    twitch.twitch_login = SimpleNamespace(get_auth_token=lambda: "token")
    twitch.user_agent = "test-agent"
    monkeypatch.setattr(
        "TwitchChannelPointsMiner.classes.HttpSession.get",
        lambda url, **kwargs: response_factory(),
    )
    return twitch


@pytest.mark.parametrize("status_code", [400, 404, 410, 422])
def test_helix_get_reports_permanent_client_errors_as_empty_page(
    monkeypatch, status_code
):
    # A request-shape error: Twitch answered and will keep answering the same
    # way (e.g. a malformed login in a campaign allow-list), so it is an
    # evaluated empty page, not a failure, or the category would stay
    # unevaluated forever.
    twitch = _helix_twitch(monkeypatch, lambda: FakeResponse({}, status_code))

    response = twitch._Twitch__helix_get("streams", {"user_login": ["bad login"]})

    # The status rides along so a batched lookup knows its logins went unread.
    assert response == {"data": [], "rejected_status": status_code}
    assert twitch._Twitch__helix_request_failed(response) is False


@pytest.mark.parametrize("status_code", [401, 403, 408, 425, 429, 500, 502, 503])
def test_helix_get_reports_transient_http_errors_as_failed(monkeypatch, status_code):
    # 401/403 included: an expired token or a Cloudflare streak must not read
    # as "No category found" and retire every category streamer.
    twitch = _helix_twitch(monkeypatch, lambda: FakeResponse({}, status_code))

    response = twitch._Twitch__helix_get("streams", {"game_id": "1"})

    assert response == {}
    assert twitch._Twitch__helix_request_failed(response) is True


@pytest.mark.parametrize(
    "error", [requests.ConnectionError("down"), requests.Timeout("slow")]
)
def test_helix_get_reports_network_errors_as_failed(monkeypatch, error):
    def fail():
        raise error

    twitch = _helix_twitch(monkeypatch, fail)

    response = twitch._Twitch__helix_get("streams", {"game_id": "1"})

    assert response == {}
    assert twitch._Twitch__helix_request_failed(response) is True


def test_permanent_streams_error_is_an_evaluated_empty_category(monkeypatch):
    # End to end: a 400 from `streams` yields a normal empty result, so the
    # category's stale streamers are still retired by the caller.
    twitch = _category_lookup_twitch()
    twitch.twitch_login = SimpleNamespace(get_auth_token=lambda: "token")
    twitch.user_agent = "test-agent"

    def get(url, **kwargs):
        if url.endswith("search/categories"):
            return FakeResponse({"data": [{"id": "ow-id", "name": "Overwatch 2"}]})
        return FakeResponse({"error": "Bad Request"}, 400)

    monkeypatch.setattr("TwitchChannelPointsMiner.classes.HttpSession.get", get)
    monkeypatch.setattr(Twitch, "_Twitch__log_category", lambda *args, **kwargs: None)

    assert (
        twitch.get_live_streamers_for_category("overwatch-2", drops_enabled=False) == []
    )


def test_restricted_lookup_failure_after_first_chunk_seeds_found_channels(
    monkeypatch,
):
    # The second allow-list chunk fails: the channels the first chunk found
    # are reported on the exception with their real per-campaign eligibility
    # already seeded, like the paginated path does.
    twitch = twitch_with_gql(SimpleNamespace())
    twitch.category_campaign_eligibility = {}
    chunks = []

    def helix_get(endpoint, params):
        chunks.append(len(params["user_login"]))
        if "streamer_0" not in params["user_login"]:
            return {}
        return {
            "data": [
                {"user_login": "streamer_1", "game_id": "game-1", "viewer_count": 5},
                {"user_login": "streamer_0", "game_id": "game-1", "viewer_count": 9},
            ]
        }

    monkeypatch.setattr(
        Twitch, "_Twitch__helix_get", lambda self, *args: helix_get(*args)
    )
    monkeypatch.setattr(Twitch, "_Twitch__log_category", lambda *args, **kwargs: None)
    campaigns = [
        {"channels": [f"streamer_{index}" for index in range(150)]},
        {"channels": ["streamer_0"]},
    ]

    with pytest.raises(CategoryLookupFailedException) as error:
        twitch._Twitch__get_live_restricted_campaign_streamers(
            campaigns, "game-1", "Game", target_per_campaign=200
        )

    assert chunks == [100, 50]
    assert error.value.game_slug == "game"
    assert error.value.usernames == ["streamer_0", "streamer_1"]
    assert twitch.category_campaign_eligibility == {
        ("game", "streamer_0"): (2, 2),
        ("game", "streamer_1"): (1, 2),
    }


def _paginated_failure_twitch(monkeypatch, directory, page_one, sort_viewers=None):
    """Page one succeeds (and has a cursor because the Drops directory lists
    more channels than it returned), page two fails."""
    gql = SimpleNamespace(
        post_gql_request_raw=lambda operation, request: {
            "data": {
                "game": {
                    "streams": {
                        "edges": [
                            {"node": {"broadcaster": {"login": login}}}
                            for login in directory
                        ]
                    }
                }
            }
        }
    )
    twitch = _category_lookup_twitch(gql)

    def helix_get(endpoint, params):
        if endpoint == "search/categories":
            return {"data": [{"id": "ow-id", "name": "Overwatch 2"}]}
        if params.get("after") == "page-2":
            return {}
        return {"data": page_one, "pagination": {"cursor": "page-2"}}

    monkeypatch.setattr(
        Twitch, "_Twitch__helix_get", lambda self, *args: helix_get(*args)
    )
    return twitch


def test_partial_page_failure_applies_configured_sort_before_the_limit(monkeypatch):
    twitch = _paginated_failure_twitch(
        monkeypatch,
        ["one", "two", "three", "four", "five"],
        [
            {"user_login": "three", "game_id": "ow-id", "viewer_count": 3},
            {"user_login": "one", "game_id": "ow-id", "viewer_count": 1},
            {"user_login": "two", "game_id": "ow-id", "viewer_count": 2},
        ],
    )

    with pytest.raises(CategoryLookupFailedException) as error:
        twitch.get_live_streamers_for_category(
            "overwatch-2", limit=2, sort_by="VIEWERS_ASC"
        )

    assert error.value.usernames == ["one", "two"]


def test_partial_page_failure_keeps_drop_pick_found_on_first_page(monkeypatch):
    twitch = _paginated_failure_twitch(
        monkeypatch,
        ["one", "two", "three", "four", "five"],
        [
            {"user_login": "three", "game_id": "ow-id", "viewer_count": 3},
            {"user_login": "one", "game_id": "ow-id", "viewer_count": 1},
            {"user_login": "two", "game_id": "ow-id", "viewer_count": 2},
        ],
    )
    twitch.last_drop_pick_streamer = "three"

    with pytest.raises(CategoryLookupFailedException) as error:
        twitch.get_live_streamers_for_category(
            "overwatch-2", limit=2, sort_by="VIEWERS_ASC"
        )

    assert error.value.usernames == ["one", "three"]


def test_partial_page_failure_reseeds_stale_negative_eligibility(monkeypatch):
    # Same per-entry rule as a complete lookup: a stale negative verdict is
    # superseded by the discovery seed, a fresh one is honoured, and entries
    # of channels the failed pages never reached are left alone.
    twitch = _paginated_failure_twitch(
        monkeypatch,
        ["one", "two", "three"],
        [
            {"user_login": "one", "game_id": "ow-id", "viewer_count": 2},
            {"user_login": "two", "game_id": "ow-id", "viewer_count": 1},
        ],
    )
    stale = time.time() - 15 * 60
    twitch.category_campaign_eligibility = {
        ("overwatch-2", "one"): (0, 1),
        ("overwatch-2", "two"): (0, 1),
        ("overwatch-2", "unreached"): (0, 1),
        ("other-game", "one"): (0, 1),
    }
    twitch.category_channel_verdicts = {
        ("overwatch-2", "one"): ((0, 1), stale),
        ("overwatch-2", "two"): ((0, 1), time.time()),
        ("overwatch-2", "unreached"): ((0, 1), stale),
    }

    with pytest.raises(CategoryLookupFailedException) as error:
        twitch.get_live_streamers_for_category("overwatch-2", limit=5)

    assert error.value.usernames == ["one", "two"]
    assert twitch.category_campaign_eligibility == {
        ("overwatch-2", "one"): (1, 1),
        ("overwatch-2", "two"): (0, 1),
        ("overwatch-2", "unreached"): (0, 1),
        ("other-game", "one"): (0, 1),
    }
    assert set(twitch.category_channel_verdicts) == {
        ("overwatch-2", "two"),
        ("overwatch-2", "unreached"),
    }
    # A lookup that failed part-way did not evaluate the game.
    assert "overwatch-2" not in (
        getattr(twitch, "evaluated_category_campaigns", None) or set()
    )


def test_restricted_partial_failure_reseeds_stale_negative_eligibility(monkeypatch):
    twitch = twitch_with_gql(SimpleNamespace())
    stale = time.time() - 15 * 60
    twitch.category_campaign_eligibility = {
        ("game", "streamer_0"): (0, 1),
        ("game", "streamer_1"): (0, 1),
    }
    twitch.category_channel_verdicts = {
        ("game", "streamer_0"): ((0, 1), stale),
        ("game", "streamer_1"): ((0, 1), time.time()),
    }

    def helix_get(endpoint, params):
        if "streamer_0" not in params["user_login"]:
            return {}
        return {
            "data": [
                {"user_login": "streamer_0", "game_id": "game-1", "viewer_count": 9},
                {"user_login": "streamer_1", "game_id": "game-1", "viewer_count": 5},
            ]
        }

    monkeypatch.setattr(
        Twitch, "_Twitch__helix_get", lambda self, *args: helix_get(*args)
    )
    monkeypatch.setattr(Twitch, "_Twitch__log_category", lambda *args, **kwargs: None)
    campaigns = [{"channels": [f"streamer_{index}" for index in range(150)]}]

    with pytest.raises(CategoryLookupFailedException):
        twitch._Twitch__get_live_restricted_campaign_streamers(
            campaigns, "game-1", "Game", target_per_campaign=200
        )

    assert twitch.category_campaign_eligibility == {
        ("game", "streamer_0"): (1, 1),
        ("game", "streamer_1"): (0, 1),
    }


def test_unverified_pick_eligibility_reads_the_mapping_once():
    # The badge thread can replace category_campaign_eligibility between two
    # reads; a second read then raised KeyError, aborting the refresh.
    class ReplacedAfterOneRead(dict):
        reads = 0

        def _read(self):
            self.reads += 1
            return self.reads == 1

        def get(self, key, default=None):
            return super().get(key, default) if self._read() else default

        def __getitem__(self, key):
            if self._read():
                return super().__getitem__(key)
            raise KeyError(key)

        def __contains__(self, key):
            return super().__contains__(key) if self._read() else False

    twitch = twitch_with_gql(None)
    twitch.category_campaign_eligibility = ReplacedAfterOneRead(
        {("game", "pick"): (1, 2)}
    )

    eligibility = twitch._Twitch__unverified_pick_eligibility("game", "pick")

    assert eligibility == (1, 2)


def _checked_log(monkeypatch, twitch):
    messages = []
    monkeypatch.setattr(
        Twitch,
        "_Twitch__log_category",
        lambda self, message, **kwargs: messages.append(message),
    )
    twitch.get_live_streamers_for_category("Gray Zone Warfare")
    return [message for message in messages if message.startswith("Checked ")]


def test_restricted_lookup_log_counts_malformed_logins_as_checked(monkeypatch):
    twitch = _mixed_campaign_twitch(
        monkeypatch,
        live={"a1": 40},
        campaigns=[{"id": "madfinger", "channels": ["a1", "Not A Login"]}],
        allow_listed=["a1", "not a login"],
    )

    checked = _checked_log(monkeypatch, twitch)

    assert len(checked) == 1
    assert checked[0].startswith("Checked 2/2 ")


def test_restricted_lookup_log_does_not_count_a_rejected_batch(monkeypatch):
    twitch = _mixed_campaign_twitch(
        monkeypatch,
        live={"a1": 40},
        campaigns=[{"id": "madfinger", "channels": PICK_IN_SECOND_BATCH}],
        allow_listed=PICK_IN_SECOND_BATCH,
    )
    fixture_helix_get = Twitch._Twitch__helix_get

    def helix_get(self, endpoint, params):
        logins = params.get("user_login")
        if isinstance(logins, list) and "pick" in logins:
            return {"data": [], "rejected_status": 400}
        return fixture_helix_get(self, endpoint, params)

    monkeypatch.setattr(Twitch, "_Twitch__helix_get", helix_get)

    checked = _checked_log(monkeypatch, twitch)

    assert len(checked) == 1
    assert checked[0].startswith(f"Checked 100/{len(PICK_IN_SECOND_BATCH)} ")


def test_unknown_channel_progress_hash_is_not_retried_and_is_detected():
    posts = []

    def post(*args, **kwargs):
        posts.append(kwargs["json"]["operationName"])
        return FakeResponse(
            {
                "errors": [{"message": "PersistedQueryNotFound"}],
                "extensions": {"operationName": "DropChannelCampaignsProgress"},
            }
        )

    gql = GQL(client_session(), post_request=post)

    with pytest.raises(RetryError) as raised:
        gql.get_channel_drop_campaigns_progress("1")

    assert posts == ["DropChannelCampaignsProgress"]
    assert is_persisted_query_not_found(raised.value)


def test_before_send_is_called_before_every_attempt_of_a_channel_listing():
    # A caller orders answers by the send that produced them (issue #362),
    # so a retry is noted as a send of its own.
    events = []

    def post(url, json, headers):
        events.append("post")
        if events.count("post") == 1:
            raise requests.ConnectionError("temporary")
        return FakeResponse(
            {
                "data": {"channelDropCampaignsProgress": []},
                "extensions": {"operationName": "DropChannelCampaignsProgress"},
            }
        )

    gql = GQL(
        client_session(),
        attempt_strategy=AttemptStrategy(attempts=2, attempt_interval_seconds=0),
        post_request=post,
    )

    response = gql.get_channel_drop_campaigns_progress(
        "1", before_send=lambda: events.append("before_send")
    )

    assert response.campaigns_available is True
    assert events == ["before_send", "post", "before_send", "post"]


def test_before_send_is_called_before_the_raw_query_resend():
    # The rejected hashed request never ran: the answer comes from the resend.
    events = []

    def post(url, json, headers):
        events.append("raw" if "query" in json else "hashed")
        if "query" not in json:
            return FakeResponse(
                {
                    "errors": [{"message": "PersistedQueryNotFound"}],
                    "extensions": {
                        "operationName": "DropsHighlightService_AvailableDrops"
                    },
                }
            )
        return FakeResponse(
            {
                "data": {"channel": {"viewerDropCampaigns": []}},
                "extensions": {"operationName": "DropsHighlightService_AvailableDrops"},
            }
        )

    gql = GQL(client_session(), post_request=post)
    json_data = copy.deepcopy(GQLOperations.DropsHighlightService_AvailableDrops)
    json_data["variables"] = {"channelID": "1"}

    response = gql.post_gql_request_single(
        "DropsHighlightService_AvailableDrops",
        json_data,
        gql.parser.parse_drops_highlight_service_available_drops,
        before_send=lambda: events.append("before_send"),
    )

    assert response.campaigns_available is True
    assert events == ["before_send", "hashed", "before_send", "raw"]


def test_a_failed_drop_claim_is_not_retried_once_claims_stop():
    # The miner stops while a claim request fails: no further POST.
    posts = []
    stopping = []

    def post(url, json, headers):
        posts.append(json["operationName"])
        stopping.append(True)
        raise requests.exceptions.ConnectionError("down")

    gql = GQL(
        client_session(),
        attempt_strategy=AttemptStrategy(attempts=3, attempt_interval_seconds=0),
        post_request=post,
    )
    gql.claims_cancelled = lambda: bool(stopping)
    with pytest.raises(RetryError):
        gql.claim_drop_rewards("instance-1")
    assert posts == ["DropsPage_ClaimDropRewards"]


def test_a_failed_drop_claim_is_retried_while_the_miner_runs():
    posts = []

    def post(url, json, headers):
        posts.append(json["operationName"])
        raise requests.exceptions.ConnectionError("down")

    gql = GQL(
        client_session(),
        attempt_strategy=AttemptStrategy(attempts=3, attempt_interval_seconds=0),
        post_request=post,
    )
    gql.claims_cancelled = lambda: False
    with pytest.raises(RetryError):
        gql.claim_drop_rewards("instance-1")
    assert len(posts) == 3


def test_twitch_stops_drop_claim_retries_when_it_stops():
    from unittest.mock import MagicMock

    twitch = Twitch("someone", "agent", gql_factory=MagicMock())
    stop = twitch.gql.claims_cancelled
    assert stop() is False
    twitch.running = False
    assert stop() is True


def test_a_stop_ends_the_wait_before_a_drop_claim_retry():
    # A claim waiting to retry ends as soon as the miner stops, without
    # waiting out the interval or sending the retry.
    import threading
    from unittest.mock import MagicMock

    twitch = Twitch("someone", "agent", gql_factory=MagicMock())
    posts = []
    waits = []
    waiting = threading.Event()

    def post(url, json, headers):
        posts.append(json["operationName"])
        raise requests.exceptions.ConnectionError("down")

    def claims_wait(seconds):
        # The wait Twitch installs, entered for the retry.
        waits.append(seconds)
        waiting.set()
        return twitch.gql.claims_wait(seconds)

    gql = GQL(
        client_session(),
        attempt_strategy=AttemptStrategy(attempts=3, attempt_interval_seconds=60),
        post_request=post,
    )
    gql.claims_cancelled = twitch.gql.claims_cancelled
    gql.claims_wait = claims_wait
    raised = []

    def claim():
        try:
            gql.claim_drop_rewards("instance-1")
        except RetryError as error:
            raised.append(error)

    thread = threading.Thread(target=claim, daemon=True)
    thread.start()
    assert waiting.wait(5)
    # Still waiting for the retry: the wait blocks until a stop.
    thread.join(0.2)
    assert thread.is_alive()
    twitch.stop_drop_claim_workers()
    thread.join(5)
    assert not thread.is_alive()
    assert waits == [60]
    assert len(raised) == 1
    assert posts == ["DropsPage_ClaimDropRewards"]
