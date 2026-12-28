import logging
import smtplib
import socket
import ssl
from email.message import EmailMessage

from TwitchChannelPointsMiner.classes.NotificationError import SendResult
from TwitchChannelPointsMiner.classes.Settings import Events

logger = logging.getLogger(__name__)


class Email(object):
    __slots__ = [
        "host",
        "port",
        "username",
        "password",
        "sender",
        "recipients",
        "events",
        "use_ssl",
        "starttls",
        "timeout",
    ]

    def __init__(
        self,
        host: str,
        port: int,
        sender: str,
        recipients: list | tuple | str,
        events: list,
        username: str | None = None,
        password: str | None = None,
        use_ssl: bool = False,
        starttls: bool = True,
        timeout: float = 15,
    ):
        if use_ssl and starttls:
            raise ValueError("use_ssl and starttls cannot both be enabled")
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.sender = sender
        self.recipients = (
            [recipients] if isinstance(recipients, str) else list(recipients)
        )
        self.events = [str(event) for event in events]
        self.use_ssl = use_ssl
        self.starttls = starttls
        self.timeout = timeout

    def send(self, message: str, event: Events) -> SendResult:
        if str(event) not in self.events:
            return SendResult(False, "This event is not enabled for email.")

        email = EmailMessage()
        event_name = event.name.replace("_", " ").title()
        email["Subject"] = f"Twitch Channel Points Miner: {event_name}"
        email["From"] = self.sender
        email["To"] = ", ".join(self.recipients)
        email.set_content(message)

        try:
            smtp_class = smtplib.SMTP_SSL if self.use_ssl else smtplib.SMTP
            delivered = False
            refused: dict = {}
            # The error raised inside the session, if any. Leaving the with
            # block can raise a second error that replaces it (see below), so
            # it is kept here by identity rather than read back from the
            # teardown error's __context__, which smtplib also sets for its
            # own internal chaining.
            session_error: BaseException | None = None
            try:
                with smtp_class(self.host, self.port, timeout=self.timeout) as smtp:
                    try:
                        if self.starttls:
                            smtp.starttls(context=ssl.create_default_context())
                        if self.username:
                            smtp.login(self.username, self.password or "")
                        # send_message raises if all recipients are refused,
                        # but returns the refused addresses when at least one
                        # was accepted.
                        refused = smtp.send_message(email)
                    except BaseException as error:
                        session_error = error
                        raise
                    delivered = True
            except (smtplib.SMTPException, OSError) as error:
                # Leaving the with block sends QUIT and closes the socket.
                # smtplib raises SMTPResponseException when QUIT gets any
                # reply other than 221, and closing can raise OSError. Once
                # send_message has returned, the server has accepted the
                # message, so an error from that teardown doesn't make the
                # send a failure.
                if not delivered:
                    if session_error is None or error is session_error:
                        raise
                    # The session had already failed and the teardown error
                    # replaced that failure. Report the session's error: it is
                    # the reason the send failed.
                    logger.debug(
                        "SMTP session to %s:%s ended with %s after %s; "
                        "reporting the earlier error.",
                        self.host,
                        self.port,
                        _smtp_error_label(error),
                        _smtp_error_label(session_error),
                    )
                    raise session_error
                logger.debug(
                    "SMTP session to %s:%s ended with %s after the message was "
                    "accepted; reporting the send as delivered.",
                    self.host,
                    self.port,
                    _smtp_error_label(error),
                )
            if refused:
                return SendResult(
                    False,
                    "The SMTP server accepted some recipient addresses but rejected others.",
                )
            return SendResult(True, None)
        except smtplib.SMTPAuthenticationError:
            return SendResult(
                False, "SMTP authentication failed. Check the username and password."
            )
        except socket.gaierror:
            return SendResult(False, f"Could not resolve SMTP host '{self.host}'.")
        except (TimeoutError, socket.timeout):
            return SendResult(
                False, f"SMTP connection to {self.host}:{self.port} timed out."
            )
        except ConnectionRefusedError:
            return SendResult(
                False, f"SMTP server {self.host}:{self.port} refused the connection."
            )
        except ssl.SSLError:
            return SendResult(
                False,
                "SMTP TLS negotiation failed. Check the SSL and STARTTLS settings.",
            )
        except smtplib.SMTPRecipientsRefused:
            return SendResult(
                False, "The SMTP server rejected every recipient address."
            )
        except smtplib.SMTPSenderRefused:
            return SendResult(
                False, "The SMTP server rejected the configured sender address."
            )
        except smtplib.SMTPConnectError as error:
            return SendResult(
                False, _smtp_status_error("SMTP connection failed", error)
            )
        except smtplib.SMTPDataError as error:
            return SendResult(
                False, _smtp_status_error("SMTP message was rejected", error)
            )
        except smtplib.SMTPServerDisconnected:
            return SendResult(
                False, "The SMTP server disconnected before delivery completed."
            )
        except (ConnectionError, OSError):
            return SendResult(
                False, f"Unable to reach SMTP server {self.host}:{self.port}."
            )
        except smtplib.SMTPException:
            return SendResult(False, "The SMTP server rejected the message.")


def _smtp_error_label(error: BaseException) -> str:
    code = getattr(error, "smtp_code", None)
    name = type(error).__name__
    return f"{name} (SMTP {code})" if code is not None else name


def _smtp_status_error(prefix: str, error: smtplib.SMTPResponseException) -> str:
    code = getattr(error, "smtp_code", None)
    response = getattr(error, "smtp_error", b"")
    if isinstance(response, bytes):
        response = response.decode("utf-8", errors="replace")
    response = " ".join(str(response).split())[:200]
    status = f" (SMTP {code})" if code is not None else ""
    detail = f": {response}" if response else ""
    return f"{prefix}{status}{detail}."
