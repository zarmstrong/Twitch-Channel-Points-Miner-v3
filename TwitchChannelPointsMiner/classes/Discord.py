import hashlib
import logging
import math
import re
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from functools import partial
from textwrap import dedent
from typing import Any
from urllib.parse import urlsplit

import requests

from TwitchChannelPointsMiner.classes.NotificationError import (
    MAX_NOTIFICATION_PARTS,
    SendResult,
    _retry_after_seconds,
    notification_prefix,
    send_parts,
)
from TwitchChannelPointsMiner.classes.Settings import Events
from TwitchChannelPointsMiner.utils import split_message_lines, utf16_length

logger = logging.getLogger(__name__)

# The clock behind every rule below. Tests patch this name.
monotonic = time.monotonic

# Discord rejects webhook posts whose ``content`` exceeds this many characters
# (counted in UTF-16 code units).
DISCORD_CONTENT_LIMIT = 2000

# Stands in for backticks when escaping them would need a fence that crowds the
# message out of each post.
BACKTICK_LOOKALIKE = "ˋ"

USERNAME = "Twitch Channel Points Miner"
AVATAR_URL = "https://i.imgur.com/X9fEkhT.png"

# rate_limit=True: at most this many requests in any sliding window.
REQUEST_LIMIT = 30
REQUEST_WINDOW = 10 * 60.0
# drop_repeats=True: the same event and text within this long is dropped.
REPEAT_WINDOW = 10 * 60.0
REPEAT_KEYS_LIMIT = 256
# Webhook URLs whose rule state is kept (see _webhook_state).
WEBHOOK_STATES_LIMIT = 16
# How long an HTTP 429 that wasn't retried pauses the notifications. Without a
# usable hint it is a minute.
MIN_PAUSE = 60.0
MAX_PAUSE = 60 * 60.0

LATCHED_REASON = (
    "Discord rejected the webhook (HTTP 401 or 404); "
    "not posting until its URL changes."
)
PAUSED_REASON = (
    "Discord rate limited the notifications (HTTP 429); "
    "skipping them until the pause ends."
)
REDIRECT_REASON = (
    "Discord answered with a redirect, which isn't followed; "
    "set webhook_api to the webhook URL Discord shows."
)
CAPPED_REASON = (
    f"Discord notifications are capped at {REQUEST_LIMIT} per "
    f"{int(REQUEST_WINDOW // 60)} minutes; this one was not sent."
)

EMBED_COLOR = 0x9146FF
EMBED_TITLE = "Drop claimed"
EMBED_TITLE_LIMIT = 256
EMBED_DESCRIPTION_LIMIT = 4096
EMBED_FIELD_LIMIT = 1024
EMBED_TOTAL_LIMIT = 6000
IMAGE_URL_LIMIT = 512
# Every ASCII punctuation character, so no untrusted text can format the
# post, mention anyone or make a link.
_MARKDOWN = re.compile(r"[!-/:-@\[-`{-~]")
_UNSAFE_URL = re.compile(r"[\s()<>]")


class _NotPosted(Exception):
    """Raised by a part's post when a rule stops it before the request.

    ``reason`` is None for a repeat another send recorded first: it is dropped
    like any repeat, with nothing to report.
    """

    def __init__(self, reason: str | None):
        super().__init__(reason)
        self.reason = reason


class _WebhookState:
    """What the rules keep for one webhook URL. Guarded by _STATES_LOCK."""

    __slots__ = (
        "latched",
        "paused_until",
        "request_times",
        "cap_warned",
        "recent",
        "requests_made",
        "latched_by",
        "paused_by",
        "cleared_by",
    )

    def __init__(self) -> None:
        # The URL answered HTTP 401 or 404.
        self.latched = False
        self.paused_until = -math.inf
        # Requests are numbered as they go out, so an answer is applied only
        # if no newer one has spoken already: a stop or pause from a request
        # older than a delivered test is dropped, and a test lifts only a
        # stop or pause from older requests.
        self.requests_made = 0
        self.latched_by = 0
        self.paused_by = 0
        self.cleared_by = 0
        # The latest requests; the cap needs no more than REQUEST_LIMIT.
        self.request_times: deque[float] = deque(maxlen=REQUEST_LIMIT)
        self.cap_warned = False
        # SHA-256 of event and text -> when it stops counting as a repeat.
        self.recent: dict[str, float] = {}


