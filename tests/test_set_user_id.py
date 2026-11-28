from unittest.mock import MagicMock

import pytest

from TwitchChannelPointsMiner.classes.Exceptions import WrongCookiesException
from TwitchChannelPointsMiner.classes.Twitch import Twitch
from TwitchChannelPointsMiner.classes.TwitchLogin import TwitchLogin
from TwitchChannelPointsMiner.constants import CLIENT_ID

NO_ACCOUNT = "no account with the username 'miner'"
LOOKUP_FAILED = "Couldn't look up the Twitch account 'miner'"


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
