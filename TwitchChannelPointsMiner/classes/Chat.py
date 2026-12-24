import logging
import os
import socket
import ssl
import time
from enum import Enum, auto
from functools import partial
from threading import Event, Lock, Thread

from irc.bot import ExponentialBackoff, SingleServerIRCBot

from TwitchChannelPointsMiner.classes.Settings import Events, Settings
from TwitchChannelPointsMiner.constants import IRC, IRC_PORT, IRC_TLS_PORT

logger = logging.getLogger(__name__)

_tls_probe_lock = Lock()
_tls_supported = None
# Set after a failed probe has been logged at WARNING, cleared on success, so
# chats retrying during one outage don't repeat the warning.
_tls_failure_warned = False
# When the last failed probe happened (time.monotonic()). Chats retrying
# within IRC_TLS_FAILURE_CACHE_SECONDS reuse that failure instead of each
# opening a connection; a success is cached for the process.
_tls_failed_at = None
IRC_TLS_FAILURE_CACHE_SECONDS = 25
# Set while a probe is running; callers wait on it instead of starting
# another probe.
_tls_probe_done = None
ALLOW_PLAINTEXT_IRC_ENV = "TCPM_ALLOW_PLAINTEXT_IRC"
# Without TLS, a chat waits and probes again: 30 s, doubling up to 15 min.
IRC_TLS_RETRY_INITIAL_SECONDS = 30
IRC_TLS_RETRY_MAX_SECONDS = 15 * 60

# Bounds the TCP connect and the TLS handshake of a chat's IRC connection,
# so a stalled path to Twitch IRC can't block the chat thread indefinitely.
IRC_CONNECT_TIMEOUT_SECONDS = 15
# Whether stopping a pending connect also needs its socket closed while the
# connecting thread waits on it. Only kept for Windows: elsewhere shutdown()
# ends the wait, and on macOS a close right after it can cancel that wake-up.
_CLOSE_TO_INTERRUPT_CONNECT = os.name == "nt"
# How long stopping a connect keeps trying to shut its socket down while the
# connecting thread hasn't got as far as connecting it.
_CANCEL_CONNECT_RETRY_SECONDS = 1

DEFAULT_GIFT_SUB_MESSAGE = "Thanks for the sub!"
# Twitch rejects chat messages longer than 500 characters.
MAX_CHAT_MESSAGE_LENGTH = 500
# The irc library rejects any line longer than this (RFC 2812).
IRC_MAX_LINE_BYTES = 512
ANONYMOUS_GIFTER_LOGIN = "ananonymousgifter"
SUB_PLAN_NAMES = {
    "1000": "Tier 1",
    "2000": "Tier 2",
    "3000": "Tier 3",
    "Prime": "Prime",
}
# The NOTICE texts Twitch sends before closing the connection when it refuses
# a chat login's token.
IRC_LOGIN_REFUSED_NOTICES = frozenset(
    {"Login authentication failed", "Improperly formatted auth"}
)


class _KeepUnknownPlaceholders(dict):
    def __missing__(self, key):
        return "{" + key + "}"


def format_gift_sub_message(template, gifter, channel, tier):
    """Fill a thank-you template, leaving unknown {placeholders} as typed and
    falling back to the default message if the template is malformed. Line
    breaks are removed so the message can't inject extra IRC commands."""
    values = _KeepUnknownPlaceholders(gifter=gifter, channel=channel, tier=tier)
    try:
        message = str(template).format_map(values)
    except Exception:
        # Any template str.format can't fill, e.g. "{gifter[name]}"
        # (TypeError) as well as "{" (ValueError) or "{0}" (IndexError).
        message = DEFAULT_GIFT_SUB_MESSAGE.format_map(values)
    message = " ".join(message.replace("\r", " ").replace("\n", " ").split())
    message = message[:MAX_CHAT_MESSAGE_LENGTH]
    # The irc library refuses a line over 512 bytes including the
    # "PRIVMSG #channel :" prefix and CRLF, so also fit the UTF-8 length.
    max_bytes = IRC_MAX_LINE_BYTES - len(f"PRIVMSG #{channel} :\r\n".encode("utf-8"))
    encoded = message.encode("utf-8")
    if len(encoded) > max_bytes:
        message = encoded[:max_bytes].decode("utf-8", errors="ignore").rstrip()
    return message