# The rule state of each webhook URL, by the URL's SHA-256 (never the URL),
# shared by every Discord notifier in the process: the running miner's and
# the one the dashboard's Send test builds from config.py. Keeping it off the
# notifier also keeps it out of the config watcher's settings snapshot. One
# lock guards the table and every record in it; it is never held during a
# request, a sleep or a log call.
_STATES_LOCK = threading.Lock()
_STATES: "OrderedDict[str, _WebhookState]" = OrderedDict()


def _webhook_state(url_digest: str) -> _WebhookState:
    """Return the record of a webhook URL. Call with _STATES_LOCK held.

    The table keeps the WEBHOOK_STATES_LIMIT most recently used URLs; a
    config has one Discord webhook, so an older one is dropped only after
    that many different URLs were used in one run.
    """
    state = _STATES.get(url_digest)
    if state is None:
        state = _STATES[url_digest] = _WebhookState()
        while len(_STATES) > WEBHOOK_STATES_LIMIT:
            _STATES.popitem(last=False)
    else:
        _STATES.move_to_end(url_digest)
    return state


def _forget_webhook_states() -> None:
    """Drop every webhook's rule state (for tests)."""
    with _STATES_LOCK:
        _STATES.clear()


class _Attempt:
    """One delivery: what its requests did. Used by a single thread."""

    __slots__ = (
        "test",
        "url_digest",
        "repeat_key",
        "requested",
        "delivered",
        "request_number",
        "status",
        "hint",
    )

    def __init__(self, test: bool, url_digest: str, repeat_key: str | None):
        self.test = test
        self.url_digest = url_digest
        self.repeat_key = repeat_key
        self.requested = False
        # Parts Discord accepted.
        self.delivered = 0
        # The number (_WebhookState.requests_made) of its latest request.
        self.request_number = 0
        # The HTTP status and Retry-After hint of the last failed request.
        self.status: int | None = None
        self.hint: float | None = None


