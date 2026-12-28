import logging
import smtplib
import socket
import ssl
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from TwitchChannelPointsMiner.classes.Email import Email
from TwitchChannelPointsMiner.classes.Settings import Events
from TwitchChannelPointsMiner.logger import NotificationHandler


def test_email_sends_with_starttls_and_authentication():
    notifier = Email(
        host="smtp.example.com",
        port=587,
        username="user",
        password="secret",
        sender="miner@example.com",
        recipients=["one@example.com", "two@example.com"],
        events=[Events.DAILY_REPORT],
    )
    smtp = MagicMock()
    smtp.__enter__.return_value = smtp
    smtp.send_message.return_value = {}

    with patch(
        "TwitchChannelPointsMiner.classes.Email.smtplib.SMTP", return_value=smtp
    ):
        result = notifier.send("Today's activity", Events.DAILY_REPORT)

    assert result == (True, None)
    smtp.starttls.assert_called_once()
    smtp.login.assert_called_once_with("user", "secret")
    message = smtp.send_message.call_args.args[0]
    assert message["To"] == "one@example.com, two@example.com"
    assert message["Subject"] == "Twitch Channel Points Miner: Daily Report"


def test_email_reports_partial_refusal_without_exposing_addresses_or_retrying():
    notifier = Email(
        "mail.example.com",
        25,
        "miner@example.com",
        ["one@example.com", "two@example.com"],
        [Events.CONFIGURATION],
        starttls=False,
    )
    with patch("TwitchChannelPointsMiner.classes.Email.smtplib.SMTP") as client:
        smtp = client.return_value.__enter__.return_value
        smtp.send_message.return_value = {"two@example.com": (550, b"Unknown mailbox")}
        result = notifier.send("test", Events.CONFIGURATION)

    smtp.send_message.assert_called_once()
    assert result == (
        False,
        "The SMTP server accepted some recipient addresses but rejected others.",
    )


def test_email_ignores_events_not_selected():
    notifier = Email(
        "smtp.example.com",
        25,
        "miner@example.com",
        "you@example.com",
        [Events.DAILY_REPORT],
        starttls=False,
    )
    with patch("TwitchChannelPointsMiner.classes.Email.smtplib.SMTP") as smtp:
        notifier.send("online", Events.STREAMER_ONLINE)
    smtp.assert_not_called()


def test_email_reports_authentication_failure():
    notifier = Email(
        host="smtp.example.com",
        port=587,
        username="user",
        password="wrong-password",
        sender="miner@example.com",
        recipients=["you@example.com"],
        events=[Events.CONFIGURATION],
    )
    smtp = MagicMock()
    smtp.__enter__.return_value = smtp
    smtp.login.side_effect = smtplib.SMTPAuthenticationError(
        535, b"Authentication failed"
    )

    with patch(
        "TwitchChannelPointsMiner.classes.Email.smtplib.SMTP", return_value=smtp
    ):
        result = notifier.send("test", Events.CONFIGURATION)

    assert result == (
        False,
        "SMTP authentication failed. Check the username and password.",
    )


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (
            socket.gaierror(),
            "Could not resolve SMTP host 'mail.example.com'.",
        ),
        (
            TimeoutError(),
            "SMTP connection to mail.example.com:587 timed out.",
        ),
        (
            ConnectionRefusedError(),
            "SMTP server mail.example.com:587 refused the connection.",
        ),
    ],
)
def test_email_reports_specific_connection_failures(error, expected):
    notifier = Email(
        "mail.example.com",
        587,
        "miner@example.com",
        "you@example.com",
        [Events.CONFIGURATION],
    )

    with patch(
        "TwitchChannelPointsMiner.classes.Email.smtplib.SMTP", side_effect=error
    ):
        result = notifier.send("test", Events.CONFIGURATION)

    assert result == (False, expected)


def test_email_reports_tls_negotiation_failure():
    notifier = Email(
        "mail.example.com",
        587,
        "miner@example.com",
        "you@example.com",
        [Events.CONFIGURATION],
    )
    smtp = MagicMock()
    smtp.__enter__.return_value = smtp
    smtp.starttls.side_effect = ssl.SSLError("certificate verify failed")

    with patch(
        "TwitchChannelPointsMiner.classes.Email.smtplib.SMTP", return_value=smtp
    ):
        result = notifier.send("test", Events.CONFIGURATION)

    assert result == (
        False,
        "SMTP TLS negotiation failed. Check the SSL and STARTTLS settings.",
    )


