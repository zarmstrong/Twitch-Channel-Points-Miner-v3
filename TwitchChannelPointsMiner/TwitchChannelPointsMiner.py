# -*- coding: utf-8 -*-

import contextlib
import copy
import json
import logging
import math
import os
import random
import re
import signal
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import cast

from TwitchChannelPointsMiner import __version__
from TwitchChannelPointsMiner.classes.Chat import ChatPresence, ThreadChat
from TwitchChannelPointsMiner.classes.CopyOnWriteList import CopyOnWriteList
from TwitchChannelPointsMiner.classes.DropBadgeCatalog import DropBadgeCatalog
from TwitchChannelPointsMiner.classes.entities.Bet import BetSettings
from TwitchChannelPointsMiner.classes.entities.Campaign import (
    CampaignChannelScope,
    campaign_channel_scope,
)
from TwitchChannelPointsMiner.classes.entities.Drop import utc_now
from TwitchChannelPointsMiner.classes.entities.PubsubTopic import PubsubTopic
from TwitchChannelPointsMiner.classes.entities.Streamer import (
    Streamer,
    StreamerSettings,
    discovery_sources,
    stop_retired_chat,
)
from TwitchChannelPointsMiner.classes.Exceptions import (
    CategoryLookupFailedException,
    StreamerDoesNotExistException,
    WrongCookiesException,
)
from TwitchChannelPointsMiner.classes.gql.Errors import RetryError
from TwitchChannelPointsMiner.classes.gql.Integration import GQLFactory
from TwitchChannelPointsMiner.classes.Settings import (
    CategoryCampaignOrder,
    Events,
    FollowersOrder,
    Priority,
    Settings,
    StreamerSource,
)
from TwitchChannelPointsMiner.classes.Twitch import (
    FINISHED_DROP_EVIDENCE_SYNC_WAIT_SECONDS,
    Twitch,
)
from TwitchChannelPointsMiner.classes.TwitchWebSocket import TwitchWebSocket
from TwitchChannelPointsMiner.classes.WatchPauseSchedule import WatchPauseSchedule
from TwitchChannelPointsMiner.classes.WebSocketsPool import WebSocketsPool
from TwitchChannelPointsMiner.constants import (
    GITHUB_REPOSITORY_URL,
    PUSH_TRANSPORT_DEFAULT,
    PUSH_TRANSPORTS,
    WATCH_EVENT_TRANSPORT_DEFAULT,
    WATCH_EVENT_TRANSPORTS,
    WATCH_STREAK_MAX_MINUTES_DEFAULT,
    WATCH_STREAK_MAX_MINUTES_MAX,
    WATCH_STREAK_MAX_MINUTES_MIN,
    WATCH_STREAK_RETRY_ROUNDS_DEFAULT,
    WATCH_STREAK_RETRY_ROUNDS_MAX,
    WATCH_STREAK_RETRY_ROUNDS_MIN,
)
from TwitchChannelPointsMiner.data_migration import (
    DataMigrationError,
    migrate_analytics_directory,
)
from TwitchChannelPointsMiner.FinishedDropsState import (
    read_finished_drops,
    save_finished_drops,
)
from TwitchChannelPointsMiner.history import journal as history_journal
from TwitchChannelPointsMiner.logger import (
    ANDROID_LOGIN_COLOR,
    LoggerSettings,
    LoggingFormat,
    configure_loggers,
)
from TwitchChannelPointsMiner.utils import (
    AttemptStrategy,
    _millify,
    at_least_one_value_in_settings_is,
    check_versions,
    get_user_agent,
    internet_connection_available,
    is_newer_version,
    set_default_settings,
)
from TwitchChannelPointsMiner.WatchStreakCache import WatchStreakCache

# Suppress:
#   - chardet.charsetprober - [feed]
#   - chardet.charsetprober - [get_confidence]
#   - requests - [Starting new HTTPS connection (1)]
#   - Flask (werkzeug) logs
#   - irc.client - [process_data]
#   - irc.client - [_dispatcher]
#   - irc.client - [_handle_message]
logging.getLogger("chardet.charsetprober").setLevel(logging.ERROR)
logging.getLogger("requests").setLevel(logging.ERROR)
logging.getLogger("werkzeug").setLevel(logging.ERROR)
logging.getLogger("irc.client").setLevel(logging.ERROR)
logging.getLogger("websocket").setLevel(logging.ERROR)

logger = logging.getLogger(__name__)


def _migrate_analytics_data(path):
    try:
        return migrate_analytics_directory(path)
    except (DataMigrationError, OSError) as error:
        raise RuntimeError(
            f"Unable to migrate analytics data in {path}: {error}"
        ) from error


def _normalize_streams_watched(streams_watched):
    if type(streams_watched) is int and streams_watched in (1, 2):
        return streams_watched

    logger.error("streams_watched must be either 1 or 2; using the default value 2")
    return 2


def _normalize_streamer_source_priority(source_priority):
    defaults = [
        StreamerSource.STREAMERS,
        StreamerSource.FOLLOWERS,
        StreamerSource.CATEGORIES,
        StreamerSource.BADGES,
        StreamerSource.WILDCARD_CATEGORIES,
    ]
    if not isinstance(source_priority, (list, tuple)):
        logger.error(
            "streamer_source_priority must be a list of StreamerSource values; "
            "using the default order"
        )
        return defaults

    normalized = []
    for source in source_priority:
        if isinstance(source, StreamerSource) and source not in normalized:
            normalized.append(source)
    for source in defaults:
        if source not in normalized:
            normalized.append(source)
    return normalized


def _normalize_badge_drop_streamer_limit(limit):
    if type(limit) is int and limit in (1, 2):
        return limit
    logger.error(
        "badge_drop_streamer_limit must be either 1 or 2; using the default value 1"
    )
    return 1


def _normalize_drop_progress_stall_minutes(minutes):
    if (
        isinstance(minutes, (int, float))
        and not isinstance(minutes, bool)
        and math.isfinite(minutes)
        and (minutes == 0 or minutes >= 5)
    ):
        return float(minutes)
    logger.error(
        "drop_progress_stall_minutes must be 0 or at least 5; "
        "using the default value 10"
    )
    return 10.0


def _normalize_drop_pick_stickiness_minutes(minutes):
    if (
        isinstance(minutes, (int, float))
        and not isinstance(minutes, bool)
        and math.isfinite(minutes)
        and minutes >= 0
    ):
        return float(minutes)
    logger.error(
        "drop_pick_stickiness_minutes must be a non-negative number; "
        "using the default value 15"
    )
    return 15.0


def _normalize_watch_status_interval_minutes(minutes):
    if (
        isinstance(minutes, (int, float))
        and not isinstance(minutes, bool)
        and math.isfinite(minutes)
        and minutes >= 0
    ):
        return float(minutes)
    logger.error(
        "watch_status_interval_minutes must be a non-negative number; "
        "using the default value 15"
    )
    return 15.0


def _normalize_watch_streak_max_minutes(minutes):
    if isinstance(minutes, int) and not isinstance(minutes, bool):
        # An int too large for a float would overflow below; any int past
        # either bound clamps to it the same way.
        minutes = min(
            max(minutes, WATCH_STREAK_MAX_MINUTES_MIN - 1),
            WATCH_STREAK_MAX_MINUTES_MAX + 1,
        )
    if (
        not isinstance(minutes, (int, float))
        or isinstance(minutes, bool)
        or not math.isfinite(minutes)
    ):
        logger.error(
            "watch_streak_max_minutes must be a number of minutes; "
            f"using the default value {WATCH_STREAK_MAX_MINUTES_DEFAULT}"
        )
        return float(WATCH_STREAK_MAX_MINUTES_DEFAULT)
    clamped = min(
        max(float(minutes), WATCH_STREAK_MAX_MINUTES_MIN),
        WATCH_STREAK_MAX_MINUTES_MAX,
    )
    if clamped != minutes:
        logger.warning(
            f"watch_streak_max_minutes must be between "
            f"{WATCH_STREAK_MAX_MINUTES_MIN} and {WATCH_STREAK_MAX_MINUTES_MAX}; "
            f"using {clamped:g}"
        )
    return clamped


def _normalize_watch_streak_retry_rounds(rounds):
    if (
        type(rounds) is int
        and WATCH_STREAK_RETRY_ROUNDS_MIN <= rounds <= WATCH_STREAK_RETRY_ROUNDS_MAX
    ):
        return rounds
    logger.error(
        "watch_streak_retry_rounds must be a whole number between "
        f"{WATCH_STREAK_RETRY_ROUNDS_MIN} and {WATCH_STREAK_RETRY_ROUNDS_MAX}; "
        f"using the default value {WATCH_STREAK_RETRY_ROUNDS_DEFAULT}"
    )
    return WATCH_STREAK_RETRY_ROUNDS_DEFAULT


def _normalize_watch_event_transport(transport):
    if isinstance(transport, str):
        normalized = transport.strip().lower()
        if normalized in WATCH_EVENT_TRANSPORTS:
            return normalized
    logger.error(
        "watch_event_transport must be "
        + " or ".join(f'"{name}"' for name in WATCH_EVENT_TRANSPORTS)
        + f'; using the default value "{WATCH_EVENT_TRANSPORT_DEFAULT}"'
    )
    return WATCH_EVENT_TRANSPORT_DEFAULT


def _normalize_push_transport(transport):
    if isinstance(transport, str):
        normalized = transport.strip().lower()
        if normalized in PUSH_TRANSPORTS:
            return normalized
    logger.error(
        "push_transport must be "
        + " or ".join(f'"{name}"' for name in PUSH_TRANSPORTS)
        + f'; using the default value "{PUSH_TRANSPORT_DEFAULT}"'
    )
    return PUSH_TRANSPORT_DEFAULT


def _normalize_wildcard_category_positive_int(value, name, default):
    if type(value) is int and not isinstance(value, bool) and value > 0:
        return value
    logger.error(
        f"{name} must be a positive integer; using the default value {default}"
    )
    return default


def _wildcard_discovery_scope(wildcard_categories, wildcard_quests):
    """What a discovery's wildcard pass looks at: None when it is off,
    "all" with wildcard_categories, "quests" with wildcard_quests alone (the
    categories of quests outside `categories`)."""
    if wildcard_categories is True:
        return "all"
    if wildcard_quests is True:
        return "quests"
    return None


def _normalize_update_check_interval(interval):
    if isinstance(interval, bool) or not isinstance(interval, (int, float)):
        raise TypeError("update_check_interval_hours must be a whole number of hours")
    if math.isinf(interval) and interval > 0:
        return math.inf
    if not math.isfinite(interval) or interval < 3 or int(interval) != interval:
        raise ValueError(
            "update_check_interval_hours must be a whole number from 3 to infinity"
        )
    return int(interval)


def _followers_get_watch_streaks(miner):
    # Decides only watch streaks for followed channels not in STREAMERS:
    # MINE_CONFIG["followers"] decides whether followed channels load at
    # all (and is what the Config tab's Followed channels switch shows).
    # MINE_CONFIG["followers_watch_streak"] decides when it is set.
    setting = getattr(miner, "followers_watch_streak", None)
    if setting is not None:
        return setting is True
    # Without it, the older rule applies, so a config the migration
    # couldn't update keeps its streaks: they stay on when
    # streamer_source_priority isn't configured (the default order
    # includes FOLLOWERS) or when the configured list still names
    # FOLLOWERS. The normalized streamer_source_priority always contains
    # every source, so it can't be used to detect a removal.
    configured = getattr(miner, "configured_source_priority", None)
    if not configured:
        return True
    return StreamerSource.FOLLOWERS in configured


def _followed_watch_streak(miner):
    """The watch streak setting startup gives a followed channel that isn't
    in STREAMERS."""
    if _followers_get_watch_streaks(miner) is False:
        return False
    defaults = getattr(Settings, "streamer_settings", None)
    return getattr(defaults, "watch_streak", True)


def _configured_watch_streak(configured):
    """The watch streak setting startup gives a STREAMERS entry."""
    settings = getattr(configured, "settings", None)
    watch_streak = getattr(settings, "watch_streak", None)
    if watch_streak is not None:
        return watch_streak
    defaults = getattr(Settings, "streamer_settings", None)
    return getattr(defaults, "watch_streak", True)


def _set_watch_streak(streamer, watch_streak):
    """Change one tracked streamer's watch streak setting.

    A channel kept from STREAMERS can share its StreamerSettings object with
    other entries there, so it gets its own copy first.
    """
    settings = getattr(streamer, "settings", None)
    if settings is None:
        return
    current = getattr(settings, "watch_streak", None)
    # With its type: the streak checks read it with `is True`, so 1 isn't on.
    if type(current) is type(watch_streak) and current == watch_streak:
        return
    settings = copy.deepcopy(settings)
    settings.watch_streak = watch_streak
    streamer.settings = settings


# Per thread: the miners whose config_reload_lock the thread holds through
# _config_reload_locked, each with the chats to retire once it is released.
_chat_retirement_scopes = threading.local()


@contextlib.contextmanager
def _config_reload_locked(miner):
    """Hold the miner's config_reload_lock, and retire the chats of the
    streamers retired under it (_retire_chat_after_unlock) once it is
    released.

    Streamer.retire_chat waits up to 5 s for each live chat to stop, and
    shutdown, scheduled category refreshes and other reloads wait for the
    lock. A retired streamer is out of the lists by then, and its chat's
    `retired` flag, set under the lock when its chat is queued, keeps an
    online/offline update still in flight from joining it again; one that
    joined it before is stopped by the retirement. Module-level, so the
    reload tests that call these methods on a SimpleNamespace miner reach it
    too.
    """
    scopes = getattr(_chat_retirement_scopes, "scopes", None)
    if scopes is None:
        scopes = _chat_retirement_scopes.scopes = []
    # Reentrant (end() as a signal handler, a refresh inside a reload): the
    # outermost hold retires them, once the lock is free.
    outermost = all(owner is not miner for owner, _ in scopes)
    retiring: list[ThreadChat] = []
    if outermost:
        scopes.append((miner, retiring))
    try:
        with miner.config_reload_lock:
            yield
    finally:
        if outermost:
            for index, (owner, _) in enumerate(scopes):
                if owner is miner:
                    del scopes[index]
                    break
            _retire_deferred_chats(miner, retiring)


def _ws_pool(miner: "TwitchChannelPointsMiner") -> WebSocketsPool:
    """The miner's ws_pool, for the code that runs only once run() has set
    it (see the note at its __init__ assignment). Reads it once, as the
    inline cast it replaces did. Module-level, so the tests that call these
    methods on a SimpleNamespace miner reach it too (the annotation is for
    mypy only; nothing checks it at runtime)."""
    return cast(WebSocketsPool, miner.ws_pool)


def _known_balance(streamer):
    """The streamer's balance, None while none is known. Until one is (its
    load failed, or Twitch answered without one), channel_points is only the
    default 0 (#632)."""
    known = getattr(streamer, "starting_balance", 0) is not None
    return streamer.channel_points if known else None


def _streamer_to_mine(streamer):
    """The Streamer object given in STREAMERS, or a new one like it when that
    was loaded before (it has its channel ID): its balance and stream are from
    then, and so is what a request still out for it brings. (A PubSub message
    goes to the object tracked when it is handled.)"""
    if not streamer.channel_id:
        return streamer
    return Streamer(streamer.username, settings=streamer.settings)


def _session_baseline(streamer):
    """The balance a channel's gains count from: the first one known, so a
    payout or a spend right after it counts. None while none is; the session
    report then looks again."""
    return getattr(streamer, "starting_balance", streamer.channel_points)


def _finish_loading_streamer(miner, streamer):
    """The loading steps of a STREAMERS, category or badge Drop channel once
    it is tracked: its daily-report baseline and PubSub subscriptions. Each
    is a no-op where already done (submit() is idempotent per topic, the
    baseline is kept once set), so a retry runs them again (#607, #658).
    Module-level, so the tests that call _add_streamers on a SimpleNamespace
    miner reach it."""
    miner._record_daily_report_streamers([streamer])
    _ws_pool(miner).submit(PubsubTopic("video-playback-by-id", streamer=streamer))
    if streamer.settings.follow_raid is True:
        _ws_pool(miner).submit(PubsubTopic("raid", streamer=streamer))
    if streamer.settings.make_predictions is True:
        _ws_pool(miner).submit(PubsubTopic("predictions-channel-v1", streamer=streamer))
    if streamer.settings.claim_moments is True:
        _ws_pool(miner).submit(
            PubsubTopic("community-moments-channel-v1", streamer=streamer)
        )
    if streamer.settings.community_goals is True:
        _ws_pool(miner).submit(
            PubsubTopic("community-points-channel-v1", streamer=streamer)
        )
    miner._TwitchChannelPointsMiner__subscribe_user_drop_events()


def _retire_chat_after_unlock(miner, streamer):
    """Retire a streamer's chat, after config_reload_lock is released when
    this thread holds it through _config_reload_locked (now otherwise).

    The chat is marked retired at once and the chat object itself is queued,
    not the streamer: a streamer added back before the queue runs gets a new
    chat, which this retirement must not stop."""
    for owner, retiring in getattr(_chat_retirement_scopes, "scopes", None) or ():
        if owner is miner:
            irc_chat = streamer.mark_chat_retired()
            if irc_chat is None:
                return
            retiring.append(irc_chat)
            # Also noted on the miner, under the lock, until it has stopped,
            # so shutdown, which takes its snapshot under the lock, stops
            # every chat a reload has not finished stopping.
            pending = getattr(miner, "chats_to_retire", None)
            if pending is None:
                pending = miner.chats_to_retire = []
            pending.append(irc_chat)
            return
    streamer.retire_chat()


def _pending_chat_retirements(miner):
    """The chats still waiting to stop, also those being stopped now; read
    under config_reload_lock."""
    return list(getattr(miner, "chats_to_retire", None) or ())


def _chat_retirement_pending(miner, irc_chat):
    return any(irc_chat is pending for pending in _pending_chat_retirements(miner))


def _finish_chat_retirement(miner, irc_chat):
    """Drop a chat that has stopped from the pending ones; under
    config_reload_lock."""
    pending = getattr(miner, "chats_to_retire", None)
    if pending:
        pending[:] = [chat for chat in pending if chat is not irc_chat]


def _stop_pending_chat(miner, irc_chat, timeout=5):
    """Stop and wait for a queued chat, then drop it from the pending ones.
    Shutdown and the reload that queued it may both stop it: ThreadChat.stop
    acts once and joining twice is harmless."""
    try:
        stop_retired_chat(irc_chat, timeout=timeout)
    except Exception as error:
        # Already out of the lists: the other chats still stop.
        logger.warning(
            f"Unable to leave the chat of {getattr(irc_chat, 'channel', None)}: "
            f"{error}",
            extra={"emoji": ":warning:"},
        )
    finally:
        # A chat still running after the bounded join (or a failed stop)
        # stays pending, so shutdown stops and waits for it again.
        is_alive = getattr(irc_chat, "is_alive", None)
        if not (callable(is_alive) and is_alive()):
            lock = getattr(miner, "config_reload_lock", None)
            with lock if lock is not None else contextlib.nullcontext():
                _finish_chat_retirement(miner, irc_chat)


def _retire_deferred_chats(miner, retiring):
    for irc_chat in retiring:
        with miner.config_reload_lock:
            # Shutdown already stopped it and waited for it.
            if not _chat_retirement_pending(miner, irc_chat):
                continue
        _stop_pending_chat(miner, irc_chat)


def _exit_after_crash():
    # The traceback was already logged, so don't let Python print it again.
    lingering = [
        thread
        for thread in threading.enumerate()
        if thread is not threading.current_thread()
        and not thread.daemon
        and thread.is_alive()
    ]
    if lingering and threading.current_thread() is threading.main_thread():
        # Interpreter shutdown joins non-daemon threads without a timeout, so
        # a worker that outlived its bounded join would keep the process up.
        logger.warning(
            "Forcing exit; threads still running: "
            + ", ".join(thread.name for thread in lingering)
        )
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(1)
    # Off the main thread (the Windows shell runs the miner in one), os._exit
    # would kill the whole app; just end this thread.
    raise SystemExit(1) from None


def _is_running_in_container():
    return Path("/.dockerenv").exists() or Path("/run/.containerenv").exists()


def _unique_streamer_names(streamer_names):
    return list(dict.fromkeys(streamer_names))


def _drop_progress_report_entries(original, current):
    if original is None:
        return []

    entries = []
    for tracking_key, payload in current.items():
        previous = original.get(tracking_key, {})
        current_minutes = payload.get("current_minutes_watched", 0) or 0
        previous_minutes = previous.get("current_minutes_watched", 0) or 0
        current_status = payload.get("status") or "in_progress"
        previous_status = previous.get("status") or "in_progress"
        if current_minutes == previous_minutes and current_status == previous_status:
            continue
        if (
            current_status == "captured"
            and current_minutes == 0
            and previous_minutes == 0
        ):
            continue

        entry = payload.copy()
        entry["minutes_gained"] = max(current_minutes - previous_minutes, 0)
        entries.append(entry)

    return sorted(
        entries,
        key=lambda entry: (
            str(entry.get("category") or ""),
            str(entry.get("campaign") or ""),
            str(entry.get("item_name") or ""),
        ),
    )


def _capture_drop_progress_baseline(twitch, progress_scraped=False):
    if progress_scraped is False:
        return None
    return twitch.drop_report_snapshot()


DAILY_REPORT_STATE_VERSION = 1
# Saved drop progress older than this is not restored after a restart: it was
# reported long ago, and restoring it would carry it across every restart.
DAILY_REPORT_DROP_RETENTION = timedelta(days=7)
# Consecutive category refreshes a category may stay unevaluated (its lookup
# kept failing) before it is treated as evaluated: a lookup that never
# recovers, such as an expired token, must not keep stale streamers forever
# or hold wildcard discovery off indefinitely.
CATEGORY_LOOKUP_FAILURE_LIMIT = 3
# The same bound for badge Drop games. Badge checks run every 5 minutes, so
# this keeps a failing game's channels for about an hour rather than ten
# minutes, which would retire a channel still earning a Drop during a brief
# outage.
BADGE_LOOKUP_FAILURE_LIMIT = 12
# How often the main loop, waiting for its next pass, asks whether a reward
# campaign has called for a category refresh meanwhile.
MAIN_LOOP_REWARD_CHECK_SECONDS = 5


def _load_daily_report_state(path):
    try:
        with open(path, "r", encoding="utf-8") as state_file:
            payload = json.load(state_file)
        if (
            not isinstance(payload, dict)
            or payload.get("version") != DAILY_REPORT_STATE_VERSION
            or not isinstance(payload.get("streamers"), dict)
            or any(
                payload.get(key) is not None and not isinstance(payload.get(key), dict)
                for key in (
                    "drop_progress",
                    "drop_progress_latest",
                    "retired_streamers",
                )
            )
        ):
            raise ValueError("unsupported or malformed state")
        last_report = payload.get("last_report_date")
        return {
            "date": date.fromisoformat(last_report) if last_report else None,
            "streamers": {
                str(username): int(points)
                for username, points in payload["streamers"].items()
            },
            "drop_progress": payload.get("drop_progress"),
            # Both are absent from state written before restarts were handled.
            "drop_progress_latest": payload.get("drop_progress_latest"),
            "retired_streamers": {
                str(username): int(points)
                for username, points in (payload.get("retired_streamers") or {}).items()
            },
        }
    except FileNotFoundError:
        return None
    except (OSError, TypeError, ValueError, json.JSONDecodeError) as error:
        logger.warning(
            f"Unable to read daily-report state from {path}; starting fresh: {error}"
        )
        return None


def _save_daily_report_state(
    path,
    report_date,
    streamers,
    drop_progress,
    drop_progress_latest=None,
    retired_streamers=None,
    warn=True,
):
    target = Path(path)
    payload = {
        "version": DAILY_REPORT_STATE_VERSION,
        "last_report_date": report_date.isoformat() if report_date else None,
        "streamers": streamers,
        "drop_progress": drop_progress,
        "drop_progress_latest": drop_progress_latest,
        "retired_streamers": retired_streamers or {},
    }
    temporary = None
    try:
        # Inside the try: this now also runs on background threads (streamers
        # added or retired mid-day), where an uncaught OSError would kill them.
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as state_file:
            temporary = state_file.name
            json.dump(payload, state_file, indent=2, sort_keys=True)
            state_file.flush()
            os.fsync(state_file.fileno())
        os.replace(temporary, target)
        return True
    except (OSError, TypeError, ValueError) as error:
        if warn:
            logger.warning(f"Unable to save daily-report state to {target}: {error}")
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass
        return False


def _recent_drop_progress(snapshot, now=None):
    """Return the entries of a saved drop snapshot recorded within the retention."""
    if not isinstance(snapshot, dict):
        return {}
    now = time.time() if now is None else now
    cutoff_ms = (now - DAILY_REPORT_DROP_RETENTION.total_seconds()) * 1000
    return {
        tracking_key: payload
        for tracking_key, payload in snapshot.items()
        if isinstance(payload, dict)
        and isinstance(payload.get("x"), (int, float))
        and not isinstance(payload.get("x"), bool)
        and payload["x"] >= cutoff_ms
    }