class Discord(object):
    __slots__ = [
        "webhook_api",
        "events",
        "embeds",
        "rate_limit",
        "drop_repeats",
    ]

    # The notification handler passes reward details to send().
    accepts_details = True

    def __init__(
        self,
        webhook_api: str,
        events: list,
        embeds: bool = False,
        rate_limit: bool = False,
        drop_repeats: bool = False,
    ):
        self.webhook_api = webhook_api
        self.events = [str(e) for e in events]
        self.embeds = embeds
        self.rate_limit = rate_limit
        self.drop_repeats = drop_repeats

    def send(
        self, message: str, event: Events, details: Mapping[str, Any] | None = None
    ) -> SendResult | None:
        """Post a notification. None means a repeat was dropped on purpose."""
        if str(event) not in self.events:
            return SendResult(False, "This event is not enabled for Discord.")
        return self._deliver(message, event, details, test=False)

    def send_test(self, message: str, event: Events) -> SendResult:
        """Post the dashboard's test notification.

        It skips the 401/404 stop, the 429 pause and the repeat drop, but
        counts toward the rate cap. Delivered, it ends the stop and the pause
        that older requests caused; a 429 it gets pauses the notifications.
        The rule state belongs to the webhook URL, so the notifier the
        dashboard builds shares it with the running miner's.
        """
        if str(event) not in self.events:
            return SendResult(False, "This event is not enabled for Discord.")
        result = self._deliver(message, event, None, test=True)
        return result if result is not None else SendResult(True, None)

    def _deliver(
        self, message: str, event: Events, details: Mapping[str, Any] | None, test: bool
    ) -> SendResult | None:
        text = dedent(message).strip()
        url = self.webhook_api
        repeat_key = None
        if not test and self.drop_repeats:
            repeat_key = _digest(f"{event}\0{text}")
        attempt = _Attempt(test, _digest(url), repeat_key)
        with _STATES_LOCK:
            state = _webhook_state(attempt.url_digest)
            now = monotonic()
            blocked = None
            repeat = False
            if not test:
                if state.latched:
                    blocked = LATCHED_REASON
                elif repeat_key is not None and _is_repeat(state, repeat_key, now):
                    repeat = True
                elif state.paused_until > now:
                    blocked = PAUSED_REASON
        if repeat:
            _log_repeat(event)
            return None
        if blocked is not None:
            return SendResult(False, blocked)

        embed = None
        if self.embeds and isinstance(details, Mapping) and details:
            try:
                embed = self._embed(text, details)
            except Exception:
                # Details are decoration: the text post still goes out.
                embed = None
        parts: list[tuple[int, str, Any]]
        if embed is not None:
            parts = [(1, "json", embed)]
        else:
            parts = [
                (index, "data", content)
                for index, content in enumerate(self._format_contents(text), start=1)
            ]
        session = requests.Session()
        # A redirect is not followed (lurkloot's redirect: "error"): each
        # request must pass the rules above, and a followed POST wouldn't.
        session.max_redirects = 0
        try:
            post = partial(self._post, session, url, attempt, len(parts))
            result = send_parts("Discord", parts, post)
        except _NotPosted as stopped:
            if stopped.reason is None:
                # A send of the same notification recorded it first.
                _log_repeat(event)
                return None
            result = SendResult(False, stopped.reason)
        finally:
            session.close()
        self._settle(attempt, result)
        return result

    def _post(
        self,
        session: requests.Session,
        url: str,
        attempt: _Attempt,
        total: int,
        part: tuple[int, str, Any],
    ) -> None:
        index, kind, body = part
        self._reserve(attempt, index, total)
        attempt.status = attempt.hint = None
        payload: dict[str, Any]
        if kind == "json":
            payload = {"json": body}
        else:
            payload = {
                "data": {
                    "content": body,
                    "username": USERNAME,
                    "avatar_url": AVATAR_URL,
                }
            }
        # ``wait=true`` makes Discord confirm each part before the next is sent,
        # so split notifications are neither dropped nor reordered.
        try:
            response = session.post(
                url=_without_wait(url),
                params={"wait": "true"},
                timeout=(5, 15),
                **payload,
            )
        except requests.TooManyRedirects:
            reason = REDIRECT_REASON
            if total > 1:
                reason = f"{reason.rstrip('.')} (part {index} of {total})."
            raise _NotPosted(reason) from None
        try:
            response.raise_for_status()
        except requests.HTTPError as error:
            status = getattr(getattr(error, "response", None), "status_code", None)
            attempt.status = status if isinstance(status, int) else None
            attempt.hint = _retry_after_seconds(error)
            raise
        attempt.delivered += 1

    def _reserve(self, attempt: _Attempt, index: int, total: int) -> None:
        """Let one request go out, or raise _NotPosted to stop the rest.

        Checked and recorded under the lock right before each request, so
        threads sending at once can't overshoot the cap together.
        """
        warn_cap = False
        reason = None
        repeat = False
        with _STATES_LOCK:
            state = _webhook_state(attempt.url_digest)
            now = monotonic()
            window_start = now - REQUEST_WINDOW
            while state.request_times and state.request_times[0] <= window_start:
                state.request_times.popleft()
            if not attempt.test and state.latched:
                reason = LATCHED_REASON
            elif (
                attempt.repeat_key is not None
                and not attempt.requested
                and _is_repeat(state, attempt.repeat_key, now)
            ):
                # Checked again here, where the key is recorded: another
                # send of the same notification may have passed the first
                # check at the same time and gone out since.
                repeat = True
            elif not attempt.test and state.paused_until > now:
                reason = PAUSED_REASON
            elif self.rate_limit and len(state.request_times) >= REQUEST_LIMIT:
                reason = CAPPED_REASON
                warn_cap = not state.cap_warned
                state.cap_warned = True
            if reason is None and not repeat:
                state.request_times.append(now)
                state.cap_warned = False
                state.requests_made += 1
                attempt.request_number = state.requests_made
                if attempt.repeat_key is not None and not attempt.requested:
                    _remember(state, attempt.repeat_key, now)
                attempt.requested = True
        if warn_cap:
            logger.warning(
                f"Discord notifications reached the cap of {REQUEST_LIMIT} per "
                f"{int(REQUEST_WINDOW // 60)} minutes; the rest are dropped "
                "until the window frees up."
            )
        if repeat:
            raise _NotPosted(None)
        if reason is not None:
            if index > 1:
                reason = f"{reason.rstrip('.')} (part {index} of {total})."
            raise _NotPosted(reason)

    def _settle(self, attempt: _Attempt, result: SendResult) -> None:
        """Apply what the delivery's requests answered to the shared state."""
        latched_status = None
        paused_for = None
        with _STATES_LOCK:
            state = _webhook_state(attempt.url_digest)
            now = monotonic()
            if (
                attempt.repeat_key is not None
                and attempt.requested
                and attempt.delivered == 0
            ):
                # Nothing got through, so a later identical notification is
                # news, not a repeat: give the key back.
                state.recent.pop(attempt.repeat_key, None)
            number = attempt.request_number
            # Answered after a delivered test that went out later: stale.
            stale = number <= state.cleared_by
            if attempt.status in (401, 404) and not stale:
                if not state.latched:
                    latched_status = attempt.status
                state.latched = True
                state.latched_by = max(state.latched_by, number)
            elif attempt.test and result.success and number > state.cleared_by:
                state.cleared_by = number
                if state.latched_by < number:
                    state.latched = False
                if state.paused_by < number:
                    state.paused_until = -math.inf
            elif not result.success and attempt.status == 429 and not stale:
                # A test's 429 pauses the notifications too: it skips a
                # pause, but Discord's answer holds for every post.
                hint = MIN_PAUSE if attempt.hint is None else attempt.hint
                until = now + min(max(hint, MIN_PAUSE), MAX_PAUSE)
                state.paused_by = max(state.paused_by, number)
                if until > state.paused_until:
                    state.paused_until = until
                    paused_for = math.ceil(until - now)
        if latched_status is not None:
            logger.warning(
                f"Discord webhook answered HTTP {latched_status}; "
                "notifications to it stop until its URL changes."
            )
        if paused_for is not None:
            logger.warning(
                "Discord rate limited notifications (HTTP 429); "
                f"not posting for {paused_for}s."
            )

    @staticmethod
    def _embed(text: str, details: Mapping[str, Any]) -> dict[str, Any] | None:
        """Return the embed post for a reward notification, or None.

        None (post the text instead) when the details hold nothing to show or
        the embed would break one of Discord's embed limits.
        """
        reward = _single_line(details.get("reward"))
        game = _single_line(details.get("game"))
        campaign = _single_line(details.get("campaign"))
        image_url = _safe_image_url(details.get("image_url"))
        ends_at = _epoch(details.get("ends_at"))
        if not (reward or game or image_url or ends_at is not None):
            return None

        title = EMBED_TITLE
        if reward:
            title = f"{title}: {_escape(reward)}"
        title = _clamp(title, EMBED_TITLE_LIMIT)
        description = _escape(text)
        if utf16_length(description) > EMBED_DESCRIPTION_LIMIT:
            return None
        # (name, value, inline) of each field.
        fields: list[tuple[str, str, bool]] = []
        if game:
            fields.append(("Game", _clamp(_escape(game), EMBED_FIELD_LIMIT), True))
        if campaign:
            fields.append(
                ("Campaign", _clamp(_escape(campaign), EMBED_FIELD_LIMIT), True)
            )
        if ends_at is not None:
            fields.append(
                ("Campaign ends", f"<t:{ends_at}:f> (<t:{ends_at}:R>)", False)
            )
        embed: dict[str, Any] = {"title": title, "color": EMBED_COLOR}
        if description:
            embed["description"] = description
        if image_url:
            embed["thumbnail"] = {"url": image_url}
        if fields:
            embed["fields"] = [
                {"name": name, "value": value, **({"inline": True} if inline else {})}
                for name, value, inline in fields
            ]
        size = utf16_length(title) + utf16_length(description)
        size += sum(
            utf16_length(name) + utf16_length(value) for name, value, _ in fields
        )
        if size > EMBED_TOTAL_LIMIT:
            return None
        return {
            "username": USERNAME,
            "avatar_url": AVATAR_URL,
            "allowed_mentions": {"parse": []},
            "embeds": [embed],
        }

    @staticmethod
    def _format_contents(message: str) -> list[str]:
        """Wrap the message in a code fence, split so each post fits the limit.

        The fence is computed once from the whole message so every chunk uses
        the same fence and no chunk can be broken by backticks in the content.
        """
        longest_run = max(map(len, re.findall("`+", message)), default=0)
        multiline = "\n" in message
        fence_length = max(3 if multiline else 1, longest_run + 1)
        if 2 * fence_length + 2 > DISCORD_CONTENT_LIMIT // 2:
            # A fence long enough to escape this message would leave little or
            # no room for the message in each post, spraying it over many
            # near-empty posts: replace the backticks with a look-alike instead.
            message = message.replace("`", BACKTICK_LOOKALIKE)
            longest_run = 0
            fence_length = 3 if multiline else 1

        fence = "`" * fence_length
        if multiline:
            opening, closing = f"{fence}\n", f"\n{fence}"
        elif longest_run:
            opening, closing = f"{fence} ", f" {fence}"
        else:
            opening, closing = "`", "`"
        limit = DISCORD_CONTENT_LIMIT - len(opening) - len(closing)
        chunks = split_message_lines(
            message,
            limit,
            notification_prefix(),
            max_pieces=MAX_NOTIFICATION_PARTS,
            # Inline code must stay on one line; a code block takes a new one.
            notice_separator="\n" if multiline else " ",
        )
        return [f"{opening}{chunk}{closing}" for chunk in chunks]


