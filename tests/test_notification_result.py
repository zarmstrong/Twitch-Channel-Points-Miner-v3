"""Every notifier's send() returns a SendResult, on success and on failure."""

import typing
from unittest.mock import MagicMock, patch

import pytest
import requests

from TwitchChannelPointsMiner.classes.Apprise import Apprise
from TwitchChannelPointsMiner.classes.Discord import Discord
from TwitchChannelPointsMiner.classes.Email import Email
from TwitchChannelPointsMiner.classes.Gotify import Gotify
from TwitchChannelPointsMiner.classes.Matrix import Matrix
from TwitchChannelPointsMiner.classes.NotificationError import SendResult, send_parts
from TwitchChannelPointsMiner.classes.Ntfy import Ntfy
from TwitchChannelPointsMiner.classes.Pushover import Pushover
from TwitchChannelPointsMiner.classes.Settings import Events
from TwitchChannelPointsMiner.classes.Telegram import Telegram
from TwitchChannelPointsMiner.classes.Webhook import Webhook

EVENTS = [Events.DROP_CLAIM]
NOTIFIER_CLASSES = (
    Apprise,
    Discord,
    Email,
    Gotify,
    Matrix,
    Ntfy,
    Pushover,
    Telegram,
    Webhook,
)


def test_send_result_is_the_plain_success_reason_tuple():
    result = SendResult(False, "Rejected.")

    success, reason = result
    assert (success, reason) == (False, "Rejected.")
    assert result == (False, "Rejected.")
    assert isinstance(result, tuple) and result[0] is False and result[1] == "Rejected."
    assert SendResult(True, None) == (True, None)


@pytest.mark.parametrize("notifier_class", NOTIFIER_CLASSES)
def test_every_notifier_send_is_annotated_to_return_send_result(notifier_class):
    # Discord's send() returns None for a repeat it drops on purpose.
    expected = SendResult | None if notifier_class is Discord else SendResult
    assert typing.get_type_hints(notifier_class.send)["return"] == expected


def test_send_parts_returns_send_result():
    assert typing.get_type_hints(send_parts)["return"] is SendResult
    assert type(send_parts("Service", ["a"], lambda part: None)) is SendResult

    def fail(part):
        raise requests.ConnectionError()

    result = send_parts("Service", ["a"], fail)
    assert type(result) is SendResult and result.success is False


def _session_notifiers():
    return [
        Discord("https://discord.example/hook", EVENTS),
        Telegram(1, "token", EVENTS),
        Pushover("user", "token", 0, "pushover", EVENTS),
    ]


def _post_notifiers():
    matrix = Matrix("user", "password", "matrix.example", "!room:example", EVENTS)
    # Already logged in, so send() makes one request.
    matrix.access_token = "token"
    return [
        Gotify("https://gotify.example/message", 5, EVENTS),
        Ntfy("topic", EVENTS),
        Webhook("https://webhook.example", "POST", EVENTS),
        matrix,
    ]


def _check(notifier, succeeded):
    result = notifier.send("Drop claimed", Events.DROP_CLAIM)
    assert type(result) is SendResult
    assert result.success is succeeded
    assert (result.reason is None) is succeeded
    skipped = notifier.send("Bet won", Events.BET_WIN)
    assert type(skipped) is SendResult and skipped.success is False


@pytest.mark.parametrize("succeeded", [True, False])
def test_session_notifiers_return_send_result(succeeded):
    for notifier in _session_notifiers():
        session = MagicMock()
        session.post.return_value.status_code = 200
        if not succeeded:
            session.post.side_effect = requests.ConnectionError()
        with patch("requests.Session", return_value=session):
            _check(notifier, succeeded)


@pytest.mark.parametrize("succeeded", [True, False])
def test_request_notifiers_return_send_result(succeeded):
    for notifier in _post_notifiers():
        post = MagicMock()
        post.return_value.status_code = 200
        if not succeeded:
            post.side_effect = requests.ConnectionError()
        with patch("requests.post", post):
            _check(notifier, succeeded)


@pytest.mark.parametrize("succeeded", [True, False])
def test_email_returns_send_result(succeeded):
    notifier = Email(
        host="smtp.example.com",
        port=587,
        sender="miner@example.com",
        recipients=["one@example.com"],
        events=EVENTS,
    )
    smtp = MagicMock()
    smtp.__enter__.return_value = smtp
    smtp.send_message.return_value = {}
    options = {"return_value": smtp}
    if not succeeded:
        options = {"side_effect": ConnectionRefusedError()}
    with patch("TwitchChannelPointsMiner.classes.Email.smtplib.SMTP", **options):
        _check(notifier, succeeded)


@pytest.mark.parametrize("succeeded", [True, False])
def test_apprise_returns_send_result(succeeded):
    notifier = Apprise(urls=[], events=EVENTS)
    # No URL: the failure comes from the missing client.
    assert type(notifier.send("Drop claimed", Events.DROP_CLAIM)) is SendResult
    notifier._client = MagicMock()
    notifier._client.notify.return_value = succeeded
    _check(notifier, succeeded)