def _irc_tls_context():
    """TLS settings for Twitch IRC: certificate and hostname checks from the
    default context, and never anything older than TLS 1.2."""
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


class _StoppableConnectFactory:
    """An irc `connect_factory` whose pending connect can be interrupted.

    irc's own Factory connects a blocking socket without a timeout, and the
    connection only gets its socket once the connect returns, so stopping a
    chat had nothing to close while the TCP connect or the TLS handshake was
    stalled. This factory gives the connect (and the handshake, which the TLS
    wrapper runs inside it) a timeout and keeps the pending socket, so
    cancel() can shut it down. Closing a socket alone doesn't wake a thread
    blocked on it; shutting it down does. The connecting thread then closes
    the socket itself: macOS drops a closed socket from a poll() in progress,
    so closing it here could leave that thread waiting for the full timeout.
    After cancel() no new connect starts, including the bot's scheduled
    reconnects.
    """

    def __init__(self, wrapper=None, timeout=IRC_CONNECT_TIMEOUT_SECONDS):
        self.wrapper = wrapper
        self.timeout = timeout
        self._lock = Lock()
        self._pending = None
        self._cancelled = False

    def __call__(self, server_address):
        # Looked up before there is a pending socket, as a lookup can't be
        # interrupted: cancel() returns at once and the check below stops the
        # connect. The first IPv4 address is what connect() would use.
        host, port = server_address
        server_address = socket.getaddrinfo(
            host, port, socket.AF_INET, socket.SOCK_STREAM
        )[0][4]
        raw = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        raw.settimeout(self.timeout)
        try:
            sock = raw if self.wrapper is None else self.wrapper(raw)
        except BaseException:
            raw.close()
            raise
        with self._lock:
            if self._cancelled:
                sock.close()
                raise OSError("the chat was stopped before connecting")
            self._pending = sock
        try:
            sock.connect(server_address)
        except BaseException as error:
            sock.close()
            with self._lock:
                cancelled = self._cancelled
            # Shutting down an SSLSocket drops its TLS state, so a connect
            # stopped just before its handshake fails with an AttributeError,
            # which irc doesn't handle as a failed connect.
            if cancelled and isinstance(error, Exception):
                raise OSError("the chat was stopped while connecting") from error
            raise
        finally:
            with self._lock:
                if self._pending is sock:
                    self._pending = None
        with self._lock:
            cancelled = self._cancelled
        if cancelled:
            sock.close()
            raise OSError("the chat was stopped while connecting")
        # Connected: back to the process default (blocking unless something
        # set one), as irc's own factory leaves it.
        sock.settimeout(socket.getdefaulttimeout())
        return sock

    def cancel(self):
        """Stop the pending connect, if any, and refuse any later one."""
        with self._lock:
            self._cancelled = True
            sock = self._pending
        if sock is None:
            return
        if _CLOSE_TO_INTERRUPT_CONNECT:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            sock.close()
            return
        # Shutting down fails while the socket isn't connecting yet, so try
        # again, and once the server has dropped the connection, which ends
        # the wait by itself. The two look the same from here, and in the
        # second a close could cancel the wake-up.
        deadline = time.monotonic() + _CANCEL_CONNECT_RETRY_SECONDS
        while True:
            try:
                sock.shutdown(socket.SHUT_RDWR)
                return
            except OSError:
                pass
            with self._lock:
                if self._pending is not sock:
                    return
            if time.monotonic() >= deadline:
                return
            time.sleep(0.01)


class IRCTLSUnavailable(Exception):
    """TLS to Twitch IRC failed and plaintext IRC was not explicitly allowed."""


