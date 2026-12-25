import json
import logging
import time
from threading import Lock

from websocket import (
    WebSocketApp,
    WebSocketConnectionClosedException,
    WebSocketTimeoutException,
)

from TwitchChannelPointsMiner.utils import create_nonce

logger = logging.getLogger(__name__)


class TwitchWebSocket(WebSocketApp):
    # For the log lines of the code that handles both transports.
    server_name = "PubSub"
    heartbeat_name = "PONG"
    stalled_message = "The last PING was sent more than 10 minutes ago"

    def __init__(self, index, parent_pool, *args, **kw):
        super().__init__(*args, **kw)
        self.index = index

        self.parent_pool = parent_pool
        self.is_closed = False
        self.is_opened = False

        self.is_reconnecting = False
        self.reconnect_lock = Lock()
        self.forced_close = False

        # Custom attribute
        self.topics = []
        self.pending_topics = []
        # The names of the topics this socket sent a LISTEN for and no
        # UNLISTEN since, and the lock held while deciding on and sending
        # either (see WebSocketsPool.__listen).
        self.listened_topics = set()
        self.listen_lock = Lock()
        # The topic each LISTEN still waiting for its RESPONSE asked for, by
        # nonce, and the topics Twitch refused (see
        # WebSocketsPool.claims_push_available).
        self.listen_nonces = {}
        self.refused_topics = set()

        self.twitch = parent_pool.twitch
        self.streamers = parent_pool.streamers
        self.events_predictions = parent_pool.events_predictions

        self.last_message_timestamp = None
        self.last_message_type_channel = None

        self.last_pong = time.time()
        self.last_ping = time.time()

    # def close(self):
    #     self.forced_close = True
    #     super().close()

    def listen(self, topic, auth_token=None):
        data = {"topics": [str(topic)]}
        if topic.is_user_topic() and auth_token is not None:
            data["auth_token"] = auth_token
        nonce = create_nonce()
        # Defensive getattr: tests build sockets with __new__.
        nonces = getattr(self, "listen_nonces", None)
        if nonces is not None:
            nonces[nonce] = str(topic)
        self.send({"type": "LISTEN", "nonce": nonce, "data": data})

    def unlisten(self, topic, auth_token=None):
        data = {"topics": [str(topic)]}
        if topic.is_user_topic() and auth_token is not None:
            data["auth_token"] = auth_token
        self.send(
            {
                "type": "UNLISTEN",
                "nonce": create_nonce(),
                "data": data,
            }
        )

    def can_deliver(self, topic):
        """Whether Twitch sends this socket's topic, as far as is known."""
        # PubSub: unless it refused the topic. Defensive getattr: see listen().
        return str(topic) not in getattr(self, "refused_topics", ())

    def ping(self):
        # Only a PING that went out counts, so the main loop's "no PING for
        # 10 minutes" check reconnects a socket whose sends keep failing.
        if self.send({"type": "PING"}):
            self.last_ping = time.time()

    @staticmethod
    def loggable_request(request):
        """Serialize a request for the log with its OAuth token redacted."""
        data = request.get("data")
        if isinstance(data, dict) and "auth_token" in data:
            request = {**request, "data": {**data, "auth_token": "<redacted>"}}
        return json.dumps(request, separators=(",", ":"))

    # Unlike WebSocketApp.send, which takes raw data, this serialises a
    # request dict and reports whether it went out.
    def send(self, request):  # type: ignore[override]
        """Send a request; return False when the socket can't take it."""
        try:
            request_str = json.dumps(request, separators=(",", ":"))
            logger.debug(f"#{self.index} - Send: {self.loggable_request(request)}")
            super().send(request_str)
            return True
        except WebSocketConnectionClosedException:
            self.is_closed = True
        except (WebSocketTimeoutException, OSError) as error:
            # A timeout or socket error used to escape and silently end the
            # ping thread. Treat the socket as closed; the reconnect checks
            # take it from here.
            logger.warning(f"#{self.index} - WebSocket send failed: {error}")
            self.is_closed = True
        return False

    def elapsed_last_pong(self):
        return (time.time() - self.last_pong) // 60

    def elapsed_last_ping(self):
        return (time.time() - self.last_ping) // 60
