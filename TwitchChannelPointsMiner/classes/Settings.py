from enum import Enum, auto
from threading import Lock
from typing import TYPE_CHECKING, ClassVar

if TYPE_CHECKING:
    # entities/Streamer.py and logger.py import this module.
    from TwitchChannelPointsMiner.classes.entities.Streamer import StreamerSettings
    from TwitchChannelPointsMiner.logger import LoggerSettings

ANALYTICS_FILE_MUTEX = Lock()
# Held while drops_by_category.json is replaced, and while it is read by code
# that doesn't hold the miner's drops_report_file_lock (the dashboard,
# History, the miner's own lookups of captured drops):
# on Windows, replacing a file another handle has open fails.  Innermost:
# nothing else is taken while it is held.
DROPS_FILE_MUTEX = Lock()
# Held while now_watching.json is replaced, and while the dashboard reads it,
# for the same Windows reason. Innermost too. The miner's writers of the file
# take the Twitch instance's now_watching_file_lock first; the dashboard has
# no Twitch instance, so this lock is module-level.
NOW_WATCHING_FILE_MUTEX = Lock()


class Priority(Enum):
    ORDER = auto()
    STREAK = auto()
    FAVORITE = auto()
    DROPS = auto()
    SUBSCRIBED = auto()
    POINTS_ASCENDING = auto()
    POINTS_DESCENDING = auto()


class StreamerSource(Enum):
    STREAMERS = auto()
    FOLLOWERS = auto()
    CATEGORIES = auto()
    BADGES = auto()
    WILDCARD_CATEGORIES = auto()


class FollowersOrder(Enum):
    ASC = auto()
    DESC = auto()

    def __str__(self):
        return self.name


class CategorySort(str, Enum):
    ORDER = "ORDER"
    VIEWERS_DESC = "VIEWERS_DESC"
    VIEWERS_ASC = "VIEWERS_ASC"
    STARTED_AT_DESC = "STARTED_AT_DESC"
    STARTED_AT_ASC = "STARTED_AT_ASC"
    RANDOM = "RANDOM"

    def __str__(self):
        return self.value


class CategoryCampaignOrder(str, Enum):
    ORDER = "ORDER"
    EXPIRATION = "EXPIRATION"

    def __str__(self):
        return self.value


# Empty object shared between class
class Settings(object):
    # Hidden from mypy only: it reports a slot that is also a ClassVar at
    # every class-level read and write. At runtime the slots are unchanged,
    # and each still leaves a member_descriptor on the class until assigned.
    if not TYPE_CHECKING:
        __slots__ = [
            "streamer_settings",
            "enable_analytics",
            "disable_ssl_cert_verification",
            "disable_at_in_nickname",
            "track_category_streamer_points",
        ]
    # Assigned on the class by the miner.
    streamer_settings: ClassVar["StreamerSettings"]
    enable_analytics: ClassVar[bool]
    disable_ssl_cert_verification: ClassVar[bool]
    disable_at_in_nickname: ClassVar[bool]
    track_category_streamer_points: ClassVar[bool]
    # Not slots, and declared without a value: unset until the miner assigns
    # them, so a read before then raises AttributeError.
    latest_release_version: ClassVar[str | None]
    update_instructions: ClassVar[str | None]
    # Set on the class by the runner and the miner; read by other modules.
    # Declared without a value, so they stay unset until then.
    config_path: ClassVar[str]
    # Deliberately not a slot: a slot would leave a member_descriptor on the
    # class and make mypy flag each class-level read. Unset until the miner
    # assigns it, so a read before then raises AttributeError.
    logger: ClassVar["LoggerSettings"]
    # Set only when analytics are on.
    analytics_path: ClassVar[str]


class Events(Enum):
    UPDATE_AVAILABLE = auto()
    DAILY_REPORT = auto()
    STREAMER_ONLINE = auto()
    STREAMER_OFFLINE = auto()
    GAIN_FOR_RAID = auto()
    GAIN_FOR_CLAIM = auto()
    GAIN_FOR_WATCH = auto()
    GAIN_FOR_WATCH_STREAK = auto()
    # A pending watch streak was given up on without Twitch confirming it.
    WATCH_STREAK_FAILED = auto()
    BET_WIN = auto()
    BET_LOSE = auto()
    BET_REFUND = auto()
    BET_FILTERS = auto()
    BET_GENERAL = auto()
    BET_FAILED = auto()
    BET_START = auto()
    BONUS_CLAIM = auto()
    MOMENT_CLAIM = auto()
    JOIN_RAID = auto()
    DROP_CLAIM = auto()
    DROP_STATUS = auto()
    DROP_LINK_REQUIRED = auto()
    # No Drops campaign has anything left to earn by watching (Twitch.py).
    DROPS_EXHAUSTED = auto()
    CHAT_MENTION = auto()
    GIFTED_SUB = auto()
    CONFIGURATION = auto()
    # Accepted minute-watched posts earned no WATCH points (Twitch.py).
    WATCH_NOT_CREDITED = auto()
    # The "Watching for points" status line; console and file logs only,
    # never sent to notifiers.
    WATCH_STATUS = auto()

    def __str__(self):
        return self.name

    @classmethod
    def get(cls, key):
        return getattr(cls, str(key)) if str(key) in dir(cls) else None
