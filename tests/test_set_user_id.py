import json
import logging
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import requests

from TwitchChannelPointsMiner.classes import TwitchLogin as twitch_login_module
from TwitchChannelPointsMiner.classes.Exceptions import WrongCookiesException
from TwitchChannelPointsMiner.classes.Twitch import Twitch
from TwitchChannelPointsMiner.classes.TwitchLogin import (
    ANDROID_LOGIN_ATTEMPTS,
    USER_LOOKUP_ATTEMPTS,
    TwitchLogin,
)
from TwitchChannelPointsMiner.constants import (
    ANDROID_CLIENT_ID,
    ANDROID_LOGIN_ENV_VAR,
    CLIENT_ID,
)

NO_ACCOUNT = "no account with the username 'miner'"
LOOKUP_FAILED = "Couldn't look up the Twitch account 'miner'"
ANDROID_TOKEN = "abcdefghijklmnopqrstuvwxyz0123"


class FakeResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self.payload = payload

    def json(self):
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload


def make_login(monkeypatch, response):
    login = TwitchLogin(CLIENT_ID, "device", "miner", "agent")
    login.set_token("t" * 30)
    login.stop_event = RecordingEvent()
    monkeypatch.setattr(login.session, "post", lambda *args, **kwargs: response)
    return login


def test_check_login_sets_the_user_id(monkeypatch):
    login = make_login(
        monkeypatch, FakeResponse(200, {"data": {"user": {"id": "12345"}}})
    )

    assert login.check_login() is True
    assert login.user_id == "12345"


def test_unknown_username_fails_the_login_instead_of_crashing(monkeypatch, caplog):
    # Issue #401: Twitch returns a null user for a login name it doesn't know.
    login = make_login(monkeypatch, FakeResponse(200, {"data": {"user": None}}))

    assert login.check_login() is False
    assert login.user_id is None
    assert NO_ACCOUNT in caplog.text


def test_a_failed_lookup_is_not_reported_as_a_missing_account(monkeypatch, caplog):
    payload = {
        "data": {"user": None},
        "errors": [{"message": "service unavailable", "path": ["user"]}],
    }
    login = make_login(monkeypatch, FakeResponse(200, payload))

    assert login.check_login() is False
    assert login.user_id is None
    assert NO_ACCOUNT not in caplog.text
    assert LOOKUP_FAILED in caplog.text


@pytest.mark.parametrize(
    "response",
    [
        FakeResponse(200, {"data": None}),
        FakeResponse(200, {}),
        FakeResponse(200, {"data": {}}),
        FakeResponse(200, {"data": {"user": {"id": None}}}),
        FakeResponse(200, {"data": {"user": "x"}}),
        FakeResponse(200, {"data": []}),
        FakeResponse(200, []),
        FakeResponse(200, None),
        FakeResponse(200, ValueError("not JSON")),
        FakeResponse(500, {"data": {"user": {"id": "12345"}}}),
        FakeResponse(401, {"error": "Unauthorized"}),
        FakeResponse(200, {"status": 401, "message": "Unauthorized"}),
    ],
)
def test_incomplete_responses_fail_the_login(monkeypatch, caplog, response):
    login = make_login(monkeypatch, response)

    assert login.check_login() is False
    assert login.user_id is None
    assert NO_ACCOUNT not in caplog.text
    assert LOOKUP_FAILED in caplog.text