def test_email_reports_sanitized_smtp_status_response():
    notifier = Email(
        "mail.example.com",
        587,
        "miner@example.com",
        "you@example.com",
        [Events.CONFIGURATION],
        starttls=False,
    )
    smtp = MagicMock()
    smtp.__enter__.return_value = smtp
    smtp.send_message.side_effect = smtplib.SMTPDataError(554, b"Transaction failed")

    with patch(
        "TwitchChannelPointsMiner.classes.Email.smtplib.SMTP", return_value=smtp
    ):
        result = notifier.send("test", Events.CONFIGURATION)

    assert result == (
        False,
        "SMTP message was rejected (SMTP 554): Transaction failed.",
    )


def test_email_rejects_two_tls_modes():
    with pytest.raises(ValueError, match="cannot both"):
        Email(
            "smtp.example.com",
            465,
            "miner@example.com",
            "you@example.com",
            [],
            use_ssl=True,
            starttls=True,
        )


def test_logger_skips_placeholder_email_host():
    notifier = Email(
        "smtp.example.com",
        587,
        "miner@example.com",
        "you@example.com",
        [Events.DAILY_REPORT],
    )
    handler = NotificationHandler.__new__(NotificationHandler)
    handler.settings = MagicMock(email=notifier)
    record = SimpleNamespace()

    with patch.object(handler, "_send") as send:
        handler._dispatch("email", record, "msg")

    send.assert_not_called()


def test_logger_email_skip_flag_must_be_truthy():
    notifier = MagicMock(host="smtp.valid.example")
    handler = NotificationHandler.__new__(NotificationHandler)
    handler.settings = MagicMock(email=notifier)
    included = SimpleNamespace(skip_email=False)
    skipped = SimpleNamespace(skip_email=True)

    with patch.object(handler, "_send") as send:
        handler._dispatch("email", included, "msg")
        handler._dispatch("email", skipped, "msg")

    send.assert_called_once_with(notifier, included, "msg")


def _smtp_with_real_teardown(
    base, quit_reply=(221, b"Bye"), close_error=None, send_error=None, refused=None
):
    """Build an SMTP class that keeps CPython's own ``__exit__``.

    No socket is opened: ``smtplib.SMTP`` only connects when a host is passed
    to ``__init__``, and ``docmd``/``close`` are replaced, so the QUIT reply
    and the close outcome are whatever the test asks for.
    """

    class _FakeSMTP(base):
        instances: list = []

        def __init__(self, host="", port=0, timeout=None, **kwargs):
            super().__init__(local_hostname="localhost")
            self.sent = []
            self.commands = []
            type(self).instances.append(self)

        def send_message(self, msg, *args, **kwargs):
            if send_error is not None:
                raise send_error
            self.sent.append(msg)
            return dict(refused or {})

        def docmd(self, cmd, args=""):
            self.commands.append(cmd)
            return quit_reply

        def close(self):
            if close_error is not None:
                raise close_error

    return _FakeSMTP


def _plain_email_notifier(use_ssl=False):
    return Email(
        "mail.example.com",
        465 if use_ssl else 25,
        "miner@example.com",
        ["one@example.com", "two@example.com"],
        [Events.CONFIGURATION],
        use_ssl=use_ssl,
        starttls=False,
    )


@pytest.mark.parametrize(
    ("base", "patched", "use_ssl"),
    [
        (smtplib.SMTP, "SMTP", False),
        (smtplib.SMTP_SSL, "SMTP_SSL", True),
    ],
)
def test_email_reports_delivered_when_quit_fails_after_send(
    base, patched, use_ssl, caplog
):
    fake = _smtp_with_real_teardown(base, quit_reply=(250, b"2.0.0 queued as AB12"))
    # Precondition: CPython's own __exit__ raises on a non-221 QUIT reply, so
    # the send below really goes through the teardown error the issue names.
    with pytest.raises(smtplib.SMTPResponseException):
        with fake():
            pass
    fake.instances.clear()

    with patch(f"TwitchChannelPointsMiner.classes.Email.smtplib.{patched}", fake):
        with caplog.at_level(
            logging.DEBUG, logger="TwitchChannelPointsMiner.classes.Email"
        ):
            result = _plain_email_notifier(use_ssl).send("test", Events.CONFIGURATION)

    assert result == (True, None)
    (smtp,) = fake.instances
    assert len(smtp.sent) == 1
    assert smtp.commands == ["QUIT"]
    assert "SMTPResponseException (SMTP 250)" in caplog.text
    assert "after the message was accepted" in caplog.text


def test_email_reports_delivered_when_close_fails_after_send():
    fake = _smtp_with_real_teardown(
        smtplib.SMTP, close_error=OSError("connection reset during close")
    )

    with patch("TwitchChannelPointsMiner.classes.Email.smtplib.SMTP", fake):
        result = _plain_email_notifier().send("test", Events.CONFIGURATION)

    assert result == (True, None)
    (smtp,) = fake.instances
    assert len(smtp.sent) == 1


