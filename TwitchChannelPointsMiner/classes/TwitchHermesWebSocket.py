import json
import logging
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from threading import Lock, RLock

from TwitchChannelPointsMiner.classes.TwitchWebSocket import TwitchWebSocket
from TwitchChannelPointsMiner.constants import (
    HERMES_UNAUTHORIZED,
    HERMES_WEBSOCKET,
    URL,
)

logger = logging.getLogger(__name__)

# A topic Hermes refused or stopped sending is asked for again at the next
# ping() (every 25 to 30 seconds), then after 2, 4, ... more, up to this many
# (about 10 minutes), for as long as it is wanted.
MAX_PINGS_BETWEEN_RETRIES = 20
# Hermes's refusal of a second subscription to a topic. Its answer has a field
# of that name with the id of the first.
HERMES_DUPLICATE = "SUB004"
# Hermes's refusal of a subscription the connection has no room for.
HERMES_FULL = "SUB006"
# How long Hermes may take to answer a subscribe before the connection no
# longer counts as healthy, and a send before the connection is cut.
SUBSCRIBE_ANSWER_SECONDS = 60
SEND_SECONDS = 60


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
        self.authenticate_id = None
        self.handshake_done = False
        # By topic name. The lock is never held while sending: a send can hang
        # on a dead connection, and the minute watcher, the reader thread and
        # retirements would hang with it.
        self.subscriptions = {}
        self.subscriptions_lock = RLock()
        # Requests in the order they were decided, sent by one thread at a
        # time (see _send_requests).
        self.requests: deque[dict] = deque()
        self.sending = Lock()
        # When the send now running started, or None.
        self.send_started = None
        # By topic name, under the lock: at which coming ping() to ask for it
        # again (1 is the next one), and the wait to use after that.
        self.topics_to_retry = {}
        self.retry_waits = {}
        # Topics last refused because the connection is full, under the lock.
        # The pool puts fewer on it than Hermes takes, so it is filled by
        # cancelled ones: gone in a moment, or left behind for good.
        self.topics_without_room = set()

    def run_forever(self, *args, **kwargs):
        # Hermes is the web client's socket, so connect from its origin.
        kwargs.setdefault("origin", URL)
        return super().run_forever(*args, **kwargs)

    # --- What the pool asks of a socket ------------------------------------

    def listen(self, topic, auth_token=None):
        # The connection is authenticated as a whole: no token per topic.
        with self.subscriptions_lock:
            self._subscribe(str(topic))
        self._send_requests()

    def _subscribe(self, name):
        """Under subscriptions_lock; _send_requests() has to follow."""
        self.topics_to_retry.pop(name, None)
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
        self.requests.append(request)

    def unlisten(self, topic, auth_token=None):
        with self.subscriptions_lock:
            self.topics_to_retry.pop(str(topic), None)
            self.retry_waits.pop(str(topic), None)
            self.topics_without_room.discard(str(topic))
            subscription = self.subscriptions.get(str(topic))
            if subscription is None:
                return
            if subscription.confirmed:
                self._unsubscribe(subscription)
            else:
                # Hermes doesn't know the subscription until it has answered,
                # and would refuse the unsubscribe: sent with the answer.
                subscription.wanted = False
        self._send_requests()

    def can_deliver(self, topic):
        subscription = self.subscriptions.get(str(topic))
        return subscription is not None and subscription.confirmed

    def ping(self):
        # Hermes has no client PING: it sends keepalives by itself. Only a
        # working connection counts, so the main loop's "no PING for 10
        # minutes" check reconnects one whose sends keep failing, that leaves
        # a subscribe unanswered, or that stays full. The new connection holds
        # only the topics the pool wants.
        if self.is_closed is not False:
            return
        started = self.send_started
        if started is not None and time.monotonic() - started > SEND_SECONDS:
            # The thread stuck in it may be the main loop, or hold a lock it
            # needs. Cutting the socket ends that send and the reader, which
            # reconnects.
            logger.warning(f"#{self.index} - A send to Hermes hangs; reconnecting")
            if self.sock is not None:
                self.sock.abort()
            return
        with self.subscriptions_lock:
            answer_due = time.monotonic() - SUBSCRIBE_ANSWER_SECONDS
            if not self.topics_without_room and all(
                subscription.confirmed or subscription.asked_at > answer_due
                for subscription in self.subscriptions.values()
            ):
                self.last_ping = time.time()
            for name, pings in list(self.topics_to_retry.items()):
                if pings > 1:
                    self.topics_to_retry[name] = pings - 1
                else:
                    self._subscribe(name)
        self._send_requests()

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
        """Send what is queued, unless another thread is already doing so:
        that one sends it too, and this one never waits for its send."""
        while self.requests and self.sending.acquire(blocking=False):
            try:
                while self.requests:
                    self.send_started = time.monotonic()
                    self.send(self.requests.popleft())
            finally:
                self.send_started = None
                self.sending.release()

    def _unsubscribe(self, subscription):
        """Under subscriptions_lock; _send_requests() has to follow."""
        del self.subscriptions[subscription.topic]
        self.requests.append(self._request("unsubscribe", {"id": subscription.id}))

    def _retry_later(self, name):
        """Ask for a topic again at a coming ping(), each time after a longer
        wait. Under subscriptions_lock."""
        wait = self.retry_waits.get(name, 1)
        self.topics_to_retry[name] = wait
        self.retry_waits[name] = min(wait * 2, MAX_PINGS_BETWEEN_RETRIES)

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
        self.pool_on_open(self)

    def _handle_subscribe_response(self, frame, body):
        accepted = body.get("result") == "ok"
        code = body.get("errorCode")
        with self.subscriptions_lock:
            subscription = self._subscription_of(body)
            existing = body.get(HERMES_DUPLICATE)
            if subscription is not None and isinstance(existing, dict):
                existing_id = existing.get("existingSubscriptionId")
                if not accepted and isinstance(existing_id, str):
                    # Hermes still sends the topic, under an earlier id (an
                    # unsubscribe it didn't carry out): use that one.
                    subscription.id = existing_id
                    accepted = True
            if subscription is not None:
                if not accepted:
                    del self.subscriptions[subscription.topic]
                    # Asking again doesn't help a login Hermes refuses. It
                    # does when cancelled subscriptions still filled the
                    # connection.
                    if subscription.wanted and code != HERMES_UNAUTHORIZED:
                        self._retry_later(subscription.topic)
                        if code == HERMES_FULL:
                            self.topics_without_room.add(subscription.topic)
                else:
                    subscription.confirmed = True
                    self.topics_without_room.discard(subscription.topic)
                    self.retry_waits.pop(subscription.topic, None)
                    if not subscription.wanted:
                        self._unsubscribe(subscription)
        self._send_requests()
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
            # Until it is accepted again, as with a refused topic: the bonus
            # claim fallback sees it.
            self.refused_topics.add(subscription.topic)
            self._retry_later(subscription.topic)
        logger.warning(
            f"#{self.index} - Hermes ended the subscription to "
            f"{subscription.topic}; the miner will ask for it again"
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