class TwitchChannelPointsMiner:
    __slots__ = [
        "username",
        "workers_stopping",
        "workers_stopped",
        "category_lookup_failure_streaks",
        "twitch",
        "claim_drops_startup",
        "enable_analytics",
        "disable_ssl_cert_verification",
        "disable_at_in_nickname",
        "streams_watched",
        "streamer_source_priority",
        "configured_source_priority",
        "priority",
        "streamers",
        "events_predictions",
        "minute_watcher_thread",
        "sync_campaigns_thread",
        "ws_pool",
        "session_id",
        "running",
        "start_datetime",
        "original_streamers",
        "original_drop_progress",
        "logs_file",
        "queue_listener",
        "config_reload_lock",
        "drop_badge_catalog",
        "drop_badge_catalog_thread",
        "drop_badge_catalog_stop_event",
        "badge_check_lock",
        "badge_check_thread",
        "badge_check_threads",
        "badge_check_threads_lock",
        "chats_to_retire",
        "auto_mine_badge_drops",
        "badge_inventory_state",
        "badge_inventory_state_logged_at",
        "badge_drop_streamer_limit",
        "badge_drop_category_chat",
        "badge_drop_category_sort",
        "badge_drop_blacklist",
        "wildcard_categories",
        "wildcard_category_limit",
        "wildcard_category_streamer_limit",
        "wildcard_category_pin_active",
        "wildcard_quests",
        "wildcard_discovery_scope",
        "categories_enabled",
        "followers_enabled",
        "followers_watch_streak",
        "followed_usernames",
        "followers_generation",
        "watch_streak_cache",
        "daily_report_date",
        "daily_report_streamers",
        "daily_report_drop_progress",
        "daily_report_drop_progress_latest",
        "daily_report_retired_streamers",
        "daily_report_lock",
        "daily_report_state_dirty",
        "daily_report_save_failing",
        "daily_report_balances_loaded",
        "history_streamers_loaded",
        "daily_report_in_progress",
        "daily_report_state_path",
        "finished_drops_state_path",
        "finished_drops_save_failing",
        "finished_drops_save_blocked",
        "finished_drops_migration_unsaved",
        "finished_drops_save_lock",
        "finished_drops_saver",
        "finished_drops_saver_lock",
        "finished_drops_wake",
        "finished_drops_saver_stopped",
        "update_check_enabled",
        "update_check_interval_seconds",
        "next_update_check_at",
    ]

    def __init__(
        self,
        username: str,
        claim_drops_startup: bool = False,
        enable_analytics: bool = False,
        disable_ssl_cert_verification: bool = False,
        disable_at_in_nickname: bool = False,
        # Global logging settings.
        priority: list = [Priority.STREAK, Priority.DROPS, Priority.ORDER],
        # This settings will be global shared trought Settings class
        logger_settings: LoggerSettings = LoggerSettings(),
        # Default values for all streamers
        streamer_settings: StreamerSettings = StreamerSettings(),
        streams_watched: int = 2,
        gql: AttemptStrategy | GQLFactory | None = None,
        streamer_source_priority: list | tuple = (
            StreamerSource.STREAMERS,
            StreamerSource.FOLLOWERS,
            StreamerSource.CATEGORIES,
            StreamerSource.BADGES,
            StreamerSource.WILDCARD_CATEGORIES,
        ),
        update_check: bool = True,
        update_check_interval_hours: int | float = 24,
        # Log in as Twitch's Android app instead of the TV app: Twitch only
        # returns the full Drops dashboard and campaign details to it (#229).
        android_login: bool = False,
    ):

        # Fixes TypeError: 'NoneType' object is not subscriptable
        if not username or username == "your-twitch-username":
            logger.error(
                "Please set your Twitch username (the first argument to "
                "TwitchChannelPointsMiner, or the username setting in "
                "config.py when using the runner) and try again."
            )
            logger.error("No username, exiting...")
            sys.exit(0)
        if (
            not isinstance(username, str)
            or re.fullmatch(r"[A-Za-z0-9_]{1,25}", username) is None
        ):
            raise ValueError(
                "username must contain only letters, numbers, or underscores "
                "and be between 1 and 25 characters"
            )

        # This disables certificate verification and allows the connection to proceed, but also makes it vulnerable to man-in-the-middle (MITM) attacks.
        Settings.disable_ssl_cert_verification = disable_ssl_cert_verification

        Settings.disable_at_in_nickname = disable_at_in_nickname

        self.streams_watched = _normalize_streams_watched(streams_watched)
        self.configured_source_priority = (
            list(streamer_source_priority)
            if isinstance(streamer_source_priority, (list, tuple))
            else None
        )
        self.streamer_source_priority = _normalize_streamer_source_priority(
            streamer_source_priority
        )
        if not isinstance(update_check, bool):
            raise TypeError("update_check must be a boolean")
        if not isinstance(android_login, bool):
            raise TypeError("android_login must be a boolean")
        update_check_interval_hours = _normalize_update_check_interval(
            update_check_interval_hours
        )
        self.update_check_enabled = update_check
        self.update_check_interval_seconds = update_check_interval_hours * 60 * 60
        self.next_update_check_at = None
        Settings.latest_release_version = None
        Settings.update_instructions = None

        import socket

        def is_connected():
            try:
                # resolve the IP address of the Twitch.tv domain name
                socket.gethostbyname("twitch.tv")
                return True
            except OSError:
                pass
            return False

        # check for Twitch.tv connectivity every 5 seconds
        error_printed = False
        while not is_connected():
            if not error_printed:
                logger.error("Waiting for Twitch.tv connectivity...")
                error_printed = True
            time.sleep(5)

        # Analytics switch
        Settings.enable_analytics = enable_analytics

        if enable_analytics is True:
            Settings.analytics_path = os.path.join(
                Path().absolute(), "analytics", username
            )
            Path(Settings.analytics_path).mkdir(parents=True, exist_ok=True)
            _migrate_analytics_data(Settings.analytics_path)

        self.username = username
        self.category_lookup_failure_streaks: dict[str, dict[str, int]] = {}

        # Set as global config
        Settings.logger = logger_settings

        # Init as default all the missing values
        streamer_settings.default()
        # Never None here: default() just gave it BetSettings() if it was.
        cast(BetSettings, streamer_settings.bet).default()
        Settings.streamer_settings = streamer_settings

        # user_agent = get_user_agent("FIREFOX")
        user_agent = get_user_agent("CHROME")
        if gql is None:
            gql_factory = GQLFactory()
        elif isinstance(gql, AttemptStrategy):
            gql_factory = GQLFactory(attempt_strategy=gql)
        elif isinstance(gql, GQLFactory):
            gql_factory = gql
        else:
            raise ValueError("gql must be None, AttemptStrategy, or GQLFactory")
        self.twitch = Twitch(
            self.username,
            user_agent,
            gql_factory=gql_factory,
            android_login=android_login,
        )

        self.claim_drops_startup = claim_drops_startup
        self.priority = priority if isinstance(priority, list) else [priority]

        # Shared by reference with worker threads that read them without a
        # lock while retirement and reloads change them; see CopyOnWriteList.
        self.streamers: CopyOnWriteList = CopyOnWriteList()
        self.events_predictions: dict = {}
        self.minute_watcher_thread: threading.Thread | None = None
        self.sync_campaigns_thread: threading.Thread | None = None
        # None until run() creates it, never reset. The methods that run
        # only after that (run()'s loop, and what reloads call once
        # runner.py saw it set or after a ws_pool is None check) read it
        # through _ws_pool().
        self.ws_pool: WebSocketsPool | None = None

        self.session_id = str(uuid.uuid4())
        self.running = False
        # Set when a thread starts stopping the workers, and when it is done.
        self.workers_stopping = threading.Event()
        self.workers_stopped = threading.Event()
        self.start_datetime: datetime | None = None
        self.original_streamers = CopyOnWriteList()
        self.original_drop_progress = None
        # Reentrant: end() can run as a signal handler on the main thread while
        # that thread already holds it (e.g. mid category refresh).
        self.config_reload_lock = threading.RLock()
        self.drop_badge_catalog: DropBadgeCatalog | None = None
        self.drop_badge_catalog_thread: threading.Thread | None = None
        self.drop_badge_catalog_stop_event = threading.Event()
        # One badge Drop check at a time: the catalog thread's and the one a
        # config reload starts when it turns Badge campaigns on.
        self.badge_check_lock = threading.Lock()
        # The latest check a reload started, and every one that may still
        # run, for shutdown to wait for. The list is changed under
        # badge_check_threads_lock, a leaf lock.
        self.badge_check_thread: threading.Thread | None = None
        self.badge_check_threads: list[threading.Thread] = []
        self.badge_check_threads_lock = threading.Lock()
        # Chats of streamers retired under config_reload_lock, marked retired
        # and kept here until they have stopped once it is released
        # (_retire_chat_after_unlock); under that lock.
        self.chats_to_retire: list[ThreadChat] = []
        self.auto_mine_badge_drops = False
        self.badge_inventory_state: str | None = None
        self.badge_inventory_state_logged_at: float | None = None
        self.badge_drop_streamer_limit = 1
        self.badge_drop_category_chat = None
        self.badge_drop_category_sort = "VIEWERS_DESC"
        self.badge_drop_blacklist: set[str] = set()
        self.wildcard_categories = False
        self.wildcard_category_limit = 10
        self.wildcard_category_streamer_limit = 1
        self.wildcard_category_pin_active = True
        # MINE_CONFIG["wildcard_quests"]: run the wildcard pass for the
        # categories of quests outside `categories` even with
        # wildcard_categories off (see _wildcard_pass_on).
        self.wildcard_quests = False
        # What the latest discovery's wildcard pass looked at: None (it was
        # off), "all" (wildcard_categories) or "quests" (wildcard_quests
        # alone). A refresh that narrows "all" to "quests" retires the
        # wildcard channels even when its pass stands down, and records
        # "quests" only when its wildcard reconcile left no category
        # unevaluated; until then the scope stays "all", so the next
        # refresh narrows again.
        self.wildcard_discovery_scope = None
        self.categories_enabled = True
        self.followers_enabled = False
        # None: MINE_CONFIG has no followers_watch_streak, so the configured
        # streamer_source_priority decides (see _followers_source_enabled).
        self.followers_watch_streak: bool | None = None
        # The followed channels loaded at startup or by the latest reload of
        # MINE_CONFIG["followers"], also those in STREAMERS (built as
        # configured streamers, without from_followers).
        self.followed_usernames: frozenset[str] = frozenset()
        # Counts the Followers switch changes a reload applied, so a reload
        # that loads followed channels without the lock sees another one
        # turned the switch since.
        self.followers_generation = 0

        if not hasattr(Settings, "config_path"):
            Settings.config_path = os.path.abspath(
                os.environ.get(
                    "TCPM_CONFIG_DIR", os.path.join(Path().absolute(), "config")
                )
            )

        self.logs_file, self.queue_listener = configure_loggers(
            self.username, logger_settings
        )
        watch_streak_cache_path = os.path.join(
            Path().absolute(),
            "logs",
            ".state",
            f"watch_streak_cache.{self.username.lower()}.json",
        )
        self.watch_streak_cache = WatchStreakCache.load(
            watch_streak_cache_path, self.username
        )
        self.daily_report_state_path = os.path.join(
            Path().absolute(),
            "logs",
            ".state",
            f"daily_report.{self.username.lower()}.json",
        )
        daily_report_state = _load_daily_report_state(self.daily_report_state_path)
        self.daily_report_date = (
            daily_report_state["date"] if daily_report_state is not None else None
        )
        self.daily_report_streamers = (
            daily_report_state["streamers"] if daily_report_state is not None else {}
        )
        self.daily_report_drop_progress = (
            daily_report_state["drop_progress"]
            if daily_report_state is not None
            else None
        )
        # The report's baseline, under the keys the restored rows get (see
        # restore_drop_report_state), so the two still match drop for drop.
        if isinstance(self.daily_report_drop_progress, dict):
            self.daily_report_drop_progress = self.twitch.rekey_drop_report_snapshot(
                self.daily_report_drop_progress
            )
        self.daily_report_drop_progress_latest = _recent_drop_progress(
            daily_report_state["drop_progress_latest"]
            if daily_report_state is not None
            else None
        )
        # Last known balance of channels not tracked right now: retired ones,
        # and at exit every channel, which the next session takes back if it
        # tracks it again. The report counts these only when not tracked.
        self.daily_report_retired_streamers = (
            daily_report_state["retired_streamers"]
            if daily_report_state is not None
            else {}
        )
        # Reentrant: end() saves this state as a signal handler on the main
        # thread, which may already hold it mid-report.
        self.daily_report_lock = threading.RLock()
        self.daily_report_state_dirty = False
        self.daily_report_save_failing = False
        # Streamers hold 0 points until run() loads them; an exit before then
        # must not record those as their final balances.
        self.daily_report_balances_loaded = False
        # The streamers have loaded: History may import their analytics JSON.
        self.history_streamers_loaded = False
        # The thread sending a report, if any.
        self.daily_report_in_progress: int | None = None
        # Drop progress lives in memory, so put back what was recorded since
        # the last report before run() scrapes the inventory and captures the
        # session baseline; otherwise a restart loses it from the next report.
        if self._daily_report_enabled():
            self.twitch.restore_drop_report_state(
                self.daily_report_drop_progress_latest
            )
        # Its captured rows say which drops are finished, with the daily
        # report off too: all of them, past the report's 7 days, as each is
        # kept until its own drop ends (and saved to the file below).
        if daily_report_state is not None:
            for snapshot in (
                daily_report_state["drop_progress"],
                daily_report_state["drop_progress_latest"],
            ):
                self.twitch.restore_captured_drops(snapshot)
        # The drops finished in earlier sessions, whatever the logger
        # settings: Twitch can stop listing a campaign once its last reward
        # is claimed while channels still advertise it, which would make it
        # look unwatched (#470).
        self.finished_drops_state_path = os.path.join(
            Path().absolute(),
            "logs",
            ".state",
            f"finished_drops.{self.username.lower()}.json",
        )
        self.finished_drops_save_lock = threading.RLock()
        loaded = read_finished_drops(self.finished_drops_state_path)
        # A file that exists but can't be read now (locked by another
        # program, say) isn't replaced until a read succeeds: every save
        # retries it first (see save_finished_drops). Already warned.
        self.finished_drops_save_blocked = not loaded.writable
        self.finished_drops_save_failing = not loaded.writable
        # Expired or malformed entries left out: rewritten without them.
        self.twitch.restore_finished_drops(
            loaded.drops,
            changed=loaded.stale,
            evidence=loaded.evidence,
            repeats=loaded.repeats,
        )
        # The gist-match evidence of the captured rows restored above (#479).
        self.sync_finished_drop_evidence()
        # A drop recorded finished is saved at once, by a thread started on
        # the first one, rather than at the main loop's next pass: a crash or
        # a restart in between would lose it, and Twitch may no longer list
        # its campaign. The main loop's pass retries a failed save.
        self.finished_drops_saver: threading.Thread | None = None
        # Reentrant, like the save lock: end() can run as a signal handler on
        # a thread interrupted while holding either.
        self.finished_drops_saver_lock = threading.RLock()
        self.finished_drops_wake = threading.Event()
        # A plain flag, not an Event: shutdown sets it, possibly as a signal
        # handler on a thread interrupted inside an Event's own lock.
        self.finished_drops_saver_stopped = False
        self.twitch.finished_drops_listener = self._finished_drops_changed
        # Now, before run() rewrites the daily-report state without the rows
        # past its 7 days: the captured ones above may be the only copy, so
        # that state isn't written until they are saved (see
        # __save_daily_report_state).
        self.finished_drops_migration_unsaved = (
            self.twitch.finished_drops_to_save() is not None
        )
        self.save_finished_drops()

        logger.info(f"Twitch Channel Points Miner - {__version__}")
        logger.info(GITHUB_REPOSITORY_URL)
        if android_login:
            # Logged here, not where android_login is read: until
            # configure_loggers runs, messages have no handler and are lost.
            logger.info(
                "Using the Android app login (android_login=True)",
                extra={"emoji": ":iphone:", "default_color": ANDROID_LOGIN_COLOR},
            )
        self.__check_for_update()

        self._register_signal_handlers()

    def _register_signal_handlers(self):
        """Install SIGINT/SIGSEGV/SIGTERM handlers so Ctrl+C (or an external
        termination signal) triggers a graceful shutdown via self.end().

        signal.signal() raises ValueError outside the main thread of the
        main interpreter - e.g. the Windows desktop shell runs the miner on
        a background thread so pywebview's blocking loop can own the main
        thread. There's simply no signal to catch in that case (window-close
        handling there is done separately, via pywebview's own close event),
        so this is a no-op instead of crashing.
        """
        if threading.current_thread() is not threading.main_thread():
            return
        for sign in [signal.SIGINT, signal.SIGSEGV, signal.SIGTERM]:
            signal.signal(sign, self.end)

    def analytics(
        self,
        host: str = "127.0.0.1",
        port: int = 5000,
        refresh: int = 5,
        days_ago: int = 7,
        password: str | None = None,
        log_poll_interval: int = 5,
        trust_proxy_auth: bool = False,
        allowed_hosts: list | None = None,
        history_retention_days: int = 730,
        history_import_analytics: bool = True,
    ):
        # Analytics switch
        if Settings.enable_analytics is True:
            try:
                from TwitchChannelPointsMiner.history import start_history

                start_history(
                    retention_days=history_retention_days,
                    import_analytics=history_import_analytics,
                )
            except Exception:
                logger.warning(
                    "Unable to start the optional History tab", exc_info=True
                )

            from TwitchChannelPointsMiner.classes.AnalyticsServer import AnalyticsServer

            days_ago = days_ago if days_ago <= 365 * 15 else 365 * 15
            http_server = AnalyticsServer(
                host=host,
                port=port,
                refresh=refresh,
                days_ago=days_ago,
                username=self.username,
                password=password,
                log_poll_interval=log_poll_interval,
                logs_file=self.logs_file,
                trust_proxy_auth=trust_proxy_auth,
                allowed_hosts=allowed_hosts,
                on_restart=lambda: self.twitch.restart_requested.set(),
            )
            http_server.daemon = True
            http_server.name = "Analytics Thread"
            http_server.start()
        else:
            logger.error("Can't start analytics(), please set enable_analytics=True")

    def mine(
        self,
        streamers: list = [],
        blacklist: list = [],
        followers: bool = False,
        followers_order: FollowersOrder = FollowersOrder.ASC,
        categories: list = [],
        category_drops_enabled: bool = True,
        category_limit: int = 30,
        category_sort="VIEWERS_DESC",
        category_campaign_order: CategoryCampaignOrder = (CategoryCampaignOrder.ORDER),
        category_chat=None,
        category_log_level: int = logging.INFO,
        drop_item_art: bool = False,
        print_open_drop_campaigns_on_load: bool = False,
        scrape_drop_progress_on_load: bool = False,
        log_drop_checks: bool = False,
        track_category_streamer_points: bool = False,
        category_refresh_interval_hours: float = 6,
        drop_progress_stall_minutes: float = 10,
        drop_pick_stickiness_minutes: float = 15,
        watch_status_interval_minutes: float = 15,
        category_drops_override_streamers: bool = False,
        drop_badge_catalog: bool = True,
        drop_badge_refresh_interval_hours: float = 1,
        auto_mine_badge_drops: bool = False,
        badge_drop_streamer_limit: int = 1,
        wildcard_categories: bool = False,
        wildcard_category_limit: int = 10,
        wildcard_category_streamer_limit: int = 1,
        wildcard_category_pin_active: bool = True,
        # Last, so existing positional calls keep their meaning.
        watch_streak_max_minutes: float = WATCH_STREAK_MAX_MINUTES_DEFAULT,
        streamers_enabled: bool = True,
        categories_enabled: bool = True,
        followers_watch_streak: bool | None = None,
        wildcard_quests: bool = False,
        watch_event_transport: str = WATCH_EVENT_TRANSPORT_DEFAULT,
        watch_pause_schedule: dict | None = None,
        push_transport: str = PUSH_TRANSPORT_DEFAULT,
        watch_streak_retry_rounds: int = WATCH_STREAK_RETRY_ROUNDS_DEFAULT,
    ):
        # run() refuses to start a second session on a running instance;
        # that refusal must not stop the session that is already running.
        already_running = self.running
        try:
            self.run(
                streamers=streamers,
                blacklist=blacklist,
                followers=followers,
                followers_order=followers_order,
                categories=categories,
                category_drops_enabled=category_drops_enabled,
                category_limit=category_limit,
                category_sort=category_sort,
                category_campaign_order=category_campaign_order,
                category_chat=category_chat,
                category_log_level=category_log_level,
                drop_item_art=drop_item_art,
                print_open_drop_campaigns_on_load=print_open_drop_campaigns_on_load,
                scrape_drop_progress_on_load=scrape_drop_progress_on_load,
                log_drop_checks=log_drop_checks,
                track_category_streamer_points=track_category_streamer_points,
                category_refresh_interval_hours=category_refresh_interval_hours,
                drop_progress_stall_minutes=drop_progress_stall_minutes,
                drop_pick_stickiness_minutes=drop_pick_stickiness_minutes,
                watch_status_interval_minutes=watch_status_interval_minutes,
                watch_streak_max_minutes=watch_streak_max_minutes,
                category_drops_override_streamers=category_drops_override_streamers,
                drop_badge_catalog=drop_badge_catalog,
                drop_badge_refresh_interval_hours=drop_badge_refresh_interval_hours,
                auto_mine_badge_drops=auto_mine_badge_drops,
                badge_drop_streamer_limit=badge_drop_streamer_limit,
                wildcard_categories=wildcard_categories,
                wildcard_category_limit=wildcard_category_limit,
                wildcard_category_streamer_limit=wildcard_category_streamer_limit,
                wildcard_category_pin_active=wildcard_category_pin_active,
                streamers_enabled=streamers_enabled,
                categories_enabled=categories_enabled,
                followers_watch_streak=followers_watch_streak,
                wildcard_quests=wildcard_quests,
                watch_event_transport=watch_event_transport,
                watch_pause_schedule=watch_pause_schedule,
                push_transport=push_transport,
                watch_streak_retry_rounds=watch_streak_retry_rounds,
            )
        except Exception as error:
            # Without this, the worker threads (which are not daemons) kept the
            # process alive after the main loop died, so it looked healthy and
            # a container restart policy never recovered it. Stop them and
            # exit non-zero instead.
            # Mark the miner stopped first so a signal arriving mid-shutdown
            # makes end() a no-op instead of exiting 0 over this failure.
            self.running = self.twitch.running = False
            login_failed = isinstance(error, WrongCookiesException)
            if login_failed:
                # A login failure already logged its cause; a traceback and
                # "unexpected" would only hide it.
                message = (
                    f"The miner stopped because it couldn't log in: {error}. "
                    "Fix the problem and start it again."
                )
            else:
                message = (
                    f"The miner stopped because of an unexpected error: {error!r}. "
                    "Shutting down so it can be restarted."
                )
            logger.error(
                message,
                exc_info=not login_failed,
                extra={
                    "emoji": ":warning:",
                    "event": Events.CONFIGURATION,
                    "force_alert": True,
                },
            )
            try:
                self.__stop_workers()
            finally:
                # Flush the alert above even if stopping a worker failed.
                self.queue_listener.stop()
                _exit_after_crash()
        else:
            # run() also returns when Twitch stops the miner without asking
            # for a restart (e.g. the cached login can't be cleared). Stop the
            # workers then, or the non-daemon workers keep the process alive
            # with nothing running, and it never exits for a restart policy
            # to act on. A requested restart replaces the process, and end()
            # has already stopped them.
            restart_requested = getattr(self.twitch, "restart_requested", None)
            restarting = restart_requested is not None and restart_requested.is_set()
            if not already_running and self.running and not restarting:
                self.__stop_workers()
            elif not already_running and not restarting:
                # Another thread (the desktop app's window) is stopping the
                # workers: return once it is done, so cleanup after mine()
                # (ending History's journal run) never comes before it.
                stopping = getattr(self, "workers_stopping", None)
                stopped = getattr(self, "workers_stopped", None)
                if stopping is not None and stopping.is_set() and stopped is not None:
                    if not stopped.wait(timeout=600):
                        logger.warning("Stopping the miner is taking over 10 minutes")

    def run(
        self,
        streamers: list = [],
        blacklist: list = [],
        followers: bool = False,
        followers_order: FollowersOrder = FollowersOrder.ASC,
        categories: list = [],
        category_drops_enabled: bool = True,
        category_limit: int = 30,
        category_sort="VIEWERS_DESC",
        category_campaign_order: CategoryCampaignOrder = (CategoryCampaignOrder.ORDER),
        category_chat=None,
        category_log_level: int = logging.INFO,
        drop_item_art: bool = False,
        print_open_drop_campaigns_on_load: bool = False,
        scrape_drop_progress_on_load: bool = False,
        log_drop_checks: bool = False,
        track_category_streamer_points: bool = False,
        category_refresh_interval_hours: float = 6,
        drop_progress_stall_minutes: float = 10,
        drop_pick_stickiness_minutes: float = 15,
        watch_status_interval_minutes: float = 15,
        category_drops_override_streamers: bool = False,
        drop_badge_catalog: bool = True,
        drop_badge_refresh_interval_hours: float = 1,
        auto_mine_badge_drops: bool = False,
        badge_drop_streamer_limit: int = 1,
        wildcard_categories: bool = False,
        wildcard_category_limit: int = 10,
        wildcard_category_streamer_limit: int = 1,
        wildcard_category_pin_active: bool = True,
        # Last, so existing positional calls keep their meaning.
        watch_streak_max_minutes: float = WATCH_STREAK_MAX_MINUTES_DEFAULT,
        streamers_enabled: bool = True,
        categories_enabled: bool = True,
        followers_watch_streak: bool | None = None,
        wildcard_quests: bool = False,
        watch_event_transport: str = WATCH_EVENT_TRANSPORT_DEFAULT,
        watch_pause_schedule: dict | None = None,
        push_transport: str = PUSH_TRANSPORT_DEFAULT,
        watch_streak_retry_rounds: int = WATCH_STREAK_RETRY_ROUNDS_DEFAULT,
    ):
        if self.running:
            logger.error("You can't start multiple sessions of this instance!")
        else:
            logger.info(
                f"Start session: '{self.session_id}'", extra={"emoji": ":bomb:"}
            )
            self.running = True
            self.start_datetime = datetime.now()

            self.twitch.login()
            restart_requested = getattr(self.twitch, "restart_requested", None)
            if restart_requested is not None and restart_requested.is_set():
                # Requested while the login waited for the user (for example
                # from the dashboard's Restart now): nothing has started yet,
                # so return and let the runner replace the process.
                return
            # Before the streamers load: checking them online already writes
            # History records.
            self.__start_history_journal()
            self.__list_history_streamers()
            self.twitch.track_drop_item_art = drop_item_art
            self.twitch.scrape_drop_progress_on_load = scrape_drop_progress_on_load
            self.twitch.log_drop_checks = log_drop_checks
            self.twitch.category_log_level = category_log_level
            drop_progress_stall_minutes = _normalize_drop_progress_stall_minutes(
                drop_progress_stall_minutes
            )
            drop_pick_stickiness_minutes = _normalize_drop_pick_stickiness_minutes(
                drop_pick_stickiness_minutes
            )
            watch_status_interval_minutes = _normalize_watch_status_interval_minutes(
                watch_status_interval_minutes
            )
            watch_streak_max_minutes = _normalize_watch_streak_max_minutes(
                watch_streak_max_minutes
            )
            watch_streak_retry_rounds = _normalize_watch_streak_retry_rounds(
                watch_streak_retry_rounds
            )
            watch_event_transport = _normalize_watch_event_transport(
                watch_event_transport
            )
            # Read once at startup; a value that can't be read is logged and
            # leaves the watcher running around the clock.
            pause_schedule = WatchPauseSchedule.from_config(watch_pause_schedule)
            # Before the streamers load: with "gql" their spade URLs aren't
            # scraped.
            self.twitch.watch_event_transport = watch_event_transport
            # Before the pool is made: it opens the sockets this names.
            self.twitch.push_transport = _normalize_push_transport(push_transport)
            Settings.track_category_streamer_points = track_category_streamer_points
            self.twitch.category_drops_override_streamers = (
                category_drops_override_streamers is True
            )
            # The Categories source's own switch: off works like an empty
            # MINE_CONFIG["categories"]. The list itself is kept, because the
            # config watcher updates it in place and a reload can turn the
            # source back on.
            configured_categories = categories
            self.categories_enabled = categories_enabled is True
            categories = self._enabled_categories(configured_categories)
            self.followers_watch_streak = (
                None
                if followers_watch_streak is None
                else followers_watch_streak is True
            )
            self.followers_enabled = followers is True
            self.twitch.resolve_category_game_slugs(categories)
            self.twitch.configured_category_slugs = self.twitch.get_category_slugs(
                categories
            )
            self.auto_mine_badge_drops = auto_mine_badge_drops is True
            self.badge_drop_streamer_limit = _normalize_badge_drop_streamer_limit(
                badge_drop_streamer_limit
            )
            self.badge_drop_category_chat = category_chat
            self.badge_drop_category_sort = category_sort
            self.badge_drop_blacklist = {
                str(username).lower().strip() for username in blacklist
            }
            self.wildcard_categories = wildcard_categories is True
            self.wildcard_quests = wildcard_quests is True
            self.wildcard_category_limit = _normalize_wildcard_category_positive_int(
                wildcard_category_limit, "wildcard_category_limit", 10
            )
            self.wildcard_category_streamer_limit = (
                _normalize_wildcard_category_positive_int(
                    wildcard_category_streamer_limit,
                    "wildcard_category_streamer_limit",
                    1,
                )
            )
            self.wildcard_category_pin_active = wildcard_category_pin_active is True

            drop_badge_refresh_seconds: float = 0
            if drop_badge_catalog is True:
                self.drop_badge_catalog = DropBadgeCatalog(
                    self.twitch.twitch_login, Settings.config_path
                )
                self.twitch.drop_badge_rewards = (
                    self.drop_badge_catalog.confirmed_badge_rewards()
                )
                drop_badge_refresh_seconds = (
                    max(float(drop_badge_refresh_interval_hours), 1) * 60 * 60
                    if drop_badge_refresh_interval_hours > 0
                    else 0
                )
                self.drop_badge_catalog_thread = threading.Thread(
                    target=self.__drop_badge_catalog_loop,
                    args=(drop_badge_refresh_seconds,),
                    name="Drop badge catalog",
                    daemon=True,
                )

            if print_open_drop_campaigns_on_load is True:
                self.twitch.log_open_drop_campaigns()

            if self.twitch.scrape_drop_progress_on_load is True:
                self.twitch.scrape_drop_progress_from_inventory(reason="run_load")

            if self.claim_drops_startup is True:
                self.twitch.claim_all_drops_from_inventory()

            self.original_drop_progress = _capture_drop_progress_baseline(
                self.twitch,
                progress_scraped=self.twitch.scrape_drop_progress_on_load is True,
            )

            streamers_name: list = []
            streamers_dict: dict = {}
            category_usernames = set()
            wildcard_category_usernames = set()
            follower_usernames = set()
            explicitly_configured_usernames = set()

            if streamers_enabled is not True:
                # The Explicit streamers source is off: STREAMERS stays in
                # config.py but isn't mined.
                if streamers:
                    logger.info(
                        f"Not mining the {len(streamers)} streamers in STREAMERS: "
                        "MINE_CONFIG['streamers_enabled'] is off",
                        extra={"emoji": ":pause_button:"},
                    )
                streamers = []
            if not self.categories_enabled and configured_categories:
                logger.info(
                    f"Not mining the {len(configured_categories)} categories in "
                    "MINE_CONFIG['categories']: "
                    "MINE_CONFIG['categories_enabled'] is off",
                    extra={"emoji": ":pause_button:"},
                )

            for streamer in streamers:
                username = (
                    streamer.username
                    if isinstance(streamer, Streamer)
                    else streamer.lower().strip()
                )
                if username not in blacklist:
                    streamers_name.append(username)
                    streamers_dict[username] = streamer
                    explicitly_configured_usernames.add(username)

            if followers is True:
                followers_array = self.twitch.get_followers(order=followers_order)
                logger.info(
                    f"Load {len(followers_array)} followers from your profile!",
                    extra={"emoji": ":clipboard:"},
                )
                for username in followers_array:
                    if username not in streamers_dict and username not in blacklist:
                        streamers_name.append(username)
                        streamers_dict[username] = username.lower().strip()
                        follower_usernames.add(username)
                # Followers aren't loaded again on reload, so a channel in
                # STREAMERS that is also followed stays mined as a followed
                # channel when STREAMERS stops listing it.
                self.followed_usernames = frozenset(
                    username.lower().strip()
                    for username in followers_array
                    if username not in blacklist
                )

            # Fetch the drops inventory once and share it between the
            # preferred and wildcard passes below (both would otherwise
            # independently fetch it via GraphQL when wildcard triggers this
            # cycle). Matches each function's own early return when
            # category_drops_enabled is False, so this never fetches
            # something neither pass would have needed.
            discovery_inventory = None
            if category_drops_enabled and (categories or self._wildcard_pass_on()):
                discovery_inventory = self.twitch.get_drops_inventory()

            eligible_categories = []
            all_category_usernames = []
            category_slugs_by_username: dict[str, set[str]] = {}
            # Nothing is tracked yet, so an unevaluated category only means
            # its discovery is skipped until the first refresh; the flag below
            # stands the wildcard pass down the way the refresh does instead
            # of repeating every campaign request only to fail again.
            discovery_unavailable = (
                discovery_inventory is not None
                and not Twitch.drops_inventory_loaded(discovery_inventory)
            )
            # Preferred categories left unevaluated (failed campaign or
            # live-channel lookups) keep the wildcard pass from running too.
            preferred_unevaluated_slugs = set()
            if categories:
                (
                    eligible_categories,
                    preferred_unevaluated_slugs,
                    campaign_lookup_failed,
                ) = self.__lookup_campaign_categories(
                    "configured",
                    lambda: self.twitch.filter_categories_with_active_drops(
                        categories,
                        order=category_campaign_order,
                        drops_enabled=category_drops_enabled,
                        inventory=discovery_inventory,
                    ),
                )
                if campaign_lookup_failed:
                    discovery_unavailable = True

                if categories and eligible_categories == []:
                    # Keep the causes apart in the log: a failed inventory
                    # load or campaign lookup is a transient outage, not
                    # evidence that no campaign is running (same distinction
                    # the refresh makes).
                    if not Twitch.drops_inventory_loaded(discovery_inventory):
                        logger.log(
                            category_log_level,
                            "Skipping category stream discovery: drops inventory unavailable",
                            extra={"emoji": ":pause_button:", "category_log": True},
                        )
                    elif campaign_lookup_failed:
                        logger.log(
                            category_log_level,
                            "Skipping category stream discovery: drop campaign lookup failed",
                            extra={"emoji": ":pause_button:", "category_log": True},
                        )
                    else:
                        logger.log(
                            category_log_level,
                            "Skipping category stream discovery: no configured categories have active incomplete campaigns",
                            extra={"emoji": ":sleeping:", "category_log": True},
                        )

                (
                    all_category_usernames,
                    failed_category_slugs,
                    discovered_slugs_by_username,
                ) = self.__discover_live_category_streamers(
                    eligible_categories,
                    drops_enabled=category_drops_enabled,
                    limit=category_limit,
                    sort_by=category_sort,
                    tracking=False,
                )
                preferred_unevaluated_slugs |= failed_category_slugs
                for username, slugs in discovered_slugs_by_username.items():
                    category_slugs_by_username.setdefault(username, set()).update(slugs)

                for username in all_category_usernames:
                    category_usernames.add(username)
                    if username not in streamers_dict and username not in blacklist:
                        streamers_name.append(username)
                        streamers_dict[username] = username.lower().strip()

            # Fall back to every other category with an active incomplete
            # drop campaign once the preferred pass leaves capacity idle --
            # not only when no preferred category has an active campaign at
            # all, but also when one does but yielded no live channel this
            # cycle (e.g. the only eligible category has zero live streamers
            # right now). This is its own opt-in, lowest-default-priority
            # StreamerSource tier -- see streamer_source_priority -- not a
            # silent extension of CATEGORIES. With wildcard_quests alone it
            # looks only in the categories of quests outside `categories`.
            if (
                self._wildcard_pass_on()
                and not all_category_usernames
                and not discovery_unavailable
                and not preferred_unevaluated_slugs
            ):
                wildcard_eligible_categories, _, _ = self.__lookup_campaign_categories(
                    "wildcard",
                    lambda: self.twitch.get_wildcard_categories_with_active_drops(
                        exclude_category_slugs=self.twitch.get_category_slugs(
                            categories
                        ),
                        drops_enabled=category_drops_enabled,
                        limit=self.wildcard_category_limit,
                        pinned_category_slugs=set(),
                        pin_active=self.wildcard_category_pin_active,
                        inventory=discovery_inventory,
                        refresh_external_catalog=True,
                        quests_only=self._wildcard_quests_only(),
                    ),
                )
                (
                    all_wildcard_category_usernames,
                    _,
                    discovered_slugs_by_username,
                ) = self.__discover_live_category_streamers(
                    wildcard_eligible_categories,
                    drops_enabled=category_drops_enabled,
                    limit=self.wildcard_category_streamer_limit,
                    sort_by=category_sort,
                    tracking=False,
                )
                for username, slugs in discovered_slugs_by_username.items():
                    category_slugs_by_username.setdefault(username, set()).update(slugs)

                for username in all_wildcard_category_usernames:
                    wildcard_category_usernames.add(username)
                    if username not in streamers_dict and username not in blacklist:
                        streamers_name.append(username)
                        streamers_dict[username] = username.lower().strip()
            self.wildcard_discovery_scope = _wildcard_discovery_scope(
                self.wildcard_categories, getattr(self, "wildcard_quests", False)
            )

            streamers_name = _unique_streamer_names(streamers_name)
            logger.info(
                f"Loading data for {len(streamers_name)} streamers. Please wait...",
                extra={"emoji": ":nerd_face:"},
            )

            def build_streamer(username):
                time.sleep(random.uniform(0.15, 0.35))
                is_follower_streamer = username in follower_usernames
                is_wildcard_category_streamer = (
                    username in wildcard_category_usernames
                    and username not in explicitly_configured_usernames
                    and is_follower_streamer is False
                )
                is_category_streamer = (
                    username in category_usernames
                    and username not in explicitly_configured_usernames
                    and is_follower_streamer is False
                ) or is_wildcard_category_streamer
                streamer = (
                    _streamer_to_mine(streamers_dict[username])
                    if isinstance(streamers_dict[username], Streamer) is True
                    else Streamer(
                        username,
                        settings=(
                            StreamerSettings(chat=category_chat, watch_streak=False)
                            if is_category_streamer is True
                            and category_chat is not None
                            else (
                                StreamerSettings(watch_streak=False)
                                if is_category_streamer is True
                                else None
                            )
                        ),
                        from_followers=is_follower_streamer,
                        from_category=is_category_streamer,
                        from_wildcard_category=is_wildcard_category_streamer,
                        explicitly_configured=(
                            username in explicitly_configured_usernames
                        ),
                        discovery_category_slugs=(
                            category_slugs_by_username.get(username)
                            if is_category_streamer is True
                            else None
                        ),
                    )
                )
                streamer.explicitly_configured = (
                    username in explicitly_configured_usernames
                )
                streamer.watch_streak_cache = self.watch_streak_cache
                streamer.channel_id = self.twitch.get_channel_id(username)
                streamer.settings = set_default_settings(
                    streamer.settings, Settings.streamer_settings
                )
                streamer.settings.bet = set_default_settings(
                    streamer.settings.bet, Settings.streamer_settings.bet
                )
                if (
                    streamer.explicitly_configured is False
                    and streamer.from_followers is True
                    and self._followers_source_enabled() is False
                ):
                    # Watch streaks are only for explicitly configured streamers
                    # and followed channels while the Followed channels source
                    # is enabled - discovered category/wildcard/badge streamers
                    # are created with watch_streak=False at their build sites.
                    streamer.settings.watch_streak = False
                if streamer.settings.chat != ChatPresence.NEVER:
                    streamer.irc_chat = ThreadChat(
                        self.username,
                        self.twitch.twitch_login.get_auth_token(),
                        streamer.username,
                    )
                return streamer

            loaded_streamers = [None] * len(streamers_name)
            workers = min(10, len(streamers_name))
            if workers:
                with ThreadPoolExecutor(
                    max_workers=workers, thread_name_prefix="Streamer bootstrap"
                ) as executor:
                    futures = {
                        executor.submit(build_streamer, username): (index, username)
                        for index, username in enumerate(streamers_name)
                    }
                    for future in as_completed(futures):
                        index, username = futures[future]
                        try:
                            loaded_streamers[index] = future.result()
                        except StreamerDoesNotExistException:
                            logger.info(
                                f"Streamer {username} does not exist",
                                extra={"emoji": ":cry:"},
                            )
                        except RetryError as error:
                            logger.warning(
                                f"Failed to load streamer {username}, retrying once: {error}"
                            )
                            try:
                                loaded_streamers[index] = build_streamer(username)
                            except StreamerDoesNotExistException:
                                logger.info(
                                    f"Streamer {username} does not exist",
                                    extra={"emoji": ":cry:"},
                                )
                            except RetryError as retry_error:
                                logger.error(
                                    f"Failed to load streamer {username} after "
                                    f"retry: {retry_error}"
                                )
                            except Exception:
                                logger.error(
                                    f"Failed to load streamer {username}",
                                    exc_info=True,
                                )
                        except Exception:
                            logger.error(
                                f"Failed to load streamer {username}", exc_info=True
                            )

            # Refill the lists made in __init__ instead of replacing them, so
            # they stay CopyOnWriteLists for the whole run and anything that
            # already holds one sees the streamers.
            self.streamers[:] = [
                streamer for streamer in loaded_streamers if streamer is not None
            ]

            # Populate the streamers with default values.
            # 1. Load channel points and auto-claim bonus
            # 2. Check if streamers are online
            # 3. DEACTIVATED: Check if the user is a moderator. (was used before the 5th of April 2021 to deactivate predictions)
            invalid_streamers = self.twitch.initialize_streamers_context(self.streamers)
            if invalid_streamers:
                for streamer in self.streamers:
                    if streamer.username in invalid_streamers:
                        # It may already have been recorded live.
                        history_journal.JOURNAL.retire(streamer)
                self.streamers[:] = [
                    streamer
                    for streamer in self.streamers
                    if streamer.username not in invalid_streamers
                ]

            self.original_streamers[:] = [
                _session_baseline(streamer) for streamer in self.streamers
            ]
            # History may now import these streamers' analytics JSON.
            self.history_streamers_loaded = True
            if Settings.logger.daily_report is True and self.daily_report_date is None:
                self.daily_report_streamers = {
                    streamer.username: baseline
                    for streamer in self.streamers
                    if (baseline := _session_baseline(streamer)) is not None
                }
                self.daily_report_drop_progress = self.twitch.drop_report_snapshot()
                self.daily_report_drop_progress_latest = self.daily_report_drop_progress
                self.daily_report_retired_streamers = {}
                report_now = datetime.now()
                report_time = datetime.strptime(
                    Settings.logger.daily_report_time, "%H:%M"
                ).time()
                self.daily_report_date = (
                    report_now.date()
                    if report_now.time() >= report_time
                    else report_now.date() - timedelta(days=1)
                )
                self.__save_daily_report_state()
            elif Settings.logger.daily_report is True:
                self._record_daily_report_streamers(self.streamers)
                self.__save_daily_report_state()
            self.daily_report_balances_loaded = True

            # If we have at least one streamer with settings = make_predictions True
            make_predictions = at_least_one_value_in_settings_is(
                self.streamers, "make_predictions", True
            )

            # If we have at least one streamer with settings = claim_drops True
            # Spawn a thread for sync inventory and dashboard. Also when
            # finished drops were restored and category discovery tracks no
            # channel (see __restored_drops_need_claim_worker).
            if at_least_one_value_in_settings_is(
                self.streamers, "claim_drops", True
            ) is True or self.__restored_drops_need_claim_worker(
                category_drops_enabled, categories, self._wildcard_pass_on()
            ):
                self.sync_campaigns_thread = threading.Thread(
                    target=self.twitch.sync_campaigns,
                    args=(self.streamers,),
                )
                self.sync_campaigns_thread.name = "Sync campaigns/inventory"
                self.sync_campaigns_thread.start()
                time.sleep(30)

            self.minute_watcher_thread = threading.Thread(
                target=self.twitch.send_minute_watched_events,
                args=(self.streamers, self.priority),
                kwargs={
                    "streams_watched": self.streams_watched,
                    "source_priority": self.streamer_source_priority,
                    "drop_progress_stall_minutes": drop_progress_stall_minutes,
                    "drop_pick_stickiness_minutes": drop_pick_stickiness_minutes,
                    "watch_status_interval_minutes": watch_status_interval_minutes,
                    "watch_streak_max_minutes": watch_streak_max_minutes,
                    "watch_streak_retry_rounds": watch_streak_retry_rounds,
                    "watch_event_transport": watch_event_transport,
                    # Read each cycle: the pool starts after this thread.
                    "claims_push_available": lambda: self.ws_pool is None
                    or self.ws_pool.claims_push_available(),
                    "pause_schedule": pause_schedule,
                },
            )
            self.minute_watcher_thread.name = "Minute watcher"
            self.minute_watcher_thread.start()

            self.ws_pool = WebSocketsPool(
                twitch=self.twitch,
                streamers=self.streamers,
                events_predictions=self.events_predictions,
                reload_lock=getattr(self, "config_reload_lock", None),
            )

            # Subscribe to community-points-user. Get update for points spent or gains
            user_id = self.twitch.twitch_login.get_user_id()
            # print(f"!!!!!!!!!!!!!! USER_ID: {user_id}")

            # Fixes 'ERR_BADAUTH'
            if not user_id:
                logger.error("No user_id, exiting...")
                self.end(0, 0)

            self.ws_pool.submit(
                PubsubTopic(
                    "community-points-user-v1",
                    user_id=user_id,
                )
            )

            # Going to subscribe to predictions-user-v1. Get update when we place a new prediction (confirm)
            if make_predictions is True:
                self.ws_pool.submit(
                    PubsubTopic(
                        "predictions-user-v1",
                        user_id=user_id,
                    )
                )

            self.__subscribe_user_drop_events()

            for streamer in self.streamers:
                self.ws_pool.submit(
                    PubsubTopic("video-playback-by-id", streamer=streamer)
                )

                if streamer.settings.follow_raid is True:
                    self.ws_pool.submit(PubsubTopic("raid", streamer=streamer))

                if streamer.settings.make_predictions is True:
                    self.ws_pool.submit(
                        PubsubTopic("predictions-channel-v1", streamer=streamer)
                    )

                if streamer.settings.claim_moments is True:
                    self.ws_pool.submit(
                        PubsubTopic("community-moments-channel-v1", streamer=streamer)
                    )

                if streamer.settings.community_goals is True:
                    self.ws_pool.submit(
                        PubsubTopic("community-points-channel-v1", streamer=streamer)
                    )

            if self.drop_badge_catalog_thread is not None:
                self.drop_badge_catalog_thread.start()

            refresh_context = time.time()
            category_refresh_interval_seconds = (
                max(category_refresh_interval_hours, 0.5) * 60 * 60
                if category_refresh_interval_hours > 0
                else 0
            )
            effective_category_refresh_seconds = (
                min(category_refresh_interval_seconds, 5 * 60)
                if self.twitch.twitchdrops_app_campaigns
                and category_refresh_interval_seconds > 0
                else category_refresh_interval_seconds
            )
            self.__note_channel_listing_refresh(
                effective_category_refresh_seconds,
                bool(categories or self._wildcard_pass_on()),
            )
            next_category_refresh_at = (
                time.time()
                + effective_category_refresh_seconds
                + random.randint(20, 5 * 60)
                if effective_category_refresh_seconds > 0
                else None
            )
            upcoming_drop_start = self.twitch.next_upcoming_drop_start()
            if upcoming_drop_start is not None and next_category_refresh_at is not None:
                next_category_refresh_at = min(
                    next_category_refresh_at,
                    time.time()
                    + max((upcoming_drop_start - utc_now()).total_seconds(), 0)
                    + 5,
                )
            while self.running and self.twitch.running:
                if self.__wait_for_next_pass():
                    break
                # One failed pass (e.g. a network error in the category refresh)
                # must not end the main loop; log it and retry on the next pass.
                try:
                    # First: a repeat's window may have opened in its
                    # campaign's last minutes, and the report state's write
                    # to disk and the checks below can take that long.
                    next_category_refresh_at = self.__refresh_for_opened_reward_window(
                        next_category_refresh_at
                    )
                except Exception:
                    logger.error(
                        "Error in the main loop, retrying on the next pass",
                        exc_info=True,
                    )
                self.__save_daily_report_state_safely()
                self.sync_finished_drop_evidence()
                self.save_finished_drops()
                self.__start_claim_worker_for_late_restored_drops(
                    category_drops_enabled, configured_categories
                )
                try:
                    self.__send_daily_report_if_due()
                    self.__check_for_update()
                    self.__check_websockets()

                    if ((time.time() - refresh_context) // 60) >= 30:
                        refresh_context = time.time()
                        self.__refresh_channel_points_context()

                    next_category_refresh_at = self.__refresh_categories_when_due(
                        next_category_refresh_at,
                        category_refresh_interval_seconds,
                        configured_categories,
                        blacklist=blacklist,
                        drops_enabled=category_drops_enabled,
                        limit=category_limit,
                        sort_by=category_sort,
                        campaign_order=category_campaign_order,
                        category_chat=category_chat,
                        category_log_level=category_log_level,
                    )
                except Exception:
                    logger.error(
                        "Error in the main loop, retrying on the next pass",
                        exc_info=True,
                    )
                # After the category refresh due this pass, so the search
                # sees the channels it added and asks for no second one; and
                # outside its try, so a step that raised there doesn't skip
                # the search. It catches its own errors.
                self.__search_game_tied_quests(category_drops_enabled, blacklist)
            # A requested restart leaves through here without stopping the
            # workers, so keep what was recorded since the last pass.
            self.__save_daily_report_state_safely(retire_all=True)
            self.save_finished_drops()

    def __refresh_categories_when_due(
        self,
        next_category_refresh_at,
        category_refresh_interval_seconds,
        configured_categories,
        **options,
    ):
        """The main loop's category refresh step: refresh the categories
        when next_category_refresh_at has come (None: none is due), and
        return when the next one is due. category_refresh_interval_seconds
        is the configured interval, 0 with periodic refreshes off: a refresh
        made then is a one-shot one the game-tied quest search asked for
        (see __refresh_for_opened_reward_window), and none is due after it.
        A refresh that fails is logged and waits for its next slot instead
        of being retried every pass."""
        # Read each pass: a config reload can turn the Categories source on
        # or off. Read again under the lock in __refresh_scheduled_categories.
        categories = self._enabled_categories(configured_categories)
        if not (
            (categories or self._wildcard_pass_on())
            and next_category_refresh_at is not None
            and time.time() >= next_category_refresh_at
        ):
            return next_category_refresh_at
        try:
            self.__refresh_scheduled_categories(configured_categories, **options)
        except Exception:
            logger.error(
                "Error in the main loop, retrying on the next pass",
                exc_info=True,
            )
        finally:
            # A refresh made for an opened reward window that evaluated
            # nothing is made again before the ordinary interval.
            self.twitch.retry_unevaluated_watch_reward_opening()
            effective_category_refresh_seconds = (
                min(category_refresh_interval_seconds, 5 * 60)
                if self.twitch.twitchdrops_app_campaigns
                else category_refresh_interval_seconds
            )
            self.__note_channel_listing_refresh(
                effective_category_refresh_seconds,
                bool(categories or self._wildcard_pass_on()),
            )
        if category_refresh_interval_seconds <= 0:
            return None
        next_category_refresh_at = (
            time.time()
            + effective_category_refresh_seconds
            + random.randint(20, 5 * 60)
        )
        upcoming_drop_start = self.twitch.next_upcoming_drop_start()
        if upcoming_drop_start is not None:
            next_category_refresh_at = min(
                next_category_refresh_at,
                time.time()
                + max((upcoming_drop_start - utc_now()).total_seconds(), 0)
                + 5,
            )
        return next_category_refresh_at

    def __note_channel_listing_refresh(self, refresh_seconds, evaluates_categories):
        """Tell Twitch the longest gap between two category evaluations,
        each of which reads the campaign listings of the channels it checks:
        the refresh interval plus its largest jitter, or None when no
        evaluation repeats. It keeps a drop that waits for a game account
        link counted finished until the next listing can confirm it (see
        REWARD_GROUP_LINK_WAIT_SECONDS in classes/Twitch.py)."""
        self.twitch.channel_listing_refresh_seconds = (
            refresh_seconds + 5 * 60
            if evaluates_categories and refresh_seconds > 0
            else None
        )

    def __search_game_tied_quests(self, drops_enabled, blacklist):
        """The main loop's step for the quests tied to one game (#563): a run
        of the search for the channels taking part in them (see
        Twitch.run_game_tied_quest_search), at every pass. It covers the
        configured categories, or every category while the wildcard pass
        runs (for every category or for quests, see _wildcard_pass_on), and
        leaves the blacklisted channels out, as category discovery does. It
        is given the logins the miner tracks now, so a quest whose live
        participant is not among them asks for a category refresh.
        Each quest is served at most once a minute, and a run with no quest
        due makes no request. Nothing runs with category Drops off, which
        evaluates no campaign, nor once the miner stops. A run that fails is
        logged and tried at the next pass.

        It is the pass's last step, after the category refresh due in the
        pass (if any) and outside the try block that refresh shares with
        the pass's other checks: the search then sees the channels that
        refresh added and asks for no second refresh at the next pass, and
        a step of that block that raised doesn't skip it."""
        if drops_enabled is False or not self.running:
            return
        try:
            self.twitch.run_game_tied_quest_search(
                any_category=self._wildcard_pass_on(),
                excluded_logins=blacklist,
                tracked_logins=[streamer.username for streamer in self.streamers],
            )
        except Exception:
            logger.error(
                "Error in the search for channels taking part in game-tied "
                "quests, retrying on the next pass",
                exc_info=True,
            )

    def __wait_for_next_pass(self) -> bool:
        """Wait for the main loop's next pass, 20 to 60 seconds away.
        Returns True when a restart was requested meanwhile.

        The wait ends early once a reward campaign calls for the loop (see
        __refresh_for_opened_reward_window): the window of a repeat has
        opened, which can be noted while this waits. A call is noticed
        within MAIN_LOOP_REWARD_CHECK_SECONDS.

        A refused claim is not among those calls. The claim thread sends it
        again itself, when it is due, whatever this loop is busy with. Only
        when no thread could be started for it does the loop come into it:
        as often as it looks for a call it has one started (see
        Twitch.start_unattended_watch_reward_claims)."""
        ends_at = time.monotonic() + random.uniform(20, 60)
        while True:
            try:
                self.twitch.start_unattended_watch_reward_claims()
            except Exception:
                # As for a failed pass: it must not end the main loop.
                logger.error(
                    "Error looking for a reward campaign claim to send again",
                    exc_info=True,
                )
            left = ends_at - time.monotonic()
            if left <= 0 or self.twitch.watch_reward_start_due():
                return False
            if self.twitch.restart_requested.wait(
                min(left, MAIN_LOOP_REWARD_CHECK_SECONDS)
            ):
                return True

    def __refresh_for_opened_reward_window(self, next_category_refresh_at):
        """When the next category refresh is due: as scheduled, or now when
        the window of a reward campaign's repeat has opened since the last
        pass. The category was left when the repeat before was earned.

        No claim is sent for the moment: a refused one is sent again by the
        claim thread (see Twitch.__retry_unaccepted_reward_claims). With
        category refreshes off the moment is taken all the same, so that it
        does not end every wait of the loop, and no refresh is made, unless
        the game-tied quest search asked for it (#563, see
        Twitch.take_quest_search_refresh): the channels taking part in those
        quests are watched only once a refresh adds them, so it is made
        once (see __refresh_categories_when_due)."""
        if self.twitch.take_opened_watch_reward_start() is not True:
            return next_category_refresh_at
        # Absent from the stand-ins of tests that drive this step alone.
        take_quest_search_refresh = getattr(
            self.twitch, "take_quest_search_refresh", None
        )
        quest_search_asked = (
            take_quest_search_refresh is not None
            and take_quest_search_refresh() is True
        )
        if next_category_refresh_at is None:
            return time.time() if quest_search_asked else None
        return min(next_category_refresh_at, time.time())

    def __subscribe_user_drop_events(self):
        # Claim drops as soon as Twitch reports them claimable. Only needed when
        # some streamer claims drops; submit() is idempotent per topic.
        if (
            at_least_one_value_in_settings_is(self.streamers, "claim_drops", True)
            is not True
        ):
            return
        user_id = self.twitch.twitch_login.get_user_id()
        if not user_id:
            return
        _ws_pool(self).submit(PubsubTopic("user-drop-events", user_id=user_id))

    # Both loops iterate snapshots: the badge Drop and category refresh threads
    # retire streamers (and their now-empty websockets) by shrinking these
    # lists in place, which made index-based loops overrun and crash run().
    def __check_websockets(self):
        # Do an external control for WebSocket. Check if the thread is running
        for websocket in list(_ws_pool(self).ws):
            if (
                websocket.is_reconnecting is False
                and websocket.elapsed_last_ping() > 10
                and internet_connection_available() is True
            ):
                logger.info(
                    f"#{websocket.index} - {getattr(websocket, 'stalled_message', TwitchWebSocket.stalled_message)}. Reconnecting to the WebSocket..."
                )
                # Reconnecting waits at least 30 seconds, and longer while
                # offline; on this thread it would hold up the daily report,
                # the category refresh and restart requests.
                threading.Thread(
                    target=WebSocketsPool.handle_reconnection,
                    args=(websocket,),
                    name=f"WebSocket #{websocket.index} reconnection",
                    daemon=True,
                ).start()

    def __refresh_channel_points_context(self):
        for streamer in list(self.streamers):
            # Skip streamers retired since the snapshot was taken.
            if not streamer.is_online or streamer not in self.streamers:
                continue
            # One unreachable channel must not take down the main loop.
            try:
                self.twitch.load_channel_points_context(streamer)
            except StreamerDoesNotExistException:
                logger.info(
                    f"Streamer {streamer.username} does not exist",
                    extra={"emoji": ":cry:"},
                )
            except Exception:
                logger.warning(
                    f"Unable to refresh channel points for {streamer.username}",
                    exc_info=True,
                )

    def __check_for_update(self, now=None):
        if not self.update_check_enabled:
            return False
        now = time.time() if now is None else now
        if self.next_update_check_at is not None and now < self.next_update_check_at:
            return False

        _, github_version = check_versions()
        current_version = __version__
        update_available = is_newer_version(github_version, current_version)
        interval = self.update_check_interval_seconds
        if update_available:
            interval = max(interval, 24 * 60 * 60)
            if _is_running_in_container():
                update_instructions = (
                    "Docker deployment detected. On the Docker host, pull "
                    "zacharmstrong/twitch-channel-points-miner:latest and recreate "
                    "the container. Docker Compose: docker compose pull && "
                    "docker compose up -d"
                )
            else:
                update_instructions = (
                    f"Download it from {GITHUB_REPOSITORY_URL}/releases/latest"
                )
            Settings.latest_release_version = github_version
            Settings.update_instructions = update_instructions
            logger.info(
                f"Update available: Twitch Channel Points Miner {github_version} "
                f"(running {current_version}). {update_instructions}",
                extra={
                    "emoji": ":arrow_up:",
                    "event": Events.UPDATE_AVAILABLE,
                    "force_alert": True,
                },
            )
        elif github_version != "0.0.0":
            Settings.latest_release_version = None
            Settings.update_instructions = None
        elif github_version == "0.0.0":
            logger.warning("Unable to check GitHub for a newer release")

        self.next_update_check_at = now + interval
        return update_available

    def __send_daily_report_if_due(self, now=None):
        # Retired channels' balances are still reported with none tracked.
        if Settings.logger.daily_report is not True or not (
            self.streamers or self.daily_report_retired_streamers
        ):
            return
        now = now or datetime.now()
        scheduled = datetime.strptime(Settings.logger.daily_report_time, "%H:%M").time()
        if now.time() < scheduled or self.daily_report_date == now.date():
            return

        # Held throughout (logging is queued, so this stays short) so the
        # baselines and retired balances the background threads record for
        # streamers they add or retire land wholly before or after this
        # report rather than being lost between its two halves.
        with self.daily_report_lock:
            self.daily_report_in_progress = threading.get_ident()
            try:
                self.__send_daily_report(now)
            finally:
                self.daily_report_in_progress = None

    def __send_daily_report(self, now):
        # One read of the balances serves both the report and the next
        # baseline, so points earned in between are not skipped.
        # A channel with no known balance yet is left out.
        current_points = {}
        unknown = []
        for streamer in list(self.streamers):
            points = _known_balance(streamer)
            if points is not None:
                self.__settle_daily_report_baseline(streamer)
                current_points[streamer.username] = points
            else:
                unknown.append(streamer.username)
        # Channels retired since the last report keep their final balance here.
        report_points = {
            **current_points,
            **{
                username: points
                for username, points in self.daily_report_retired_streamers.items()
                if username not in current_points
            },
        }

        activity_lines = []
        for username, points in report_points.items():
            gained = points - self.daily_report_streamers.get(username, points)
            if gained != 0:
                activity_lines.append(f"{username}: {gained:+,} channel points")

        drop_progress = self.twitch.drop_report_snapshot()
        drop_entries = _drop_progress_report_entries(
            self.daily_report_drop_progress,
            drop_progress,
        )
        if drop_entries:
            activity_lines.append(
                f"Drop progress updated for {len(drop_entries)} reward(s):"
            )
            for entry in drop_entries:
                category = entry.get("category") or "Unknown game"
                campaign = entry.get("campaign") or "Unknown campaign"
                minutes_required = entry.get("minutes_required", 0) or 0
                activity_lines.append(
                    f"- {category} — {campaign} — "
                    f"{entry.get('item_name') or 'Unknown reward'}: "
                    f"+{entry.get('minutes_gained', 0) or 0}m"
                    f"{f' of {minutes_required}m' if minutes_required > 0 else ''}, "
                    f"{str(entry.get('status') or 'in_progress').replace('_', ' ')}"
                )

        # Listed every day while it lasts: it is the one item in the report
        # the user has to act on, and these Drops stay claimable for a while
        # after the account is linked.
        unlinked_campaigns = self.twitch.unlinked_drop_report()
        if unlinked_campaigns:
            unlinked_count = sum(
                campaign.get("count", 0) or 0 for campaign in unlinked_campaigns
            )
            if all(campaign.get("linked") for campaign in unlinked_campaigns):
                activity_lines.append(
                    f"{unlinked_count} reward(s) waiting for Twitch to confirm the "
                    "game account link:"
                )
            else:
                activity_lines.append(
                    f"{unlinked_count} reward(s) can't be claimed until a game "
                    "account is linked:"
                )
            for campaign in unlinked_campaigns:
                line = (
                    f"- {campaign.get('category') or 'Unknown game'} — "
                    f"{campaign.get('campaign') or 'Unknown campaign'}: "
                    f"{', '.join(campaign.get('drops') or []) or 'Unknown reward'}"
                )
                if campaign.get("linked"):
                    line += " — account now linked; claim pending"
                elif campaign.get("url"):
                    line += f" — link at {campaign['url']}"
                activity_lines.append(line)

        if activity_lines:
            lines = [f"Daily report for {now.date().isoformat()}", *activity_lines]
            logger.info(
                "\n".join(lines),
                extra={"emoji": ":bar_chart:", "event": Events.DAILY_REPORT},
            )
        self.daily_report_date = now.date()
        # A channel still without a balance keeps the last one it is known to
        # have had, so the report after it loads counts from there.
        last_known = {
            username: report_points.get(
                username, self.daily_report_streamers.get(username)
            )
            for username in unknown
        }
        self.daily_report_streamers = {
            **{
                username: points
                for username, points in last_known.items()
                if points is not None
            },
            **current_points,
        }
        self.daily_report_retired_streamers = {}
        self.daily_report_drop_progress = drop_progress
        self.daily_report_drop_progress_latest = drop_progress
        self.__save_daily_report_state()

    def __save_daily_report_state(self):
        with self.daily_report_lock:
            # Its captured rows may be the only copy of drops finished in
            # earlier sessions until the finished Drops state is first saved
            # (see __init__), and this write leaves out those past 7 days.
            # Held, and retried with it, until that save succeeds.
            if getattr(self, "finished_drops_migration_unsaved", False):
                self.save_finished_drops()
                if self.finished_drops_migration_unsaved:
                    self.daily_report_state_dirty = True
                    return
            # A failed write stays pending, so the main loop's next pass (or
            # the exit save) retries it; only the first failure in a row warns.
            saved = _save_daily_report_state(
                self.daily_report_state_path,
                self.daily_report_date,
                dict(self.daily_report_streamers),
                self.daily_report_drop_progress,
                self.daily_report_drop_progress_latest,
                dict(self.daily_report_retired_streamers),
                warn=not self.daily_report_save_failing,
            )
            self.daily_report_state_dirty = self.daily_report_save_failing = not saved

    @staticmethod
    def _daily_report_enabled():
        # These run on every add, retirement and shutdown, including from
        # callers that configure only part of the logger settings, or none:
        # Settings.logger is unset until __init__ assigns it.
        return getattr(getattr(Settings, "logger", None), "daily_report", False) is True

    def _save_daily_report_state_if_changed(self):
        """Persist what changed since the last save, so a restart keeps it."""
        if not self._daily_report_enabled():
            return
        with self.daily_report_lock:
            for streamer in list(self.streamers):
                self.__settle_daily_report_baseline(streamer)
            # Inside the lock, so a slower caller cannot replace a newer
            # snapshot saved meanwhile with its older one.
            drop_progress = self.twitch.drop_report_snapshot()
            if drop_progress != self.daily_report_drop_progress_latest:
                self.daily_report_drop_progress_latest = drop_progress
                self.daily_report_state_dirty = True
            if self.daily_report_state_dirty:
                self.__save_daily_report_state()

    # Adds and retirements only mark the state dirty: they run on the refresh
    # threads, often for many channels in a row, and the main loop saves it
    # within a minute (and on exit).
    def _record_daily_report_streamers(self, streamers):
        """Give streamers a baseline from now, so the next report counts their gains."""
        if not self._daily_report_enabled():
            return
        with self.daily_report_lock:
            for streamer in streamers:
                # Its baseline follows once a balance is known (see
                # __settle_daily_report_baseline).
                baseline = _session_baseline(streamer)
                if baseline is None:
                    continue
                # Live again: its current balance supersedes the retired one,
                # and an earlier baseline from today still applies.
                self.daily_report_retired_streamers.pop(streamer.username, None)
                self.daily_report_streamers.setdefault(streamer.username, baseline)
            self.daily_report_state_dirty = True

    def __settle_daily_report_baseline(self, streamer):
        """Give a channel whose balance hadn't loaded when it was added the
        first one known since as its baseline (under daily_report_lock)."""
        starting_balance = getattr(streamer, "starting_balance", None)
        if (
            starting_balance is not None
            and streamer.username not in self.daily_report_streamers
        ):
            self.daily_report_streamers[streamer.username] = starting_balance
            self.daily_report_state_dirty = True

    def _record_daily_report_retirements(self, retained):
        """Record the streamers about to be replaced by ``retained`` as retired."""
        # Callers run this just before the swap, once the retiring streamers'
        # topics are removed and chats stopped, so their balances are final:
        # a report in between counts them as tracked, which loses nothing.
        retained_usernames = {streamer.username for streamer in retained}
        self._record_daily_report_retired_streamers(
            [
                streamer
                for streamer in self.streamers
                if streamer.username not in retained_usernames
            ]
        )

    def _record_daily_report_retired_streamers(self, streamers):
        """Keep retired streamers' final balance until the next report counts it."""
        if not self._daily_report_enabled() or not streamers:
            return
        with self.daily_report_lock:
            for streamer in streamers:
                # Not a final balance: the last known one, if any, stays.
                points = _known_balance(streamer)
                if points is None:
                    continue
                self.__settle_daily_report_baseline(streamer)
                if streamer.username in self.daily_report_streamers:
                    self.daily_report_retired_streamers[streamer.username] = points
            self.daily_report_state_dirty = True

    def __drop_badge_catalog_loop(self, refresh_seconds):
        # Started only by run(), right after it set drop_badge_catalog,
        # which nothing sets back to None.
        logger.info(
            "Starting Drop badge catalog check in the background: "
            f"{cast(DropBadgeCatalog, self.drop_badge_catalog).path}",
            extra={"emoji": ":card_index_dividers:", "category_log": True},
        )
        self.__sync_drop_badge_catalog(initial=True)
        self.__run_badge_check()
        if refresh_seconds <= 0:
            return
        ownership_refresh_seconds = min(refresh_seconds, 5 * 60)
        next_catalog_refresh = time.monotonic() + refresh_seconds
        while self.running and self.twitch.running:
            if self.drop_badge_catalog_stop_event.wait(ownership_refresh_seconds):
                return
            if self.running and self.twitch.running:
                if time.monotonic() >= next_catalog_refresh:
                    self.__sync_drop_badge_catalog()
                    next_catalog_refresh = time.monotonic() + refresh_seconds
                self.__run_badge_check()

    def _stopping(self):
        """Whether the miner stopped or its shutdown began."""
        stopping = getattr(self, "workers_stopping", None)
        return getattr(self, "running", True) is False or (
            stopping is not None and stopping.is_set()
        )

    def __badge_check_lock(self):
        # Created lazily for miners built without __init__ (tests).
        lock = getattr(self, "badge_check_lock", None)
        if lock is None:
            lock = self.badge_check_lock = threading.Lock()
        return lock

    def __run_badge_check(self):
        """Run one badge Drop check while Badge campaigns is on.

        The flag is read under the lock, so a check a config reload started
        and the catalog thread's next check run one after the other, and a
        check that waited for the other one sees a switch turned off, or the
        miner stopped, since.

        An error is logged, not raised: it would end the catalog thread, and
        with it every later catalog refresh and badge check (#634).
        """
        try:
            with self.__badge_check_lock():
                if (
                    getattr(self, "running", False) is True
                    and not self._stopping()
                    and getattr(self, "auto_mine_badge_drops", False) is True
                ):
                    self.__auto_mine_badge_campaigns()
        except Exception as error:
            logger.warning(
                "Unable to check for badge Drop campaigns: "
                f"{type(error).__name__}: {error}",
                extra={"emoji": ":warning:", "category_log": True},
                exc_info=True,
            )

    def __start_badge_check(self):
        """Check for badge Drops now, on its own thread, after a reload
        turned Badge campaigns on: the catalog thread may check only every
        few minutes, or (drop_badge_refresh_interval_hours 0) never again."""
        if self.drop_badge_catalog is None or not self.running:
            return

        thread = threading.Thread(
            target=self.__run_badge_check, name="Badge Drop check", daemon=True
        )
        with self.__badge_check_threads_lock():
            # Every check still running, not only the latest: shutdown waits
            # for all of them (a check started earlier can still be waiting
            # for badge_check_lock, or doing its requests).
            threads = getattr(self, "badge_check_threads", None)
            if threads is None:
                threads = self.badge_check_threads = []
            threads[:] = [running for running in threads if running.is_alive()]
            threads.append(thread)
            self.badge_check_thread = thread
            thread.start()

    def __badge_check_threads_lock(self):
        # Created lazily for miners built without __init__ (tests).
        lock = getattr(self, "badge_check_threads_lock", None)
        if lock is None:
            lock = self.badge_check_threads_lock = threading.Lock()
        return lock

    def __join_badge_checks(self, timeout=30):
        """Wait for every badge check a reload started, `timeout` seconds in
        all."""
        with self.__badge_check_threads_lock():
            threads = list(getattr(self, "badge_check_threads", None) or ())
        latest = getattr(self, "badge_check_thread", None)
        if latest is not None and not any(latest is thread for thread in threads):
            threads.append(latest)
        deadline = time.monotonic() + timeout
        for thread in threads:
            if thread.is_alive():
                thread.join(timeout=max(0.0, deadline - time.monotonic()))

    def __sync_drop_badge_catalog(self, initial=False):
        if self.drop_badge_catalog is None:
            return
        try:
            result = self.drop_badge_catalog.sync()
            self.twitch.drop_badge_rewards = (
                self.drop_badge_catalog.confirmed_badge_rewards()
            )
        except Exception as error:
            logger.warning(
                f"Unable to refresh Drop badge catalog: {error}",
                extra={"emoji": ":warning:", "category_log": True},
            )
            return

        new_campaigns = result["new_campaigns"]
        new_badges = sum(
            drop.get("badge_classification", {}).get("status") == "BADGE"
            for record in new_campaigns
            for drop in record.get("campaign", {}).get("drops", []) or []
        )
        if initial:
            logger.info(
                "Drop badge catalog loaded: "
                f"{result['stored_campaigns']} campaigns, "
                f"{result['confirmed_badge_rewards']} confirmed badge rewards",
                extra={"emoji": ":card_index_dividers:", "category_log": True},
            )
        elif new_campaigns:
            logger.info(
                f"Drop badge catalog found {len(new_campaigns)} new campaigns "
                f"with {new_badges} confirmed badges",
                extra={"emoji": ":gift:", "category_log": True},
            )
        else:
            logger.info(
                "Drop badge catalog hourly check found no new campaigns",
                extra={"emoji": ":white_check_mark:", "category_log": True},
            )

    def __auto_mine_badge_campaigns(self):
        if self.drop_badge_catalog is None or self.ws_pool is None:
            return

        # First, so a lookup that fails below can't keep it from running. An
        # error is logged there; the next check tries again.
        with _config_reload_locked(self):
            if not self._stopping():
                self.__finish_tracked_streamers()

        previous_owned_badges = getattr(self.twitch, "available_badge_names", None)
        category_log_level = getattr(self.twitch, "category_log_level", logging.INFO)
        try:
            owned_badges = self.twitch.get_earned_badge_names(refresh=True)
            if owned_badges is None:
                self.twitch.available_badge_names = previous_owned_badges
                logger.warning(
                    "Skipping automatic badge Drop discovery because Twitch did "
                    "not return the account's earned badge inventory",
                    extra={"emoji": ":warning:", "category_log": True},
                )
                return

            # AvailableBadges omits already-claimed campaign badges, so the
            # Drops inventory is the only way to recognize completed
            # campaigns. A failed load comes back empty instead of raising,
            # and a partial response can leave completedRewardCampaigns as
            # null, so neither may be read as "nothing completed": that
            # re-added the channels of finished campaigns until the next
            # check. Twitch falls back to the last loaded result; only before
            # the first successful load is the cycle skipped, the same way a
            # missing earned-badge inventory is above. get_drops_inventory
            # reports its own failures by returning an empty dict; anything it
            # raises unexpectedly is treated the same way, and reported once
            # per streak by __log_badge_inventory_fallback.
            inventory_error = None
            try:
                inventory = self.twitch.get_drops_inventory()
            except Exception as error:
                inventory_error = error
                logger.debug(
                    f"Unable to load the account's Drops inventory for badge "
                    f"Drop completion checks: {error}",
                    extra={"emoji": ":warning:", "category_log": True},
                )
                inventory = {}
            completed_campaign_signatures = (
                self.twitch.completed_badge_campaign_signatures_or_cached(inventory)
            )
            if Twitch.drops_inventory_completions_loaded(inventory):
                if self.badge_inventory_state is not None:
                    self.badge_inventory_state = None
                    logger.log(
                        category_log_level,
                        "Drops inventory completions loaded again; badge Drop "
                        "completion checks resumed",
                        extra={"emoji": ":white_check_mark:", "category_log": True},
                    )
            else:
                self.__log_badge_inventory_fallback(
                    inventory,
                    completed_campaign_signatures,
                    category_log_level,
                    inventory_error,
                )
                if completed_campaign_signatures is None:
                    self.twitch.available_badge_names = previous_owned_badges
                    return

            campaigns = self.drop_badge_catalog.eligible_badge_campaigns(
                owned_badges,
                completed_campaign_signatures=completed_campaign_signatures,
            )
        except Exception as error:
            self.twitch.available_badge_names = previous_owned_badges
            logger.warning(
                f"Unable to determine eligible badge Drop campaigns: {error}",
                extra={"emoji": ":warning:", "category_log": True},
            )
            return

        unrestricted_games = []
        restricted_campaigns_by_game: dict[str, list] = {}
        for record in campaigns:
            game_slug = str(record.get("game_slug") or "").strip()
            campaign = record.get("campaign") or {}
            if not game_slug:
                continue
            # A record whose channels are unknown (scraped without its channel
            # list) is skipped, as category discovery skips it.
            scope, channels = campaign_channel_scope(campaign)
            if scope is CampaignChannelScope.OPEN:
                unrestricted_games.append(game_slug)
            elif scope is CampaignChannelScope.RESTRICTED:
                restricted_campaigns_by_game.setdefault(game_slug, []).append(
                    {**campaign, "channels": channels}
                )

        discovered_usernames = []
        # The badge game(s) each channel was found under, so a later failed
        # lookup keeps only that game's channels.
        game_slugs_by_username: dict[str, set[str]] = {}
        # Badge games whose lookup failed (with the Twitch game slug it
        # resolved to, when known): not evaluated this check.
        failed_game_slugs = set()

        def record_found(game_slug, usernames):
            discovered_usernames.extend(usernames)
            for username in usernames:
                username = str(username).lower().strip()
                if username:
                    game_slugs_by_username.setdefault(username, set()).add(game_slug)

        def record_failure(game_slug, error):
            failed_game_slugs.add(game_slug)
            if getattr(error, "game_slug", None):
                failed_game_slugs.add(error.game_slug)
            # A lookup that failed part-way still reports what it found.
            record_found(game_slug, getattr(error, "usernames", None) or ())

        def tracked_badge_channels(game_slug):
            # A random sort keeps these while they stay admissible (#515).
            return self.__tracked_discovery_usernames(
                StreamerSource.BADGES,
                {game_slug},
                blacklist=self.badge_drop_blacklist,
            )

        for game_slug in dict.fromkeys(unrestricted_games):
            try:
                found = self.twitch.get_live_streamers_for_category(
                    game_slug,
                    drops_enabled=True,
                    limit=self.badge_drop_streamer_limit,
                    sort_by=self.badge_drop_category_sort,
                    respect_campaign_restrictions=False,
                    include_watch_rewards=False,
                    keep_usernames=tracked_badge_channels(game_slug),
                )
            except Exception as error:
                record_failure(game_slug, error)
                logger.warning(
                    f"Unable to find a live channel for badge Drop campaign "
                    f"'{game_slug}': {error}",
                    extra={"emoji": ":warning:", "category_log": True},
                )
            else:
                record_found(game_slug, found)

        for game_slug, restricted_campaigns in restricted_campaigns_by_game.items():
            try:
                found = self.twitch.get_live_streamers_for_category(
                    game_slug,
                    drops_enabled=True,
                    limit=30,
                    sort_by=self.badge_drop_category_sort,
                    restricted_campaigns=restricted_campaigns,
                    include_watch_rewards=False,
                    keep_usernames=tracked_badge_channels(game_slug),
                )
            except Exception as error:
                record_failure(game_slug, error)
                logger.warning(
                    f"Unable to find restricted live channels for badge Drop "
                    f"campaign '{game_slug}': {error}",
                    extra={"emoji": ":warning:", "category_log": True},
                )
            else:
                record_found(game_slug, found)

        added = 0
        earned_badge_changed = (
            previous_owned_badges is not None
            and owned_badges.issuperset(previous_owned_badges)
            and owned_badges != previous_owned_badges
        )
        with _config_reload_locked(self):
            if (
                getattr(self, "auto_mine_badge_drops", True) is not True
                or self._stopping()
            ):
                # A config reload turned Badge campaigns off during this
                # check and retired its channels, or shutdown began and
                # retires the chats of the channels it finds tracked:
                # adding the ones found would bring them back. (Unset only
                # on stand-ins that run the check directly.)
                return
            # Bounded like the category lookups: a game whose lookup never
            # recovers must not keep its stale channels forever.
            unevaluated_game_slugs = self.__expire_unevaluated_slugs(
                "badge",
                failed_game_slugs,
                checks="badge Drop checks",
                consequence="",
                limit=BADGE_LOOKUP_FAILURE_LIMIT,
                label="Badge game lookups",
            )
            # Badge channels the latest check no longer returns are retired,
            # or every check (limit 1, often a random sort) adds another one.
            # The current Drops pick stays among the results while it is live
            # in its game. A failed lookup returns nothing for its game, so
            # that game's channels are kept, unless the earned badges changed.
            self.__reconcile_badge_campaign_streamers(
                discovered_usernames,
                earned_badge_changed=earned_badge_changed,
                unevaluated_game_slugs=(
                    () if earned_badge_changed else unevaluated_game_slugs
                ),
            )
            existing_streamers = {
                streamer.username: streamer for streamer in self.streamers
            }
            for username in dict.fromkeys(discovered_usernames):
                username = str(username).lower().strip()
                existing = existing_streamers.get(username)
                if (
                    existing is not None
                    and existing.from_badge_campaign is True
                    and username in game_slugs_by_username
                ):
                    # Replace, as category discovery does: the games it was
                    # found under this check are the ones to judge it by.
                    existing.discovery_category_slugs = set(
                        game_slugs_by_username[username]
                    )
                if (
                    not username
                    or existing is not None
                    or username in self.badge_drop_blacklist
                ):
                    continue

                # The object being loaded, until it is tracked: an error in
                # between undoes what it got, as _add_streamers does (#670).
                loading = None
                try:
                    streamer = Streamer(
                        username,
                        settings=StreamerSettings(
                            claim_drops=True,
                            chat=self.badge_drop_category_chat,
                            watch_streak=False,
                        ),
                        from_category=True,
                        from_badge_campaign=True,
                        discovery_category_slugs=game_slugs_by_username.get(username),
                    )
                    loading = streamer
                    streamer.channel_id = self.twitch.get_channel_id(username)
                    streamer.settings = set_default_settings(
                        streamer.settings, Settings.streamer_settings
                    )
                    streamer.settings.bet = set_default_settings(
                        streamer.settings.bet, Settings.streamer_settings.bet
                    )
                    if streamer.settings.chat != ChatPresence.NEVER:
                        streamer.irc_chat = ThreadChat(
                            self.username,
                            self.twitch.twitch_login.get_auth_token(),
                            streamer.username,
                        )

                    self.twitch.load_channel_points_context(streamer)
                    self.twitch.check_streamer_online(streamer)
                    existing_streamers[username] = streamer
                    added += 1
                    self.streamers.append(streamer)
                    loading = None
                    self.original_streamers.append(_session_baseline(streamer))
                    self._record_daily_report_streamers([streamer])
                    # Tracked before its subscriptions, so no PubSub message
                    # for it is dropped as one for an untracked channel. If
                    # one raises, the next check finishes it (#658).
                    _finish_loading_streamer(self, streamer)
                except StreamerDoesNotExistException:
                    if loading is not None:
                        self.__unload_streamer(loading)
                    logger.info(
                        f"Streamer {username} does not exist",
                        extra={"emoji": ":cry:"},
                    )
                except Exception as error:
                    if loading is not None:
                        self.__unload_streamer(loading)
                    logger.warning(
                        f"Unable to add badge Drop streamer {username}: {error}",
                        extra={"emoji": ":warning:", "category_log": True},
                    )

            # Not only when this check added one: after a check whose worker
            # start raised, its channels are tracked already.
            if self.sync_campaigns_thread is None and any(
                streamer.from_badge_campaign is True for streamer in self.streamers
            ):
                self.__start_campaign_sync_worker()

        badge_count = sum(len(record.get("eligible_drops", [])) for record in campaigns)
        logger.info(
            "Automatic badge Drop check complete: "
            f"{len(campaigns)} eligible campaigns, {badge_count} unearned badges, "
            f"{added} new live streamers",
            extra={"emoji": ":gift:", "category_log": True},
        )

    # A state that persists is repeated at its full level this often, so a
    # skipped or degraded badge check never goes quiet for good.
    BADGE_INVENTORY_REMINDER_SECONDS = 3600

    def __log_badge_inventory_fallback(
        self, inventory, cached_signatures, category_log_level, error=None
    ):
        """Report an unusable Drops inventory once per streak, not per check.

        A failed request is also logged by __get_inventory itself, but an
        inventory that loads without a completedRewardCampaigns field logs
        nowhere else. Repeats of the same state drop to DEBUG until the state
        changes, the caller logs recovery, or BADGE_INVENTORY_REMINDER_SECONDS
        pass, when the full-level message repeats as a reminder. A skipped
        cycle warns like the earned-badge skip above. A cycle that still ran
        on the cached result after a failed load or an errored field only
        uses the category log level. A field missing from a loaded inventory
        always warns: that response shape will not clear on its own.
        """
        state = Twitch.drops_inventory_completions_state(inventory)
        has_cache = (
            getattr(self.twitch, "completed_badge_campaign_signature_cache", None)
            is not None
        )
        if state == "missing":
            state = "missing-completions"
            cause = "Drops inventory loaded without a completedRewardCampaigns list"
        elif state == "errored":
            state = "errored-completions"
            cause = "Twitch returned an error for the completed Drop campaigns"
        else:
            state = "unavailable"
            cause = "Drops inventory unavailable"
            if error is not None:
                cause += f" ({error})"
        if cached_signatures is None:
            state += "-skipped"
            action = "skipping automatic badge Drop discovery until it loads once"
        elif has_cache:
            state += "-cached"
            action = (
                "checking badge Drop campaigns against the last loaded "
                "completed-campaign result"
            )
        else:
            state += "-unmatched"
            action = (
                "checking badge Drop campaigns without completed-campaign "
                "evidence, so finished campaigns may be mined again"
            )
        now = time.monotonic()
        logged_at = getattr(self, "badge_inventory_state_logged_at", None)
        reminder_due = (
            logged_at is None
            or now - logged_at >= self.BADGE_INVENTORY_REMINDER_SECONDS
        )
        if state == self.badge_inventory_state and not reminder_due:
            level, emoji = logging.DEBUG, ":pause_button:"
        elif state in ("unavailable-cached", "errored-completions-cached"):
            level, emoji = category_log_level, ":pause_button:"
        else:
            level, emoji = logging.WARNING, ":warning:"
        if level != logging.DEBUG:
            self.badge_inventory_state_logged_at = now
        self.badge_inventory_state = state
        logger.log(
            level, f"{cause}; {action}", extra={"emoji": emoji, "category_log": True}
        )

    def __reconcile_badge_campaign_streamers(
        self,
        discovered_usernames,
        earned_badge_changed=True,
        unevaluated_game_slugs=(),
        reason=None,
    ):
        """Retire badge-only channels absent from the latest badge discovery.

        Channels of `unevaluated_game_slugs` (badge games whose lookup failed
        this check) are kept: their absence says nothing about whether they
        are stale. A retired channel leaves the lists even when one of its
        retirement steps raises; the first such error is raised after that.
        """
        discovered = {
            str(username).lower().strip()
            for username in discovered_usernames
            if str(username).strip()
        }

        def in_unevaluated_game(streamer):
            if not unevaluated_game_slugs:
                return False
            return self.__streamer_in_categories(streamer, unevaluated_game_slugs)

        retained = []
        retained_baselines = []
        removed = []
        errors: list[Exception] = []
        for index, streamer in enumerate(self.streamers):
            baseline = (
                self.original_streamers[index]
                if index < len(self.original_streamers)
                else _session_baseline(streamer)
            )
            if (
                streamer.from_badge_campaign is not True
                or streamer.username in discovered
                or in_unevaluated_game(streamer)
            ):
                retained.append(streamer)
                retained_baselines.append(baseline)
                continue

            if streamer.explicitly_configured or streamer.from_followers:
                # Kept whatever its hand-over to that source does.
                retained.append(streamer)
                retained_baselines.append(baseline)
                # A followed channel no longer discovered for Drops joins
                # History.
                try:
                    with history_journal.JOURNAL.eligibility_change(streamer):
                        streamer.from_badge_campaign = False
                        # from_category was only ever True because this was a
                        # badge campaign (see the badge-streamer construction
                        # site above) - not because it was discovered via
                        # category browsing. Reset it too, or a retained
                        # ex-badge streamer permanently misclassifies as a
                        # real category-discovery streamer in every
                        # from_category check from here on (streamer_source(),
                        # eligibility, the shared discovered-slot
                        # arbitration).
                        streamer.from_category = False
                except Exception as error:
                    streamer.from_badge_campaign = False
                    streamer.from_category = False
                    errors.append(error)
                    logger.warning(
                        f"Unable to update the History of badge Drop streamer "
                        f"{streamer.username}, kept for another source: {error}",
                        extra={"emoji": ":warning:", "category_log": True},
                    )
                continue

            # Leave a retiring streamer's badge flags alone: it stays in
            # self.streamers until this loop finishes, and the watch thread
            # would classify a flagless badge-only streamer as a configured
            # one and could watch it. Each step is tried on its own and the
            # streamer leaves the lists whatever fails, as for a blacklisted
            # one: a half torn-down streamer left tracked (topics gone) would
            # be skipped by badge discovery as already tracked, and a later
            # check or a reload that turns badges back on wouldn't rebuild
            # it (#606).
            for step, retire in (
                ("PubSub topics", _ws_pool(self).remove_streamer_topics),
                # Stopping its chat can take seconds: done once the lock is
                # free.
                ("chat", lambda target: _retire_chat_after_unlock(self, target)),
            ):
                try:
                    retire(streamer)
                except Exception as error:
                    errors.append(error)
                    logger.warning(
                        f"Unable to retire the {step} of badge Drop streamer "
                        f"{streamer.username}: {error}",
                        extra={"emoji": ":warning:", "category_log": True},
                    )
            removed.append(streamer.username)

        try:
            # Reads the lists before they are replaced.
            self._record_daily_report_retirements(retained)
        except Exception as error:
            errors.append(error)
            logger.warning(
                f"Unable to record the retired badge Drop streamers for the "
                f"daily report: {error}",
                extra={"emoji": ":warning:", "category_log": True},
            )
        self.streamers[:] = retained
        self.original_streamers[:] = retained_baselines
        if removed:
            if reason is None:
                reason = (
                    "Earned badge inventory changed"
                    if earned_badge_changed
                    else "Badge Drop check"
                )
            logger.info(
                f"{reason}; retired badge Drop streamers: " + ", ".join(removed),
                extra={"emoji": ":next_track_button:", "category_log": True},
            )
        if errors:
            raise errors[0]

    def __streamer_in_categories(self, streamer, category_slugs):
        """Whether a tracked streamer belongs to one of `category_slugs`.

        The categories it was last discovered under are recorded on the
        streamer and decide on their own: a streamer stale in a category that
        did refresh is not kept just because it now streams a game whose
        lookup failed. The game of the stream it was last seen in is only the
        fallback for streamers tracked from before that was recorded.
        """
        if not category_slugs:
            return False
        recorded = streamer.discovery_category_slugs
        if recorded:
            return not recorded.isdisjoint(category_slugs)
        game_name = streamer.stream.game_name()
        if not game_name:
            return False
        return self.twitch.get_game_name_slug(game_name) in category_slugs

    def __tracked_discovery_usernames(self, source, category_slugs, blacklist=()):
        """The tracked channels `source` (a StreamerSource discovery tier)
        found under one of `category_slugs`, judged as its reconcile judges
        them (__streamer_in_categories), less the blacklisted ones.

        Passed to Twitch.get_live_streamers_for_category as keep_usernames,
        so a RANDOM sort keeps them while they stay admissible instead of
        retiring them for another draw (#515).
        """
        excluded = {str(username).lower().strip() for username in blacklist}
        return tuple(
            dict.fromkeys(
                streamer.username
                for streamer in list(self.streamers)
                if source in discovery_sources(streamer)
                and streamer.username not in excluded
                and self.__streamer_in_categories(streamer, category_slugs)
            )
        )

    def __reconcile_category_streamers(
        self, discovered_usernames, wildcard=False, unevaluated_category_slugs=()
    ):
        """Retire category-only channels absent from the latest discovery.

        Scoped by `wildcard` so a preferred-category refresh only retires
        preferred-category streamers, and a wildcard refresh only retires
        wildcard-discovered ones -- the two discovery passes run independently
        and must not evict each other's streamers just for being absent from
        the other pass's discovery list.

        Streamers in `unevaluated_category_slugs` are kept regardless: their
        category's live-channel lookup failed this cycle, so their absence
        from the discovery list says nothing about whether they are stale.

        A retired channel leaves the lists even when a step of its
        retirement raises (its PubSub topics, its chat): the other steps and
        channels still run. Each such error is logged and returned, in order,
        for the refresh to raise once it is done (#628).
        """
        discovered = {
            str(username).lower().strip()
            for username in discovered_usernames
            if str(username).strip()
        }
        kind = "wildcard" if wildcard else "category"
        retained = []
        retained_baselines = []
        removed = []
        errors: list[Exception] = []
        for index, streamer in enumerate(self.streamers):
            baseline = (
                self.original_streamers[index]
                if index < len(self.original_streamers)
                else _session_baseline(streamer)
            )
            # Badge-campaign streamers also carry from_category=True but belong
            # to the badge refresh, not to either category discovery pass.
            in_scope = (
                StreamerSource.WILDCARD_CATEGORIES
                if wildcard
                else StreamerSource.CATEGORIES
            ) in discovery_sources(streamer)
            if (
                not in_scope
                or streamer.username in discovered
                or self.__streamer_in_categories(streamer, unevaluated_category_slugs)
            ):
                retained.append(streamer)
                retained_baselines.append(baseline)
                continue

            if streamer.explicitly_configured or streamer.from_followers:
                # Kept whatever its hand-over to that source does.
                retained.append(streamer)
                retained_baselines.append(baseline)
                try:
                    with history_journal.JOURNAL.eligibility_change(streamer):
                        streamer.from_category = False
                        streamer.from_wildcard_category = False
                except Exception as error:
                    streamer.from_category = False
                    streamer.from_wildcard_category = False
                    errors.append(error)
                    logger.warning(
                        f"Unable to update the History of {kind} streamer "
                        f"{streamer.username}, kept for another source: {error}",
                        extra={"emoji": ":warning:", "category_log": True},
                    )
                continue

            # Leave a retiring streamer's category flags alone: it stays in
            # self.streamers until this loop finishes, and the watch thread
            # would classify a flagless category-only streamer as a configured
            # one and could watch it. Each step is tried on its own and the
            # streamer leaves the lists whatever fails: a half torn-down one
            # left tracked (topics gone, chat stopped) would be skipped by
            # discovery as already tracked once it is found again (#628).
            for step, retire in (
                ("PubSub topics", _ws_pool(self).remove_streamer_topics),
                # Stopping its chat can take seconds: done once the lock is
                # free.
                ("chat", lambda target: _retire_chat_after_unlock(self, target)),
            ):
                try:
                    retire(streamer)
                except Exception as error:
                    errors.append(error)
                    logger.warning(
                        f"Unable to retire the {step} of {kind} streamer "
                        f"{streamer.username}: {error}",
                        extra={"emoji": ":warning:", "category_log": True},
                    )
            removed.append(streamer.username)

        try:
            # Reads the lists before they are replaced.
            self._record_daily_report_retirements(retained)
        except Exception as error:
            errors.append(error)
            logger.warning(
                f"Unable to record the retired {kind} streamers for the daily "
                f"report: {error}",
                extra={"emoji": ":warning:", "category_log": True},
            )
        self.streamers[:] = retained
        self.original_streamers[:] = retained_baselines
        if removed:
            label = "Wildcard category" if wildcard else "Category"
            logger.info(
                f"{label} refresh retired stale Drop streamers: " + ", ".join(removed),
                extra={"emoji": ":next_track_button:", "category_log": True},
            )
        return errors

    def __order_category_streamers(self, discovered_usernames, wildcard=False):
        """Match category streamer priority to the latest discovery order."""
        if len(self.original_streamers) < len(self.streamers):
            self.original_streamers.extend(
                _session_baseline(streamer)
                for streamer in self.streamers[len(self.original_streamers) :]
            )
        priority = {
            username: index
            for index, username in enumerate(
                dict.fromkeys(
                    str(username).lower().strip()
                    for username in discovered_usernames
                    if str(username).strip()
                )
            )
        }
        category_indexes = [
            index
            for index, streamer in enumerate(self.streamers)
            if (
                StreamerSource.WILDCARD_CATEGORIES
                if wildcard
                else StreamerSource.CATEGORIES
            )
            in discovery_sources(streamer)
            and streamer.username in priority
        ]
        ordered = sorted(
            (
                (self.streamers[index], self.original_streamers[index])
                for index in category_indexes
            ),
            key=lambda item: priority[item[0].username],
        )
        for index, (streamer, baseline) in zip(category_indexes, ordered):
            self.streamers[index] = streamer
            self.original_streamers[index] = baseline

    def __lookup_campaign_categories(
        self, label, lookup, track_failures=False, count_failures=True
    ):
        """Run one discovery filter (`lookup`, a no-argument call) for the
        `label` pass ("configured" or "wildcard").

        Returns (categories, unevaluated_category_slugs, failed). The filter
        resets the slugs it reports as not evaluated on every call, so they
        are read here, right after it returns. A campaign lookup that failed
        outright is logged and reported as failed, with no categories.
        track_failures applies the same consecutive-failure limit as
        live-channel lookups to the outage (count_failures as in
        __expire_unevaluated_slugs). Once the limit is reached, an outage
        counts as evaluated empty until recovery.
        """
        failed = False
        unevaluated_slugs = set()
        try:
            categories = lookup()
        except CategoryLookupFailedException as error:
            logger.warning(
                f"Unable to look up drop campaigns for {label} categories: {error}",
                extra={"emoji": ":warning:", "category_log": True},
            )
            categories = []
            failed = True
        else:
            unevaluated_slugs = self.__unevaluated_filter_category_slugs()
        if track_failures:
            # A total outage has no per-category result. Bound the whole pass
            # instead, including tracked channels whose game is not known yet.
            failed = bool(
                self.__expire_unevaluated_slugs(
                    f"{label}_campaigns",
                    {f"all {label} categories"} if failed else set(),
                    count=count_failures,
                )
            )
        return categories, unevaluated_slugs, failed

    def __expire_unevaluated_slugs(
        self,
        kind,
        unevaluated_slugs,
        count=True,
        checks="refreshes",
        consequence=" and wildcard discovery can run",
        limit=CATEGORY_LOOKUP_FAILURE_LIMIT,
        label="Category lookups",
    ):
        """`unevaluated_slugs` without the categories that have now stayed
        unevaluated for `limit` refreshes in a row.

        Those are treated as evaluated from then on, so their stale streamers
        are retired and wildcard discovery can run again, until their lookup
        succeeds and the count starts over. `kind` keeps the preferred and
        wildcard passes' counts apart. With count=False (a refresh triggered
        by a config change, not the schedule) a failure does not add to the
        count, so quick edits during an outage cannot use up its allowance; a
        success still resets it.
        """
        streaks = self.category_lookup_failure_streaks
        previous = streaks.get(kind, {})
        step = 1 if count else 0
        current = {slug: previous.get(slug, 0) + step for slug in unevaluated_slugs}
        streaks[kind] = current
        expired = {slug for slug, streak in current.items() if streak >= limit}
        newly_expired = sorted(
            slug for slug in expired if count and current[slug] == limit
        )
        if newly_expired:
            logger.warning(
                f"{label} for {', '.join(newly_expired)} failed "
                f"{limit} {checks} in a row; treating "
                "them as evaluated so their stale streamers can be retired"
                f"{consequence}",
                extra={"emoji": ":warning:", "category_log": True},
            )
        return set(unevaluated_slugs) - expired

    def __unevaluated_filter_category_slugs(self):
        """Category slugs the latest discovery filter call reported as not
        evaluated (its Twitch campaign lookup failed and no other source
        covered them). Empty for a fully evaluated pass."""
        return set(self.twitch.unevaluated_category_slugs)

    def __discover_live_category_streamers(
        self,
        categories,
        drops_enabled,
        limit,
        sort_by,
        tracking=True,
        wildcard=False,
        blacklist=(),
    ):
        """Look up the live channels of each category in turn.

        Returns (usernames, unevaluated_category_slugs, category_slugs_by_username).
        A category whose lookup failed is recorded in
        `unevaluated_category_slugs` (its configured slug and the Twitch game
        slug it resolves to), so the reconcile can keep that category's
        streamers while still retiring stale ones from categories that did
        refresh; channels a paginated lookup found before failing are still
        returned in `usernames`. `category_slugs_by_username` records the
        configured slug each channel was discovered under, for the Streamer.
        `tracking` is False at startup, when nothing is tracked yet and a
        failed category is simply skipped. Otherwise the channels the
        `wildcard` (or preferred) pass tracks for each category, less the
        `blacklist`, are passed along, so a random sort keeps them (#515).
        """
        usernames = []
        unevaluated_category_slugs = set()
        category_slugs_by_username: dict[str, set[str]] = {}
        source = (
            StreamerSource.WILDCARD_CATEGORIES
            if wildcard
            else StreamerSource.CATEGORIES
        )
        for category in categories:
            category_slugs = self.twitch.get_category_slugs([category])
            keep_usernames = (
                self.__tracked_discovery_usernames(
                    source, category_slugs, blacklist=blacklist
                )
                if tracking
                else ()
            )
            try:
                discovered = self.twitch.get_live_streamers_for_category(
                    category,
                    drops_enabled=drops_enabled,
                    limit=limit,
                    sort_by=sort_by,
                    keep_usernames=keep_usernames,
                )
            except CategoryLookupFailedException as error:
                discovered = error.usernames
                unevaluated_category_slugs.update(category_slugs)
                if error.game_slug:
                    unevaluated_category_slugs.add(error.game_slug)
                # A reward campaign's repeat is due before its window closes,
                # which the next ordinary refresh can come after.
                self.twitch.retry_failed_watch_reward_category(
                    set(category_slugs) | {error.game_slug}
                )
                consequence = (
                    "its tracked streamers are kept until the next refresh"
                    if tracking
                    else "it is skipped until the next refresh"
                )
                if discovered:
                    consequence += (
                        f"; the {len(discovered)} live channels found before the "
                        "failure are still added"
                    )
                logger.warning(
                    f"Unable to look up live channels for category "
                    f"'{category}': {error}; {consequence}",
                    extra={"emoji": ":warning:", "category_log": True},
                )
            for username in discovered:
                username = str(username).lower().strip()
                if username:
                    category_slugs_by_username.setdefault(username, set()).update(
                        category_slugs
                    )
            usernames.extend(discovered)
        return usernames, unevaluated_category_slugs, category_slugs_by_username

    def __add_discovered_category_streamers(
        self,
        discovered_usernames,
        blacklist,
        category_chat,
        wildcard=False,
        category_slugs_by_username=None,
        adopt=False,
        errors=None,
    ):
        """Track the discovered channels that aren't tracked yet, and return
        how many it tracked.

        A channel that is tracked when a step of its loading raises counts as
        added and doesn't keep the others from being added: the error is
        logged and appended to `errors`, for the caller to raise, and the
        next refresh finishes the channel (__finish_tracked_streamers, #658).
        An error before that is raised at once, which ends the refresh: the
        channels it would retire next stay while a replacement didn't load.

        A tracked channel the other pass owns is left to it, unless `adopt`
        says that pass's reconcile in this refresh would retire it (its
        source is off, or it found nothing): this pass then owns it, as
        startup would load it, instead of it being dropped until the next
        refresh.
        """
        existing_streamers = {
            streamer.username: streamer for streamer in self.streamers
        }
        blacklist_usernames = {str(username).lower().strip() for username in blacklist}
        category_slugs_by_username = category_slugs_by_username or {}
        added = 0
        for username in dict.fromkeys(discovered_usernames):
            username = username.lower().strip()
            if username in blacklist_usernames:
                continue
            existing = existing_streamers.get(username)
            if existing is not None:
                # Replace rather than accumulate: the categories this pass
                # found the streamer under this cycle are the ones its
                # reconcile should judge it by, and a category it has left
                # must not keep shielding it. Only the pass that owns the
                # streamer records them; the other pass's reconcile never
                # judges it.
                new_slugs = category_slugs_by_username.get(username)
                owner = (
                    StreamerSource.WILDCARD_CATEGORIES
                    if wildcard
                    else StreamerSource.CATEGORIES
                )
                other = (
                    StreamerSource.CATEGORIES
                    if wildcard
                    else StreamerSource.WILDCARD_CATEGORIES
                )
                sources = discovery_sources(existing)
                if adopt and other in sources and StreamerSource.BADGES not in sources:
                    with history_journal.JOURNAL.eligibility_change(existing):
                        existing.from_category = True
                        existing.from_wildcard_category = wildcard
                    existing.discovery_category_slugs = (
                        set(new_slugs) if new_slugs else None
                    )
                elif new_slugs and owner in sources:
                    existing.discovery_category_slugs = set(new_slugs)
                continue

            # The object being loaded, until it is tracked: an error in
            # between undoes what it got, as _add_streamers does (#670).
            loading = None
            try:
                streamer = Streamer(
                    username,
                    settings=(
                        StreamerSettings(chat=category_chat, watch_streak=False)
                        if category_chat is not None
                        else StreamerSettings(watch_streak=False)
                    ),
                    from_category=True,
                    from_wildcard_category=wildcard,
                    discovery_category_slugs=category_slugs_by_username.get(username),
                )
                loading = streamer
                streamer.channel_id = self.twitch.get_channel_id(username)
                streamer.settings = set_default_settings(
                    streamer.settings, Settings.streamer_settings
                )
                streamer.settings.bet = set_default_settings(
                    streamer.settings.bet, Settings.streamer_settings.bet
                )
                if streamer.settings.chat != ChatPresence.NEVER:
                    streamer.irc_chat = ThreadChat(
                        self.username,
                        self.twitch.twitch_login.get_auth_token(),
                        streamer.username,
                    )

                self.twitch.load_channel_points_context(streamer)
                self.twitch.check_streamer_online(streamer)
                existing_streamers[username] = streamer
                added += 1
                self.streamers.append(streamer)
                loading = None
                self.original_streamers.append(_session_baseline(streamer))
                self._record_daily_report_streamers([streamer])
                # Tracked before its subscriptions, so no PubSub message for
                # it is dropped as one for an untracked channel.
                _finish_loading_streamer(self, streamer)
            except StreamerDoesNotExistException:
                if loading is not None:
                    self.__unload_streamer(loading)
                logger.info(
                    f"Streamer {username} does not exist",
                    extra={"emoji": ":cry:"},
                )
            except Exception as error:
                if loading is not None:
                    self.__unload_streamer(loading)
                if username not in existing_streamers:
                    raise
                if errors is not None:
                    errors.append(error)
                logger.warning(
                    f"Unable to finish loading category streamer {username}: "
                    f"{type(error).__name__}: {error}",
                    extra={"emoji": ":warning:", "category_log": True},
                )
        return added

    def __finish_tracked_streamers(self):
        """Finish loading the tracked channels: a step that raised in an
        earlier category refresh or badge check (a PubSub subscription) is
        done now, and nothing is for a channel that is complete (#658).

        Every tracked channel, whatever source has it now: discovery may not
        find an unfinished one again (its lookup failed, or the wildcard pass
        stood down), and one that is configured or followed too no longer
        counts as discovered once it leaves its category. The campaign sync
        worker, too: startup starts it when a channel claims Drops, so one
        that does without a worker means an earlier start failed or was never
        reached. Callers hold config_reload_lock. A check runs this before
        anything else that can fail; with periodic checks off (an interval of
        0), only a config reload does.

        Each error is logged and returned; the other steps still run."""
        errors: list[Exception] = []
        for streamer in list(self.streamers):
            try:
                _finish_loading_streamer(self, streamer)
            except Exception as error:
                errors.append(error)
                logger.warning(
                    f"Unable to finish loading {streamer.username}: "
                    f"{type(error).__name__}: {error}",
                    extra={"emoji": ":warning:", "category_log": True},
                )
        if (
            self.sync_campaigns_thread is None
            and not self._stopping()
            and at_least_one_value_in_settings_is(self.streamers, "claim_drops", True)
        ):
            try:
                self.__start_campaign_sync_worker()
            except Exception as error:
                errors.append(error)
                logger.warning(
                    "Unable to start the Drops campaign sync: "
                    f"{type(error).__name__}: {error}",
                    extra={"emoji": ":warning:", "category_log": True},
                )
        return errors

    def __restored_drops_need_claim_worker(
        self, drops_enabled, categories, wildcard_categories
    ):
        """Whether finished drops restored from an earlier session start the
        inventory claim worker while category discovery tracks no channel.

        True when category Drops are on, categories or wildcard categories
        are configured, the default streamer settings claim drops, at least
        one finished drop was restored, and no channel found by category or
        wildcard-category discovery is among the streamers (badge Drop
        channels don't count: they claim drops and start the worker when
        added). Restored finished drops can keep every category out of
        discovery, leaving no channel to start that worker, and one of them
        may be fully watched but unclaimed, its campaign missing from an
        inventory read, which only that worker's claim pass claims. This
        doesn't check that a restored drop is why discovery found no
        channel, or that its campaign is still running. Claiming has to be
        on by default, as category channels take that setting and the pass
        claims for the whole account."""
        return bool(
            drops_enabled
            and (categories or wildcard_categories)
            and getattr(
                getattr(Settings, "streamer_settings", None), "claim_drops", None
            )
            is True
            and getattr(self.twitch, "restored_finished_drop_ids", None)
            and not self.__discovery_channels_tracked()
        )

    def __discovery_channels_tracked(self):
        """Whether a channel found by category or wildcard-category discovery
        is among the streamers, whichever pass added it. Badge Drop channels
        also carry from_category but aren't counted (see discovery_sources).
        self.streamers is a CopyOnWriteList, so iterating it already reads
        one snapshot and no lock is needed."""
        return any(
            StreamerSource.CATEGORIES in sources
            or StreamerSource.WILDCARD_CATEGORIES in sources
            for sources in map(discovery_sources, list(self.streamers))
        )

    def __start_claim_worker_for_late_restored_drops(
        self, drops_enabled, configured_categories
    ):
        """Start the inventory claim worker for finished drops restored late.

        A finished-drops file unreadable at startup restores its drops on a
        later save, after startup and possibly every category refresh have
        decided not to start that worker. Called from the main loop; the
        config watcher's category refresh adds channels and starts it under
        config_reload_lock, and a reload can turn the Categories source off,
        so everything, the Categories switch included, is read again under
        that lock before starting. Shutdown sets workers_stopping under the
        same lock, so this doesn't start the worker once shutdown began."""
        if not (
            self.sync_campaigns_thread is None
            and self.__restored_drops_need_claim_worker(
                drops_enabled,
                self._enabled_categories(configured_categories),
                self._wildcard_pass_on(),
            )
        ):
            return
        with self.config_reload_lock:
            if not (
                self.sync_campaigns_thread is None
                and not self._stopping()
                and self.__restored_drops_need_claim_worker(
                    drops_enabled,
                    self._enabled_categories(configured_categories),
                    self._wildcard_pass_on(),
                )
            ):
                return
            self.__start_campaign_sync_worker()

    def __refresh_scheduled_categories(self, configured_categories, **options):
        """The main loop's scheduled category refresh.

        The Categories and Wildcard switches are read under
        config_reload_lock: a reload that turned them off while this waited
        for the lock has already retired their channels, and a refresh with
        what was read before would add them back.
        """
        with _config_reload_locked(self):
            if self._stopping():
                # Shutdown took its snapshot under the lock and won't
                # retire a channel discovered after it.
                return
            categories = self._enabled_categories(configured_categories)
            if not (categories or self._wildcard_pass_on()):
                return
            self.__refresh_category_streamers(
                categories=categories,
                wildcard_categories=self.wildcard_categories,
                wildcard_quests=getattr(self, "wildcard_quests", False),
                wildcard_category_limit=self.wildcard_category_limit,
                wildcard_category_streamer_limit=(
                    self.wildcard_category_streamer_limit
                ),
                wildcard_category_pin_active=self.wildcard_category_pin_active,
                **options,
            )

    def __refresh_category_streamers(
        self,
        categories,
        blacklist,
        drops_enabled,
        limit,
        sort_by,
        campaign_order,
        category_chat,
        category_log_level,
        wildcard_categories=False,
        wildcard_category_limit=10,
        wildcard_category_streamer_limit=1,
        wildcard_category_pin_active=True,
        count_failures=True,
        wildcard_quests=False,
    ):
        """Rediscover category streamers and retire stale ones.

        count_failures=False for a refresh a config change triggered: its
        lookup failures do not count toward CATEGORY_LOOKUP_FAILURE_LIMIT
        (see __expire_unevaluated_slugs).

        The wildcard pass runs with either wildcard_categories (every
        category) or wildcard_quests (only the categories of quests outside
        `categories`, when wildcard_categories is off).
        """
        wildcard_scope = _wildcard_discovery_scope(
            bool(wildcard_categories), wildcard_quests is True
        )
        wildcard_pass_on = wildcard_scope is not None
        # Narrowed from every category to quest categories since the last
        # discovery: like turning wildcard_categories off, it retires the
        # wildcard channels now, also when the pass stands down below. It
        # stays a narrowing refresh until a wildcard reconcile retired them
        # with no category left unevaluated (see wildcard_discovery_scope
        # at the end).
        wildcard_narrowed = (
            getattr(self, "wildcard_discovery_scope", None) == "all"
            and wildcard_scope == "quests"
        )
        logger.log(
            category_log_level,
            "Refreshing configured categories and drop campaigns",
            extra={
                "emoji": ":arrows_counterclockwise:",
                "category_log": True,
            },
        )

        # The errors of steps that raised for one channel (its loading, its
        # retirement), already logged. Raised further down: the rest of the
        # refresh still runs (#628, #658).
        errors = self.__finish_tracked_streamers()

        # Force live campaign discovery to run again instead of reusing startup data.
        self.twitch.discovered_open_drop_campaigns = None
        # Fetch the drops inventory once and share it between the preferred
        # and wildcard passes below, instead of each independently fetching
        # it via GraphQL when wildcard triggers this cycle. Matches each
        # function's own early return when drops_enabled is False, so this
        # never fetches something neither pass would have needed.
        discovery_inventory = None
        if drops_enabled and (categories or wildcard_pass_on):
            discovery_inventory = self.twitch.get_drops_inventory()
        # A failed inventory load comes back empty, and both discovery passes
        # then skip and return no categories. That means "not evaluated this
        # cycle", not "gone", so the reconcile calls below must not treat the
        # empty discovery lists as evidence that tracked streamers are stale.
        inventory_unavailable = (
            discovery_inventory is not None
            and not Twitch.drops_inventory_loaded(discovery_inventory)
        )
        # The same goes for a campaign lookup that failed outright (every
        # Twitch campaign source down in one cycle): the filter raises instead
        # of returning an empty list, and this cycle evaluates nothing.
        (
            eligible_categories,
            filter_unevaluated_slugs,
            campaign_lookup_failed,
        ) = self.__lookup_campaign_categories(
            "configured",
            lambda: self.twitch.filter_categories_with_active_drops(
                categories,
                order=campaign_order,
                drops_enabled=drops_enabled,
                inventory=discovery_inventory,
            ),
        )
        # Bounded like every other lookup failure: an outage that never ends
        # (an expired or revoked token breaks the inventory along with the
        # Helix lookups) must not keep stale streamers forever. Past the limit
        # the empty discovery counts as evaluated, so they are retired. Both
        # causes share one count, so outages alternating between them are
        # still cut off.
        discovery_unavailable = bool(
            self.__expire_unevaluated_slugs(
                "discovery",
                (
                    {"category discovery (drops inventory or campaign lookup)"}
                    if inventory_unavailable or campaign_lookup_failed
                    else set()
                ),
                count=count_failures,
            )
        )
        # A failed live-channel lookup for one category is handled per
        # category instead: that category's streamers are excluded from the
        # reconcile below, while the others still retire genuinely stale ones.
        (
            discovered_usernames,
            unevaluated_category_slugs,
            category_slugs_by_username,
        ) = self.__discover_live_category_streamers(
            eligible_categories,
            drops_enabled=drops_enabled,
            limit=limit,
            sort_by=sort_by,
            wildcard=False,
            blacklist=blacklist,
        )
        # Requested categories the campaign lookup could not evaluate (a
        # secondary source covered the others) are not stale either.
        unevaluated_category_slugs |= filter_unevaluated_slugs
        if not discovery_unavailable:
            unevaluated_category_slugs = self.__expire_unevaluated_slugs(
                "preferred", unevaluated_category_slugs, count=count_failures
            )

        added = self.__add_discovered_category_streamers(
            discovered_usernames,
            blacklist,
            category_chat,
            wildcard=False,
            category_slugs_by_username=category_slugs_by_username,
            # With the wildcard pass off (or narrowed to quest categories),
            # the wildcard reconcile below retires every wildcard channel,
            # also one this pass found.
            adopt=not wildcard_pass_on or wildcard_narrowed,
            errors=errors,
        )

        # Wildcard discovery only runs once the preferred pass leaves
        # capacity idle this cycle -- not only when no preferred category has
        # an active campaign at all, but also when one does but produced no
        # live streamer (e.g. the only eligible category has zero live
        # channels right now). If the preferred pass DID produce at least one
        # streamer, the wildcard pass below deliberately stands down (this is
        # the existing traffic safeguard and is unchanged in spirit, just
        # retargeted at actual idle capacity instead of category eligibility
        # alone). Standing down is transient: it means "not evaluated this
        # cycle", not "gone". The wildcard-scoped reconcile/order calls below
        # are skipped for that specific case, so already-tracked wildcard
        # streamers are left completely alone (same connections, same
        # tracking) rather than retired on the basis of an empty discovery
        # list that was never actually populated. Watch-slot priority
        # arbitration already ranks CATEGORIES above WILDCARD_CATEGORIES, so
        # a still-tracked wildcard stream simply loses contested slots to a
        # preferred one without needing to be torn down. They're only retired
        # by a genuine discovery pass that re-evaluates the full eligible set
        # and finds them actually gone -- or immediately, below, if
        # wildcard_categories itself has been turned off (that reconcile
        # still runs unconditionally, same "off means off" semantics as
        # disabling `categories`). Wildcard discovery also stands down when
        # the drops inventory failed to load: it can't evaluate campaigns
        # without it, so its empty result would wrongly retire every tracked
        # wildcard streamer. Likewise when its own campaign lookup fails, and
        # while any preferred category is unevaluated: the preferred pass then
        # found nothing only because it could not look, and wildcard streamers
        # added meanwhile would never be reconciled once it recovers and the
        # wildcard pass stands down again.
        wildcard_discovery_ran = (
            wildcard_pass_on
            and not discovered_usernames
            and not discovery_unavailable
            and not unevaluated_category_slugs
        )
        wildcard_discovered_usernames = []
        unevaluated_wildcard_slugs = set()
        wildcard_slugs_by_username = {}
        wildcard_lookup_failed = False
        if wildcard_discovery_ran:
            pinned_category_slugs = {
                self.twitch.get_game_name_slug(streamer.stream.game_name())
                for streamer in self.streamers
                if streamer.from_wildcard_category is True
                and streamer.is_online
                and streamer.stream.game_name()
            }
            # A streamer whose stream has not reported a game yet is still
            # known by the category it was discovered under.
            tracked_wildcard_slugs = {
                slug
                for streamer in self.streamers
                if streamer.from_wildcard_category is True
                for slug in streamer.discovery_category_slugs or ()
            }
            (
                wildcard_eligible_categories,
                wildcard_filter_unevaluated_slugs,
                wildcard_lookup_failed,
            ) = self.__lookup_campaign_categories(
                "wildcard",
                lambda: self.twitch.get_wildcard_categories_with_active_drops(
                    exclude_category_slugs=self.twitch.get_category_slugs(categories),
                    drops_enabled=drops_enabled,
                    limit=wildcard_category_limit,
                    pinned_category_slugs=pinned_category_slugs,
                    pin_active=wildcard_category_pin_active,
                    inventory=discovery_inventory,
                    refresh_external_catalog=True,
                    tracked_category_slugs=tracked_wildcard_slugs,
                    quests_only=wildcard_scope == "quests",
                ),
                track_failures=True,
                count_failures=count_failures,
            )
            if wildcard_lookup_failed:
                wildcard_discovery_ran = False
            (
                wildcard_discovered_usernames,
                unevaluated_wildcard_slugs,
                wildcard_slugs_by_username,
            ) = self.__discover_live_category_streamers(
                wildcard_eligible_categories,
                drops_enabled=drops_enabled,
                limit=wildcard_category_streamer_limit,
                sort_by=sort_by,
                wildcard=True,
                blacklist=blacklist,
            )
            unevaluated_wildcard_slugs |= wildcard_filter_unevaluated_slugs
            if wildcard_discovery_ran:
                unevaluated_wildcard_slugs = self.__expire_unevaluated_slugs(
                    "wildcard", unevaluated_wildcard_slugs, count=count_failures
                )
        # Narrowing to quest categories doesn't stand down: like turning
        # the switch off, the wildcard reconcile below runs against the
        # empty list and retires every wildcard channel.
        wildcard_standing_down = (
            wildcard_pass_on and not wildcard_discovery_ran and not wildcard_narrowed
        )

        added += self.__add_discovered_category_streamers(
            wildcard_discovered_usernames,
            blacklist,
            category_chat,
            wildcard=True,
            category_slugs_by_username=wildcard_slugs_by_username,
            # The wildcard pass only runs when the preferred one found nothing
            # with every category evaluated, so the preferred reconcile below
            # retires every preferred channel, also one this pass found
            # (Categories turned off, or the channel left its categories).
            adopt=True,
            errors=errors,
        )

        # Keep the previous category set available while replacement channels
        # are initialized so the minute watcher cannot observe a partial refresh.
        # Disabled `categories` still reconciles against the empty list, so
        # turning the setting off retires its streamers even mid-outage.
        if not (categories and discovery_unavailable):
            errors += self.__reconcile_category_streamers(
                discovered_usernames,
                wildcard=False,
                unevaluated_category_slugs=unevaluated_category_slugs,
            )
            self.__order_category_streamers(discovered_usernames, wildcard=False)
        if not wildcard_standing_down:
            errors += self.__reconcile_category_streamers(
                wildcard_discovered_usernames,
                wildcard=True,
                unevaluated_category_slugs=unevaluated_wildcard_slugs,
            )
            self.__order_category_streamers(
                wildcard_discovered_usernames, wildcard=True
            )
        # A narrowing is done only once a wildcard reconcile has run for it
        # with nothing exempt: one that kept a channel because its category
        # went unevaluated keeps the scope "all", so the next refresh
        # narrows again (and, should the pass stand down then, retires every
        # wildcard channel as turning wildcard_categories off does) instead
        # of keeping that channel through every later stand-down.
        wildcard_reconciled_cleanly = (
            not wildcard_standing_down and not unevaluated_wildcard_slugs
        )
        if not wildcard_narrowed or wildcard_reconciled_cleanly:
            self.wildcard_discovery_scope = wildcard_scope

        # Checked after the reconcile above: a channel an earlier pass added
        # and this one kept is still tracked, and one it retired is not. Both
        # callers hold config_reload_lock, under which shutdown sets
        # workers_stopping, so no worker starts once shutdown began.
        if (
            (
                added > 0
                or self.__restored_drops_need_claim_worker(
                    drops_enabled, categories, wildcard_pass_on
                )
            )
            and self.sync_campaigns_thread is None
            and not self._stopping()
        ):
            self.__start_campaign_sync_worker()

        if errors:
            # Before the summaries below, which would read as a success. The
            # watcher tries the saved configuration again on its next poll; a
            # scheduled refresh waits for its next slot. That refresh finishes
            # the channels whose loading raised; the retired ones are out of
            # the lists, so it doesn't retire them twice.
            raise errors[0]

        if discovery_unavailable:
            # Replaces the summary below, which would read "0 active
            # categories" as if discovery had succeeded with nothing to find.
            reason = (
                "drops inventory unavailable"
                if inventory_unavailable
                else "drop campaign lookup failed"
            )
            logger.log(
                category_log_level,
                f"Category discovery skipped: {reason}; "
                "streamers from enabled category settings are kept until the next refresh",
                extra={"emoji": ":pause_button:", "category_log": True},
            )
            return

        unique_wildcard_discovered = len(dict.fromkeys(wildcard_discovered_usernames))
        wildcard_summary = (
            # Distinct from a genuine "0 discovered": nothing was evaluated.
            "wildcard pass stood down (drop campaign lookup failed)"
            if wildcard_lookup_failed
            else (
                f"{unique_wildcard_discovered} wildcard quest streamer(s) discovered"
                if wildcard_scope == "quests"
                else f"{unique_wildcard_discovered} wildcard streamer(s) discovered"
            )
        )
        logger.log(
            category_log_level,
            f"Category refresh complete: {len(eligible_categories)} active categories, "
            f"{wildcard_summary}, {added} new streamers",
            extra={"emoji": ":white_check_mark:", "category_log": True},
        )

    def add_streamers(self, streamers):
        """Add explicitly configured streamers to a running miner."""
        if not self.running or self.ws_pool is None:
            raise RuntimeError("The miner is not ready for live configuration changes")
        # Through _config_reload_locked, so the chat of a channel whose
        # loading raised is stopped once the lock is free and stays pending
        # for shutdown until it has (#607).
        with _config_reload_locked(self):
            if self._stopping():
                # Shutdown took its snapshot under the lock and won't
                # retire a channel added after it.
                return
            tracked_before = {id(streamer) for streamer in self.streamers}
            loaded = False
            try:
                self._add_streamers(streamers)
                loaded = True
            finally:
                # As startup does when a loaded channel claims Drops: with
                # every source off at startup no worker was started, and
                # turning Explicit streamers on is the first chance. Only
                # channels this call appended count (one already tracked
                # was loaded by a source that started the worker if it
                # needed one), including those appended before an error.
                # The watcher's finish_loading starts it for a channel an
                # earlier call appended but couldn't start it for (#607).
                if any(
                    id(streamer) not in tracked_before
                    and streamer.settings.claim_drops is True
                    for streamer in self.streamers
                ):
                    try:
                        self.__start_campaign_sync_worker()
                    except Exception as error:
                        if loaded:
                            raise
                        # Logged, not raised: it would replace the loading
                        # error, which says what kept a channel from
                        # loading (#630).
                        logger.warning(
                            "Unable to start the Drops campaign sync for added "
                            f"channels: {type(error).__name__}: {error}",
                            extra={"emoji": ":warning:"},
                        )

    def finish_loading(self, usernames):
        """Finish loading the tracked channels named, whose STREAMERS
        addition raised in an earlier reload (#607): the daily-report
        baseline and PubSub subscriptions their settings ask for, and the
        campaign sync worker that addition may not have started. Whichever
        source holds them now (STREAMERS again, or Followers that took one
        over). Each step is a no-op where already done, so the watcher calls
        it until it goes through. A name no longer tracked is skipped."""
        if not self.running or self.ws_pool is None:
            raise RuntimeError("The miner is not ready for live configuration changes")
        requested = {str(username).lower().strip() for username in usernames}
        with _config_reload_locked(self):
            if self._stopping():
                return
            finishing = [
                streamer
                for streamer in self.streamers
                if streamer.username in requested
            ]
            for streamer in finishing:
                _finish_loading_streamer(self, streamer)
            if any(streamer.settings.claim_drops is True for streamer in finishing):
                self.__start_campaign_sync_worker()

    def __start_campaign_sync_worker(self):
        """Start the Sync campaigns/inventory worker unless one exists.

        Callers hold config_reload_lock and checked _stopping() under it:
        shutdown sets workers_stopping under that lock, so no worker starts
        once shutdown began."""
        if getattr(self, "sync_campaigns_thread", None) is not None:
            return
        thread = threading.Thread(
            target=self.twitch.sync_campaigns,
            args=(self.streamers,),
            name="Sync campaigns/inventory",
        )
        self.sync_campaigns_thread = thread
        try:
            thread.start()
        except Exception:
            # A thread that never ran would keep every later caller from
            # starting one (#604).
            self.sync_campaigns_thread = None
            raise

    def remove_streamers(self, usernames):
        """Remove explicit streamers from a running miner safely.

        A channel another source still loads (Followers, a category, a badge
        campaign) stays tracked as that source's; the others are retired.

        Every named channel is handled even when a step raises for one of
        them (History, its PubSub topics, its chat, the daily report): the
        other steps and channels still run, a retired channel leaves the
        lists all the same, and the first error is raised once the lists are
        replaced (#605). A half-retired object is never kept, so a channel
        listed in STREAMERS again is built anew, with its History,
        subscriptions and chat, rather than adopted as it is.
        """
        if not self.running or self.ws_pool is None:
            raise RuntimeError("The miner is not ready for live configuration changes")
        requested = {str(username).lower().strip() for username in usernames}
        followed: frozenset[str] = getattr(self, "followed_usernames", frozenset())
        errors: list[Exception] = []
        with _config_reload_locked(self):
            retained = []
            retained_baselines = []
            for index, streamer in enumerate(self.streamers):
                baseline = (
                    self.original_streamers[index]
                    if index < len(self.original_streamers)
                    else _session_baseline(streamer)
                )
                if streamer.username not in requested:
                    retained.append(streamer)
                    retained_baselines.append(baseline)
                    continue
                # A followed channel in STREAMERS was built without
                # from_followers (see mine()).
                followed_only = (
                    streamer.from_followers is not True
                    and streamer.username in followed
                )
                kept = (
                    streamer.from_followers
                    or followed_only
                    or streamer.from_category
                    or streamer.from_badge_campaign
                )
                if kept:
                    # Tracked for that source whatever the steps below do.
                    retained.append(streamer)
                    retained_baselines.append(baseline)
                    try:
                        # A channel kept for Drops leaves History here.
                        with history_journal.JOURNAL.eligibility_change(streamer):
                            streamer.explicitly_configured = False
                            if followed_only:
                                # Its settings stay as STREAMERS gave them
                                # until a restart, as for a channel kept for
                                # Drops.
                                streamer.from_followers = True
                        # Except its watch streak, which follows the source
                        # that keeps it, as startup would build it.
                        _set_watch_streak(
                            streamer,
                            (
                                _followed_watch_streak(self)
                                if streamer.from_followers is True
                                else False
                            ),
                        )
                    except Exception as error:
                        errors.append(error)
                        logger.warning(
                            f"Unable to hand {streamer.username} over to the "
                            f"source that keeps it: {error}",
                            extra={"emoji": ":warning:"},
                        )
                    continue
                streamer.explicitly_configured = False
                # Removed: this object records nothing more, even from a
                # stream refresh or request still in flight. Each step runs
                # even when an earlier one raised, and the channel leaves the
                # lists either way.
                for step, retire in (
                    ("History", history_journal.JOURNAL.retire),
                    ("PubSub topics", self.ws_pool.remove_streamer_topics),
                    ("chat", lambda target: _retire_chat_after_unlock(self, target)),
                ):
                    try:
                        retire(streamer)
                    except Exception as error:
                        errors.append(error)
                        logger.warning(
                            f"Unable to retire the {step} of removed "
                            f"{streamer.username}: {error}",
                            extra={"emoji": ":warning:"},
                        )
                logger.info(
                    f"Removed {streamer.username} from the reloaded configuration",
                    extra={"emoji": ":heavy_minus_sign:"},
                )
            try:
                # Reads the lists before they are replaced.
                self._record_daily_report_retirements(retained)
            except Exception as error:
                errors.append(error)
                logger.warning(
                    f"Unable to record the removed streamers for the daily "
                    f"report: {error}",
                    extra={"emoji": ":warning:"},
                )
            self.streamers[:] = retained
            self.original_streamers[:] = retained_baselines
        if errors:
            # The removed channels are out of the lists: the watcher no
            # longer counts them as STREAMERS entries (see _watch_config).
            raise errors[0]

    def apply_blacklist(self, blacklist, live=None):
        """Apply a reloaded MINE_CONFIG["blacklist"] to a running miner.

        Every tracked channel the list names is retired, whatever source
        loaded it (STREAMERS, Followers, a category or a badge campaign),
        and a watch in progress on it ends: startup would not load it.
        ``live``, the list mine() passes to the scheduled discovery, is
        given the new names under the same lock, so a refresh waiting for
        the lock reads the new list and can't add a retired channel back.
        A channel that left the list is loaded again by its sources: the
        caller reloads them.

        A blacklisted channel leaves the lists even when a step of its
        retirement raises (History, its PubSub topics, its chat): the other
        steps and channels still run, and the first error is raised once
        the lists are replaced. A half-retired object is never kept, so a
        channel taken off the list again is built anew by its source, with
        its History, subscriptions and chat, rather than adopted as it is.
        """
        if not self.running or self.ws_pool is None:
            raise RuntimeError("The miner is not ready for live configuration changes")
        names = [
            username
            for username in dict.fromkeys(
                str(username).lower().strip() for username in blacklist or []
            )
            if username
        ]
        blocked = set(names)
        with _config_reload_locked(self):
            if self._stopping():
                return
            if live is not None:
                live[:] = names
            self.badge_drop_blacklist = set(blocked)
            followed = getattr(self, "followed_usernames", None)
            if followed:
                self.followed_usernames = frozenset(followed - blocked)
            retained = []
            retained_baselines = []
            removed = []
            errors: list[Exception] = []
            for index, streamer in enumerate(self.streamers):
                baseline = (
                    self.original_streamers[index]
                    if index < len(self.original_streamers)
                    else _session_baseline(streamer)
                )
                if streamer.username not in blocked:
                    retained.append(streamer)
                    retained_baselines.append(baseline)
                    continue
                # Leave its source flags alone while it is still in the list,
                # as the other retirements do: a flagless channel would count
                # as a configured one. Removed: this object records nothing
                # more, and a watch in progress credits nothing more.
                for step, retire in (
                    ("History", history_journal.JOURNAL.retire),
                    ("PubSub topics", self.ws_pool.remove_streamer_topics),
                    ("chat", lambda target: _retire_chat_after_unlock(self, target)),
                ):
                    try:
                        retire(streamer)
                    except Exception as error:
                        errors.append(error)
                        logger.warning(
                            f"Unable to retire the {step} of blacklisted "
                            f"{streamer.username}: {error}",
                            extra={"emoji": ":warning:"},
                        )
                removed.append(streamer.username)
            try:
                # Reads the lists before they are replaced.
                self._record_daily_report_retirements(retained)
            except Exception as error:
                errors.append(error)
                logger.warning(
                    f"Unable to record the blacklisted streamers for the daily "
                    f"report: {error}",
                    extra={"emoji": ":warning:"},
                )
            self.streamers[:] = retained
            self.original_streamers[:] = retained_baselines
        if removed:
            logger.info(
                "Blacklisted in the reloaded configuration; removed: "
                + ", ".join(removed),
                extra={"emoji": ":heavy_minus_sign:"},
            )
        if errors:
            # The watcher retries this saved configuration on its next poll.
            raise errors[0]

    def _enabled_categories(self, categories):
        """The categories to mine: none while the Categories source is off."""
        if getattr(self, "categories_enabled", True) is not True:
            return []
        return categories

    def _wildcard_pass_on(self):
        """Whether the wildcard-category pass runs at all: for every category
        (wildcard_categories) or only for the categories of quests outside
        `categories` (wildcard_quests alone, see _wildcard_quests_only)."""
        return (
            getattr(self, "wildcard_categories", False) is True
            or getattr(self, "wildcard_quests", False) is True
        )

    def _wildcard_quests_only(self):
        """Whether the wildcard pass is limited to quest categories:
        wildcard_quests on and wildcard_categories off. With
        wildcard_categories on, the full pass already includes them."""
        return (
            getattr(self, "wildcard_quests", False) is True
            and getattr(self, "wildcard_categories", False) is not True
        )

    def _followers_source_enabled(self):
        return _followers_get_watch_streaks(self)

    def _add_streamers(self, streamers):
        existing = {streamer.username for streamer in self.streamers}
        for configured in streamers:
            # The object being loaded, from when History records it again
            # until it is tracked: an error in between undoes what this
            # channel got (#607).
            loading = None
            username = (
                configured.username
                if isinstance(configured, Streamer)
                else str(configured).lower().strip()
            )
            if username in existing:
                # Already tracked from followers, a category or a badge
                # campaign: mark it configured so a later refresh of that
                # source does not retire a channel the user now lists.
                for tracked in self.streamers:
                    if tracked.username == username:
                        # A Drops channel now listed joins History.
                        with history_journal.JOURNAL.eligibility_change(tracked):
                            tracked.explicitly_configured = True
                        # Its other settings stay until a restart, but its
                        # watch streak is the one STREAMERS gives it, as
                        # startup would build it: the source it came from
                        # may have turned it off.
                        _set_watch_streak(tracked, _configured_watch_streak(configured))
                continue
            try:
                streamer = (
                    _streamer_to_mine(configured)
                    if isinstance(configured, Streamer)
                    else Streamer(username)
                )
                streamer.explicitly_configured = True
                # Tracked again: History records this object again, also
                # one removed earlier and passed back in.
                loading = streamer
                history_journal.JOURNAL.reinstate(streamer)
                # Same durable streak state as streamers built at startup.
                streamer.watch_streak_cache = getattr(self, "watch_streak_cache", None)
                streamer.channel_id = self.twitch.get_channel_id(username)
                streamer.settings = set_default_settings(
                    streamer.settings, Settings.streamer_settings
                )
                streamer.settings.bet = set_default_settings(
                    streamer.settings.bet, Settings.streamer_settings.bet
                )
                if streamer.settings.chat != ChatPresence.NEVER:
                    streamer.irc_chat = ThreadChat(
                        self.username,
                        self.twitch.twitch_login.get_auth_token(),
                        streamer.username,
                    )
                self.twitch.load_channel_points_context(streamer)
                self.twitch.check_streamer_online(streamer)
                # An object added back can still be online from before it was
                # removed, with no transition for the check to record.
                history_journal.JOURNAL.record_live(streamer)
                self.streamers.append(streamer)
                self.original_streamers.append(_session_baseline(streamer))
                # Tracked, before its subscriptions, so no PubSub message for
                # it is dropped as one for an untracked channel. An error
                # from here on leaves it tracked, and the watcher has
                # finish_loading finish it.
                loading = None
                existing.add(username)
                _finish_loading_streamer(self, streamer)
                logger.info(
                    f"Added {streamer.username} from the reloaded configuration",
                    extra={"emoji": ":heavy_plus_sign:"},
                )
            except StreamerDoesNotExistException:
                logger.info(
                    f"Streamer {username} does not exist",
                    extra={"emoji": ":cry:"},
                )
            except Exception:
                if loading is not None:
                    self.__unload_streamer(loading)
                raise

    def __unload_streamer(self, streamer):
        """Undo what _add_streamers, or category or badge discovery (#670),
        gave a channel whose loading raised before it was tracked (#607):
        the `live` History recorded when the online check found it live, and
        its chat. Nothing else reached it, so the retry (of the same save, or
        the next check) loads it from the start, and History keeps no retired
        record of it (each retry builds a new object). Each step runs even
        when another raises; the caller handles the loading error."""
        steps = []
        if getattr(streamer, "is_online", False) is True:
            # Before explicitly_configured goes: History only writes it for
            # a channel it records.
            steps.append(lambda: history_journal.JOURNAL.record_untracked(streamer))
        steps.append(lambda: _retire_chat_after_unlock(self, streamer))
        for step in steps:
            try:
                step()
            except Exception as error:
                logger.debug(
                    "Undoing the loading of %s: %s",
                    streamer.username,
                    type(error).__name__,
                )
        streamer.explicitly_configured = False

    def refresh_categories(self, mine_config):
        """Apply the current configured category list to a running miner."""
        with _config_reload_locked(self):
            if self._stopping():
                # A reload the watcher applies after shutdown began (also
                # one that waited for a deferred chat retirement): shutdown
                # won't retire a channel discovered after its snapshot.
                return
            self.twitch.category_drops_override_streamers = (
                mine_config.get("category_drops_override_streamers", False) is True
            )
            self.categories_enabled = (
                mine_config.get("categories_enabled", True) is True
            )
            categories = self._enabled_categories(mine_config.get("categories", []))
            self.twitch.resolve_category_game_slugs(categories)
            self.twitch.configured_category_slugs = self.twitch.get_category_slugs(
                categories
            )
            self.wildcard_categories = (
                mine_config.get("wildcard_categories", False) is True
            )
            self.wildcard_quests = mine_config.get("wildcard_quests", False) is True
            self.wildcard_category_limit = _normalize_wildcard_category_positive_int(
                mine_config.get("wildcard_category_limit", 10),
                "wildcard_category_limit",
                10,
            )
            self.wildcard_category_streamer_limit = (
                _normalize_wildcard_category_positive_int(
                    mine_config.get("wildcard_category_streamer_limit", 1),
                    "wildcard_category_streamer_limit",
                    1,
                )
            )
            self.wildcard_category_pin_active = (
                mine_config.get("wildcard_category_pin_active", True) is True
            )
            self.__refresh_category_streamers(
                categories=categories,
                blacklist=mine_config.get("blacklist", []),
                drops_enabled=mine_config.get("category_drops_enabled", True),
                limit=mine_config.get("category_limit", 30),
                sort_by=mine_config.get("category_sort", "VIEWERS_DESC"),
                campaign_order=mine_config.get(
                    "category_campaign_order", CategoryCampaignOrder.ORDER
                ),
                category_chat=mine_config.get("category_chat"),
                category_log_level=mine_config.get("category_log_level", logging.INFO),
                wildcard_categories=self.wildcard_categories,
                wildcard_category_limit=self.wildcard_category_limit,
                wildcard_category_streamer_limit=(
                    self.wildcard_category_streamer_limit
                ),
                wildcard_category_pin_active=self.wildcard_category_pin_active,
                count_failures=False,
                wildcard_quests=self.wildcard_quests,
            )

    def refresh_followers(self, mine_config, reload=False):
        """Apply MINE_CONFIG["followers"] and ["followers_watch_streak"] to a
        running miner, the way a restart with them loads followed channels.

        ``reload`` loads the follow list again while Followers stays on, as
        when channels left the blacklist: the ones followed are loaded, and
        the ones another source loaded are marked followed. It only adds:
        a tracked channel Twitch no longer lists as followed keeps
        from_followers until Followers is turned off (or a restart).

        Turned on, it loads the followed channels that aren't tracked yet and
        marks the ones another source already loaded as followed. Turned off,
        it retires the channels only Followers loaded; one another source
        still loads stays under that source. Followed channels that aren't
        in STREAMERS get their watch streak from the current setting.

        Returns False when the follow list couldn't be loaded, so the next
        reload tries again: turned on, Followers stays off with nothing
        loaded; reloaded, it stays on with what it had. Also False when a
        followed channel couldn't be tracked (it is taken out again) or the
        campaign sync worker for them didn't start: Followers stays on with
        the others, and the next reload reads the list again. True otherwise.
        """
        if not self.running or self.ws_pool is None:
            raise RuntimeError("The miner is not ready for live configuration changes")
        enabled = mine_config.get("followers", False) is True
        # Only a change of the switch reloads the followed channels: a
        # failed request returns none, which must not retire the followed
        # channels when only followers_watch_streak changed.
        switched = enabled != (getattr(self, "followers_enabled", False) is True)
        applied = True
        followed = []
        reload = reload is True and enabled and not switched
        if (switched and enabled) or reload:
            blacklist = {
                str(username).lower().strip()
                for username in mine_config.get("blacklist", []) or []
            }
            # A request to Twitch, so made before taking the lock.
            followers_array = self.twitch.get_followers(
                order=mine_config.get("followers_order", FollowersOrder.ASC),
                none_on_error=True,
            )
            if followers_array is None and reload:
                # Followers stays on with what it loaded; False tells the
                # watcher to try again at the next config reload.
                logger.warning(
                    "Unable to load the followed channels again after the "
                    "blacklist changed; the next config reload tries again",
                    extra={"emoji": ":warning:"},
                )
                reload = applied = False
            elif followers_array is None:
                # Unlike startup, which goes on with none: turned on with
                # nothing loaded, the switch would show no change to the
                # next reload, which then wouldn't load them either.
                logger.warning(
                    "Unable to load the followed channels; Followers stays off "
                    "until the next config reload tries again",
                    extra={"emoji": ":warning:"},
                )
                switched = applied = False
            else:
                logger.info(
                    f"Load {len(followers_array)} followers from your profile!",
                    extra={"emoji": ":clipboard:"},
                )
                followed = [
                    username
                    for username in dict.fromkeys(
                        str(username).lower().strip() for username in followers_array
                    )
                    if username and username not in blacklist
                ]
        setting = mine_config.get("followers_watch_streak")
        to_build = []
        generation = None
        errors: list[Exception] = []
        # Followed channels that couldn't be loaded: logged, and False is
        # returned, so the watcher's next reload reads the list again.
        load_errors: list[Exception] = []
        with _config_reload_locked(self):
            self.followers_watch_streak = None if setting is None else setting is True
            if switched:
                self.followers_enabled = enabled
                self.followed_usernames = frozenset(followed)
                generation = self.followers_generation = (
                    getattr(self, "followers_generation", 0) + 1
                )
                if enabled:
                    to_build = self.__adopt_followed_streamers(followed)
                else:
                    self.__retire_followed_streamers(errors)
            elif reload and not self._stopping():
                self.followed_usernames = frozenset(followed)
                generation = self.followers_generation = (
                    getattr(self, "followers_generation", 0) + 1
                )
                to_build = self.__adopt_followed_streamers(followed)
            if getattr(self, "followers_enabled", False) is True:
                # Also for channels an earlier reload tracked, if the worker
                # didn't start then, whatever this one's follow list did.
                self.__start_followed_drops_worker(load_errors)
            try:
                self.__apply_followed_watch_streaks()
            except Exception as error:
                # The retry sets them again (#629).
                errors.append(error)
                logger.warning(
                    f"Unable to apply the Followers watch streak setting: {error}",
                    extra={"emoji": ":warning:"},
                )

        if errors:
            # The watcher retries this saved configuration on its next poll.
            raise errors[0]
        if to_build:
            # The new channels are built without the lock (each makes
            # requests to Twitch), then tracked under it if Followers is
            # still on from this reload. A built channel isn't checked
            # online until it is tracked, so one that isn't tracked is left
            # without a chat, History record or websocket topic.
            built = self.__build_followed_streamers(to_build, generation)
            added = []
            if built:
                with _config_reload_locked(self):
                    added = self.__track_followed_streamers(
                        built, generation, load_errors
                    )
            self.__finish_followed_streamers(added)
        return False if load_errors else applied

    def __apply_followed_watch_streaks(self):
        """Give the followed channels not in STREAMERS the Followers watch
        streak, and the other discovered ones none, as startup builds them:
        one Followers had also loaded still has its streak when Followers is
        turned off (under the lock)."""
        watch_streak = _followed_watch_streak(self)
        for streamer in self.streamers:
            if streamer.explicitly_configured is True:
                continue
            if streamer.from_followers is True:
                _set_watch_streak(streamer, watch_streak)
            elif streamer.from_category or streamer.from_badge_campaign:
                _set_watch_streak(streamer, False)

    def __followers_load_current(self, generation):
        """Whether Followers is still on from the reload of `generation`."""
        return (
            getattr(self, "followers_enabled", False) is True
            and getattr(self, "followers_generation", 0) == generation
        )

    def __retire_followed_streamers(self, errors):
        """Followers turned off: retire the channels only it loaded.

        A channel leaves the lists even when a step of its retirement raises
        (History, its PubSub topics, its chat): the other steps and channels
        still run, and each error is logged and appended to `errors`: the
        caller raises only the first, once the lock is released. A
        half-retired object is never kept, so turning Followers on again
        builds it anew rather than adopting it as it is (#604)."""
        retained = []
        retained_baselines = []
        removed = []
        for index, streamer in enumerate(self.streamers):
            baseline = (
                self.original_streamers[index]
                if index < len(self.original_streamers)
                else _session_baseline(streamer)
            )
            if streamer.from_followers is not True:
                retained.append(streamer)
                retained_baselines.append(baseline)
                continue
            if (
                streamer.explicitly_configured
                or streamer.from_category
                or streamer.from_badge_campaign
            ):
                # Still loaded by another source: it stays under that one.
                try:
                    with history_journal.JOURNAL.eligibility_change(streamer):
                        streamer.from_followers = False
                except Exception as error:
                    streamer.from_followers = False
                    errors.append(error)
                    logger.warning(
                        f"Unable to update the History of followed channel "
                        f"{streamer.username}, kept for another source: {error}",
                        extra={"emoji": ":warning:"},
                    )
                # refresh_followers sets its watch streak next.
                retained.append(streamer)
                retained_baselines.append(baseline)
                continue
            # Leave its from_followers alone while it is still in the list,
            # as the other retirements do: a flagless channel would count as
            # a configured one.
            for step, retire in (
                ("History", history_journal.JOURNAL.retire),
                ("PubSub topics", _ws_pool(self).remove_streamer_topics),
                ("chat", lambda target: _retire_chat_after_unlock(self, target)),
            ):
                try:
                    retire(streamer)
                except Exception as error:
                    errors.append(error)
                    logger.warning(
                        f"Unable to retire the {step} of followed channel "
                        f"{streamer.username}: {error}",
                        extra={"emoji": ":warning:"},
                    )
            removed.append(streamer.username)
        try:
            # Reads the lists before they are replaced.
            self._record_daily_report_retirements(retained)
        except Exception as error:
            errors.append(error)
            logger.warning(
                f"Unable to record the retired followed channels for the daily "
                f"report: {error}",
                extra={"emoji": ":warning:"},
            )
        self.streamers[:] = retained
        self.original_streamers[:] = retained_baselines
        if removed:
            logger.info(
                "Followed channels turned off; removed: " + ", ".join(removed),
                extra={"emoji": ":heavy_minus_sign:"},
            )

    def __adopt_followed_streamers(self, followed):
        """Followers turned on (under the lock): mark the followed channels
        another source loaded as followed, and return the others, to build."""
        if self._stopping():
            # Shutdown retires the chats of the channels it finds tracked.
            return []
        tracked = {streamer.username: streamer for streamer in self.streamers}
        to_build = []
        for username in followed:
            streamer = tracked.get(username)
            if streamer is None:
                to_build.append(username)
            else:
                self.__adopt_followed_streamer(streamer)
        return to_build

    @staticmethod
    def __adopt_followed_streamer(streamer):
        if streamer.explicitly_configured or streamer.from_followers:
            # Startup builds a followed channel in STREAMERS as a configured
            # one; followed_usernames keeps it if it leaves STREAMERS.
            return
        # Loaded from a category or a badge campaign: now also followed, so a
        # refresh of that source no longer retires it.
        with history_journal.JOURNAL.eligibility_change(streamer):
            streamer.from_followers = True

    def __build_followed_streamers(self, usernames, generation):
        """Build the followed channels to track, without the lock. Stops
        once shutdown begins or another reload turns the switch."""
        built = []
        for username in usernames:
            if self._stopping() or not self.__followers_load_current(generation):
                break
            streamer = self.__build_followed_streamer(username)
            if streamer is not None:
                built.append(streamer)
        return built

    def __track_followed_streamers(self, built, generation, errors):
        """Track the followed channels built for the reload of `generation`
        (under the lock). Returns the ones tracked; the error of each one
        that couldn't be is appended to `errors`."""
        if self._stopping() or not self.__followers_load_current(generation):
            # Shutdown retires the chats of the channels it finds tracked,
            # and a reload that turned Followers off has retired the followed
            # ones: the channels built are dropped, with nothing to undo.
            logger.debug(
                f"Not tracking {len(built)} followed channels loaded: "
                + (
                    "the miner is stopping"
                    if self._stopping()
                    else "Followers was turned off meanwhile"
                )
            )
            return []
        tracked = {streamer.username: streamer for streamer in self.streamers}
        added = []
        for streamer in built:
            existing = tracked.get(streamer.username)
            if existing is not None:
                # Loaded by another source while it was built: that one stays,
                # now also followed.
                self.__adopt_followed_streamer(existing)
                continue
            try:
                self.__track_streamer(streamer)
            except Exception as error:
                # Taken out again; the others are still tracked. The caller
                # returns False once they are finished loading, so the
                # watcher's next reload reads the follow list again (#604).
                errors.append(error)
                logger.warning(
                    f"Unable to load followed channel {streamer.username}: {error}",
                    extra={"emoji": ":warning:"},
                )
                continue
            tracked[streamer.username] = streamer
            added.append(streamer)
        # followers_watch_streak may have changed while they were built.
        self.__apply_followed_watch_streaks()
        if added:
            logger.info(
                "Followed channels turned on; added: "
                + ", ".join(streamer.username for streamer in added),
                extra={"emoji": ":heavy_plus_sign:"},
            )
        self.__start_followed_drops_worker(errors)
        return added

    def __start_followed_drops_worker(self, errors):
        """Start the Sync campaigns/inventory worker when a tracked followed
        channel claims Drops and none runs, as startup does (under the
        lock). Also for channels an earlier reload tracked whose worker
        failed to start. An error is logged and appended to `errors`."""
        if getattr(self, "sync_campaigns_thread", None) is not None or (
            self._stopping()
        ):
            return
        if not any(
            streamer.from_followers is True and streamer.settings.claim_drops is True
            for streamer in self.streamers
        ):
            return
        try:
            self.__start_campaign_sync_worker()
        except Exception as error:
            errors.append(error)
            logger.warning(
                f"Unable to start the Drops campaign sync for followed channels: "
                f"{error}",
                extra={"emoji": ":warning:"},
            )

    def __finish_followed_streamers(self, added):
        """Finish loading the channels Followers just tracked, without the
        lock: claim a waiting bonus and check them online.

        One a reload retired meanwhile is skipped. One retired while it is
        checked records nothing in History (it is retired there first), and
        its chat stays stopped: retirement sets the chat's retired flag, or
        stops a chat this check started.
        """
        for streamer in added:
            if self._stopping():
                break
            if not any(tracked is streamer for tracked in self.streamers):
                continue
            try:
                # As startup loads it: claims a waiting bonus too.
                self.twitch.load_channel_points_context(streamer)
                self.twitch.check_streamer_online(streamer)
            except Exception as error:
                logger.warning(
                    f"Unable to load followed channel {streamer.username}: {error}",
                    extra={"emoji": ":warning:"},
                )

    def __build_followed_streamer(self, username):
        """Load a followed channel as startup does, to be tracked.

        Returns the streamer, or None when it couldn't be loaded. It is built
        without config_reload_lock, and may then be dropped, so it is not
        checked online here: that can join its chat and write History. The
        check runs once it is tracked.
        """
        try:
            streamer = Streamer(username, from_followers=True)
            streamer.explicitly_configured = False
            streamer.watch_streak_cache = getattr(self, "watch_streak_cache", None)
            streamer.channel_id = self.twitch.get_channel_id(username)
            streamer.settings = set_default_settings(
                streamer.settings, Settings.streamer_settings
            )
            streamer.settings.bet = set_default_settings(
                streamer.settings.bet, Settings.streamer_settings.bet
            )
            if streamer.settings.chat != ChatPresence.NEVER:
                streamer.irc_chat = ThreadChat(
                    self.username,
                    self.twitch.twitch_login.get_auth_token(),
                    streamer.username,
                )
            if _followed_watch_streak(self) is False:
                streamer.settings.watch_streak = False
            # Before it is tracked: its balance is the session's baseline.
            # The bonus claim and goal contributions wait until it is.
            self.twitch.load_channel_points_context(streamer, claim=False)
            return streamer
        except StreamerDoesNotExistException:
            logger.info(
                f"Streamer {username} does not exist",
                extra={"emoji": ":cry:"},
            )
        except Exception as error:
            logger.warning(
                f"Unable to add followed channel {username}: {error}",
                extra={"emoji": ":warning:"},
            )
        return None

    def __track_streamer(self, streamer):
        """Add a loaded streamer to the running miner (under the lock).

        If a step raises (a PubSub subscription, for example), the streamer
        is taken out again before the error propagates: a half-tracked
        object would be adopted as it is by a retry, without its topics
        (#604)."""
        self.streamers.append(streamer)
        self.original_streamers.append(_session_baseline(streamer))
        try:
            self._record_daily_report_streamers([streamer])
            history_journal.JOURNAL.record_live(streamer)
            self.__subscribe_streamer_topics(streamer)
        except Exception:
            self.__untrack_streamer(streamer)
            raise

    def __untrack_streamer(self, streamer):
        """Undo a __track_streamer that raised (under the lock). Every step
        runs even when another raises; those errors are only logged, as
        the caller raises the one that made it fail."""
        retained = []
        retained_baselines = []
        for index, tracked in enumerate(self.streamers):
            if tracked is streamer:
                continue
            retained.append(tracked)
            retained_baselines.append(
                self.original_streamers[index]
                if index < len(self.original_streamers)
                else _session_baseline(tracked)
            )
        for step, retire in (
            ("History", history_journal.JOURNAL.retire),
            ("PubSub topics", _ws_pool(self).remove_streamer_topics),
            # A topic subscribed before the failure can already have started
            # an online check on another thread, which may join the chat.
            ("chat", lambda target: _retire_chat_after_unlock(self, target)),
            ("daily report", lambda _: self._record_daily_report_retirements(retained)),
        ):
            try:
                retire(streamer)
            except Exception as error:
                logger.warning(
                    f"Unable to undo the {step} of {streamer.username}, which "
                    f"couldn't be loaded: {error}",
                    extra={"emoji": ":warning:"},
                )
        self.streamers[:] = retained
        self.original_streamers[:] = retained_baselines

    def __subscribe_streamer_topics(self, streamer):
        _ws_pool(self).submit(PubsubTopic("video-playback-by-id", streamer=streamer))
        if streamer.settings.follow_raid is True:
            _ws_pool(self).submit(PubsubTopic("raid", streamer=streamer))
        if streamer.settings.make_predictions is True:
            _ws_pool(self).submit(
                PubsubTopic("predictions-channel-v1", streamer=streamer)
            )
        if streamer.settings.claim_moments is True:
            _ws_pool(self).submit(
                PubsubTopic("community-moments-channel-v1", streamer=streamer)
            )
        if streamer.settings.community_goals is True:
            _ws_pool(self).submit(
                PubsubTopic("community-points-channel-v1", streamer=streamer)
            )
        self.__subscribe_user_drop_events()

    def refresh_badge_drops(self, mine_config, check=False):
        """Apply MINE_CONFIG["auto_mine_badge_drops"] to a running miner.

        Turned off, the channels only a badge campaign loaded are retired
        and a check still running adds none. Turned on, a check runs now,
        as one runs at startup. With `check`, a check also runs now while it
        stays on: another source retired channels, and badge discovery skips
        a channel another source has loaded without noting it, so startup
        would load one of them as a badge channel.

        Turned off, no later badge check finishes a channel whose loading
        raised and which another source keeps, so that is tried here, on
        every call (#658). The errors of steps that raise again are logged
        and returned, not raised: the watcher first applies the rest of the
        saved configuration, then calls this again on its next poll.
        """
        if not self.running or self.ws_pool is None:
            raise RuntimeError("The miner is not ready for live configuration changes")
        enabled = mine_config.get("auto_mine_badge_drops", False) is True
        errors: list[Exception] = []
        with _config_reload_locked(self):
            was_enabled = self.auto_mine_badge_drops is True
            self.auto_mine_badge_drops = enabled
            if not enabled and not self._stopping():
                errors = self.__finish_tracked_streamers()
            if was_enabled and not enabled:
                self.__reconcile_badge_campaign_streamers(
                    [],
                    earned_badge_changed=False,
                    reason="Badge campaigns turned off",
                )
        if enabled and (check or not was_enabled):
            self.__start_badge_check()
        return errors

    def end(self, signum, frame):
        if not self.running:
            return

        logger.info("CTRL+C Detected! Please wait just a moment!")

        self.__stop_workers()
        self.__print_report()

        # Stop the queue listener to make sure all messages have been logged
        self.queue_listener.stop()

        sys.exit(0)

    def __stop_workers(self):
        stopping = getattr(self, "workers_stopping", None)
        if stopping is not None:
            # Set under config_reload_lock: a path that checks _stopping()
            # under that lock and then starts a worker or adds channels
            # (e.g. the inventory claim worker) either finished before this,
            # and shutdown below sees what it started, or sees the flag and
            # starts nothing. __stop_workers_now waits for this lock anyway,
            # and it is an RLock, so end() running as a signal handler on a
            # thread that holds it doesn't deadlock. Held only for the set(),
            # so no other lock is taken while it is held.
            reload_lock = getattr(self, "config_reload_lock", None)
            with reload_lock if reload_lock is not None else contextlib.nullcontext():
                stopping.set()
        try:
            self.__stop_workers_now()
        finally:
            stopped = getattr(self, "workers_stopped", None)
            if stopped is not None:
                stopped.set()

    def __stop_workers_now(self):
        self.__stop_finished_drops_saver()
        self.__save_daily_report_state_safely(retire_all=True)
        self.save_finished_drops()
        # Snapshot: the badge Drop thread may still be retiring streamers.
        # Taken under config_reload_lock, so a badge check or reload that is
        # adding channels finishes first and is in it, and one that takes
        # the lock later sees workers_stopping and adds none.
        reload_lock = getattr(self, "config_reload_lock", None)
        with reload_lock if reload_lock is not None else contextlib.nullcontext():
            streamers = list(self.streamers)
            # Retired by a reload that hasn't finished stopping them (it does
            # that once it released the lock), also the one it is stopping
            # now: stopped and waited for here as well.
            retired_chats = _pending_chat_retirements(self)
        for irc_chat in retired_chats:
            _stop_pending_chat(self, irc_chat, timeout=10)
        for streamer in streamers:
            if (
                streamer.irc_chat is not None
                and streamer.settings.chat != ChatPresence.NEVER
            ):
                # Retire rather than leave: leave_chat() swaps in a fresh
                # ThreadChat, which an online/offline update still in flight
                # could start after shutdown has passed this streamer.
                streamer.retire_chat(timeout=10)

        self.running = self.twitch.running = False
        self.drop_badge_catalog_stop_event.set()
        # Drop claim threads start no new claim and stop waiting to claim.
        stop_claims = getattr(self.twitch, "stop_drop_claim_workers", None)
        if stop_claims is not None:
            stop_claims()
        if self.ws_pool is not None:
            self.ws_pool.end()

        if (
            self.minute_watcher_thread is not None
            and self.minute_watcher_thread.is_alive()
        ):
            self.minute_watcher_thread.join(timeout=60)
            if self.minute_watcher_thread.is_alive():
                logger.warning(
                    "Minute watcher thread did not stop in time, continuing shutdown anyway"
                )

        if (
            self.sync_campaigns_thread is not None
            and self.sync_campaigns_thread.is_alive()
        ):
            self.sync_campaigns_thread.join(timeout=60)
            if self.sync_campaigns_thread.is_alive():
                logger.warning(
                    "Sync campaigns thread did not stop in time, continuing shutdown anyway"
                )

        # Started by the two threads above, so looked for after them. A
        # claim Twitch is still answering would otherwise be cut off by the
        # exit, or be recorded after the report state is saved for the last
        # time at the end of this method.
        reward_claim_thread = getattr(self.twitch, "watch_reward_claim_thread", None)
        if reward_claim_thread is not None and reward_claim_thread.is_alive():
            reward_claim_thread.join(timeout=60)
            if reward_claim_thread.is_alive():
                logger.warning(
                    "Reward campaign claim thread did not stop in time, continuing shutdown anyway"
                )

        # Claims started by a PubSub drop-claim event or a drop that reached
        # 100% (the threads above can start them, so waited for after them).
        # A claim Twitch is still answering is finished and recorded before
        # the History journal stops below.
        join_claims = getattr(self.twitch, "join_drop_claim_workers", None)
        if join_claims is not None:
            still_running = join_claims(timeout=60)
            if still_running:
                logger.warning(
                    "Drop claim threads did not stop in time, continuing shutdown "
                    f"anyway: {', '.join(still_running)}"
                )

        if (
            self.drop_badge_catalog_thread is not None
            and self.drop_badge_catalog_thread.is_alive()
        ):
            self.drop_badge_catalog_thread.join(timeout=30)
        self.__join_badge_checks(timeout=30)

        # Check if all the mutex are unlocked.
        # Prevent breaks of .json file
        for streamer in streamers:
            if streamer.mutex.locked():
                # Bounded, unlike a bare acquire() - a save still in
                # progress (e.g. a slow/hung disk write, or another thread
                # queued behind it on the shared ANALYTICS_FILE_MUTEX) must
                # not be able to hang shutdown forever, the same as every
                # other join in this method already tolerates its thread
                # not stopping in time.
                if streamer.mutex.acquire(timeout=30):
                    streamer.mutex.release()
                else:
                    logger.warning(
                        f"Mutex for {streamer} did not release in time, "
                        "continuing shutdown anyway"
                    )

        # The workers above no longer write History records: end the journal
        # run (after a bet or goal contribution still being made, which
        # end() above did not cancel), then let History import the rest.
        self.__stop_history_journal()

        self.__save_daily_report_state_safely(retire_all=True)
        self.save_finished_drops()

    @staticmethod
    def __start_history_journal():
        try:
            from TwitchChannelPointsMiner.history import start_journal

            start_journal()
        except Exception:
            logger.warning("Unable to start the History journal", exc_info=True)

    def __list_history_streamers(self):
        """Tell History which streamers it records, for its import of the
        analytics JSON."""

        try:
            from TwitchChannelPointsMiner.history import set_history_streamers

            set_history_streamers(self.__history_streamer_names)
        except Exception:
            logger.warning("Unable to list the streamers for History", exc_info=True)

    def __history_streamer_names(self):
        """The usernames History records; called from the History thread.
        None until the streamers have loaded."""

        if not getattr(self, "history_streamers_loaded", False):
            return None
        return [
            streamer.username
            for streamer in list(self.streamers)
            if history_journal.JOURNAL.eligible(streamer)
        ]

    @staticmethod
    def __stop_history_journal():
        try:
            from TwitchChannelPointsMiner.history import stop_history, stop_journal

            stop_journal()
            stop_history()
        except Exception:
            logger.warning("Unable to stop History", exc_info=True)

    def _finished_drops_changed(self):
        """Wake the saver (starting it the first time). Called by Twitch with
        its inventory or claim lock possibly held, so it never waits for a
        save or for disk I/O: the saver saves on its own thread, and
        finished_drops_saver_lock is held only here, to check the saver and
        start it, so this waits at most for another caller doing the same
        (and Thread.start for the new thread to begin). The wake is set
        first, so a saver still running picks the change up either way.
        Shutdown, which can run as a signal handler, never takes that lock:
        it sets finished_drops_saver_stopped, which is checked first."""
        wake = getattr(self, "finished_drops_wake", None)
        if wake is None or getattr(self, "finished_drops_saver_stopped", True):
            return
        wake.set()
        with self.finished_drops_saver_lock:
            saver = getattr(self, "finished_drops_saver", None)
            if saver is not None and saver.is_alive():
                return
            self.finished_drops_saver = threading.Thread(
                target=self.__run_finished_drops_saver,
                name="Finished Drops saver",
                daemon=True,
            )
            self.finished_drops_saver.start()

    def __run_finished_drops_saver(self):
        while not self.finished_drops_saver_stopped:
            self.finished_drops_wake.wait()
            self.finished_drops_wake.clear()
            if not self.finished_drops_saver_stopped:
                # A worker thread, never a signal handler: it may wait for
                # the drop report's lock, for a bounded time (a thread end()
                # interrupted may hold it).
                self.sync_finished_drop_evidence(
                    timeout=FINISHED_DROP_EVIDENCE_SYNC_WAIT_SECONDS
                )
                self.save_finished_drops()

    def __stop_finished_drops_saver(self):
        # Shutdown saves itself once the workers have stopped. The saver is
        # neither woken nor joined: it is a daemon, this can run as a signal
        # handler on a thread interrupted inside the wake Event's lock, and
        # a save the saver is in the middle of may be one that thread holds.
        self.finished_drops_saver_stopped = True

    def sync_finished_drop_evidence(self, timeout=None):
        """Have Twitch take the gist-match evidence of the drops captured
        since the last pass, for the save that follows (#479), waiting at
        most timeout seconds for the drop report's lock when given. Not for
        end(): it takes analytics_mutex. Never raises."""
        twitch = getattr(self, "twitch", None)
        sync = getattr(twitch, "sync_finished_drop_evidence", None)
        if sync is None:
            return
        try:
            if timeout is None:
                sync()
            else:
                sync(timeout=timeout)
        except Exception:
            logger.debug("Unable to update the finished Drops evidence", exc_info=True)

    def save_finished_drops(self):
        """Write the finished drops recorded since the last save, outside
        every Twitch lock. A failed write stays pending for the next pass,
        and only the first failure in a row warns.

        One save at a time: of two, the one with the older snapshot could
        replace the file last. Reentrant, as end() saves as a signal handler
        on the main thread, which may be in the middle of a save; the
        interrupted save then puts an older version back, so a save repeats
        while the record is newer than what it wrote.

        While the file couldn't be read, it isn't written: replacing it would
        lose the drops it holds. Each save reads it again first, and once it
        reads, merges its drops into the record and saves both."""
        try:
            twitch = getattr(self, "twitch", None)
            path = getattr(self, "finished_drops_state_path", None)
            if twitch is None or path is None:
                return
            # Reading and marking the record's version take no Twitch lock,
            # and merging a file read late waits for the record lock no longer
            # than a change does, so a save holding this one never waits on
            # another thread.
            lock = getattr(self, "finished_drops_save_lock", None)
            # Logged once the lock is released: a handler's lock may be held
            # by a thread end() interrupted, and end() then waits for this one.
            errors: list[Exception] = []
            notices = []
            warn = not getattr(self, "finished_drops_save_failing", False)
            if lock is not None:
                lock.acquire()
            try:
                if getattr(self, "finished_drops_save_blocked", False):
                    loaded = read_finished_drops(path, warn=False)
                    if not loaded.writable:
                        # Pending until it reads; warned once in a row.
                        if warn and loaded.warning:
                            notices.append(loaded.warning)
                        self.finished_drops_save_failing = True
                    else:
                        if loaded.warning:
                            # Moved aside: worth a warning each time.
                            notices.append(loaded.warning)
                        if twitch.restore_finished_drops(
                            loaded.drops,
                            changed=loaded.stale,
                            wait=False,
                            evidence=loaded.evidence,
                            repeats=loaded.repeats,
                        ):
                            self.finished_drops_save_blocked = False
                            self.finished_drops_save_failing = False
                            warn = True
                for _attempt in range(3):
                    if getattr(self, "finished_drops_save_blocked", False):
                        break
                    pending = twitch.finished_drops_to_save(
                        with_evidence=True, with_repeats=True
                    )
                    if pending is None:
                        break
                    entries, version, evidence, repeats = pending
                    saved = save_finished_drops(
                        path,
                        entries,
                        warn=False,
                        errors=errors,
                        evidence=evidence,
                        repeats=repeats,
                    )
                    self.finished_drops_save_failing = not saved
                    if not saved:
                        break
                    twitch.finished_drops_saved(version)
                    # Every save holds the whole record, so the rows migrated
                    # from the daily-report state too.
                    self.finished_drops_migration_unsaved = False
            finally:
                if lock is not None:
                    lock.release()
            for notice in notices:
                logger.warning(notice)
            if errors and warn:
                logger.warning(
                    f"Unable to save the finished Drops state to {path}: "
                    f"{errors[-1]}"
                )
        except Exception:
            logger.warning("Unable to save the finished Drops state", exc_info=True)

    def __save_daily_report_state_safely(self, retire_all=False):
        # Neither shutdown (including a crash before the state was loaded) nor
        # the main loop's other checks may fail on this.
        if not self._daily_report_enabled():
            return
        try:
            # end() can interrupt a report on this thread as a signal handler;
            # saving then would mix its updated and pending fields, so keep
            # the state from before it (the report is sent again next session).
            # From another thread (the Windows shell's), the lock below waits
            # for the report to finish instead.
            if self.daily_report_in_progress == threading.get_ident():
                return
            # On exit, count every channel's balance so far as if it retired:
            # the next session takes back the ones it tracks again, and the
            # rest (such as category channels no longer live) still reach the
            # report.
            if retire_all and self.daily_report_balances_loaded:
                self._record_daily_report_retired_streamers(list(self.streamers))
            self._save_daily_report_state_if_changed()
        except Exception:
            logger.warning("Unable to save daily-report state", exc_info=True)

    @staticmethod
    def _print_report_spacing(text=""):
        # Blank lines separate the report on the text console; JSON output
        # stays one object per line.
        if Settings.logger.console_format is not LoggingFormat.JSON:
            print(text)

    def __print_report(self):
        self._print_report_spacing("\n")
        logger.info(
            f"Ending session: '{self.session_id}'", extra={"emoji": ":stop_sign:"}
        )
        if self.logs_file is not None:
            logger.info(
                f"Logs file: {self.logs_file}", extra={"emoji": ":page_facing_up:"}
            )
        logger.info(
            # end() returns unless running, which run() sets just before
            # start_datetime: only a signal between the two finds it None.
            f"Duration {datetime.now() - self.start_datetime}",  # type: ignore[operator]
            extra={"emoji": ":hourglass:"},
        )

        if not Settings.logger.less and self.events_predictions != {}:
            self._print_report_spacing()
            for event_id in self.events_predictions:
                event = self.events_predictions[event_id]
                if (
                    event.bet_confirmed is True
                    and event.streamer.settings.make_predictions is True
                ):
                    logger.info(
                        f"{event.streamer.settings.bet}",
                        extra={"emoji": ":wrench:"},
                    )
                    if event.streamer.settings.bet.filter_condition is not None:
                        logger.info(
                            f"{event.streamer.settings.bet.filter_condition}",
                            extra={"emoji": ":pushpin:"},
                        )
                    logger.info(
                        f"{event.print_recap()}",
                        extra={"emoji": ":bar_chart:"},
                    )

        self._print_report_spacing()
        # Retiring streamers shrinks both lists under config_reload_lock, so
        # pair them under it too.
        with self.config_reload_lock:
            streamer_baselines = list(zip(self.streamers, self.original_streamers))
        for streamer, original_points in streamer_baselines:
            if streamer.history != {}:
                if original_points is None:
                    # Its balance hadn't loaded when it was added: count from
                    # the first one known since, if there is one.
                    original_points = _session_baseline(streamer)
                points = _known_balance(streamer)
                gained = (
                    points - original_points
                    if points is not None and original_points is not None
                    else 0
                )

                from colorama import Fore

                streamer_highlight = Fore.YELLOW

                streamer_gain = (
                    f"{streamer_highlight}{streamer}{Fore.RESET}, Total Points Gained: {_millify(gained)}"
                    if Settings.logger.less
                    else f"{streamer_highlight}{repr(streamer)}{Fore.RESET}, Total Points Gained (after farming - before farming): {_millify(gained)}"
                )

                indent = " " * 25
                streamer_history = "\n".join(
                    f"{indent}{history}"
                    for history in streamer.print_history().split("; ")
                )

                logger.info(
                    f"{streamer_gain}\n{streamer_history}",
                    extra={"emoji": ":moneybag:"},
                )

        drop_entries = _drop_progress_report_entries(
            self.original_drop_progress,
            self.twitch.drop_report_snapshot(),
        )
        if drop_entries:
            self._print_report_spacing()
            reward_label = "reward" if len(drop_entries) == 1 else "rewards"
            logger.info(
                f"Drop progress gained this session "
                f"({len(drop_entries)} {reward_label}):",
                extra={"emoji": ":gift:"},
            )
            for entry in drop_entries:
                category = entry.get("category") or "Unknown category"
                campaign = entry.get("campaign") or "Unknown campaign"
                item_name = entry.get("item_name") or "Unknown reward"
                watched = entry.get("current_minutes_watched", 0) or 0
                required = entry.get("minutes_required", 0) or 0
                gained = entry.get("minutes_gained", 0) or 0
                status = str(entry.get("status") or "in_progress").replace("_", " ")
                logger.info(
                    f"{category} - {campaign} - {item_name}: "
                    f"{watched}/{required}m (+{gained}m), {status}",
                    extra={"emoji": ":hourglass_flowing_sand:"},
                )