def test_email_keeps_partial_refusal_when_quit_fails_after_send():
    fake = _smtp_with_real_teardown(
        smtplib.SMTP,
        quit_reply=(421, b"closing"),
        refused={"two@example.com": (550, b"Unknown mailbox")},
    )

    with patch("TwitchChannelPointsMiner.classes.Email.smtplib.SMTP", fake):
        result = _plain_email_notifier().send("test", Events.CONFIGURATION)

    assert result == (
        False,
        "The SMTP server accepted some recipient addresses but rejected others.",
    )


@pytest.mark.parametrize(
    ("send_error", "expected"),
    [
        (
            smtplib.SMTPServerDisconnected("Connection unexpectedly closed"),
            "The SMTP server disconnected before delivery completed.",
        ),
        (
            smtplib.SMTPDataError(554, b"Transaction failed"),
            "SMTP message was rejected (SMTP 554): Transaction failed.",
        ),
        (
            OSError("network is unreachable"),
            "Unable to reach SMTP server mail.example.com:25.",
        ),
    ],
)
def test_email_still_reports_errors_raised_before_send_returns(send_error, expected):
    fake = _smtp_with_real_teardown(smtplib.SMTP, send_error=send_error)

    with patch("TwitchChannelPointsMiner.classes.Email.smtplib.SMTP", fake):
        result = _plain_email_notifier().send("test", Events.CONFIGURATION)

    assert result == (False, expected)
    (smtp,) = fake.instances
    assert smtp.sent == []
    assert smtp.commands == ["QUIT"]


_SEND_FAILURES = [
    pytest.param(
        lambda: smtplib.SMTPDataError(554, b"Transaction failed"),
        "SMTP message was rejected (SMTP 554): Transaction failed.",
        id="data",
    ),
    pytest.param(
        lambda: smtplib.SMTPRecipientsRefused(
            {"one@example.com": (550, b"No such user")}
        ),
        "The SMTP server rejected every recipient address.",
        id="recipients",
    ),
    pytest.param(
        lambda: smtplib.SMTPSenderRefused(553, b"Sender refused", "miner@example.com"),
        "The SMTP server rejected the configured sender address.",
        id="sender",
    ),
    pytest.param(
        lambda: smtplib.SMTPServerDisconnected("Connection unexpectedly closed"),
        "The SMTP server disconnected before delivery completed.",
        id="disconnected",
    ),
]

_TEARDOWN_FAILURES = [
    pytest.param(
        lambda: {"quit_reply": (421, b"closing")}, "SMTPResponseException", id="quit"
    ),
    pytest.param(
        lambda: {"close_error": OSError("connection reset during close")},
        "OSError",
        id="close",
    ),
]


@pytest.mark.parametrize(("make_send_error", "expected"), _SEND_FAILURES)
@pytest.mark.parametrize(("make_teardown", "teardown_label"), _TEARDOWN_FAILURES)
def test_email_reports_send_error_when_teardown_also_fails(
    make_send_error, expected, make_teardown, teardown_label, caplog
):
    # Fresh exception objects per run: raising one sets its __context__.
    send_error = make_send_error()
    fake = _smtp_with_real_teardown(
        smtplib.SMTP, send_error=send_error, **make_teardown()
    )
    # Precondition: with these settings CPython's own __exit__ raises while
    # handling the send error, so the teardown error really replaces it.
    with pytest.raises((smtplib.SMTPException, OSError)) as replaced:
        with fake() as smtp:
            smtp.send_message(None)
    assert replaced.value is not send_error
    assert replaced.value.__context__ is send_error
    fake.instances.clear()

    send_error = make_send_error()
    fake = _smtp_with_real_teardown(
        smtplib.SMTP, send_error=send_error, **make_teardown()
    )
    with patch("TwitchChannelPointsMiner.classes.Email.smtplib.SMTP", fake):
        with caplog.at_level(
            logging.DEBUG, logger="TwitchChannelPointsMiner.classes.Email"
        ):
            result = _plain_email_notifier().send("test", Events.CONFIGURATION)

    assert result == (False, expected)
    (smtp,) = fake.instances
    assert smtp.sent == []
    assert smtp.commands == ["QUIT"]
    assert f"ended with {teardown_label}" in caplog.text
    assert "reporting the earlier error" in caplog.text


def test_email_lets_non_smtp_send_error_through_when_quit_fails():
    send_error = ValueError("message has more than one 'Resent-' header block")
    fake = _smtp_with_real_teardown(
        smtplib.SMTP, send_error=send_error, quit_reply=(421, b"closing")
    )

    with patch("TwitchChannelPointsMiner.classes.Email.smtplib.SMTP", fake):
        with pytest.raises(ValueError) as raised:
            _plain_email_notifier().send("test", Events.CONFIGURATION)

    assert raised.value is send_error
