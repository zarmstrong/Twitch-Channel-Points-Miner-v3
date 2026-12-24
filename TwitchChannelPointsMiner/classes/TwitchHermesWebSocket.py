import json
import logging
import os
import socket
import time
import uuid
from datetime import datetime, timezone
from queue import Empty, SimpleQueue
from threading import Lock, Thread

from TwitchChannelPointsMiner.classes.TwitchWebSocket import TwitchWebSocket
from TwitchChannelPointsMiner.constants import (
    HERMES_UNAUTHORIZED,
    HERMES_WEBSOCKET,
    URL,
)

logger = logging.getLogger(__name__)

# How long Hermes may take to answer a subscribe, or a send may take, before
# the connection no longer counts as healthy.
ANSWER_SECONDS = 60


class _Subscription:
    """One topic's subscription on a Hermes connection."""

    __slots__ = ["topic", "id", "confirmed", "wanted", "asked_at"]

    def __init__(self, topic):
        self.topic = topic
        self.id = str(uuid.uuid4())
        # Whether Hermes accepted it, and whether the pool still wants it.
        self.confirmed = False
        self.wanted = True
        self.asked_at = time.monotonic()


class TwitchHermesWebSocket(TwitchWebSocket):
    """A connection to wss://hermes.twitch.tv, the socket Twitch's web client
    uses, in place of PubSub (MINE_CONFIG["push_transport"] = "hermes", #565).

    Hermes carries the same topics and the same message strings in other
    frames. This class speaks its protocol and hands the pool's handlers the
    PubSub frame each one stands for, so WebSocketsPool handles both alike.

    The handshake: Hermes sends ``welcome``, the miner sends ``authenticate``
    and Hermes answers. Only then does the pool's on_open run, so the socket
    counts as open (``is_opened``) from the moment it can take topics; topics
    submitted earlier wait in ``pending_topics``.

    There is one way back from trouble: ping() stops noting the connection as
    healthy while a topic the pool wants is missing, and the main loop replaces
    a connection that hasn't been healthy for 10 minutes. The new one asks for
    every topic again. No topic is repaired on its own.
    """

    server_name = "Hermes"
    heartbeat_name = "keepalive"
    stalled_message = (
        "The Hermes connection hasn't worked properly for more than 10 minutes"
    )

    def __init__(self, index, parent_pool, *args, on_open=None, on_message=None, **kw):
        client_id = parent_pool.twitch.twitch_login.client_id
        super().__init__(
            index,
            parent_pool,
            f"{HERMES_WEBSOCKET}?clientId={client_id}",
            *args,
            on_open=TwitchHermesWebSocket._on_connected,
            on_message=TwitchHermesWebSocket._on_frame,
            **kw,
        )
        # The pool's handlers, called with what PubSub would have sent.
        self.pool_on_open = on_open
        self.pool_on_message = on_message
        # The connected socket itself. websocket-client drops its own reference
        # while threads can still be blocked in a send.
        self.connection: socket.socket | None = None
        self.authenticate_id = None
        self.handshake_done = False
        # By topic name, under the lock: what Hermes was asked for, and the
        # wanted topics it refused or stopped sending.
        self.subscriptions = {}
        self.lost_topics = set()
        self.subscriptions_lock = Lock()
        # Sent in this order by the connection's own thread. A send can hang
        # on a dead connection, and must not take a caller with it.
        self.requests: SimpleQueue[dict] = SimpleQueue()
        self.sending_since: float | None = None

    def run_forever(self, *args, **kwargs):
        # Hermes is the web client's socket, so connect from its origin.
        kwargs.setdefault("origin", URL)
        return super().run_forever(*args, **kwargs)

    def close(self, **kwargs):
        # A hanging send holds the lock the close frame needs, which would hang
        # shutdowns and retirements too. Cutting the connection ends the send.
        self.keep_running = False
        if self.connection is not None:
            try:
                self.connection.shutdown(socket.SHUT_RDWR)
                if os.name == "nt":
                    # A shutdown doesn't wake a waiting send on Windows.
                    self.connection.close()
            except OSError as error:
                logger.debug(f"#{self.index} - Cutting the connection: {error}")
        super().close(**kwargs)

    # --- What the pool asks of a socket ------------------------------------

    def listen(self, topic, auth_token=None):
        # The connection is authenticated as a whole: no token per topic.
        name = str(topic)
        with self.subscriptions_lock:
            self.lost_topics.discard(name)
            subscription = self.subscriptions.get(name)
            if subscription is not None:
                # Hermes refuses a second subscription to a topic. One that
                # was cancelled before its answer came is wanted again.
                subscription.wanted = True
                return
            subscription = _Subscription(name)
            self.subscriptions[name] = subscription
            request = self._request(
                "subscribe",
                {
                    "id": subscription.id,
                    "type": "pubsub",
                    "pubsub": {"topic": name},
                },
            )
            self.listen_nonces[request["id"]] = name
            self.requests.put(request)

    def unlisten(self, topic, auth_token=None):
        with self.subscriptions_lock:
            self.lost_topics.discard(str(topic))
            subscription = self.subscriptions.get(str(topic))
            if subscription is None:
                return
            if subscription.confirmed:
                self._unsubscribe(subscription)
            else:
                # Hermes doesn't know the subscription until it has answered,
                # and would refuse the unsubscribe: sent with the answer.
                subscription.wanted = False

    def cancelled_topics(self):
        """How many topics the pool gave up still take room on Hermes: their
        subscribe is unanswered, so the unsubscribe hasn't been sent."""
        with self.subscriptions_lock:
            return sum(not s.wanted for s in self.subscriptions.values())

    def can_deliver(self, topic):
        subscription = self.subscriptions.get(str(topic))
        return subscription is not None and subscription.confirmed

    def ping(self):
        # Hermes has no client PING: it sends keepalives by itself. last_ping
        # is when the connection was last healthy, for the main loop's check.
        if self.is_closed is False and self._is_healthy():
            self.last_ping = time.time()

    def _is_healthy(self):
        """Whether Hermes has accepted every topic the pool wants, or may still
        answer, and no send hangs. Account topics it refuses this login don't
        count: a new connection would be refused them too."""
        overdue = time.monotonic() - ANSWER_SECONDS
        sending_since = self.sending_since
        if sending_since is not None and sending_since < overdue:
            return False
        with self.subscriptions_lock:
            return not self.lost_topics and all(
                subscription.confirmed or subscription.asked_at > overdue
                for subscription in self.subscriptions.values()
                if subscription.wanted
            )

    @staticmethod
    def loggable_request(request):
        """Serialize a request for the log with its OAuth token redacted."""
        if "authenticate" in request:
            request = {**request, "authenticate": {"token": "<redacted>"}}
        return json.dumps(request, separators=(",", ":"))

    # --- Hermes's protocol -------------------------------------------------

    @staticmethod
    def _request(kind, body):
        return {
            "type": kind,
            "id": str(uuid.uuid4()),
            kind: body,
            "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        }

    def _send_requests(self):
        """The sending thread, from the handshake until the socket closes."""
        while self.is_closed is False and self.forced_close is False:
            try:
                request = self.requests.get(timeout=1)
            except Empty:
                continue
            self.sending_since = time.monotonic()
            self.send(request)
            self.sending_since = None

    def _unsubscribe(self, subscription):
        """Under subscriptions_lock."""
        # Forgotten at once: Hermes takes a new subscription to the topic sent
        # right after this (500 of 500 in a live test, #565). Should it refuse
        # one, the topic counts as lost.
        del self.subscriptions[subscription.topic]
        self.requests.put(self._request("unsubscribe", {"id": subscription.id}))

    def _subscription_of(self, body):
        """The subscription a frame's body names, or None. Under
        subscriptions_lock."""
        named = body.get("subscription")
        subscription_id = named.get("id") if isinstance(named, dict) else None
        for subscription in self.subscriptions.values():
            if subscription.id == subscription_id:
                return subscription
        return None

    @staticmethod
    def _on_connected(ws):
        if ws.sock is not None:
            # No send may hang for good: past this it fails, and the socket
            # counts as closed (TwitchWebSocket.send).
            ws.sock.settimeout(ANSWER_SECONDS)
            ws.connection = ws.sock.sock
        # The pool's on_open, which closes a socket that was told to close
        # before it connected, only runs after the handshake.
        if ws.forced_close is True:
            ws.close()

    @staticmethod
    def _on_frame(ws, message):
        # Any frame shows that the connection is alive.
        ws.last_pong = time.time()
        try:
            frame = json.loads(message)
            kind = frame["type"]
            body = frame.get(kind) or {}
            if not isinstance(body, dict):
                raise TypeError(f"{kind} is not an object")
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            logger.debug(f"#{ws.index} - Ignored a malformed Hermes frame: {error!r}")
            return

        if kind == "keepalive":
            return
        if kind == "notification":
            ws._handle_notification(body)
            return
        # Not the whole frame: welcome holds a URL to resume the session.
        outcome = {k: body[k] for k in ("result", "errorCode", "error") if k in body}
        logger.debug(f"#{ws.index} - Received Hermes {kind}: {outcome}")
        if kind == "welcome":
            ws._authenticate()
        elif kind == "authenticateResponse":
            ws._handle_authenticate_response(frame, body)
        elif kind == "subscribeResponse":
            ws._handle_subscribe_response(frame, body)
        elif kind == "subscriptionRevocation":
            ws._handle_revocation(body)
        elif kind == "reconnect":
            ws._deliver({"type": "RECONNECT"})

    def _deliver(self, frame):
        """Hand the pool the PubSub frame a Hermes frame stands for."""
        self.pool_on_message(self, json.dumps(frame))

    def _authenticate(self):
        request = self._request(
            "authenticate",
            {"token": self.twitch.twitch_login.get_auth_token()},
        )
        self.authenticate_id = request["id"]
        self.send(request)

    def _handle_authenticate_response(self, frame, body):
        if self.handshake_done or frame.get("parentId") != self.authenticate_id:
            return
        self.handshake_done = True
        if body.get("result") != "ok":
            # Hermes keeps the connection and still gives the channel topics;
            # the account topics are then refused one by one, as on PubSub.
            logger.error(
                f"#{self.index} - Hermes refused the login: "
                f"{body.get('errorCode')} {body.get('error')}"
            )
        Thread(
            target=self._send_requests,
            name=f"WebSocket #{self.index} sender",
            daemon=True,
        ).start()
        self.pool_on_open(self)

    def _handle_subscribe_response(self, frame, body):
        accepted = body.get("result") == "ok"
        code = body.get("errorCode")
        with self.subscriptions_lock:
            subscription = self._subscription_of(body)
            if subscription is not None and accepted:
                subscription.confirmed = True
                if not subscription.wanted:
                    self._unsubscribe(subscription)
            elif subscription is not None:
                del self.subscriptions[subscription.topic]
                if subscription.wanted and code != HERMES_UNAUTHORIZED:
                    self.lost_topics.add(subscription.topic)
        if subscription is not None and not subscription.wanted:
            # Nobody waits for this answer any more.
            self.listen_nonces.pop(frame.get("parentId"), None)
            return
        error = ""
        if not accepted:
            error = f"{code} {body.get('error')}"
            if subscription is not None:
                error += f" ({subscription.topic})"
        self._deliver(
            {"type": "RESPONSE", "nonce": frame.get("parentId"), "error": error}
        )

    def _handle_revocation(self, body):
        with self.subscriptions_lock:
            subscription = self._subscription_of(body)
            if subscription is None:
                return
            del self.subscriptions[subscription.topic]
            if not subscription.wanted:
                return
            self.lost_topics.add(subscription.topic)
        logger.warning(
            f"#{self.index} - Hermes ended the subscription to "
            f"{subscription.topic}; the miner replaces a connection that has "
            "missed a topic for more than 10 minutes"
        )

    def _handle_notification(self, body):
        with self.subscriptions_lock:
            subscription = self._subscription_of(body)
        message = body.get("pubsub")
        if (
            subscription is None
            or not subscription.wanted
            or not isinstance(message, str)
        ):
            logger.debug(f"#{self.index} - Ignored a Hermes notification")
            return
        self._deliver(
            {
                "type": "MESSAGE",
                "data": {"topic": subscription.topic, "message": message},
            }
        )