def _plaintext_irc_allowed():
    """Plaintext IRC sends the OAuth token unencrypted, so it is opt-in."""
    value = os.environ.get(ALLOW_PLAINTEXT_IRC_ENV, "")
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _run_tls_probe(host, port, timeout, done):
    """Runs one TLS handshake on its own daemon thread and records the result.
    Callers wait on `done`, so a stopped chat can stop waiting even while the
    handshake (or the DNS lookup before it) is still blocked."""
    global _tls_supported, _tls_failure_warned, _tls_failed_at, _tls_probe_done
    error = None
    try:
        context = _irc_tls_context()
        with socket.create_connection((host, port), timeout=timeout) as sock:
            with context.wrap_socket(sock, server_hostname=host):
                pass
    except (OSError, ssl.SSLError) as caught:
        error = caught
    with _tls_probe_lock:
        if error is None:
            _tls_supported = True
            _tls_failed_at = None
            _tls_failure_warned = False
        else:
            _tls_failed_at = time.monotonic()
            message = f"IRC TLS handshake with {host}:{port} failed ({error})"
            if _tls_failure_warned:
                logger.debug(message)
            else:
                logger.warning(message, extra={"emoji": ":warning:"})
                _tls_failure_warned = True
        _tls_probe_done = None
    done.set()


def _irc_tls_available(host=IRC, port=IRC_TLS_PORT, timeout=5, stop_event=None):
    """Check whether a TLS handshake to Twitch's IRC endpoint succeeds. A
    success is cached for the process; a failure only for
    IRC_TLS_FAILURE_CACHE_SECONDS, so later connects probe again. The chat
    OAuth token is never sent over plaintext unless TCPM_ALLOW_PLAINTEXT_IRC
    is set.

    At most one probe runs at a time, on a daemon thread; concurrent callers
    share its result. With stop_event, a caller gives up waiting (returning
    False) as soon as the event is set."""
    global _tls_probe_done
    with _tls_probe_lock:
        if _tls_supported is True:
            return True
        if stop_event is not None and stop_event.is_set():
            return False
        if (
            _tls_failed_at is not None
            and time.monotonic() - _tls_failed_at < IRC_TLS_FAILURE_CACHE_SECONDS
        ):
            return False
        done = _tls_probe_done
        if done is None:
            done = _tls_probe_done = Event()
            Thread(
                target=_run_tls_probe,
                args=(host, port, timeout, done),
                name="irc-tls-probe",
                daemon=True,
            ).start()
    while not done.wait(timeout=0.25):
        if stop_event is not None and stop_event.is_set():
            return False
    with _tls_probe_lock:
        return _tls_supported is True


class ChatPresence(Enum):
    ALWAYS = auto()
    NEVER = auto()
    ONLINE = auto()
    OFFLINE = auto()

    def __str__(self):
        return self.name