def _is_repeat(state: _WebhookState, key: str, now: float) -> bool:
    """Return True for a key seen within the window, refreshing it.

    Call with _STATES_LOCK held.
    """
    _prune_recent(state, now)
    if key not in state.recent:
        return False
    state.recent[key] = now + REPEAT_WINDOW
    return True


def _remember(state: _WebhookState, key: str, now: float) -> None:
    """Record a key that is being sent. Call with _STATES_LOCK held."""
    _prune_recent(state, now)
    state.recent[key] = now + REPEAT_WINDOW
    while len(state.recent) > REPEAT_KEYS_LIMIT:
        del state.recent[min(state.recent, key=state.recent.__getitem__)]


def _prune_recent(state: _WebhookState, now: float) -> None:
    for key in [key for key, expiry in state.recent.items() if expiry <= now]:
        del state.recent[key]


def _log_repeat(event: Events) -> None:
    logger.debug(f"Dropped a repeated Discord notification ({event}).")


def _digest(value: object) -> str:
    """Return a SHA-256 hex digest, so no second copy of a secret is kept."""
    text = value if isinstance(value, str) else repr(value)
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def _escape(text: str) -> str:
    return _MARKDOWN.sub(lambda match: "\\" + match.group(0), text)


def _clamp(text: str, limit: int) -> str:
    """Shorten escaped text to ``limit`` UTF-16 units, never splitting an escape."""
    if utf16_length(text) <= limit:
        return text
    pieces: Sequence[str] = re.findall(r"\\.|.", text, flags=re.DOTALL)
    kept = []
    used = 0
    for piece in pieces:
        width = utf16_length(piece)
        if used + width > limit - 1:
            break
        kept.append(piece)
        used += width
    return "".join(kept) + "…"