def test_failed_tv_login_stops_instead_of_mining_without_an_account(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    twitch = Twitch("miner", "agent", gql_factory=MagicMock())
    monkeypatch.setattr(TwitchLogin, "login_flow", lambda self: False)
    update_client_version = MagicMock()
    monkeypatch.setattr(Twitch, "update_client_version", update_client_version)

    with pytest.raises(WrongCookiesException):
        twitch.login()

    update_client_version.assert_not_called()
    assert not (tmp_path / "cookies" / "miner.pkl").exists()


def saved_cookies(tmp_path):
    return {
        cookie["name"]: cookie["value"]
        for cookie in json.loads((tmp_path / "cookies" / "miner.pkl").read_text())
    }


def saved_login(tmp_path, monkeypatch, cookies, response):
    monkeypatch.chdir(tmp_path)
    twitch = Twitch("miner", "agent", gql_factory=MagicMock())
    (tmp_path / "cookies").mkdir(exist_ok=True)
    (tmp_path / "cookies" / "miner.pkl").write_text(json.dumps(cookies))
    posts = []

    def post(*args, **kwargs):
        posts.append(kwargs.get("json"))
        return response

    monkeypatch.setattr(twitch.twitch_login.session, "post", post)
    monkeypatch.setattr(Twitch, "update_client_version", MagicMock())
    return twitch, posts


@pytest.mark.parametrize("persistent", ["12345", "12345%3A%3Asaved"])
def test_saved_login_with_an_account_id_skips_the_lookup(
    tmp_path, monkeypatch, persistent
):
    twitch, posts = saved_login(
        tmp_path,
        monkeypatch,
        [
            {"name": "auth-token", "value": "t" * 30},
            {"name": "persistent", "value": persistent},
        ],
        FakeResponse(200, {"data": {"user": None}}),
    )

    twitch.login()

    assert posts == []
    assert twitch.twitch_login.get_user_id() == 12345
    assert saved_cookies(tmp_path)["persistent"] == persistent


def test_saved_login_without_an_account_id_looks_it_up(tmp_path, monkeypatch):
    twitch, posts = saved_login(
        tmp_path,
        monkeypatch,
        [{"name": "auth-token", "value": "t" * 30}],
        FakeResponse(200, {"data": {"user": {"id": "12345"}}}),
    )

    twitch.login()

    assert len(posts) == 1
    assert twitch.twitch_login.get_user_id() == 12345
    assert saved_cookies(tmp_path)["persistent"] == "12345"
    Twitch.update_client_version.assert_called_once()


def test_saved_login_for_an_unknown_username_stops(tmp_path, monkeypatch, caplog):
    twitch, _posts = saved_login(
        tmp_path,
        monkeypatch,
        [{"name": "auth-token", "value": "t" * 30}],
        FakeResponse(200, {"data": {"user": None}}),
    )

    with pytest.raises(WrongCookiesException):
        twitch.login()

    assert NO_ACCOUNT in caplog.text
    Twitch.update_client_version.assert_not_called()
    assert not twitch.restart_requested.is_set()
    assert (tmp_path / "cookies" / "miner.pkl").exists()


def test_saved_login_with_a_rejected_token_clears_it_and_restarts(
    tmp_path, monkeypatch
):
    twitch, _posts = saved_login(
        tmp_path,
        monkeypatch,
        [{"name": "auth-token", "value": "t" * 30}],
        FakeResponse(401, {"error": "Unauthorized", "status": 401}),
    )

    twitch.login()

    assert twitch.restart_requested.is_set()
    assert not (tmp_path / "cookies" / "miner.pkl").exists()
    Twitch.update_client_version.assert_not_called()


def test_saved_login_with_a_rejected_token_stops_when_it_cannot_be_cleared(
    tmp_path, monkeypatch
):
    twitch, _posts = saved_login(
        tmp_path,
        monkeypatch,
        [{"name": "auth-token", "value": "t" * 30}],
        FakeResponse(401, {"error": "Unauthorized", "status": 401}),
    )

    def refuse(self, missing_ok=False):
        raise PermissionError("read-only")

    monkeypatch.setattr(Path, "unlink", refuse)

    with pytest.raises(WrongCookiesException):
        twitch.login()

    assert not twitch.restart_requested.is_set()


def test_saved_login_with_a_token_rejected_in_the_body_clears_it_and_restarts(
    tmp_path, monkeypatch, caplog
):
    twitch, _posts = saved_login(
        tmp_path,
        monkeypatch,
        [{"name": "auth-token", "value": "t" * 30}],
        FakeResponse(200, {"status": 401, "message": "Unauthorized"}),
    )

    twitch.login()

    assert twitch.restart_requested.is_set()
    assert not (tmp_path / "cookies" / "miner.pkl").exists()
    assert "rejected the login token" in caplog.text


@pytest.mark.parametrize(
    "outcome",
    [FakeResponse(500, {}), FakeResponse(200, {"data": {"user": None}}), OSError],
)
def test_saved_login_lookup_failing_keeps_a_restart_requested_meanwhile(
    tmp_path, monkeypatch, outcome
):
    twitch, _posts = saved_login(
        tmp_path,
        monkeypatch,
        [{"name": "auth-token", "value": "t" * 30}],
        None,
    )

    def post(*args, **kwargs):
        # The dashboard asks for a restart while the lookup is in flight.
        twitch.restart_requested.set()
        if outcome is OSError:
            raise OSError("timed out")
        return outcome

    monkeypatch.setattr(twitch.twitch_login.session, "post", post)

    twitch.login()

    assert twitch.restart_requested.is_set()
    assert (tmp_path / "cookies" / "miner.pkl").exists()
    Twitch.update_client_version.assert_not_called()


def test_saved_login_lookup_error_without_a_restart_propagates(tmp_path, monkeypatch):
    twitch, _posts = saved_login(
        tmp_path,
        monkeypatch,
        [{"name": "auth-token", "value": "t" * 30}],
        None,
    )

    def post(*args, **kwargs):
        raise OSError("timed out")

    monkeypatch.setattr(twitch.twitch_login.session, "post", post)

    with pytest.raises(OSError):
        twitch.login()


NETWORK_ERRORS = [
    requests.ConnectionError("Connection refused"),
    requests.Timeout("Read timed out"),
]


class RecordingEvent:
    """Stands in for restart_requested; wait() returns at once and records
    the delay. With restart_on_wait set, the restart lands during that wait."""

    def __init__(self, restart_on_wait=None):
        self.restart_on_wait = restart_on_wait
        self.waits = []
        self.restarted = False

    def wait(self, timeout=None):
        if timeout:
            self.waits.append(timeout)
            if len(self.waits) == self.restart_on_wait:
                self.restarted = True
        return self.restarted

    def is_set(self):
        return self.restarted

    def set(self):
        self.restarted = True

    def clear(self):
        self.restarted = False


def failing_posts(outcomes):
    """A session.post that raises or returns each outcome in turn."""
    posts = []

    def post(*args, **kwargs):
        outcome = outcomes[min(len(posts), len(outcomes) - 1)]
        posts.append(kwargs.get("json"))
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    return post, posts


@pytest.mark.parametrize("error", NETWORK_ERRORS)
def test_lookup_retries_a_network_error(monkeypatch, caplog, error):
    login = make_login(monkeypatch, None)
    login.stop_event = RecordingEvent()
    post, posts = failing_posts(
        [error, FakeResponse(200, {"data": {"user": {"id": "12345"}}})]
    )
    monkeypatch.setattr(login.session, "post", post)

    assert login.check_login() is True
    assert login.user_id == "12345"
    assert len(posts) == 2
    assert login.stop_event.waits == [5]
    assert "Retrying in 5 seconds" in caplog.text


@pytest.mark.parametrize("error", NETWORK_ERRORS)
def test_lookup_fails_after_repeated_network_errors(monkeypatch, caplog, error):
    login = make_login(monkeypatch, None)
    login.stop_event = RecordingEvent()
    post, posts = failing_posts([error])
    monkeypatch.setattr(login.session, "post", post)

    assert login.check_login() is False
    assert login.user_id is None
    assert len(posts) == USER_LOOKUP_ATTEMPTS
    assert login.stop_event.waits == [5, 15]
    assert login.user_lookup_unauthorized is False
    assert LOOKUP_FAILED in caplog.text
    # The message never carries the request URL.
    assert "gql.twitch.tv" not in caplog.text


def test_a_network_error_clears_an_earlier_rejected_token(monkeypatch):
    login = make_login(monkeypatch, None)
    login.stop_event = RecordingEvent()
    post, _posts = failing_posts(
        [FakeResponse(401, {"error": "Unauthorized"}), requests.ConnectionError()]
    )
    monkeypatch.setattr(login.session, "post", post)

    assert login.check_login() is False
    assert login.user_lookup_unauthorized is True
    assert login.check_login() is False
    # No answer from Twitch says nothing about the token.
    assert login.user_lookup_unauthorized is False


@pytest.mark.parametrize("error", NETWORK_ERRORS + [FakeResponse(503, {})])
def test_saved_login_lookup_unavailable_stops_with_a_login_error(
    tmp_path, monkeypatch, caplog, error
):
    twitch, _posts = saved_login(
        tmp_path, monkeypatch, [{"name": "auth-token", "value": "t" * 30}], None
    )
    twitch.restart_requested = twitch.twitch_login.stop_event = RecordingEvent()
    post, posts = failing_posts([error])
    monkeypatch.setattr(twitch.twitch_login.session, "post", post)

    with pytest.raises(WrongCookiesException, match="looking it up failed"):
        twitch.login()

    assert len(posts) == USER_LOOKUP_ATTEMPTS
    assert LOOKUP_FAILED in caplog.text
    assert not twitch.restart_requested.is_set()
    # The saved login stays: a network error says nothing about the token.
    assert (tmp_path / "cookies" / "miner.pkl").exists()
    Twitch.update_client_version.assert_not_called()


@pytest.mark.parametrize("error", NETWORK_ERRORS)
def test_saved_login_lookup_retry_recovers(tmp_path, monkeypatch, error):
    twitch, _posts = saved_login(
        tmp_path, monkeypatch, [{"name": "auth-token", "value": "t" * 30}], None
    )
    twitch.restart_requested = twitch.twitch_login.stop_event = RecordingEvent()
    post, posts = failing_posts(
        [error, error, FakeResponse(200, {"data": {"user": {"id": "12345"}}})]
    )
    monkeypatch.setattr(twitch.twitch_login.session, "post", post)

    twitch.login()

    assert len(posts) == 3
    assert twitch.twitch_login.get_user_id() == 12345
    assert saved_cookies(tmp_path)["persistent"] == "12345"
    Twitch.update_client_version.assert_called_once()


@pytest.mark.parametrize("error", NETWORK_ERRORS)
def test_saved_login_lookup_retry_wait_ends_on_a_restart(tmp_path, monkeypatch, error):
    twitch, _posts = saved_login(
        tmp_path, monkeypatch, [{"name": "auth-token", "value": "t" * 30}], None
    )
    event = RecordingEvent(restart_on_wait=1)
    twitch.restart_requested = twitch.twitch_login.stop_event = event
    post, posts = failing_posts([error])
    monkeypatch.setattr(twitch.twitch_login.session, "post", post)

    twitch.login()

    assert len(posts) == 1
    assert event.waits == [5]
    assert twitch.restart_requested.is_set()
    assert (tmp_path / "cookies" / "miner.pkl").exists()
    Twitch.update_client_version.assert_not_called()


@pytest.mark.parametrize("error", NETWORK_ERRORS)
def test_saved_login_lookup_network_error_keeps_a_restart_requested_meanwhile(
    tmp_path, monkeypatch, error
):
    twitch, _posts = saved_login(
        tmp_path, monkeypatch, [{"name": "auth-token", "value": "t" * 30}], None
    )
    posts = []

    def post(*args, **kwargs):
        # The dashboard asks for a restart while the lookup is in flight.
        posts.append(kwargs.get("json"))
        twitch.restart_requested.set()
        raise error

    monkeypatch.setattr(twitch.twitch_login.session, "post", post)

    twitch.login()

    assert len(posts) == 1
    assert twitch.restart_requested.is_set()
    assert (tmp_path / "cookies" / "miner.pkl").exists()
    Twitch.update_client_version.assert_not_called()


def tv_twitch(tmp_path, monkeypatch, outcomes):
    """A Twitch whose TV login gets a token at once and whose account
    lookup gets each outcome in turn."""
    monkeypatch.chdir(tmp_path)
    twitch = Twitch("miner", "agent", gql_factory=MagicMock())
    twitch.restart_requested = twitch.twitch_login.stop_event = RecordingEvent()
    monkeypatch.setattr(Twitch, "update_client_version", MagicMock())

    def send_oauth_request(self, url, json_data):
        if url.endswith("/device"):
            return FakeResponse(
                200,
                {
                    "device_code": "d" * 40,
                    "expires_in": 1800,
                    "interval": 5,
                    "user_code": "ABCDEFGH",
                },
            )
        return FakeResponse(200, {"access_token": "a" * 30})

    monkeypatch.setattr(TwitchLogin, "send_oauth_request", send_oauth_request)
    post, posts = failing_posts(outcomes)
    monkeypatch.setattr(twitch.twitch_login.session, "post", post)
    return twitch, posts


GQL_ERROR = {
    "data": {"user": None},
    "errors": [{"message": "service unavailable", "path": ["user"]}],
}


@pytest.mark.parametrize(
    "error",
    NETWORK_ERRORS
    + [FakeResponse(500, {}), FakeResponse(503, {}), FakeResponse(200, GQL_ERROR)],
)
def test_tv_login_lookup_unavailable_saves_the_login(tmp_path, monkeypatch, error):
    twitch, posts = tv_twitch(tmp_path, monkeypatch, [error])

    with pytest.raises(WrongCookiesException, match="the login was saved"):
        twitch.login()

    assert len(posts) == USER_LOOKUP_ATTEMPTS
    Twitch.update_client_version.assert_not_called()
    saved = saved_cookies(tmp_path)
    assert saved["auth-token"] == "a" * 30
    # No account id yet, so the next start looks it up.
    assert saved["persistent"] is None

    # The next start uses the saved token and finds the account.
    restarted, lookups = saved_login(
        tmp_path,
        monkeypatch,
        json.loads((tmp_path / "cookies" / "miner.pkl").read_text()),
        FakeResponse(200, {"data": {"user": {"id": "12345"}}}),
    )
    restarted.login()

    assert len(lookups) == 1
    assert restarted.twitch_login.get_user_id() == 12345
    # The account id is saved, so later starts skip the lookup.
    assert saved_cookies(tmp_path) == {"auth-token": "a" * 30, "persistent": "12345"}


@pytest.mark.parametrize(
    "response",
    [
        FakeResponse(200, {"data": {"user": None}}),
        FakeResponse(401, {"error": "Unauthorized"}),
        FakeResponse(200, {"status": 401, "message": "Unauthorized"}),
        FakeResponse(404, {}),
    ],
)
def test_tv_login_lookup_refused_saves_nothing(tmp_path, monkeypatch, response):
    twitch, _posts = tv_twitch(tmp_path, monkeypatch, [response])

    with pytest.raises(WrongCookiesException, match="TV login failed"):
        twitch.login()

    assert not (tmp_path / "cookies" / "miner.pkl").exists()


def test_tv_login_lookup_network_error_then_refusal_saves_nothing(
    tmp_path, monkeypatch
):
    # Only the last attempt counts: Twitch answered, and said no.
    twitch, posts = tv_twitch(
        tmp_path,
        monkeypatch,
        [requests.ConnectionError(), FakeResponse(200, {"data": {"user": None}})],
    )

    with pytest.raises(WrongCookiesException, match="TV login failed"):
        twitch.login()

    assert len(posts) == 2
    assert not (tmp_path / "cookies" / "miner.pkl").exists()


def test_tv_login_that_cannot_be_saved_fails_as_before(tmp_path, monkeypatch, caplog):
    twitch, _posts = tv_twitch(tmp_path, monkeypatch, [requests.ConnectionError()])

    def refuse(self, cookies_file):
        raise PermissionError("read-only")

    monkeypatch.setattr(TwitchLogin, "save_cookies", refuse)

    with pytest.raises(WrongCookiesException, match="TV login failed"):
        twitch.login()

    assert "Could not save the TV login" in caplog.text


def test_tv_login_lookup_wait_ended_by_a_restart_saves_nothing(tmp_path, monkeypatch):
    twitch, posts = tv_twitch(tmp_path, monkeypatch, [requests.ConnectionError()])
    twitch.restart_requested = twitch.twitch_login.stop_event = RecordingEvent(
        restart_on_wait=2
    )

    twitch.login()

    # Wait 1 is the TV poll interval, wait 2 the first lookup retry.
    assert len(posts) == 1
    assert twitch.restart_requested.is_set()
    assert not (tmp_path / "cookies" / "miner.pkl").exists()


def android_lookup_login(monkeypatch, outcomes):
    """An Android login whose token Twitch validates without a user id, so
    the account is looked up and gets each outcome in turn."""
    validate = MagicMock()
    validate.status_code = 200
    validate.content = b"x"
    validate.json.return_value = {"client_id": ANDROID_CLIENT_ID, "login": "miner"}
    monkeypatch.setattr(
        twitch_login_module.requests, "get", lambda *args, **kwargs: validate
    )
    monkeypatch.delenv(ANDROID_LOGIN_ENV_VAR, raising=False)
    monkeypatch.setattr(twitch_login_module, "_running_in_container", lambda: False)
    monkeypatch.setattr(twitch_login_module, "_wait_for_queued_logs", lambda: None)
    login = TwitchLogin(ANDROID_CLIENT_ID, "device", "miner", "agent")
    login.stop_event = RecordingEvent()
    post, posts = failing_posts(outcomes)
    monkeypatch.setattr(login.session, "post", post)
    return login, posts


@pytest.mark.parametrize("error", NETWORK_ERRORS)
def test_android_login_lookup_retries_a_network_error(monkeypatch, error):
    login, posts = android_lookup_login(
        monkeypatch, [error, FakeResponse(200, {"data": {"user": {"id": "42"}}})]
    )
    read_input = MagicMock(return_value=ANDROID_TOKEN)

    assert login.android_login_flow(read_input=read_input) is True

    assert read_input.call_count == 1
    assert len(posts) == 2
    assert login.stop_event.waits == [5]
    assert login.user_id == "42"


@pytest.mark.parametrize("error", NETWORK_ERRORS)
def test_android_login_lookup_network_errors_use_up_a_paste_each(
    monkeypatch, caplog, error
):
    login, posts = android_lookup_login(monkeypatch, [error])
    read_input = MagicMock(return_value=ANDROID_TOKEN)

    assert login.android_login_flow(read_input=read_input) is False

    # Each pasted token gets the full lookup with its retries, then the
    # user is asked again.
    assert read_input.call_count == ANDROID_LOGIN_ATTEMPTS
    assert len(posts) == ANDROID_LOGIN_ATTEMPTS * USER_LOOKUP_ATTEMPTS
    assert login.stop_event.waits == [5, 15] * ANDROID_LOGIN_ATTEMPTS
    assert login.user_id is None
    assert LOOKUP_FAILED in caplog.text


@pytest.mark.parametrize("error", NETWORK_ERRORS)
def test_android_login_stops_prompting_after_a_restart_during_the_lookup(
    monkeypatch, caplog, error
):
    login, posts = android_lookup_login(monkeypatch, [error])
    login.stop_event = RecordingEvent(restart_on_wait=1)
    read_input = MagicMock(return_value=ANDROID_TOKEN)

    with caplog.at_level(logging.INFO):
        assert login.android_login_flow(read_input=read_input) is False

    assert read_input.call_count == 1
    assert len(posts) == 1
    assert "the miner is restarting" in caplog.text


@pytest.mark.parametrize("error", NETWORK_ERRORS)
def test_android_environment_login_stops_after_a_restart_during_the_lookup(
    monkeypatch, caplog, error
):
    login, posts = android_lookup_login(monkeypatch, [error])
    login.stop_event = RecordingEvent(restart_on_wait=1)
    monkeypatch.setenv(ANDROID_LOGIN_ENV_VAR, ANDROID_TOKEN)
    read_input = MagicMock(return_value=ANDROID_TOKEN)

    with caplog.at_level(logging.INFO):
        assert login.android_login_flow(read_input=read_input) is False

    read_input.assert_not_called()
    assert len(posts) == 1
    assert "does not hold a valid Android login" not in caplog.text
    assert "the miner is restarting" in caplog.text


@pytest.mark.parametrize("save_fails", [False, True], ids=["saved", "not-saved"])
def test_tv_login_restart_requested_while_saving_wins(
    tmp_path, monkeypatch, save_fails
):
    twitch, _posts = tv_twitch(tmp_path, monkeypatch, [requests.ConnectionError()])
    save_cookies = TwitchLogin.save_cookies

    def save_then_restart(self, cookies_file):
        # The dashboard asks for a restart while the login is being saved.
        twitch.restart_requested.set()
        if save_fails:
            raise PermissionError("read-only")
        save_cookies(self, cookies_file)

    monkeypatch.setattr(TwitchLogin, "save_cookies", save_then_restart)

    twitch.login()

    assert twitch.restart_requested.is_set()
    assert (tmp_path / "cookies" / "miner.pkl").exists() is not save_fails
    Twitch.update_client_version.assert_not_called()


@pytest.mark.parametrize("status", [500, 502, 503])
def test_lookup_retries_a_server_error(monkeypatch, caplog, status):
    login = make_login(monkeypatch, None)
    post, posts = failing_posts(
        [FakeResponse(status, {}), FakeResponse(200, {"data": {"user": {"id": "1"}}})]
    )
    monkeypatch.setattr(login.session, "post", post)

    assert login.check_login() is True
    assert len(posts) == 2
    assert login.stop_event.waits == [5]
    assert f"Twitch answered with HTTP {status}. Retrying" in caplog.text


def test_lookup_fails_after_repeated_server_errors(monkeypatch, caplog):
    login = make_login(monkeypatch, None)
    post, posts = failing_posts([FakeResponse(503, {})])
    monkeypatch.setattr(login.session, "post", post)

    assert login.check_login() is False
    assert len(posts) == USER_LOOKUP_ATTEMPTS
    assert login.user_lookup_unavailable is True
    assert login.user_lookup_unauthorized is False
    assert "Twitch answered with HTTP 503. Try again later." in caplog.text


@pytest.mark.parametrize("status", [400, 401, 403, 404, 429])
def test_lookup_does_not_retry_a_client_error(monkeypatch, status):
    login = make_login(monkeypatch, None)
    post, posts = failing_posts([FakeResponse(status, {})])
    monkeypatch.setattr(login.session, "post", post)

    assert login.check_login() is False
    assert len(posts) == 1
    assert login.stop_event.waits == []
    assert login.user_lookup_unavailable is False


@pytest.mark.parametrize(("known_id", "expected_posts"), [("12345", 0), (None, 1)])
def test_get_user_id_falls_back_on_an_empty_saved_id(
    monkeypatch, known_id, expected_posts
):
    # A direct call during the run can already have the id from login.
    login = TwitchLogin(CLIENT_ID, "device", "miner", "agent")
    login.set_token("t" * 30)
    login.user_id = known_id
    login.cookies = [{"name": "persistent", "value": ""}]
    post, posts = failing_posts(
        [FakeResponse(200, {"data": {"user": {"id": "12345"}}})]
    )
    monkeypatch.setattr(login.session, "post", post)

    assert login.get_user_id() == "12345"
    assert len(posts) == expected_posts


def test_lookup_during_the_run_does_not_retry_a_server_error(monkeypatch):
    # get_user_id() runs mid-run, where the lookup was never retried.
    login = make_login(monkeypatch, None)
    post, posts = failing_posts([FakeResponse(503, {})])
    monkeypatch.setattr(login.session, "post", post)

    assert login.get_user_id() is None
    assert len(posts) == 1
    assert login.stop_event.waits == []


@pytest.mark.parametrize("persistent", [None, "", "%3A%3Asaved", "unknown", "0", "-1"])
def test_saved_login_keeps_its_other_cookies_when_the_account_id_is_saved(
    tmp_path, monkeypatch, persistent
):
    twitch, posts = saved_login(
        tmp_path,
        monkeypatch,
        [
            {"name": "auth-token", "value": "t" * 30},
            {"name": "unique_id", "value": "abc"},
            {"name": "persistent", "value": persistent},
        ],
        FakeResponse(200, {"data": {"user": {"id": "12345"}}}),
    )

    twitch.login()

    assert len(posts) == 1
    assert twitch.twitch_login.get_user_id() == 12345
    assert saved_cookies(tmp_path) == {
        "auth-token": "t" * 30,
        "unique_id": "abc",
        "persistent": "12345",
    }


def test_saved_login_that_cannot_save_the_account_id_still_logs_in(
    tmp_path, monkeypatch, caplog
):
    twitch, _posts = saved_login(
        tmp_path,
        monkeypatch,
        [{"name": "auth-token", "value": "t" * 30}],
        FakeResponse(200, {"data": {"user": {"id": "12345"}}}),
    )

    def refuse(self, cookies_file):
        raise PermissionError("read-only")

    monkeypatch.setattr(TwitchLogin, "_write_cookies", refuse)

    twitch.login()

    assert twitch.twitch_login.user_id == "12345"
    assert "Could not save the account id" in caplog.text
    Twitch.update_client_version.assert_called_once()
    assert saved_cookies(tmp_path) == {"auth-token": "t" * 30}


@pytest.mark.parametrize("error", NETWORK_ERRORS + [FakeResponse(503, {})])
def test_android_environment_login_reports_an_unavailable_lookup(
    monkeypatch, caplog, error
):
    login, posts = android_lookup_login(monkeypatch, [error])
    monkeypatch.setenv(ANDROID_LOGIN_ENV_VAR, ANDROID_TOKEN)
    read_input = MagicMock(return_value=ANDROID_TOKEN)

    assert login.android_login_flow(read_input=read_input) is False

    # The token may be fine: no prompt, and no claim that it is invalid.
    read_input.assert_not_called()
    assert len(posts) == USER_LOOKUP_ATTEMPTS
    assert "does not hold a valid Android login" not in caplog.text
    assert "Twitch was unavailable to look up the account" in caplog.text


def test_android_environment_login_refused_by_the_lookup_asks_again(
    monkeypatch, caplog
):
    login, _posts = android_lookup_login(
        monkeypatch, [FakeResponse(200, {"data": {"user": None}})]
    )
    monkeypatch.setenv(ANDROID_LOGIN_ENV_VAR, ANDROID_TOKEN)
    read_input = MagicMock(side_effect=EOFError)

    assert login.android_login_flow(read_input=read_input) is False

    assert "does not hold a valid Android login" in caplog.text
    read_input.assert_called_once()


def test_android_environment_login_ignores_an_earlier_unavailable_lookup(
    monkeypatch, caplog
):
    # Twitch refuses the token before any lookup runs this time.
    login, posts = android_lookup_login(monkeypatch, [])
    login.user_lookup_unavailable = True
    monkeypatch.setattr(
        twitch_login_module.requests,
        "get",
        lambda *args, **kwargs: FakeResponse(401, {}),
    )
    monkeypatch.setenv(ANDROID_LOGIN_ENV_VAR, ANDROID_TOKEN)
    read_input = MagicMock(side_effect=EOFError)

    assert login.android_login_flow(read_input=read_input) is False

    assert posts == []
    assert "does not hold a valid Android login" in caplog.text


def test_lookup_retries_a_graphql_error(monkeypatch, caplog):
    login = make_login(monkeypatch, None)
    post, posts = failing_posts(
        [
            FakeResponse(200, GQL_ERROR),
            FakeResponse(200, {"data": {"user": {"id": "1"}}}),
        ]
    )
    monkeypatch.setattr(login.session, "post", post)

    assert login.check_login() is True
    assert len(posts) == 2
    assert login.stop_event.waits == [5]
    assert "Twitch returned an error. Retrying" in caplog.text


def test_lookup_fails_after_repeated_graphql_errors(monkeypatch, caplog):
    login = make_login(monkeypatch, None)
    post, posts = failing_posts([FakeResponse(200, GQL_ERROR)])
    monkeypatch.setattr(login.session, "post", post)

    assert login.check_login() is False
    assert len(posts) == USER_LOOKUP_ATTEMPTS
    assert login.user_lookup_unavailable is True
    assert NO_ACCOUNT not in caplog.text
    assert "Twitch returned an error. Try again later." in caplog.text


def test_lookup_with_graphql_errors_and_a_user_succeeds(monkeypatch):
    payload = {
        "data": {"user": {"id": "12345"}},
        "errors": [{"message": "partial", "path": ["user", "other"]}],
    }
    login = make_login(monkeypatch, FakeResponse(200, payload))

    assert login.check_login() is True
    assert login.user_id == "12345"


def test_lookup_during_the_run_does_not_retry_a_graphql_error(monkeypatch, caplog):
    login = make_login(monkeypatch, None)
    post, posts = failing_posts([FakeResponse(200, GQL_ERROR)])
    monkeypatch.setattr(login.session, "post", post)

    assert login.get_user_id() is None
    assert len(posts) == 1
    assert login.stop_event.waits == []
    assert "Twitch returned an error. Try again later." in caplog.text


def saved_cookie_list(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_save_cookies_writes_an_unset_token_and_user_id_as_null(tmp_path):
    login = TwitchLogin(CLIENT_ID, "device", "miner", "agent")
    login.session.cookies.set("unique_id", "device")
    path = tmp_path / "miner.pkl"

    login.save_cookies(str(path))

    assert saved_cookie_list(path) == [
        {"name": "unique_id", "value": "device"},
        {"name": "auth-token", "value": None},
        {"name": "persistent", "value": None},
    ]
    assert '"value": null' in path.read_text(encoding="utf-8")
    # The session's own cookies are left as they were.
    assert login.session.cookies.get_dict() == {"unique_id": "device"}


def test_save_cookies_writes_the_token_and_user_id_unchanged(tmp_path):
    login = TwitchLogin(CLIENT_ID, "device", "miner", "agent")
    login.set_token("t" * 30)
    login.user_id = "12345"
    path = tmp_path / "miner.pkl"

    login.save_cookies(str(path))

    assert saved_cookie_list(path) == [
        {"name": "auth-token", "value": "t" * 30},
        {"name": "persistent", "value": "12345"},
    ]


@pytest.mark.parametrize(
    ("persistent", "known_id", "expected"),
    [
        ("67890%3A%3Asaved", "12345", "67890%3A%3Asaved"),
        ("", "12345", "12345"),
        ("", None, None),
    ],
)
def test_save_cookies_keeps_a_session_cookie_only_with_a_usable_account_id(
    tmp_path, persistent, known_id, expected
):
    login = TwitchLogin(CLIENT_ID, "device", "miner", "agent")
    login.set_token("t" * 30)
    login.user_id = known_id
    login.session.cookies.set("persistent", persistent)
    path = tmp_path / "miner.pkl"

    login.save_cookies(str(path))

    assert login.session.cookies.get_dict()["persistent"] == persistent
    assert saved_cookie_list(path) == [
        {"name": "persistent", "value": expected},
        {"name": "auth-token", "value": "t" * 30},
    ]