class ClientIRC(SingleServerIRCBot):
    def __init__(self, username, token, channel, settings=None, tls_available=None):
        self.token = token
        self.settings = settings
        self.channel = "#" + channel
        self.__active = False
        # die() can run before start() (from the thread that stops chat), so
        # start() must not undo it.
        self.__stopped = False
        self.__lifecycle_lock = Lock()
        # Both are only touched by IRC handlers on this chat's own thread.
        # True once "Join IRC Chat" was logged at INFO.
        self.__join_announced = False
        # True from a refused login until the next confirmed join, so a
        # refusal is warned once per streak rather than on every reconnect.
        self.__login_refused = False

        if tls_available is None:
            tls_available = _irc_tls_available()
        if tls_available:
            port = IRC_TLS_PORT
            context = _irc_tls_context()
            self.__connect_factory = _StoppableConnectFactory(
                wrapper=partial(context.wrap_socket, server_hostname=IRC)
            )
        elif _plaintext_irc_allowed():
            port = IRC_PORT
            self.__connect_factory = _StoppableConnectFactory()
            logger.warning(
                f"Using plaintext IRC on port {IRC_PORT} because {ALLOW_PLAINTEXT_IRC_ENV} is set; the chat OAuth token is sent unencrypted",
                extra={"emoji": ":warning:"},
            )
        else:
            raise IRCTLSUnavailable(
                f"TLS to {IRC}:{IRC_TLS_PORT} is unavailable and {ALLOW_PLAINTEXT_IRC_ENV} is not set"
            )

        super(ClientIRC, self).__init__(
            [(IRC, port, f"oauth:{token}")],
            username,
            username,
            # irc's default strategy is one instance shared by every bot. A
            # chat that leaves schedules its reconnect check on its own
            # reactor, which then stops, and the shared strategy never
            # schedules another one for any chat.
            recon=ExponentialBackoff(),
            connect_factory=self.__connect_factory,
        )

    def on_welcome(self, client, event):
        # Tags and commands let USERNOTICE (sub/gift) events through; chat
        # messages and mentions keep working the same way with them enabled.
        client.send_raw("CAP REQ :twitch.tv/tags twitch.tv/commands")
        client.join(self.channel)

    def start(self):
        with self.__lifecycle_lock:
            if self.__stopped:
                return
            self.__active = True
        self._connect()
        while self.__active:
            try:
                self.reactor.process_once(timeout=0.2)
                time.sleep(0.01)
            except Exception as e:
                # die() closes the socket from another thread while this loop
                # may be inside select.select() on it, so a spurious error here
                # (e.g. a negative file descriptor) is expected on shutdown -
                # only surface it if we weren't asked to stop.
                if self.__active:
                    logger.error(
                        f"Exception raised: {e}. Thread is active: {self.__active}"
                    )
        # die() may have run between the check above and _connect(), before
        # there was a connection to close.
        self.connection.disconnect()

    def die(self, msg="Bye, cruel world!"):
        with self.__lifecycle_lock:
            self.__stopped = True
            self.__active = False
        # Interrupts a connect still in progress, which disconnect() can't
        # reach: the connection gets its socket only once the connect returns.
        self.__connect_factory.cancel()
        self.connection.disconnect(msg)

    def on_join(self, connection, event):
        # Twitch echoes our own JOIN once it has accepted the login and the
        # join, so this, not the connect, is when the chat is really joined.
        source = getattr(event.source, "nick", None) or ""
        nickname = connection.get_nickname() or self._nickname
        if source.lower() != nickname.lower():
            return
        if (event.target or "").lower() != self.channel.lower():
            return
        message = f"Join IRC Chat: {self.channel}"
        if self.__join_announced and not self.__login_refused:
            # A rejoin after an ordinary reconnect.
            logger.debug(message)
            return
        self.__join_announced = True
        self.__login_refused = False
        logger.info(message, extra={"emoji": ":speech_balloon:"})

    def on_privnotice(self, connection, event):
        text = (event.arguments[0] if event.arguments else "").strip()
        if text not in IRC_LOGIN_REFUSED_NOTICES:
            return
        message = (
            f"Twitch refused the chat login for {self.channel}: {text}. "
            "Mentions and gift-sub events from this chat won't arrive until "
            "it's accepted; retrying in the background."
        )
        if self.__login_refused:
            logger.debug(message)
            return
        self.__login_refused = True
        logger.warning(message, extra={"emoji": ":warning:"})

    # """
    def on_pubmsg(self, connection, event):
        msg = event.arguments[0]
        mention = None

        if Settings.disable_at_in_nickname is True:
            mention = f"{self._nickname.lower()}"
        else:
            mention = f"@{self._nickname.lower()}"

        # also self._realname
        # if msg.startswith(f"@{self._nickname}"):
        if mention is not None and mention in msg.lower():
            # nickname!username@nickname.tmi.twitch.tv
            nick = event.source.split("!", 1)[0]
            # chan = event.target

            logger.info(
                f"{nick} at {self.channel} wrote: {msg}",
                extra={"emoji": ":speech_balloon:", "event": Events.CHAT_MENTION},
            )

    @staticmethod
    def _tags(event):
        return {
            tag.get("key"): tag.get("value")
            for tag in (getattr(event, "tags", None) or [])
            if isinstance(tag, dict)
        }

    def on_usernotice(self, connection, event):
        tags = self._tags(event)
        if tags.get("msg-id") != "subgift":
            return
        recipient = (tags.get("msg-param-recipient-user-name") or "").lower()
        if recipient != self._nickname.lower():
            return

        login = (tags.get("login") or "").lower()
        if login == ANONYMOUS_GIFTER_LOGIN:
            gifter = "An Anonymous Gifter"
        else:
            gifter = tags.get("display-name") or tags.get("login") or "someone"
        plan = tags.get("msg-param-sub-plan") or ""
        tier = SUB_PLAN_NAMES.get(plan, plan)
        channel = self.channel.lstrip("#")
        sub = f"a {tier} sub" if tier else "a sub"

        logger.info(
            f"{gifter} gifted you {sub} in {channel}'s chat",
            extra={"emoji": ":gift:", "event": Events.GIFTED_SUB},
        )

        settings = self.settings
        if settings is None or getattr(settings, "gift_sub_thanks", False) is not True:
            return
        template = (
            getattr(settings, "gift_sub_message", None) or DEFAULT_GIFT_SUB_MESSAGE
        )
        message = format_gift_sub_message(template, gifter, channel, tier)
        if not message:
            return
        try:
            connection.privmsg(self.channel, message)
        except Exception as error:
            logger.warning(
                f"Couldn't send the gift sub thank-you in {channel}'s chat: {error}",
                extra={"emoji": ":warning:"},
            )
            return
        logger.info(
            f"Thanked {gifter} in {channel}'s chat: {message}",
            extra={"emoji": ":speech_balloon:"},
        )

    # """


