import json
import logging
import time
import uuid
from datetime import datetime, timezone
from threading import RLock

from TwitchChannelPointsMiner.classes.TwitchWebSocket import TwitchWebSocket
from TwitchChannelPointsMiner.constants import (
    HERMES_UNAUTHORIZED,
    HERMES_WEBSOCKET,
    URL,
)

logger = logging.getLogger(__name__)

# How often one connection asks again for a topic Hermes refused or stopped
# sending; after that the topic waits for the next reconnect.
MAX_TOPIC_RETRIES = 3


class _Subscription:
    """One topic's subscription on a Hermes connection."""

    __slots__ = ["topic", "id", "confirmed", "wanted"]

    def __init__(self, topic):
        self.topic = topic
        self.id = str(uuid.uuid4())
        # Whether Hermes accepted it, and whether the pool still wants it.
        self.confirmed = False
        self.wanted = True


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
        "The Hermes connection hasn't been usable for more than 10 minutes"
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
        # By topic name. Held while a request about one is sent, so that a
        # subscribe and an unsubscribe go out in the order they were decided.
        self.subscriptions = {}
        self.subscriptions_lock = RLock()
        # Topics to ask for again at the next ping(), and how many times each
        # one was, both by name and under the lock.
        self.topics_to_retry = set()
        self.topic_retries = {}

    def run_forever(self, *args, **kwargs):
        # Hermes is the web client's socket, so connect from its origin.
        kwargs.setdefault("origin", URL)
        return super().run_forever(*args, **kwargs)

    # --- What the pool asks of a socket ------------------------------------

    def listen(self, topic, auth_token=None):
        # The connection is authenticated as a whole: no token per topic.
        self._subscribe(str(topic))

    def _subscribe(self, name):
        with self.subscriptions_lock:
            self.topics_to_retry.discard(name)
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
            self.send(request)

    def unlisten(self, topic, auth_token=None):
        with self.subscriptions_lock:
            self.topics_to_retry.discard(str(topic))
            subscription = self.subscriptions.get(str(topic))
            if subscription is None:
                return
            if subscription.confirmed:
                self._unsubscribe(subscription)
            else:
                # Hermes doesn't know the subscription until it has answered,
                # and would refuse the unsubscribe: sent with the answer.
                subscription.wanted = False

    def ping(self):
        # Hermes has no client PING: it sends keepalives by itself. Only a
        # usable socket counts, so the main loop's "no PING for 10 minutes"
        # check reconnects one whose sends keep failing.
        if self.is_closed is False:
            self.last_ping = time.time()
            # The pool calls this every 25 to 30 seconds. By then the
            # cancelled subscriptions that filled the connection are gone.
            with self.subscriptions_lock:
                for name in list(self.topics_to_retry):
                    self._subscribe(name)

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

    def _unsubscribe(self, subscription):
        """Under subscriptions_lock."""
        del self.subscriptions[subscription.topic]
        self.send(self._request("unsubscribe", {"id": subscription.id}))

    def _retry_later(self, name):
        """Ask for a topic again at the next ping(), unless this connection
        has already done so MAX_TOPIC_RETRIES times. Under
        subscriptions_lock."""
        retries = self.topic_retries.get(name, 0)
        if retries >= MAX_TOPIC_RETRIES:
            return False
        self.topic_retries[name] = retries + 1
        self.topics_to_retry.add(name)
        return True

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
            if subscription is not None:
                if not accepted:
                    del self.subscriptions[subscription.topic]
                    # Asking again doesn't help a login Hermes refuses. It
                    # does when cancelled subscriptions still filled the
                    # connection.
                    if subscription.wanted and code != HERMES_UNAUTHORIZED:
                        self._retry_later(subscription.topic)
                else:
                    subscription.confirmed = True
                    if not subscription.wanted:
                        self._unsubscribe(subscription)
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
            retrying = self._retry_later(subscription.topic)
        logger.warning(
            f"#{self.index} - Hermes ended the subscription to "
            f"{subscription.topic}; asking for it again "
            + ("within a minute" if retrying else "at the next reconnect")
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
