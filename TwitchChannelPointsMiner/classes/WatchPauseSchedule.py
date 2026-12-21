"""A daily window in which the minute watcher sends no watch events.

``MINE_CONFIG["watch_pause_schedule"]`` sets it, for example
``{"start": "01:00", "end": "07:00", "time_zone": "Europe/Berlin"}``. The
window may cross midnight; without ``time_zone`` it follows the machine's
local time. Bonus claims, predictions and Drop claims run on their own
threads and keep running while it is paused.
"""

import logging
import re
from collections.abc import Mapping
from datetime import datetime, time, timezone, tzinfo
from typing import Any, Optional

logger = logging.getLogger(__name__)

_CLOCK = re.compile(r"(\d{1,2}):(\d{2})")


def _parse_clock(value: Any) -> Optional[time]:
    if not isinstance(value, str):
        return None
    match = _CLOCK.fullmatch(value.strip())
    if match is None:
        return None
    hour, minute = int(match.group(1)), int(match.group(2))
    if hour > 23 or minute > 59:
        return None
    return time(hour, minute)


def _parse_zone(value: Any) -> tuple[Optional[tzinfo], bool]:
    """The zone `value` names, and whether it could be used: None with True
    is the machine's local time (no zone given)."""
    if value is None:
        return None, True
    if not isinstance(value, str) or not value.strip():
        return None, False
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(value.strip()), True
    except Exception:
        return None, False


class WatchPauseSchedule:
    """When the minute watcher pauses: from ``start`` (included) to ``end``
    (excluded), every day, in ``zone`` (None: the machine's local time)."""

    __slots__ = ("start", "end", "zone", "zone_name")

    def __init__(
        self,
        start: time,
        end: time,
        zone: Optional[tzinfo] = None,
        zone_name: Optional[str] = None,
    ):
        self.start = start
        self.end = end
        self.zone = zone
        self.zone_name = zone_name

    @classmethod
    def from_config(cls, value: Any) -> Optional["WatchPauseSchedule"]:
        """The schedule a config value sets, or None for no pause. A value
        that can't be read is logged and gives no pause: the miner keeps
        watching around the clock, as without the option."""
        if value is None:
            return None
        if not isinstance(value, Mapping):
            logger.error(
                "watch_pause_schedule must be None or a dict with 'start' and "
                "'end' (HH:MM); watching without a pause"
            )
            return None
        start = _parse_clock(value.get("start"))
        end = _parse_clock(value.get("end"))
        if start is None or end is None:
            logger.error(
                "watch_pause_schedule needs 'start' and 'end' as HH:MM "
                "(00:00 to 23:59); watching without a pause"
            )
            return None
        if start == end:
            logger.error(
                "watch_pause_schedule 'start' and 'end' are the same time; "
                "watching without a pause"
            )
            return None
        zone_name = value.get("time_zone")
        zone, usable = _parse_zone(zone_name)
        if not usable:
            logger.error(
                f"watch_pause_schedule time_zone {zone_name!r} is not a known "
                "IANA time zone (on Windows, install the tzdata package); "
                "watching without a pause"
            )
            return None
        return cls(
            start,
            end,
            zone,
            zone_name.strip() if isinstance(zone_name, str) and zone else None,
        )

    def local_time(self, now: Optional[datetime] = None) -> time:
        """The time of day `now` (an aware datetime, the current time if
        None) is in the schedule's zone."""
        now = now or datetime.now(timezone.utc)
        local = now.astimezone(self.zone) if self.zone else now.astimezone()
        return local.time().replace(second=0, microsecond=0, tzinfo=None)

    def paused(self, now: Optional[datetime] = None) -> bool:
        """Whether `now` is inside the window. A window whose end is before
        its start crosses midnight."""
        clock = self.local_time(now)
        if self.start < self.end:
            return self.start <= clock < self.end
        return clock >= self.start or clock < self.end

    def describe(self) -> str:
        zone = self.zone_name or "local time"
        return f"{self.start:%H:%M}-{self.end:%H:%M} ({zone})"