def _single_line(value: object) -> str:
    """Return an untrusted name with its whitespace collapsed, or ''."""
    return " ".join(value.split()) if isinstance(value, str) else ""


def _safe_image_url(value: object) -> str | None:
    """Keep an image only as a short absolute https URL."""
    if not isinstance(value, str) or not value:
        return None
    if len(value) > IMAGE_URL_LIMIT or _UNSAFE_URL.search(value):
        return None
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    if parts.scheme.lower() != "https" or not parts.hostname:
        return None
    return value


def _epoch(value: object) -> int | None:
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        value = value.replace(tzinfo=timezone.utc)
    try:
        return int(value.timestamp())
    except (OverflowError, OSError, ValueError):
        return None


def _without_wait(webhook_url: str) -> str:
    """Drop any ``wait`` query parameter so ``params`` can set it.

    requests appends ``params`` to an existing query string instead of
    replacing keys, which would leave a configured ``wait=false`` in place.
    A value that is not a string is returned unchanged, so requests reports
    it as an invalid URL.
    """
    if not isinstance(webhook_url, str):
        return webhook_url
    base, _, query = webhook_url.partition("?")
    kept = [item for item in query.split("&") if item and item.split("=")[0] != "wait"]
    return f"{base}?{'&'.join(kept)}" if kept else base