class ThreadChat(Thread):
    def __deepcopy__(self, memo):
        return None

    def __init__(self, username, token, channel):
        # A daemon thread, so a chat that is still connecting (or wasn't
        # stopped) can't keep the process alive after the miner has stopped.
        super(ThreadChat, self).__init__(daemon=True)

        self.username = username
        self.token = token
        self.channel = channel

        self.chat_irc = None
        self.settings = None
        # Set by stop(); also wakes run() while it waits to retry TLS.
        self._stop_event = Event()
        # Set by Streamer.retire_chat() when the streamer leaves the miner, so
        # a late online/offline update can't join this chat again.
        self.retired = False
        # Orders stop() against run() publishing chat_irc, so a stop during
        # the TLS probe or ClientIRC construction prevents the join.
        self._lifecycle_lock = Lock()

    def run(self):
        delay = IRC_TLS_RETRY_INITIAL_SECONDS
        warned = False
        while not self._stop_event.is_set():
            tls_available = _irc_tls_available(stop_event=self._stop_event)
            if self._stop_event.is_set():
                return
            try:
                chat_irc = ClientIRC(
                    self.username,
                    self.token,
                    self.channel,
                    settings=self.settings,
                    tls_available=tls_available,
                )
            except IRCTLSUnavailable:
                message = (
                    f"Not joining IRC chat {self.channel} yet: TLS to "
                    f"{IRC}:{IRC_TLS_PORT} is unavailable. Retrying in {delay}s; "
                    f"set {ALLOW_PLAINTEXT_IRC_ENV}=1 to allow plaintext IRC."
                )
                if warned:
                    logger.debug(message)
                else:
                    logger.warning(message, extra={"emoji": ":speech_balloon:"})
                    warned = True
            else:
                with self._lifecycle_lock:
                    if self._stop_event.is_set():
                        return
                    self.chat_irc = chat_irc
                break
            if self._stop_event.wait(delay):
                return
            delay = min(delay * 2, IRC_TLS_RETRY_MAX_SECONDS)
        else:
            return
        # "Join IRC Chat" is logged by ClientIRC.on_join once Twitch confirms
        # the join; the login can still be refused after this point.
        logger.debug(f"Connecting to IRC chat {self.channel}")
        chat_irc.start()

    def stop(self):
        # Safe to call again, also from another thread (shutdown and a reload
        # can both stop a retired chat): only the first call leaves the chat.
        # run() never publishes chat_irc once the event is set.
        with self._lifecycle_lock:
            if self._stop_event.is_set():
                return
            self._stop_event.set()
            chat_irc = self.chat_irc
        if chat_irc is not None:
            logger.info(
                f"Leave IRC Chat: {self.channel}", extra={"emoji": ":speech_balloon:"}
            )
            chat_irc.die()
