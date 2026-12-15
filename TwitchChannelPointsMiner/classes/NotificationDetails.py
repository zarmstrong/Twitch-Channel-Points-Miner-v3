"""Reward details that ride along with a notification.

A log call adds them as the ``notification_details`` extra. The notification
handler passes them only to notifiers that ask for them (``accepts_details``),
so every other notifier and every log output sees the plain message. The JSON
log formatter writes only ``JSON_LOG_FIELDS``, so they never reach a log file.
"""

from datetime import datetime, timezone
from typing import Any, TypedDict


class NotificationDetails(TypedDict, total=False):
    """What a reward notification can show besides its text.

    Every key is optional. ``ends_at`` is the campaign's end, an aware UTC
    datetime.
    """

    reward: str
    image_url: str
    game: str
    campaign: str
    ends_at: datetime


def drop_claim_details(
    drop: Any,
    campaign: Any = None,
    campaign_name: Any = None,
    game_name: Any = None,
) -> NotificationDetails:
    """Return the details of a claimed Drop, keeping only usable values.

    Reads ``drop.benefit`` (or ``drop.name``), ``drop.item_art_url``,
    ``campaign.name``, ``campaign.game`` and ``campaign.end_at``; ``campaign_name`` and ``game_name`` override the
    campaign's own. A naive end time is taken as UTC. Never raises: a value
    that can't be read is left out.
    """
    details: NotificationDetails = {}
    try:
        reward = _text(getattr(drop, "benefit", None)) or _text(
            getattr(drop, "name", None)
        )
        if reward:
            details["reward"] = reward
        image_url = _text(getattr(drop, "item_art_url", None))
        if image_url:
            details["image_url"] = image_url
        game = _text(game_name) or _game_name(getattr(campaign, "game", None))
        if game:
            details["game"] = game
        name = _text(campaign_name) or _text(getattr(campaign, "name", None))
        if name:
            details["campaign"] = name
        # Only the campaign's own end: a drop's end_at can be an earlier
        # window (a repeating quest reward's, say), and a claim made without
        # the campaign (from the inventory, a quest's claim pass) shows none.
        ends_at = _utc(getattr(campaign, "end_at", None))
        if ends_at is not None:
            details["ends_at"] = ends_at
    except Exception:
        # Details are decoration: a notification goes out without them.
        pass
    return details


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _game_name(game: Any) -> str:
    if not isinstance(game, dict):
        return ""
    return _text(game.get("displayName")) or _text(game.get("name"))


def _utc(value: Any) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)
