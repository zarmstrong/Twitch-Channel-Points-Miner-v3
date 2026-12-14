# For documentation on Twitch GraphQL API see:
# https://www.apollographql.com/docs/
# https://github.com/mauricew/twitch-graphql-api
# Full list of available methods: https://azr.ivr.fi/schema/query.doc.html (a bit outdated)


import copy
import functools
import inspect
import itertools
import json
import logging
import os
import random
import re
import string
import time
import unicodedata
import uuid
from collections import deque
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from secrets import choice, token_hex
from threading import (
    BoundedSemaphore,
    Event,
    Lock,
    RLock,
    Thread,
    current_thread,
    local,
)
from types import MappingProxyType
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import requests
from colorama import Fore

from TwitchChannelPointsMiner.classes import HttpSession
from TwitchChannelPointsMiner.classes.ClientSession import ClientSession
from TwitchChannelPointsMiner.classes.DropBadgeCatalog import (
    completed_signature_matches,
)
from TwitchChannelPointsMiner.classes.entities.Campaign import (
    CAMPAIGN_CLAIMED_KEY,
    CLAIMABLE_GROUP_STATUS,
    CLAIMED_GROUP_STATUSES,
    FINISHED_GROUP_KEY,
    Campaign,
    CampaignChannelScope,
    campaign_channel_scope,
    campaign_includes_watch_requirement,
)
from TwitchChannelPointsMiner.classes.entities.CommunityGoal import CommunityGoal
from TwitchChannelPointsMiner.classes.entities.Drop import (
    Drop,
    drop_required_subs,
    drop_sub_requirement_unmet,
    utc_now,
)
from TwitchChannelPointsMiner.classes.entities.RewardCampaign import (
    QUEST_SCAN_CONTINUE_SECONDS,
    QUEST_TRAY_DIRECTORY_CANDIDATES,
    TRAY_LISTED,
    QuestParticipation,
    TrackSelections,
    TrayReadBudget,
    asks_for_no_watch_time,
    campaign_from_reward_groups,
    game_tied_listing_game,
    in_reward_category,
    is_game_tied_campaign,
    is_repeat_drop_id,
    is_watch_reward_campaign,
    is_watch_reward_listing,
    lane_choice_tracks,
    lane_drop_selected,
    lane_drop_tracks,
    laned_tracks,
    repeat_drop_id,
    repeat_drop_name,
    reward_category_views,
    reward_group_errors_matter,
    unwatchable_reward_groups,
    waits_for_lane_selection,
    watch_reward_categories,
    with_claim_instance_ids,
    with_reward_category,
)
from TwitchChannelPointsMiner.classes.entities.Stream import Stream
from TwitchChannelPointsMiner.classes.entities.Streamer import (
    discovery_sources,
    is_category_tier,
    is_drop_discovered,
    streamer_refresh_lock,
    streamer_state_generation,
    streamer_state_lock,
)
from TwitchChannelPointsMiner.classes.Exceptions import (
    CategoryLookupFailedException,
    StreamerDoesNotExistException,
    StreamerIsOfflineException,
    WrongCookiesException,
)
from TwitchChannelPointsMiner.classes.gql.Errors import (
    GQLError,
    RetryError,
    is_persisted_query_not_found,
)
from TwitchChannelPointsMiner.classes.gql.Integration import GQLFactory
from TwitchChannelPointsMiner.classes.MinuteWatchedSelector import (
    MinuteWatchedSelection,
    MinuteWatchedSelectionHooks,
    MinuteWatchedSelector,
)
from TwitchChannelPointsMiner.classes.SavedDropMarks import SavedDropMarks
from TwitchChannelPointsMiner.classes.Settings import (
    DROPS_FILE_MUTEX,
    Events,
    FollowersOrder,
    Settings,
    StreamerSource,
)
from TwitchChannelPointsMiner.classes.StreamSegmentWatcher import StreamSegmentWatcher
from TwitchChannelPointsMiner.classes.TwitchDropsApp import TwitchDropsAppScraper
from TwitchChannelPointsMiner.classes.TwitchLogin import TwitchLogin
from TwitchChannelPointsMiner.constants import (
    ANDROID_CLIENT_ID,
    ANDROID_LOGIN_ENV_VAR,
    CLIENT_ID,
    CLIENT_VERSION,
    DROP_ID,
    URL,
    USER_AGENTS,
    WATCH_STREAK_MAX_MINUTES_DEFAULT,
    GQLOperations,
)
from TwitchChannelPointsMiner.data_migration import ANALYTICS_DATA_VERSION
from TwitchChannelPointsMiner.FinishedDropsState import (
    EVIDENCE_FIELDS as FINISHED_DROP_EVIDENCE_FIELDS,
)
from TwitchChannelPointsMiner.FinishedDropsState import (
    FinishedDropRepeat,
    finished_drop_evidence_entry,
    normalize_finished_drop_evidence,
    normalize_finished_drop_repeats,
)
from TwitchChannelPointsMiner.history import journal as history_journal
from TwitchChannelPointsMiner.logger import (
    ANDROID_LOGIN_COLOR,
    SKIP_NOTIFICATIONS,
    WATCH_STATUS_COLOR,
)
from TwitchChannelPointsMiner.utils import (
    _millify,
    create_chunks,
    internet_connection_available,
    twitch_plain_text,
)

# import json

# from urllib.parse import quote
# from base64 import urlsafe_b64decode
# from datetime import datetime


logger = logging.getLogger(__name__)
JsonType = Dict[str, Any]
CHANNEL_POINTS_MAX_CONCURRENCY = 3
DROP_INVENTORY_FRESHNESS_SECONDS = 180
DROP_FULL_INVENTORY_SYNC_SECONDS = 15 * 60
DROP_SESSION_BREAKER_SECONDS = 60 * 60
# How long a pending claim survives Inventory reads that do not list its drop.
DROP_PENDING_CLAIM_MISSING_GRACE_SECONDS = 5 * 60
# How long a listing's word on a campaign is kept after the last listing to
# name it and after its end date (if it has one), when no stored record of
# it remains (see __note_listing_word).
WATCH_REWARD_LISTING_WORD_GRACE = timedelta(hours=24)
# How long a light pass's minutes stay comparable with a late Inventory reply.
DROP_LIGHT_PATCH_MEMORY_SECONDS = 10 * 60
# Two PubSub progress messages this close together can arrive out of order.
DROP_PROGRESS_EVENT_REORDER_SECONDS = 60
# A finished drop is kept across restarts until this long after its campaign
# ends, or for FINISHED_DROP_UNKNOWN_END_SECONDS from when it was recorded when
# that end is unknown. Long, as keeping one costs only a line: Twitch can
# extend a campaign while the miner is stopped, past the end it was recorded
# with, and an ID already dropped can't be extended back.
FINISHED_DROP_EXPIRY_GRACE = timedelta(days=365)
FINISHED_DROP_UNKNOWN_END_SECONDS = 365 * 24 * 60 * 60
# The saved status of a captured report row still awaiting its claim (see
# Twitch.__save_drop_snapshot_if_new). Never written to the report itself.
CAPTURED_AWAITING_CLAIM = "captured_awaiting_claim"
# How long a change to the record waits for its lock before it is appended to
# the unlocked updates instead. Held for no more than a dict copy, the lock is
# only held longer by a thread a signal handler interrupted.
FINISHED_DROP_RECORD_LOCK_WAIT_SECONDS = 1
# How long a worker thread finishing a claim or a pass waits for the in-memory
# drop report (analytics_mutex) to take its captured rows' gist-match evidence
# (see Twitch.sync_finished_drop_evidence). Held only for in-memory updates,
# the lock is held longer only by the main thread interrupted by end(), which
# then waits for this worker: without a bound, shutdown would wait for it in
# vain.
FINISHED_DROP_EVIDENCE_SYNC_WAIT_SECONDS = 5
# Versions of the held gist-match evidence (see Twitch.finished_drop_evidence_
# state): from one counter, so no two assignments ever share a version, and a
# save that marked one saved can't take a later assignment for it.
_FINISHED_DROP_EVIDENCE_VERSIONS = itertools.count(1)
# Taken only to create a Twitch's list of evidence added without the record
# lock, the first time one is added (see __add_unlocked_finished_drop_evidence):
# Twitch.__init__ doesn't create it. A leaf, never taken by a save.
_FINISHED_DROP_UNLOCKED_EVIDENCE_CREATE_LOCK = Lock()
# How much later a recorded finished drop's new expiry must be to count as a
# change. A drop whose campaign end is unknown is stamped a year from now each
# time it is seen (every light pass, for one), which would otherwise rewrite
# the file every pass. A shorter extension is lost to a year's grace.
FINISHED_DROP_EXPIRY_MIN_EXTENSION_SECONDS = 24 * 60 * 60

# A drop a channel's listing reports claimable but waiting for a game
# account link counts finished for at least this long after a listing last
# said so. A channel the miner loads reads it again on every campaign check;
# with none left, the drop's category comes back to the account-wide
# evaluation, whose channel check reads it again, so an account linked
# meanwhile hands the drop back to the claim. That evaluation runs only at
# the category refresh interval, so the wait is twice that interval (with
# its jitter; Twitch.channel_listing_refresh_seconds, set by the miner) when
# that is longer: a drop still waiting would otherwise come back to the
# watch before the next listing could confirm it (see
# __reward_group_link_wait_seconds).
REWARD_GROUP_LINK_WAIT_SECONDS = 60 * 60
# A channel listing's word for a drop is forgotten only this long after its
# campaign ended, not at the end itself. The campaign sync's entities decide
# whether a streamer still has drops to watch, and their dates are checked
# when they are built: an ended campaign stays watchable in them until the
# next refresh of the campaigns (sync_campaigns, every 15 minutes, a failed
# one retried every 5 while the old entities stay) leaves it out. Forgotten
# before that, its drops would stop counting finished and the stale entity
# would hand the channel the Drops slot again. Like the link wait, it is at
# least twice the category refresh interval when that is longer (see
# __reward_group_prune_grace_seconds).
REWARD_GROUP_PRUNE_GRACE_SECONDS = 60 * 60
_drop_progress_lock_init = Lock()
# How often a continuing gist stand-down is reported again at full level.
GIST_STAND_DOWN_REMINDER_SECONDS = 3600
# Minimum time between warnings about unrecognizable completed campaigns.
COMPLETED_BADGE_UNSIGNABLE_WARNING_SECONDS = 3600
# Guards the completed-campaign signature cache on Twitch objects built
# without __init__ (some tests use __new__), so no thread has to create a
# lock lazily and race another thread doing the same.
_COMPLETED_BADGE_SIGNATURE_FALLBACK_LOCK = Lock()


def _completed_badge_signature_lock(twitch):
    return (
        getattr(twitch, "completed_badge_campaign_signature_lock", None)
        or _COMPLETED_BADGE_SIGNATURE_FALLBACK_LOCK
    )


# How long DropChannelCampaignsProgress is skipped after Twitch reports its
# hash as unknown. It is tried again afterwards in case the error was transient.
CHANNEL_PROGRESS_QUERY_RETRY_SECONDS = 3600
# Guards retiring DropChannelCampaignsProgress on Twitch objects built without
# __init__, like _COMPLETED_BADGE_SIGNATURE_FALLBACK_LOCK.
_CHANNEL_PROGRESS_QUERY_FALLBACK_LOCK = Lock()


_WATCH_REWARD_FALLBACK_LOCK = Lock()
# Numbers the channel listings in the order they were requested. A clock can
# stamp two requests alike.
_WATCH_REWARD_REQUEST_ORDER = itertools.count(1)


def _reward_claim_already_sent(drop, **kwargs) -> bool:
    # The sync's claim callback for a watch-earned reward: its claims are
    # sent in one pass (see __claim_waiting_watch_rewards_by_deadline), and
    # one the sync still finds waiting was refused there.
    return False


_WATCH_REWARD_CLAIM_PASS_FALLBACK_LOCK = RLock()


def _watch_reward_claim_pass_lock(twitch):
    # Same defensive getattr as below: some tests build Twitch via __new__.
    return (
        getattr(twitch, "watch_reward_claim_pass_lock", None)
        or _WATCH_REWARD_CLAIM_PASS_FALLBACK_LOCK
    )


def _watch_reward_lock(twitch):
    # Same defensive getattr as below: some tests build Twitch via __new__.
    return getattr(twitch, "watch_reward_lock", None) or _WATCH_REWARD_FALLBACK_LOCK


_DROP_REPORT_ORDER_FALLBACK_LOCK = RLock()


def _drop_report_order_lock(twitch):
    # Same defensive getattr as above.
    return (
        getattr(twitch, "drop_report_order_lock", None)
        or _DROP_REPORT_ORDER_FALLBACK_LOCK
    )


# Held across a read-modify-write of a report file, so two writers of the same
# file never lose each other's row. Only ever around the file: the in-memory
# report (drop_report_state) is under analytics_mutex, which is never held
# across disk I/O, so a stalled write keeps no reader of that report waiting.
_DROPS_REPORT_FILE_FALLBACK_LOCK = RLock()
_NOW_WATCHING_FILE_FALLBACK_LOCK = Lock()


def _drops_report_file_lock(twitch):
    # Same defensive getattr as above.
    return (
        getattr(twitch, "drops_report_file_lock", None)
        or _DROPS_REPORT_FILE_FALLBACK_LOCK
    )


def _now_watching_file_lock(twitch):
    # Same defensive getattr as above.
    return (
        getattr(twitch, "now_watching_file_lock", None)
        or _NOW_WATCHING_FILE_FALLBACK_LOCK
    )


def _channel_progress_query_lock(twitch):
    return (
        getattr(twitch, "channel_progress_query_lock", None)
        or _CHANNEL_PROGRESS_QUERY_FALLBACK_LOCK
    )


# How long a per-channel campaign check result outranks category discovery's
# provisional eligibility. Discovered streams are re-checked about every two
# minutes, so this only lapses when the channel query keeps failing.
CHANNEL_VERDICT_FRESHNESS_SECONDS = 600
# Request-shape errors are Twitch's final answer for that request; every other
# status (401/403 included: an expired token or a Cloudflare streak clears up)
# is treated as a failed request.
HELIX_PERMANENT_STATUS_CODES = {400, 404, 410, 422}
# Something that can be a Twitch login at all. Helix rejects a whole batched
# `streams` request (HTTP 400) when one login in it is malformed; this drops
# the entries that clearly are not logins (display names with spaces, hyphens
# or other punctuation, non-ASCII, too long), as catalog records sometimes
# carry. Twitch logins are only letters, digits and underscores.
TWITCH_LOGIN_PATTERN = re.compile(r"[a-z0-9_]{1,25}")
# Most channels requested from Twitch's Drops-enabled directory for a game.
DROPS_DIRECTORY_LIMIT = 100
# Pages of the Drops directory read per category lookup (see #211).
DROPS_DIRECTORY_MAX_PAGES = 5
# Android-login dashboard replies in a row with a null campaign list and no
# errors before the list counts as withheld and is treated as empty (see
# __get_drops_dashboard).
DROPS_DASHBOARD_WITHHELD_LIMIT = 3
# Outcome of the calling thread's latest drops dashboard request. Thread-local
# so the campaign sync thread's dashboard calls cannot be mistaken for the
# category discovery pass's own.
_drops_dashboard_state = local()
_drop_inventory_state = local()
# Consecutive failed campaign queries after which a provisional wildcard
# channel is ruled out until a query succeeds, so category refreshes stop
# re-seeding it as eligible after every failure.
CHANNEL_QUERY_FAILURE_LIMIT = 3
# How often a channel's ban status is checked again (#331): channels the
# account isn't banned in, permanent bans, and failed or unclear checks. A
# timeout is checked again when it ends.
CHANNEL_BAN_RECHECK_SECONDS = 30 * 60
CHANNEL_BAN_PERMANENT_RECHECK_SECONDS = 6 * 60 * 60
CHANNEL_BAN_RETRY_SECONDS = 5 * 60
# How long an inventory snapshot's per-drop progress may be applied to a
# channel's advertised campaigns. Inventory syncs run every few minutes but can
# be six apart, so DROP_INVENTORY_FRESHNESS_SECONDS would lapse between syncs
# and flip a nearly finished campaign between eligible and not. A drop claimed
# after the snapshot can only be miscounted for this long.
INVENTORY_PROGRESS_OVERLAY_SECONDS = 900
PROMPT_CLAIM_DEBOUNCE_SECONDS = 300
# How often a PubSub claim worker waiting for a running claim pass checks
# whether the miner is stopping.
DROP_CLAIM_LOCK_POLL_SECONDS = 1.0
# How long a PubSub claim worker waits for a running claim pass.
DROP_CLAIM_LOCK_WAIT_SECONDS = 300
# Twitch can accept a claim while the inventory keeps listing the drop as
# unclaimed. Wait this long before claiming the same drop instance again.
ACCEPTED_CLAIM_RETRY_SECONDS = 60 * 60
# How long a reward campaign whose reward groups failed to load, or held
# nothing to watch for, is left alone before the lookup is tried again.
WATCH_REWARD_LOOKUP_RETRY_SECONDS = 60 * 60
# How old a reward campaign's progress may get before the account-wide
# evaluation reads it again from a live channel in its category. A channel
# the miner watches refreshes it on every campaign check, well inside this.
WATCH_REWARD_PROGRESS_REFRESH_SECONDS = 10 * 60
WATCH_REWARD_FINISHED_REFRESH_SECONDS = 60 * 60
# How long before a reward campaign ends a claim Twitch did not accept is
# sent once more, when the next try would otherwise come after the end.
WATCH_REWARD_LAST_CLAIM_SECONDS = 2 * 60
# How often the claim thread, waiting to send a refused claim again, looks
# whether the miner is stopping. Whatever stops it, the thread is gone
# within this long, and the shutdown that joins it waits no longer.
WATCH_REWARD_CLAIM_STOP_CHECK_SECONDS = 1
# How many channels one such read may ask, in all and per category, before
# it gives up until the next evaluation.
WATCH_REWARD_REFRESH_CHANNEL_LIMIT = 4
# How long a stored reward campaign that Twitch's campaign listings no longer
# name is still watched for after the last channel listing that reported it.
WATCH_REWARD_UNLISTED_SECONDS = 30 * 60
WATCH_REWARD_REFRESH_CHANNELS_PER_CATEGORY = 2
# How many times in a row the read of a reward campaign whose progress was
# never read is made again WATCH_REWARD_PROGRESS_REFRESH_SECONDS after one no
# channel answered, before it is left to the ordinary category refresh. Each
# costs a category refresh, and channels may keep leaving the campaign out
# for as long as it runs (one the account already finished, say).
WATCH_REWARD_UNREAD_RETRIES = 3
# How long after a reward drop's window started over a progress snapshot with
# more minutes than the stored record is taken for a copy from before it. The
# minute watcher's copy is only renewed by a full inventory sync, so this has
# to outlast one, and one that failed and was made again.
WATCH_REWARD_STALE_COPY_SECONDS = 2 * DROP_FULL_INVENTORY_SYNC_SECONDS
# A claim Twitch accepted without delivering the reward, because the
# campaign's game account is not linked. The inventory reporting the account
# as linked retries it at once; this is only the fallback.
UNLINKED_CLAIM_RETRY_SECONDS = 6 * 60 * 60
# How long an unlinked claim's drop may be missing from the inventory before
# the claim is forgotten: long enough to ride out short or empty responses,
# short enough that an ended campaign leaves the daily report the same day.
UNLINKED_CLAIM_MISSING_GRACE_SECONDS = 15 * 60
# Default per-broadcast watch window for streak_only streamers: one broadcast
# advances a multi-broadcast streak after only a few minutes, so watch that
# window instead of camping the whole stream until the payout on the last one.
STREAK_ONLY_WATCH_MINUTES = 10
# The first broadcast of a streak advances the milestone without paying a
# WATCH_STREAK bonus, so no points event clears the pending flag. Recheck
# Twitch after this much locally watched time, then on this cooldown, so a
# milestone that advances mid-broadcast does not stay pending all stream long.
WATCH_STREAK_RECONCILE_AFTER_MINUTES = 5
WATCH_STREAK_RECONCILE_INTERVAL_SECONDS = 3 * 60
# Answered milestone checks a streak_only channel gets after its window
# closes, a cooldown apart: Twitch may not have processed the window's last
# minutes by the first one.
WATCH_STREAK_FINAL_CHECKS = 3


def _minute_watched_request(stream):
    """``(request body, broadcast id)`` from one read of ``stream.payload``.

    A stream refresh replaces the payload with a new list, so the body and
    the broadcast it names always match.
    """

    payload = getattr(stream, "payload", None)
    if not isinstance(payload, list):
        return stream.encode_payload(), getattr(stream, "broadcast_id", None)
    broadcast_id = None
    try:
        broadcast_id = payload[0]["properties"].get("broadcast_id")
    except (IndexError, KeyError, TypeError, AttributeError):
        pass
    if broadcast_id in (None, ""):
        broadcast_id = getattr(stream, "broadcast_id", None)
    return Stream.encode(payload), broadcast_id


class Twitch(object):
    __slots__ = [
        "cookies_file",
        "user_agent",
        "twitch_login",
        "running",
        "device_id",
        # "integrity",
        # "integrity_expire",
        "client_session",
        "client_version",
        "twilight_build_id_pattern",
        "analytics_mutex",
        "channel_points_semaphore",
        "_drop_progress_marks",
        "_drop_status_marks",
        "last_watch_status",
        "last_watch_status_logged_at",
        "drop_report_state",
        "drop_report_captured_keys",
        "drop_inventory_progress",
        "drop_inventory_cache_lock",
        "reward_group_finished_lock",
        "drop_progress_events",
        "drop_progress_events_lock",
        "drop_complete_last_full",
        "drop_light_applied_minutes",
        "drop_light_applied_clear_ids",
        "drop_claims_pending",
        "drop_claims_pending_lock",
        "drop_claims_pending_generation",
        "drop_full_inventory_loaded",
        "drop_session_failures",
        "drop_session_disabled_until",
        "drop_progress_escalations",
        "drop_light_patched",
        "drop_inventory_progress_updated_at",
        "drop_inventory_minutes_by_drop_id",
        "drop_inventory_finished_ids",
        "restored_finished_drop_ids",
        "finished_drop_state",
        "finished_drop_record_saved_version",
        "finished_drop_record_lock",
        "finished_drop_unlocked_updates",
        "finished_drop_evidence_state",
        "finished_drop_unlocked_evidence",
        "finished_drop_repeat_state",
        "finished_drops_listener",
        "accepted_drop_ids",
        "reward_group_finished_ids",
        "reward_group_link_warned",
        "reward_group_claim_warned_ends",
        "channel_listing_refresh_seconds",
        "reward_group_latest_status",
        "reward_group_prune_at",
        "drop_watch_health",
        "track_drop_item_art",
        "scrape_drop_progress_on_load",
        "log_drop_checks",
        "category_log_level",
        "discovered_open_drop_campaigns",
        "campaign_lookup_unavailable",
        "campaign_details_withheld_logged",
        "campaign_details_withheld_streak",
        "drops_dashboard_withheld_streak",
        "drops_dashboard_withheld_lock",
        "unevaluated_category_slugs",
        "awarded_game_event_drops",
        "twitchdrops_app_campaigns",
        "twitchdrops_app_game_names",
        "game_directory_slugs",
        "category_game_slugs",
        "twitchdrops_app_upcoming_starts",
        "twitchdrops_app_deadlines",
        "twitchdrops_app_catalog_complete",
        "twitchdrops_app_stand_down_logged_at",
        "twitchdrops_app_campaign_filtered_slugs",
        "twitchdrops_app_open_reported_names",
        "twitch_campaign_names_by_game",
        "active_drop_campaigns",
        "active_drop_campaign_deadlines",
        "advertised_drop_campaigns",
        "campaign_channel_ids",
        "campaign_detail_attempts",
        "category_campaign_eligibility",
        "category_campaign_eligibility_lock",
        "category_channel_verdicts",
        "unverified_drop_picks",
        "known_campaign_scopes",
        "channel_query_failures",
        "channel_progress_query_retired_until",
        "channel_progress_query_lock",
        "category_campaign_deadlines",
        "last_category_drop_selection",
        "last_wildcard_category_drop_selection",
        "last_drop_pick_streamer",
        "last_drop_conflict_key",
        "drop_slot_covering_streamer",
        "drops_slot_streamers",
        "quest_scan_queued",
        "drop_cover_revoked",
        "configured_category_slugs",
        "category_drops_override_streamers",
        "evaluated_category_campaigns",
        "completed_drop_campaigns",
        "completed_drop_campaigns_lock",
        "listing_campaign_claims",
        "listing_claims_pruned_order",
        "inventory_completions_lock",
        "prompt_claim_lock",
        "prompt_claim_pass_lock",
        "drop_claim_threads",
        "drop_claim_threads_lock",
        "drop_claim_reports",
        "drop_claim_report_lock",
        "drop_claim_report_writing",
        "drop_claim_stop_event",
        "prompt_claim_last",
        "accepted_drop_claims",
        "unlinked_drop_claims",
        "claim_requests_sent",
        "claim_drop_lock",
        "campaign_game_slugs",
        "watch_reward_campaigns",
        "watch_reward_lock",
        "drop_report_order_lock",
        "drops_report_file_lock",
        "now_watching_file_lock",
        "watch_reward_lookup_failures",
        "watch_reward_lane_wakes",
        "watch_reward_lane_reads",
        "watch_reward_unwatchable",
        "watch_reward_groups_word",
        "watch_reward_listing_word",
        "watch_reward_claim_thread",
        "watch_reward_claim_pass_lock",
        "watch_reward_claim_requested",
        "watch_reward_claim_retries",
        "watch_reward_claim_taken_retries",
        "watch_reward_claim_wake",
        "watch_reward_pending_starts",
        "watch_reward_opening_unevaluated",
        "watch_reward_finished_rows",
        "watch_reward_earned_rows",
        "watch_reward_unwritten_rows",
        "reward_track_selections",
        "quest_participation",
        "quest_participation_logged",
        "accepted_claim_drop_ids",
        "campaign_names",
        "reward_campaign_ids",
        "available_badge_names",
        "completed_badge_campaign_signature_cache",
        "completed_badge_campaign_signature_lock",
        "completed_badge_campaign_signatures_by_id",
        "completed_badge_campaign_unsignable_count",
        "completed_badge_campaign_unsignable_warned_at",
        "drop_badge_rewards",
        "restart_requested",
        "gql",
        "stream_segment_watchers",
        "channel_bans",
    ]

    def __init__(self, username, user_agent, gql_factory=None, android_login=False):
        if (
            not isinstance(username, str)
            or re.fullmatch(r"[A-Za-z0-9_]{1,25}", username) is None
        ):
            raise ValueError("Invalid Twitch username")
        cookies_path = os.path.join(Path().absolute(), "cookies")
        Path(cookies_path).mkdir(parents=True, exist_ok=True)
        # A token only works with the client that issued it, so the Android
        # login keeps its own cookie file ("-" can't occur in a username).
        cookie_name = f"{username}-android" if android_login else username
        self.cookies_file = os.path.join(cookies_path, f"{cookie_name}.pkl")
        client_id = ANDROID_CLIENT_ID if android_login else CLIENT_ID
        if android_login:
            user_agent = USER_AGENTS["Android"]["App"]
        self.user_agent = user_agent
        self.device_id = "".join(
            choice(string.ascii_letters + string.digits) for _ in range(32)
        )
        self.twitch_login = TwitchLogin(
            client_id, self.device_id, username, self.user_agent
        )
        self.running = True
        # self.integrity = None
        # self.integrity_expire = 0
        self.client_session = token_hex(16)
        self.client_version = CLIENT_VERSION
        gql_client_session = ClientSession(
            login=self.twitch_login,
            user_agent=self.user_agent,
            version=self.client_version,
            device_id=self.device_id,
            session_id=self.client_session,
        )
        self.gql = (gql_factory or GQLFactory()).create(gql_client_session)
        # The lane this account selected on each quest track, which quest
        # conversions follow (see __refresh_track_selections). The parser
        # converts channel listings with it; gql stubs may have no parser.
        self.reward_track_selections = TrackSelections()
        # The quests tied to one game and which channels' trays list them
        # (#563); the parser converts those quests in channel listings by it.
        self.quest_participation = QuestParticipation()
        # {quest ID: whether the last probe pass found a channel taking
        # part}, so a quest with none is logged once per change.
        self.quest_participation_logged = {}
        if getattr(self.gql, "parser", None) is not None:
            self.gql.parser.track_selections = self.reward_track_selections
            self.gql.parser.game_tied_quests = self.quest_participation
        self.gql.on_unauthorized = self.__request_authentication_restart
        # A failed drop claim is not retried once the miner stops.
        self.gql.claims_cancelled = self.__claims_stopping
        # A stop ends the wait before such a retry.
        self.gql.claims_wait = self.__pause_claims
        self.twilight_build_id_pattern = re.compile(
            r'window\.__twilightBuildID\s*=\s*"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"'
        )
        # Reentrant: the miner's end() reads the drop report state as a signal
        # handler on the main thread, which may already hold this mid-update.
        self.analytics_mutex = RLock()
        self.category_campaign_eligibility_lock = Lock()
        self.channel_points_semaphore = BoundedSemaphore(CHANNEL_POINTS_MAX_CONCURRENCY)
        self.drop_progress_last_saved = {}
        self.drop_status_last_saved = {}
        # The last "Watching for points" line logged at INFO and when, so an
        # unchanged line is repeated only after watch_status_interval_minutes.
        self.last_watch_status = None
        self.last_watch_status_logged_at = 0
        self.drop_report_state = {}
        # The drop_report_state keys whose captured row this session stored,
        # or restored as finished (see restore_drop_report_state and
        # __save_drop_claim_analytics). Under analytics_mutex.
        self.drop_report_captured_keys = set()
        self.drop_inventory_progress = {}
        self.drop_inventory_progress_updated_at = 0
        self.drop_inventory_minutes_by_drop_id = {}
        # Drop IDs the latest inventory shows with nothing left to watch:
        # claimed, fully watched and claimable, or with an accepted claim.
        self.drop_inventory_finished_ids = frozenset()
        # Drop IDs a previous session's report recorded as captured. Twitch
        # can drop a campaign from the inventory as soon as its last reward is
        # claimed, so without these a restart would make a finished campaign
        # look unwatched while it is still advertised.
        self.restored_finished_drop_ids = frozenset()
        # The finished drops saved to disk, so a restart still knows them
        # (see FinishedDropsState): ({drop_id: expires_at}, version), replaced
        # whole so a save reads both without a lock. Changes take the record
        # lock (a leaf); the miner saves a new version outside every lock.
        self.finished_drop_state = ({}, 0)
        self.finished_drop_record_saved_version = 0
        self.finished_drop_record_lock = RLock()
        # Changes made without the record lock (see __record_finished_drops),
        # read by every save, and moved into the record (then removed from
        # here) by the next change made with the lock.
        self.finished_drop_unlocked_updates = []
        # Called after the record changes; the miner sets it to wake its saver.
        self.finished_drops_listener = None
        # What each repeating reward group was last stored with, saved so a
        # restart numbers its repeats on (see __note_repeat_drop_ids):
        # ({(campaign ID, group ID): FinishedDropRepeat}, version), replaced
        # whole under watch_reward_lock, so a save reads both without a lock.
        self.finished_drop_repeat_state = (MappingProxyType({}), 0)
        # Drop IDs whose claim Twitch accepted. Kept across inventory syncs,
        # which may never confirm the claim (see __finished_drop_ids).
        self.accepted_drop_ids = frozenset()
        # Drop IDs a channel's campaign progress listing reports finished
        # (see __remember_finished_reward_groups), the newest such listing's
        # (request order, status, game account link to ask for, when it was
        # read, campaign ID, end time) by drop ID, the campaigns already
        # warned about a game account to link, and when the next entry is
        # pruned: the earliest end time among them plus the prune grace (see
        # __prune_ended_reward_groups).
        self.reward_group_finished_ids = frozenset()
        self.reward_group_latest_status = {}
        self.reward_group_link_warned = frozenset()
        # campaign ID -> end (or None) of the campaigns a refused claim put
        # in reward_group_link_warned, so the ended ones are pruned too.
        self.reward_group_claim_warned_ends = {}
        self.reward_group_prune_at = None
        # The longest the miner goes between two account-wide category
        # evaluations, jitter included (None when it never repeats one); see
        # REWARD_GROUP_LINK_WAIT_SECONDS.
        self.channel_listing_refresh_seconds = None
        self.drop_watch_health = {}
        self.track_drop_item_art = False
        self.scrape_drop_progress_on_load = False
        self.log_drop_checks = False
        self.category_log_level = logging.INFO
        self.discovered_open_drop_campaigns = None
        self.campaign_lookup_unavailable = False
        self.campaign_details_withheld_logged = False
        self.campaign_details_withheld_streak = 0
        self.drops_dashboard_withheld_streak = 0
        self.drops_dashboard_withheld_lock = Lock()
        self.unevaluated_category_slugs = set()
        self.awarded_game_event_drops = {}
        self.twitchdrops_app_campaigns = {}
        self.twitchdrops_app_game_names = {}
        self.game_directory_slugs = {}
        self.category_game_slugs = {}
        self.twitchdrops_app_upcoming_starts = {}
        self.twitchdrops_app_deadlines = {}
        self.twitchdrops_app_catalog_complete = False
        self.twitchdrops_app_stand_down_logged_at = None
        # Games whose gist campaigns were filtered against the campaigns
        # Twitch itself reported, so their gist deadlines can be merged
        # alongside Twitch's own for the same game.
        self.twitchdrops_app_campaign_filtered_slugs = set()
        # Per game, the normalized names of campaigns the gist skipped
        # because Twitch reported them, and that the gist lists for all
        # channels. Twitch's channel query can leave such a campaign out on
        # every channel it runs on (seen for Hunt: Showdown 1896's weekly
        # campaigns), so this is the evidence that it applies to a channel.
        self.twitchdrops_app_open_reported_names = {}
        # Normalized names of every campaign Twitch reported per game in the
        # latest evaluation, including completed ones remembered this session.
        self.twitch_campaign_names_by_game = {}
        self.active_drop_campaigns = {}
        # Campaign id -> end time (None when unknown) for each entry in
        # active_drop_campaigns, so entries carried over through a dashboard
        # outage still expire.
        self.active_drop_campaign_deadlines = {}
        self.advertised_drop_campaigns = {}
        self.campaign_channel_ids = {}
        self.campaign_detail_attempts = set()
        self.category_campaign_eligibility = {}
        self.category_channel_verdicts = {}
        # (game_slug, login) of Drops picks kept by the latest refresh although
        # their live check failed; a pick is kept that way one refresh at most.
        self.unverified_drop_picks = set()
        # Campaign ID -> the last known campaign_channel_scope of a campaign,
        # for a later record that does not say who can earn it.
        self.known_campaign_scopes = {}
        # (game_slug, login) -> (consecutive failed campaign queries, time of
        # the last one) for a provisional wildcard channel.
        self.channel_query_failures = {}
        # Time until which DropChannelCampaignsProgress is skipped because
        # Twitch reported its hash as unknown; None while the query is in use.
        self.channel_progress_query_retired_until = None
        self.channel_progress_query_lock = Lock()
        self.category_campaign_deadlines = {}
        self.last_category_drop_selection = None
        self.last_wildcard_category_drop_selection = None
        self.last_drop_pick_streamer = None
        self.last_drop_conflict_key = None
        # The configured or followed stream holding the Drops slot in place
        # of a discovered pick it covers; the stall check watches it.
        self.drop_slot_covering_streamer = None
        # The usernames of every channel the last minute-watcher cycle
        # watched for Drops, whatever its source (see __watched_for_drops).
        self.drops_slot_streamers = frozenset()
        # {game-tied quest ID: the category refresh queued to go on with
        # its search for a channel taking part} (see
        # __continue_game_tied_scans).
        self.quest_scan_queued = {}
        # (game slug, username, broadcast id) of covering streams Twitch
        # did not credit: they no longer replace a discovered pick for the
        # rest of that broadcast.
        self.drop_cover_revoked = set()
        # Slugs of the user's configured categories, and whether a
        # category-tier Drops stream outranks a configured/followed streamer's
        # Drops stream for a game outside that list (see
        # send_minute_watched_events).
        self.configured_category_slugs = set()
        self.category_drops_override_streamers = False
        self.evaluated_category_campaigns = set()
        self.completed_drop_campaigns = set()
        self.completed_drop_campaigns_lock = Lock()
        # See __remember_claimed_listed_campaigns.
        self.listing_campaign_claims = {}
        self.listing_claims_pruned_order = 0
        self.inventory_completions_lock = Lock()
        self.prompt_claim_lock = Lock()
        self.prompt_claim_pass_lock = Lock()
        self.prompt_claim_last = {}
        # Claim threads started by a PubSub drop-claim event or a drop that
        # reached 100%, and the event that stops them when the miner stops
        # (stop_drop_claim_workers, join_drop_claim_workers).
        self.drop_claim_threads = set()
        self.drop_claim_threads_lock = RLock()
        self.drop_claim_stop_event = Event()
        # The report rows of quest claims Twitch accepted, written in order
        # after the claim pass moves on, and whether a writer is draining them
        # (see __defer_claim_report).
        self.drop_claim_reports = deque()
        self.drop_claim_report_lock = Lock()
        self.drop_claim_report_writing = False
        # drop_instance_id -> monotonic time Twitch accepted its claim, or of
        # the last retry since then.
        self.accepted_drop_claims = {}
        # drop_instance_id -> the claim Twitch accepted but will not deliver
        # until the campaign's game account is linked (see
        # __record_unlinked_claim). Written only under the claim lock and
        # always replaced wholesale, so unlinked_drop_report() reads it
        # without the lock.
        self.unlinked_drop_claims = {}
        # Claim requests actually sent, so claim passes only pace requests.
        self.claim_requests_sent = 0
        # Serializes claims: the sync and prompt-claim passes can reach the
        # same drop at once.
        self.claim_drop_lock = Lock()
        self.campaign_game_slugs = {}
        # Reward campaigns (quests) earned by watching, by campaign ID, in
        # the Drop campaign shape and with the account's progress as of the
        # last channel listing that included them (see RewardCampaign.py).
        self.watch_reward_campaigns = {}
        # Held while a record is compared with the stored one and replaced:
        # the discovery and sync threads both store them. Only ever for as
        # long as that takes, never across a request or a write to disk: the
        # claim thread and the main loop read what is due under it.
        self.watch_reward_lock = Lock()
        # Keeps the rows of the Drops report in the order they were decided
        # in (see __save_drop_snapshot_if_new). Held across a write to disk,
        # which can stall, so nothing that only reads the stored records
        # takes it. Taken after the claim locks and before the watch-reward
        # lock, never while holding that one or the analytics mutex.
        # Reentrant: the write is a callback, and one that came to store a
        # record or mark a claim accepted would take it again on the same
        # thread.
        self.drop_report_order_lock = RLock()
        # Held across each read-modify-write of drops_by_category.json, and
        # only for that: analytics_mutex guards the in-memory report alone, so
        # the main loop's read of it never waits behind a slow disk (#392).
        # Taken after the report-order lock and before the watch-reward lock,
        # never while holding that one or the analytics mutex. Reentrant like
        # the report-order lock.
        self.drops_report_file_lock = RLock()
        # The same for now_watching.json.
        self.now_watching_file_lock = Lock()
        # The drop each accepted claim ID was last accepted for. A repeating
        # reward group is claimed under one ID once per repeat.
        self.accepted_claim_drop_ids = {}
        # When the reward-group lookup of a campaign last failed, so it is
        # not repeated on every refresh.
        self.watch_reward_lookup_failures = {}
        # The request order taken when a lane picked ended a quest's lookup
        # wait, by campaign ID (see __wake_waiting_lane_lookups): a lookup
        # sent before then sets no new wait when it fails.
        self.watch_reward_lane_wakes = {}
        # The reads a lane picked on a quest calls for, by campaign ID (see
        # __order_lane_reads): its reward-group lookup and its progress,
        # due whatever their usual waits until one answers.
        self.watch_reward_lane_reads = {}
        # What the reward-group lookup last said of a campaign that asks for
        # watch time, when it found nothing to store, by campaign ID:
        # {"order": the lookup's request order, "listing": that of the
        # listing that said it asks for watch time, "groups": why each group
        # was left out, or None when Twitch did not answer, "floor" and
        # "asked": see __watch_reward_lookup_replaces and
        # __forget_watch_reward_lookup}, or a marker once a listing says it
        # asks for no watch time (see __forget_watch_reward_lookup). Read
        # only for the campaign evaluation log of a campaign that has no
        # record, so one stored later leaves it be: it still says why an
        # evaluation that started before did not watch for it.
        self.watch_reward_unwatchable = {}
        # Of each quest: the request order of the newest answer about its
        # reward groups, and whether some of them failed in it (see
        # __note_groups_word).
        self.watch_reward_groups_word = {}
        # Of each quest an account-wide listing named: the request order of
        # the newest listing to name it, whether that one named it as not
        # open (closed early or ended), the name it gave, whether a listing
        # tagged it as a quest, its end date, and when a listing last named
        # it (see __note_listing_word). The only place that says whether
        # Twitch closed a quest ahead of the end date its record has.
        self.watch_reward_listing_word = {}
        self.watch_reward_claim_thread = None
        # Held from choosing a waiting reward to the answer to its claim
        # (see __claim_waiting_watch_rewards_by_deadline). Taken before the
        # claim lock, never while holding it or the watch-reward lock.
        self.watch_reward_claim_pass_lock = RLock()
        self.watch_reward_claim_requested = False
        # When the claim thread sends a refused claim again, by campaign
        # (see __retry_unaccepted_reward_claims), and what ends its wait
        # for that moment early: a claim to send now, or a sooner moment.
        self.watch_reward_claim_retries = {}
        self.watch_reward_claim_wake = Event()
        # The moments it took for the pass it is making (see
        # __take_due_reward_claim_retries).
        self.watch_reward_claim_taken_retries = {}
        self.watch_reward_pending_starts = set()
        self.watch_reward_finished_rows = frozenset()
        self.watch_reward_earned_rows = frozenset()
        self.watch_reward_unwritten_rows = {}
        self.watch_reward_opening_unevaluated = False
        self.campaign_names = {}
        # Campaign IDs confirmed to require a subscription/gift/cheer rather
        # than watch time. Populated from the account-wide campaign
        # evaluation and consulted by per-channel discovery too, since that
        # channel-specific query doesn't carry the same earn-mechanism field
        # and would otherwise treat a purchase-gated campaign as watchable
        # whenever it lacks personalized claim-state data.
        self.reward_campaign_ids = set()
        self.available_badge_names = None
        self.completed_badge_campaign_signature_cache = None
        self.completed_badge_campaign_signature_lock = Lock()
        self.completed_badge_campaign_signatures_by_id = {}
        self.completed_badge_campaign_unsignable_count = 0
        self.completed_badge_campaign_unsignable_warned_at = None
        self.drop_badge_rewards = []
        self.restart_requested = Event()
        # A restart requested from the dashboard ends a TV login that is
        # still waiting for the user to enter the activation code.
        self.twitch_login.stop_event = self.restart_requested
        self.stream_segment_watchers = {}
        # channel_id -> (ChannelBanStatus or None while unknown, next check
        # time). Only the minute watcher reads and writes it.
        self.channel_bans = {}

    def __request_authentication_restart(self):
        if self.restart_requested.is_set():
            return

        logger.error(
            f"Twitch rejected the saved authorization token for "
            f"{self.twitch_login.username}. The cached login will be cleared and "
            "the miner restarted; follow the reauthentication instructions in "
            "the logs.",
            extra={
                "emoji": ":warning:",
                "event": Events.CONFIGURATION,
                "force_alert": True,
            },
        )
        try:
            Path(self.cookies_file).unlink(missing_ok=True)
        except OSError as error:
            logger.error(
                f"Unable to clear the cached Twitch login: {error}. Restarting "
                "without clearing it could cause a restart loop, so the miner "
                "will stop instead.",
                extra={
                    "emoji": ":warning:",
                    "event": Events.CONFIGURATION,
                    "force_alert": True,
                },
            )
            self.running = False
            # As Stop does: a drop claim waiting to claim or to retry ends now.
            self.stop_drop_claim_workers()
            return

        self.restart_requested.set()
        self.running = False
        # A restart skips the worker shutdown, so the claim threads are told
        # here: one waiting to claim or to retry ends now instead of waiting
        # out its interval. Only told: this can run on a claim thread (a
        # rejected claim), so nothing is waited for.
        self.stop_drop_claim_workers()

    def __log_drop_check(self, message, level=logging.INFO):
        if getattr(self, "log_drop_checks", False) is True:
            logger.log(level, f"[drops-check] {message}")

    def __log_drop_check_json(
        self, label, payload, level=logging.DEBUG, category_log=False
    ):
        if self.log_drop_checks is not True:
            return
        try:
            serialized = json.dumps(payload)
        except (TypeError, ValueError):
            serialized = str(payload)
        logger.log(
            level,
            f"[drops-check] {label}: {serialized}",
            extra={"category_log": category_log},
        )

    def __log_category(self, message, **kwargs):
        extra = kwargs.setdefault("extra", {})
        extra["category_log"] = True
        logger.log(self.category_log_level, message, **kwargs)

    def __eligibility_lock(self):
        # Defensive getattr: some tests construct Twitch via __new__ and skip
        # __init__ (mirroring the evaluated_category_campaigns handling below).
        lock = getattr(self, "category_campaign_eligibility_lock", None)
        if lock is None:
            lock = Lock()
            self.category_campaign_eligibility_lock = lock
        return lock

    def __record_channel_verdict(self, game_slug, login, eligibility):
        """Store the per-channel campaign check's eligibility for a channel.

        Category discovery only seeds provisional counts. A negative verdict
        is kept separately so a later discovery pass cannot overwrite what
        Twitch just said about the channel - doing so made channels Twitch had
        ruled out look eligible after every category refresh, briefly stealing
        the Drops slot until their next stream refresh. A positive verdict
        only clears an earlier negative one, since discovery's seed is just as
        positive. Expired verdicts are pruned here, so games that drop out of
        discovery do not leave entries behind.
        """
        key = (game_slug, login)
        now = time.time()
        with self.__eligibility_lock():
            self.category_campaign_eligibility[key] = eligibility
            fresh_after = now - CHANNEL_VERDICT_FRESHNESS_SECONDS
            verdicts = {
                verdict_key: verdict
                for verdict_key, verdict in (
                    getattr(self, "category_channel_verdicts", None) or {}
                ).items()
                if verdict_key != key and verdict[1] >= fresh_after
            }
            if eligibility[0] == 0:
                verdicts[key] = (eligibility, now)
            self.category_channel_verdicts = verdicts

    def __count_channel_query_failure(self, game_slug, login):
        """Count a failed campaign query for a channel and return how many
        failed in a row. Failures more than CHANNEL_VERDICT_FRESHNESS_SECONDS
        apart do not count as consecutive, and such old entries are pruned."""
        key = (game_slug, login)
        now = time.time()
        stale_before = now - CHANNEL_VERDICT_FRESHNESS_SECONDS
        with self.__eligibility_lock():
            # Defensive getattr: some tests construct Twitch via __new__ and
            # skip __init__.
            failures = {
                failure_key: entry
                for failure_key, entry in (
                    getattr(self, "channel_query_failures", None) or {}
                ).items()
                if entry[1] >= stale_before
            }
            count = failures.get(key, (0, now))[0] + 1
            failures[key] = (count, now)
            self.channel_query_failures = failures
        return count

    def __reset_channel_query_failures(self, game_slug, login):
        key = (game_slug, login)
        if key not in (getattr(self, "channel_query_failures", None) or {}):
            return
        with self.__eligibility_lock():
            self.channel_query_failures = {
                failure_key: entry
                for failure_key, entry in self.channel_query_failures.items()
                if failure_key != key
            }

    def __replace_category_campaign_eligibility(
        self,
        game_slug: str,
        eligibility_by_login: dict,
        keep_undiscovered=False,
        unverified_logins=(),
        unresolved_logins=(),
    ):
        """Atomically replace cached eligibility for one game category.

        A fresh per-channel verdict (see __record_channel_verdict, which only
        keeps negative ones) outranks the discovery seed for a login that is
        still discovered. Verdicts for logins no
        longer discovered are dropped with their eligibility; a channel that
        is rediscovered later is re-checked when it is added again.

        With keep_undiscovered=True (a lookup that failed part-way through, so
        the logins it did not reach were not evaluated) the entries and
        verdicts of logins absent from eligibility_by_login are left alone;
        the given logins are still seeded with the same per-entry rule.

        `unverified_logins` are given logins kept although their live check
        failed (a Drops pick, carrying its previous eligibility); they are
        recorded so the next refresh does not keep them that way again.
        `unresolved_logins` are logins whose live check failed but which were
        not kept: their record stays until a lookup settles their live state,
        so another lookup of the same game cannot reset it while the check
        keeps failing.
        """

        def undiscovered(key):
            return (
                keep_undiscovered
                and key[0] == game_slug
                and key[1] not in eligibility_by_login
            )

        with self.__eligibility_lock():
            verdicts = getattr(self, "category_channel_verdicts", None) or {}
            now = time.time()
            fresh_after = now - CHANNEL_VERDICT_FRESHNESS_SECONDS
            fresh_verdicts = {
                key: verdict
                for key, verdict in verdicts.items()
                if key[0] == game_slug
                and key[1] in eligibility_by_login
                and verdict[1] >= fresh_after
            }
            eligibility_by_login = {
                login: (
                    fresh_verdicts[(game_slug, login)][0]
                    if (game_slug, login) in fresh_verdicts
                    else eligibility
                )
                for login, eligibility in eligibility_by_login.items()
            }
            self.category_channel_verdicts = {
                key: verdict
                for key, verdict in verdicts.items()
                if key[0] != game_slug or undiscovered(key)
            }
            self.category_channel_verdicts.update(fresh_verdicts)
            updated_eligibility = {
                key: value
                for key, value in self.category_campaign_eligibility.items()
                if key[0] != game_slug or undiscovered(key)
            }
            updated_eligibility.update(
                {
                    (game_slug, login): eligibility
                    for login, eligibility in eligibility_by_login.items()
                }
            )
            self.category_campaign_eligibility = updated_eligibility
            # Defensive getattr: some tests construct Twitch via __new__.
            self.unverified_drop_picks = {
                key
                for key in getattr(self, "unverified_drop_picks", None) or ()
                if key[0] != game_slug
                or undiscovered(key)
                or key[1] in unresolved_logins
            } | {(game_slug, login) for login in unverified_logins}
            # A lookup that failed part-way did not evaluate the game, so a
            # kept streamer without an entry must not read as ruled out.
            if not keep_undiscovered:
                evaluated_categories = getattr(
                    self, "evaluated_category_campaigns", None
                )
                if evaluated_categories is None:
                    evaluated_categories = set()
                    self.evaluated_category_campaigns = evaluated_categories
                evaluated_categories.add(game_slug)

        if fresh_verdicts:
            self.__log_drop_check(
                f"Category refresh kept channel check results for {game_slug}: "
                + ", ".join(
                    f"{login} {eligibility} checked {now - checked_at:.0f}s ago"
                    for (_, login), (eligibility, checked_at) in sorted(
                        fresh_verdicts.items()
                    )
                ),
                level=logging.DEBUG,
            )

    def __drop_tracking_key(self, drop, campaign_name=None, category_name=None):
        return "|".join(
            [
                str(drop.id or ""),
                str(drop.item_art_url or ""),
                str(drop.name or ""),
                str(campaign_name or ""),
                str(category_name or ""),
            ]
        )

    @property
    def drop_progress_last_saved(self):
        """The minutes last saved to the report, by tracking key, indexed by
        drop ID (see SavedDropMarks). None on a Twitch built without
        __init__."""
        return getattr(self, "_drop_progress_marks", None)

    @drop_progress_last_saved.setter
    def drop_progress_last_saved(self, value):
        # Any dict assigned (__init__'s, a test's) is wrapped, so that every
        # change goes through the index.
        self._drop_progress_marks = (
            value
            if value is None or isinstance(value, SavedDropMarks)
            else SavedDropMarks(value)
        )

    @property
    def drop_status_last_saved(self):
        """The status last saved to the report, by tracking key, indexed by
        drop ID (see SavedDropMarks). None on a Twitch built without
        __init__."""
        return getattr(self, "_drop_status_marks", None)

    @drop_status_last_saved.setter
    def drop_status_last_saved(self, value):
        # Wrapped as drop_progress_last_saved is.
        self._drop_status_marks = (
            value
            if value is None or isinstance(value, SavedDropMarks)
            else SavedDropMarks(value)
        )

    def __should_save_drop_snapshot(
        self, tracking_key, minutes_watched, status, status_change=False
    ):
        last_saved_minutes = self.drop_progress_last_saved.get(tracking_key, -1)
        last_saved_status = self.drop_status_last_saved.get(tracking_key)
        if minutes_watched > last_saved_minutes:
            return True

        # Terminal state updates can happen without minute changes. A
        # captured reward drop's claim is one too (see
        # __save_drop_snapshot_if_new).
        if (
            status in ["captured", CAPTURED_AWAITING_CLAIM, "failed"]
            and status != last_saved_status
        ):
            return True

        # Any other change of status, at the minutes saved last, only when
        # the caller asks for it: a closed quest's failed row put back in
        # progress when the quest is named open again (see
        # __reconcile_quest_rows).
        return (
            status_change
            and minutes_watched == last_saved_minutes
            and status != last_saved_status
        )

    def __mark_drop_snapshot_saved(self, tracking_key, minutes_watched, status):
        self.drop_progress_last_saved[tracking_key] = minutes_watched
        self.drop_status_last_saved[tracking_key] = status

    def __reward_snapshot_is_stale(
        self, drop_id, minutes_watched, status="in_progress"
    ) -> bool:
        """Whether a progress snapshot of a reward campaign's drop was taken
        from a record older than the stored one. Called with the
        watch-reward lock held.

        The stored record is the newest listing. A snapshot is older than
        it when it has

        - more minutes, on a drop whose window started over in the last
          WATCH_REWARD_STALE_COPY_SECONDS: those of the window before (see
          __forget_snapshots_of_restarted_drops). Only for that long: the
          sync and the watcher renew their copies within it, and minutes
          the watcher learns ahead of the next listing are progress, not an
          older copy;
        - "failed", on a drop the record has still to be earned by a
          deadline to come: its own deadline was that of a window before.
          Not on a quest a listing named as not open, whose drops not
          earned are failed (see __reconcile_quest_rows);
        - in progress, on a drop of a quest a listing named as not open
          (closed early or ended): the copy is from before the listing;
        - fewer, or the same as anything but captured, on a drop since
          earned: saved now, it would put the reported reward back to in
          progress (the minute watcher reports a drop as in progress until
          its own copy is told of the claim), or to failed (a copy from
          before a subscription it also needed was made, looked at after
          its deadline);
        - progress on a repeat before the stored one, which is over, or
          "failed" on one that was earned: from a copy taken before it was
          counted and looked at after its window closed. A repeat lost
          waiting to be claimed is before the stored one too, and its last
          snapshot does say failed."""
        for campaign in list(
            (getattr(self, "watch_reward_campaigns", None) or {}).values()
        ):
            # A group the listing leaves out for now is known as it was last
            # listed: an older copy of it is no newer for that.
            for drop in [
                *(campaign.get("timeBasedDrops") or []),
                *(campaign["_watch_reward"].get("earlier_drops") or {}).values(),
            ]:
                group = drop["_reward_group"]
                if str(drop["id"]) != drop_id:
                    number = group.get("repeat")
                    prefix = repeat_drop_id(group["id"], "")
                    earlier = drop_id[len(prefix) :]
                    if (
                        number is not None
                        and (
                            status == "in_progress"
                            or (
                                status != "captured"
                                and self.__is_reward_row_known_earned(drop_id)
                            )
                        )
                        and drop_id.startswith(prefix)
                        and earlier.isdigit()
                        and int(earlier) < number
                    ):
                        return True
                    continue
                drop_self = drop.get("self") or {}
                watched = drop_self.get("currentMinutesWatched") or 0
                if group.get("claimable") is True or drop_self.get("isClaimed") is True:
                    return status != "captured" or minutes_watched < watched
                # Twitch closed it, maybe ahead of the end date the record
                # still has: its row is not in progress any more (see
                # __reconcile_quest_rows), whatever a copy from before
                # says, and failed is not a deadline of a window before.
                closed = self.__quest_named_closed(campaign.get("id"))
                if closed and status == "in_progress":
                    return True
                if group.get("finished") is True:
                    # Over without being earned: nothing newer is held back.
                    return False
                if status == "failed" and not closed:
                    # The copy's deadline has passed, and the record has the
                    # drop still to be earned: the copy is of a window
                    # before this one, whatever its minutes.
                    ends_at = self.__parse_twitch_datetime(drop.get("endAt"))
                    if ends_at is not None and ends_at > utc_now():
                        return True
                restarted_at = (
                    campaign["_watch_reward"].get("restarted_at") or {}
                ).get(drop_id)
                return (
                    watched < minutes_watched
                    and restarted_at is not None
                    and (time.time() - restarted_at) < WATCH_REWARD_STALE_COPY_SECONDS
                )
        return False

    def __is_reward_row_known_earned(self, drop_id) -> bool:
        """Whether the reward drop is known as earned in this session: a
        stored record has shown it (see __finish_earned_reward_rows), or
        Twitch accepted its claim. A repeat Twitch counts before its claim
        is earned by the claim alone: no record shows it earned after. A
        repeat counted toward a reward that comes with the last one is
        known here too: its minutes are in, which is all this is asked
        for."""
        return drop_id in (getattr(self, "accepted_drop_ids", None) or ()) or any(
            earned_id == drop_id
            for earned_id, _ in getattr(self, "watch_reward_earned_rows", None) or ()
        )

    def __save_drop_snapshot_if_new(
        self,
        tracking_key,
        minutes_watched,
        status,
        save,
        status_change=False,
        awaiting_claim=False,
    ):
        """Call `save` to write this progress snapshot to the report if it
        is to be saved, recording it as saved. Returns whether it was.

        A captured snapshot awaiting its claim (see __reward_row_awaits_claim)
        is recorded as saved apart from a captured one, so that the row is
        written again, without its marker, once the drop is claimed at the
        same minutes.

        Decided, recorded and written in one step, under the report-order
        lock: the sync and the minute watcher work on copies of a reward
        campaign's record, and a listing that finds a window started over
        forgets what was saved for the drop. A copy from before that
        listing, recorded or written after it, would put the old window's
        minutes back in the report over the new one's. So a listing takes
        this lock too, to store its record (see
        __remember_watch_reward_campaign).

        The watch-reward lock, which the stored records are read under, is
        held for the decision alone and not for the write: a write can
        stall (a slow disk, a network share), and the claim thread and the
        main loop take that lock to see what is due. A claim to send again
        in a campaign's last minutes would wait behind the write, past the
        campaign's end."""
        with _drop_report_order_lock(self):
            with _watch_reward_lock(self):
                if self.__reward_snapshot_is_stale(
                    str(tracking_key).split("|", 1)[0], minutes_watched, status
                ):
                    return False
                saved_status = (
                    CAPTURED_AWAITING_CLAIM
                    if awaiting_claim is True and status == "captured"
                    else status
                )
                if (
                    self.__should_save_drop_snapshot(
                        tracking_key, minutes_watched, saved_status, status_change
                    )
                    is False
                ):
                    return False
                self.__mark_drop_snapshot_saved(
                    tracking_key, minutes_watched, saved_status
                )
            save()
            return True

    def __save_watched_drop_progress_if_new(self, drop, save):
        """Call `save` to write the progress of a drop the minute watcher has
        new minutes on, recording them as saved. Returns the minutes saved
        before (-1 for none), or None when there was nothing new to save.
        See __save_drop_snapshot_if_new."""
        progress_key = drop.id
        with _drop_report_order_lock(self):
            with _watch_reward_lock(self):
                last_saved_minutes = self.drop_progress_last_saved.get(progress_key, -1)
                if drop.current_minutes_watched <= last_saved_minutes:
                    return None
                if self.__reward_snapshot_is_stale(
                    str(progress_key), drop.current_minutes_watched
                ):
                    return None
                self.drop_progress_last_saved[progress_key] = (
                    drop.current_minutes_watched
                )
            save()
            return last_saved_minutes

    def __slugify(self, value: str) -> str:
        normalized = unicodedata.normalize("NFKD", str(value))
        ascii_value = normalized.encode("ascii", "ignore").decode("ascii")
        # Drop apostrophes instead of letting the regex below turn them into a
        # hyphen. Twitch's own category slugs (and the slugs users copy into
        # config categories) contract "Clancy's" to "clancys", not "clancy-s" -
        # matching that convention keeps a game_slug computed from a display
        # name consistent with a game_slug computed from a configured category
        # string for every possessive game title (Tom Clancy's ..., Sid
        # Meier's ..., Baldur's Gate, Marvel's ..., Assassin's Creed, ...).
        ascii_value = ascii_value.replace("'", "")
        return re.sub(r"[^a-z0-9]+", "-", ascii_value.lower()).strip("-")

    def __cache_drop_inventory_progress(self, inventory: dict):
        with self.__drop_state_lock("drop_inventory_cache_lock"):
            progress_by_game = {}
            finished_ids = set()
            accepted_claims = getattr(self, "accepted_drop_claims", None) or {}
            # A read that started before a claim was accepted can land after
            # it, still listing the drop as incomplete and without the new
            # instance; the drop ID keeps it out of the caches regardless.
            accepted_ids = getattr(self, "accepted_drop_ids", None) or ()
            # Minutes a light pass published after this Inventory request was
            # sent are newer than the reply; the reply must not move them back.
            read_started = getattr(_drop_inventory_state, "started", None)
            light_patched = (
                {
                    drop_id: patched_minutes
                    for drop_id, (patched_minutes, stamp) in (
                        getattr(self, "drop_light_patched", None) or {}
                    ).items()
                    if stamp > read_started
                }
                if read_started is not None
                else {}
            )
            finished_drops = {}
            for campaign in inventory.get("dropCampaignsInProgress", []) or []:
                if not isinstance(campaign, dict):
                    continue
                finished_drops.update(self.__finished_inventory_drops(campaign))
                game = campaign.get("game") or {}
                game_name = (game.get("displayName") or game.get("name") or "").strip()
                game_slug = self.__slugify(game_name)
                if game_slug == "":
                    continue

                campaign_id = str(campaign.get("id") or "")
                campaign_name = str(campaign.get("name") or "Unknown campaign")
                # The allow-listed channels, or None when any channel counts. A
                # record without allow data takes the campaign's last known
                # scope; failing that, it is still the account's own progress,
                # so it counts for every channel, as before, rather than holding
                # no pick at all.
                scope, channel_logins = self.__known_campaign_scope(
                    campaign_id, campaign
                )
                allowed_channels = (
                    tuple(sorted(channel_logins))
                    if scope is CampaignChannelScope.RESTRICTED
                    else None
                )
                for drop in campaign.get("timeBasedDrops", []) or []:
                    if not isinstance(drop, dict):
                        continue
                    drop_self = drop.get("self")
                    if not isinstance(drop_self, dict):
                        continue
                    required_minutes = drop.get("requiredMinutesWatched") or 0
                    current_minutes = drop_self.get("currentMinutesWatched") or 0
                    newer_minutes = light_patched.get(str(drop.get("id") or ""))
                    if newer_minutes is not None and newer_minutes > current_minutes:
                        current_minutes = newer_minutes
                    instance_id = drop_self.get("dropInstanceID")
                    # An accepted claim counts as claimed; the inventory is lagging.
                    claimed = (
                        drop_self.get("isClaimed") is True
                        or instance_id in accepted_claims
                        or str(drop.get("id") or "") in accepted_ids
                    )
                    # A fully watched drop counts as finished only once it can be
                    # claimed: until Twitch issues its instance, it may still need
                    # watching.
                    if drop.get("id") and (
                        claimed
                        or (instance_id and 0 < required_minutes <= current_minutes)
                    ):
                        finished_ids.add(str(drop["id"]))
                    if claimed or drop_self.get("hasPreconditionsMet") is False:
                        continue

                    if required_minutes <= 0 or current_minutes >= required_minutes:
                        continue
                    # Watching alone cannot earn it until the account subscribes.
                    if drop_sub_requirement_unmet(drop):
                        continue

                    progress_by_game.setdefault(game_slug, []).append(
                        (
                            campaign_id,
                            campaign_name,
                            str(drop.get("id") or ""),
                            str(drop.get("name") or "Unknown drop"),
                            current_minutes,
                            required_minutes,
                            allowed_channels,
                        )
                    )

            # The inventory never lists a watch-earned reward campaign. Its
            # rows come from the stored records, or a channel Twitch stopped
            # crediting would never be noticed for one.
            reward_campaigns = list(self.__watch_reward_campaigns().values())
            reward_rows, reward_finished_ids = self.__watch_reward_progress_rows(
                reward_campaigns
            )
            for game_slug, rows in reward_rows.items():
                progress_by_game.setdefault(game_slug, []).extend(rows)
            finished_ids |= reward_finished_ids
            finished_drops.update(
                self.__finished_reward_drops(reward_campaigns, reward_finished_ids)
            )

            self.drop_inventory_progress = {
                game_slug: tuple(sorted(progress))
                for game_slug, progress in progress_by_game.items()
            }
            self.drop_inventory_minutes_by_drop_id = {
                drop_id: current
                for progress in progress_by_game.values()
                for (_, _, drop_id, _, current, _, _) in progress
                if drop_id
            }
            self.drop_inventory_finished_ids = frozenset(finished_ids)
            self.drop_inventory_progress_updated_at = time.time()
            self.__record_finished_drops(finished_drops)

    def __watch_reward_progress_rows(self, campaigns) -> Tuple[dict, set]:
        """The progress-cache rows of stored reward campaigns, by game
        slug, and the IDs of their drops with nothing left to watch. A
        drop that is only claimable is among them for this session but is
        not saved across restarts (see __finished_reward_drops).

        Only a drop whose own window is open has a row, which leaves out a
        repeat waiting for its next one. It has one under every category it
        counts in: the stall check looks rows up by the watched game."""
        now = utc_now()
        accepted_ids = getattr(self, "accepted_drop_ids", None) or ()
        rows_by_game = {}
        finished_ids = set()
        for campaign in campaigns:
            if self.__is_open_drop_campaign(
                campaign
            ) is not True or self.__quest_named_closed(campaign.get("id")):
                # Twitch ended it: what is left to watch for is no reason to
                # keep a channel in the Drops slot.
                continue
            for drop in campaign.get("timeBasedDrops") or []:
                drop_id = str(drop["id"])
                drop_self = drop.get("self") or {}
                group = drop["_reward_group"]
                if (
                    drop_self.get("isClaimed") is True
                    or group.get("claimable") is True
                    or drop_id in accepted_ids
                ):
                    finished_ids.add(drop_id)
                    continue
                starts_at = self.__parse_twitch_datetime(drop.get("startAt"))
                ends_at = self.__parse_twitch_datetime(drop.get("endAt"))
                if (starts_at is not None and starts_at > now) or (
                    ends_at is not None and ends_at <= now
                ):
                    continue
                required = drop.get("requiredMinutesWatched") or 0
                current = drop_self.get("currentMinutesWatched") or 0
                if required <= 0 or current >= required:
                    continue
                # Watching alone cannot earn it until the account subscribes,
                # so it is no reason to keep a channel in the Drops slot.
                if drop_sub_requirement_unmet(drop):
                    continue
                for category in group.get("categories") or []:
                    game_slug = self.__slugify(
                        category.get("displayName") or category.get("name") or ""
                    )
                    if game_slug == "":
                        continue
                    rows_by_game.setdefault(game_slug, []).append(
                        (
                            str(campaign["id"]),
                            str(campaign.get("name") or "Unknown campaign"),
                            drop_id,
                            str(drop.get("name") or "Unknown drop"),
                            current,
                            required,
                            None,
                        )
                    )
        return rows_by_game, finished_ids

    def __publish_watch_reward_progress(self, campaign_id):
        """Bring the progress cache's rows for a stored reward campaign up
        to date with its record.

        Only a full inventory read rebuilds the cache, and passes in between
        keep it marked fresh: with the rows of an older record still in it,
        the stall check would see a channel that is earning as stalled.

        The record is read here, under the cache lock, and not handed in: of
        two threads that each stored one, the one that stored the older can
        be the last to get here."""
        with self.__drop_state_lock("drop_inventory_cache_lock"):
            if not getattr(self, "drop_inventory_progress_updated_at", 0):
                # Not built yet; the read that builds it includes the record.
                return
            stored = self.__watch_reward_campaigns().get(campaign_id)
            if stored is None:
                return
            progress = getattr(self, "drop_inventory_progress", None) or {}
            replaced_ids = {
                row[2]
                for rows in progress.values()
                for row in rows
                if row[0] == campaign_id
            }
            rows_by_game, finished_ids = self.__watch_reward_progress_rows([stored])
            merged = {
                game: [row for row in rows if row[0] != campaign_id]
                for game, rows in progress.items()
            }
            for game, rows in rows_by_game.items():
                merged.setdefault(game, []).extend(rows)
            self.drop_inventory_progress = {
                game: tuple(sorted(rows)) for game, rows in merged.items() if rows
            }
            minutes = {row[2]: row[4] for rows in rows_by_game.values() for row in rows}
            self.drop_inventory_minutes_by_drop_id = {
                **{
                    drop_id: current
                    for drop_id, current in (
                        getattr(self, "drop_inventory_minutes_by_drop_id", None) or {}
                    ).items()
                    if drop_id not in replaced_ids
                },
                **minutes,
            }
            self.drop_inventory_finished_ids = (
                frozenset(getattr(self, "drop_inventory_finished_ids", None) or ())
                - set(minutes)
            ) | finished_ids
            self.__record_finished_drops(
                self.__finished_reward_drops([stored], finished_ids)
            )

    def __with_inventory_drop_progress(self, campaign: dict) -> dict:
        """Return the campaign with the account's inventory progress applied.

        A channel's advertised campaigns carry no per-account "self" data, so
        every drop looks unwatched there: once a campaign's remaining drops
        need more minutes than are left, it looked impossible to finish even
        though the account was already most of the way through them. Fill in
        the in-progress minutes the latest inventory snapshot reported for the
        same drop IDs, while that snapshot is recent enough (see
        INVENTORY_PROGRESS_OVERLAY_SECONDS): an old snapshot can still list a
        drop that has since been claimed.
        """
        updated_at = getattr(self, "drop_inventory_progress_updated_at", 0)
        if (
            not updated_at
            or (time.time() - updated_at) > INVENTORY_PROGRESS_OVERLAY_SECONDS
        ):
            return campaign
        minutes_by_drop_id = (
            getattr(self, "drop_inventory_minutes_by_drop_id", None) or {}
        )
        if not minutes_by_drop_id:
            return campaign

        changed = False
        drops = []
        for drop in campaign.get("timeBasedDrops", []) or []:
            drop_id = str(drop.get("id") or "") if isinstance(drop, dict) else ""
            if drop_id in minutes_by_drop_id and not isinstance(drop.get("self"), dict):
                drop_self = {
                    "isClaimed": False,
                    "hasPreconditionsMet": True,
                    "currentMinutesWatched": minutes_by_drop_id[drop_id],
                }
                required_subs = drop_required_subs(drop)
                if required_subs:
                    # The snapshot keeps only drops whose subscription
                    # requirement the account had met (see
                    # __cache_drop_inventory_progress).
                    drop_self["currentSubs"] = required_subs
                drop = {**drop, "self": drop_self}
                changed = True
            drops.append(drop)
        if not changed:
            return campaign
        return {**campaign, "timeBasedDrops": drops}

    @staticmethod
    def __drop_progress_label(progress) -> str:
        labels = [
            f"{campaign_name} / {drop_name} ({current}/{required}m)"
            for _, campaign_name, _, drop_name, current, required, _ in progress[:3]
        ]
        if len(progress) > 3:
            labels.append(f"{len(progress) - 3} more")
        return ", ".join(labels)

    def __drop_progress_streamer_cooldowns(
        self, streamers, now: float, stall_seconds: float
    ) -> set:
        if stall_seconds <= 0:
            self.drop_watch_health = {}
            return set()

        progress_by_game = getattr(self, "drop_inventory_progress", {})
        health = getattr(self, "drop_watch_health", {})
        self.drop_watch_health = health

        for game_slug in list(health):
            if game_slug not in progress_by_game:
                health.pop(game_slug, None)
                continue
            blocked_until = health[game_slug].get("blocked_until", {})
            for username, deadline in list(blocked_until.items()):
                if deadline <= now:
                    blocked_until.pop(username, None)

        inventory_updated_at = getattr(self, "drop_inventory_progress_updated_at", 0)
        if inventory_updated_at == 0 or (now - inventory_updated_at) > 3 * 60:
            return {
                (game_slug, username)
                for game_slug, state in health.items()
                for username, deadline in state.get("blocked_until", {}).items()
                if deadline > now
            }

        # A configured or followed stream that took the Drops slot from a
        # discovered pick it covers is watched for stalls too. When Twitch
        # does not credit it, it stops covering discovered picks for the rest
        # of that broadcast and the slot goes back to the rules it had before
        # covering existed; the stream itself is not benched.
        covering_streamer = getattr(self, "drop_slot_covering_streamer", None)
        current_broadcasts = {
            streamer.username: getattr(streamer.stream, "broadcast_id", None)
            for streamer in streamers
        }
        self.drop_cover_revoked = {
            key
            for key in getattr(self, "drop_cover_revoked", None) or set()
            if key[1] in current_broadcasts and current_broadcasts[key[1]] == key[2]
        }
        watched_streamers = [
            streamer
            for streamer in streamers
            if streamer.is_watching is True
            and (
                is_category_tier(streamer)
                or (
                    covering_streamer is not None
                    and streamer.username == covering_streamer
                )
            )
            and self.__drops_condition(streamer) is True
        ]
        for streamer in watched_streamers:
            game_name = streamer.stream.game_name() or ""
            game_slug = self.__slugify(game_name)
            progress = progress_by_game.get(game_slug)
            if not progress:
                continue

            state = health.setdefault(
                game_slug,
                {
                    "username": streamer.username,
                    "progress": progress,
                    "last_progress_at": now,
                    "blocked_until": {},
                    "rotation_from": None,
                    "waiting_for_alternative": None,
                },
            )
            blocked_until = state["blocked_until"]

            if state.get("username") != streamer.username:
                state["username"] = streamer.username
                state["progress"] = progress
                state["last_progress_at"] = now
                state["waiting_for_alternative"] = None
                continue

            if state.get("progress") != progress:
                rotated_from = state.get("rotation_from")
                if rotated_from and rotated_from != streamer.username:
                    logger.info(
                        f"{Fore.GREEN}Drop progress resumed on {streamer.username} "
                        f"after rotating from {rotated_from}: "
                        f"{self.__drop_progress_label(progress)}{Fore.RESET}",
                        extra={
                            "emoji": ":white_check_mark:",
                            "event": Events.DROP_STATUS,
                        },
                    )
                state["progress"] = progress
                state["last_progress_at"] = now
                state["rotation_from"] = None
                state["waiting_for_alternative"] = None
                continue

            stalled_for = now - state["last_progress_at"]
            if stalled_for < stall_seconds:
                continue

            if streamer.username == covering_streamer:
                self.drop_cover_revoked.add(
                    (
                        game_slug,
                        streamer.username,
                        getattr(streamer.stream, "broadcast_id", None),
                    )
                )
                state["username"] = None
                state["rotation_from"] = streamer.username
                state["waiting_for_alternative"] = None
                logger.warning(
                    f"{Fore.YELLOW}Drop progress has not changed for "
                    f"{stalled_for / 60:.0f}m on {streamer.username}, which was "
                    "standing in for the discovered Drops pick; it no longer "
                    "replaces the discovered pick on this broadcast. Current "
                    f"progress: {self.__drop_progress_label(progress)}"
                    f"{Fore.RESET}",
                    extra={
                        "emoji": ":arrows_counterclockwise:",
                        "event": Events.DROP_STATUS,
                    },
                )
                continue

            alternatives = []
            for candidate in streamers:
                if (
                    candidate.username == streamer.username
                    or candidate.is_online is not True
                    or not is_category_tier(candidate)
                    or self.__slugify(candidate.stream.game_name() or "") != game_slug
                    or self.__drops_condition(candidate) is not True
                    or blocked_until.get(candidate.username, 0) > now
                    or (candidate.online_at != 0 and (now - candidate.online_at) <= 30)
                ):
                    continue
                alternatives.append(candidate.username)

            if alternatives:
                blocked_until[streamer.username] = now + stall_seconds
                state["username"] = None
                state["rotation_from"] = streamer.username
                state["waiting_for_alternative"] = None
                logger.warning(
                    f"{Fore.YELLOW}Drop progress has not changed for "
                    f"{stalled_for / 60:.0f}m on {streamer.username}; rotating to "
                    f"another eligible {game_name} channel ({', '.join(alternatives)}). "
                    f"Current progress: {self.__drop_progress_label(progress)}"
                    f"{Fore.RESET}",
                    extra={
                        "emoji": ":arrows_counterclockwise:",
                        "event": Events.DROP_STATUS,
                    },
                )
            elif state.get("waiting_for_alternative") != streamer.username:
                state["waiting_for_alternative"] = streamer.username
                logger.warning(
                    f"{Fore.YELLOW}Drop progress has not changed for "
                    f"{stalled_for / 60:.0f}m on {streamer.username}, but no other "
                    f"eligible live {game_name} channel is available; continuing to "
                    f"watch. Current progress: {self.__drop_progress_label(progress)}"
                    f"{Fore.RESET}",
                    extra={"emoji": ":warning:", "event": Events.DROP_STATUS},
                )

        return {
            (game_slug, username)
            for game_slug, state in health.items()
            for username, deadline in state.get("blocked_until", {}).items()
            if deadline > now
        }

    def __drop_variant_entries(self, drop_dict):
        benefit_edges = drop_dict.get("benefitEdges", []) or []
        variants = []

        if benefit_edges == []:
            variants.append(
                {
                    "name": drop_dict.get("name"),
                    "benefit": drop_dict.get("name"),
                    "item_art_url": None,
                }
            )
            return variants

        for edge in benefit_edges:
            benefit = edge.get("benefit", {}) if isinstance(edge, dict) else {}
            variants.append(
                {
                    "name": benefit.get("name") or drop_dict.get("name"),
                    "benefit": benefit.get("name") or drop_dict.get("name"),
                    "item_art_url": self.__extract_edge_art_url(benefit),
                }
            )

        return variants

    def __extract_edge_art_url(self, benefit):
        if not isinstance(benefit, dict):
            return None

        for key in [
            "imageAssetURL",
            "imageAssetUrl",
            "imageURL",
            "imageUrl",
            "thumbnailURL",
            "thumbnailUrl",
        ]:
            if benefit.get(key):
                return benefit.get(key)
        return None

    def __is_watch_reward_drop(self, drop_id) -> bool:
        """Whether the drop is a group of a stored reward campaign, whichever
        of its repeats. A group the newest listing left out, kept as last
        listed (see __keep_repeat_drop_ids), is one too: its row is named
        for the group and its repeat when __reconcile_quest_rows writes it,
        as when the sync and the watcher did, so they keep one dedupe key."""
        group_id = str(drop_id).split("#", 1)[0]
        return any(
            drop["_reward_group"]["id"] == group_id
            for campaign in list(
                (getattr(self, "watch_reward_campaigns", None) or {}).values()
            )
            for drop in [
                *(campaign.get("timeBasedDrops") or []),
                *(
                    (campaign.get("_watch_reward") or {}).get("earlier_drops") or {}
                ).values(),
            ]
        )

    def __reward_row_awaits_claim(self, drop_id, is_claimed=None, instance_id=None):
        """Whether a captured report row of this drop is of a stored reward
        campaign's drop still to be claimed: not claimed, and Twitch has
        accepted no claim of it. Such a row is marked "awaiting_claim", and
        restore_captured_drops does not save it across restarts: Twitch can
        hold a group's reward until a game account is linked (see
        __finished_reward_drops). Without is_claimed, the stored record
        says whether the drop is claimed.

        Reads the stored records without the watch-reward lock, as
        __is_watch_reward_drop does: a report row is written under the
        analytics mutex, which comes after that lock."""
        drop_id = str(drop_id or "")
        if not drop_id or not self.__is_watch_reward_drop(drop_id):
            return False
        if drop_id in (getattr(self, "accepted_drop_ids", None) or ()):
            return False
        accepted_claims = getattr(self, "accepted_drop_claims", None) or {}
        if is_claimed is None:
            drop_self = (self.__stored_watch_reward_drop(drop_id) or {}).get(
                "self"
            ) or {}
            is_claimed = drop_self.get("isClaimed") is True
            instance_id = instance_id or drop_self.get("dropInstanceID")
        if is_claimed is True:
            return False
        return not (instance_id and instance_id in accepted_claims)

    def __reward_row_claim_settled(self, drop_id) -> bool:
        """Whether this session has seen the drop's reward claimed or its
        claim accepted: the evidence a report row marked "awaiting_claim"
        loses its marker on.

        Not the same as the row no longer awaiting its claim: a drop of a
        reward campaign this session has not listed (yet) is not a stored
        reward drop at all, which says nothing about its claim. After a
        restart the report's rows come back before the reward campaigns are
        listed again, and an unrelated campaign's listing marks the earned
        rows of the whole report (see __finish_earned_reward_rows): a row
        whose marker went then would be saved as finished on the next
        restart while its reward may still wait for a game account link.

        Reads the stored records without the watch-reward lock, as
        __reward_row_awaits_claim does."""
        drop_id = str(drop_id or "")
        if not drop_id:
            return False
        if drop_id in (getattr(self, "accepted_drop_ids", None) or ()):
            return True
        drop_self = (self.__stored_watch_reward_drop(drop_id) or {}).get("self") or {}
        if drop_self.get("isClaimed") is True:
            return True
        instance_id = drop_self.get("dropInstanceID")
        return bool(
            instance_id
            and instance_id in (getattr(self, "accepted_drop_claims", None) or {})
        )

    def __stored_watch_reward_drop(self, drop_id):
        """The stored reward campaigns' drop with this ID, or None."""
        return next(
            (
                drop
                for campaign in list(
                    (getattr(self, "watch_reward_campaigns", None) or {}).values()
                )
                for drop in campaign.get("timeBasedDrops") or []
                if str(drop.get("id")) == str(drop_id)
            ),
            None,
        )

    def __drop_variant_entries_from_drop(self, drop):
        variants = []
        benefit_edges = getattr(drop, "benefit_edges", []) or []

        if self.__is_watch_reward_drop(drop.id):
            # One row, named for the group and its repeat as the minute
            # watcher names it: the reward's own name is the same for every
            # repeat, and the sync and the watcher write the same row.
            edge = benefit_edges[0] if benefit_edges else None
            benefit = edge.get("benefit", {}) if isinstance(edge, dict) else {}
            return [
                {
                    "name": drop.name,
                    "benefit": benefit.get("name") or drop.benefit,
                    "item_art_url": self.__extract_edge_art_url(benefit)
                    or drop.item_art_url,
                }
            ]

        if benefit_edges == []:
            variants.append(
                {
                    "name": drop.name,
                    "benefit": drop.benefit,
                    "item_art_url": drop.item_art_url,
                }
            )
            return variants

        for edge in benefit_edges:
            benefit = edge.get("benefit", {}) if isinstance(edge, dict) else {}
            variants.append(
                {
                    "name": benefit.get("name") or drop.name,
                    "benefit": benefit.get("name") or drop.benefit,
                    "item_art_url": self.__extract_edge_art_url(benefit)
                    or drop.item_art_url,
                }
            )

        return variants

    def __save_drop_snapshot_from_dict(
        self,
        drop_dict,
        campaign=None,
        streamer_username=None,
        campaign_name_override=None,
        category_name_override=None,
        status_override=None,
        status_change=False,
        restore_on_error=False,
    ):
        """Save a snapshot of the drop's progress to the report, if it is
        new (see __save_drop_snapshot_if_new). `status_change` also saves
        one whose status alone changed (see __should_save_drop_snapshot).

        A drop is saved once per variant, each its own file replace of the
        drop's report row. With `restore_on_error` (__reconcile_quest_rows),
        a variant whose write fails has what was saved for the drop, and its
        rows in the in-memory report, put back as they were before that
        variant (see __restore_drop_report_rows), and the error is raised:
        the variants written before it stay written, so memory and the file
        agree on each row."""
        drop_self = drop_dict.get("self")
        if not isinstance(drop_self, dict):
            return

        try:
            drop = Drop(drop_dict)
            drop.update(drop_self)
        except (KeyError, TypeError, ValueError):
            return

        if drop.has_preconditions_met is False:
            return

        # A drop is reported by its minutes, so one waiting to be claimed
        # reads as captured before its claim is accepted. That goes for a
        # reward group too: the record cannot tell a reward claimed outside
        # the miner from one lost unclaimed (the next repeat follows either
        # with the same count), and a row that waited for the miner's own
        # claim would stay in progress for good after the former.
        is_done = drop.is_claimed is True or (
            drop.current_minutes_watched >= drop.minutes_required
            # Its minutes alone do not earn a drop that also needs a
            # subscription the account has not made.
            and drop.needs_subscription() is False
        )
        is_expired = (
            getattr(drop, "end_at", None) is not None and utc_now() > drop.end_at
        )
        if (
            isinstance(drop_dict.get("_reward_group"), dict)
            and is_done is not True
            and drop.start_at > utc_now()
        ):
            # A reward group's next repeat, before its window opens: nothing
            # can be earned on it yet, and a row at 0 minutes would read as
            # a reward the miner is failing to earn.
            return

        progress_key = self.__drop_tracking_key(
            drop,
            campaign_name=campaign_name_override,
            category_name=category_name_override,
        )
        # Not done by its deadline, whether the minutes or a subscription
        # were short.
        status = (
            "captured"
            if is_done is True
            else ("failed" if is_expired else "in_progress")
        )

        effective_status = status_override or status
        awaiting_claim = (
            effective_status == "captured"
            and self.__reward_row_awaits_claim(
                drop.id, drop.is_claimed, drop.drop_instance_id
            )
        )

        drop_id = str(drop.id)
        for variant in self.__drop_variant_entries_from_drop(drop):
            variant_key = "|".join(
                [
                    progress_key,
                    str(variant.get("name") or ""),
                    str(variant.get("item_art_url") or ""),
                ]
            )

            def save_variant(variant=variant, variant_key=variant_key):
                self.__save_drop_snapshot_if_new(
                    variant_key,
                    drop.current_minutes_watched,
                    effective_status,
                    functools.partial(
                        self.__save_drop_progress_analytics,
                        drop,
                        campaign=campaign,
                        streamer_username=streamer_username,
                        campaign_name_override=campaign_name_override,
                        category_name_override=category_name_override,
                        status_override=effective_status,
                        item_name_override=variant.get("name"),
                        benefit_override=variant.get("benefit"),
                        item_art_url_override=variant.get("item_art_url"),
                    ),
                    status_change=status_change,
                    awaiting_claim=awaiting_claim,
                )

            if not restore_on_error:
                save_variant()
                continue
            # Read, written and put back under the report-order lock, so
            # nothing else saves the drop in between. The variants written
            # before this one stay written, as they are in the file.
            with _drop_report_order_lock(self):
                with _watch_reward_lock(self):
                    marks = self.__saved_drop_snapshot_marks(drop_id)
                    rows = self.__drop_report_rows_of(drop_id)
                try:
                    save_variant()
                except (OSError, ValueError):
                    with _watch_reward_lock(self):
                        self.__restore_saved_drop_snapshot_marks(drop_id, marks)
                        self.__restore_drop_report_rows(drop_id, rows)
                    raise

    def scrape_drop_progress_from_inventory(self, reason="startup"):
        self.__log_drop_check(f"inventory scrape started ({reason})")
        inventory = self.__get_inventory()
        if inventory in [None, {}] or inventory.get("dropCampaignsInProgress") in [
            None,
            {},
        ]:
            reconciled = self.__reconcile_awarded_game_event_drops(inventory)
            if reconciled > 0:
                self.__log_drop_check(
                    f"inventory scrape reconciled {reconciled} awarded gameEventDrops"
                )
            self.__log_drop_check("inventory scrape finished: no campaigns in progress")
            return 0

        saved = 0
        for progress in inventory.get("dropCampaignsInProgress", []):
            progress_game = progress.get("game") or {}
            category_name_override = (
                progress_game.get("displayName")
                or progress_game.get("name")
                or "Unknown"
            )
            campaign_name_override = progress.get("name")

            for drop_dict in progress.get("timeBasedDrops", []):
                drop_self = drop_dict.get("self")
                if not isinstance(drop_self, dict):
                    continue

                try:
                    drop = Drop(drop_dict)
                    drop.update(drop_self)
                except (KeyError, TypeError, ValueError):
                    continue

                is_done = drop.is_claimed is True or (
                    drop.current_minutes_watched >= drop.minutes_required
                    and drop.needs_subscription() is False
                )
                is_expired = (
                    getattr(drop, "end_at", None) is not None
                    and utc_now() > drop.end_at
                )

                if drop.has_preconditions_met is not False:
                    progress_key = self.__drop_tracking_key(
                        drop,
                        campaign_name=campaign_name_override,
                        category_name=category_name_override,
                    )
                    status = (
                        "captured"
                        if is_done is True
                        else ("failed" if is_expired else "in_progress")
                    )
                    awaiting_claim = (
                        status == "captured"
                        and self.__reward_row_awaits_claim(
                            drop.id, drop.is_claimed, drop.drop_instance_id
                        )
                    )
                    variant_saved = False
                    for variant in self.__drop_variant_entries_from_drop(drop):
                        variant_key = "|".join(
                            [
                                progress_key,
                                str(variant.get("name") or ""),
                                str(variant.get("item_art_url") or ""),
                            ]
                        )
                        if self.__save_drop_snapshot_if_new(
                            variant_key,
                            drop.current_minutes_watched,
                            status,
                            functools.partial(
                                self.__save_drop_progress_analytics,
                                drop,
                                campaign=None,
                                streamer_username=None,
                                campaign_name_override=campaign_name_override,
                                category_name_override=category_name_override,
                                status_override=status,
                                item_name_override=variant.get("name"),
                                benefit_override=variant.get("benefit"),
                                item_art_url_override=variant.get("item_art_url"),
                            ),
                            awaiting_claim=awaiting_claim,
                        ):
                            variant_saved = True

                    if variant_saved is True:
                        saved += 1

        reconciled = self.__reconcile_awarded_game_event_drops(inventory)
        if reconciled > 0:
            self.__log_drop_check(
                f"inventory scrape reconciled {reconciled} awarded gameEventDrops"
            )

        self.__log_drop_check(
            f"inventory scrape finished: saved {saved} progress snapshots"
        )
        return saved

    def __restart_pending(self):
        restart_requested = getattr(self, "restart_requested", None)
        return restart_requested is not None and restart_requested.is_set()

    def __client_id(self):
        """The client ID that issued the login token (TV, or Android when
        android_login is on); Twitch rejects a token sent with another."""
        return getattr(getattr(self, "twitch_login", None), "client_id", CLIENT_ID)

    def login(self):
        if not os.path.isfile(self.cookies_file):
            if self.twitch_login.login_flow():
                try:
                    self.twitch_login.save_cookies(self.cookies_file)
                except Exception:
                    # A restart landing during the last request must not turn
                    # a failed save into a crash; the runner restarts and the
                    # next start logs in again.
                    if not self.__restart_pending():
                        raise
                    logger.exception("Could not save the login before restarting")
                    return
            elif self.__restart_pending():
                # The login was stopped for a restart; run() returns next.
                return
            elif self.__client_id() == ANDROID_CLIENT_ID:
                # Without a token every request would fail.
                raise WrongCookiesException(
                    "Android login failed; see the messages above"
                )
            else:
                # The TV flow gives up when Twitch refuses a device code or
                # the account lookup after activation fails (for example a
                # username Twitch doesn't know). Running on would start
                # mining without an account id or a saved login.
                saved = self.__save_tv_login_after_unavailable_lookup()
                if self.__restart_pending():
                    # Requested while the login was saved; run() returns next.
                    return
                if saved:
                    raise WrongCookiesException(
                        "Twitch was unavailable to look up the account after "
                        "the TV login; the login was saved, so the next start "
                        "won't ask for a new activation"
                    )
                raise WrongCookiesException("TV login failed; see the messages above")
        else:
            self.twitch_login.load_cookies(self.cookies_file)
            self.twitch_login.set_token(self.twitch_login.get_auth_token())
            if self.__client_id() == ANDROID_CLIENT_ID:
                logger.info(
                    "Using the saved Android app login "
                    f"({os.path.basename(self.cookies_file)}); "
                    f"{ANDROID_LOGIN_ENV_VAR} is only read when that file "
                    "doesn't exist",
                    extra={"emoji": ":iphone:", "default_color": ANDROID_LOGIN_COLOR},
                )
            # A saved login without an account id (an old or hand-made
            # cookies file) needs the lookup; without it the miner would mine
            # and send watch events with no user id.
            if self.twitch_login.get_cookie_value("persistent") is None:
                try:
                    found = self.twitch_login.check_login()
                except Exception:
                    # A restart requested while the lookup was in flight must
                    # not be lost to the lookup failing.
                    if not self.__restart_pending():
                        raise
                    logger.exception("Could not look up the account before restarting")
                    return
                if not found:
                    self.__saved_login_lookup_failed()
                    return
                self.__save_looked_up_user_id()
        # Keep the shared typed-GQL session in sync with Twitch's current web
        # client version. The legacy transport refreshed this before every
        # request; once per authenticated startup avoids stale headers without
        # adding a network request to every operation.
        self.update_client_version()

    def __save_looked_up_user_id(self):
        """Write the account id the lookup found into the saved login, so
        later starts skip the lookup. A failed write is not fatal: the next
        start looks the account up again."""
        try:
            self.twitch_login.save_user_id(self.cookies_file)
        except OSError:
            logger.warning(
                "Could not save the account id to the saved login; the next "
                "start looks it up again",
                exc_info=True,
            )

    def __save_tv_login_after_unavailable_lookup(self):
        """Save the token from a TV login whose account lookup failed only
        because Twitch couldn't be reached or had a server error, so the next
        start looks the account up again instead of asking for a new
        activation. A refused login or an unknown account saves nothing.
        True once saved."""
        twitch_login = self.twitch_login
        if not getattr(twitch_login, "user_lookup_unavailable", False):
            return False
        if not twitch_login.token:
            return False
        try:
            # No account id yet: the saved login has no "persistent" value,
            # and the next start looks the account up.
            twitch_login.save_cookies(self.cookies_file)
        except Exception:
            logger.exception("Could not save the TV login")
            return False
        return True

    def __saved_login_lookup_failed(self):
        if self.__restart_pending():
            # Requested while the lookup ran; run() returns next.
            return
        if getattr(self.twitch_login, "user_lookup_unauthorized", False):
            # The saved token is no longer valid: clear it and restart into
            # a new login, as a rejected token does anywhere else.
            self.__request_authentication_restart()
            if self.__restart_pending():
                return
        raise WrongCookiesException(
            "The saved login has no account id and looking it up failed; "
            "see the messages above"
        )

    # === STREAMER / STREAM / INFO === #
    @staticmethod
    def _streamer_state_lock(streamer):
        """The lock that guards this streamer's online state (see
        streamer_state_lock())."""
        username = getattr(streamer, "username", None)
        if username is None:
            return nullcontext()
        return streamer_state_lock(username)

    @staticmethod
    def _streamer_refresh_lock(streamer):
        """The lock that serializes this streamer's refreshes (see
        streamer_refresh_lock()); a private one for a streamer without a
        username."""
        username = getattr(streamer, "username", None)
        if username is None:
            return RLock()
        return streamer_refresh_lock(username)

    @staticmethod
    def _streamer_state_generation(streamer):
        username = getattr(streamer, "username", None)
        return 0 if username is None else streamer_state_generation(username)

    def _refresh_superseded(self, streamer, generation):
        """Whether the streamer's state moved on since generation was read,
        while a refresh's requests were out (see bump_streamer_state()).

        The reply is then older than what happened meanwhile, so it is
        dropped and the next online check asks Twitch again. Called under
        the state lock.
        """
        if self._streamer_state_generation(streamer) == generation:
            return False
        request_refresh = getattr(streamer.stream, "request_refresh", None)
        if callable(request_refresh):
            request_refresh()
        logger.debug(
            f"Dropping a stream refresh for {streamer.username}: its online "
            "state changed while Twitch answered"
        )
        return True

    def update_stream(self, streamer):
        """Refresh the stream info if it is due.

        Raises StreamerIsOfflineException when Twitch reports the stream
        offline. The requests run outside the state lock, so websocket
        handlers never wait for Twitch; a reply that something newer
        overtook meanwhile is dropped.
        """
        with self._streamer_refresh_lock(streamer):
            generation = self._streamer_state_generation(streamer)
            fetched = self._fetch_stream_update(streamer)
            if fetched is None:
                return
            with self._streamer_state_lock(streamer):
                if self._refresh_superseded(streamer, generation):
                    return
                self._apply_stream_update(streamer, fetched)
            self._update_stream_campaigns(streamer)

    def _fetch_stream_update(self, streamer):
        """Fetch the stream info if a refresh is due.

        Returns (request time, stream info), or None when no refresh is due
        or the request failed. Raises StreamerIsOfflineException.
        """
        if streamer.stream.update_required() is not True:
            return None
        # The response proves the stream was live at some point after the
        # request went out, so the request time is a safe "seen live".
        requested_at = time.time()
        stream_info = self.get_stream_info(streamer)
        if stream_info is None:
            return None
        return requested_at, stream_info

    def _apply_stream_update(self, streamer, fetched):
        """Apply a _fetch_stream_update() reply. Called under the state
        lock; makes no requests."""
        requested_at, stream_info = fetched
        with history_journal.lifecycle_lock(streamer.username):
            streamer.stream.update(
                seen_live_at=requested_at,
                broadcast_id=stream_info["stream"]["id"],
                title=stream_info["broadcastSettings"]["title"],
                game=stream_info["broadcastSettings"]["game"],
                tags=stream_info["stream"]["tags"],
                viewers_count=stream_info["stream"]["viewersCount"],
            )
            # A new broadcast, game or title while online (repeats of the
            # last one are skipped).
            history_journal.JOURNAL.record_live(streamer)

            # Under the same lock: the minute watcher reads the payload and
            # History's watch token together, so they name one broadcast.
            event_properties = {
                "channel_id": streamer.channel_id,
                "broadcast_id": streamer.stream.broadcast_id,
                "player": "site",
                "user_id": self.twitch_login.get_user_id(),
                "live": True,
                "channel": streamer.username,
            }

            if (
                streamer.stream.game_name() is not None
                and streamer.stream.game_id() is not None
            ):
                event_properties["game"] = streamer.stream.game_name()
                event_properties["game_id"] = streamer.stream.game_id()

            streamer.stream.payload = [
                {"event": "minute-watched", "properties": event_properties}
            ]

    def _update_stream_campaigns(self, streamer):
        """Resolve the campaigns of the stream info just applied. Makes
        requests, so it runs outside the state lock."""
        if streamer.settings.claim_drops is True:
            # Update also the campaigns_ids so we are sure to tracking the correct campaign
            streamer.stream.campaigns_ids = self.__get_campaign_ids_from_streamer(
                streamer
            )

    def get_spade_url(self, streamer):
        try:
            # fixes AttributeError: 'NoneType' object has no attribute 'group'
            # headers = {"User-Agent": self.user_agent}
            from TwitchChannelPointsMiner.constants import USER_AGENTS

            headers = {"User-Agent": USER_AGENTS["Linux"]["FIREFOX"]}

            main_page_request = HttpSession.get(
                streamer.streamer_url, headers=headers, timeout=(5, 20)
            )
            response = main_page_request.text
            # logger.info(response)
            regex_settings = r"(https://static\.twitchcdn\.net/config/settings.*?js|https://assets\.twitch\.tv/config/settings.*?\.js)"
            settings_match = re.search(regex_settings, response)
            if settings_match is None:
                logger.error(
                    "Something went wrong during extraction of 'spade_url': "
                    f"settings URL not found on {streamer.streamer_url}"
                )
                return
            settings_url = settings_match.group(1)

            settings_request = HttpSession.get(
                settings_url, headers=headers, timeout=(5, 20)
            )
            response = settings_request.text
            regex_spade = '"spade_url":"(.*?)"'
            spade_match = re.search(regex_spade, response)
            if spade_match is None:
                logger.error(
                    "Something went wrong during extraction of 'spade_url': "
                    f"spade_url not found in {settings_url}"
                )
                return
            streamer.stream.spade_url = spade_match.group(1)
        except requests.exceptions.RequestException as e:
            logger.error(f"Something went wrong during extraction of 'spade_url': {e}")

    def get_broadcast_id(self, streamer):
        stream_info = self.get_stream_info(streamer)
        if stream_info is None:
            return None
        return stream_info["stream"]["id"]

    def get_stream_info(self, streamer):
        try:
            response = self.gql.video_player_stream_info_overlay_channel(
                streamer.username
            )
        except RetryError as error:
            logger.error(f"Error getting stream info for {streamer.username}: {error}")
            return None
        if response.user is None or response.user.stream is None:
            raise StreamerIsOfflineException
        game = response.user.broadcast_settings.game
        return {
            "stream": {
                "id": response.user.stream.id,
                "tags": [
                    {"id": tag.id, "localizedName": tag.localized_name}
                    for tag in response.user.stream.tags
                ],
                "viewersCount": response.user.stream.viewers_count,
            },
            "broadcastSettings": {
                "title": response.user.broadcast_settings.title,
                "game": (
                    {}
                    if game is None
                    else {
                        "id": game.id,
                        "displayName": game.display_name,
                        "name": game.name,
                    }
                ),
            },
        }

    def check_streamer_online(self, streamer, blocking=True):
        """Refresh the streamer and mark it online or offline to match.

        Refreshes of one streamer run one at a time (the refresh lock). With
        blocking=False, return at once when another thread is already
        refreshing it: a websocket handler must not wait for Twitch.
        """
        refresh_lock = self._streamer_refresh_lock(streamer)
        if not refresh_lock.acquire(blocking=blocking):
            return
        try:
            went_online = self._check_streamer_online_locked(streamer)
        finally:
            refresh_lock.release()
        if went_online is True:
            # After both locks: two GQL requests, and the check already
            # handles the broadcast changing while they run.
            self.reconcile_watch_streak(streamer)

    def _check_streamer_online_locked(self, streamer):
        """Called under the refresh lock. Returns whether the streamer went
        online. The requests run outside the state lock, and each reply is
        applied, with the online/offline change it leads to, in one hold of
        it, unless the state moved on while the requests were out."""
        if time.time() < streamer.offline_at + 60:
            return False

        generation = self._streamer_state_generation(streamer)
        if streamer.is_online is False:
            try:
                self.get_spade_url(streamer)
                fetched = self._fetch_stream_update(streamer)
            except StreamerIsOfflineException:
                with self._streamer_state_lock(streamer):
                    if not self._refresh_superseded(streamer, generation):
                        streamer.set_offline()
                return False
            if fetched is not None:
                with self._streamer_state_lock(streamer):
                    if self._refresh_superseded(streamer, generation):
                        return False
                    self._apply_stream_update(streamer, fetched)
                self._update_stream_campaigns(streamer)
            # get_stream_info() returns None on a transient GQL failure
            # instead of raising, which leaves the stream un-updated. Only
            # announce the streamer online once its stream info loaded;
            # otherwise the next check retries.
            if streamer.stream.update_required() is True:
                return False
            with self._streamer_state_lock(streamer):
                # Checked again: a stream-down can arrive while the
                # campaigns load, and the stream is not online yet, so the
                # handler leaves it to this check.
                if self._refresh_superseded(streamer, generation):
                    return False
                streamer.set_online(self.__streamer_drops_description(streamer))
            return True

        try:
            fetched = self._fetch_stream_update(streamer)
        except StreamerIsOfflineException:
            with self._streamer_state_lock(streamer):
                if not self._refresh_superseded(streamer, generation):
                    streamer.set_offline()
            return False
        if fetched is not None:
            with self._streamer_state_lock(streamer):
                if self._refresh_superseded(streamer, generation):
                    return False
                self._apply_stream_update_and_transition(streamer, fetched)
            self._update_stream_campaigns(streamer)
        # A failed extraction while going online is otherwise never
        # retried for this broadcast, and minute-watched events need it.
        if streamer.stream.spade_url is None:
            self.get_spade_url(streamer)
        return False

    def _apply_stream_update_and_transition(self, streamer, fetched):
        """Apply a refresh of an online streamer and, when it shows a new
        broadcast, run the offline/online change the miner missed. Called
        under the state lock.

        All of it under the streamer's lifecycle lock (reentrant): the
        minute watcher never sees the new broadcast before the missed
        offline/online, which would end the watch its request belongs to.
        """
        with history_journal.lifecycle_lock(streamer.username):
            self.__apply_stream_update_and_transition(streamer, fetched)

    def __apply_stream_update_and_transition(self, streamer, fetched):
        live_snapshot = getattr(streamer.stream, "live_snapshot", None)
        if callable(live_snapshot):
            # One read of both, so this broadcast's ID is never paired with
            # another broadcast's last-seen time, inventing a short gap.
            previous_broadcast_id, previous_seen_live_at = live_snapshot()
        else:
            previous_broadcast_id = streamer.stream.broadcast_id
            previous_seen_live_at = getattr(streamer.stream, "live_seen_at", 0)
        self._apply_stream_update(streamer, fetched)
        claim_transition = getattr(streamer.stream, "claim_broadcast_transition", None)
        if (
            previous_broadcast_id not in (None, "")
            and streamer.stream.broadcast_id not in (None, "", previous_broadcast_id)
            and (
                not callable(claim_transition)
                or claim_transition(previous_broadcast_id, streamer.stream.broadcast_id)
            )
        ):
            # A new broadcast without the offline in between (a missed
            # stream-down while the machine slept or the network was out).
            # Run the transition the miner missed, so the new broadcast gets
            # its own watch-streak state instead of inheriting the previous
            # one's watched minutes and claim.
            logger.info(
                f"{streamer.username} started a new broadcast while the miner "
                "still saw the previous one live",
                extra={"emoji": ":arrows_counterclockwise:"},
            )
            streamer.set_offline(
                broadcast_id=previous_broadcast_id,
                seen_live_at=previous_seen_live_at,
            )
            streamer.set_online(self.__streamer_drops_description(streamer))
            # Queue the new broadcast's milestone check for the minute
            # watcher's budgeted rechecks: after an outage many channels can
            # change broadcast at once, and checking each here would hold up
            # minute-watched events.
            streamer.stream.watch_streak_check_due = True

    def reconcile_watch_streak(self, streamer):
        """Clear a pending streak Twitch already awarded for this broadcast.

        The local cache only knows about streak awards the miner observed, so a
        streak granted before the miner connected (or before the first visit to
        a channel) still looks pending. The milestone's achievement timestamp
        identifies that case without waiting another five minutes.
        """
        settings = getattr(streamer, "settings", None)
        stream = getattr(streamer, "stream", None)
        if (
            getattr(settings, "watch_streak", False) is not True
            or getattr(stream, "watch_streak_missing", False) is not True
            or getattr(streamer, "channel_id", None) in (None, "")
            or getattr(stream, "broadcast_id", None) in (None, "")
        ):
            return False

        stream.watch_streak_checked_at = time.time()
        stream.watch_streak_check_due = False
        snapshot = getattr(stream, "watch_streak_check_snapshot", None)
        if callable(snapshot):
            state_broadcast_id, checked_minutes = snapshot()
        else:
            state_broadcast_id = stream.broadcast_id
            checked_minutes = getattr(stream, "minute_watched", 0) or 0
        # A check after a streak_only window closed counts as one of its final
        # checks only once Twitch has answered, so a failed one is retried.
        final_check = self._is_streak_only(streamer) is True and (
            checked_minutes or 0
        ) >= self._streak_only_watch_window(streamer)
        # Other threads refresh the stream while the lookups run; everything
        # below is about this broadcast, so never read the live attribute.
        broadcast_id = state_broadcast_id
        logger.debug(
            "[watch-streak] checking Twitch milestone for "
            f"streamer={streamer.username}; broadcast={broadcast_id}"
        )
        try:
            live_status = self.gql.get_stream_live_status(streamer.channel_id)
            live_stream = live_status.stream
            if (
                live_stream is None
                or live_stream.id != broadcast_id
                or live_stream.created_at is None
            ):
                logger.debug(
                    "[watch-streak] broadcast changed while checking "
                    f"streamer={streamer.username}; local={broadcast_id}, "
                    f"twitch={getattr(live_stream, 'id', None)}"
                )
                return False
            if self._watch_streak_continues_claimed_stream(
                streamer, broadcast_id, live_stream.created_at
            ):
                if final_check:
                    self._record_final_watch_streak_check(stream, state_broadcast_id)
                return True
            milestone = self.gql.get_reward_list(
                streamer.channel_id
            ).watch_streak_milestone
            if final_check:
                self._record_final_watch_streak_check(stream, state_broadcast_id)
        except GQLError as error:
            logger.warning(
                "[watch-streak] unable to check Twitch milestone for "
                f"streamer={streamer.username}: {error}"
            )
            return False

        if milestone is None:
            logger.info(
                "[watch-streak] no Twitch milestone for "
                f"streamer={streamer.username}; broadcast={broadcast_id} "
                "still pending"
            )
            return False

        if milestone.achievement_timestamp < live_stream.created_at:
            logger.info(
                "[watch-streak] last milestone for "
                f"streamer={streamer.username} "
                f"({milestone.achievement_timestamp.isoformat()}Z) predates "
                f"broadcast={broadcast_id} "
                f"({live_stream.created_at.isoformat()}Z); still pending"
            )
            return False

        now = datetime.now(timezone.utc).replace(tzinfo=None)
        if milestone.expires_at is not None and milestone.expires_at <= now:
            logger.info(
                "[watch-streak] milestone for "
                f"streamer={streamer.username} expired at "
                f"{milestone.expires_at.isoformat()}Z; still pending"
            )
            return False

        cache = getattr(streamer, "watch_streak_cache", None)
        if self._clear_pending_watch_streak(stream, broadcast_id) is not True:
            # The milestone still confirms the checked broadcast, and a short
            # continuation inherits its claim. Only for a session the cache
            # already tracks: creating one now would close the new
            # broadcast's session.
            if cache is not None and cache.get(streamer.username, broadcast_id):
                cache.mark_claimed(streamer.username, broadcast_id)
            logger.debug(
                "[watch-streak] broadcast changed while checking "
                f"streamer={streamer.username}; checked={broadcast_id}, "
                f"now={stream.broadcast_id}"
            )
            return False
        if cache is not None:
            cache.mark_claimed(streamer.username, broadcast_id)
        achieved_at = None
        achievement = getattr(milestone, "achievement_timestamp", None)
        if achievement is not None:
            if achievement.tzinfo is None:
                achievement = achievement.replace(tzinfo=timezone.utc)
            try:
                achieved_at = achievement.timestamp()
            except (OverflowError, OSError, ValueError):
                achieved_at = None
        # The points message may have been credited to an earlier broadcast
        # (or never sent at all): tell History that this broadcast's streak is
        # claimed, so its live streamer badge reflects Twitch's milestone.
        history_journal.JOURNAL.record_watch_streak_confirmed(
            streamer, broadcast_id, achieved_at=achieved_at
        )
        logger.info(
            "[watch-streak] Twitch already confirmed streak for "
            f"streamer={streamer.username}; broadcast={broadcast_id}"
        )
        return True

    @staticmethod
    def _record_final_watch_streak_check(stream, broadcast_id):
        record = getattr(stream, "record_final_watch_streak_check", None)
        if callable(record):
            return record(broadcast_id)
        if getattr(stream, "broadcast_id", None) != broadcast_id:
            return False
        stream.watch_streak_final_checks = (
            getattr(stream, "watch_streak_final_checks", 0) or 0
        ) + 1
        return True

    def _watch_streak_continues_claimed_stream(
        self, streamer, broadcast_id, created_at
    ):
        """Clear a pending streak whose broadcast continues a claimed stream.

        set_online() measures the gap to the previous broadcast from the moment
        the miner noticed this one, which can be long after it started (a
        missed stream-up, or a miner restarted mid-stream). Twitch's own start
        time gives the real gap, so a continuation of an already-claimed stream
        is not farmed again. The previous broadcast's milestone predates this
        broadcast's start, so the milestone check alone cannot tell.
        """
        cache = getattr(streamer, "watch_streak_cache", None)
        if cache is None or created_at is None:
            return False
        started_at = created_at.replace(tzinfo=timezone.utc).timestamp()
        cache.record_started_at(streamer.username, broadcast_id, started_at)
        claimed_at = cache.claimed_at_for_logical_stream(
            streamer.username, broadcast_id, started_at=started_at
        )
        if (
            claimed_at is None
            or self._clear_pending_watch_streak(streamer.stream, broadcast_id)
            is not True
        ):
            return False
        # Twitch counts this broadcast as part of the claimed stream, even
        # when the award was credited to an earlier one: show the badge here.
        history_journal.JOURNAL.record_watch_streak_confirmed(
            streamer, broadcast_id, achieved_at=claimed_at
        )
        logger.info(
            "[watch-streak] broadcast continues an already-claimed stream for "
            f"streamer={streamer.username}; broadcast={broadcast_id}"
        )
        return True

    @staticmethod
    def _clear_pending_watch_streak(stream, broadcast_id):
        confirm = getattr(stream, "confirm_watch_streak_for", None)
        if callable(confirm):
            return confirm(broadcast_id)
        if getattr(stream, "broadcast_id", None) != broadcast_id:
            return False
        stream.watch_streak_missing = False
        return True

    def _reconcile_due_watch_streaks(
        self,
        streamers,
        now=None,
        max_minutes=WATCH_STREAK_MAX_MINUTES_DEFAULT,
    ):
        """Recheck pending streaks that have had time to advance mid-broadcast.

        The first broadcast of a streak moves Twitch's milestone forward
        without paying a WATCH_STREAK bonus, so no points event clears the
        pending flag. Waiting for that event would keep the channel prioritized
        for the whole stream. Once enough time has been watched, poll Twitch's
        milestone on a cooldown until the streak is confirmed or the broadcast
        ends.

        A streak Twitch never confirms (a channel without channel points, or
        watch time that is not credited) stops counting as pending after
        ``max_minutes`` watched minutes, so it cannot hold a slot and bypass
        points_limit for the whole broadcast.
        """
        current = time.time() if now is None else now
        # At most one milestone lookup per watch cycle: each is a GQL round
        # trip on the minute watcher, and a slow Twitch must not hold up
        # minute-watched events for every other channel. The lookup goes to
        # the due channel that waited longest (queued checks first), so a
        # channel late in the list is not starved by earlier ones whose
        # cooldowns keep expiring.
        due = []
        for streamer in streamers:
            if getattr(self, "running", True) is not True:
                return
            if getattr(streamer, "is_online", False) is not True:
                continue
            if self._has_pending_watch_streak(streamer) is not True:
                continue
            stream = getattr(streamer, "stream", None)
            minutes = getattr(stream, "minute_watched", 0) or 0
            # The cap also counts slot time whose minute-watched posts failed,
            # so a channel Twitch isn't crediting can't keep its slot.
            cap_minutes = getattr(stream, "watch_streak_minutes", None)
            cap_minutes = cap_minutes() if callable(cap_minutes) else minutes
            if cap_minutes >= max_minutes:
                stop_waiting = getattr(stream, "stop_waiting_for_watch_streak", None)
                if callable(stop_waiting):
                    if stop_waiting(max_minutes) is not True:
                        # A new broadcast reset the state meanwhile.
                        continue
                else:
                    stream.watch_streak_missing = False
                logger.info(
                    "[watch-streak] Twitch has not confirmed the streak for "
                    f"streamer={streamer.username} after {cap_minutes:.0f} "
                    "minutes in a watch slot "
                    f"(watch_streak_max_minutes={max_minutes:g}); "
                    "no longer prioritizing it for this broadcast"
                )
                continue
            check_due = getattr(stream, "watch_streak_check_due", False) is True
            final_check = False
            if self._is_streak_only(streamer) is True:
                window = self._streak_only_watch_window(streamer)
                if minutes >= window:
                    # Past its window a streak-only channel is no longer
                    # watched, so its milestone can't advance any more. A few
                    # last checks cover the window's final minutes; after
                    # that only a late WATCH_STREAK event clears it.
                    final_checks = getattr(stream, "watch_streak_final_checks", 0) or 0
                    if final_checks >= WATCH_STREAK_FINAL_CHECKS:
                        continue
                    final_check = True
            if (
                not check_due
                and not final_check
                and minutes < WATCH_STREAK_RECONCILE_AFTER_MINUTES
            ):
                continue
            checked_at = getattr(stream, "watch_streak_checked_at", 0) or 0
            if (
                not check_due
                and checked_at
                and current - checked_at < WATCH_STREAK_RECONCILE_INTERVAL_SECONDS
            ):
                continue
            due.append((not check_due, checked_at, len(due), streamer))
        if not due or getattr(self, "gql", None) is None:
            return
        if getattr(self, "running", True) is not True:
            return
        self.reconcile_watch_streak(min(due)[-1])

    def __streamer_drops_description(self, streamer):
        if not is_drop_discovered(streamer):
            return None

        game_name = streamer.stream.game_name()
        if not game_name:
            return None

        game_slug = self.__slugify(game_name)
        selected_eligibility = self.category_campaign_eligibility.get(
            (game_slug, streamer.username)
        )
        if selected_eligibility is not None:
            eligible_campaigns, total_campaigns = selected_eligibility
            if total_campaigns > 1:
                return (
                    f"{game_name} drops "
                    f"({eligible_campaigns} of {total_campaigns} campaigns)"
                )
            if total_campaigns == 0:
                # The live per-channel check already confirmed this channel
                # advertises no campaign for this game. Don't fall through to
                # the unscoped fallback/global catalogs below, which can match
                # an unrelated open campaign elsewhere on Twitch and print a
                # misleading "is Online for <game> drops" for a game the user
                # never configured and that this channel isn't eligible for.
                return None

        # Combines the external gist catalog with Twitch's own authoritative
        # campaign data. The gist side omits every campaign Twitch reported,
        # so the two lists do not double-count, and Twitch's may include
        # unrestricted campaigns too. Catalog records whose channels are
        # unknown are left out, as category discovery leaves them out
        # (Twitch's own campaigns are stored with a known or open scope).
        candidate_scopes = []
        for campaign in [
            *self.twitchdrops_app_campaigns.get(game_slug, []),
            *self.__without_quests_named_closed(
                getattr(self, "active_drop_campaigns", {}).get(game_slug, [])
            ),
        ]:
            scope, channel_logins = campaign_channel_scope(campaign)
            if scope is not CampaignChannelScope.UNKNOWN:
                candidate_scopes.append((scope, channel_logins))
        if len(candidate_scopes) > 1:
            eligible_campaigns = sum(
                1
                for scope, channel_logins in candidate_scopes
                if scope is CampaignChannelScope.OPEN
                or streamer.username in channel_logins
            )
            return (
                f"{game_name} drops "
                f"({eligible_campaigns} of {len(candidate_scopes)} campaigns)"
            )
        if len(candidate_scopes) == 1:
            scope, channel_logins = candidate_scopes[0]
            if (
                scope is CampaignChannelScope.RESTRICTED
                and streamer.username not in channel_logins
            ):
                return None
            return f"{game_name} drops"

        game_campaigns = [
            campaign
            for campaign in self.discovered_open_drop_campaigns or []
            if not self.__is_known_reward_campaign(campaign)
            and self.__slugify(
                (campaign.get("game") or {}).get("displayName")
                or (campaign.get("game") or {}).get("name")
                or ""
            )
            == game_slug
        ]
        if not game_campaigns:
            return None
        if len(game_campaigns) == 1:
            return f"{game_name} drops"

        eligible_campaign_ids = {
            str(campaign_id) for campaign_id in streamer.stream.campaigns_ids
        }
        eligible_campaigns = sum(
            1
            for campaign in game_campaigns
            if str(campaign.get("id")) in eligible_campaign_ids
        )
        return (
            f"{game_name} drops "
            f"({eligible_campaigns} of {len(game_campaigns)} campaigns)"
        )

    def get_channel_id(self, streamer_username):
        response = self.gql.get_id_from_login(streamer_username)
        if response.id == "":
            raise StreamerDoesNotExistException
        return response.id

    def get_followers(
        self,
        limit: int = 100,
        order: FollowersOrder = FollowersOrder.ASC,
        none_on_error: bool = False,
    ):
        """The logins of the channels the user follows.

        A failed request is logged and returns [] (startup then loads no
        followed channel), or None with `none_on_error`, so a caller can tell
        it from an empty follow list.
        """
        try:
            return [login.lower() for login in self.gql.channel_follows(limit, order)]
        except RetryError as error:
            logger.error(
                f"Error getting followed channels. Limit: {limit}, order: {order}: {error}"
            )
            return None if none_on_error else []

    def __normalize_category(self, category: str) -> str:
        if category is None:
            return ""

        category = category.strip()
        if category.startswith("http://") or category.startswith("https://"):
            parsed_url = urlparse(category)
            parts = [part for part in parsed_url.path.split("/") if part]
            if "category" in parts:
                index = parts.index("category")
                if index + 1 < len(parts):
                    return parts[index + 1].strip().lower()
            is_twitchdrops_app = parsed_url.netloc.lower().endswith("twitchdrops.app")
            if is_twitchdrops_app and "game" in parts:
                index = parts.index("game")
                if index + 1 < len(parts):
                    return parts[index + 1].strip().lower()
        return category.lower().strip()

    def __split_category_streamer_selector(self, category_spec: str):
        if category_spec is None:
            return "", None

        raw_value = str(category_spec).strip()
        if raw_value == "":
            return "", None

        if raw_value.startswith("http://") or raw_value.startswith("https://"):
            return raw_value, None

        category_name = raw_value
        streamer_name = None

        if "|" in raw_value:
            category_name, streamer_name = raw_value.rsplit("|", 1)

        category_name = category_name.strip().lstrip("[").rstrip("]")

        if streamer_name is not None:
            streamer_name = (
                streamer_name.strip().lstrip("[").rstrip("]").strip().lstrip("@")
            )
            streamer_name = streamer_name.lower() if streamer_name else None

        return category_name, streamer_name

    def __has_incomplete_drop_in_campaign(self, campaign_dict: dict) -> bool:
        for drop_dict in campaign_dict.get("timeBasedDrops", []) or []:
            drop_self = drop_dict.get("self")
            if not isinstance(drop_self, dict):
                continue

            try:
                drop = Drop(drop_dict)
                drop.update(drop_self)
            except (KeyError, TypeError, ValueError):
                continue

            if drop.has_preconditions_met is False:
                continue

            if (
                drop.is_claimed is False
                and drop.current_minutes_watched < drop.minutes_required
            ):
                if getattr(drop, "end_at", None) is None or utc_now() <= drop.end_at:
                    return True

        return False

    def __active_drop_category_slugs_from_inventory(self, inventory: dict) -> set:
        active_slugs = set()
        for campaign in inventory.get("dropCampaignsInProgress", []) or []:
            if not isinstance(campaign, dict):
                continue

            game = campaign.get("game") or {}
            game_name = (game.get("displayName") or game.get("name") or "").strip()
            if game_name == "":
                continue

            if self.__has_incomplete_drop_in_campaign(campaign) is True:
                active_slugs.add(self.__slugify(game_name))

        return active_slugs

    def __completed_drop_ids_from_inventory(self, inventory: dict) -> set:
        completed_ids = set()

        for campaign in inventory.get("dropCampaignsInProgress", []) or []:
            if not isinstance(campaign, dict):
                continue
            for drop in campaign.get("timeBasedDrops", []) or []:
                if not isinstance(drop, dict):
                    continue
                drop_self = drop.get("self") or {}
                if drop_self.get("isClaimed") is True and drop.get("id"):
                    completed_ids.add(str(drop["id"]))

        # Claims Twitch accepted and drops a previous session's report showed
        # captured count too: the inventory may never confirm them (for
        # example, when the game account is not linked, or once Twitch has
        # dropped the finished campaign from its in-progress list). So do
        # drops a channel's progress listing reports finished: the inventory
        # may never list their campaign at all.
        return (
            completed_ids
            | set(getattr(self, "accepted_drop_ids", None) or ())
            | set(getattr(self, "restored_finished_drop_ids", None) or ())
            | set(self.__reward_group_finished_ids())
        )

    def __completed_campaign_ids_from_inventory(self, inventory: dict) -> set:
        completed_ids = set()

        for completed_record in inventory.get("completedRewardCampaigns", []) or []:
            if not isinstance(completed_record, dict):
                continue
            _, campaign_id = self.__completed_record_campaign(completed_record)
            # Twitch reports a reward campaign as completed once any of its
            # groups is. One that watching earns is judged by its own drops.
            if campaign_id is not None and str(campaign_id) not in (
                getattr(self, "watch_reward_campaigns", None) or {}
            ):
                completed_ids.add(campaign_id)

        # Twitch can briefly leave a completed campaign in the in-progress
        # collection before moving it to completedRewardCampaigns. All Drops
        # being explicitly claimed is also authoritative completion evidence,
        # as is every drop having already accrued its required watch time:
        # claiming is an inventory call that does not need more watching, so a
        # fully captured but not-yet-claimed campaign must not stay watchable.
        for campaign in inventory.get("dropCampaignsInProgress", []) or []:
            if not isinstance(campaign, dict):
                continue
            campaign_id = campaign.get("id")
            drops = campaign.get("timeBasedDrops", []) or []
            if campaign_id in [None, ""] or not drops:
                continue
            if all(
                isinstance(drop, dict)
                and isinstance(drop.get("self"), dict)
                and self.__inventory_drop_is_done(drop)
                for drop in drops
            ):
                completed_ids.add(str(campaign_id))

        return completed_ids

    def __reopened_campaign_ids_from_inventory(self, inventory: dict) -> set:
        # A campaign Twitch lists in progress with an unfinished drop has gained
        # work since it was marked completed, for example a new drop added to a
        # finished campaign. Completion that Twitch reports itself stays final.
        completed_ids = self.__completed_campaign_ids_from_inventory(inventory)
        reopened_ids = set()
        for campaign in inventory.get("dropCampaignsInProgress", []) or []:
            if not isinstance(campaign, dict):
                continue
            campaign_id = campaign.get("id")
            if campaign_id in [None, ""]:
                continue
            campaign_id = str(campaign_id)
            if campaign_id in completed_ids:
                continue
            for drop in campaign.get("timeBasedDrops", []) or []:
                if (
                    isinstance(drop, dict)
                    and isinstance(drop.get("self"), dict)
                    and not self.__inventory_drop_is_done(drop)
                ):
                    reopened_ids.add(campaign_id)
                    break
        return reopened_ids

    def __completed_drop_campaigns_lock(self):
        # Defensive getattr: some tests construct Twitch via __new__ and skip
        # __init__ (mirroring __claim_lock).
        lock = getattr(self, "completed_drop_campaigns_lock", None)
        if lock is None:
            lock = Lock()
            self.completed_drop_campaigns_lock = lock
        return lock

    def __inventory_completions_lock(self):
        # Held while one inventory read updates both the completed campaign
        # IDs and the badge signatures, so another read cannot interleave and
        # restore a signature this one forgot. Same defensive getattr as above.
        lock = getattr(self, "inventory_completions_lock", None)
        if lock is None:
            lock = Lock()
            self.inventory_completions_lock = lock
        return lock

    def __merge_completed_drop_campaigns(self, inventory: dict) -> set:
        completed_ids = self.__completed_campaign_ids_from_inventory(inventory)
        # Reopening relies on completedRewardCampaigns to tell a finished
        # campaign from one with new work, so only a read that loaded it can
        # reopen anything.
        reopened_ids = (
            self.__reopened_campaign_ids_from_inventory(inventory)
            if self.drops_inventory_completions_loaded(inventory)
            else set()
        )
        # Replace the set instead of changing it in place, so a reader that
        # already holds the old set (the category discovery thread) never sees
        # it change size mid-iteration.
        with self.__completed_drop_campaigns_lock():
            previous_ids = set(self.completed_drop_campaigns)
            reopened_previously_completed = previous_ids & reopened_ids
            self.completed_drop_campaigns = (
                previous_ids - reopened_ids
            ) | completed_ids
            # The inventory now backs these completions, so a later listing
            # must not take them back (see __remember_claimed_listed_campaigns).
            claims = getattr(self, "listing_campaign_claims", None) or {}
            backed = {
                campaign_id: (record[0], record[1], False, record[3])
                for campaign_id, record in claims.items()
                if record[2] and campaign_id in completed_ids
            }
            if backed:
                self.listing_campaign_claims = {**claims, **backed}
        if reopened_ids:
            self.__forget_completed_badge_signatures(
                reopened_ids,
                {
                    signature
                    for campaign in inventory.get("dropCampaignsInProgress", []) or []
                    if isinstance(campaign, dict)
                    and str(campaign.get("id")) in reopened_ids
                    and (signature := self.__campaign_full_signature(campaign))
                },
            )
        if reopened_previously_completed:
            self.__log_drop_check(
                "Campaigns reopened after completion, mining them again: "
                + ", ".join(sorted(reopened_previously_completed)),
                logging.DEBUG,
            )
        return completed_ids

    def __remember_claimed_listed_campaigns(self, campaigns, requested=None) -> None:
        """Count a campaign as completed once a channel's progress listing
        reports every one of its reward groups claimed (CAMPAIGN_CLAIMED_KEY).
        Twitch takes a finished campaign out of the inventory, so the
        inventory never says so, and a category verdict made before any
        listing arrived would otherwise keep the channel in the Drops slot
        until the next category refresh. The flag is read from the listing's
        raw reward groups, not from timeBasedDrops: those leave out the track,
        repeatable and other groups the miner does not model, which may still
        be unfinished. A group that is only claimable (waiting for a game
        account link) does not count: that state can lapse.

        A later listing of the same campaign that is no longer all claimed
        (Twitch added a drop to it) takes the completion back, but only one
        a listing added: the inventory's own completions are left to the
        inventory. The newest listing of a campaign decides (`requested`, the
        order its request was sent in; None for now), as in
        __remember_finished_reward_groups: requests to several channels
        finish out of order. listing_campaign_claims keeps, per listed
        campaign, (request order, claimed, added by a listing, end time or
        None). A listing of a campaign that ended more than the prune grace
        ago (__reward_group_prune_grace_seconds) is not recorded, and once
        this listing is applied, so a newer end time counts, the record of
        such a campaign is dropped, as __prune_ended_reward_groups does for
        drops: nothing watches it any more. A completion the record's listing
        owned goes with it, so an extension of the campaign starts clean and
        no stale completion outlives the record that could take it back.
        Nothing should depend on it, since an ended campaign has no
        watchable drops. A cached positive category verdict can still admit
        an ended campaign while category refreshes keep failing, as it does
        without listings. listing_claims_pruned_order keeps the newest request
        order among pruned records, so a listing in flight across a prune
        cannot complete a campaign over the verdict its record held."""
        listed = {}
        for campaign in campaigns or []:
            if not isinstance(campaign, dict) or not campaign.get("id"):
                continue
            listed[str(campaign["id"])] = (
                campaign.get(CAMPAIGN_CLAIMED_KEY) is True,
                self.__parse_twitch_datetime(campaign.get("endAt")),
            )
        if not listed:
            return
        if requested is None:
            requested = (time.time(), next(_WATCH_REWARD_REQUEST_ORDER))
        order = requested[1]
        now = utc_now()
        grace = timedelta(seconds=self.__reward_group_prune_grace_seconds())

        def ended(ends_at):
            return ends_at is not None and now > ends_at + grace

        with self.__completed_drop_campaigns_lock():
            claims = dict(getattr(self, "listing_campaign_claims", None) or {})
            pruned_order = getattr(self, "listing_claims_pruned_order", None) or 0
            previous_ids = set(getattr(self, "completed_drop_campaigns", None) or ())
            completed_ids = set(previous_ids)
            for campaign_id, (claimed, ends_at) in listed.items():
                if ended(ends_at):
                    continue
                previous = claims.get(campaign_id)
                # An unfinished listing is recorded too, even for a campaign
                # no listing has completed: an older all-claimed listing that
                # lands after it must not complete the campaign.
                # The request counter, not the clock (see
                # __remember_finished_reward_groups).
                if previous is not None and previous[0] > order:
                    continue
                # A pruned record took its request order with it. A listing
                # sent no later than the newest pruned record may be one that
                # was in flight across the prune, older than the verdict the
                # record held, so it is not recorded. The next listing is.
                if previous is None and order <= pruned_order:
                    continue
                if claimed:
                    # A listing owns the completion when it is the one that
                    # puts the id in the set, whatever an earlier record says:
                    # an inventory reopen may have taken the id out since.
                    # Otherwise it keeps what an earlier claimed listing owned.
                    added = campaign_id not in completed_ids or (
                        previous is not None and previous[1] and previous[2]
                    )
                    claims[campaign_id] = (order, True, added, ends_at)
                    completed_ids.add(campaign_id)
                else:
                    if previous is not None and previous[1] and previous[2]:
                        completed_ids.discard(campaign_id)
                    claims[campaign_id] = (order, False, False, ends_at)
            for campaign_id, record in list(claims.items()):
                if ended(record[3]):
                    if record[1] and record[2]:
                        completed_ids.discard(campaign_id)
                    pruned_order = max(pruned_order, record[0])
                    del claims[campaign_id]
            self.listing_campaign_claims = claims
            self.listing_claims_pruned_order = pruned_order
            # Replace the set, as __merge_completed_drop_campaigns does.
            if completed_ids != previous_ids:
                self.completed_drop_campaigns = completed_ids

    def __forget_completed_badge_signatures(self, campaign_ids, signatures=()):
        # The badge and gist matching keeps its own record of completed
        # campaigns; without this, the catalog copy of a reopened campaign
        # would still count as completed. The reopened campaigns' own
        # signatures are forgotten too, for a completion recorded without its
        # campaign ID. A signature another completed campaign still has is kept.
        with _completed_badge_signature_lock(self):
            signatures_by_id = (
                getattr(self, "completed_badge_campaign_signatures_by_id", None) or {}
            )
            forgotten = {
                signatures_by_id.pop(campaign_id)
                for campaign_id in campaign_ids
                if campaign_id in signatures_by_id
            } | set(signatures)
            cached = getattr(self, "completed_badge_campaign_signature_cache", None)
            if forgotten and cached:
                self.completed_badge_campaign_signature_cache = cached - (
                    forgotten - set(signatures_by_id.values())
                )

    @staticmethod
    def __inventory_drop_is_done(drop: dict) -> bool:
        drop_self = drop.get("self")
        if not isinstance(drop_self, dict):
            return False
        if drop_self.get("isClaimed") is True:
            return True
        required_minutes = drop.get("requiredMinutesWatched") or 0
        return (
            required_minutes > 0
            and (drop_self.get("currentMinutesWatched") or 0) >= required_minutes
        )

    def __merge_campaign_inventory_progress(
        self, campaign: dict, inventory_campaign: dict
    ) -> dict:
        """Keep fresh campaign drops with authenticated inventory state and access."""
        if not campaign.get("timeBasedDrops"):
            merged_campaign = copy.deepcopy(inventory_campaign)
            # The fresh record's allow-list still applies when the inventory
            # carries none.
            if not isinstance(merged_campaign.get("allow"), dict) and isinstance(
                campaign.get("allow"), dict
            ):
                merged_campaign["allow"] = copy.deepcopy(campaign["allow"])
            return merged_campaign

        merged_campaign = copy.deepcopy(campaign)
        if isinstance(inventory_campaign.get("allow"), dict):
            merged_campaign["allow"] = copy.deepcopy(inventory_campaign["allow"])
        if not inventory_campaign.get("timeBasedDrops"):
            return merged_campaign

        merged_drops = merged_campaign.get("timeBasedDrops", [])
        merged_drop_ids = {
            str(drop.get("id"))
            for drop in merged_drops
            if isinstance(drop, dict) and drop.get("id") not in [None, ""]
        }
        inventory_drops = {
            str(drop.get("id")): drop
            for drop in inventory_campaign.get("timeBasedDrops", []) or []
            if isinstance(drop, dict) and drop.get("id") not in [None, ""]
        }

        for drop in merged_drops:
            if not isinstance(drop, dict) or drop.get("id") in [None, ""]:
                continue
            inventory_drop = inventory_drops.get(str(drop["id"]))
            if isinstance(inventory_drop, dict) and isinstance(
                inventory_drop.get("self"), dict
            ):
                drop["self"] = inventory_drop["self"]

        for drop_id, drop in inventory_drops.items():
            if drop_id not in merged_drop_ids:
                merged_drops.append(copy.deepcopy(drop))

        return merged_campaign

    def __known_campaign_scope(self, campaign_id, campaign, log=False) -> tuple:
        """campaign_channel_scope of the campaign, remembered by campaign ID.
        A record that does not say who can earn the campaign (its details
        failed to load, say) gets the last known scope instead. The memory
        outlives each sync pass: the configured-category and wildcard passes
        each replace active_drop_campaigns with their own campaigns."""
        campaign_id = str(campaign_id or "")
        scope, channel_logins = campaign_channel_scope(campaign)
        known = getattr(self, "known_campaign_scopes", None)
        if known is None:
            known = self.known_campaign_scopes = {}
        if scope is not CampaignChannelScope.UNKNOWN:
            if campaign_id:
                known[campaign_id] = (scope, tuple(channel_logins))
            return scope, channel_logins
        if campaign_id in known:
            known_scope, known_logins = known[campaign_id]
            if log:
                self.__log_drop_check(
                    f"Using the last known channels of campaign "
                    f"'{campaign.get('name')}': this record does not list them",
                    level=logging.DEBUG,
                )
            return known_scope, list(known_logins)
        return scope, channel_logins

    @staticmethod
    def __campaign_channels_unknown(campaign: dict) -> bool:
        """Whether nothing says who can earn the campaign: a catalog record
        scraped without its channel list, or a Twitch campaign whose details
        failed to load (see campaign_channel_scope). Nobody can be matched
        against it."""
        return campaign_channel_scope(campaign)[0] is CampaignChannelScope.UNKNOWN

    @staticmethod
    def __campaign_logins_by_campaign(campaigns) -> list:
        """One entry per campaign: None when any channel can earn it, else its
        allow-listed logins in allow-list order (the restricted lookup ranks
        ties by first appearance), as campaign_channel_scope classifies it.
        Callers filter out campaigns whose channels are unknown first (see
        __campaign_channels_unknown) so the entries line up with their
        campaigns; any that slip through are skipped rather than read as open
        to everyone."""
        by_campaign = []
        for campaign in campaigns:
            scope, logins = campaign_channel_scope(campaign)
            if scope is CampaignChannelScope.UNKNOWN:
                continue
            by_campaign.append(None if scope is CampaignChannelScope.OPEN else logins)
        return by_campaign

    def __awarded_benefits(self, inventory: dict) -> Tuple[set, set]:
        benefit_ids = set()
        benefit_fingerprints = set()
        awarded_drops = list(self.awarded_game_event_drops.values())

        for awarded_drop in inventory.get("gameEventDrops", []) or []:
            if isinstance(awarded_drop, dict):
                awarded_drops.append(awarded_drop)

        for awarded_drop in awarded_drops:
            benefit_id = awarded_drop.get("id")
            if benefit_id not in [None, ""]:
                benefit_ids.add(str(benefit_id))

            name = str(awarded_drop.get("name") or "").strip().lower()
            image_url = str(awarded_drop.get("imageURL") or "").strip()
            if name:
                benefit_fingerprints.add((name, image_url))
                benefit_fingerprints.add((name, ""))

        return benefit_ids, benefit_fingerprints

    def __drop_benefits_were_awarded(
        self,
        drop: dict,
        benefit_ids: set,
        benefit_fingerprints: set,
    ) -> bool:
        benefits = []
        for edge in drop.get("benefitEdges", []) or []:
            benefit = edge.get("benefit") if isinstance(edge, dict) else None
            if isinstance(benefit, dict):
                benefits.append(benefit)

        if benefits == []:
            return False

        starts_at = self.__parse_twitch_datetime(drop.get("startAt"))
        ends_at = self.__parse_twitch_datetime(drop.get("endAt"))
        if starts_at is None or ends_at is None:
            return False

        for benefit in benefits:
            benefit_id = benefit.get("id")
            name = str(benefit.get("name") or "").strip().lower()
            image_url = str(benefit.get("imageAssetURL") or "").strip()
            inventory_match = (
                benefit_id not in [None, ""] and str(benefit_id) in benefit_ids
            ) or (
                name
                and (
                    (name, image_url) in benefit_fingerprints
                    or (name, "") in benefit_fingerprints
                )
            )
            if inventory_match is False:
                return False

            matching_awards = []
            for awarded_drop in getattr(self, "awarded_game_event_drops", {}).values():
                if not isinstance(awarded_drop, dict):
                    continue
                awarded_id = awarded_drop.get("id")
                awarded_name = str(awarded_drop.get("name") or "").strip().lower()
                awarded_image = str(awarded_drop.get("imageURL") or "").strip()
                if benefit_id not in [None, ""] and str(awarded_id) == str(benefit_id):
                    matching_awards.append(awarded_drop)
                elif (
                    name
                    and awarded_name == name
                    and (
                        not image_url or not awarded_image or awarded_image == image_url
                    )
                ):
                    matching_awards.append(awarded_drop)

            if not any(
                (awarded_at := self.__parse_twitch_datetime(award.get("lastAwardedAt")))
                is not None
                and starts_at <= awarded_at <= ends_at
                for award in matching_awards
            ):
                return False

        return True

    @staticmethod
    def __ambiguous_campaign_benefits(campaigns) -> Tuple[set, set]:
        campaigns_by_benefit_id = {}
        campaigns_by_benefit_name = {}
        for campaign in campaigns:
            if not isinstance(campaign, dict):
                continue
            campaign_id = str(campaign.get("id") or id(campaign))
            for drop in campaign.get("timeBasedDrops", []) or []:
                if not isinstance(drop, dict):
                    continue
                for edge in drop.get("benefitEdges", []) or []:
                    benefit = edge.get("benefit") if isinstance(edge, dict) else None
                    if not isinstance(benefit, dict):
                        continue
                    benefit_id = str(benefit.get("id") or "")
                    benefit_name = str(benefit.get("name") or "").strip().lower()
                    if benefit_id:
                        campaigns_by_benefit_id.setdefault(benefit_id, set()).add(
                            campaign_id
                        )
                    if benefit_name:
                        campaigns_by_benefit_name.setdefault(benefit_name, set()).add(
                            campaign_id
                        )
        return (
            {
                benefit_id
                for benefit_id, campaign_ids in campaigns_by_benefit_id.items()
                if len(campaign_ids) > 1
            },
            {
                benefit_name
                for benefit_name, campaign_ids in campaigns_by_benefit_name.items()
                if len(campaign_ids) > 1
            },
        )

    def __active_incomplete_drop_deadline(
        self,
        campaign: dict,
        completed_drop_ids: set,
        awarded_benefit_ids: set,
        awarded_benefit_fingerprints: set,
        log_status: bool = True,
        ambiguous_benefit_ids: Optional[set] = None,
        ambiguous_benefit_names: Optional[set] = None,
    ) -> Optional[datetime]:
        now = utc_now()
        earliest_deadline = None
        # A quest drop on a lane that isn't the one selected now is nothing
        # to watch for (see RewardCampaign.lane_drop_selected), whenever its
        # record was stored: one read of the lanes for the whole campaign.
        lanes = getattr(self, "reward_track_selections", None)
        lanes = None if lanes is None else lanes.snapshot()
        campaign_game = campaign.get("game") or {}
        if isinstance(campaign_game, dict):
            game_name = (
                campaign_game.get("displayName")
                or campaign_game.get("name")
                or "Unknown Game"
            )
        else:
            game_name = "Unknown Game"
        campaign_benefit_counts = {}
        for campaign_drop in campaign.get("timeBasedDrops", []) or []:
            if not isinstance(campaign_drop, dict):
                continue
            seen_drop_benefits = set()
            for edge in campaign_drop.get("benefitEdges", []) or []:
                benefit = edge.get("benefit") if isinstance(edge, dict) else None
                if not isinstance(benefit, dict):
                    continue
                benefit_key = str(benefit.get("id") or "")
                if benefit_key and benefit_key not in seen_drop_benefits:
                    seen_drop_benefits.add(benefit_key)
                    campaign_benefit_counts[benefit_key] = (
                        campaign_benefit_counts.get(benefit_key, 0) + 1
                    )

        for drop in campaign.get("timeBasedDrops", []) or []:
            if not isinstance(drop, dict):
                continue

            drop_id = drop.get("id")
            if drop_id not in [None, ""] and str(drop_id) in completed_drop_ids:
                continue
            if not lane_drop_selected(drop, lanes):
                continue

            minutes_required = drop.get("requiredMinutesWatched") or 0
            if minutes_required <= 0:
                continue
            # A drop that also needs a subscription the account has not made
            # cannot be finished by watching.
            if drop_sub_requirement_unmet(drop):
                continue

            starts_at = self.__parse_twitch_datetime(drop.get("startAt"))
            ends_at = self.__parse_twitch_datetime(drop.get("endAt"))
            if starts_at is not None and now < starts_at:
                continue
            if ends_at is not None and now > ends_at:
                continue

            minutes_watched = 0
            drop_self = drop.get("self")
            if isinstance(drop_self, dict):
                if drop_self.get("isClaimed") is True:
                    continue
                if drop_self.get("hasPreconditionsMet") is False:
                    continue
                minutes_watched = drop_self.get("currentMinutesWatched") or 0
                if minutes_watched >= minutes_required:
                    continue
            else:
                benefit_ids = {
                    str(benefit.get("id"))
                    for edge in drop.get("benefitEdges", []) or []
                    for benefit in [
                        edge.get("benefit") if isinstance(edge, dict) else None
                    ]
                    if isinstance(benefit, dict) and benefit.get("id") not in [None, ""]
                }
                has_repeated_benefit = any(
                    campaign_benefit_counts.get(benefit_id, 0) > 1
                    for benefit_id in benefit_ids
                )
                benefit_names = {
                    str(benefit.get("name") or "").strip().lower()
                    for edge in drop.get("benefitEdges", []) or []
                    for benefit in [
                        edge.get("benefit") if isinstance(edge, dict) else None
                    ]
                    if isinstance(benefit, dict) and benefit.get("name")
                }
                has_repeated_benefit = has_repeated_benefit or bool(
                    benefit_ids.intersection(ambiguous_benefit_ids or set())
                    or benefit_names.intersection(ambiguous_benefit_names or set())
                )
                if has_repeated_benefit is False and self.__drop_benefits_were_awarded(
                    drop,
                    awarded_benefit_ids,
                    awarded_benefit_fingerprints,
                ):
                    continue

            remaining_minutes = max(minutes_required - minutes_watched, 0)
            time_left_minutes = (
                (ends_at - now).total_seconds() / 60 if ends_at is not None else None
            )
            campaign_name = campaign.get("name") or "Unknown Campaign"
            drop_name = drop.get("name") or "Unknown Drop"

            if time_left_minutes is not None and remaining_minutes > time_left_minutes:
                if log_status:
                    logger.info(
                        f"{Fore.RED}Not enough time for [{game_name}] "
                        f"{campaign_name} - {drop_name}: "
                        f"needs {remaining_minutes:.0f}m, "
                        f"{max(time_left_minutes, 0):.0f}m left{Fore.RESET}",
                        extra={"emoji": ":red_circle:"},
                    )
                continue

            time_left_label = (
                f"{max(time_left_minutes, 0):.0f}m left"
                if time_left_minutes is not None
                else "no known deadline"
            )
            if log_status:
                logger.info(
                    f"{Fore.BLUE}Enough time for [{game_name}] "
                    f"{campaign_name} - {drop_name}: "
                    f"needs {remaining_minutes:.0f}m, {time_left_label}{Fore.RESET}",
                    extra={"emoji": ":large_blue_circle:"},
                )
            deadline = ends_at or datetime.max
            if earliest_deadline is None or deadline < earliest_deadline:
                earliest_deadline = deadline

        return earliest_deadline

    def __quest_participation(self) -> QuestParticipation:
        # Absent in tests that build Twitch with object.__new__.
        participation = getattr(self, "quest_participation", None)
        if participation is None:
            participation = self.quest_participation = QuestParticipation()
        return participation

    def __game_tied_quest(self, campaign_id, record=None) -> bool:
        """Whether a quest is tied to one game (#563). Such a quest counts
        only on the channels whose tray lists it.

        The registry (QuestParticipation) decides: game-tied when it notes
        the quest so (see QuestParticipation.note_game_tied), sitewide when
        the newest listing word says so (see QuestParticipation.sitewide).
        Only when it has no word on the quest does a record's mark (see
        is_game_tied_campaign) say: record's (a record or view of the
        quest), else the stored record's. Every reader that tells the two
        apart asks here, so a record stored without the mark while another
        thread took the word (see __remember_watch_reward_campaign) is
        still treated as the registry says."""
        if campaign_id in [None, ""]:
            return False
        participation = self.__quest_participation()
        if participation.game_tied(campaign_id) is not None:
            return True
        if participation.sitewide(campaign_id):
            return False
        if record is None:
            record = (getattr(self, "watch_reward_campaigns", None) or {}).get(
                str(campaign_id)
            )
        return is_game_tied_campaign(record)

    def __game_tied_campaign(self, campaign) -> bool:
        """Whether a converted campaign (a quest's record or view, or a Drop
        campaign) is a quest tied to one game (#563), as __game_tied_quest
        decides, with the campaign's own mark as the fallback. A Drop
        campaign is never one."""
        if not is_watch_reward_campaign(campaign):
            return False
        return self.__game_tied_quest(campaign.get("id"), campaign)

    def __note_quest_sitewide(self, campaign_id, order=None, ends_at=None):
        """A listing requested as order says the quest, ending at ends_at
        (a Unix time, or None), is sitewide (isSitewide true): unless a
        listing requested after it said
        otherwise, it is no longer game-tied (#563): in the registry (see
        QuestParticipation.note_sitewide), which every reader asks first
        (see __game_tied_quest), and, to keep it tidy, on its stored record
        (see __apply_quest_word)."""
        with _drop_report_order_lock(self), _watch_reward_lock(self):
            if not self.__quest_participation().note_sitewide(
                campaign_id, order, ends_at
            ):
                return
            self.__apply_quest_word(campaign_id)

    def __note_quest_game_tied(self, campaign_id, game, order, ends_at):
        """A listing requested as order says the quest, ending at ends_at
        (a Unix time, or None), is tied to game (isSitewide false; game as a
        category, or {} when not named): unless a listing requested after
        it said otherwise, it is game-tied (#563): in the registry (see
        QuestParticipation.note_game_tied), which every reader asks first
        (see __game_tied_quest), and, to keep it tidy, on its stored record
        (see __apply_quest_word). The other way round from
        __note_quest_sitewide, under the same locks."""
        with _drop_report_order_lock(self), _watch_reward_lock(self):
            self.__quest_participation().note_game_tied(
                campaign_id, game, order, ends_at
            )
            self.__apply_quest_word(campaign_id)

    def __apply_quest_word(self, campaign_id):
        """Give the quest's stored record the registry's current word on it
        (#563): marked game-tied, with the registry's game (a game already
        on the record is kept when the registry names none), when the word
        is that it is tied to a game; unmarked when it is that it is
        sitewide; unchanged when the registry has no word. Only tidiness:
        readers ask the registry first (see __game_tied_quest), and the
        mark says only for a quest the registry has no word on. Called with
        drop_report_order_lock and watch_reward_lock held, by whatever took
        the word. The record's values are replaced, its keys neither added
        nor removed (every stored record has both, see
        __remember_watch_reward_campaign): other threads copy it without a
        lock."""
        stored = self.__watch_reward_campaigns().get(str(campaign_id))
        if not is_watch_reward_campaign(stored):
            return
        participation = self.__quest_participation()
        details = stored["_watch_reward"]
        if participation.sitewide(campaign_id):
            if is_game_tied_campaign(stored):
                details["game_tied"] = False
                details["game"] = None
            return
        game = participation.game_tied(campaign_id)
        if game is None:
            return
        game = game or details.get("game") or None
        if not is_game_tied_campaign(stored) or details.get("game") != game:
            details["game_tied"] = True
            details["game"] = game

    def __directory_tray_candidates(self, game) -> Optional[list]:
        """Every channel of a game's Drops-enabled directory that loaded, in
        its order, as [(channel ID, login)]; None when it did not load. game
        is a category ({"id", "displayName", "name"}). The whole list is the
        game's live channels as far as is known; only its first
        QUEST_TRAY_DIRECTORY_CANDIDATES are new channels to try (see
        __game_tied_tray_candidates)."""
        name = game.get("displayName") or game.get("name") or ""
        if not name or game.get("id") in [None, ""]:
            return None
        channels: list = []
        try:
            self.__get_drops_enabled_directory(
                self.__slugify(name), game_id=game["id"], channels=channels
            )
        except CategoryLookupFailedException:
            return None
        return channels

    def __game_tied_tray_candidates(
        self, quest, budget, after_order=None
    ) -> Tuple[Optional[list], bool]:
        """The channels whose tray to read for a game-tied quest (#563), in
        the order to try them, and whether its game's Drops-enabled
        directory failed to load: ([(channel ID, login)], failed), or
        (None, failed) when a tray read within
        QUEST_TRAY_LISTED_FRESH_SECONDS lists it already on a channel live
        in the game (see __live_listing), so that no read is needed. A
        fresh listing whose channel has gone offline since doesn't: the
        search goes on past it.

        The channels known to list it come first, whether or not the game's
        directory as loaded names them (it can be a partial sample), then
        the directory's first QUEST_TRAY_DIRECTORY_CANDIDATES channels. The
        directory is loaded once per budget (a TrayReadBudget, one per
        evaluation).

        after_order, the request order of a lane read due for the quest (see
        __lane_read_order), makes only a listing requested after it hold the
        quest's progress: one from before the lane was picked holds the
        groups of the lane selected then, so its channel is read again."""
        participation = self.__quest_participation()
        campaign_id = str(quest.get("id") or "")
        if not campaign_id:
            return None, False
        game = self.__quest_game(quest)
        game_id = str(game.get("id") or "")
        if game_id not in budget.directories:
            budget.directories[game_id] = self.__directory_tray_candidates(game)
            participation.note_logins(budget.directories[game_id])
        listing = participation.listing_channels(campaign_id, after_order)
        directory = budget.directories[game_id]
        # A fresh listing ends the search only while its channel is live in
        # the game, as this evaluation's directory says (see __live_listing):
        # one that went offline since leaves the quest with no channel to
        # watch, even while it still holds the Drops slot the minute watcher
        # gave it before.
        if self.__live_listing(listing, directory):
            return None, False
        ordered = {}
        # Every channel known to list it, whether or not the directory as
        # loaded names it: the loader returns what it got of an incomplete,
        # capped or interrupted listing, so a channel it left out may well
        # be live. Its tray says whether it still takes part; watching it
        # still needs it live in the game (the online and Drops checks).
        for channel_id, login in [
            (channel_id, login) for channel_id, login, _ in listing
        ] + list(directory or [])[:QUEST_TRAY_DIRECTORY_CANDIDATES]:
            ordered.setdefault(str(channel_id), login)
        return list(ordered.items()), directory is None

    def __quest_game(self, quest) -> dict:
        """A game-tied quest's game (#563) as a category: the registry's
        (see __game_tied_quest), else its record's mark or the listing's
        game; {} when none names one."""
        game = self.__quest_participation().game_tied(quest.get("id"))
        details = quest.get("_watch_reward") or {}
        return game or details.get("game") or quest.get("game") or {}

    def __live_listing(self, listing, directory, fresh_only=True) -> bool:
        """Whether a channel taking part in a game-tied quest (#563) is live
        in its game in this evaluation. listing is what the trays said
        ([(channel ID, login, fresh)], see
        QuestParticipation.listing_channels); directory is the game's
        Drops-enabled directory as this evaluation loaded it ([(channel ID,
        login)]), or None when it failed to load.

        A channel takes part when its tray listed the quest under its login
        freshly, or, without fresh_only, last while it is the channel
        watched for Drops (the keep rule of __quest_participant_logins, see
        __watched_for_drops). It is live when the directory has it: holding
        the Drops slot is no proof, as the slot is what the minute watcher
        gave out at its last cycle, and the channel may have gone offline
        since. With no directory to tell (it failed to load), a channel
        taking part is taken at its word, as before the directory was read.
        A listing taken without the channel's login (a progress read of a
        directory page without it) names no one to allow."""
        directory_ids = (
            None
            if directory is None
            else {str(channel_id) for channel_id, _ in directory}
        )
        for channel_id, login, fresh in listing:
            if not login:
                continue
            if not fresh and (fresh_only or not self.__watched_for_drops(login)):
                continue
            if directory_ids is None or str(channel_id) in directory_ids:
                return True
        return False

    def __read_quest_tray(self, channel_id, login, campaign_ids) -> bool:
        """Read one channel's tray for the game-tied quests campaign_ids
        (see __get_campaigns_from_channel_id, which records what it says),
        log what it said of each, and return whether it answered. A read
        that raises is a failed read: it is logged and records nothing more,
        so the evaluation's other reads, and the quests already read, still
        go ahead."""
        label = login or channel_id
        try:
            _, _, answered = self.__get_campaigns_from_channel_id(
                channel_id, login=login, fallback=False
            )
        except Exception as error:
            # Only the error's type: a request error's text can hold its URL.
            logger.warning(
                f"Reading the Drops tray of '{label}' for game-tied quests "
                f"failed ({type(error).__name__}); nothing recorded",
                extra={"emoji": ":warning:"},
            )
            return False
        if not answered:
            self.__log_drop_check(
                f"game-tied quest search: the tray of '{label}' did not "
                "answer; nothing recorded",
                level=logging.DEBUG,
            )
            return False
        participation = self.__quest_participation()
        for campaign_id in campaign_ids:
            state = participation.state(channel_id, campaign_id)
            self.__log_drop_check(
                f"game-tied quest search: the tray of '{label}' "
                + ("lists" if state == TRAY_LISTED else "does not list")
                + f" quest {campaign_id}",
                level=logging.DEBUG,
            )
        return True

    def __find_game_tied_quest_channels(self, quests, budget=None) -> dict:
        """The channels taking part in each game-tied quest (#563), after
        reading the trays due for quests (see __read_game_tied_trays; budget
        a TrayReadBudget, a new one when None): see
        __game_tied_quest_logins."""
        self.__read_game_tied_trays(
            {}, quests, TrayReadBudget() if budget is None else budget
        )
        return self.__game_tied_quest_logins(quests)

    def __read_game_tied_trays(self, progress, quests, budget, outcomes=None) -> dict:
        """Read the trays one evaluation has due for the game-tied quests
        (#563), at most the reads left in budget (its TrayReadBudget):
        those of progress, {quest ID: (record, lane read or None)} for the
        quests whose progress read is due (see
        __refresh_watch_reward_progress), and those of quests, the records
        (or category views) of the quests to find channels taking part for.
        A quest in both is one quest.

        Every quest's candidates (see __game_tied_tray_candidates; none
        while a tray read within QUEST_TRAY_LISTED_FRESH_SECONDS lists it on
        a channel live in the game)
        are collected first and planned together, once, round-robin (see
        QuestParticipation.plan_reads), and only then read: no quest can use
        up the reads the others are due, and the quest the round starts
        with moves on from one plan to the next. Each read is a channel
        listing, which records what the tray said; a failed one, or one
        that raises (see __read_quest_tray), records nothing, and the reads
        after it are still made. A read is skipped once every quest it was
        planned for has what it was read for: its record stored anew, or a
        fresh listing naming the login of a channel live in the game (see
        __live_listing).

        Returns {quest ID: outcome} for the quests of progress, for
        __finish_game_tied_progress: "fresh" when a fresh listing holds its
        progress (nothing read, nor tried), "starved" when other quests had
        the reads (not tried either), else (trays read for it, whether a
        read for it failed: its game's Drops-enabled directory, or a tray
        read made for it; its refresh_attempted_at before this attempt), an
        attempt. A quest is stamped as tried (refresh_attempted_at, and its
        lane read's progress part) as it is: right after planning when its
        directory failed or no read was planned for it, else as the first
        read planned for it is made, or skipped because another read
        answered it. A quest of quests only (no progress read due) is left
        out while its stored record is backing off (see
        __tray_read_backing_off), and is stamped as tried when its game's
        directory fails to load or a tray read made for it fails, so a
        failed read waits out the same backoff whichever read it was. Given
        outcomes (a dict), each quest's outcome is put there as soon as it
        is known, so the caller keeps those of the quests already tried
        when an error that is not an Exception stops the reads."""
        participation = self.__quest_participation()
        records = {
            str(campaign_id): record for campaign_id, (record, _) in progress.items()
        }
        lane_reads = {
            str(campaign_id): lane_read
            for campaign_id, (_, lane_read) in progress.items()
        }
        # The quests whose progress must be read after a lane was picked:
        # a fresh listing from before the pick doesn't hold it.
        after_orders = {
            campaign_id: Twitch.__lane_read_order(lane_read)
            for campaign_id, lane_read in lane_reads.items()
            if lane_read is not None
        }
        known = self.__watch_reward_campaigns()
        # The stored record of each quest searched for only, as it is before
        # the reads: a failed read of it is stamped there (a read that lists
        # it stores a new record, which starts unstamped).
        searched_records = {}
        for quest in quests:
            campaign_id = str(quest.get("id") or "")
            if not campaign_id or campaign_id in records:
                continue
            stored = known.get(campaign_id) or quest
            if self.__tray_read_backing_off(stored):
                # A read for it failed, or it had no channel left to try:
                # not tried again until the backoff is over.
                continue
            records[campaign_id] = quest
            searched_records[campaign_id] = stored
        if outcomes is None:
            outcomes = {}
        candidates = {}
        failed = {}

        def read_failed(campaign_id):
            # A read for the quest failed (its tray, or its game's
            # Drops-enabled directory): the next evaluations wait out the
            # backoff. A quest searched for only is stamped as tried now; a
            # progress read keeps the stamp it got as its read was made (see
            # __finish_game_tied_progress).
            outcome = outcomes.get(campaign_id)
            if isinstance(outcome, tuple):
                outcomes[campaign_id] = (outcome[0], True, outcome[2])
            if campaign_id in searched_records:
                details = searched_records[campaign_id].get("_watch_reward")
                if isinstance(details, dict):
                    details["refresh_attempted_at"] = time.time()

        for campaign_id, record in records.items():
            if budget.remaining <= 0:
                # With no read left, no directory is worth loading either.
                outcomes[campaign_id] = "starved"
                continue
            channels, failed[campaign_id] = self.__game_tied_tray_candidates(
                record, budget, after_orders.get(campaign_id)
            )
            if failed[campaign_id]:
                read_failed(campaign_id)
            if channels is None:
                outcomes[campaign_id] = "fresh"
                continue
            candidates[campaign_id] = channels
            # The record a failed read stamps (see read_failed and tried).
            budget.scans[campaign_id] = (
                searched_records.get(campaign_id, record),
                channels,
            )
        starved: set = set()
        planned = participation.plan_reads(
            candidates, budget.remaining, starved, after_orders
        )
        planned_ids = {channel_id for channel_id, _ in planned}

        def served_by(channel_ids):
            # The quests a read of one of these channels answers for.
            return [
                campaign_id
                for campaign_id, channels in candidates.items()
                if any(str(candidate) in channel_ids for candidate, _ in channels)
            ]

        def tried(campaign_id, queried):
            # A progress read made for the quest: stamped as tried now, not
            # before, so a quest whose read was never made (an error that
            # stopped the reads first) is read at the next evaluation.
            outcome = outcomes.get(campaign_id)
            if isinstance(outcome, tuple):
                outcomes[campaign_id] = (outcome[0] + queried,) + outcome[1:]
                return
            if campaign_id not in lane_reads or outcome is not None:
                return
            details = records[campaign_id]["_watch_reward"]
            outcomes[campaign_id] = (
                queried,
                bool(failed.get(campaign_id)),
                details.get("refresh_attempted_at"),
            )
            details["refresh_attempted_at"] = time.time()
            if lane_reads[campaign_id] is not None:
                with _watch_reward_lock(self):
                    self.__note_lane_read_tried(
                        campaign_id, lane_reads[campaign_id], "progress"
                    )

        with_reads = set(served_by(planned_ids))
        for campaign_id in lane_reads:
            if campaign_id in outcomes or campaign_id in with_reads:
                continue
            if campaign_id in starved and not failed.get(campaign_id):
                # Other quests had this evaluation's reads: not an attempt.
                outcomes[campaign_id] = "starved"
                continue
            # Its directory failed to load, or it had no channel to read:
            # tried, with nothing to read.
            tried(campaign_id, 0)

        def answered(campaign_id):
            refreshed = known.get(campaign_id)
            if (
                campaign_id in progress
                and refreshed is not None
                and refreshed is not records[campaign_id]
                and refreshed["_watch_reward"].get("progress_known") is True
            ):
                return True
            # A fresh listing of a channel that is live in the game: one
            # whose channel went offline still leaves the search to go on.
            return self.__live_listing(
                participation.listing_channels(
                    campaign_id, after_orders.get(campaign_id)
                ),
                budget.directories.get(
                    str(self.__quest_game(records[campaign_id]).get("id") or ""), []
                ),
            )

        for channel_id, login in planned:
            served = served_by({channel_id})
            if served and all(answered(campaign_id) for campaign_id in served):
                # Another read answered them: tried, as that read was made.
                for campaign_id in served:
                    tried(campaign_id, 0)
                continue
            for campaign_id in served:
                tried(campaign_id, 1)
            budget.spend(1)
            tray_answered = False
            try:
                tray_answered = self.__read_quest_tray(
                    channel_id, login, list(candidates)
                )
            finally:
                # A read stopped before it answered (KeyboardInterrupt,
                # SystemExit) did not answer either.
                if not tray_answered:
                    for campaign_id in served:
                        read_failed(campaign_id)
        return {campaign_id: outcomes[campaign_id] for campaign_id in lane_reads}

    @staticmethod
    def __tray_read_backing_off(record) -> bool:
        """Whether a game-tied quest's stored record (#563) was stamped as
        tried within WATCH_REWARD_PROGRESS_REFRESH_SECONDS: a read for it
        failed, its game's directory failed to load, or its progress read
        had no channel left to try (see __read_game_tied_trays). A progress
        read whose trays all answered without the quest leaves no stamp (see
        __finish_game_tied_progress): those channels are fresh absences,
        passed over for an hour, and the next evaluation tries the others. A
        read that lists the quest stores a new record, which starts
        unstamped."""
        return Twitch.__tray_backoff_left(record) > 0

    @staticmethod
    def __tray_backoff_left(record) -> float:
        """The seconds left before a game-tied quest's stored record (#563)
        stops backing off (see __tray_read_backing_off); 0 or less when it
        isn't backing off."""
        details = record.get("_watch_reward") if isinstance(record, dict) else None
        attempted_at = (details or {}).get("refresh_attempted_at") or 0
        return WATCH_REWARD_PROGRESS_REFRESH_SECONDS - (time.time() - attempted_at)

    def __finish_game_tied_progress(self, campaign, lane_read, outcome):
        """The record of a game-tied quest whose progress read was due
        (#563), once __read_game_tied_trays made this evaluation's reads,
        outcome being what it returned for the quest; see
        __refresh_watch_reward_progress.

        A fresh listing that held its progress put the read off until that
        listing is stale, without counting as an attempt: the refresh is
        asked for then (see __read_when_listing_stale), not
        WATCH_REWARD_PROGRESS_REFRESH_SECONDS after the last attempt.

        Only a failed read (or a directory that failed to load, or no
        channel left to try) backs off: when every tray read for the quest
        answered without it, its stamps as tried are put back as they were,
        so the next evaluation reads the channels not tried yet (those that
        answered are fresh absences, passed over for an hour)."""
        if outcome == "fresh":
            self.__read_when_listing_stale(campaign, lane_read)
            return campaign
        if outcome == "starved":
            self.__retry_read_for_opened_window(campaign)
            return campaign
        queried, read_failed, attempted_before = outcome
        refreshed = self.__watch_reward_campaigns().get(campaign["id"])
        if (
            refreshed is not None
            and refreshed is not campaign
            and refreshed["_watch_reward"].get("progress_known") is True
        ):
            return refreshed
        current = self.__note_unanswered_progress_read(
            campaign, lane_read, queried, read_failed
        )
        if queried and not read_failed:
            # Answered, not listed: no backoff. Put back after the retries
            # above were scheduled from the stamp.
            campaign["_watch_reward"]["refresh_attempted_at"] = attempted_before
            if lane_read is not None:
                with _watch_reward_lock(self):
                    self.__forget_lane_read_try(
                        str(campaign["id"]), lane_read, "progress"
                    )
        return current

    def __read_when_listing_stale(self, campaign, lane_read=None):
        """Have the categories refreshed once no tray read lists the
        game-tied quest within QUEST_TRAY_LISTED_FRESH_SECONDS any more
        (#563): its progress read is due, and a fresh listing put it off.
        With a lane read due (lane_read), only listings requested after it
        count (see __lane_read_order)."""
        left = self.__quest_participation().fresh_listing_seconds(
            campaign["id"], Twitch.__lane_read_order(lane_read)
        )
        if left is None:
            return
        with _watch_reward_lock(self):
            self.__note_watch_reward_starts({utc_now() + timedelta(seconds=left + 1)})

    def __quest_participant_logins(self, campaign_id) -> list:
        """The logins of the channels taking part in a game-tied quest
        (#563), newest tray answer first: those whose tray listed it within
        QUEST_TRAY_LISTED_FRESH_SECONDS, and a channel watched for Drops
        (see __watched_for_drops) whose tray listed it last."""
        logins: list = []
        for _, login, fresh in self.__quest_participation().listing_channels(
            campaign_id
        ):
            if (
                login
                and (fresh or self.__watched_for_drops(login))
                and login not in logins
            ):
                logins.append(login)
        return logins

    def __continue_game_tied_scans(self, budget):
        """After an evaluation's tray reads (budget, its TrayReadBudget):
        have the categories refreshed again QUEST_SCAN_CONTINUE_SECONDS
        from now for each game-tied quest (#563) it planned reads for that
        no channel live in the game takes part in yet (see __live_listing:
        a channel whose tray listed it but that went offline since is no
        participant here) while
        some of its candidates' trays are still to be read (no fresh
        answer; see QuestParticipation.has_unread). A quest whose read
        failed within the backoff (see __tray_read_backing_off) is not read
        before the backoff is over: its refresh is asked for the moment the
        backoff ends instead (see __tray_backoff_left), so a failed read
        holds the search back for the backoff, not until the ordinary
        refresh.

        Each refresh reads at most QUEST_TRAY_READS_PER_REFRESH trays, and
        the ordinary refresh can be hours off, by when the absences found
        (kept QUEST_TRAY_ABSENT_FRESH_SECONDS) have expired and the search
        would start over at the top of the directory: this way it goes on
        through every candidate within that hour. Once none is left to
        read, nothing more is asked for: the quest is left to the ordinary
        refresh. A quest has at most one such refresh waiting
        (quest_scan_queued)."""
        participation = self.__quest_participation()
        queued = getattr(self, "quest_scan_queued", None)
        if queued is None:
            queued = self.quest_scan_queued = {}
        now = utc_now()
        # Only the moments still to come are kept: the quests' own.
        for campaign_id in [key for key, due in queued.items() if due <= now]:
            del queued[campaign_id]
        moments = set()
        for campaign_id, (record, channels) in budget.scans.items():
            if (
                campaign_id in queued
                # A channel taking part that is live in the game; one that
                # went offline is no participant to stop the search for.
                or self.__live_listing(
                    participation.listing_channels(campaign_id),
                    budget.directories.get(
                        str(self.__quest_game(record).get("id") or ""), []
                    ),
                    fresh_only=False,
                )
                or not participation.has_unread(campaign_id, channels)
            ):
                continue
            # A read for it failed: not tried again before the backoff ends,
            # and asked for then rather than left to the ordinary refresh.
            backoff_left = Twitch.__tray_backoff_left(record)
            queued[campaign_id] = now + timedelta(
                seconds=(
                    backoff_left + 1
                    if backoff_left > 0
                    else QUEST_SCAN_CONTINUE_SECONDS
                )
            )
            moments.add(queued[campaign_id])
        if moments:
            with _watch_reward_lock(self):
                self.__note_watch_reward_starts(moments)

    def __game_tied_quest_logins(self, quests) -> dict:
        """The channels taking part in each game-tied quest (#563), as
        {quest ID: [login]}: those whose tray listed it within
        QUEST_TRAY_LISTED_FRESH_SECONDS, and a channel watched for Drops
        (see __watched_for_drops) while its tray listed it last (see
        QuestParticipation.eligible). quests are the
        records (or category views) of those with something to watch for in
        the categories evaluated. A quest that is left with no channel is
        logged at INFO once, until one is found again."""
        logged = getattr(self, "quest_participation_logged", None)
        if logged is None:
            logged = self.quest_participation_logged = {}
        found = {}
        for quest in quests:
            campaign_id = str(quest.get("id") or "")
            if not campaign_id:
                continue
            logins = self.__quest_participant_logins(campaign_id)
            found[campaign_id] = logins
            if logins or logged.get(campaign_id) is False:
                logged[campaign_id] = bool(logins)
                continue
            logged[campaign_id] = False
            game = self.__quest_game(quest)
            logger.info(
                f'Reward campaign "{quest.get("name") or campaign_id}" is tied '
                f"to {game.get('displayName') or game.get('name') or 'one game'}"
                " and no live channel found takes part in it (no Drops tray "
                "read lists it); not watching for it until one does",
                extra={"emoji": ":mag:"},
            )
        # Only quests still known as game-tied keep their last word: the
        # configured and wildcard passes search different ones.
        for campaign_id in [key for key in logged if not self.__game_tied_quest(key)]:
            del logged[campaign_id]
        return found

    def __active_drop_category_slugs_from_campaigns(
        self,
        inventory: dict,
        requested_category_slugs: set | None,
    ) -> Tuple[Dict[str, datetime], set[str]]:
        # requested_category_slugs of None means "unfiltered" -- every open
        # campaign's game is treated as requested. Used by wildcard category
        # discovery to evaluate the full active-campaign catalog instead of
        # just the user's configured category list.
        def _slug_requested(slug):
            if not slug:
                return False
            return requested_category_slugs is None or slug in requested_category_slugs

        active_deadlines = {}
        active_campaigns = {}
        active_campaign_deadlines = {}
        twitch_category_slugs = set()
        twitch_campaign_names = {}
        campaign_names = getattr(self, "campaign_names", None)
        if campaign_names is None:
            campaign_names = self.campaign_names = {}

        def _record_twitch_campaign(game_slug, campaign_id, campaign_name=None):
            # Twitch is authoritative for the campaigns it reports, not for
            # every campaign of their game: its account-scoped queries can omit
            # channel-restricted campaigns that the external catalog still
            # lists. Track names so the gist fallback can skip exactly these.
            twitch_category_slugs.add(game_slug)
            name_key = self.__campaign_name_key(
                campaign_name or campaign_names.get(str(campaign_id))
            )
            if campaign_name:
                campaign_names[str(campaign_id)] = str(campaign_name)
            names = twitch_campaign_names.setdefault(game_slug, set())
            if name_key:
                names.add(name_key)

        with self.__inventory_completions_lock():
            completed_campaign_ids = self.__merge_completed_drop_campaigns(inventory)
        # Each taken as its listing is sent, retries included (see
        # __send_stamped): a listing that says a quest asks for no watch time
        # is as new as that, not as the moment it is read (see
        # __forget_watch_reward_lookup).
        # Unfiltered: the loop below sets the closed campaigns aside, and
        # notes the quests it names as closed.
        dashboard_campaigns, dashboard_order = self.__send_stamped(
            self.__get_drops_dashboard, status=None
        )
        # Snapshot this thread's dashboard outcome for the discovery filters.
        # Stubs that never write the thread-local count as a loaded dashboard.
        self.campaign_lookup_unavailable = getattr(
            _drops_dashboard_state, "unavailable", False
        )
        (raw_query_campaigns, _), raw_query_order = self.__send_stamped(
            self.__get_reward_campaigns_raw_query
        )
        campaigns_by_id = {}
        # The request order of the listing each kept record's requirements
        # came from.
        requirements_order = {}
        # The request order of the listing each kept record's isSitewide
        # came from: the newest listing's word on it wins (#563).
        sitewide_order = {}
        # The quests a listing of this pass names as closed, as it names
        # them: each is logged (see closed_quests below).
        listed_closed = {}
        for source_order, campaign in [
            (dashboard_order, campaign) for campaign in dashboard_campaigns
        ] + [(raw_query_order, campaign) for campaign in raw_query_campaigns]:
            if not isinstance(campaign, dict):
                continue
            campaign_id = campaign.get("id")
            if campaign_id in [None, ""]:
                continue
            campaign_id = str(campaign_id)
            if self.__is_open_drop_campaign(campaign) is not True:
                listed_closed.setdefault(campaign_id, campaign)
                continue
            existing = campaigns_by_id.get(campaign_id)
            if existing is None or (
                not existing.get("timeBasedDrops") and campaign.get("timeBasedDrops")
            ):
                if existing is not None:
                    # Don't let a later source's record for the same id
                    # silently drop the reward-campaign tag an earlier
                    # source set.
                    campaign.setdefault(
                        "_is_reward_campaign",
                        existing.get("_is_reward_campaign", False),
                    )
                if (
                    existing is not None
                    and campaign.get("isSitewide") is None
                    and existing.get("isSitewide") is not None
                ):
                    # The record replaced had a word on it, which stays with
                    # its own order. A copy, as below.
                    campaign = {**campaign, "isSitewide": existing["isSitewide"]}
                else:
                    sitewide_order[campaign_id] = source_order
                campaigns_by_id[campaign_id] = campaign
                requirements_order[campaign_id] = source_order
            else:
                # What says a reward campaign is earned by watching may come
                # from either source; the record kept must not lose it.
                if (
                    existing.get("unlockRequirements") is None
                    and campaign.get("unlockRequirements") is not None
                ):
                    existing["unlockRequirements"] = campaign["unlockRequirements"]
                    requirements_order[campaign_id] = source_order
                # Whether it is sitewide is the newest listing's word: Twitch
                # can change it between the two requests, or one source can
                # be stale (#563). A copy: the listing keeps its own word,
                # which __note_listings reads with that listing's order.
                if campaign.get("isSitewide") is not None and (
                    existing.get("isSitewide") is None
                    or source_order > sitewide_order[campaign_id]
                ):
                    existing = campaigns_by_id[campaign_id] = {
                        **existing,
                        "isSitewide": campaign["isSitewide"],
                    }
                    sitewide_order[campaign_id] = source_order
                    if existing.get("game") is None and campaign.get("game"):
                        existing["game"] = campaign["game"]
        # The record kept above is what the miner acts on this pass (it looks
        # up the groups of one whose requirements say watch time), so the
        # reason logged for a quest follows that record, not a source the
        # merge left out.
        for campaign_id, campaign in campaigns_by_id.items():
            if campaign.get("_is_reward_campaign") is True and (
                asks_for_no_watch_time(campaign)
            ):
                # Before any other source can replace the listing that says
                # so (a completed record with a game, say).
                self.__forget_watch_reward_lookup(
                    campaign_id, requirements_order[campaign_id]
                )
        # Each listing's word, in the order they were requested in, and the
        # quests they tie to one game or call sitewide (#563, see
        # __note_listings). A quest they leave out keeps its word: a newer
        # listing read meanwhile (the campaign sync's) may have given it.
        self.__note_listings(
            [
                (dashboard_order, dashboard_campaigns),
                (raw_query_order, raw_query_campaigns),
            ]
        )
        # The quests the newest listing to name them named as closed (by ID,
        # with the name it gave), read once: this pass's one check of whether
        # Twitch closed a quest. A listing on another thread that names one
        # as closed after this (while this pass looks groups up, rechecks
        # them, reads progress or resolves details) is the next pass's to act
        # on: a pass acts on what it read. So is one an evaluation that
        # started later has acted on already, when this one finishes after
        # it: what each publishes stands until the next pass. A quest named
        # as closed is never mined here, never stood in for, and is logged
        # as completed from whichever record of it the pass meets first: a
        # listing of this pass, its stored record, its completed record in
        # the inventory (see _closed_quest). The sync and the channel
        # listings leave it out on their own (see __quest_named_closed).
        closed_quests = self.__quests_named_closed()

        def _closed_quest(campaign):
            return {**campaign, "_quest_closed": True}

        for campaign_id in closed_quests.keys() & set(campaigns_by_id):
            # Named as open by an older listing: this pass's dashboard, when
            # its listing query, or another evaluation's listing, requested
            # after it, names the quest as closed.
            campaigns_by_id[campaign_id] = _closed_quest(campaigns_by_id[campaign_id])
        for campaign_id in closed_quests.keys() & set(listed_closed):
            campaigns_by_id.setdefault(
                campaign_id, _closed_quest(listed_closed[campaign_id])
            )
        # What the reward-group lookup said of each campaign, read once a
        # pass (or as this pass's own lookup answered), so that another
        # thread's evaluation cannot change it between the steps below.
        pass_lookups = {}

        def _pass_lookup(campaign_id):
            if campaign_id not in pass_lookups:
                pass_lookups[campaign_id] = self.__watch_reward_lookup(campaign_id)
            return pass_lookups[campaign_id]

        advertised_campaigns = getattr(self, "advertised_drop_campaigns", {})
        for campaign_id, campaign in list(advertised_campaigns.items()):
            if not isinstance(campaign, dict):
                continue
            # The channel cache only ever grows during a session. Expire
            # closed and completed entries so a campaign that was advertised
            # hours ago is not re-reported as a Twitch campaign every refresh.
            if (
                self.__is_open_drop_campaign(campaign) is not True
                or str(campaign_id) in self.completed_drop_campaigns
            ):
                advertised_campaigns.pop(campaign_id, None)
                continue
            if is_watch_reward_campaign(campaign):
                # Its stored record is added below, where one the listings
                # no longer name is dropped once channels stop reporting it.
                continue
            if self.__game_tied_quest(campaign_id):
                # A quest tied to the game, which a channel listing read as
                # a Drop campaign of it before a listing said what it is
                # (#563): its listing and stored record stand for it.
                advertised_campaigns.pop(campaign_id, None)
                continue
            if str(campaign_id) in closed_quests:
                # A channel's listing doesn't say Twitch opened it again.
                continue
            game = campaign.get("game") or {}
            game_name = (game.get("displayName") or game.get("name") or "").strip()
            if _slug_requested(self.__slugify(game_name)):
                campaigns_by_id[str(campaign_id)] = copy.deepcopy(campaign)

        # Newer inventory responses include the complete completed campaign,
        # including its game. Consume that authoritative record directly so a
        # failed detail lookup cannot let an external fallback resurrect it.
        for completed_record in inventory.get("completedRewardCampaigns", []) or []:
            if not isinstance(completed_record, dict):
                continue
            campaign, _ = self.__completed_record_campaign(completed_record)
            # Only a top-level ID: everything downstream reads campaign["id"],
            # so a record identified by a nested ID cannot be used here.
            campaign_id = campaign.get("id")
            game = campaign.get("game")
            if (
                campaign_id in [None, ""]
                or not isinstance(game, dict)
                or not (game.get("displayName") or game.get("name"))
            ):
                continue
            listed = campaigns_by_id.get(str(campaign_id))
            if str(campaign_id) in closed_quests:
                if listed is None:
                    campaigns_by_id[str(campaign_id)] = _closed_quest(campaign)
                continue
            # Known to ask for watch time from an earlier listing, as in the
            # evaluation below. None for one a listing of this pass says
            # asks for none (see __forget_watch_reward_lookup).
            lookup = _pass_lookup(str(campaign_id))
            if str(campaign_id) in self.__watch_reward_campaigns() or (
                isinstance(listed, dict)
                and listed.get("_is_reward_campaign") is True
                and (is_watch_reward_listing(listed) or lookup is not None)
            ):
                # Twitch reports a reward campaign as completed once any of
                # its groups is; the listing is what the evaluation below
                # needs to judge one that watching earns by its own groups.
                continue
            if lookup is not None and self.__is_open_drop_campaign(campaign) is True:
                # No listing names it this pass: the completed record stands
                # in for it, still a reward campaign, and not a Drop campaign
                # of the category it is filed under ("Special Events"). One
                # that has ended is reported completed, as before.
                campaign = {
                    **campaign,
                    "_is_reward_campaign": True,
                    "_quest_stand_in": True,
                }
            campaigns_by_id[str(campaign_id)] = campaign

        # A reward campaign (quest) that watching can earn is evaluated as a
        # Drop campaign of the category it counts in. The listing itself has
        # no game, and the inventory's completed flag does not cover its
        # watch-time groups (see __remember_watch_reward_campaign).
        extra_reward_views = []
        # A stored campaign none of the listings above names is evaluated all
        # the same while it runs: whether Twitch keeps listing one between
        # the repeats of its rewards is not known, and nothing else would see
        # the next repeat open.
        unlisted_reward_ids = set()
        # The quests with something to watch for in a category evaluated.
        requested_reward_ids = set()
        # This evaluation's tray reads for game-tied quests (#563), shared by
        # their progress reads and the search for channels taking part, and
        # planned for all of them at once (see __read_game_tied_trays).
        tray_budget = TrayReadBudget()
        # {quest ID: lane read or None} for the game-tied quests whose
        # progress read is due (see __refresh_watch_reward_progress), and
        # {quest ID: (record, views)} of each, finished after the tray reads.
        game_tied_due: dict = {}
        game_tied_deferred: dict = {}
        reward_claims_tried = set()
        # The stored campaigns as this evaluation converts them: one a
        # channel listing on another thread stores after this is met again
        # only as resolved details below.
        stored_at_conversion = dict(self.__watch_reward_campaigns())

        def finish_reward(campaign_id, stored, views):
            """Evaluate a stored quest once its progress read, if due, is
            made: stored is the record after it, views its views in the
            categories evaluated before it."""
            if views:
                # A channel listing claims what it finds claimable. This
                # covers a claim that failed then, when no later listing or
                # campaign sync comes along to try it again: a reward waiting
                # to be claimed gives no reason to load a streamer. Every
                # stored campaign's, the least time left first, and each once
                # an evaluation. What is refused here too is sent again by
                # the claim thread.
                self.__claim_waiting_watch_rewards_by_deadline(reward_claims_tried)
                self.__retry_unaccepted_reward_claims(campaign_id)
                views = reward_category_views(
                    stored, requested_category_slugs, self.__slugify
                )
            if campaign_id in unlisted_reward_ids and (
                not views
                or (time.time() - (stored["_watch_reward"].get("read_at") or 0))
                > WATCH_REWARD_UNLISTED_SECONDS
            ):
                # Not configured, or no channel has reported it for a while
                # either: Twitch may have withdrawn it, so what is stored is
                # no ground to watch.
                del campaigns_by_id[campaign_id]
                return
            if views:
                requested_reward_ids.add(campaign_id)
            else:
                # None of its categories is configured: evaluated under its
                # first, which the loop below then reports as not configured.
                views = reward_category_views(stored)[:1]
            if stored["_watch_reward"].get("progress_known") is not True:
                # Stored without drops (see __remember_watch_reward_campaign).
                self.__log_drop_check(
                    f"reward campaign '{stored.get('name')}': no live channel "
                    "in its categories reported its progress; not watching "
                    "for it until one does",
                    level=logging.DEBUG,
                )
            campaigns_by_id[campaign_id] = copy.deepcopy(views[0])
            # A group earns in every category it names, so each configured
            # one is evaluated; campaigns_by_id holds one record per ID.
            extra_reward_views.extend(
                (campaign_id, copy.deepcopy(view)) for view in views[1:]
            )
            completed_campaign_ids.discard(campaign_id)

        for campaign_id, stored in stored_at_conversion.items():
            if campaign_id in closed_quests:
                # Named as not open is not the same as not named: closed
                # early (ahead of the end date the stored record still has)
                # or ended, it can't be earned any more. That holds for the
                # listings after it that leave the campaign out, until one
                # names it as open again.
                if campaign_id not in campaigns_by_id:
                    campaigns_by_id[campaign_id] = _closed_quest(stored)
                continue
            if (
                campaign_id not in campaigns_by_id
                and self.__is_open_drop_campaign(stored) is True
            ):
                campaigns_by_id[campaign_id] = stored
                unlisted_reward_ids.add(campaign_id)
        for campaign_id, campaign in list(campaigns_by_id.items()):
            if campaign.get("_quest_closed") is True:
                # Not mined, nor judged by its groups: logged as completed
                # below.
                continue
            if (
                is_watch_reward_campaign(campaign)
                # Known from an earlier listing: one that names it without
                # its watch requirements (the source that sends them can
                # fail) must not turn it back into a purchase-gated reward.
                or campaign_id in self.__watch_reward_campaigns()
            ):
                stored = self.__watch_reward_campaigns().get(campaign_id)
            elif campaign.get(
                "_is_reward_campaign"
            ) is True and is_watch_reward_listing(campaign):
                stored, lookup = self.__load_watch_reward_campaign(
                    campaign, requirements_order.get(campaign_id)
                )
                if stored is None and lookup is not None:
                    # This pass's own answer.
                    pass_lookups[campaign_id] = lookup
                else:
                    _pass_lookup(campaign_id)
            else:
                if campaign.get("_is_reward_campaign") is True:
                    _pass_lookup(campaign_id)
                continue
            if stored is None:
                continue
            # The record stored once the recheck is done: a channel listing
            # may have replaced it meanwhile.
            stored = self.__recheck_watch_reward_categories(stored)
            if stored is None:
                continue
            views = reward_category_views(
                stored, requested_category_slugs, self.__slugify
            )
            if views:
                # Only a campaign the miner could watch for is worth a
                # channel listing to bring its progress up to date.
                # A game-tied quest's read (#563) is only noted as due here:
                # it is planned with the other game-tied quests' below.
                stored = self.__refresh_watch_reward_progress(
                    stored,
                    requested_category_slugs,
                    tray_budget=tray_budget,
                    game_tied_reads=game_tied_due,
                )
                if campaign_id in game_tied_due:
                    game_tied_deferred[campaign_id] = (stored, views)
                    continue
            finish_reward(campaign_id, stored, views)

        def searched_quests():
            # Only a quest with something to watch for in a category
            # evaluated is searched for (in the wildcard pass, every
            # category is).
            return [
                campaign
                for campaign_id, campaign in campaigns_by_id.items()
                if campaign_id in requested_reward_ids
                # The registry's word, the record's mark only without one.
                and self.__game_tied_campaign(campaign)
                and self.__active_incomplete_drop_deadline(
                    campaign, set(), set(), set(), log_status=False
                )
                is not None
            ]

        # A game-tied quest counts only on the channels taking part (#563):
        # those whose tray lists it, read now when none did recently. Every
        # game-tied quest due a read, for its progress or to find channels
        # taking part, is planned at once and shares this evaluation's reads
        # round-robin; the quests whose progress read was due are then
        # evaluated with what their reads brought. Each gets the channels
        # taking part as its allow-list below.
        game_tied_outcomes: dict = {}

        def finish_game_tied(campaign_id, stored, views):
            stored = self.__finish_game_tied_progress(
                stored, game_tied_due[campaign_id], game_tied_outcomes[campaign_id]
            )
            finish_reward(campaign_id, stored, views)

        try:
            self.__read_game_tied_trays(
                {
                    campaign_id: (stored, game_tied_due[campaign_id])
                    for campaign_id, (stored, _) in game_tied_deferred.items()
                },
                searched_quests(),
                tray_budget,
                game_tied_outcomes,
            )
        except BaseException:
            # A read that raises an Exception is only a failed read (see
            # __read_quest_tray). Anything else (KeyboardInterrupt,
            # SystemExit) is left to stop the evaluation, as it is meant to,
            # but the quests already tried are finished first: a claim their
            # reads found waiting is still sent. The others are not stamped
            # as tried, so the next evaluation reads them. Each is finished
            # on its own: one that fails is logged and the others still
            # finish, and the stop is what is raised.
            for campaign_id, (stored, views) in game_tied_deferred.items():
                if campaign_id not in game_tied_outcomes:
                    continue
                try:
                    finish_game_tied(campaign_id, stored, views)
                except Exception as error:
                    # Only the error's type: its text can hold a URL.
                    name = stored.get("name") or campaign_id
                    logger.warning(
                        f"Finishing reward campaign '{name}' while stopping "
                        f"failed ({type(error).__name__})",
                        extra={"emoji": ":warning:"},
                    )
            raise
        for campaign_id, (stored, views) in game_tied_deferred.items():
            finish_game_tied(campaign_id, stored, views)
        game_tied_logins = self.__game_tied_quest_logins(searched_quests())
        # A quest still unfound with candidates left to read: the next
        # refresh goes on with the search soon (see
        # __continue_game_tied_scans).
        self.__continue_game_tied_scans(tray_budget)

        # Campaigns can be extended after Twitch has already returned a populated
        # dashboard summary. Always refresh their details so a newly appended drop
        # is not hidden by that stale summary.
        campaigns_to_refresh = []
        for campaign in campaigns_by_id.values():
            if (
                str(campaign.get("id")) in completed_campaign_ids
                or campaign.get("_quest_closed") is True
            ):
                continue
            game = campaign.get("game") or {}
            game_name = (game.get("displayName") or game.get("name") or "").strip()
            if game_name and _slug_requested(self.__slugify(game_name)):
                campaigns_to_refresh.append(campaign)

        campaign_channel_ids = getattr(self, "campaign_channel_ids", {})
        refresh_contexts = {
            str(campaign.get("id")): campaign_channel_ids[str(campaign.get("id"))]
            for campaign in campaigns_to_refresh
            if str(campaign.get("id")) in campaign_channel_ids
        }
        if refresh_contexts:
            refreshed_campaigns = self.__get_campaigns_details(
                campaigns_to_refresh,
                campaign_channel_id_by_id=refresh_contexts,
            )
        else:
            refreshed_campaigns = self.__get_campaigns_details(campaigns_to_refresh)
        for campaign in refreshed_campaigns:
            if not isinstance(campaign, dict):
                continue
            campaign_id = campaign.get("id")
            if campaign_id not in [None, ""]:
                campaign_id = str(campaign_id)
                # DropCampaignDetails doesn't distinguish drop vs reward
                # campaigns, so carry the earn-mechanism tag over from the
                # pre-refresh record rather than losing it here.
                previous = campaigns_by_id.get(campaign_id)
                if previous is not None:
                    campaign.setdefault(
                        "_is_reward_campaign",
                        previous.get("_is_reward_campaign", False),
                    )
                campaigns_by_id[campaign_id] = campaign

        # Older inventory variants expose only campaign IDs. Resolve any IDs
        # missing from the available records so their games remain authoritative.
        for campaign_id in closed_quests.keys() & completed_campaign_ids:
            # Only its ID in the inventory: what the listing called it is
            # enough to log it, with no details to ask for.
            campaigns_by_id.setdefault(
                campaign_id,
                _closed_quest({"id": campaign_id, "name": closed_quests[campaign_id]}),
            )
        completed_campaigns_to_resolve = [
            {"id": campaign_id}
            for campaign_id in completed_campaign_ids
            if campaign_id not in campaigns_by_id
            and campaign_id not in self.campaign_game_slugs
        ]
        for campaign in self.__get_campaigns_details(
            completed_campaigns_to_resolve, may_be_stale=True
        ):
            if not isinstance(campaign, dict):
                continue
            campaign_id = campaign.get("id")
            if campaign_id not in [None, ""]:
                stored_now = str(campaign_id) in self.__watch_reward_campaigns()
                if stored_now and str(campaign_id) not in stored_at_conversion:
                    # A channel listing on another thread stored it while
                    # this evaluation ran, before or after its details were
                    # requested: Twitch's completed flag does not say what
                    # is left to watch for, and neither these details nor
                    # its record were checked against the listings and the
                    # configured categories as the stored campaigns above
                    # were. The next evaluation converts it as one of them.
                    continue
                if (
                    _pass_lookup(str(campaign_id)) is not None
                    and not is_watch_reward_campaign(campaign)
                    and not stored_now
                    and self.__is_open_drop_campaign(campaign) is True
                ):
                    # A quest the reward-group lookup knows, as for a
                    # completed record with a game above.
                    campaign = {
                        **campaign,
                        "_is_reward_campaign": True,
                        "_quest_stand_in": True,
                    }
                campaigns_by_id[str(campaign_id)] = campaign

        inventory_campaigns = {
            str(campaign.get("id")): campaign
            for campaign in inventory.get("dropCampaignsInProgress", []) or []
            if isinstance(campaign, dict) and campaign.get("id") not in [None, ""]
        }
        for campaign_id, campaign in inventory_campaigns.items():
            if campaign_id not in campaigns_by_id:
                campaigns_by_id[campaign_id] = campaign
        # A campaign Twitch extended keeps its finished drops recorded for
        # longer, though this evaluation leaves it out and no channel check
        # may ever see it.
        self.__extend_finished_drops(campaigns_by_id.values())
        completed_drop_ids = self.__completed_drop_ids_from_inventory(inventory)
        # Completed campaigns can disappear from both the dashboard and the
        # in-progress inventory immediately after their final reward is claimed.
        # Keep each one authoritative for this session so the external campaign
        # catalog cannot resurrect it; other campaigns of the same game remain
        # eligible through the catalog.
        for campaign_id in tuple(self.completed_drop_campaigns):
            game_slug = self.campaign_game_slugs.get(str(campaign_id))
            # A quest the reward-group lookup knows, or a listing named, is no
            # Drop campaign of the category an earlier pass filed it under
            # (see the stand-ins and _closed_quest).
            if (
                game_slug
                and _pass_lookup(str(campaign_id)) is None
                and not self.__known_quest(campaign_id)
            ):
                _record_twitch_campaign(game_slug, campaign_id)
        awarded_benefit_ids, awarded_benefit_fingerprints = self.__awarded_benefits(
            inventory
        )
        campaign_evaluations = []
        (
            ambiguous_benefit_ids,
            ambiguous_benefit_names,
        ) = self.__ambiguous_campaign_benefits(campaigns_by_id.values())

        for campaign_id, campaign in list(campaigns_by_id.items()) + extra_reward_views:
            if not isinstance(campaign, dict):
                continue
            is_reward_campaign = campaign.get("_is_reward_campaign") is True
            if (
                is_reward_campaign is True
                and campaign.get("_quest_stand_in") is not True
            ):
                # A stand-in for an unlisted quest is tagged only for its
                # label here: no listing named it, so, as before, it is not
                # recorded (a channel listing on another thread may have
                # stored the quest since).
                #
                # Record this globally (independent of completion/category
                # match below) so per-channel discovery -- which has no
                # earn-mechanism field of its own -- can also recognize and
                # exclude it. Not one a channel listing on another thread
                # has stored since: storing it takes it out of this set
                # after the record is in.
                with _watch_reward_lock(self):
                    if campaign_id not in self.__watch_reward_campaigns():
                        self.reward_campaign_ids.add(campaign_id)
            game = campaign.get("game") or {}
            game_name = (game.get("displayName") or game.get("name") or "").strip()
            game_slug = self.__slugify(game_name) if game_name else ""
            if campaign.get("_quest_closed") is True:
                # Twitch closed it (see closed_quests): completed, whichever
                # record of it reached here, and no Drop campaign of the
                # category that record may be filed under ("Special Events").
                campaign_evaluations.append(
                    {
                        "campaign": campaign.get("name"),
                        "campaign_id": campaign_id,
                        "game": game.get("displayName"),
                        "active_incomplete": False,
                        "skip_reason": "completed_campaign",
                    }
                )
                continue
            lookup = _pass_lookup(campaign_id)
            unwatchable = lookup.get("groups") if lookup is not None else None
            if is_reward_campaign is True and (
                is_watch_reward_listing(campaign)
                # An earlier listing said so: one without its requirements
                # (the source that sends them can fail) changes nothing,
                # unlike one that says it asks for no watch time now.
                or (lookup is not None and not asks_for_no_watch_time(campaign))
            ):
                # A reward campaign that asks for watch time but was not
                # converted above: its reward groups found nothing watching
                # a category can earn, or have not been loaded. Either says
                # more than the checks below, which would read Twitch's
                # completed flag (set once any one reward is claimed) or its
                # missing game.
                evaluation = {
                    "campaign": campaign.get("name"),
                    "campaign_id": campaign_id,
                    "game": game_name,
                    "game_slug": game_slug,
                    "matches_configured_category": _slug_requested(game_slug),
                    "drops": [],
                    "active_incomplete": None,
                    "skip_reason": (
                        "reward_groups_not_loaded"
                        if unwatchable is None
                        # Every group left out is on a lane the account
                        # has to pick.
                        else (
                            "waiting_for_lane_selection"
                            if waits_for_lane_selection(unwatchable)
                            else "reward_campaign_not_watchable"
                        )
                    ),
                }
                if unwatchable is not None:
                    evaluation["excluded_reward_groups"] = copy.deepcopy(unwatchable)
                campaign_evaluations.append(evaluation)
                if campaign.get("_quest_stand_in") is True and game_slug:
                    # Its details resolved, as a completed Drop campaign's
                    # are below: not asked for again (and, as the reward-
                    # group lookup knows it, not counted in that category).
                    self.campaign_game_slugs[campaign_id] = game_slug
                continue
            if campaign_id in completed_campaign_ids:
                # A purchase-gated reward campaign's completion status says
                # nothing about a separate, still-incomplete drop campaign
                # for the same game -- don't let it mark this game_slug as
                # Twitch-evaluated, or it would suppress a legitimate
                # external/gist deadline for that other campaign below.
                if game_slug and is_reward_campaign is not True:
                    self.campaign_game_slugs[campaign_id] = game_slug
                campaign_evaluations.append(
                    {
                        "campaign": campaign.get("name"),
                        "campaign_id": campaign_id,
                        "game": (campaign.get("game") or {}).get("displayName"),
                        "active_incomplete": False,
                        "skip_reason": "completed_campaign",
                    }
                )
                if game_slug and is_reward_campaign is not True:
                    _record_twitch_campaign(
                        game_slug, campaign_id, campaign.get("name")
                    )
                continue
            inventory_campaign = inventory_campaigns.get(campaign_id)
            if inventory_campaign is not None:
                campaign = self.__merge_campaign_inventory_progress(
                    campaign, inventory_campaign
                )
                game = campaign.get("game") or {}
                game_name = (game.get("displayName") or game.get("name") or "").strip()
                game_slug = self.__slugify(game_name) if game_name else ""
            if game_slug and is_reward_campaign is not True:
                self.campaign_game_slugs[campaign_id] = game_slug
                _record_twitch_campaign(game_slug, campaign_id, campaign.get("name"))
            matches_configured_category = _slug_requested(game_slug)
            evaluation = {
                "campaign": campaign.get("name"),
                "campaign_id": campaign_id,
                "game": game_name,
                "game_slug": game_slug,
                "matches_configured_category": matches_configured_category,
                "drops": [
                    drop.get("name")
                    for drop in campaign.get("timeBasedDrops", []) or []
                    if isinstance(drop, dict)
                ],
            }
            if not _slug_requested(game_slug):
                evaluation["active_incomplete"] = None
                if game_slug != "" and self.__reward_groups_may_count_here(
                    campaign, _slug_requested
                ):
                    # Its record holds only the groups that loaded: one that
                    # did not may count in a configured category.
                    evaluation["skip_reason"] = "reward_groups_not_loaded"
                elif game_slug != "":
                    evaluation["skip_reason"] = "category_not_configured"
                elif is_reward_campaign is True and asks_for_no_watch_time(campaign):
                    # A reward campaign has no game of its own; one that
                    # says it asks for no watch time is skipped for that,
                    # under the label any reward campaign that watching
                    # does not earn gets (below).
                    evaluation["skip_reason"] = "requires_subscription_or_purchase"
                else:
                    evaluation["skip_reason"] = "missing_game_metadata"
                campaign_evaluations.append(evaluation)
                continue

            if is_reward_campaign is True:
                # Completed by subscribing/gifting/cheering, not by watch
                # time -- never minable, and must not stand in as the
                # authoritative verdict for this game's category eligibility.
                evaluation["active_incomplete"] = None
                evaluation["skip_reason"] = "requires_subscription_or_purchase"
                campaign_evaluations.append(evaluation)
                continue

            deadline = self.__active_incomplete_drop_deadline(
                campaign,
                completed_drop_ids,
                awarded_benefit_ids,
                awarded_benefit_fingerprints,
                ambiguous_benefit_ids=ambiguous_benefit_ids,
                ambiguous_benefit_names=ambiguous_benefit_names,
            )
            evaluation["active_incomplete"] = deadline is not None
            if deadline is None and any(
                isinstance(drop, dict)
                and (drop.get("_reward_group") or {}).get("claimable") is not True
                and (drop.get("_reward_group") or {}).get("finished") is not True
                and not lane_drop_selected(
                    drop, getattr(self, "reward_track_selections", None)
                )
                for drop in campaign.get("timeBasedDrops") or []
            ):
                # A stored quest whose lane stopped being the one selected:
                # watched for again once it is (see lane_drop_selected).
                evaluation["skip_reason"] = "waiting_for_lane_selection"
            campaign_evaluations.append(evaluation)
            if deadline is None:
                continue

            if self.__game_tied_campaign(campaign) or campaign_id in game_tied_logins:
                # Only the channels taking part count (#563): they are its
                # allow-list, as found this pass, never remembered.
                channel_logins = list(game_tied_logins.get(campaign_id) or [])
                if not channel_logins:
                    evaluation["active_incomplete"] = None
                    evaluation["skip_reason"] = "no_participating_channel"
                    continue
                scope = CampaignChannelScope.RESTRICTED
            else:
                # Details that fail to load for a cycle do not turn a known
                # allow-list, or a game-wide campaign, into an unknown one.
                scope, channel_logins = self.__known_campaign_scope(
                    campaign_id, campaign, log=True
                )
            # A campaign whose scope was never learned is stored as open to
            # all channels, as before: discovery then searches it and the
            # per-channel check keeps only channels whose own campaign query
            # lists it. Stored as unknown, readers left it out, which could
            # retire the channels earning it. It is not remembered, so its
            # real scope replaces this as soon as its details load.
            active_campaigns.setdefault(game_slug, []).append(
                {
                    "id": campaign_id,
                    "name": campaign.get("name"),
                    # In the catalog's terms, so every reader classifies it
                    # alike.
                    "all_channels": scope is not CampaignChannelScope.RESTRICTED,
                    "channels": channel_logins,
                }
            )
            # The campaign's own end, not `deadline` (its earliest incomplete
            # drop's): a later drop keeps the campaign, and its allow-list,
            # relevant after that one ends.
            active_campaign_deadlines[campaign_id] = self.__parse_twitch_datetime(
                campaign.get("endAt")
            )

            current_deadline = active_deadlines.get(game_slug)
            if current_deadline is None or deadline < current_deadline:
                active_deadlines[game_slug] = deadline

        self.__log_drop_check_json(
            "Twitch campaign evaluation for configured categories",
            campaign_evaluations,
            level=self.category_log_level,
            category_log=True,
        )

        if self.campaign_lookup_unavailable:
            # Retained co-streams still need the last known allow-list when
            # their own channel query omits the campaign. Only replace the
            # campaigns a source actually reported this cycle; missing data is
            # not a negative verdict, even in a game whose other campaigns
            # were reported (by the inventory, say). A carried campaign still
            # drops out once it ends or the inventory reports it completed,
            # however long the outage lasts.
            now = utc_now()
            previous_deadlines = (
                getattr(self, "active_drop_campaign_deadlines", None) or {}
            )
            for game_slug, campaigns in (
                getattr(self, "active_drop_campaigns", None) or {}
            ).items():
                carried = [
                    campaign
                    for campaign in campaigns
                    if campaign.get("id") not in campaigns_by_id
                    and campaign.get("id") not in self.completed_drop_campaigns
                    and (
                        previous_deadlines.get(campaign.get("id")) is None
                        or previous_deadlines[campaign.get("id")] > now
                    )
                ]
                if carried:
                    active_campaigns.setdefault(game_slug, []).extend(carried)
                    for campaign in carried:
                        campaign_id = campaign.get("id")
                        if campaign_id in previous_deadlines:
                            deadline = previous_deadlines[campaign_id]
                            active_campaign_deadlines[campaign_id] = deadline
        self.active_drop_campaigns = active_campaigns
        self.active_drop_campaign_deadlines = active_campaign_deadlines
        self.twitch_campaign_names_by_game = twitch_campaign_names

        # The refresh an opened reward window called for got this far. Not
        # said any sooner: an error on the way leaves it to be made again
        # (see retry_unevaluated_watch_reward_opening).
        self.watch_reward_opening_unevaluated = False
        return active_deadlines, twitch_category_slugs

    @staticmethod
    def __campaign_name_key(name):
        return " ".join(str(name or "").split()).casefold()

    def __twitchdrops_app_fallback(self, categories, known_category_slugs, inventory):
        # completedRewardCampaigns is authoritative account-completion evidence
        # (unlike __fallback_reward_was_awarded's lastAwardedAt-in-window guess,
        # it does not depend on the reward having been (re)awarded inside this
        # externally-sourced campaign's date window) but its campaign IDs are
        # Twitch's own and never match the gist's locally computed IDs, so join
        # on the same (game, campaign name, end time) signature already used
        # for badge campaigns. Without that evidence every gist campaign this
        # account already finished would look mineable, so stand down until
        # the inventory loads once. The stored gist result is cleared, as
        # after a failed gist scrape: it may come from a run without
        # completion evidence (an inventory missing the field) and must not
        # stay live as verified. The flag stays unset so a wildcard pass
        # with refresh_external_catalog=False checks again. Both discovery passes reach this in
        # the same cycle, so the stand-down is reported once per streak and
        # repeated hourly while it lasts.
        completed_campaign_signatures = (
            self.completed_badge_campaign_signatures_or_cached(inventory)
        )
        if completed_campaign_signatures is None:
            now = time.monotonic()
            logged_at = getattr(self, "twitchdrops_app_stand_down_logged_at", None)
            reminder_due = (
                logged_at is None or now - logged_at >= GIST_STAND_DOWN_REMINDER_SECONDS
            )
            logger.log(
                (
                    getattr(self, "category_log_level", logging.INFO)
                    if reminder_due
                    else logging.DEBUG
                ),
                "Skipping Twitch Drops gist check: completedRewardCampaigns "
                "unavailable and no earlier result cached",
                extra={"emoji": ":pause_button:", "category_log": True},
            )
            if reminder_due:
                self.twitchdrops_app_stand_down_logged_at = now
            # Like a failed scrape, leave nothing from an earlier run live:
            # it may come from a run without completion evidence.
            self.twitchdrops_app_campaign_filtered_slugs = set()
            self.twitchdrops_app_open_reported_names = {}
            self.twitchdrops_app_campaigns = {}
            self.twitchdrops_app_game_names = {}
            self.twitchdrops_app_upcoming_starts = {}
            self.twitchdrops_app_deadlines = {}
            self.twitchdrops_app_catalog_complete = False
            return {}
        self.twitchdrops_app_stand_down_logged_at = None
        catalog_complete = categories is None
        deadlines = {}
        twitch_authoritative_slugs = set(known_category_slugs)
        twitch_campaign_names = (
            getattr(self, "twitch_campaign_names_by_game", None) or {}
        )
        self.twitchdrops_app_campaign_filtered_slugs = set()
        self.twitchdrops_app_open_reported_names = {}
        self.twitchdrops_app_campaigns = {}
        self.twitchdrops_app_game_names = {}
        self.twitchdrops_app_upcoming_starts = {}
        self.twitchdrops_app_deadlines = {}
        # "Complete" means a full-catalog attempt was made for this discovery
        # cycle, including an empty result when the external source failed. It
        # prevents the wildcard pass from immediately repeating the same fetch.
        self.twitchdrops_app_catalog_complete = catalog_complete
        scraper = TwitchDropsAppScraper(timeout=20)
        now = utc_now()
        # Inventory benefit names are not campaign-scoped.  Games commonly reuse
        # consumable reward names (for example ESO's Crown Crates), so treating a
        # historical award with the same name as completion can suppress a new
        # campaign.  The full badge inventory is safe here because badges are
        # account-owned rather than repeatable campaign consumables.
        owned_reward_names = (
            self.__get_available_badge_names(refresh=True)
            | self.__get_viewer_reward_drop_earned_names()
        )
        # Saves what the match below reads, for a restart without analytics.
        self.sync_finished_drop_evidence()
        captured_drop_history = self.__captured_drop_history()
        self.__log_drop_check_json(
            "completedRewardCampaigns signatures available for gist matching",
            sorted(
                [
                    # Partial signatures use None as a wildcard; sorted()
                    # cannot compare None with a string.
                    game_slug or "*",
                    campaign_name or "*",
                    datetime.fromtimestamp(ends_at_epoch, timezone.utc)
                    .replace(tzinfo=None)
                    .isoformat()
                    + "Z",
                ]
                for game_slug, campaign_name, ends_at_epoch in completed_campaign_signatures
            ),
            level=logging.DEBUG,
            category_log=True,
        )
        try:
            indexed_games = scraper.scrape_front_page()
        except (ValueError, requests.RequestException) as error:
            self.__log_drop_check(
                f"Twitch Drops gist check failed: {error}",
                level=logging.DEBUG,
            )
            return deadlines

        upcoming_game_count = sum(
            1 for game in indexed_games if game.get("upcoming") is True
        )
        logger.debug(
            "Loaded Twitch Drops gist: "
            f"{len(indexed_games) - upcoming_game_count} active games, "
            f"{upcoming_game_count} upcoming games",
            extra={"emoji": ":globe_with_meridians:", "category_log": True},
        )

        indexed_by_slug = {}
        for game in indexed_games:
            aliases = {
                self.__slugify(game.get("slug") or ""),
                self.__slugify(game.get("game") or ""),
            }
            for alias in aliases - {""}:
                indexed_by_slug[alias] = game

        requested_categories = list(categories or [])
        if catalog_complete:
            requested_categories = [
                game.get("slug") or game.get("game")
                for game in indexed_games
                if isinstance(game, dict) and (game.get("slug") or game.get("game"))
            ]

        configured_matches = []
        for category in requested_categories:
            category_name, _ = self.__split_category_streamer_selector(category)
            requested_slug = self.__category_slug(category)
            indexed_game = indexed_by_slug.get(requested_slug)
            if indexed_game is None:
                continue
            status = "upcoming" if indexed_game.get("upcoming") is True else "active"
            configured_matches.append(
                f"{category_name} ({status}, "
                f"{indexed_game.get('starts_at') or 'unknown start'} -> "
                f"{indexed_game.get('ends_at') or 'unknown end'})"
            )
        if catalog_complete:
            logger.debug(
                "Twitch Drops gist wildcard catalog: "
                f"{len(configured_matches)} indexed active or upcoming games",
                extra={"emoji": ":mag:", "category_log": True},
            )
        else:
            logger.debug(
                "Twitch Drops gist matches for configured games: "
                + (", ".join(configured_matches) if configured_matches else "none"),
                extra={"emoji": ":mag:", "category_log": True},
            )
        for category in requested_categories:
            category_name, _ = self.__split_category_streamer_selector(category)
            requested_slug = self.__category_slug(category)
            indexed_game = indexed_by_slug.get(requested_slug)
            if not requested_slug or indexed_game is None:
                continue
            # A front-page match is authoritative enough to avoid the much
            # slower live-channel campaign probe, even when Twitch already
            # found the same game or the indexed campaign has not started yet.
            known_category_slugs.add(requested_slug)

            indexed_start = self.__parse_twitch_datetime(indexed_game.get("starts_at"))
            if (
                indexed_game.get("upcoming") is True
                and indexed_start
                and indexed_start > now
            ):
                self.twitchdrops_app_upcoming_starts[requested_slug] = indexed_start
                logger.info(
                    f"Upcoming Twitch Drops gist campaign for '{category_name}' starts at "
                    f"{indexed_start.isoformat()} UTC",
                    extra={"emoji": ":alarm_clock:", "category_log": True},
                )

            twitch_reported_names = None
            if requested_slug in twitch_authoritative_slugs:
                twitch_reported_names = twitch_campaign_names.get(requested_slug)
                if not twitch_reported_names:
                    # Without campaign names there is nothing to filter the
                    # catalog against, so keep the whole game authoritative.
                    self.__log_category(
                        f"Skip Twitch Drops gist evaluation for '{category_name}' "
                        "because Twitch inventory is authoritative",
                        extra={"emoji": ":white_check_mark:"},
                    )
                    continue
                self.__log_category(
                    f"Evaluate Twitch Drops gist for '{category_name}' excluding "
                    f"{len(twitch_reported_names)} campaign(s) Twitch already reported",
                    extra={"emoji": ":mag:"},
                )
                self.twitchdrops_app_campaign_filtered_slugs.add(requested_slug)

            try:
                report = scraper.scrape(indexed_game["url"])
            except (ValueError, requests.RequestException) as error:
                self.__log_drop_check(
                    f"Twitch Drops gist fallback failed for '{category_name}': {error}",
                    level=logging.DEBUG,
                )
                continue

            campaigns = []
            completed_campaigns = []
            campaign_evaluations = []
            upcoming_campaigns = report.get("upcoming_campaigns", [])
            upcoming_starts = [
                self.__parse_twitch_datetime(campaign.get("starts_at"))
                for campaign in upcoming_campaigns
            ]
            upcoming_starts = [
                start for start in upcoming_starts if start and start > now
            ]
            if upcoming_starts:
                self.twitchdrops_app_upcoming_starts[requested_slug] = min(
                    upcoming_starts
                )
            reported_campaigns = list(report.get("campaigns", []))
            # The site can retain its "upcoming" label briefly after the start.
            # Promote those records locally so the scheduled refresh can begin
            # mining without waiting for the page cache to turn over.
            reported_campaigns.extend(
                campaign
                for campaign in upcoming_campaigns
                if (
                    self.__parse_twitch_datetime(campaign.get("starts_at"))
                    or datetime.max
                )
                <= now
            )
            for campaign in reported_campaigns:
                if not campaign.get("starts_at"):
                    campaign["starts_at"] = indexed_game.get("starts_at")
                if not campaign.get("ends_at"):
                    campaign["ends_at"] = indexed_game.get("ends_at")
                starts_at = self.__parse_twitch_datetime(campaign.get("starts_at"))
                if starts_at is not None and starts_at > now:
                    current_start = self.twitchdrops_app_upcoming_starts.get(
                        requested_slug
                    )
                    if current_start is None or starts_at < current_start:
                        self.twitchdrops_app_upcoming_starts[requested_slug] = starts_at
                    continue
                ends_at = self.__parse_twitch_datetime(campaign.get("ends_at"))
                if ends_at is None or ends_at <= now:
                    continue
                drop_names = {
                    str(drop.get("name") or "").strip().lower()
                    for drop in campaign.get("drops", [])
                    if str(drop.get("name") or "").strip()
                }
                if (
                    twitch_reported_names
                    and self.__campaign_name_key(campaign.get("name"))
                    in twitch_reported_names
                ):
                    # Twitch already evaluated this exact campaign; its verdict
                    # (active or completed) wins over the external catalog.
                    # The catalog's channel scope still counts: Twitch's
                    # channel query can omit a campaign that runs everywhere.
                    if campaign_channel_scope(campaign)[0] is CampaignChannelScope.OPEN:
                        self.twitchdrops_app_open_reported_names.setdefault(
                            requested_slug, set()
                        ).add(self.__campaign_name_key(campaign.get("name")))
                    campaign_evaluations.append(
                        {
                            "campaign": campaign.get("name"),
                            "drops": sorted(drop_names),
                            "skip_reason": "reported_by_twitch",
                        }
                    )
                    continue
                if self.__campaign_matches_completed_signature(
                    report.get("game") or category_name,
                    campaign.get("name"),
                    ends_at,
                    completed_campaign_signatures,
                ):
                    missing_drop_names = []
                else:
                    missing_drop_names = sorted(
                        drop_name
                        for drop_name in drop_names
                        if not (
                            self.__reward_name_is_owned(
                                drop_name,
                                owned_reward_names,
                                report.get("game") or category_name,
                            )
                            or self.__fallback_reward_was_awarded(drop_name, campaign)
                            or self.__fallback_reward_was_captured(
                                drop_name,
                                campaign,
                                report.get("game") or category_name,
                                captured_drop_history,
                            )
                        )
                    )
                campaign_evaluations.append(
                    {
                        "campaign": campaign.get("name"),
                        "drops": sorted(drop_names),
                        "missing_or_unawarded": missing_drop_names,
                        "fully_collected": bool(drop_names) and not missing_drop_names,
                        "signature": [
                            self.__slugify(report.get("game") or category_name),
                            str(campaign.get("name") or "").strip().casefold(),
                            ends_at.isoformat() + "Z",
                        ],
                    }
                )
                if drop_names and not missing_drop_names:
                    completed_campaigns.append(
                        {
                            "campaign": campaign.get("name"),
                            "drops": sorted(drop_names),
                        }
                    )
                    continue
                campaigns.append(campaign)
                deadline = deadlines.get(requested_slug)
                if deadline is None or ends_at < deadline:
                    deadlines[requested_slug] = ends_at

            self.__log_drop_check_json(
                f"Twitch Drops gist campaign evaluation for '{category_name}'",
                campaign_evaluations,
                level=self.category_log_level,
                category_log=True,
            )

            if completed_campaigns:
                self.__log_category(
                    f"Skipped {len(completed_campaigns)} fully collected "
                    f"Twitch Drops gist campaigns for '{category_name}'",
                    extra={"emoji": ":white_check_mark:"},
                )
                self.__log_drop_check_json(
                    f"Twitch Drops gist completed campaigns for '{category_name}'",
                    completed_campaigns,
                    level=self.category_log_level,
                    category_log=True,
                )

            if campaigns:
                self.twitchdrops_app_campaigns[requested_slug] = campaigns
                report_game_name = str(report.get("game") or "").strip()
                if report_game_name:
                    self.twitchdrops_app_game_names[requested_slug] = report_game_name
                channel_count = len(
                    {
                        login
                        for campaign in campaigns
                        for login in campaign.get("channels", [])
                    }
                )
                self.__log_category(
                    "Using Twitch Drops gist fallback for "
                    f"'{report.get('game') or category_name}': "
                    f"{len(campaigns)} campaigns, {channel_count} restricted channels",
                    extra={"emoji": ":globe_with_meridians:"},
                )

        self.twitchdrops_app_deadlines = dict(deadlines)
        self.twitchdrops_app_catalog_complete = catalog_complete
        return deadlines

    def next_upcoming_drop_start(self) -> Optional[datetime]:
        """Return the next known configured-category campaign start in UTC."""
        now = utc_now()
        future_starts = [
            starts_at
            for starts_at in self.twitchdrops_app_upcoming_starts.values()
            if starts_at > now
        ]
        return min(future_starts) if future_starts else None

    def __note_watch_reward_starts(self, moments):
        """Remember when the windows of reward campaign repeats open, for
        take_opened_watch_reward_start: the moments that call for a category
        refresh. Called with the watch-reward lock held.

        A claim to send again is not among them. The claim thread keeps
        those moments itself (see __retry_unaccepted_reward_claims): the
        main loop can be busy for longer than such a reward has left."""
        pending = getattr(self, "watch_reward_pending_starts", None)
        if pending is None:
            pending = self.watch_reward_pending_starts = set()
        pending.update(moments)

    def take_opened_watch_reward_start(self) -> bool:
        """Whether the window of a reward campaign's repeat has opened since
        this was last asked, which calls for a category refresh: the
        category was left when the repeat before was earned.

        An opening is kept until it is reported here once. Asking only for
        the next one still to come would lose an opening learned and passed
        between two passes of the main loop."""
        now = utc_now()
        with _watch_reward_lock(self):
            pending = getattr(self, "watch_reward_pending_starts", None) or set()
            opened = {moment for moment in pending if moment <= now}
            if opened:
                self.watch_reward_pending_starts = pending - opened
                self.watch_reward_opening_unevaluated = True
        return bool(opened)

    def start_unattended_watch_reward_claims(self):
        """Start the claim thread if a refused claim is due to be sent
        again and no thread is there to send it.

        The claim thread waits for those moments itself, so there is
        nothing to do here unless none could be started when the moment was
        noted (see __start_reward_claim_thread). The main loop calls this
        while it waits between passes: it is the one thread sure to be
        there. It only starts the thread and sends nothing itself. Should
        none be had this time either, the moment is put off as after a
        claim that was refused."""
        now = utc_now()
        with _watch_reward_lock(self):
            if (
                getattr(self, "running", True) is not True
                or getattr(self, "watch_reward_claim_thread", None) is not None
                or not any(
                    moment <= now for moment in self.__reward_claim_retries().values()
                )
            ):
                return
        self.__start_reward_claim_thread()

    def watch_reward_start_due(self) -> bool:
        """Whether take_opened_watch_reward_start has a moment to report.
        The main loop asks while it waits between passes: a window opened
        in a campaign's last minutes may be closed again after the full
        wait."""
        now = utc_now()
        with _watch_reward_lock(self):
            return any(
                moment <= now
                for moment in getattr(self, "watch_reward_pending_starts", None) or ()
            )

    def retry_unevaluated_watch_reward_opening(self):
        """Called after a category refresh. If one was made for an opened
        window and evaluated no campaigns (the inventory did not load, or
        the refresh failed before it got there), have it made again when a
        progress read would next be due, and so on until one does."""
        with _watch_reward_lock(self):
            if getattr(self, "watch_reward_opening_unevaluated", False) is not True:
                return
            self.__note_watch_reward_starts(
                {utc_now() + timedelta(seconds=WATCH_REWARD_PROGRESS_REFRESH_SECONDS)}
            )

    def retry_failed_watch_reward_category(self, category_slugs):
        """Called when the live channels of a category could not be looked
        up. If a reward campaign has a repeat to watch there now, have the
        category refreshed again when a progress read would next be due.

        The ordinary refresh can be hours off, and a repeat's minutes are
        due before its window closes. An opened window's refresh is spent
        once the campaigns are evaluated, which is before the channels are
        looked up."""
        slugs = {str(slug) for slug in category_slugs or () if slug}
        if not slugs:
            return
        now = utc_now()
        lanes = getattr(self, "reward_track_selections", None)
        lanes = None if lanes is None else lanes.snapshot()
        for campaign in list(
            (getattr(self, "watch_reward_campaigns", None) or {}).values()
        ):
            if self.__is_open_drop_campaign(
                campaign
            ) is not True or self.__quest_named_closed(campaign.get("id")):
                continue
            for drop in campaign.get("timeBasedDrops") or []:
                group = drop["_reward_group"]
                starts_at = self.__parse_twitch_datetime(drop.get("startAt"))
                if (
                    group.get("claimable") is True
                    or group.get("finished") is True
                    # Not open yet: its start is already waited for.
                    or (starts_at is not None and starts_at > now)
                    # On a lane not selected: nothing to watch for (a lane
                    # picked again wakes the refresh itself, see
                    # __wake_for_lane_changes).
                    or not lane_drop_selected(drop, lanes)
                ):
                    continue
                if slugs & {
                    self.__slugify(category.get(key) or "")
                    for category in group.get("categories") or []
                    for key in ("displayName", "name")
                }:
                    with _watch_reward_lock(self):
                        self.__note_watch_reward_starts(
                            {
                                now
                                + timedelta(
                                    seconds=WATCH_REWARD_PROGRESS_REFRESH_SECONDS
                                )
                            }
                        )
                    return

    @staticmethod
    def __reward_name_is_owned(reward_name, owned_reward_names, game_name=""):
        reward_words = re.findall(r"[a-z0-9]+", str(reward_name or "").lower())
        game_word_list = re.findall(r"[a-z0-9]+", str(game_name or "").lower())
        game_words = set(game_word_list)
        # Badge titles sometimes insert a campaign label between the game and
        # reward names (for example, "Final Fantasy XIV Fan Festival 2026 EU -
        # Moogle Chat"). Twitch may also omit a trailing "Online" from that
        # game prefix. Keep this match anchored to the game title so an
        # unrelated badge that happens to share the reward suffix is rejected.
        game_title_prefix = list(game_word_list)
        while game_title_prefix and game_title_prefix[-1] in {"online"}:
            game_title_prefix.pop()
        if not reward_words:
            return False
        for owned_name in owned_reward_names:
            owned_words = re.findall(r"[a-z0-9]+", str(owned_name or "").lower())
            if owned_words == reward_words:
                return True
            prefix_length = len(owned_words) - len(reward_words)
            if (
                prefix_length > 0
                and owned_words[prefix_length:] == reward_words
                and (
                    set(owned_words[:prefix_length]).issubset(game_words)
                    or (
                        game_title_prefix
                        and owned_words[: len(game_title_prefix)] == game_title_prefix
                    )
                )
            ):
                return True
            if (
                game_title_prefix
                and owned_words[: len(game_title_prefix)] == game_title_prefix
                and owned_words[-1:] == reward_words[-1:]
            ):
                reward_index = 0
                for owned_word in owned_words[len(game_title_prefix) :]:
                    if owned_word == reward_words[reward_index]:
                        reward_index += 1
                        if reward_index == len(reward_words):
                            return True
        return False

    def __fallback_reward_was_awarded(self, reward_name, campaign):
        """Match a fallback reward to an award from the same campaign window."""
        starts_at = self.__parse_twitch_datetime(campaign.get("starts_at"))
        ends_at = self.__parse_twitch_datetime(campaign.get("ends_at"))
        if starts_at is None or ends_at is None:
            return False

        normalized_name = str(reward_name or "").strip().casefold()
        if normalized_name == "":
            return False
        for awarded_drop in self.awarded_game_event_drops.values():
            if not isinstance(awarded_drop, dict):
                continue
            awarded_name = str(awarded_drop.get("name") or "").strip().casefold()
            if awarded_name != normalized_name:
                continue
            awarded_at = self.__parse_twitch_datetime(awarded_drop.get("lastAwardedAt"))
            if awarded_at is not None and starts_at <= awarded_at <= ends_at:
                return True
        return False

    def __captured_drop_history(self):
        """The captured drop report rows the gist match reads (see
        __fallback_reward_was_captured): the analytics file's when analytics
        is on; otherwise the ones this session holds in memory (the file is
        only their copy on disk) and the evidence saved with the finished
        drops, in the same shape, so a gist campaign finished in an earlier
        session stays finished without analytics (#479)."""
        if Settings.enable_analytics is not True:
            return self.__captured_drop_history_without_analytics()

        analytics_file = os.path.join(Settings.analytics_path, "drops_by_category.json")
        if os.path.isfile(analytics_file) is False:
            return []

        try:
            with DROPS_FILE_MUTEX:
                with open(analytics_file, "rb") as current:
                    raw = current.read()
            data = json.loads(raw.decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return []

        drops = data.get("drops") if isinstance(data, dict) else None
        if not isinstance(drops, list):
            return []
        return [
            item
            for item in drops
            if isinstance(item, dict) and item.get("status") == "captured"
        ]

    def __captured_drop_history_without_analytics(self):
        mutex = getattr(self, "analytics_mutex", None)
        with mutex if mutex is not None else nullcontext():
            rows = [
                dict(row)
                for row in (getattr(self, "drop_report_state", None) or {}).values()
                if isinstance(row, dict) and row.get("status") == "captured"
            ]
        for entry in sorted(self.__finished_drop_evidence()):
            row = dict(zip(FINISHED_DROP_EVIDENCE_FIELDS, entry))
            row["status"] = "captured"
            rows.append(row)
        return rows

    def __fallback_reward_was_captured(
        self, reward_name, campaign, game_name, captured_drop_history
    ):
        campaign_name = str(campaign.get("name") or "").strip().casefold()
        reward_name = str(reward_name or "").strip().casefold()
        game_slug = self.__slugify(game_name)
        campaign_end = self.__parse_twitch_datetime(campaign.get("ends_at"))
        if not campaign_name or not reward_name or not game_slug:
            return False

        for captured_drop in captured_drop_history:
            if self.__slugify(captured_drop.get("category") or "") != game_slug:
                continue
            if (
                str(captured_drop.get("campaign") or "").strip().casefold()
                != campaign_name
            ):
                continue
            if (
                str(captured_drop.get("item_name") or "").strip().casefold()
                != reward_name
            ):
                continue

            captured_end = self.__parse_twitch_datetime(
                captured_drop.get("drop_end_at")
            )
            if campaign_end is None or captured_end is None:
                continue
            if abs((campaign_end - captured_end).total_seconds()) > 1:
                continue
            return True

        return False

    def __get_available_badge_names(self, refresh=False):
        """Return every global badge the authenticated user may select."""
        if refresh:
            self.available_badge_names = None
        if self.available_badge_names is not None:
            return self.available_badge_names

        available_badge_names = set()
        request = {
            "operationName": "AvailableBadges",
            "query": (
                "query AvailableBadges { currentUser { availableBadges { "
                "id setID version title description imageURL } } }"
            ),
            "variables": {},
        }
        try:
            response = self.gql.post_gql_request_raw("AvailableBadges", request)
            current_user = (response.get("data") or {}).get("currentUser") or {}
            badges = current_user.get("availableBadges")
            if not isinstance(badges, list):
                self.__log_drop_check(
                    "full Twitch badge inventory was unavailable",
                    level=logging.DEBUG,
                )
                return available_badge_names

            for badge in badges:
                if not isinstance(badge, dict):
                    continue
                title = str(badge.get("title") or "").strip().lower()
                if title:
                    available_badge_names.add(title)

            self.available_badge_names = available_badge_names

            self.__log_drop_check(
                "loaded " f"{len(self.available_badge_names)} earned Twitch badge names"
            )
            self.__log_drop_check_json(
                "earned Twitch badge names",
                sorted(self.available_badge_names),
                level=self.category_log_level,
                category_log=True,
            )
        except (RetryError, KeyError, TypeError, ValueError) as error:
            self.__log_drop_check(
                f"unable to load full Twitch badge inventory: {error}"
            )
            return available_badge_names
        return self.available_badge_names

    def get_earned_badge_names(self, refresh=False):
        """Return Twitch badge titles currently available to this account."""
        badge_names = self.__get_available_badge_names(refresh=refresh)
        return badge_names if self.available_badge_names is not None else None

    def __get_viewer_reward_drop_earned_names(self):
        """Return the casefolded names of "Rewards" (watch-to-earn-a-code)
        items this account has already earned.

        This covers Drops like Minecraft's cape promos that grant a
        redemption code rather than the item directly: once earned, Twitch
        can report the campaign's own top-level status as "EXPIRED" (a
        calendar/global status, not an account one) while dropCampaignsInProgress,
        gameEventDrops and completedRewardCampaigns from the regular
        Inventory query carry no record of it at all -- only this dedicated
        ViewerRewardDropInventory query's per-reward-group self.status /
        self.earnedReward reflect that the account actually finished it.
        """
        earned_names = set()
        try:
            response = self.gql.post_gql_request_raw(
                GQLOperations.ViewerRewardDropInventory["operationName"],
                copy.deepcopy(GQLOperations.ViewerRewardDropInventory),
            )
        except RetryError as error:
            self.__log_drop_check(
                f"unable to load viewer reward drop inventory: {error}",
                level=logging.DEBUG,
            )
            return earned_names
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            self.__log_drop_check(
                f"invalid viewer reward drop inventory response: {error}",
                level=logging.DEBUG,
            )
            return earned_names

        current_user = ((response or {}).get("data") or {}).get("currentUser") or {}
        campaigns = (current_user.get("inventory") or {}).get(
            "viewerRewardDropCampaignsInProgress"
        )
        for campaign in campaigns or []:
            if not isinstance(campaign, dict):
                continue
            for reward_group in campaign.get("rewardGroups", []) or []:
                if not isinstance(reward_group, dict):
                    continue
                self_edge = reward_group.get("self") or {}
                if not isinstance(self_edge, dict):
                    continue
                if self_edge.get("status") not in ("CLAIMABLE", "CLAIMED"):
                    continue
                earned_reward = self_edge.get("earnedReward")
                if not isinstance(earned_reward, dict):
                    continue
                reward_name = str(earned_reward.get("name") or "").strip()
                if reward_name:
                    earned_names.add(reward_name.casefold())

        self.__log_drop_check_json(
            "earned Rewards-campaign names",
            sorted(earned_names),
            level=self.category_log_level,
            category_log=True,
        )
        return earned_names

    def __configured_category_slug(self, category):
        category_name, _ = self.__split_category_streamer_selector(category)
        normalized_category = self.__normalize_category(category_name)
        return self.__slugify(normalized_category.replace("-", " "))

    def __category_slug(self, category):
        """The slug of the game a configured category names, as campaigns and
        streams are keyed: by the game's name. A category given by Twitch's
        directory slug can differ from it ('hunt-showdown' is 'Hunt: Showdown
        1896'), which resolve_category_game_slugs looks up beforehand."""
        slug = self.__configured_category_slug(category)
        return (getattr(self, "category_game_slugs", None) or {}).get(slug, slug)

    def resolve_category_game_slugs(self, categories) -> None:
        """Ask Twitch which game each configured category's slug belongs to,
        so the category is keyed by that game's name like its campaigns and
        streams. A slug Twitch has no game for (a game name, or an alias the
        Twitch Drops gist resolves) keeps its own. Answers are remembered. A
        failed request ends the lookup, and every category it left unresolved
        is tried again on the next call."""
        resolved = getattr(self, "category_game_slugs", None)
        if resolved is None:
            resolved = self.category_game_slugs = {}
        for category in categories or []:
            slug = self.__configured_category_slug(category)
            if not slug or slug in resolved:
                continue
            request = copy.deepcopy(GQLOperations.CategoryGame)
            request["variables"] = {"slug": slug}
            try:
                response = self.gql.post_gql_request_raw("CategoryGame", request)
            except RetryError as error:
                # Each failed request has already waited through its retries;
                # while Twitch is failing, the rest would only wait the same.
                # Unresolved categories keep their own slug until a reload.
                logger.debug(f"Error looking up the game of category '{slug}': {error}")
                break
            if not isinstance(response, dict) or response.get("errors"):
                continue
            data = response.get("data")
            if not isinstance(data, dict) or "game" not in data:
                continue
            game = data["game"]
            if game is None:
                resolved[slug] = slug
                continue
            game_name = (
                str(game.get("displayName") or game.get("name") or "").strip()
                if isinstance(game, dict)
                else ""
            )
            if not game_name:
                continue
            resolved[slug] = self.__slugify(game_name)
            if resolved[slug] != slug:
                self.__log_category(
                    f"Category '{slug}' is Twitch's '{game_name}'",
                    extra={"emoji": ":mag:"},
                )

    def get_game_name_slug(self, game_name: str) -> str:
        """Slugify a stream's raw game display name, matching the slugging
        campaign discovery uses internally (distinct from get_category_slugs,
        which additionally normalizes user-typed config category strings).
        """
        return self.__slugify(game_name or "")

    def get_category_slugs(self, categories: List[str]) -> set[str]:
        """Slugify a configured category list the same way category discovery
        does internally. Lets callers (e.g. wildcard category discovery)
        exclude the user's preferred categories without duplicating the
        normalization logic.
        """
        return {
            slug
            for category in categories or []
            if (slug := self.__category_slug(category))
        }

    def get_drops_inventory(self) -> dict:
        """Fetch the authenticated account's drops inventory.

        Exposed publicly (unlike __get_inventory) so a caller that needs it
        for both filter_categories_with_active_drops and
        get_wildcard_categories_with_active_drops in the same discovery pass
        can fetch it once and pass it to both via their `inventory`
        parameter, instead of each one fetching it separately.
        """
        return self.__get_inventory()

    @staticmethod
    def drops_inventory_loaded(inventory) -> bool:
        """Whether an inventory from get_drops_inventory() actually loaded.

        __get_inventory returns {} when the request or its parsing fails, and
        category discovery skips (returning no categories) in that case.
        """
        return isinstance(inventory, dict) and inventory != {}

    @staticmethod
    def drops_inventory_completions_state(inventory) -> str:
        """Classify an inventory's completedRewardCampaigns field.

        "unavailable": the inventory itself did not load.
        "loaded": a list, possibly empty (an account with no completions
        gets [] rather than null).
        "errored": present but not a list; __get_inventory nulls the field
        when Twitch reports an error covering a list it did not deliver, or
        a delivered list whose entries all failed to null.
        "missing": the inventory loaded without a list and without an error
        for it. __get_inventory removes an error-free null as well, so this
        also covers a response that no longer carries the field (for example
        after a schema change) rather than a transient failure.
        """
        if not Twitch.drops_inventory_loaded(inventory):
            return "unavailable"
        if "completedRewardCampaigns" not in inventory:
            return "missing"
        if isinstance(inventory.get("completedRewardCampaigns"), list):
            return "loaded"
        return "errored"

    @staticmethod
    def drops_inventory_completions_loaded(inventory) -> bool:
        """Whether an inventory carries a usable completedRewardCampaigns list.

        A partial Inventory response passes drops_inventory_loaded with the
        field errored to null. Errors within individual entries can leave
        usable completion IDs even without signature metadata.
        """
        return Twitch.drops_inventory_completions_state(inventory) == "loaded"

    def completed_badge_campaign_signatures(self, inventory: dict) -> set:
        """Build (game_slug, campaign_name, ends_at_epoch) signatures for
        campaigns the authenticated account has already completed.

        Twitch's AvailableBadges query omits already-claimed Drop-campaign
        chat badges entirely, so badge-name matching alone can never
        recognize those campaigns as owned. completedRewardCampaigns in the
        authenticated inventory is available to every user (unlike the
        opt-in analytics history __fallback_reward_was_captured relies on)
        and carries the real game name, campaign name and end time, so it
        can be joined against DropBadgeCatalog's scraped campaign records by
        those human-readable fields instead of by ID (the scraper's
        campaign "id" is a locally computed hash, not Twitch's real
        campaign ID, and can never match self.completed_drop_campaigns).

        Entries with errored metadata still yield a signature when they can:
        from an earlier full read of the same campaign ID, or with an
        errored game as a wildcard (see completed_signature_matches).
        Otherwise, an entry missing its name or end time is not matched.
        """
        with _completed_badge_signature_lock(self):
            known_signatures_by_id = dict(
                getattr(self, "completed_badge_campaign_signatures_by_id", None) or {}
            )
        return self.__completed_badge_campaign_evidence(
            inventory, known_signatures_by_id
        )[0]

    @staticmethod
    def __completed_record_campaign(completed_record):
        campaign = completed_record.get("campaign")
        if not isinstance(campaign, dict):
            campaign = completed_record
        campaign_id = campaign.get("id")
        if campaign_id in [None, ""] and isinstance(campaign.get("campaign"), dict):
            campaign_id = campaign["campaign"].get("id")
        return campaign, None if campaign_id in [None, ""] else str(campaign_id)

    def __campaign_signature_fields(self, campaign):
        """(game_slug, campaign_name, ends_at_epoch); blank fields are "" or None."""
        game = campaign.get("game")
        game_name = ""
        if isinstance(game, dict):
            game_name = str(game.get("displayName") or game.get("name") or "")
        game_slug = self.__slugify(game_name.strip()) if game_name.strip() else ""
        campaign_name = str(campaign.get("name") or "").strip().casefold()
        ends_at = self.__parse_twitch_datetime(
            campaign.get("endAt") or campaign.get("endsAt")
        )
        ends_at_epoch = (
            None
            if ends_at is None
            else ends_at.replace(tzinfo=timezone.utc).timestamp()
        )
        return game_slug, campaign_name, ends_at_epoch

    def __campaign_full_signature(self, campaign):
        """The campaign's signature when all three fields are known, else None."""
        game_slug, campaign_name, ends_at_epoch = self.__campaign_signature_fields(
            campaign
        )
        if game_slug and campaign_name and ends_at_epoch is not None:
            return game_slug, campaign_name, ends_at_epoch
        return None

    def __completed_badge_campaign_evidence(self, inventory, known_signatures_by_id):
        """Return (signatures, full_signatures, signatures_by_id, unsignable).

        signatures is everything usable for matching this read, including
        partial (wildcard) signatures. full_signatures holds only entries
        with all three fields, the only ones safe to keep permanently: a
        wildcard from a transient error would otherwise keep suppressing
        unrelated same-named campaigns after the error clears.
        unsignable counts entries that may belong to an active campaign but
        carry too little metadata to match it.
        """
        signatures = set()
        full_signatures = set()
        signatures_by_id = {}
        unsignable = 0
        if not isinstance(inventory, dict):
            return signatures, full_signatures, signatures_by_id, unsignable

        now_epoch = datetime.now(timezone.utc).timestamp()
        for completed_record in inventory.get("completedRewardCampaigns", []) or []:
            if not isinstance(completed_record, dict):
                unsignable += 1
                continue
            campaign, campaign_id = self.__completed_record_campaign(completed_record)
            game_slug, campaign_name, ends_at_epoch = self.__campaign_signature_fields(
                campaign
            )

            if game_slug and campaign_name and ends_at_epoch is not None:
                signature = (game_slug, campaign_name, ends_at_epoch)
                signatures.add(signature)
                full_signatures.add(signature)
                if campaign_id is not None:
                    signatures_by_id[campaign_id] = signature
                continue
            if campaign_id is not None and campaign_id in known_signatures_by_id:
                signatures.add(known_signatures_by_id[campaign_id])
                continue
            if ends_at_epoch is None:
                # The end time is what tells reruns of a same-named campaign
                # apart, so it is never a wildcard.
                unsignable += 1
                continue
            if ends_at_epoch <= now_epoch:
                # Already over: it cannot match an active campaign.
                continue
            if campaign_name:
                # The game alone is too broad: a game can run several
                # campaigns ending together, such as a restricted and an
                # all-channel one, and only one of them may be complete.
                signatures.add((game_slug or None, campaign_name, ends_at_epoch))
                continue
            unsignable += 1

        return signatures, full_signatures, signatures_by_id, unsignable

    def __record_completed_badge_campaigns(self, inventory):
        """Add a freshly read inventory's completions to the signature cache.

        __get_inventory is the only writer, so inventory sync, badge checks
        and category discovery all record the completions they observe while
        consumers only read. The cache only grows: a partial response that
        omits an entry must not erase it. The parsing
        runs outside the lock; merging is a union, so concurrent writers
        cannot lose each other's results.
        """
        if not self.drops_inventory_completions_loaded(inventory):
            return
        with _completed_badge_signature_lock(self):
            known_signatures_by_id = dict(
                getattr(self, "completed_badge_campaign_signatures_by_id", None) or {}
            )
        (
            _,
            full_signatures,
            signatures_by_id,
            unsignable,
        ) = self.__completed_badge_campaign_evidence(inventory, known_signatures_by_id)
        with _completed_badge_signature_lock(self):
            cached = getattr(self, "completed_badge_campaign_signature_cache", None)
            self.completed_badge_campaign_signature_cache = (
                cached or set()
            ) | full_signatures
            stored_signatures_by_id = getattr(
                self, "completed_badge_campaign_signatures_by_id", None
            )
            if stored_signatures_by_id is None:
                self.completed_badge_campaign_signatures_by_id = signatures_by_id
            else:
                stored_signatures_by_id.update(signatures_by_id)
            # Highest count warned about in the current streak. An old entry
            # without an end time stays unsignable forever, so the same count
            # never warns twice; a read with none ends the streak so a later
            # failure warns again. Warnings are at most hourly, so entries
            # that fail on alternate reads cannot warn on every read.
            previous_unsignable = getattr(
                self, "completed_badge_campaign_unsignable_count", 0
            )
            now = time.monotonic()
            warned_at = getattr(
                self, "completed_badge_campaign_unsignable_warned_at", None
            )
            warn = unsignable > previous_unsignable and (
                warned_at is None
                or now - warned_at >= COMPLETED_BADGE_UNSIGNABLE_WARNING_SECONDS
            )
            if warn:
                self.completed_badge_campaign_unsignable_count = unsignable
                self.completed_badge_campaign_unsignable_warned_at = now
            elif unsignable == 0:
                self.completed_badge_campaign_unsignable_count = 0
        if warn:
            logger.warning(
                f"{unsignable} completed Drop campaign(s) in the inventory lack "
                "the campaign name or end time needed to recognize them; they "
                "may be mined again until Twitch returns them in full",
                extra={"emoji": ":warning:", "category_log": True},
            )
        elif unsignable:
            self.__log_drop_check(
                f"{unsignable} completed Drop campaign(s) in the inventory "
                "cannot be recognized",
                level=logging.DEBUG,
            )

    def completed_badge_campaign_signatures_or_cached(self, inventory):
        """Signatures of every completed campaign known for this inventory.

        Read-only: __get_inventory already recorded the inventory's
        completions. A loaded inventory returns the cache plus its own
        signatures (partial ones included). An inventory without the field
        at all ("missing") returns the cache, or an empty set before any
        load, so a response shape that will not recover on its own cannot
        stop badge and gist discovery indefinitely. A failed load or an
        errored field returns the cache as it is, or None before any load
        succeeded, so no consumer mistakes a failed load for "no campaign
        completed".
        """
        state = self.drops_inventory_completions_state(inventory)
        with _completed_badge_signature_lock(self):
            cached = getattr(self, "completed_badge_campaign_signature_cache", None)
            cached = None if cached is None else set(cached)
        if state == "loaded":
            return (cached or set()) | self.completed_badge_campaign_signatures(
                inventory
            )
        if state == "missing":
            return cached or set()
        return cached

    def __campaign_matches_completed_signature(
        self, game_name, campaign_name, ends_at, completed_campaign_signatures
    ):
        """Match an externally sourced campaign against completed_badge_campaign_signatures.

        Joins on (game_slug, campaign_name, ends_at) the same way
        DropBadgeCatalog._matches_completed_campaign does, since both draw
        their campaign records from the same externally scraped catalog and
        neither's campaign "id" is Twitch's real campaign ID.
        """
        if ends_at is None or not completed_campaign_signatures:
            return False
        game_slug = self.__slugify(game_name)
        campaign_name = str(campaign_name or "").strip().casefold()
        if not game_slug or not campaign_name:
            return False

        return completed_signature_matches(
            completed_campaign_signatures,
            game_slug,
            campaign_name,
            ends_at.replace(tzinfo=timezone.utc).timestamp(),
        )

    def __merge_fallback_deadlines(
        self, active_deadlines, fallback_deadlines, twitch_evaluated_slugs
    ):
        """Merge gist deadlines into Twitch's and return the ones merged.

        A game Twitch evaluated only accepts a gist deadline when the fallback
        filtered that game's gist campaigns against the campaigns Twitch
        reported, so the deadline comes from a campaign Twitch did not expose.
        """
        filtered_slugs = (
            getattr(self, "twitchdrops_app_campaign_filtered_slugs", None) or set()
        )
        merged = {}
        for game_slug, deadline in fallback_deadlines.items():
            if game_slug in twitch_evaluated_slugs:
                if game_slug not in filtered_slugs:
                    continue
                current = active_deadlines.get(game_slug)
                if current is not None and current <= deadline:
                    continue
            active_deadlines[game_slug] = deadline
            merged[game_slug] = deadline
        return merged

    def filter_categories_with_active_drops(
        self,
        categories: List[str],
        order="ORDER",
        drops_enabled: bool = True,
        inventory: dict | None = None,
    ) -> List[str]:
        # Requested categories this call could not evaluate (see below); the
        # caller keeps their streamers instead of treating them as stale.
        self.unevaluated_category_slugs = set()
        if not categories:
            return []
        if drops_enabled is False:
            # No campaign is ever evaluated: an opened reward window has
            # nothing to wait for.
            self.watch_reward_opening_unevaluated = False
            return categories

        category_slug = self.__category_slug

        if inventory is None:
            inventory = self.__get_inventory()
        if not self.drops_inventory_loaded(inventory):
            logger.warning(
                "Unable to load drops inventory; skipping category stream discovery",
                extra={"emoji": ":warning:"},
            )
            return []

        requested_category_slugs = {
            slug for category in categories if (slug := category_slug(category))
        }
        (
            active_category_deadlines,
            twitch_category_slugs,
        ) = self.__active_drop_category_slugs_from_campaigns(
            inventory,
            requested_category_slugs,
        )
        twitch_lookup_failed = self.campaign_lookup_unavailable
        twitch_evaluated_category_slugs = twitch_category_slugs.copy()
        fallback_deadlines = self.__twitchdrops_app_fallback(
            categories,
            twitch_category_slugs,
            inventory,
        )
        # The external campaign index fills gaps when Twitch does not expose a
        # configured game at all.  Once Twitch has evaluated a game, its
        # authenticated inventory is authoritative for the campaigns it
        # reported: merging an external deadline for one of those can resurrect
        # a campaign that this account has already completed.
        self.__merge_fallback_deadlines(
            active_category_deadlines,
            fallback_deadlines,
            twitch_evaluated_category_slugs,
        )
        if twitch_lookup_failed:
            # An empty result after a failed drops dashboard request means the
            # campaigns were never evaluated, not that none is open. Raise
            # before touching the cached deadlines so the caller keeps its
            # streamers.
            if active_category_deadlines == {}:
                raise CategoryLookupFailedException(
                    "drop campaign lookup failed: Twitch drops dashboard unavailable"
                )
            # A secondary source (Helix, advertised campaigns, the external
            # catalog) vouched for some requested categories; the rest were
            # never evaluated and must not be reported as "no campaign".
            self.unevaluated_category_slugs = self.__with_catalog_game_slugs(
                {
                    slug
                    for slug in requested_category_slugs
                    if slug not in active_category_deadlines
                }
            )
        # Merge, don't replace: the wildcard pass owns the full-catalog
        # deadline dict and is skipped whenever this preferred pass finds a
        # live channel, so replacing here would wipe every wildcard deadline
        # and the drop pick would flip between real deadlines and "no known
        # deadline" as the passes alternate. Preserve wildcard entries this
        # evaluation didn't cover, prune expired ones, and let the fresh
        # evaluation win for games it did cover. A requested slug absent from
        # active_category_deadlines was covered by this pass and found to
        # have no active campaign, so it must not be preserved even though
        # it's also absent -- otherwise a campaign that just ended keeps its
        # old deadline until that timestamp elapses on its own.
        now = utc_now()
        preserved_deadlines = {
            game_slug: deadline
            for game_slug, deadline in (
                getattr(self, "category_campaign_deadlines", None) or {}
            ).items()
            if deadline > now
            and game_slug not in active_category_deadlines
            and (
                game_slug not in requested_category_slugs
                or game_slug in self.unevaluated_category_slugs
            )
        }
        preserved_deadlines.update(active_category_deadlines)
        self.category_campaign_deadlines = preserved_deadlines
        if active_category_deadlines == {}:
            for requested_slug in requested_category_slugs:
                self.__replace_category_campaign_eligibility(requested_slug, {})
            self.__log_category(
                "No active incomplete drop campaigns found for category discovery",
                extra={"emoji": ":sleeping:"},
            )
            return []

        filtered_categories = []
        for category in categories:
            requested_slug = category_slug(category)
            if requested_slug == "":
                continue
            if requested_slug in active_category_deadlines:
                filtered_categories.append(category)
            elif requested_slug in self.unevaluated_category_slugs:
                self.__log_category(
                    f"Category '{category}' was not evaluated: drop campaign lookup failed",
                    extra={"emoji": ":warning:"},
                )
            else:
                self.__replace_category_campaign_eligibility(requested_slug, {})
                self.__log_category(
                    f"Skip category '{category}' because no active incomplete campaign matches it",
                    extra={"emoji": ":no_entry:"},
                )

        order_name = getattr(order, "value", str(order)).upper().strip()
        if "." in order_name:
            order_name = order_name.split(".")[-1]
        if order_name == "EXPIRATION":
            filtered_categories.sort(
                key=lambda category: active_category_deadlines.get(
                    category_slug(category), datetime.max
                )
            )

        return filtered_categories

    def __without_badge_skipped_drops(self, view: dict) -> dict:
        """A quest's category view less the drops the campaign sync takes
        out with the badge catalog (__drop_badge_skip_reason: a badge the
        account owns, or one not earned by watching), judged on the entities
        the sync builds, with the view's category as their game. Like the
        sync, a drop's other categories are looked up in the catalog too
        (see __drop_badge_games), so a badge listed under any category the
        drop counts in takes it out of every view. Reads only the cached
        badge inventory and catalog, never Twitch."""
        entity = Campaign(view)
        return {
            **view,
            "timeBasedDrops": [
                drop
                for drop, drop_entity in zip(view["timeBasedDrops"], entity.drops)
                if self.__drop_badge_skip_reason(entity, drop_entity) is None
            ],
        }

    def __quest_watchable_in(self, stored, slug: str) -> bool:
        """Whether a stored quest record still has something to watch for in
        the game `slug`: an unfinished drop that counts in that category,
        has started and has time left. The evaluation's own rule (quest
        drops carry a "self" built from the group's progress, so the
        inventory sets it takes don't apply). With the badge catalog on, a
        drop the campaign sync takes out (a badge the account owns, or one
        not earned by watching, see __drop_badge_skip_reason) doesn't count
        either. Only the cached badge inventory is read, so before it has
        been read an owned badge isn't recognised and its drop still
        counts. A malformed record doesn't count."""
        if not isinstance(stored, dict):
            return False
        try:
            views = reward_category_views(stored, {slug}, self.__slugify)
            if getattr(self, "drop_badge_rewards", None):
                views = [self.__without_badge_skipped_drops(view) for view in views]
            return any(
                self.__active_incomplete_drop_deadline(
                    view, set(), set(), set(), log_status=False
                )
                is not None
                for view in views
            )
        except (AttributeError, KeyError, TypeError, ValueError):
            return False

    def __quest_category_slugs(self) -> set:
        """The games of active_drop_campaigns that list a stored quest (a
        reward campaign earned by watching, see watch_reward_campaigns), as
        the latest evaluation left them, where that quest still has
        something to watch for: one of its own drops counting in that game
        is unfinished and has time left, and isn't a badge reward the badge
        catalog filter skips (owned, or not earned by watching). Being
        listed is not enough: when the drops dashboard is unavailable the
        evaluation puts back last cycle's campaigns that no source reported,
        a quest finished since included, and the game's deadline may come
        from one of its Drop campaigns rather than the quest. The quest
        records are copied under watch_reward_lock, held only for that
        copy."""
        with _watch_reward_lock(self):
            quests = {
                str(key): copy.deepcopy(record)
                for key, record in self.__watch_reward_campaigns().items()
            }
        if not quests:
            return set()
        slugs = set()
        for slug, campaigns in (
            getattr(self, "active_drop_campaigns", None) or {}
        ).items():
            listed_ids = {
                str(campaign.get("id"))
                for campaign in campaigns or ()
                if isinstance(campaign, dict)
            }
            if any(
                self.__quest_watchable_in(quests[quest_id], slug)
                for quest_id in listed_ids
                if quest_id in quests
            ):
                slugs.add(slug)
        return slugs

    def get_wildcard_categories_with_active_drops(
        self,
        exclude_category_slugs: set | None = None,
        drops_enabled: bool = True,
        limit: int | None = None,
        pinned_category_slugs: set | None = None,
        pin_active: bool = True,
        inventory: dict | None = None,
        refresh_external_catalog: bool = True,
        tracked_category_slugs: set | None = None,
        quests_only: bool = False,
    ) -> List[str]:
        """Return game slugs with an active incomplete drop campaign,
        unfiltered by any configured category list. Used by the
        wildcard-categories fallback once the preferred category list has no
        eligible categories left this cycle.

        `quests_only` (MINE_CONFIG["wildcard_quests"] with
        wildcard_categories off): evaluate and record deadlines exactly as
        without it, but return only the games in which the evaluation found
        a stored quest (a reward campaign earned by watching) that still has
        something to watch for there: one of the quest's own drops counting
        in that game is unfinished and has time left. A game with only Drop
        campaigns is left out; one with such a quest and a Drop campaign is
        kept. A quest that is merely listed is not enough, since the game's
        deadline may come from its Drop campaign and a dashboard outage puts
        back last cycle's campaigns, a quest finished since included (see
        __quest_category_slugs). Pinned games that run no such quest are
        left out too.

        pinned_category_slugs (when pin_active is True) are kept regardless
        of the expiration sort/limit as long as they're still eligible --
        limit only throttles how many *new* slugs get added, so the returned
        count can exceed `limit` while pinned campaigns remain open. This is
        intentional: it exists to avoid retiring/re-picking an already
        watched wildcard streamer just because a closer-to-expiring campaign
        bumped its category out of the top-N on a re-sort.

        `inventory`: pass the already-fetched inventory (e.g. from
        get_drops_inventory()) when a caller is also calling
        filter_categories_with_active_drops in the same discovery pass, so
        the inventory GraphQL request isn't made twice in one cycle.

        `refresh_external_catalog`: set False only when the preferred-category
        pass already loaded the complete external catalog in this discovery
        cycle. The cached deadlines then avoid downloading/parsing it twice.

        `tracked_category_slugs`: the categories the tracked wildcard streamers
        were discovered under. Together with pinned_category_slugs (their
        streams' current games) they are the games whose evaluation matters
        for retirement, so when this pass's Twitch lookup failed, those no
        source vouched for are reported as not evaluated.
        """
        # The preferred pass that ran just before may have left categories it
        # could not evaluate; their kept deadlines must survive this pass too.
        preferred_unevaluated_slugs = set(self.unevaluated_category_slugs)
        self.unevaluated_category_slugs = set()
        if drops_enabled is False:
            self.watch_reward_opening_unevaluated = False
            return []

        if inventory is None:
            inventory = self.__get_inventory()
        if not self.drops_inventory_loaded(inventory):
            logger.warning(
                "Unable to load drops inventory; skipping wildcard category discovery",
                extra={"emoji": ":warning:"},
            )
            return []

        # No requested_category_slugs filter (None): evaluate every campaign
        # Twitch exposes rather than only the configured category list. Twitch's
        # account-scoped responses can still omit public campaigns, so merge the
        # full external catalog below while keeping every Twitch-observed game
        # authoritative for completion and eligibility.
        (
            active_category_deadlines,
            twitch_category_slugs,
        ) = self.__active_drop_category_slugs_from_campaigns(inventory, None)
        twitch_lookup_failed = self.campaign_lookup_unavailable
        twitch_candidate_count = len(active_category_deadlines)
        twitch_evaluated_category_slugs = twitch_category_slugs.copy()
        if refresh_external_catalog or not getattr(
            self, "twitchdrops_app_catalog_complete", False
        ):
            # __twitchdrops_app_fallback mutates twitch_category_slugs in place
            # (it records every front-page match, not just Twitch-authoritative
            # ones), so external_additions below must be filtered against the
            # snapshot taken before this call -- otherwise every external
            # candidate the fallback just found would also appear to already be
            # "Twitch category slugs" and get excluded, silently zeroing out
            # wildcard's external additions every cycle.
            fallback_deadlines = self.__twitchdrops_app_fallback(
                None, twitch_category_slugs, inventory
            )
        else:
            fallback_deadlines = dict(getattr(self, "twitchdrops_app_deadlines", {}))
        external_additions = self.__merge_fallback_deadlines(
            active_category_deadlines,
            fallback_deadlines,
            twitch_evaluated_category_slugs,
        )
        preserved_deadlines = {}
        if twitch_lookup_failed:
            # Same rule as filter_categories_with_active_drops: nothing found
            # after a failed dashboard request is "not evaluated", not "gone".
            if active_category_deadlines == {}:
                raise CategoryLookupFailedException(
                    "drop campaign lookup failed: Twitch drops dashboard unavailable"
                )
            # The full catalog cannot be enumerated, but the games of the
            # tracked wildcard streamers can: those no source vouched for were
            # never evaluated, so keep their deadlines and report them.
            self.unevaluated_category_slugs = {
                slug
                for slug in set(pinned_category_slugs or ())
                | set(tracked_category_slugs or ())
                if slug not in active_category_deadlines
            }
            now = utc_now()
            unevaluated_slugs = (
                self.unevaluated_category_slugs | preferred_unevaluated_slugs
            )
            preserved_deadlines = {
                slug: deadline
                for slug, deadline in (
                    getattr(self, "category_campaign_deadlines", None) or {}
                ).items()
                if slug in unevaluated_slugs and deadline > now
            }
        # Replace, not merge: this call always evaluates every open campaign
        # unfiltered, so it's already a superset of whatever the preferred-
        # category pass could have found this cycle (which ran first and, by
        # the time wildcard discovery triggers, found nothing -- eligible
        # preferred categories are exactly what makes wildcard discovery not
        # trigger). A merge would let a closed campaign's deadline linger
        # forever when `categories` is empty and this is the only per-cycle
        # source -- category_campaign_deadlines would otherwise never shrink.
        self.category_campaign_deadlines = {
            **preserved_deadlines,
            **active_category_deadlines,
        }

        exclude = exclude_category_slugs or set()
        eligible = {
            slug: deadline
            for slug, deadline in active_category_deadlines.items()
            if slug not in exclude
        }
        if quests_only:
            quest_slugs = self.__quest_category_slugs()
            eligible = {
                slug: deadline
                for slug, deadline in eligible.items()
                if slug in quest_slugs
            }
        pinned = (pinned_category_slugs or set()) if pin_active else set()

        still_pinned = [slug for slug in pinned if slug in eligible]
        remaining = sorted(
            (slug for slug in eligible if slug not in still_pinned),
            key=lambda slug: eligible[slug],
        )
        if limit is not None:
            room = max(limit - len(still_pinned), 0)
            remaining = remaining[:room]

        ranked = sorted(eligible, key=lambda slug: eligible[slug])

        def describe_deadline(slug):
            deadline = eligible[slug]
            if deadline == datetime.max:
                return f"{slug} (no known deadline)"
            minutes_left = max((deadline - utc_now()).total_seconds() / 60, 0)
            return f"{slug} ({minutes_left:.0f}m)"

        top_candidates = ", ".join(describe_deadline(slug) for slug in ranked[:5])
        self.__log_category(
            "Wildcard candidate catalog"
            + (
                f" (quests only, {len(eligible)} quest categories): "
                if quests_only
                else ": "
            )
            + f"{twitch_candidate_count} Twitch, "
            f"{len(external_additions)} external additions, "
            f"{len(set(active_category_deadlines).intersection(exclude))} "
            "configured exclusions; top by expiration: "
            f"{top_candidates or 'none'}",
            extra={"emoji": ":mag:"},
        )

        return still_pinned + remaining

    def __describe_campaigns(self, campaigns):
        labels = []
        for campaign in campaigns or []:
            game_name = None
            if getattr(campaign, "game", None) not in [None, {}]:
                game_name = campaign.game.get("displayName") or campaign.game.get(
                    "name"
                )

            if game_name and campaign.name:
                labels.append(f"{game_name} drop campaign '{campaign.name}'")
            elif campaign.name:
                labels.append(f"drop campaign '{campaign.name}'")
            elif game_name:
                labels.append(f"{game_name} drop campaign")

        seen = set()
        unique_labels = []
        for label in labels:
            if label not in seen:
                seen.add(label)
                unique_labels.append(label)

        return ", ".join(unique_labels)

    def __campaign_names_from_ids(self, campaign_ids, game_slug):
        """Resolve campaign names for `stream.campaigns_ids` before the
        slower sync_campaigns background pass has enriched
        `stream.campaigns` with full Campaign objects. Falls back through
        every source `__get_campaign_ids_from_streamer` can have populated:
        per-channel advertised campaigns, the gist fallback, and Twitch's own
        authoritative (native) campaign data -- in that order, since IDs can
        come from any of them.
        """
        names = {}
        remaining = {str(campaign_id) for campaign_id in campaign_ids or []}
        if not remaining:
            return []

        for campaign_id in list(remaining):
            campaign = self.advertised_drop_campaigns.get(campaign_id)
            if isinstance(campaign, dict) and campaign.get("name"):
                names[campaign_id] = campaign["name"]
                remaining.discard(campaign_id)

        if remaining:
            for source in (
                self.twitchdrops_app_campaigns.get(game_slug, []),
                self.active_drop_campaigns.get(game_slug, []),
            ):
                if not remaining:
                    break
                for campaign in source or []:
                    if not isinstance(campaign, dict):
                        continue
                    campaign_id = str(campaign.get("id") or "")
                    if campaign_id in remaining and campaign.get("name"):
                        names[campaign_id] = campaign["name"]
                        remaining.discard(campaign_id)

        return [names[campaign_id] for campaign_id in names]

    def __campaign_signature(self, campaigns):
        campaign_ids = [
            campaign.id for campaign in campaigns or [] if getattr(campaign, "id", None)
        ]
        return "|".join(sorted(campaign_ids))

    def __watch_signature(self, streamer):
        game_label = self.__stream_game_label(streamer.stream)
        return "|".join(
            [
                str(streamer.username or ""),
                str(game_label or ""),
            ]
        )

    def __stream_game_label(self, stream):
        if getattr(stream, "game", None) in [None, {}]:
            return "Unknown"
        return stream.game.get("displayName") or stream.game.get("name") or "Unknown"

    def __campaign_matches_stream(self, campaign, stream) -> bool:
        campaign_game = getattr(campaign, "game", None) or {}
        stream_game = getattr(stream, "game", None) or {}
        campaign_game_id = str(campaign_game.get("id") or "")
        stream_game_id = str(stream_game.get("id") or "")
        if campaign_game_id and stream_game_id:
            return campaign_game_id == stream_game_id
        campaign_game_name = campaign_game.get("displayName") or campaign_game.get(
            "name"
        )
        stream_game_name = stream_game.get("displayName") or stream_game.get("name")
        return self.__slugify(campaign_game_name or "") == self.__slugify(
            stream_game_name or ""
        )

    def __campaign_for_stream(self, campaign, stream):
        """The campaign as this stream earns it, or None when it is not for
        the stream's game. A watch-earned reward campaign counts in several
        categories: the stream gets the part that counts in its own, less
        the drops on a lane that isn't the one selected now (see
        RewardCampaign.lane_drop_selected). That is decided on every pass
        from the lanes last read, and the campaign itself keeps those
        drops, so a lane picked again is watched for from the next pass."""
        if getattr(campaign, "reward_categories", None):
            stream_game = getattr(stream, "game", None) or {}
            category = campaign.reward_category_for(
                stream_game.get("id"),
                self.__slugify(
                    stream_game.get("displayName") or stream_game.get("name") or ""
                ),
                self.__slugify,
            )
            if category is None:
                return None
            return campaign.in_reward_category(category).without_unselected_lanes(
                getattr(self, "reward_track_selections", None)
            )
        return campaign if self.__campaign_matches_stream(campaign, stream) else None

    def __quest_participates(self, campaign_id, streamer) -> bool:
        """Whether the streamer's channel takes part in the campaign: always
        for anything but a quest tied to one game (#563). For one, its tray
        listed the quest within QUEST_TRAY_LISTED_FRESH_SECONDS, or, for a
        channel watched for Drops now (see __watched_for_drops), its tray
        listed it last and no fresh read said otherwise (see
        QuestParticipation.eligible)."""
        if not self.__game_tied_quest(campaign_id):
            return True
        return self.__quest_participation().eligible(
            getattr(streamer, "channel_id", None),
            campaign_id,
            current=self.__watched_for_drops(getattr(streamer, "username", None)),
        )

    def __watched_for_drops(self, login) -> bool:
        """Whether the channel known by login is one already watched for
        Drops: one the last minute-watcher cycle gave the Drops slot (or
        shared it with), whatever its source (STREAMERS, FOLLOWERS,
        CATEGORIES, BADGES, WILDCARD; see drops_slot_streamers, set by
        MinuteWatchedSelector.select), or the remembered Drops pick. Such a
        channel keeps a game-tied quest (#563) whose tray listed it last
        while a re-read fails (see QuestParticipation.eligible)."""
        login = str(login or "").strip().lower()
        if not login:
            return False
        watched = set(getattr(self, "drops_slot_streamers", None) or ())
        pick = getattr(self, "last_drop_pick_streamer", None)
        if pick:
            watched.add(pick)
        return login in {str(name).strip().lower() for name in watched}

    def __eligibility_rests_on_absent_quests(self, campaign_ids, game_slug, streamer):
        """Whether a channel's positive eligibility in a category rests only
        on quests tied to one game that the channel does not take part in
        (see __quest_participates), so that it is no reason to watch it.

        The campaigns it rests on are campaign_ids, those the channel's last
        check counted, or, before any check, the last evaluation's
        campaigns for game_slug. One completed or named closed counts for
        nothing, as in __eligibility_waits_for_lanes; any other campaign (a
        Drop campaign, a sitewide quest, a game-tied quest the channel takes
        part in) keeps the count. Decided from the trays read so far each
        time the channel is judged: a fresh read that leaves the quest out
        drops the channel before its next check or discovery pass."""
        if campaign_ids:
            counted = {str(campaign_id) for campaign_id in campaign_ids}
        else:
            counted = {
                str(campaign.get("id"))
                for campaign in (
                    (getattr(self, "active_drop_campaigns", None) or {}).get(game_slug)
                    or []
                )
                if isinstance(campaign, dict) and campaign.get("id") not in [None, ""]
            }
        completed = getattr(self, "completed_drop_campaigns", None) or set()
        absent = False
        for campaign_id in counted:
            if campaign_id in completed or self.__quest_named_closed(campaign_id):
                continue
            if self.__quest_participates(campaign_id, streamer):
                return False
            absent = True
        return absent

    def __category_drops_condition(self, streamer):
        if streamer.settings.claim_drops is not True or streamer.is_online is not True:
            return False

        game_name = streamer.stream.game_name()
        if not game_name:
            return False

        game_slug = self.__slugify(game_name)
        campaign_ids = set(getattr(streamer.stream, "campaigns_ids", []) or [])
        if campaign_ids and all(
            campaign_id in self.completed_drop_campaigns
            # Twitch ended it: the channel's last check, which counted it,
            # is no reason to keep watching (see __quest_named_closed).
            or self.__quest_named_closed(campaign_id)
            for campaign_id in campaign_ids
        ):
            return False
        eligibility_slug = game_slug
        eligibility = self.category_campaign_eligibility.get(
            (game_slug, streamer.username)
        )
        if eligibility is None and StreamerSource.BADGES in discovery_sources(streamer):
            eligibility_slug = "special-events"
            eligibility = self.category_campaign_eligibility.get(
                ("special-events", streamer.username)
            )
        if eligibility is not None:
            eligible_campaigns, _ = eligibility
            if eligible_campaigns > 0:
                closing = (
                    {str(c) for c in campaign_ids if self.__quest_named_closed(c)}
                    if campaign_ids
                    else self.__closed_quests_counting_in(eligibility_slug)
                )
                stream = streamer.stream
                requested = getattr(stream, "closed_quest_refresh_ids", None)
                requested = requested or frozenset()
                if not closing <= requested:
                    # The count may include a quest a listing has named as
                    # closed since: the channel's last check counted it with
                    # other campaigns, or discovery counted the category's
                    # campaigns with no check since. Only a channel check
                    # can say what is left to earn there (it leaves the
                    # quest out), so the minute watcher's next online check
                    # makes one now, not at the end of the usual wait. The
                    # count stands until it answers: a failed check is no
                    # verdict, here as for any other campaign.
                    #
                    # Asked for once per closed quest on this broadcast, not
                    # on every evaluation: a failed check keeps the quest's
                    # ID, and a check that answers can leave a count that
                    # still includes it, so asking each time would fetch
                    # stream info every cycle. Later checks come on the
                    # usual staleness window. Stream.update clears the
                    # record for a new broadcast. Two threads that race
                    # here at most ask twice.
                    stream.closed_quest_refresh_ids = frozenset(requested | closing)
                    request_refresh = getattr(stream, "request_refresh", None)
                    if callable(request_refresh):
                        request_refresh()
                if self.__eligibility_waits_for_lanes(
                    campaign_ids, eligibility_slug, streamer.stream
                ):
                    # Counted only for quests whose lane is no longer the
                    # one selected (see __eligibility_waits_for_lanes).
                    return False
                if self.__eligibility_rests_on_absent_quests(
                    campaign_ids, eligibility_slug, streamer
                ):
                    # Counted only for game-tied quests this channel's tray
                    # does not list (#563).
                    return False
            return eligible_campaigns > 0

        # A refresh can prove that a previously selected category has no
        # incomplete campaigns. Keep that negative result authoritative rather
        # than falling back to the unfiltered campaign catalog and resurrecting
        # a fully collected campaign.
        if game_slug in getattr(self, "evaluated_category_campaigns", set()):
            return False

        # Badge-campaign streamers are excluded: their eligibility is resolved
        # through the special-events entry above, not the game's category
        # catalog, which says nothing about the badge campaign.
        if not is_category_tier(streamer):
            return False

        # Category discovery has already removed fully collected campaigns.
        # Use its remaining gist campaign data -- which excludes campaigns
        # Twitch reported -- and, for campaign-restricted categories, Twitch's
        # own authoritative allow-list when Twitch's private campaign query
        # fails to populate Stream.campaigns.
        # The last evaluation's, less a quest named closed since (see
        # closed_quests in __active_drop_category_slugs_from_campaigns).
        authoritative_campaigns = self.__without_quests_named_closed(
            getattr(self, "active_drop_campaigns", {}).get(game_slug, [])
        )
        # Nor a stored quest whose lane is no longer the one selected (see
        # __eligibility_waits_for_lanes): the next evaluation leaves it out.
        authoritative_campaigns = [
            campaign
            for campaign in authoritative_campaigns
            if not (
                isinstance(campaign, dict)
                and campaign.get("id") not in [None, ""]
                and self.__eligibility_waits_for_lanes(
                    [campaign["id"]], game_slug, streamer.stream
                )
            )
            # Nor a game-tied quest this channel does not take part in
            # (#563): its allow-list is the evaluation's, maybe older.
            and (
                not isinstance(campaign, dict)
                or self.__quest_participates(str(campaign.get("id") or ""), streamer)
            )
        ]
        # A catalog record whose channels are unknown vouches for nobody
        # (Twitch's own campaigns are stored with a known or open scope).
        for campaign in list(self.twitchdrops_app_campaigns.get(game_slug, [])) + list(
            authoritative_campaigns
        ):
            scope, channel_logins = campaign_channel_scope(campaign)
            if (
                scope is CampaignChannelScope.OPEN
                or streamer.username in channel_logins
            ):
                return True

        return False

    def __eligibility_waits_for_lanes(self, campaign_ids, game_slug, stream) -> bool:
        """Whether a channel's cached positive eligibility in a category
        rests only on quests that have nothing to watch for on a lane
        selected now in the channel's category (see __quest_waits_for_lane),
        so that it is no reason to watch the channel.

        The campaigns it rests on are campaign_ids, those the channel's last
        check counted, or, before any check, the last evaluation's campaigns
        for game_slug, which discovery counted. One completed, or a quest a
        listing has named as closed, counts for nothing (as above), and so
        does a quest with no stored record whose reward-group lookup found
        every group waiting for a lane (see __waiting_lane_lookups). Any
        other campaign (a Drop campaign, a quest with no stored record or
        none with progress, one on no lane, one with a drop to watch for in
        the category) keeps the count. stream is the channel's: its
        category is the one a quest's drops are matched with.

        Decided from the lanes known now, each time the channel is judged:
        the count is only replaced by the next check or discovery pass, and
        a lane un-picked meanwhile must not leave the channel watched for
        it. A lane picked again counts again once a listing has the drop
        back (__wake_for_lane_changes has the categories refreshed)."""
        if campaign_ids:
            counted = {str(campaign_id) for campaign_id in campaign_ids}
        else:
            counted = {
                str(campaign.get("id"))
                for campaign in (
                    (getattr(self, "active_drop_campaigns", None) or {}).get(game_slug)
                    or []
                )
                if isinstance(campaign, dict) and campaign.get("id") not in [None, ""]
            }
        if not counted:
            return False
        completed = getattr(self, "completed_drop_campaigns", None) or set()
        records = getattr(self, "watch_reward_campaigns", None) or {}
        waiting_lookups = None
        selections = getattr(self, "reward_track_selections", None)
        lanes = None if selections is None else selections.snapshot()
        game = getattr(stream, "game", None)
        game = game if isinstance(game, dict) else {}
        category_id = game.get("id")
        category_id = None if category_id in [None, ""] else str(category_id)
        category_slug = self.__slugify(
            game.get("displayName") or game.get("name") or ""
        )
        waiting = False
        for campaign_id in counted:
            if campaign_id in completed or self.__quest_named_closed(campaign_id):
                continue
            record = records.get(campaign_id)
            if isinstance(record, dict):
                if not self.__quest_waits_for_lane(
                    record, category_id, category_slug, lanes
                ):
                    return False
            else:
                if waiting_lookups is None:
                    waiting_lookups = self.__waiting_lane_lookups()
                if campaign_id not in waiting_lookups:
                    return False
            waiting = True
        return waiting

    def __badge_skipped_drop_ids(self, record, counts_in_category) -> set:
        """The id()s of a stored quest record's drops that the badge catalog
        filter (see __without_badge_skipped_drops) takes out of every view
        of the record holding them for its categories that
        counts_in_category accepts (see in_reward_category), each judged
        with that category as the campaign's game (and the drop's other
        categories, see __drop_badge_games). A drop no such view holds
        isn't judged, and a record too malformed to build or judge the views
        of has none skipped: its drops count as they would without the
        filter."""
        try:
            judged, kept = set(), set()
            for category in watch_reward_categories(record):
                if not counts_in_category(category):
                    continue
                view = in_reward_category(record, category)
                judged.update(id(drop) for drop in view["timeBasedDrops"])
                kept.update(
                    id(drop)
                    for drop in self.__without_badge_skipped_drops(view)[
                        "timeBasedDrops"
                    ]
                )
        except (AttributeError, KeyError, TypeError, ValueError):
            return set()
        return judged - kept

    def __quest_waits_for_lane(self, record, category_id, category_slug, lanes):
        """Whether a stored quest record, one with a lane (see
        __stored_quest_lane_tracks), has no unfinished drop that counts in
        the category (by its ID, category_id, or its slugified name,
        category_slug) on a lane selected now or on none (see
        RewardCampaign.lane_drop_selected; lanes are a snapshot of the
        selections). A reward waiting to be claimed counts, on such a lane:
        a repeat may follow its claim. A drop in another category,
        or one a listing has left out (earlier_drops), is no reason to watch
        a channel of this one. A quest on no lane is never waiting for one,
        and neither is a record without progress (from the reward-group
        lookup alone, with no drops): it says nothing of what is left.

        With the badge catalog on, a drop the campaign sync takes out (a
        badge the account owns, or one not earned by watching, see
        __drop_badge_skip_reason), judged with the channel's category as
        its game and the drop's other categories (see __drop_badge_games),
        doesn't count either, a reward waiting to be claimed
        included: a repeat that may follow its claim is the same badge, and
        the claim isn't decided here (a reward waiting to be claimed is
        claimed whatever this says). Only the cached badge inventory is
        read, never Twitch, so before it has been read an owned badge isn't
        recognised and its drop still counts. A record too malformed for
        that filter is judged without it. Read without a lock: a stored
        record is replaced, not changed in place."""
        details = record.get("_watch_reward") or {}
        if details.get("progress_known") is not True:
            return False
        if not Twitch.__stored_quest_lane_tracks(record):
            return False

        def counts_in_category(category):
            if not isinstance(category, dict):
                return False
            if category_id is not None and str(category.get("id")) == category_id:
                return True
            name = (category.get("displayName") or category.get("name") or "").strip()
            return bool(
                name and category_slug and self.__slugify(name) == category_slug
            )

        def counts_here(drop):
            return any(
                counts_in_category(category)
                for category in (drop.get("_reward_group") or {}).get("categories")
                or []
            )

        drops = list(record.get("timeBasedDrops") or [])
        if getattr(self, "drop_badge_rewards", None):
            skipped = self.__badge_skipped_drop_ids(record, counts_in_category)
            drops = [drop for drop in drops if id(drop) not in skipped]
        return not any(
            isinstance(drop, dict)
            and (drop.get("_reward_group") or {}).get("finished") is not True
            and counts_here(drop)
            and lane_drop_selected(drop, lanes)
            for drop in drops
        )

    def __closed_quests_counting_in(self, game_slug) -> frozenset:
        """The IDs of the quests a listing has named as closed that count in
        the category: each is among the last evaluation's campaigns for it,
        its stored record has drops that count in it, or a pass filed it
        under it. Read from what stays known of the quest, not only from the
        evaluation's campaigns: the next evaluation leaves it out of them."""
        closed = {
            str(campaign.get("id"))
            for campaign in (
                (getattr(self, "active_drop_campaigns", None) or {}).get(game_slug)
                or []
            )
            if isinstance(campaign, dict)
            and self.__quest_named_closed(campaign.get("id"))
        }
        closed.update(
            campaign_id
            for campaign_id in self.__quests_named_closed()
            if self.__quest_counts_in(campaign_id, game_slug)
        )
        return frozenset(closed)

    def __quest_counts_in(self, campaign_id, game_slug) -> bool:
        """Whether the quest's stored record has drops that count in the
        category, or a pass filed the quest under it. Read without a lock:
        a stored record is replaced, not changed in place."""
        if (getattr(self, "campaign_game_slugs", None) or {}).get(
            campaign_id
        ) == game_slug:
            return True
        record = (getattr(self, "watch_reward_campaigns", None) or {}).get(campaign_id)
        if not isinstance(record, dict):
            return False
        for drop in list(record.get("timeBasedDrops") or []):
            for category in (drop.get("_reward_group") or {}).get("categories") or []:
                name = (
                    (category.get("displayName") or category.get("name") or "")
                    if isinstance(category, dict)
                    else ""
                ).strip()
                if name and self.__slugify(name) == game_slug:
                    return True
        return False

    def __drops_condition(self, streamer):
        # Refreshed eligibility also applies when category discovery selects an
        # already configured streamer. Conversely, category-only streams must
        # not fall back to stale Stream campaign objects after a negative refresh.
        if self.__category_drops_condition(streamer) is True:
            return True
        if is_drop_discovered(streamer):
            return False

        # The badge catalog refreshes independently from the 30-minute campaign
        # sync. Re-apply ownership here so a newly cataloged badge campaign does
        # not remain Drop-eligible until that much slower cycle runs again.
        self.__remove_ineligible_badge_drops(streamer.stream.campaigns)
        completed_campaign_ids = (
            getattr(self, "completed_drop_campaigns", None) or set()
        )
        if (
            streamer.drops_condition(completed_campaign_ids=completed_campaign_ids)
            is True
        ):
            watchable = [
                campaign
                for campaign in streamer.stream.campaigns
                if str(campaign.id) not in completed_campaign_ids
                and campaign.has_watchable_drops()
            ]
            # The sync leaves a quest named closed out of the stream's
            # campaigns on its next pass; until then it is no reason either.
            # Nor is a game-tied quest whose tray read on this channel since
            # left it out (#563).
            if not watchable or not all(
                self.__quest_named_closed(getattr(campaign, "id", None))
                or not self.__quest_participates(
                    str(getattr(campaign, "id", None) or ""), streamer
                )
                for campaign in watchable
            ):
                return True

        return False

    def __in_progress_drop_needs(self, game_slug, username=None):
        # Minutes still needed on the closest-to-completion in-progress drop
        # for a game, taken from the latest inventory snapshot. Returns None
        # when there is no fresh snapshot or no unclaimed incomplete drop, so
        # absence is authoritative (completed or expired campaign). When a
        # username is given, campaigns restricted to other channels are
        # excluded - otherwise a restricted campaign's numbers can be picked
        # over an eligible campaign's for the same game.
        #
        # A quest tied to one game (#563) has rows open to every channel:
        # its allow-list is whichever channels' trays list it, which the rows
        # can't carry. For a username its rows count only while that channel
        # takes part, as its trays said (QuestParticipation.eligible_login,
        # current for a channel watched for Drops, as in
        # __quest_participates), so a
        # fresh tray read leaving the quest out ends them at once.
        progress = (getattr(self, "drop_inventory_progress", None) or {}).get(game_slug)
        if not progress:
            return None
        updated_at = getattr(self, "drop_inventory_progress_updated_at", 0)
        if (
            not updated_at
            or (time.time() - updated_at) > DROP_INVENTORY_FRESHNESS_SECONDS
        ):
            return None
        login = str(username).strip().lower() if username is not None else None
        login = login or None
        candidates = [
            (max(required - current, 0), drop_name)
            for (campaign_id, _, _, drop_name, current, required, allowed) in progress
            if (allowed is None or login is None or login in allowed)
            and (
                login is None
                or not self.__game_tied_quest(campaign_id)
                or self.__quest_participation().eligible_login(
                    login,
                    campaign_id,
                    current=self.__watched_for_drops(login),
                )
            )
        ]
        if not candidates:
            return None
        return min(candidates, key=lambda item: item[0])

    def __previous_pick_still_farming(self, streamer):
        # A transient per-channel eligibility failure (stale or empty Stream
        # campaign state right after a category refresh rebuilt the streamer
        # objects) must not silently retire the current drop pick. Keep the
        # previously picked streamer watchable while its game still has an
        # in-progress drop in a fresh inventory snapshot and the campaign
        # deadline has not passed. Authoritative failures (channel offline,
        # campaign gone from the inventory, a fresh tray read on the channel
        # leaving out the game-tied quest it was earning, #563) are not held.
        previous = getattr(self, "last_drop_pick_streamer", None)
        if previous is None or streamer.username != previous:
            return False
        if streamer.is_online is not True:
            return False
        settings = getattr(streamer, "settings", None)
        if getattr(settings, "claim_drops", False) is not True:
            return False
        if not is_category_tier(streamer):
            return False
        stream = getattr(streamer, "stream", None)
        if stream is None:
            return False
        game_slug = self.__slugify(stream.game_name() or "")
        # Only progress this channel can earn: not a game-tied quest whose
        # tray read on it left the quest out since (#563).
        needs = self.__in_progress_drop_needs(game_slug, streamer.username)
        if needs is None:
            return False
        needs_minutes, _drop_name = needs
        deadline = (getattr(self, "category_campaign_deadlines", None) or {}).get(
            game_slug
        )
        # No known deadline: hold, mirroring _hold_reason's no-deadline branch
        # (there is nothing to check feasibility against). With a deadline,
        # only hold while the in-progress drop can still finish in time --
        # otherwise this would keep the slot on a channel whose drop
        # mathematically cannot complete until the deadline passes on its own.
        if deadline is None:
            return True
        if deadline <= utc_now():
            return False
        minutes_to_deadline = (deadline - utc_now()).total_seconds() / 60
        return needs_minutes <= minutes_to_deadline

    def __log_category_drop_pick(
        self,
        streamers,
        chosen_index,
        candidate_indexes,
        category_expiration,
        label="category",
        state_attr="last_category_drop_selection",
        reason=None,
        slotted_candidates=None,
        covered_by=None,
    ):
        chosen_username = (
            streamers[chosen_index].username if chosen_index is not None else None
        )
        # "No eligible campaign at all" and "eligible campaigns exist but none
        # got a watch slot this cycle" both leave chosen_username as None -
        # fold whether there were any candidates into the dedup key so that
        # transitioning between those two situations still logs once.
        # A pick a configured or followed stream covers was skipped on purpose
        # (the Drops conflict message says why): it is not "no slot free".
        if chosen_index is not None:
            covered_by = None
        selection_state = (chosen_username, bool(candidate_indexes), covered_by)
        if selection_state == getattr(self, state_attr, None):
            return
        setattr(self, state_attr, selection_state)

        def describe(index):
            streamer = streamers[index]
            deadline = category_expiration(index)
            game_name = self.__stream_game_label(streamer.stream)
            if deadline == datetime.max:
                time_left = "no known deadline"
            else:
                minutes_left = max((deadline - utc_now()).total_seconds() / 60, 0)
                time_left = f"{minutes_left:.0f}m left"
            return f"{streamer.username} ({game_name}: {time_left})"

        def describe_candidates():
            labels = [describe(index) for index in candidate_indexes[:5]]
            if len(candidate_indexes) > 5:
                labels.append(f"{len(candidate_indexes) - 5} more")
            return ", ".join(labels)

        def counted(amount, singular, plural):
            return f"{amount} {singular if amount == 1 else plural}"

        def category_key(index):
            # The same key the deadline is looked up by (see category_expiration
            # in the watch loop): candidates are ranked per category, and every
            # stream of one category shares that category's soonest deadline.
            return self.__slugify(streamers[index].stream.game_name() or "")

        def describe_pool(indexes, streams_word):
            # "5 eligible streams in 1 category": the candidates are streams,
            # not campaigns, and several of them can serve the same category.
            categories = len({category_key(index) for index in indexes})
            return (
                f"{counted(len(indexes), streams_word, streams_word + 's')} in "
                f"{counted(categories, 'category', 'categories')}"
            )

        def pick_lead(indexes):
            # "soonest-expiring" only says something when the deadlines differ;
            # with one shared deadline any of the streams would have done.
            deadlines = {category_expiration(index) for index in indexes}
            if len(deadlines) > 1:
                return "soonest-expiring of", ""
            if len({category_key(index) for index in indexes}) < 2:
                return "one of", ""
            if deadlines == {datetime.max}:
                return "one of", ", none with a known deadline"
            return "one of", ", all with the same deadline"

        if chosen_index is None:
            if candidate_indexes and covered_by is None:
                # Eligible category streams exist but none of them were given
                # a watch slot this cycle (other sources/priorities filled it) -
                # distinct from there being no eligible campaign at all.
                logger.info(
                    f"{Fore.YELLOW}{len(candidate_indexes)} {label}-discovered "
                    "drop stream(s) eligible but no watch slot free this cycle "
                    f"({describe_candidates()}){Fore.RESET}",
                    extra={"emoji": ":warning:", "event": Events.DROP_STATUS},
                )
            return

        reason_text = reason
        if reason_text is None:
            tier_min_index = (
                min(candidate_indexes, key=category_expiration)
                if candidate_indexes
                else None
            )
            if (
                chosen_index == tier_min_index
                or slotted_candidates is None
                or not slotted_candidates
            ):
                # The picked stream really is the soonest-expiring of the whole
                # eligible tier (or slot-allocation details are unknown).
                if len(candidate_indexes) > 1:
                    lead, same_deadline = pick_lead(candidate_indexes)
                    reason_text = (
                        f"{lead} {describe_pool(candidate_indexes, 'eligible stream')}"
                        f"{same_deadline} ({describe_candidates()})"
                    )
                else:
                    reason_text = f"only eligible {label} drops stream currently live"
            else:
                slotted = [
                    index for index in candidate_indexes if index in slotted_candidates
                ]
                unslotted = [
                    index
                    for index in candidate_indexes
                    if index not in slotted_candidates
                ]
                if len(slotted) > 1:
                    slotted_labels = [
                        describe(index)
                        for index in sorted(slotted, key=category_expiration)
                    ]
                    unslotted_best = (
                        describe(min(unslotted, key=category_expiration))
                        if unslotted
                        else "none"
                    )
                    lead, same_deadline = pick_lead(slotted)
                    slotted_pool = describe_pool(slotted, f"slotted {label} stream")
                    unslotted_count = counted(
                        len(unslotted), "eligible stream", "eligible streams"
                    )
                    reason_text = (
                        f"{lead} {slotted_pool}{same_deadline} "
                        f"({', '.join(slotted_labels)}); "
                        f"{unslotted_count} not slotted this "
                        f"cycle (soonest: {unslotted_best})"
                    )
                else:
                    # Only one discovered stream received a watch slot - the
                    # remaining tier never competed for it this cycle.
                    unslotted_index = (
                        min(unslotted, key=category_expiration) if unslotted else None
                    )
                    unslotted_best = (
                        describe(unslotted_index)
                        if unslotted_index is not None
                        else "none"
                    )
                    # A stream that only ties with the pick is not "sooner", and
                    # two unknown deadlines are not "the same deadline".
                    unslotted_deadline = (
                        category_expiration(unslotted_index)
                        if unslotted_index is not None
                        else None
                    )
                    if unslotted_deadline != category_expiration(chosen_index):
                        unslotted_word = "soonest-expiring eligible stream"
                    elif unslotted_deadline == datetime.max:
                        # Its label already reads "no known deadline".
                        unslotted_word = "eligible stream"
                    else:
                        unslotted_word = "eligible stream with the same deadline"
                    reason_text = (
                        f"only slotted {label} candidate ({chosen_username}); "
                        f"{unslotted_word} "
                        f"({unslotted_best}) got no watch slot this cycle "
                        "(slot allocated by higher priority)"
                    )
        logger.info(
            f"{Fore.CYAN}Selected {streamers[chosen_index].username} for drops: "
            f"{reason_text}{Fore.RESET}",
            extra={"emoji": ":dart:", "event": Events.DROP_STATUS},
        )

    def __log_watched_streamers(
        self,
        streamers,
        streamers_watching,
        streamer_source,
        is_drop_stream,
        interval_minutes=15,
        streak_selected_indexes=None,
    ):
        def watch_reason(index):
            source = streamer_source(index)
            if source == StreamerSource.BADGES:
                return "badge drop"
            if source == StreamerSource.WILDCARD_CATEGORIES:
                return "wildcard campaign drops"
            if source == StreamerSource.CATEGORIES:
                return "campaign drops"
            if source == StreamerSource.FOLLOWERS:
                return "followed channel"
            return "streamer"

        # A pending watch streak is the reason that stream holds its slot, even
        # when the user's fallback priority would otherwise farm it for points.
        # List it only under "watch streak" so the points line does not imply a
        # second, lower-priority reason for the same channel.
        streak_indexes = {
            index
            for index in streamers_watching
            if self._watching_for_streak(
                streamers[index], index in (streak_selected_indexes or ())
            )
        }
        points_streams = [
            f"{streamers[index].username} ({watch_reason(index)})"
            for index in streamers_watching
            if index not in streak_indexes
        ]
        streak_streams = [
            f"{streamers[index].username} ({watch_reason(index)})"
            for index in streamers_watching
            if index in streak_indexes
        ]
        drops_streams = []

        for index in streamers_watching:
            streamer = streamers[index]
            # Use the watch loop's own Drops-slot decision, so a discovered
            # pick held through a transient eligibility miss is still
            # reported as watched for drops.
            if not is_drop_stream(index):
                continue

            campaigns = self.__describe_campaigns(streamer.stream.campaigns)
            game_label = self.__stream_game_label(streamer.stream)
            if not campaigns:
                # stream.campaigns is only enriched by the slower
                # sync_campaigns background pass, so a just-selected streamer
                # can still be showing a bare "<game> drops" label here. Try
                # resolving the specific campaign name(s) from
                # campaigns_ids/discovery state instead, since a game can
                # have more than one active drop campaign at once and which
                # one is actually being watched is worth knowing immediately.
                names = self.__campaign_names_from_ids(
                    getattr(streamer.stream, "campaigns_ids", []),
                    self.__slugify(game_label) if game_label else "",
                )
                if names:
                    campaigns = ", ".join(
                        dict.fromkeys(
                            f"{game_label} drop campaign '{name}'" for name in names
                        )
                    )
            reason = watch_reason(index)
            drops_streams.append(
                f"{streamer.username} ({reason}; {campaigns})"
                if campaigns
                else f"{streamer.username} ({reason}; {game_label} drops)"
            )

        # Green on the console even with colored=False, as before; with
        # colored=True, ColorPalette's WATCH_STATUS color styles it instead.
        status = (
            "Watching for points: "
            f"{', '.join(points_streams) if points_streams else 'none'}; "
            "watching for drops: "
            f"{', '.join(drops_streams) if drops_streams else 'none'}; "
            "watching for watch streak: "
            f"{', '.join(streak_streams) if streak_streams else 'none'}"
        )
        # Log at INFO only when the line changes, or as a reminder once
        # interval_minutes pass (0 disables the reminder). Repeats in between
        # go to DEBUG so a debug log keeps the full timeline.
        now = time.monotonic()
        interval = max(float(interval_minutes), 0) * 60
        changed = status != getattr(self, "last_watch_status", None)
        due = (
            interval > 0
            and now - getattr(self, "last_watch_status_logged_at", 0) >= interval
        )
        log_at_info = changed or due
        log = logger.info if log_at_info else logger.debug
        log(
            status,
            extra={
                "emoji": ":eye:",
                "event": Events.WATCH_STATUS,
                "default_color": WATCH_STATUS_COLOR,
                **SKIP_NOTIFICATIONS,
            },
        )
        if log_at_info:
            self.last_watch_status = status
            self.last_watch_status_logged_at = now

    def __helix_get(
        self,
        endpoint: str,
        params: Optional[dict] = None,
    ) -> dict:
        try:
            response = HttpSession.get(
                f"https://api.twitch.tv/helix/{endpoint}",
                params=params,
                headers={
                    "Authorization": f"Bearer {self.twitch_login.get_auth_token()}",
                    "Client-Id": self.__client_id(),
                    "User-Agent": self.user_agent,
                },
                timeout=20,
            )
            response.raise_for_status()
            return response.json()
        except requests.exceptions.RequestException as e:
            status_code = None
            if hasattr(e, "response") and e.response is not None:
                status_code = e.response.status_code

            logger.error(f"Error with Helix endpoint '{endpoint}': {e}")
            if status_code in HELIX_PERMANENT_STATUS_CODES:
                # Twitch did answer, and will keep answering the same way (a
                # malformed login in a campaign allow-list makes `streams`
                # return 400 every cycle). Reporting that as a failed request
                # would leave the category unevaluated forever, so it counts
                # as an evaluated empty page, as it did before failures were
                # told apart from empty results. The status rides along so a
                # batched lookup can tell its logins were not actually checked.
                return {"data": [], "rejected_status": status_code}
            return {}

    @staticmethod
    def __helix_request_failed(response) -> bool:
        # __helix_get returns {} when the request itself failed (connection
        # error, timeout, 401/403, 429, 5xx); an empty page, including the
        # one it reports for a request-shape 4xx, still carries its "data" key.
        return not isinstance(response, dict) or "data" not in response

    def __with_catalog_game_slugs(self, slugs) -> set:
        """`slugs` plus the slug of each one's twitchdrops.app game name, so a
        configured alias ('bitcraft') also covers the Twitch game it resolves
        to ('bitcraft-online'), which is what a tracked stream reports."""
        game_names = getattr(self, "twitchdrops_app_game_names", None) or {}
        expanded = set(slugs)
        for slug in slugs:
            game_name = game_names.get(slug)
            if game_name:
                expanded.add(self.__slugify(game_name))
        return expanded

    def get_live_streamers_for_category(
        self,
        category: str,
        drops_enabled: bool = True,
        limit: int = 30,
        sort_by: Any = "VIEWERS_DESC",
        respect_campaign_restrictions: bool = True,
        restricted_campaigns=None,
        ignore_drops_tag: bool = False,
        include_watch_rewards: bool = True,
        keep_usernames=None,
    ) -> List[str]:
        """Live channels to track for a category, allow-listed ones first.

        keep_usernames are the channels the caller already tracks from this
        source for this game. A RANDOM sort keeps those still admissible this
        cycle ahead of its draw, so a refresh does not retire channels that
        are still live with Drops and replace them by others (#515). Every
        other sort ignores them.
        """
        if not category:
            return []

        (
            category_name,
            forced_streamer_username,
        ) = self.__split_category_streamer_selector(category)
        if not category_name:
            return []

        normalized_category = self.__normalize_category(category_name)
        requested_slug = self.__category_slug(category)
        query = self.twitchdrops_app_game_names.get(
            requested_slug, normalized_category.replace("-", " ")
        )
        categories_response = self.__helix_get(
            "search/categories", {"query": query, "first": 100}
        )
        if self.__helix_request_failed(categories_response):
            # The category is unresolved, so the best slug available is the
            # catalog game name the search was going to use (the configured
            # name itself when there is no alias).
            raise CategoryLookupFailedException(
                f"Twitch category search for '{category_name}' failed",
                game_slug=self.__slugify(query),
            )
        categories = categories_response.get("data", []) or []

        if categories == []:
            logger.warning(
                f"No category found for '{category_name}'",
                extra={"emoji": ":mag:"},
            )
            return []

        selected_category = None
        for candidate in categories:
            name_slug = self.__slugify(candidate.get("name", ""))
            if name_slug in {requested_slug, self.__slugify(query)}:
                selected_category = candidate
                break

        if selected_category is None:
            for candidate in categories:
                if candidate.get("name", "").lower() == query.lower():
                    selected_category = candidate
                    break

        if selected_category is None:
            selected_category = categories[0]

        game_id = selected_category.get("id")
        game_name = selected_category.get("name", category_name)
        if not game_id:
            return []

        game_slug = self.__slugify(game_name)
        active_campaigns_by_game = getattr(self, "active_drop_campaigns", {})
        active_twitch_campaigns = self.__without_quests_named_closed(
            active_campaigns_by_game.get(game_slug)
            or active_campaigns_by_game.get(requested_slug, [])
        )
        fallback_catalog_campaigns = self.twitchdrops_app_campaigns.get(
            game_slug
        ) or self.twitchdrops_app_campaigns.get(requested_slug, [])

        # A catalog record scraped without its channel list says it is not
        # open to all channels yet names none, so nobody can be matched
        # against it: leave it out, as the badge Drop flow does, instead of
        # letting it decide how this game is searched.
        def known(campaigns):
            return [
                campaign
                for campaign in campaigns
                if not self.__campaign_channels_unknown(campaign)
            ]

        # Twitch's own campaigns are never unknown here: one whose scope was
        # never learned is stored as open (see
        # __active_drop_category_slugs_from_campaigns).
        fallback_campaigns = (
            known(restricted_campaigns)
            if restricted_campaigns is not None
            else known(active_twitch_campaigns) or known(fallback_catalog_campaigns)
        )
        # Any channel of the category counts toward a reward campaign, with
        # the Drops tag or without: such a category is searched like one with
        # Drops turned off, yet its channels are still watched for the reward.
        # Not when the search is for a Drop campaign of the caller's own
        # (include_watch_rewards is False: a badge Drop, which the account's
        # campaign list need not name): only a Drops-tagged channel earns
        # that one, whatever else the category runs.
        watch_rewards_only = drops_enabled is True and (
            ignore_drops_tag
            or (
                include_watch_rewards
                and self.__category_runs_only_watch_rewards(
                    active_twitch_campaigns, fallback_catalog_campaigns
                )
            )
        )
        if watch_rewards_only:
            drops_enabled = False
        # With a Drop campaign beside the reward campaign, Drops-tagged
        # channels earn both and are searched for first; without any, the
        # others still earn the reward.
        has_watch_reward = (
            include_watch_rewards
            and restricted_campaigns is None
            and self.__category_has_watch_reward(active_twitch_campaigns)
        )
        max_results = max(limit, 1)
        restricted_usernames = None
        restricted_eligibility = {}
        # (login, carried eligibility) of a Drops pick whose live check
        # failed; carried is None when it is not kept. A kept one is appended
        # after every limit, so it takes no slot from a channel confirmed
        # live, which this evaluated category would otherwise retire as stale.
        unverified_pick = None

        def with_unverified_pick(usernames, eligibility):
            """usernames and eligibility with the unverified pick appended,
            plus the pick's record for __replace_category_campaign_eligibility
            (keyword arguments)."""
            if unverified_pick is None or unverified_pick[0] in usernames:
                return usernames, eligibility, {}
            login, carried = unverified_pick
            if carried is None:
                return usernames, eligibility, {"unresolved_logins": (login,)}
            return (
                usernames + [login],
                {**eligibility, login: carried},
                {"unverified_logins": (login,)},
            )

        # The game's Drops-enabled directory as (logins, complete), requested
        # at most once per lookup. None after a failed request, unless the
        # caller cannot go on without it: then the lookup fails (required).
        # lookup_failed is defined further down, so only call it with
        # required=True after that point (discovery's paging loop).
        directory = {}

        def drops_directory(required=False):
            if "result" not in directory:
                try:
                    directory["result"] = self.__get_drops_enabled_directory(
                        game_slug, game_id=game_id
                    )
                except CategoryLookupFailedException as error:
                    directory["result"] = None
                    directory["error"] = error
            if directory["result"] is None and required:
                error = directory["error"]
                raise lookup_failed(str(error)) from error
            return directory["result"]

        # One entry per campaign: None when any channel can earn it, else its
        # allow-listed logins (see __campaign_logins_by_campaign); the sets
        # answer membership, the lists keep allow-list order.
        campaign_logins = []
        campaign_login_sets = []
        if (
            respect_campaign_restrictions is True
            and forced_streamer_username is None
            and fallback_campaigns
        ):
            campaign_logins = self.__campaign_logins_by_campaign(fallback_campaigns)
            campaign_login_sets = [
                None if logins is None else set(logins) for logins in campaign_logins
            ]
            if any(campaign_logins):
                open_campaigns = any(logins is None for logins in campaign_logins)
                # The badge flow passes its own limit through. In a mixed game
                # the allow-listed channels come first and share the limit with
                # discovered ones, so let them fill it and keep the Drops pick
                # among them here. A restricted-only game keeps the default
                # per-campaign target with no total cap.
                if restricted_campaigns is not None:
                    restricted_cap = limit
                elif open_campaigns:
                    restricted_cap = max_results
                else:
                    restricted_cap = None
                # An allow-list says who may earn a campaign, not whose stream
                # has Drops enabled, and a channel without them earns neither
                # campaign. In a mixed game the allow-listed channels come
                # first and can fill the limit, leaving the all-channel
                # campaign without a channel (#184), so when the directory
                # lists every Drops-enabled channel, look up only those. The
                # special-events allow-lists span other games, which that
                # directory does not cover. A failed or partial directory
                # leaves the allow-lists as they are, and so, as a precaution,
                # does an empty one: it would drop every allow-listed channel
                # on the word of a response that lists no channel at all.
                # Only a few pages of the directory are read and Twitch
                # re-ranks it between them, so a Drops-enabled channel can be
                # missing from it (#494). Left out, a live pick that is earning
                # was retired once the vetted channels filled the limit, so the
                # current Drops pick is still looked up, unvetted: the
                # restricted lookup keeps it only when its own channel lists a
                # campaign for this game.
                lookup_logins = campaign_logins
                lookup_login_sets = campaign_login_sets
                unvetted_pick = None
                if (
                    open_campaigns
                    and drops_enabled is True
                    and game_slug != "special-events"
                ):
                    drops_logins, complete = drops_directory() or (set(), False)
                    if not (complete and drops_logins):
                        self.__log_drop_check(
                            f"Not checking allow-listed channels for "
                            f"'{game_name}' against the Drops-enabled "
                            "directory: it did not load, or may not list "
                            "every Drops-enabled channel",
                            level=logging.DEBUG,
                        )
                    else:
                        drop_pick = getattr(self, "last_drop_pick_streamer", None)
                        if drop_pick is not None and drop_pick not in drops_logins:
                            if any(
                                logins is not None and drop_pick in logins
                                for logins in campaign_login_sets
                            ):
                                unvetted_pick = drop_pick
                                self.__log_drop_check(
                                    f"Looking up Drops pick '{drop_pick}' for "
                                    f"'{game_name}' although Twitch's "
                                    "Drops-enabled directory does not list it; "
                                    "its own campaigns will be checked",
                                    level=logging.DEBUG,
                                )
                        lookup_logins = [
                            (
                                None
                                if logins is None
                                else [
                                    login
                                    for login in logins
                                    if login in drops_logins or login == unvetted_pick
                                ]
                            )
                            for logins in campaign_logins
                        ]
                        # The lookup builds the matching sets itself.
                        lookup_login_sets = None
                        self.__log_drop_check(
                            f"Looking up only the allow-listed channels for "
                            f"'{game_name}' that Twitch's Drops-enabled "
                            "directory lists",
                            level=logging.DEBUG,
                        )
                if not any(lookup_logins):
                    # Vetting left no allow-listed channel to look up.
                    restricted_usernames, restricted_eligibility = [], {}
                else:
                    (
                        restricted_usernames,
                        restricted_eligibility,
                        unverified_pick,
                    ) = self.__get_live_restricted_campaign_streamers(
                        fallback_campaigns,
                        game_id,
                        game_name,
                        drops_enabled=drops_enabled,
                        target_per_campaign=(
                            restricted_cap if restricted_cap is not None else 20
                        ),
                        max_total=restricted_cap,
                        campaign_logins_by_campaign=lookup_logins,
                        campaign_login_sets_by_campaign=lookup_login_sets,
                        unvetted_pick=unvetted_pick,
                    )
                if not open_campaigns:
                    selection = with_unverified_pick(
                        restricted_usernames, restricted_eligibility
                    )
                    usernames, eligibility, pick_record = selection
                    self.__replace_category_campaign_eligibility(
                        game_slug, eligibility, **pick_record
                    )
                    return usernames
                # A campaign open to every channel still needs channels
                # discovered for it when another campaign for the same game is
                # allow-listed, so fall through to regular discovery and merge.

        if forced_streamer_username is not None:
            eligible_campaigns = len(fallback_campaigns)
            if (
                drops_enabled is True
                and respect_campaign_restrictions is True
                and fallback_campaigns
            ):
                eligible_campaigns = self.__campaign_eligibility(
                    forced_streamer_username,
                    self.__campaign_logins_by_campaign(fallback_campaigns),
                )[0]
                if eligible_campaigns == 0:
                    self.__log_category(
                        f"Forced category streamer '{forced_streamer_username}' is "
                        f"not eligible for any active '{game_name}' campaign",
                        extra={"emoji": ":no_entry:"},
                    )
                    self.__replace_category_campaign_eligibility(game_slug, {})
                    return []

            stream_response = self.__helix_get(
                "streams",
                {"user_login": forced_streamer_username, "first": 1},
            )
            if self.__helix_request_failed(stream_response):
                raise CategoryLookupFailedException(
                    f"Twitch live-stream lookup for forced category streamer "
                    f"'{forced_streamer_username}' in '{game_name}' failed",
                    game_slug=game_slug,
                )
            forced_stream = (stream_response.get("data") or [None])[0]
            if not isinstance(forced_stream, dict):
                self.__log_category(
                    f"Forced category streamer '{forced_streamer_username}' is not live for '{game_name}'",
                    extra={"emoji": ":sleeping:"},
                )
                return []

            if str(forced_stream.get("game_id") or "") != str(game_id):
                self.__log_category(
                    f"Forced category streamer '{forced_streamer_username}' is live but not in '{game_name}'",
                    extra={"emoji": ":no_entry:"},
                )
                return []

            if drops_enabled is True:
                listing = drops_directory()
                if listing is None:
                    raise directory["error"]
                drops_logins, complete = listing
                if (
                    forced_streamer_username not in drops_logins
                    and complete
                    # The channel is then asked below whether it lists the
                    # reward campaign, which needs no Drops tag.
                    and not has_watch_reward
                ):
                    self.__log_category(
                        f"Forced category streamer '{forced_streamer_username}' is in "
                        f"'{game_name}' but not listed in Twitch's Drops-enabled directory",
                        extra={"emoji": ":no_entry:"},
                    )
                    return []
                if forced_streamer_username not in drops_logins:
                    # The directory is read for only a few pages and Twitch
                    # re-ranks it between them, so in a busy category a
                    # Drops-enabled channel can be missing from it. Ask Twitch
                    # which campaigns that channel itself offers instead. Like
                    # a directory listing, a campaign for the game only shows
                    # Drops are enabled there; whether one can still be earned
                    # is settled by the channel's campaign sync once tracked.
                    channel_id = str(forced_stream.get("user_id") or "")
                    channel_campaigns, _, answered = (
                        self.__get_campaigns_from_channel_id(channel_id)
                        if channel_id
                        else ([], False, False)
                    )
                    if not answered:
                        raise CategoryLookupFailedException(
                            f"Twitch Drops campaign lookup for forced category "
                            f"streamer '{forced_streamer_username}' in "
                            f"'{game_name}' failed",
                            game_slug=game_slug,
                        )
                    if not any(
                        self.__campaign_is_for_game(campaign, game_id, game_slug)
                        for campaign in channel_campaigns
                    ):
                        self.__log_category(
                            f"Forced category streamer '{forced_streamer_username}' "
                            f"is in '{game_name}' but Twitch lists no "
                            f"'{game_name}' Drops campaign on that channel",
                            extra={"emoji": ":no_entry:"},
                        )
                        return []

            self.__log_category(
                f"Using forced category streamer '{forced_streamer_username}' for '{game_name}'",
                extra={"emoji": ":satellite:"},
            )
            self.__replace_category_campaign_eligibility(
                game_slug,
                (
                    {
                        forced_streamer_username: (
                            eligible_campaigns if fallback_campaigns else 1,
                            len(fallback_campaigns) if fallback_campaigns else 1,
                        )
                    }
                    if drops_enabled is True or watch_rewards_only
                    else {}
                ),
            )
            return [forced_streamer_username]

        # Allow-listed channels go first: they earn their restricted campaigns
        # as well as every campaign open to all channels, so the configured
        # sort only orders the discovered remainder, which fills the rest of
        # the limit. The restricted lookup already capped them at the limit and
        # kept the current Drops pick among them.
        allow_listed = list(restricted_usernames or [])
        discovered_room = max_results - len(allow_listed)
        if discovered_room > 0:
            log_suffix = " with DropsEnabled tag" if drops_enabled else ""
            self.__log_category(
                f"Searching live channels for '{game_name}'{log_suffix}",
                extra={"emoji": ":satellite:"},
            )

        sort_key = self.__normalize_category_sort(sort_by)

        stream_candidates = []
        # Allow-listed channels are already placed, so discovery must not
        # spend candidate slots on them.
        usernames_seen = set(allow_listed)
        drops_enabled_logins = None
        cursor = None
        if discovered_room <= 0:
            # Nothing discovered could be used, so skip the search entirely.
            search_window = 0
        elif sort_key in ["ORDER", "VIEWERS_DESC"]:
            search_window = discovered_room
        else:
            search_window = min(discovered_room * 3, 300)

        total_campaigns = len(fallback_campaigns) or 1

        # The channels the caller tracks from this source for this game, less
        # the allow-listed ones, which are already placed.
        keep_logins = [
            login
            for login in dict.fromkeys(
                str(username or "").lower().strip()
                for username in (keep_usernames or ())
            )
            if login and login not in usernames_seen
        ]

        # Every login in the Helix streams pages read for game_id this cycle,
        # admitted as a candidate or not: Helix shows each one live here.
        helix_game_logins = set()
        # admissible_incumbents()'s answer, worked out at most once per lookup.
        incumbents_result = {}

        def admissible_incumbents():
            """The tracked channels a RANDOM sort keeps ahead of its draw:
            those in the Drops-enabled directory read this cycle (in a game
            with allow-listed campaigns, only while they can still earn one of
            its campaigns) that Helix also shows live in this game this
            cycle. The directory alone is not enough: when its slug does not
            resolve to this game it can list another game's channels. One
            listed in the Helix pages discovery read is confirmed; the others
            are looked up together (__logins_live_in_game), and when that
            lookup fails or Twitch rejects it they are not kept, so they can
            be retired and drawn again as before #515. A channel is never kept
            on an earlier cycle's word: without a directory read this cycle
            (Drops filter off, a reward-only search, no live channel, nothing
            left to discover) nothing is kept and the draw is the same as
            before."""
            if "result" in incumbents_result:
                return incumbents_result["result"]
            if (
                sort_key != "RANDOM"
                or not keep_logins
                or discovered_room <= 0
                or drops_enabled is not True
                or drops_enabled_logins is None
            ):
                incumbents_result["result"] = []
                return []
            listed = [
                login
                for login in keep_logins
                if login in drops_enabled_logins
                and (
                    not campaign_login_sets
                    or self.__campaign_eligibility(login, campaign_login_sets)[0] > 0
                )
            ]
            unconfirmed = [login for login in listed if login not in helix_game_logins]
            confirmed_live = (
                self.__logins_live_in_game(unconfirmed, game_id, game_name)
                if unconfirmed
                else set()
            )
            incumbents_result["result"] = [
                login
                for login in listed
                if login in helix_game_logins or login in confirmed_live
            ]
            return incumbents_result["result"]

        def selection_eligibility(discovered):
            # Twitch's own allow-list vouches for the allow-listed channels;
            # discovery's directory filter does not apply to them (any vetting
            # against a complete directory happened before they were looked
            # up).
            eligibility = {
                username: restricted_eligibility[username] for username in allow_listed
            }
            if drops_enabled is True or watch_rewards_only:
                for username in discovered:
                    eligibility[username] = (
                        self.__campaign_eligibility(username, campaign_login_sets)
                        if campaign_login_sets
                        else (total_campaigns, total_campaigns)
                    )
            return eligibility

        def candidate_logins(streams):
            return [
                username
                for stream in streams
                if (username := (stream.get("user_login") or "").lower().strip())
            ]

        def lookup_failed(reason):
            """The exception for a lookup that failed part-way. The category
            stays unevaluated (nothing is retired for it), but the channels
            found so far are still worth adding this cycle: allow-listed ones
            first, then what earlier pages found, in the same order, limit and
            Drops-pick retention as a complete lookup."""
            found_logins = {
                (stream.get("user_login") or "").lower().strip()
                for stream in stream_candidates
            }
            ordered_candidates = self.__order_stream_candidates(
                stream_candidates, sort_key
            )
            partial_discovered = [
                username
                for stream in ordered_candidates[: max(discovered_room, 0)]
                if (username := (stream.get("user_login") or "").lower().strip())
            ]
            # A random sort keeps what it tracks here too, so the channels
            # added from a partial result do not crowd past the limit beside
            # the tracked ones, which an unevaluated category keeps anyway.
            incumbents = admissible_incumbents()
            if incumbents:
                partial_discovered = self.__keep_incumbents(
                    candidate_logins(ordered_candidates), incumbents, discovered_room
                )
            drop_pick = getattr(self, "last_drop_pick_streamer", None)
            if drops_enabled is True and drop_pick in found_logins:
                partial_discovered = self.__keep_drop_pick(
                    partial_discovered, drop_pick, discovered_room
                )
            (
                partial_usernames,
                partial_eligibility,
                pick_record,
            ) = with_unverified_pick(
                allow_listed + partial_discovered,
                selection_eligibility(partial_discovered),
            )
            if partial_eligibility:
                self.__replace_category_campaign_eligibility(
                    game_slug,
                    partial_eligibility,
                    keep_undiscovered=True,
                    **pick_record,
                )
            if partial_usernames:
                reason += f" after {len(partial_usernames)} live channels were found"
            return CategoryLookupFailedException(
                reason, game_slug=game_slug, usernames=partial_usernames
            )

        while len(stream_candidates) < search_window:
            # Allow-listed channels are already placed and get rejected as
            # seen, so make room for them rather than paging one at a time.
            first = min(100, search_window - len(stream_candidates) + len(allow_listed))
            params = {
                "type": "live",
                "game_id": game_id,
                "first": first,
            }
            if cursor is not None:
                params["after"] = cursor

            streams_response = self.__helix_get("streams", params)
            if self.__helix_request_failed(streams_response):
                raise lookup_failed(
                    f"Twitch live-stream lookup for '{game_name}' failed"
                )
            streams = streams_response.get("data", []) or []
            if streams == []:
                break
            # The loop below can stop part-way through the page; a tracked
            # channel past that point is still shown live in this game.
            helix_game_logins.update(candidate_logins(streams))

            if drops_enabled is True and drops_enabled_logins is None:
                drops_enabled_logins = drops_directory(required=True)[0]
                # Allow-listed channels in the directory were seeded as seen
                # and can never become candidates; sizing the window by them
                # would page the whole category looking for channels that
                # cannot be admitted.
                admissible = drops_enabled_logins - usernames_seen
                if not admissible:
                    break
                search_window = min(search_window, len(admissible))

            for stream in streams:
                username = (stream.get("user_login") or "").lower().strip()
                if not username:
                    continue
                if drops_enabled is True:
                    if username not in drops_enabled_logins:
                        continue

                if username not in usernames_seen:
                    usernames_seen.add(username)
                    stream_candidates.append(stream)
                    if len(stream_candidates) >= search_window:
                        break

            cursor = (streams_response.get("pagination") or {}).get("cursor")
            if not cursor:
                break

        stream_candidates = self.__order_stream_candidates(stream_candidates, sort_key)

        discovered = []
        for stream in stream_candidates[:discovered_room]:
            username = (stream.get("user_login") or "").lower().strip()
            if username:
                discovered.append(username)
        # A RANDOM sort draws anew every refresh, so without this it retired
        # the tracked channels still live with Drops and drew others (#515).
        incumbents = admissible_incumbents()
        if incumbents:
            discovered = self.__keep_incumbents(
                candidate_logins(stream_candidates), incumbents, discovered_room
            )

        # Only a few pages of the Drops-enabled directory are read, so in a
        # busy game the pick can be missing from it. Its own positive eligibility,
        # which every stream refresh re-checks, is accepted instead.
        # A discovered pick only competes for the discovered share of the
        # limit: an allow-listed channel earns every campaign the pick can and
        # more, so it is never evicted to keep the pick.
        drop_pick = getattr(self, "last_drop_pick_streamer", None)
        if (
            drops_enabled is True
            and drop_pick is not None
            and drop_pick not in discovered
            and discovered_room > 0
            # The restricted lookup already checked an allow-listed pick, even
            # one the Drops-enabled directory omitted (confirmed there against
            # its own channel's campaigns), and did not select it, so do not
            # ask Helix about it again.
            and not any(
                logins is not None and drop_pick in logins
                for logins in campaign_login_sets
            )
            and (
                drop_pick in (drops_enabled_logins or set())
                or self.__has_positive_eligibility(game_slug, drop_pick)
            )
        ):
            pick_live = self.__is_live_in_game(
                drop_pick,
                game_id,
                {
                    (stream.get("user_login") or "").lower().strip()
                    for stream in stream_candidates
                },
            )
            if pick_live is None and drop_pick in (drops_enabled_logins or set()):
                # The Drops-enabled directory for this game lists it, which
                # already shows it live here.
                pick_live = True
            if pick_live is True:
                discovered = self.__keep_drop_pick(
                    discovered, drop_pick, discovered_room
                )
            elif pick_live is None:
                carried = self.__unverified_pick_eligibility(game_slug, drop_pick)
                if carried is not None:
                    self.__log_category(
                        f"Keeping Drops pick '{drop_pick}' for this refresh "
                        "although its live check failed",
                        extra={"emoji": ":warning:"},
                    )
                unverified_pick = (drop_pick, carried)

        usernames, eligibility, pick_record = with_unverified_pick(
            allow_listed + discovered, selection_eligibility(discovered)
        )
        self.__replace_category_campaign_eligibility(
            game_slug, eligibility, **pick_record
        )

        if drops_enabled is True and allow_listed and discovered_room <= 0:
            message = (
                f"Selected {len(usernames)} allow-listed live channels for "
                f"'{game_name}', filling the limit without discovery "
                f"(limit: {max_results}, sort: {sort_key})"
            )
        elif drops_enabled is True:
            # The directory may have loaded only to vet the allow-lists, before
            # discovery stopped on an empty page; count what it listed.
            drops_enabled_directory = directory.get("result")
            eligible_count = len(
                drops_enabled_directory[0]
                if drops_enabled_directory is not None
                else drops_enabled_logins or []
            )
            # Only a directory Twitch says may continue undercounts.
            eligible_label = (
                f"at least {eligible_count}"
                if drops_enabled_directory is not None
                and not drops_enabled_directory[1]
                else eligible_count
            )
            allow_listed_note = (
                f"{len(allow_listed)} allow-listed plus " if allow_listed else ""
            )
            # The Drops pick can take an incumbent's place.
            kept_count = len(set(incumbents) & set(discovered))
            kept_note = f", {kept_count} already tracked kept" if kept_count else ""
            message = (
                f"Selected {allow_listed_note}{len(discovered)} of {eligible_label} "
                f"Drops-enabled live channels for '{game_name}' "
                f"(limit: {max_results}, sort: {sort_key}{kept_note})"
            )
        else:
            message = (
                f"Found {len(usernames)} live channels for '{game_name}' "
                f"(limit: {max_results}, sort: {sort_key})"
            )
        self.__log_category(
            message,
            extra={"emoji": ":satellite_antenna:"},
        )
        if drops_enabled is True and not usernames and has_watch_reward:
            self.__log_category(
                f"No Drops-enabled live channel for '{game_name}': searching "
                "every live channel, which its reward campaign counts",
                extra={"emoji": ":satellite:"},
            )
            return self.get_live_streamers_for_category(
                category,
                drops_enabled=True,
                limit=limit,
                sort_by=sort_by,
                respect_campaign_restrictions=respect_campaign_restrictions,
                ignore_drops_tag=True,
            )
        return usernames

    @staticmethod
    def __order_stream_candidates(stream_candidates, sort_key):
        """Order discovered streams by the configured category sort."""
        if sort_key == "VIEWERS_ASC":
            return sorted(stream_candidates, key=lambda x: x.get("viewer_count", 0))
        if sort_key == "VIEWERS_DESC":
            return sorted(
                stream_candidates,
                key=lambda x: x.get("viewer_count", 0),
                reverse=True,
            )
        if sort_key == "STARTED_AT_ASC":
            return sorted(stream_candidates, key=lambda x: x.get("started_at") or "")
        if sort_key == "STARTED_AT_DESC":
            return sorted(
                stream_candidates,
                key=lambda x: x.get("started_at") or "",
                reverse=True,
            )
        if sort_key == "RANDOM":
            shuffled = list(stream_candidates)
            random.shuffle(shuffled)
            return shuffled
        return list(stream_candidates)

    def __live_stream_for(self, login):
        """The channel's current stream, or None when it is offline.

        Raises CategoryLookupFailedException when the request itself failed:
        the channel's state is then unknown, which is not the same as offline.
        """
        response = self.__helix_get("streams", {"user_login": login, "first": 1})
        if self.__helix_request_failed(response):
            raise CategoryLookupFailedException(
                f"Twitch live-stream lookup for '{login}' failed"
            )
        stream = (response.get("data") or [None])[0]
        return stream if isinstance(stream, dict) else None

    def __is_live_in_game(self, login, game_id, live_logins):
        """Whether a channel is live in game_id: True, False, or None when its
        lookup failed and that is unknown. live_logins are the channels
        discovery already found live in the game; any other channel is looked
        up separately. The channel is the current Drops pick, so the caller
        may keep it on None (see __unverified_pick_eligibility): retiring it
        on missing information is exactly the churn __keep_drop_pick exists
        to prevent."""
        if login in live_logins:
            return True
        try:
            stream = self.__live_stream_for(login)
        except CategoryLookupFailedException as error:
            self.__log_category(
                f"Live check for Drops pick '{login}' failed: {error}",
                extra={"emoji": ":warning:"},
            )
            return None
        return stream is not None and str(stream.get("game_id") or "") == str(game_id)

    def __has_positive_eligibility(self, game_slug, login):
        eligibility = self.category_campaign_eligibility.get((game_slug, login))
        return eligibility is not None and eligibility[0] > 0

    def __unverified_pick_eligibility(self, game_slug, login):
        """The eligibility to carry over for a Drops pick kept although its
        live check failed, or None when it must not be kept that way: it has
        no positive eligibility in this game, or the previous refresh already
        kept it unverified, so a check that keeps failing cannot keep it (and
        re-seed its eligibility) indefinitely."""
        key = (game_slug, login)
        if key in (getattr(self, "unverified_drop_picks", None) or ()):
            return None
        # One read: another thread may replace the mapping between two.
        eligibility = self.category_campaign_eligibility.get(key)
        if eligibility is None or eligibility[0] <= 0:
            return None
        return eligibility

    @staticmethod
    def __keep_drop_pick(usernames, drop_pick, limit):
        """Keep the current Drops pick among discovery's results.

        Discovery's top results rotate between refreshes in categories with
        many small channels, so a pick missing from them was retired and
        replaced at nearly every refresh. Keeping it in the results, in place
        of the last one so the limit still holds, lets it go through the same
        eligibility checks as every other discovered channel.
        """
        if drop_pick is None or drop_pick in usernames:
            return usernames
        if limit is not None:
            if limit <= 0:
                return usernames
            usernames = usernames[: limit - 1]
        return usernames + [drop_pick]

    @staticmethod
    def __keep_incumbents(usernames, incumbents, limit):
        """The discovered share of the limit with the incumbents first.

        A RANDOM sort's draw differs every refresh, so the channels already
        tracked from it were retired and replaced while still live with Drops
        (#515). The incumbents (already checked admissible, in the caller's
        order) take the first places and the draw, usernames, fills the rest;
        none goes past the limit. The Drops pick is applied afterwards and can
        still take the last place (__keep_drop_pick).
        """
        limit = max(limit, 0)
        kept = list(dict.fromkeys(incumbents))[:limit]
        kept_set = set(kept)
        fill = [username for username in usernames if username not in kept_set]
        return kept + fill[: limit - len(kept)]

    def __logins_live_in_game(self, logins, game_id, game_name):
        """Which of logins Helix shows live in game_id, looked up in batches
        of 100 (one request for a RANDOM sort's incumbents in practice).

        Only an incumbent the Helix pages for the game did not list is looked
        up here (see admissible_incumbents in get_live_streamers_for_category).
        A malformed login cannot be live and would get the whole batch
        rejected, so it is left out. A failed or rejected batch confirms none
        of its channels and ends the lookup: those channels are then not kept,
        as before #515, rather than kept on the directory's word alone."""
        live = set()
        queried = [login for login in logins if TWITCH_LOGIN_PATTERN.fullmatch(login)]
        for login_chunk in create_chunks(queried, 100):
            response = self.__helix_get(
                "streams", {"user_login": login_chunk, "first": 100}
            )
            if self.__helix_request_failed(response) or "rejected_status" in response:
                self.__log_category(
                    f"Live check for channels tracked from '{game_name}' failed; "
                    "drawing their places at random instead",
                    extra={"emoji": ":warning:"},
                )
                break
            chunk_logins = set(login_chunk)
            for stream in response.get("data", []) or []:
                login = (stream.get("user_login") or "").lower().strip()
                if login in chunk_logins and str(stream.get("game_id") or "") == str(
                    game_id
                ):
                    live.add(login)
        return live

    def __get_live_restricted_campaign_streamers(
        self,
        campaigns,
        game_id,
        game_name,
        drops_enabled=True,
        target_per_campaign=20,
        max_total=None,
        campaign_logins_by_campaign=None,
        campaign_login_sets_by_campaign=None,
        unvetted_pick=None,
    ):
        """Live channels from the campaigns' allow-lists, most widely eligible
        first, plus each one's (eligible campaigns, total campaigns), plus
        (login, carried eligibility) for a Drops pick whose live check failed,
        else None; carried is None when the pick must not be kept (see
        __unverified_pick_eligibility). That pick is not among the channels:
        it takes no slot, and the caller appends a kept one after every
        limit. Recording the eligibility is
        left to the caller, which may merge these with channels discovered
        for campaigns open to every channel.

        unvetted_pick is the Drops pick when it is looked up although the
        Drops-enabled directory that vetted the other logins did not list it.
        Found live in this game, it is kept only when its channel lists a
        campaign for the game (one channel-campaign request); when that
        request goes unanswered it is returned like a pick whose live check
        failed.

        campaigns must already exclude catalog records without a channel list
        (see __campaign_channels_unknown); campaign_logins_by_campaign is
        __campaign_logins_by_campaign(campaigns), passed in when the caller has
        built it, along with campaign_login_sets_by_campaign, the same entries
        as sets. When max_total caps the result, the cap is filled round-robin
        across restricted campaigns so each one with a live channel keeps at
        least one slot."""
        if campaign_logins_by_campaign is None:
            campaign_logins_by_campaign = self.__campaign_logins_by_campaign(campaigns)
            campaign_login_sets_by_campaign = None
        if campaign_login_sets_by_campaign is None:
            campaign_login_sets_by_campaign = [
                None if logins is None else set(logins)
                for logins in campaign_logins_by_campaign
            ]
        campaign_login_lists = [
            logins for logins in campaign_logins_by_campaign if logins
        ]
        campaign_logins = [
            logins for logins in campaign_login_sets_by_campaign if logins
        ]
        overlap_counts = {}
        first_seen = {}
        # A login's earliest position in any allow-list: ranking by it after
        # overlap interleaves the campaigns, so a small campaign's channels are
        # reached in the first chunks instead of after a big campaign's list.
        list_position = {}
        for logins in campaign_login_lists:
            for position, login in enumerate(logins):
                overlap_counts[login] = overlap_counts.get(login, 0) + 1
                if login not in first_seen:
                    first_seen[login] = len(first_seen)
                list_position[login] = min(list_position.get(login, position), position)
        ranked_logins = sorted(
            overlap_counts,
            key=lambda login: (
                -overlap_counts[login],
                list_position[login],
                first_seen[login],
            ),
        )

        game_slug = self.__slugify(game_name)

        def campaign_eligibility_of(login):
            return self.__campaign_eligibility(login, campaign_login_sets_by_campaign)

        # A malformed login would make Helix reject (HTTP 400) the whole batch
        # holding it, hiding every other channel there, and cannot be a live
        # channel anyway: leave it out of the lookup and count it as checked.
        queried_logins = [
            login for login in ranked_logins if TWITCH_LOGIN_PATTERN.fullmatch(login)
        ]
        live_streams = {}
        checked_logins = set(ranked_logins).difference(queried_logins)
        drop_pick = getattr(self, "last_drop_pick_streamer", None)
        # Chunks fetched after the cap was met while some campaign still had
        # no live channel; bounded so a big, fully offline allow-list cannot
        # page through every login on each refresh.
        chunks_past_cap = 0
        allow_cross_category = game_slug == "special-events"

        def select_usernames():
            """The channels to return from live_streams as found so far: up to
            target_per_campaign per restricted campaign, one campaign per
            round so a cap reaches every campaign, most widely eligible first,
            with the Drops pick kept when it is live."""
            sorted_live_streams = sorted(
                live_streams.values(),
                key=lambda stream: stream.get("viewer_count", 0),
                reverse=True,
            )
            eligible_campaign_counts = {
                login: campaign_eligibility_of(login)[0] for login in live_streams
            }
            # Each restricted campaign's live channels, most viewers first, up to
            # the per-campaign target.
            per_campaign = []
            for logins in campaign_logins:
                campaign_streams = []
                for stream in sorted_live_streams:
                    login = (stream.get("user_login") or "").lower().strip()
                    if login in logins:
                        campaign_streams.append(login)
                        if len(campaign_streams) >= target_per_campaign:
                            break
                per_campaign.append(campaign_streams)
            usernames = []
            selected = set()
            # Take one channel per campaign per round, so a cap cannot spend every
            # slot on the first campaign and leave a later one with none.
            positions = [0] * len(per_campaign)
            while max_total is None or len(usernames) < max_total:
                added = False
                for index, campaign_streams in enumerate(per_campaign):
                    while positions[index] < len(campaign_streams):
                        login = campaign_streams[positions[index]]
                        positions[index] += 1
                        if login not in selected:
                            selected.add(login)
                            usernames.append(login)
                            added = True
                            break
                    if max_total is not None and len(usernames) >= max_total:
                        break
                if not added:
                    break
            usernames.sort(key=lambda login: -eligible_campaign_counts.get(login, 0))
            if drop_pick in live_streams and drop_pick not in usernames:
                if max_total is None or len(usernames) < max_total:
                    usernames.append(drop_pick)
                elif max_total > 0:
                    # Make room by evicting, from the end, a channel whose
                    # campaigns all keep another channel (the pick included), so
                    # keeping the pick never costs a campaign its only channel.
                    kept = usernames + [drop_pick]

                    def replaceable(login):
                        return all(
                            any(other != login and other in logins for other in kept)
                            for logins in campaign_logins
                            if login in logins
                        )

                    victim = next(
                        (login for login in reversed(usernames) if replaceable(login)),
                        usernames[-1],
                    )
                    usernames.remove(victim)
                    usernames.append(drop_pick)
            return usernames

        # (login, carried eligibility) of a Drops pick whose live or campaign
        # check failed; see the docstring.
        unverified_pick = None
        unvetted_pick_checked = False

        def confirm_unvetted_pick():
            """Keep an unvetted pick found live in live_streams only when its
            channel lists a campaign for this game. Runs as soon as the pick
            is found, so a pick left out never counts toward the batching's
            stopping conditions, and asks Twitch at most once."""
            nonlocal unverified_pick, unvetted_pick_checked
            if (
                unvetted_pick is None
                or unvetted_pick_checked
                or unvetted_pick not in live_streams
            ):
                return
            unvetted_pick_checked = True
            # The directory did not list the pick, and an allow-list says who
            # may earn a campaign, not whose stream has Drops enabled. Ask
            # Twitch which campaigns the channel itself offers, as for a
            # forced category streamer the directory omits.
            pick_stream = live_streams.pop(unvetted_pick)
            channel_id = str(pick_stream.get("user_id") or "")
            channel_campaigns, _, answered = (
                self.__get_campaigns_from_channel_id(channel_id)
                if channel_id
                else ([], False, False)
            )
            if not answered:
                # Unknown, as after a failed live check: the caller keeps the
                # pick for this refresh only, outside every limit.
                carried = self.__unverified_pick_eligibility(game_slug, unvetted_pick)
                if carried is not None:
                    self.__log_category(
                        f"Keeping Drops pick '{unvetted_pick}' although its "
                        "Drops campaign check failed",
                        extra={"emoji": ":warning:"},
                    )
                unverified_pick = (unvetted_pick, carried)
            elif any(
                # The lookup can add the stored quests for the game, which
                # every channel in the category earns: a quest does not show
                # that this stream has Drops enabled.
                not is_watch_reward_campaign(campaign)
                and self.__campaign_is_for_game(campaign, game_id, game_slug)
                for campaign in channel_campaigns
            ):
                live_streams[unvetted_pick] = pick_stream
            else:
                self.__log_category(
                    f"Leaving out Drops pick '{unvetted_pick}': it is live in "
                    f"'{game_name}' but Twitch lists no '{game_name}' Drops "
                    "campaign on that channel",
                    extra={"emoji": ":no_entry:"},
                )

        for login_chunk in create_chunks(queried_logins, 100):
            response = self.__helix_get(
                "streams", {"user_login": login_chunk, "first": 100}
            )
            if self.__helix_request_failed(response):
                # The category stays unevaluated (nothing is retired for it),
                # but the live channels found so far are still added, chosen
                # the same way as a complete lookup's (an unvetted pick among
                # them was confirmed when its batch came back).
                partial_usernames = select_usernames()
                if partial_usernames:
                    self.__replace_category_campaign_eligibility(
                        game_slug,
                        {
                            login: campaign_eligibility_of(login)
                            for login in partial_usernames
                        },
                        keep_undiscovered=True,
                    )
                raise CategoryLookupFailedException(
                    f"Twitch live-stream lookup for '{game_name}' campaign "
                    "channels failed",
                    game_slug=game_slug,
                    usernames=partial_usernames,
                )
            if "rejected_status" not in response:
                # A rejected batch was not looked at, so a Drops pick in it
                # still gets its own lookup below.
                checked_logins.update(login_chunk)
            for stream in response.get("data", []) or []:
                if not allow_cross_category and str(stream.get("game_id") or "") != str(
                    game_id
                ):
                    continue
                login = (stream.get("user_login") or "").lower().strip()
                if login:
                    live_streams[login] = stream
            confirm_unvetted_pick()

            if all(
                len(logins.intersection(live_streams)) >= target_per_campaign
                for logins in campaign_logins
            ):
                break
            if max_total is not None and len(live_streams) >= max_total:
                # Past the cap, keep looking only while some campaign has
                # neither a live channel nor its whole allow-list checked.
                if all(
                    logins <= checked_logins or logins.intersection(live_streams)
                    for logins in campaign_logins
                ):
                    break
                chunks_past_cap += 1
                if chunks_past_cap >= 2:
                    break

        # The pick only needs its own lookup when the chunked search stopped
        # before reaching it; a pick it did check and not find is offline.
        if (
            drop_pick in overlap_counts
            and drop_pick not in live_streams
            and drop_pick not in checked_logins
        ):
            try:
                pick_stream = self.__live_stream_for(drop_pick)
            except CategoryLookupFailedException as error:
                pick_stream = None
                # Unknown, not offline: the caller keeps the pick for this
                # refresh outside every limit. The pick is global, so only
                # when it was already eligible in this game: being on one of
                # its allow-lists says nothing about what it streams.
                carried = self.__unverified_pick_eligibility(game_slug, drop_pick)
                if carried is not None:
                    self.__log_category(
                        f"Keeping Drops pick '{drop_pick}' although its live "
                        f"check failed: {error}",
                        extra={"emoji": ":warning:"},
                    )
                unverified_pick = (drop_pick, carried)
            if pick_stream is not None and (
                allow_cross_category
                or str(pick_stream.get("game_id") or "") == str(game_id)
            ):
                live_streams[drop_pick] = pick_stream

        confirm_unvetted_pick()

        usernames = select_usernames()
        self.__log_category(
            f"Checked {len(checked_logins)}/{len(ranked_logins)} campaign-restricted "
            f"channels for '{game_name}'; selected {len(usernames)} live across "
            f"{len(campaign_logins)} allow-listed campaigns",
            extra={"emoji": ":satellite_antenna:"},
        )
        return (
            usernames,
            {login: campaign_eligibility_of(login) for login in usernames},
            unverified_pick,
        )

    @staticmethod
    def __campaign_eligibility(login, campaign_logins_by_campaign):
        """(campaigns this login can earn, total campaigns): every campaign
        open to all channels plus each allow-list that names the login, given
        __campaign_logins_by_campaign's one entry per campaign (callers pass
        the entries as sets so membership is cheap)."""
        eligible = sum(
            1
            for logins in campaign_logins_by_campaign
            if logins is None or login in logins
        )
        return eligible, len(campaign_logins_by_campaign)

    def __campaign_is_for_game(self, campaign, game_id, game_slug: str) -> bool:
        """Whether a channel-advertised campaign belongs to the given game,
        by its ID when Twitch sent one, else by its name."""
        if is_watch_reward_campaign(campaign):
            # A reward campaign belongs to every category it counts in, not
            # only the one its record names.
            return (
                with_reward_category(
                    campaign,
                    game_id=game_id,
                    game_slugs={game_slug},
                    slugify=self.__slugify,
                )
                is not None
            )
        game = campaign.get("game") if isinstance(campaign, dict) else None
        if not isinstance(game, dict):
            return False
        if game.get("id") is not None:
            return str(game.get("id")) == str(game_id)
        return (
            self.__slugify(game.get("displayName") or game.get("name") or "")
            == game_slug
        )

    def __get_game_directory_slug(self, game_id) -> Optional[str]:
        """Twitch's directory slug for a game, by its Helix ID, or None when
        Twitch did not answer. A renamed game keeps its original slug
        ('Hunt: Showdown 1896' is 'hunt-showdown'), so it cannot be derived
        from the current name. Only an answer is cached: a failed lookup is
        tried again on the next refresh."""
        game_id = str(game_id)
        slugs = getattr(self, "game_directory_slugs", None)
        if slugs is None:
            slugs = self.game_directory_slugs = {}
        if game_id in slugs:
            return slugs[game_id]
        request = copy.deepcopy(GQLOperations.GameSlug)
        request["variables"] = {"id": game_id}
        try:
            response = self.gql.post_gql_request_raw("GameSlug", request)
        except RetryError as error:
            logger.debug(f"Error loading the directory slug of game {game_id}: {error}")
            return None
        game = (
            (response.get("data") or {}).get("game")
            if isinstance(response, dict)
            else None
        )
        if not isinstance(game, dict) or str(game.get("id") or "") != game_id:
            return None
        slug = str(game.get("slug") or "").strip()
        if not slug:
            return None
        slugs[game_id] = slug
        return slug

    def __request_drops_directory(
        self, request_slug: str, game_slug: str, cursor=None, drops_tag: bool = True
    ) -> dict:
        """One page of the game's live channels: those with the Drops tag,
        or every channel when drops_tag is False."""
        request = copy.deepcopy(GQLOperations.DirectoryPage_Game)
        request["variables"] = {
            "slug": request_slug,
            "sortTypeIsRecency": False,
            "limit": DROPS_DIRECTORY_LIMIT,
            "includeIsDJ": False,
            "options": {
                "sort": "RELEVANCE",
                "recommendationsContext": {"platform": "web"},
                "tags": [DROP_ID] if drops_tag else [],
            },
        }
        if cursor:
            request["variables"]["cursor"] = cursor
        try:
            response = self.gql.post_gql_request_raw("DirectoryPage_Game", request)
        except RetryError as error:
            # The request layer already logged the failure and the caller
            # reports its consequence. An empty set would read as "no
            # Drops-enabled channel is live", which is exactly what the caller
            # must not conclude here.
            logger.debug(f"Error loading Drops directory for {game_slug}: {error}")
            raise CategoryLookupFailedException(
                f"Twitch Drops directory for '{game_slug}' failed to load",
                game_slug=game_slug,
            ) from error
        return response

    def __get_drops_enabled_directory(
        self, game_slug: str, game_id=None, channels=None
    ) -> Tuple[set, bool]:
        """The game's Drops-enabled live channels, and whether that is all of
        them: an error-free page of a game Twitch found, for which Twitch
        reports no next page. A page's length proves nothing: Twitch can
        return fewer channels than requested while more remain. Given the
        game's Helix ID, the page must also be that game's: a slug built from
        its name can belong to another game, or to none. Twitch is then asked
        for the game's own slug, and the directory is loaded again under it.
        game_slug stays the key failures are reported under.

        channels, a list when given, gets (channel ID, login) for each
        channel listed with both, once each, in the directory's order."""

        def note_channels(page_edges):
            if channels is None:
                return
            for edge in page_edges:
                login = edge_login(edge)
                if not login:
                    continue
                # edge_login found the broadcaster.
                channel_id = str(edge["node"]["broadcaster"].get("id") or "")
                if channel_id and all(login != known for _, known in channels):
                    channels.append((channel_id, login))

        request_slug = game_slug
        if game_id is not None:
            request_slug = (getattr(self, "game_directory_slugs", None) or {}).get(
                str(game_id), game_slug
            )
        response = self.__request_drops_directory(request_slug, game_slug)
        game = (response.get("data") or {}).get("game")
        directory_slug = request_slug
        # Look the slug up again only on proof the page is not this game's (no
        # game, or another ID). This is deliberately weaker than game_matches
        # below, which needs proof it is: a page without an ID triggers
        # neither the lookup nor a "complete" verdict.
        if (
            game_id is not None
            and not response.get("errors")
            and (
                game is None
                or (
                    isinstance(game, dict)
                    and game.get("id") is not None
                    and str(game.get("id")) != str(game_id)
                )
            )
        ):
            # A remembered slug that stopped matching is looked up again.
            (getattr(self, "game_directory_slugs", None) or {}).pop(str(game_id), None)
            resolved_slug = self.__get_game_directory_slug(game_id)
            if resolved_slug and resolved_slug != request_slug:
                self.__log_drop_check(
                    f"Twitch lists '{game_slug}' under the directory slug "
                    f"'{resolved_slug}'",
                    level=logging.DEBUG,
                )
                response = self.__request_drops_directory(resolved_slug, game_slug)
                game = (response.get("data") or {}).get("game")
                directory_slug = resolved_slug

        def edge_login(edge):
            node = edge.get("node") if isinstance(edge, dict) else None
            broadcaster = node.get("broadcaster") if isinstance(node, dict) else None
            if not isinstance(broadcaster, dict):
                return ""
            return str(broadcaster.get("login") or "").lower().strip()

        def read_page(page_game):
            """The page's edges (None when Twitch sent no list), whether
            Twitch reports a next page, and the cursor to ask for it."""
            streams = page_game.get("streams") if isinstance(page_game, dict) else None
            page_edges = streams.get("edges") if isinstance(streams, dict) else None
            if not isinstance(page_edges, list):
                page_edges = None
            page_info = streams.get("pageInfo") if isinstance(streams, dict) else None
            page_has_next = (
                page_info.get("hasNextPage") if isinstance(page_info, dict) else None
            )
            last_edge = page_edges[-1] if page_edges else None
            page_cursor = (
                last_edge.get("cursor") if isinstance(last_edge, dict) else None
            )
            return page_edges, page_has_next, page_cursor

        edges, has_next_page, next_cursor = read_page(game)
        edges_listed = edges is not None
        edges = edges if edges_listed else []

        logins = [edge_login(edge) for edge in edges]
        # Raw requests retain GraphQL errors even when HTTP succeeded. Twitch
        # often reports a non-fatal error next to a complete list, which is
        # still usable; an error that left the list missing, or nulled some
        # of its entries, cannot establish that the missing channels are not
        # Drops-enabled.
        if response.get("errors") and (not edges_listed or not all(logins)):
            raise CategoryLookupFailedException(
                f"Twitch Drops directory for '{game_slug}' returned GraphQL errors",
                game_slug=game_slug,
            )
        game_matches = game_id is None or (
            isinstance(game, dict) and str(game.get("id") or "") == str(game_id)
        )
        complete = (
            edges_listed
            and game_matches
            and not response.get("errors")
            and has_next_page is False
        )
        found = {login for login in logins if login}
        if game_matches:
            note_channels(edges)

        # A busy game lists more Drops-enabled channels than one page holds.
        # Follow Twitch's cursor for a few more pages so discovery can pick
        # channels beyond the first 100. Twitch re-ranks the directory between
        # requests, so later pages can repeat channels from earlier ones and
        # skip others: the merged set is a larger sample, never proof of the
        # full list, and so never "complete". A later page that fails only
        # ends the paging; the channels already found stay usable.
        pages = 1
        while (
            has_next_page is True
            and next_cursor
            and game_matches
            and edges_listed
            and pages < DROPS_DIRECTORY_MAX_PAGES
        ):
            try:
                page_response = self.__request_drops_directory(
                    directory_slug, game_slug, cursor=next_cursor
                )
            except CategoryLookupFailedException:
                break
            pages += 1
            page_game = (page_response.get("data") or {}).get("game")
            if (
                not isinstance(page_game, dict)
                or game_id is not None
                and str(page_game.get("id") or "") != str(game_id)
            ):
                break
            page_edges, has_next_page, page_cursor = read_page(page_game)
            if page_edges is None:
                break
            page_logins = [edge_login(edge) for edge in page_edges]
            if page_response.get("errors") and not all(page_logins):
                break
            found.update(login for login in page_logins if login)
            note_channels(page_edges)
            if not page_cursor or page_cursor == next_cursor:
                break
            next_cursor = page_cursor

        if pages > 1:
            self.__log_drop_check(
                f"Read {pages} pages of the Drops directory for '{game_slug}': "
                f"{len(found)} channels",
                level=logging.DEBUG,
            )
        return found, complete

    def __normalize_category_sort(self, sort_by: Any) -> str:
        if sort_by is None:
            return "VIEWERS_DESC"

        # Support enum values (CategorySort.VIEWERS_DESC) and plain strings ("VIEWERS_DESC").
        sort_name = getattr(sort_by, "name", str(sort_by))
        sort_name = sort_name.upper().strip()
        if "." in sort_name:
            sort_name = sort_name.split(".")[-1]

        allowed = {
            "ORDER",
            "VIEWERS_DESC",
            "VIEWERS_ASC",
            "STARTED_AT_DESC",
            "STARTED_AT_ASC",
            "RANDOM",
        }
        return sort_name if sort_name in allowed else "VIEWERS_DESC"

    def update_raid(self, streamer, raid):
        if streamer.raid != raid:
            streamer.raid = raid
            if streamer.is_watching is not True:
                return
            try:
                self.gql.join_raid(raid.raid_id)
                logger.info(
                    f"Joining raid from {streamer} to {raid.target_login}!",
                    extra={"emoji": ":performing_arts:", "event": Events.JOIN_RAID},
                )
            except RetryError as error:
                logger.error(f"Error joining raid from {streamer} to {raid}: {error}")

    def viewer_is_mod(self, streamer):
        try:
            response = self.gql.mod_view_channel(streamer.username)
            streamer.viewer_is_mod = response.is_moderator is True
        except RetryError as error:
            logger.error(f"Unable to load moderator status for {streamer}: {error}")
            streamer.viewer_is_mod = False

    def initialize_streamers_context(self, streamers, max_workers=10):
        """Load initial points and online state concurrently.

        Results are applied directly to each streamer, while the returned set lets
        the caller remove only streamers whose initialization failed.
        """
        if not streamers:
            return set()

        failed_streamers = set()
        # Resolve the account ID before worker threads call update_stream(). A cache
        # miss uses TwitchLogin's shared requests.Session, which is not thread-safe.
        try:
            self.twitch_login.get_user_id()
        except Exception:
            logger.error(
                "Failed to preload user ID; initializing streamer contexts " "serially",
                exc_info=True,
            )
            max_workers = 1

        def load_context(streamer):
            time.sleep(random.uniform(0.15, 0.35))
            self.load_channel_points_context(streamer)
            self.check_streamer_online(streamer)

        workers = max(1, min(max_workers, len(streamers)))
        with ThreadPoolExecutor(
            max_workers=workers, thread_name_prefix="Streamer context"
        ) as executor:
            futures = {
                executor.submit(load_context, streamer): streamer
                for streamer in streamers
            }
            for future in as_completed(futures):
                streamer = futures[future]
                try:
                    future.result()
                except StreamerDoesNotExistException:
                    failed_streamers.add(streamer.username)
                    logger.info(
                        f"Streamer {streamer.username} does not exist",
                        extra={"emoji": ":cry:"},
                    )
                except Exception:
                    failed_streamers.add(streamer.username)
                    logger.error(
                        f"Failed to initialize streamer {streamer.username}",
                        exc_info=True,
                    )

        return failed_streamers

    # === 'GLOBALS' METHODS === #
    # Create chunk of sleep of speed-up the break loop after CTRL+C
    def __chuncked_sleep(self, seconds, chunk_size=3):
        sleep_time = max(seconds, 0) / chunk_size
        for i in range(0, chunk_size):
            time.sleep(sleep_time)
            if self.running is False:
                break

    def __check_connection_handler(self, chunk_size):
        # The success rate It's very hight usually. Why we have failed?
        # Check internet connection ...
        while self.running and internet_connection_available() is False:
            random_sleep = random.randint(1, 3)
            logger.warning(
                f"No internet connection available! Retry after {random_sleep}m"
            )
            self.__chuncked_sleep(random_sleep * 60, chunk_size=chunk_size)

    # Request for Integrity Token
    # Twitch needs Authorization, Client-Id, X-Device-Id to generate JWT which is used for authorize gql requests
    # Regenerate Integrity Token 5 minutes before expire
    """def post_integrity(self):
        if (
            self.integrity_expire - datetime.now().timestamp() * 1000 > 5 * 60 * 1000
            and self.integrity is not None
        ):
            return self.integrity
        try:
            response = requests.post(
                GQLOperations.integrity_url,
                json={},
                headers={
                    "Authorization": f"OAuth {self.twitch_login.get_auth_token()}",
                    "Client-Id": self.__client_id(),
                    "Client-Session-Id": self.client_session,
                    "Client-Version": self.update_client_version(),
                    "User-Agent": self.user_agent,
                    "X-Device-Id": self.device_id,
                },
            )
            logger.debug(
                f"Data: [], Status code: {response.status_code}, Content: {response.text}"
            )
            self.integrity = response.json().get("token", None)
            # logger.info(f"integrity: {self.integrity}")

            if self.isBadBot(self.integrity) is True:
                logger.info(
                    "Uh-oh, Twitch has detected this miner as a \"Bad Bot\". Don't worry.")

            self.integrity_expire = response.json().get("expiration", 0)
            # logger.info(f"integrity_expire: {self.integrity_expire}")
            return self.integrity
        except requests.exceptions.RequestException as e:
            logger.error(f"Error with post_integrity: {e}")
            return self.integrity

    # verify the integrity token's contents for the "is_bad_bot" flag
    def isBadBot(self, integrity):
        stripped_token: str = self.integrity.split('.')[2] + "=="
        messy_json: str = urlsafe_b64decode(
            stripped_token.encode()).decode(errors="ignore")
        match = re.search(r'(.+)(?<="}).+$', messy_json)
        if match is None:
            # raise MinerException("Unable to parse the integrity token")
            logger.info("Unable to parse the integrity token. Don't worry.")
            return
        decoded_header = json.loads(match.group(1))
        # logger.info(f"decoded_header: {decoded_header}")
        if decoded_header.get("is_bad_bot", "false") != "false":
            return True
        else:
            return False"""

    def update_client_version(self):
        try:
            response = HttpSession.get(URL, timeout=(5, 20))
            if response.status_code != 200:
                logger.debug(
                    f"Error with update_client_version: {response.status_code}"
                )
                return self.client_version
            matcher = re.search(self.twilight_build_id_pattern, response.text)
            if not matcher:
                logger.debug("Error with update_client_version: no match")
                return self.client_version
            self.client_version = matcher.group(1)
            self.gql.client_session.version = self.client_version
            logger.debug(f"Client version: {self.client_version}")
            return self.client_version
        except requests.exceptions.RequestException as e:
            logger.error(f"Error with update_client_version: {e}")
            return self.client_version

    @staticmethod
    def _has_pending_watch_streak(streamer):
        # The streamer state is authoritative here. A short restart that
        # continues an already-claimed Twitch stream clears
        # watch_streak_missing in Streamer.set_online(), while a continuation
        # that was not claimed yet stays pending and can be watched at once.
        settings = getattr(streamer, "settings", None)
        stream = getattr(streamer, "stream", None)
        return (
            getattr(settings, "watch_streak", False) is True
            and getattr(stream, "watch_streak_missing", False) is True
        )

    @classmethod
    def _watching_for_streak(cls, streamer, selected_by_streak):
        """Is a pending watch streak why this channel holds its slot?

        Only when the streak decides it: Priority.STREAK filled the slot, the
        channel is streak_only, or its points_limit is reached and the streak
        is what lets it be watched. Otherwise it would be watched anyway.
        """
        if cls._has_pending_watch_streak(streamer) is not True:
            return False
        return (
            selected_by_streak is True
            or cls._is_streak_only(streamer) is True
            or cls._has_reached_points_limit(streamer)
        )

    @staticmethod
    def _is_streak_only(streamer):
        settings = getattr(streamer, "settings", None)
        return getattr(settings, "streak_only", False) not in (None, False)

    @staticmethod
    def _streak_only_watch_window(streamer):
        # streak_only accepts a Boolean (STREAK_ONLY_WATCH_MINUTES per
        # broadcast) or an integer minute count; the dashboard writes the
        # Boolean, config.py can set a custom window.
        streak_only = getattr(getattr(streamer, "settings", None), "streak_only", False)
        return streak_only if type(streak_only) is int else STREAK_ONLY_WATCH_MINUTES

    def _streak_worth_watching(self, streamer):
        # A streamer's pending streak is worth a slot for anyone, but a
        # streak-only channel only needs the first minutes of a broadcast to
        # advance a multi-broadcast streak: stop camping the whole stream
        # until Twitch finally pays out on the last broadcast.
        if not self._has_pending_watch_streak(streamer):
            return False
        if self._is_streak_only(streamer) is not True:
            return True
        minutes = getattr(getattr(streamer, "stream", None), "minute_watched", 0) or 0
        return minutes < self._streak_only_watch_window(streamer)

    @staticmethod
    def _has_reached_points_limit(streamer):
        settings = getattr(streamer, "settings", None)
        points_limit = getattr(settings, "points_limit", None)
        if points_limit in (None, ""):
            return False

        try:
            points_limit = int(points_limit)
            channel_points = int(streamer.channel_points)
        except (AttributeError, TypeError, ValueError):
            return False

        return points_limit >= 0 and channel_points >= points_limit

    def _poll_stream_segments(self, streamer, drop_stream):
        """Request the watched stream's HLS segments so Twitch counts watch time.

        Twitch only credits Drop progress while a stream's media segments are
        requested, so this polls the (cached) media playlist and HEADs every
        new segment, but only for streams with Drops to earn. ``drop_stream``
        is the watch loop's own Drops decision for this stream (the one used
        to fill the Drops slot), so category, wildcard and badge picks whose
        Stream campaigns Twitch did not populate are still covered. The poll
        runs on a background thread so slow Twitch or CDN responses never
        delay the watch loop. State is kept per streamer and reset when the broadcast
        changes; missing on lightweight test doubles, where it is a no-op.
        Unexpected errors are logged and swallowed so they cannot abort the
        remaining streamers in the watch cycle.
        """
        watchers = getattr(self, "stream_segment_watchers", None)
        gql = getattr(self, "gql", None)
        if watchers is None or gql is None:
            return

        if drop_stream is not True:
            return

        try:
            stream = getattr(streamer, "stream", None)
            broadcast_id = getattr(stream, "broadcast_id", None)
            watcher = watchers.get(streamer.username)
            if watcher is None or not watcher.matches_broadcast(broadcast_id):
                if watcher is not None:
                    watcher.close()
                watcher = StreamSegmentWatcher(
                    streamer.username,
                    gql,
                    self.user_agent,
                    broadcast_id=broadcast_id,
                )
                watchers[streamer.username] = watcher
            watcher.start_poll()
        except Exception:
            logger.warning(
                f"Unable to request stream segments for {streamer}",
                exc_info=True,
                extra={"emoji": ":warning:"},
            )

    def _forget_idle_stream_segment_watchers(self, now=None):
        """Drop segment watchers that have not been polled for a while.

        Streams briefly rotated out of the watched set keep their watcher, so
        a stall is still reported once rather than on every re-watch.
        """
        watchers = getattr(self, "stream_segment_watchers", None)
        if not watchers:
            return
        for username, watcher in list(watchers.items()):
            if watcher.is_idle(now):
                del watchers[username]
                watcher.close()

    def __channel_bans(self):
        bans = getattr(self, "channel_bans", None)
        if bans is None:
            bans = self.channel_bans = {}
        return bans

    def __channel_ban_active(self, streamer, now):
        """Return True when the account is known to be banned in the channel."""
        channel_id = str(getattr(streamer, "channel_id", "") or "")
        if not channel_id:
            return False
        entry = getattr(self, "channel_bans", None)
        entry = entry.get(channel_id) if entry else None
        return bool(entry and entry[0] is not None and entry[0].active(now))

    def __refresh_channel_bans(self, streamers, now):
        """Check the ban status of online channels whose check is due.

        Each answer is cached per channel id, so a channel that is discovered
        again keeps its known ban. A failed or unclear answer keeps the last
        known state and is retried a few minutes later: an outage never marks
        a channel banned.
        """
        gql = getattr(self, "gql", None)
        if gql is None:
            return
        bans = self.__channel_bans()
        due = {}
        for streamer in streamers:
            if streamer.is_online is not True:
                continue
            channel_id = str(getattr(streamer, "channel_id", "") or "")
            if not channel_id or channel_id in due:
                continue
            entry = bans.get(channel_id)
            if entry is None or entry[1] <= now:
                due[channel_id] = streamer
        if due:
            statuses = gql.channel_ban_statuses(list(due))
            for channel_id, streamer in due.items():
                previous = bans.get(channel_id)
                previous_status = previous[0] if previous else None
                status = statuses.get(channel_id)
                if status is None:
                    bans[channel_id] = (
                        previous_status,
                        now + CHANNEL_BAN_RETRY_SECONDS,
                    )
                    continue
                bans[channel_id] = (
                    status,
                    now + self.__channel_ban_recheck(status, now),
                )
                self.__log_channel_ban_change(streamer, previous_status, status)
        # Forget channels that are gone, unless a ban still applies, so a
        # channel that comes back keeps it.
        present = {
            str(getattr(streamer, "channel_id", "") or "") for streamer in streamers
        }
        for channel_id, (status, _) in list(bans.items()):
            if channel_id not in present and not (
                status is not None and status.active(now)
            ):
                bans.pop(channel_id, None)

    @staticmethod
    def __channel_ban_recheck(status, now):
        if not status.banned:
            return CHANNEL_BAN_RECHECK_SECONDS
        if status.permanent:
            return CHANNEL_BAN_PERMANENT_RECHECK_SECONDS
        if status.expires_at is None:
            return CHANNEL_BAN_RETRY_SECONDS
        # Check again once the timeout ends, so the channel comes back then.
        return min(
            max(status.expires_at - now, 60),
            CHANNEL_BAN_PERMANENT_RECHECK_SECONDS,
        )

    @staticmethod
    def __log_channel_ban_change(streamer, previous, status):
        if status.banned:
            if previous is not None and previous.same_ban(status):
                return
            if status.permanent:
                reason = "the account is banned in this channel"
            elif status.expires_at is not None:
                until = datetime.fromtimestamp(status.expires_at).strftime(
                    "%Y-%m-%d %H:%M"
                )
                reason = f"the account is timed out in this channel until {until}"
            else:
                reason = "the account is timed out in this channel"
            logger.info(
                f"Skipping {streamer.username} for points and Drops: {reason}",
                extra={"emoji": ":no_entry_sign:"},
            )
        elif previous is not None and previous.banned:
            logger.info(
                f"{streamer.username} can be watched again: the account is no "
                "longer banned or timed out there",
                extra={"emoji": ":white_check_mark:"},
            )

    class _MinuteWatchedLoopState:
        """State one minute-watcher cycle hands to the next:
        ``spade_url_warned`` (streamers already warned about a missing spade
        URL, so the warning is not repeated every cycle) and
        ``source_priority`` (each cycle normalizes the source order starting
        from the previous cycle's normalized list, not the caller's)."""

        __slots__ = ("spade_url_warned", "source_priority")

        def __init__(self, source_priority=None):
            # Streamers already warned about a missing spade URL, so the warning
            # is logged once per outage instead of on every watch cycle.
            self.spade_url_warned = set()
            self.source_priority = source_priority

    _MinuteWatchedSelection = MinuteWatchedSelection

    def send_minute_watched_events(
        self,
        streamers,
        priority,
        chunk_size=3,
        streams_watched=2,
        source_priority=None,
        drop_progress_stall_minutes=10,
        drop_pick_stickiness_minutes=0,
        watch_status_interval_minutes=15,
        watch_streak_max_minutes=WATCH_STREAK_MAX_MINUTES_DEFAULT,
    ):
        """Run the minute watcher until the miner stops.

        This loop owns the timing: the stop check, the exception guard and
        the per-cycle 20 s floor sleep in ``finally``.
        ``_send_minute_watched_cycle`` does one iteration.
        """
        state = self._MinuteWatchedLoopState(source_priority)
        while self.running:
            iteration_started_at = time.time()
            try:
                self._send_minute_watched_cycle(
                    streamers,
                    priority,
                    state,
                    chunk_size=chunk_size,
                    streams_watched=streams_watched,
                    drop_progress_stall_minutes=drop_progress_stall_minutes,
                    drop_pick_stickiness_minutes=drop_pick_stickiness_minutes,
                    watch_status_interval_minutes=watch_status_interval_minutes,
                    watch_streak_max_minutes=watch_streak_max_minutes,
                )
            except Exception:
                logger.error("Exception raised in send minute watched", exc_info=True)
            finally:
                # Early failures raise out of the cycle before its per-stream
                # sleeps. Keep the watcher from hammering Twitch when an
                # upstream request or persisted query fails.
                self.__chuncked_sleep(
                    20 - (time.time() - iteration_started_at),
                    chunk_size=chunk_size,
                )

    def _send_minute_watched_cycle(
        self,
        streamers,
        priority,
        state,
        *,
        chunk_size,
        streams_watched,
        drop_progress_stall_minutes,
        drop_pick_stickiness_minutes,
        watch_status_interval_minutes,
        watch_streak_max_minutes,
    ):
        """Run one polling iteration of the minute watcher: the selection
        step (``_select_minute_watched_streamers``: streamer selection and
        Drops arbitration), then the posting step
        (``_post_minute_watched``: watch-state updates, segment polls and
        the minute-watched posts with their per-stream sleeps, plus the
        idle 20 s sleep when nothing is watched).

        Exceptions from either step propagate to the caller's loop, which
        logs them and applies the cycle sleep. ``state`` (a
        ``_MinuteWatchedLoopState``) carries ``spade_url_warned`` and the
        normalized ``source_priority`` to the next cycle.
        """
        selection = self._select_minute_watched_streamers(
            streamers,
            priority,
            state,
            streams_watched=streams_watched,
            drop_progress_stall_minutes=drop_progress_stall_minutes,
            drop_pick_stickiness_minutes=drop_pick_stickiness_minutes,
            watch_streak_max_minutes=watch_streak_max_minutes,
        )
        self._post_minute_watched(
            selection,
            state,
            chunk_size=chunk_size,
            watch_status_interval_minutes=watch_status_interval_minutes,
        )

    def __report_drop_conflict(self, drop_conflict_key, drop_conflict_parts):
        """Log the minute watcher's Drops conflict (``drop_conflict_parts``)
        once per decision: only when ``drop_conflict_key`` differs from the
        last one, which is stored in ``last_drop_conflict_key``. A ``None``
        key (no conflict) resets it without logging."""
        if drop_conflict_key != getattr(self, "last_drop_conflict_key", None):
            self.last_drop_conflict_key = drop_conflict_key
            if drop_conflict_parts:
                logger.info(
                    "; ".join(drop_conflict_parts),
                    extra={"emoji": ":dart:"},
                )

    def _select_minute_watched_streamers(
        self,
        streamers,
        priority,
        state,
        *,
        streams_watched,
        drop_progress_stall_minutes,
        drop_pick_stickiness_minutes,
        watch_streak_max_minutes,
    ):
        """Choose the channels one minute-watcher cycle watches and return
        them as a ``MinuteWatchedSelection`` for ``_post_minute_watched``.
        It neither posts nor sleeps.

        These steps stay here because they are Twitch requests or Twitch
        state updates that come before any slot decision, in this order:

        - ``_reconcile_due_watch_streaks`` clears confirmed pending streaks
          before the slots are chosen;
        - the Drops stall check (``__drop_progress_streamer_cooldowns``)
          updates ``drop_watch_health`` and ``drop_cover_revoked`` and may
          log, reading the previous cycle's ``is_watching``. Its result
          feeds the eligibility filter;
        - ``check_streamer_online`` (Twitch requests) refreshes stale
          streamers before they are filtered;
        - ``__refresh_channel_bans`` (Twitch requests) updates ban state.

        The decisions themselves (the eligibility filter, the priority and
        source order, Drops stickiness, the one-Drops-slot arbitration and
        storing the normalized source order in ``state.source_priority``)
        moved to ``MinuteWatchedSelector.select``. It calls back into this
        instance through ``MinuteWatchedSelectionHooks`` at the same points
        as before, so the order of side effects is unchanged:
        ``__drops_condition`` (which may prune badge campaigns and ask for a
        stream refresh), the Drops pick state (``last_drop_pick_streamer``,
        ``drop_slot_covering_streamer``), ``__report_drop_conflict``
        (``last_drop_conflict_key`` and the Drops conflict log) and the
        category and wildcard category pick logs
        (``__log_category_drop_pick``).
        """
        now = time.time()
        # Snapshot the shared streamers list once per iteration - it can be
        # reassigned in-place (self.streamers[:] = ...) from other threads
        # (config reload / category reconciliation), and indexing into a
        # list that shrinks mid-iteration raises IndexError.
        streamers_snapshot = list(streamers)
        # A pending streak can be confirmed mid-broadcast without a
        # WATCH_STREAK event; clear it before choosing this cycle's
        # slots so it stops bypassing points_limit and priority order.
        self._reconcile_due_watch_streaks(
            streamers_snapshot, now, max_minutes=watch_streak_max_minutes
        )
        drop_progress_cooldowns = self.__drop_progress_streamer_cooldowns(
            streamers_snapshot,
            now,
            max(float(drop_progress_stall_minutes), 0) * 60,
        )
        # Refresh eligibility for every online streamer before filtering
        # streamers_index below - a category streamer excluded here for a
        # stale/negative __drops_condition result would otherwise never be
        # passed to check_streamer_online again (that used to only run for
        # streamers already in streamers_index), leaving a flaky negative
        # cached until the next full category refresh (minutes later).
        # Category streams use a tighter 2-minute gate matching the
        # underlying Stream.update_required() granularity, so a false
        # negative self-heals quickly instead of waiting up to 10 minutes.
        for i in range(0, len(streamers_snapshot)):
            if streamers_snapshot[i].is_online is not True:
                continue
            stale_after_seconds = (
                120 if is_drop_discovered(streamers_snapshot[i]) else 600
            )
            refresh_requested = getattr(
                streamers_snapshot[i].stream, "refresh_requested", None
            )
            if (callable(refresh_requested) and refresh_requested() is True) or (
                streamers_snapshot[i].stream.update_elapsed() >= stale_after_seconds
            ):
                # The last stream/eligibility update is older than the
                # staleness window for this streamer's source - refresh it
                # now instead of watching it drift further out of date.
                self.check_streamer_online(streamers_snapshot[i])

        try:
            self.__refresh_channel_bans(streamers_snapshot, now)
        except Exception as e:
            # Never let the ban check stop the watcher; channels keep
            # their last known state.
            logger.debug(f"Channel ban check failed: {e}")

        hooks = MinuteWatchedSelectionHooks(
            drop_state=self,
            slugify=self.__slugify,
            channel_ban_active=self.__channel_ban_active,
            drops_condition=self.__drops_condition,
            previous_pick_still_farming=self.__previous_pick_still_farming,
            has_reached_points_limit=self._has_reached_points_limit,
            is_streak_only=self._is_streak_only,
            streak_worth_watching=self._streak_worth_watching,
            has_pending_watch_streak=self._has_pending_watch_streak,
            in_progress_drop_needs=self.__in_progress_drop_needs,
            log_category_drop_pick=self.__log_category_drop_pick,
            report_drop_conflict=self.__report_drop_conflict,
        )
        return MinuteWatchedSelector(hooks).select(
            streamers_snapshot,
            priority,
            state,
            now=now,
            drop_progress_cooldowns=drop_progress_cooldowns,
            streams_watched=streams_watched,
            drop_progress_stall_minutes=drop_progress_stall_minutes,
            drop_pick_stickiness_minutes=drop_pick_stickiness_minutes,
        )

    def _post_minute_watched(
        self, selection, state, *, chunk_size, watch_status_interval_minutes
    ):
        """Watch the channels ``selection`` (a ``_MinuteWatchedSelection``)
        chose: update each streamer's watch state (``is_watching``, the
        stream's watch-slot hold or pause), forget idle segment watchers,
        record the History selection and the now-watching analytics, log
        the watched streamers, start the segment polls, then post minute
        watched for each chosen stream with its History attempt, Drops
        progress, prompt claim and DROP_STATUS logs and its share of the
        cycle's sleep. When nothing is chosen, it sleeps the idle 20 s.

        ``state.spade_url_warned`` carries the missing-spade-URL warnings
        to the next cycle. The selection's side effects stay in
        ``_select_minute_watched_streamers`` (see its docstring).
        """
        streamers_snapshot = selection.streamers_snapshot
        streamers_watching = selection.streamers_watching
        streamer_source = selection.streamer_source
        streak_selected_indexes = selection.streak_selected_indexes
        _is_drop_stream = selection.is_drop_stream

        watched_indexes = set(streamers_watching)
        for index, streamer in enumerate(streamers_snapshot):
            streamer.is_watching = index in watched_indexes
            if streamer.is_watching is True:
                hold = getattr(
                    getattr(streamer, "stream", None),
                    "hold_watch_slot",
                    None,
                )
                if callable(hold):
                    hold()
            else:
                # Time out of a watch slot is not watch time: the next
                # post after the channel gets a slot back starts
                # counting again instead of adding the whole gap.
                pause = getattr(
                    getattr(streamer, "stream", None),
                    "pause_minute_watched",
                    None,
                )
                if callable(pause):
                    pause()

        self._forget_idle_stream_segment_watchers()

        history_journal.JOURNAL.watch_selection(
            {
                streamers_snapshot[index].username: (
                    streamers_snapshot[index],
                    self._watch_reason(
                        streamers_snapshot[index],
                        index,
                        streamer_source,
                        streak_selected_indexes,
                    ),
                )
                for index in streamers_watching
            }
        )

        self.__save_now_watching_analytics(
            streamers_snapshot,
            streamers_watching,
            streamer_source,
            streak_selected_indexes=streak_selected_indexes,
        )

        self.__log_watched_streamers(
            streamers_snapshot,
            streamers_watching,
            streamer_source,
            is_drop_stream=_is_drop_stream,
            interval_minutes=watch_status_interval_minutes,
            streak_selected_indexes=streak_selected_indexes,
        )

        # Segment requests are what earn Drop progress now, so start
        # every watched stream's (background) poll before the
        # minute-watched requests: an unexpected error there aborts
        # the rest of this cycle and must not skip them.
        for index in streamers_watching:
            self._poll_stream_segments(
                streamers_snapshot[index], _is_drop_stream(index)
            )

        for index in streamers_watching:
            # next_iteration = time.time() + 60 / len(streamers_watching)
            next_iteration = time.time() + 20 / len(streamers_watching)

            # History credits watch time only for an accepted
            # request; every other outcome, including a skip or an
            # exception, only moves its accounting boundary.
            history_attempt = None
            try:
                streamer = streamers_snapshot[index]
                # Under the lifecycle lock, where a stream update
                # changes both: the broadcast and the token agree.
                with history_journal.lifecycle_lock(streamer.username):
                    history_attempt = (
                        streamer,
                        getattr(streamer.stream, "broadcast_id", None),
                        history_journal.JOURNAL.watch_token(streamer),
                    )
                if streamer.stream.spade_url is None:
                    # Posting to a None URL raises MissingSchema, which
                    # would abort this loop for every later streamer.
                    # check_streamer_online() retries the extraction.
                    message = f"Skipping minute watched for {streamer}: spade URL not loaded yet"
                    if streamer.username in state.spade_url_warned:
                        logger.debug(message)
                    else:
                        state.spade_url_warned.add(streamer.username)
                        logger.warning(message)
                    # The skip is this slot's attempt: move History's
                    # boundary now, not after the sleep.
                    history_journal.JOURNAL.watch_attempt(
                        history_attempt[0],
                        False,
                        broadcast_id=history_attempt[1],
                        token=history_attempt[2],
                    )
                    history_attempt = None
                    self.__chuncked_sleep(
                        next_iteration - time.time(), chunk_size=chunk_size
                    )
                    continue
                state.spade_url_warned.discard(streamer.username)
                # The broadcast this post's watch time belongs to,
                # in case the state is reset for the next one before
                # Twitch answers.
                posted_for = getattr(streamer.stream, "watch_streak_broadcast_id", None)
                for attempt in range(2):
                    # One snapshot per request: its body and the
                    # broadcast History credits come from the same
                    # payload, even if a refresh replaces it.
                    # Under the lifecycle lock, where a stream update
                    # replaces the payload and moves History to the
                    # new broadcast: the body and token agree.
                    with history_journal.lifecycle_lock(streamer.username):
                        data, sent_for = _minute_watched_request(streamer.stream)
                        history_attempt = (
                            streamer,
                            sent_for,
                            history_journal.JOURNAL.watch_token(streamer),
                        )
                    try:
                        response = HttpSession.post(
                            streamer.stream.spade_url,
                            data=data,
                            headers={"User-Agent": self.user_agent},
                            # timeout=60,
                            timeout=20,
                        )
                        break
                    except requests.exceptions.ConnectionError as e:
                        if attempt == 0:
                            logger.warning(
                                f"Connection error sending minute watched for {streamer}, retrying once: {e}"
                            )
                            # The time until this failure is not
                            # watch time, whatever the retry gets.
                            history_journal.JOURNAL.watch_attempt(
                                streamer,
                                False,
                                broadcast_id=history_attempt[1],
                                token=history_attempt[2],
                            )
                            continue
                        raise
                logger.debug(
                    f"Send minute watched request for {streamer} - "
                    f"Status code: {response.status_code}"
                )
                if response.status_code == 204:
                    history_journal.JOURNAL.watch_attempt(
                        streamer,
                        True,
                        broadcast_id=history_attempt[1],
                        token=history_attempt[2],
                    )
                    history_attempt = None
                    streamer.stream.update_minute_watched(broadcast_id=posted_for)

                    """
                    Remember, you can only earn progress towards a time-based Drop on one participating channel at a time.  [ ! ! ! ]
                    You can also check your progress towards Drops within a campaign anytime by viewing the Drops Inventory.
                    For time-based Drops, if you are unable to claim the Drop in time, you will be able to claim it from the inventory page until the Drops campaign ends.
                    """

                    for campaign in streamer.stream.campaigns:
                        for drop in campaign.drops:
                            if (
                                drop.has_preconditions_met is not False
                                and drop.is_claimed is False
                                and drop.current_minutes_watched > 0
                            ):
                                last_saved_minutes = self.__save_watched_drop_progress_if_new(
                                    drop,
                                    functools.partial(
                                        self.__save_drop_progress_analytics,
                                        drop,
                                        campaign=campaign,
                                        streamer_username=streamer.username,
                                        # A reward campaign's drop has
                                        # one category it is reported
                                        # under, which need not be the
                                        # one being watched.
                                        category_name_override=(
                                            getattr(
                                                campaign,
                                                "reward_drop_report_categories",
                                                None,
                                            )
                                            or {}
                                        ).get(drop.id),
                                    ),
                                )
                                if last_saved_minutes is not None:
                                    if (
                                        last_saved_minutes < drop.minutes_required
                                        and drop.current_minutes_watched
                                        >= drop.minutes_required
                                    ):
                                        self.__claim_completed_drop_promptly(
                                            drop,
                                            campaign,
                                        )

                            # We could add .has_preconditions_met condition inside is_printable
                            if (
                                drop.has_preconditions_met is not False
                                and drop.is_printable is True
                            ):
                                drop_messages = [
                                    f"{streamer} is streaming {streamer.stream}",
                                    f"Campaign: {campaign}",
                                    f"Drop: {drop}",
                                    f"{drop.progress_bar()}",
                                ]
                                for single_line in drop_messages:
                                    logger.info(
                                        single_line,
                                        extra={
                                            "event": Events.DROP_STATUS,
                                            **SKIP_NOTIFICATIONS,
                                        },
                                    )

                                # One summary for notifiers instead of
                                # a notification per console line.
                                logger.info(
                                    "\n".join(drop_messages),
                                    extra={
                                        "event": Events.DROP_STATUS,
                                        "notification_only": True,
                                    },
                                )

            except requests.exceptions.ConnectionError as e:
                logger.error(f"Error while trying to send minute watched: {e}")
                # The failure is the attempt: move History's boundary
                # now, not after waiting for the connection.
                if history_attempt is not None:
                    history_journal.JOURNAL.watch_attempt(
                        history_attempt[0],
                        False,
                        broadcast_id=history_attempt[1],
                        token=history_attempt[2],
                    )
                    history_attempt = None
                self.__check_connection_handler(chunk_size)
            except requests.exceptions.Timeout as e:
                logger.error(f"Error while trying to send minute watched: {e}")
            finally:
                if history_attempt is not None:
                    history_journal.JOURNAL.watch_attempt(
                        history_attempt[0],
                        False,
                        broadcast_id=history_attempt[1],
                        token=history_attempt[2],
                    )

            self.__chuncked_sleep(next_iteration - time.time(), chunk_size=chunk_size)

        if streamers_watching == []:
            # self.__chuncked_sleep(60, chunk_size=chunk_size)
            self.__chuncked_sleep(20, chunk_size=chunk_size)

    # === CHANNEL POINTS / PREDICTION === #
    # Load the amount of current points for a channel, check if a bonus is available
    def load_channel_points_context(self, streamer, claim=True):
        """Load the channel's points (and its community goals). With
        `claim`, also claim a bonus waiting there and contribute to its
        goals; without, the channel may not be mined (a config reload that
        builds it before it is tracked)."""
        try:
            semaphore = getattr(self, "channel_points_semaphore", None)
            if semaphore is None:
                response = self.gql.get_channel_points_context(streamer.username)
            else:
                with semaphore:
                    response = self.gql.get_channel_points_context(streamer.username)
        except RetryError as error:
            logger.error(
                f"Error loading channel points for {streamer.username}: {error}"
            )
            return
        if response.community is None:
            raise StreamerDoesNotExistException
        channel = response.community.channel
        community_points = (
            channel.edge.community_points
            if channel is not None and channel.edge is not None
            else None
        )
        if community_points is None:
            logger.debug(
                f"Channel points are unavailable for {streamer.username}; keeping "
                "the current point state"
            )
            return
        if community_points.balance is None:
            logger.debug(
                f"Channel points response for {streamer.username} has no balance; "
                "keeping the current point state"
            )
            return
        streamer.channel_points = community_points.balance
        streamer.activeMultipliers = [
            {"factor": multiplier.factor}
            for multiplier in community_points.active_multipliers
        ]

        if streamer.settings.community_goals is True:
            goals = (
                channel.community_points_settings.goals
                if channel.community_points_settings is not None
                else []
            )
            streamer.community_goals = {
                goal.id: CommunityGoal.from_gql(goal) for goal in goals
            }

        if not claim:
            return

        available_claim = community_points.available_claim
        if available_claim is not None:
            self.claim_bonus(streamer, available_claim.id)

        if streamer.settings.community_goals is True:
            self.contribute_to_community_goals(streamer)

    def make_predictions(self, event):
        decision = event.bet.calculate(event.streamer.channel_points)
        # selector_index = 0 if decision["choice"] == "A" else 1

        logger.info(
            f"Going to complete bet for {event}",
            extra={
                "emoji": ":four_leaf_clover:",
                "event": Events.BET_GENERAL,
            },
        )
        if event.status == "ACTIVE":
            skip, compared_value = event.bet.skip()
            if skip is True:
                logger.info(
                    f"Skip betting for the event {event}",
                    extra={
                        "emoji": ":pushpin:",
                        "event": Events.BET_FILTERS,
                    },
                )
                logger.info(
                    f"Skip settings {event.bet.settings.filter_condition}, current value is: {compared_value}",
                    extra={
                        "emoji": ":pushpin:",
                        "event": Events.BET_FILTERS,
                    },
                )
            else:
                if decision["amount"] >= 10:
                    logger.info(
                        # f"Place {_millify(decision['amount'])} channel points on: {event.bet.get_outcome(selector_index)}",
                        f"Place {_millify(decision['amount'])} channel points on: {event.bet.get_outcome(decision['choice'])}",
                        extra={
                            "emoji": ":four_leaf_clover:",
                            "event": Events.BET_GENERAL,
                        },
                    )

                    # The amount actually sent, for History's spend record.
                    amount = decision["amount"]
                    # Registered while it runs, so stopping the miner waits
                    # for its spend record (see Journal.spend_in_progress).
                    with history_journal.JOURNAL.spend_in_progress() as admitted:
                        if not admitted:
                            logger.info(
                                f"Not placing the bet for {event}: the miner is stopping",
                                extra={
                                    "emoji": ":four_leaf_clover:",
                                    "event": Events.BET_GENERAL,
                                },
                            )
                            return
                        # Before the request: Twitch's report of this bet,
                        # even its result, can arrive before its answer.
                        before = event.begin_miner_bet()
                        try:
                            response = self.gql.make_prediction(
                                event.event_id, decision["id"], amount
                            )
                        except RetryError as error:
                            # Twitch may have placed it all the same.
                            event.miner_bet_indeterminate()
                            logger.error(
                                f"Failed to place bet: {error}",
                                extra={
                                    "emoji": ":four_leaf_clover:",
                                    "event": Events.BET_FAILED,
                                },
                            )
                        else:
                            if response.error is not None:
                                logger.error(
                                    f"Failed to place bet, error: {response.error.code}",
                                    extra={
                                        "emoji": ":four_leaf_clover:",
                                        "event": Events.BET_FAILED,
                                    },
                                )
                            else:
                                event.miner_bet_accepted(before, amount)
                                # Only the miner's own accepted bet: a bet placed
                                # by hand also confirms the event, and the
                                # decision is calculated before filters skip it.
                                history_journal.JOURNAL.record_spend(
                                    event.streamer,
                                    "prediction",
                                    amount,
                                    f"prediction:{event.event_id}",
                                    title=getattr(event, "title", None),
                                )
                        finally:
                            event.miner_bet_settled()
                else:
                    logger.info(
                        f"Bet won't be placed as the amount {_millify(decision['amount'])} is less than the minimum required 10",
                        extra={
                            "emoji": ":four_leaf_clover:",
                            "event": Events.BET_GENERAL,
                        },
                    )
        else:
            logger.info(
                f"Oh no! The event is not active anymore! Current status: {event.status}",
                extra={
                    "emoji": ":disappointed_relieved:",
                    "event": Events.BET_FAILED,
                },
            )

    def claim_bonus(self, streamer, claim_id):
        if Settings.logger.less is False:
            logger.info(
                f"Claiming the bonus for {streamer}!",
                extra={"emoji": ":gift:", "event": Events.BONUS_CLAIM},
            )

        try:
            self.gql.claim_community_points(streamer.channel_id, claim_id)
        except RetryError as error:
            logger.error(f"Error claiming bonus for {streamer}: {error}")

    # === MOMENTS === #
    def claim_moment(self, streamer, moment_id):
        if Settings.logger.less is False:
            logger.info(
                f"Claiming the moment for {streamer}!",
                extra={"emoji": ":video_camera:", "event": Events.MOMENT_CLAIM},
            )

        try:
            self.gql.claim_moment(moment_id)
        except RetryError as error:
            logger.error(f"Error claiming moment for {streamer}: {error}")

    # === CAMPAIGNS / DROPS / INVENTORY === #
    def log_open_drop_campaigns(self):
        # Each ordered by the send its answer came from (see __send_stamped).
        (dashboard_campaigns, dashboard_response), dashboard_order = (
            self.__send_stamped(self.__get_drops_dashboard, return_raw=True)
        )
        (raw_query_campaigns, raw_query_debug), raw_query_order = self.__send_stamped(
            self.__get_reward_campaigns_raw_query
        )
        # Account-wide listings like the evaluation's: what they say of a
        # quest Twitch closed, or of one tied to a game, counts as theirs
        # does.
        self.__note_listings(
            [
                (dashboard_order, dashboard_campaigns),
                (raw_query_order, raw_query_campaigns),
            ]
        )
        campaigns_by_id = {}
        for campaign in dashboard_campaigns + raw_query_campaigns:
            if not isinstance(campaign, dict):
                continue
            campaign_id = campaign.get("id")
            if campaign_id not in [None, ""]:
                existing = campaigns_by_id.get(str(campaign_id))
                if existing is not None:
                    # Keep the reward tag an earlier source set for the
                    # same id.
                    campaign.setdefault(
                        "_is_reward_campaign",
                        existing.get("_is_reward_campaign", False),
                    )
                campaigns_by_id[str(campaign_id)] = campaign

        all_campaigns = list(campaigns_by_id.values())
        open_campaigns = [
            campaign
            for campaign in all_campaigns
            if isinstance(campaign, dict)
            and self.__is_open_drop_campaign(campaign) is True
        ]
        self.discovered_open_drop_campaigns = open_campaigns

        # Emit raw GraphQL payloads to help inspect Twitch campaign data changes.
        self.__log_drop_check_json(
            "graphql ViewerDropsDashboard raw response", dashboard_response
        )
        self.__log_drop_check_json("graphql raw query debug", raw_query_debug)
        self.__log_drop_check_json(
            "graphql merged all extracted campaigns", all_campaigns
        )
        self.__log_drop_check_json("graphql merged OPEN campaigns", open_campaigns)

        try:
            open_campaigns_raw = json.dumps(open_campaigns)
        except (TypeError, ValueError):
            open_campaigns_raw = str(open_campaigns)
        logger.debug(
            f"Open drop campaigns raw payload: {open_campaigns_raw}",
            extra={"emoji": ":mag:"},
        )

        if open_campaigns == []:
            logger.info(
                "Open drop campaigns on load: none found",
                extra={"emoji": ":sleeping:"},
            )
            return []

        logger.debug(
            f"Open drop campaigns on load: {len(open_campaigns)} found (from {len(all_campaigns)} extracted)",
            extra={"emoji": ":gift:"},
        )

        for index, campaign in enumerate(open_campaigns, start=1):
            game = campaign.get("game") or {}
            game_name = game.get("displayName") or game.get("name") or "Unknown Game"
            campaign_name = campaign.get("name") or "Unknown Campaign"
            campaign_id = campaign.get("id") or "n/a"
            status = campaign.get("status") or "IN_PROGRESS"
            end_at = campaign.get("endAt") or campaign.get("endsAt") or "n/a"

            logger.debug(
                (
                    f"[{index}/{len(open_campaigns)}] "
                    f"{game_name} - {campaign_name} "
                    f"(status={status}, end={end_at}, id={campaign_id})"
                ),
                extra={"emoji": ":page_facing_up:"},
            )

        return open_campaigns

    def __get_campaign_ids_from_streamer(self, streamer):
        """Resolve a live stream's campaign IDs.

        Also records on the stream the IDs Twitch advertised on this channel
        itself (stream.channel_campaign_ids). It is assigned once, after the
        network calls, so a concurrent watch loop never sees it cleared
        mid-refresh. A channel query that failed outright is not a verdict:
        IDs advertised before on the same broadcast stay recorded while they
        still resolve (Stream.update clears them for a new broadcast).
        """
        (
            campaign_ids,
            advertised_ids,
            channel_query_answered,
        ) = self.__resolve_campaign_ids_from_streamer(streamer)
        if advertised_ids is not None:
            channel_campaign_ids = advertised_ids
        elif channel_query_answered:
            channel_campaign_ids = []
        else:
            channel_campaign_ids = [
                campaign_id
                for campaign_id in (
                    getattr(streamer.stream, "channel_campaign_ids", None) or []
                )
                if campaign_id in campaign_ids
            ]
        streamer.stream.channel_campaign_ids = channel_campaign_ids
        prior_ids = list(getattr(streamer.stream, "campaigns_ids", None) or [])
        prior_game_slug = getattr(streamer.stream, "campaigns_ids_game_slug", None)
        game_name = streamer.stream.game_name()
        game_slug = self.__slugify(game_name) if game_name else ""
        # Recorded for the next check, which reads the IDs as this game's.
        streamer.stream.campaigns_ids_game_slug = game_slug
        if (
            not channel_query_answered
            and game_slug
            and prior_game_slug == game_slug
            and any(
                self.__quest_named_closed(campaign_id)
                and self.__quest_counts_in(campaign_id, game_slug)
                for campaign_id in prior_ids
            )
        ):
            # Nor does it undo what is known of a channel whose IDs held a
            # quest of its current category that a listing has named as
            # closed since: its IDs are kept, so the watch check still sees
            # whether the channel has anything else (see
            # __category_drops_condition). Left to the fallback, an empty
            # list would leave the channel's last count, which included the
            # quest, in charge, and a list of only the quest would drop the
            # channel's other campaigns. Only IDs a check resolved for the
            # game the channel plays now are kept, as what was resolved for
            # a game it has left says nothing of this one whether or not the
            # campaign's game is known, and of those none known to be
            # another game's.
            game_slugs = getattr(self, "campaign_game_slugs", None) or {}
            campaign_ids = list(campaign_ids) + [
                campaign_id
                for campaign_id in prior_ids
                if campaign_id not in campaign_ids
                and game_slugs.get(campaign_id) in (None, game_slug)
            ]
        return campaign_ids

    def __resolve_campaign_ids_from_streamer(self, streamer):
        """Return (campaign IDs, channel-advertised IDs or None, whether the
        channel query was answered)."""
        game_slug = self.__slugify(streamer.stream.game_name() or "")
        if game_slug == "":
            return [], None, False
        fallback_campaigns = self.twitchdrops_app_campaigns.get(game_slug, [])

        advertised_campaigns = []
        # Whether Twitch listed a running zero-minute campaign (a badge) for
        # this game on this channel. Twitch can list only that badge while
        # the game's game-wide campaign also runs there (seen for Call of
        # Duty: Modern Warfare 4); the listing proves Drops are enabled for
        # the game on this broadcast. A listed campaign that needs watch time
        # is no such proof: when it is rejected (claimed, not running, no
        # time to finish) it may be a per-streamer campaign, as with Rust.
        running_badge_listed = False
        # Listed campaigns the check below rejected (nothing watchable left,
        # or no time to finish); the game-wide fallback must not re-admit
        # them.
        rejected_listed_ids = set()
        (
            channel_campaigns,
            campaign_data_available,
            channel_query_answered,
        ) = self.__get_campaigns_from_channel_id(
            streamer.channel_id, login=streamer.username
        )
        if channel_query_answered:
            self.__reset_channel_query_failures(game_slug, streamer.username)
        for campaign in channel_campaigns:
            if not isinstance(campaign, dict):
                continue
            if is_watch_reward_campaign(campaign):
                # A reward campaign can count in several categories; file it
                # under the one this channel is streaming.
                campaign = (
                    with_reward_category(
                        campaign,
                        game_id=(getattr(streamer.stream, "game", None) or {}).get(
                            "id"
                        ),
                        game_slugs={game_slug},
                        slugify=self.__slugify,
                    )
                    or campaign
                )
            campaign_game = campaign.get("game") or {}
            campaign_game_slug = self.__slugify(
                campaign_game.get("displayName") or campaign_game.get("name") or ""
            )
            if campaign_game_slug != game_slug and not (
                StreamerSource.BADGES in discovery_sources(streamer)
                and campaign_game_slug == "special-events"
            ):
                continue
            campaign_id = str(campaign.get("id") or "")
            if campaign_id == "" or campaign_id in self.reward_campaign_ids:
                # A campaign already confirmed subscription/gift/cheer-gated
                # by the account-wide evaluation is excluded here by ID.
                continue
            if campaign_game_slug == game_slug and self.__is_running_badge_campaign(
                campaign
            ):
                running_badge_listed = True
            campaign_label = campaign.get("name") or campaign_id
            # Twitch's earn text only goes into drop-check debug lines, so it
            # is built only when those are logged.
            earn_text = (
                self.__campaign_earn_text(
                    campaign, streamer.username, streamer.stream.game_name()
                )
                if getattr(self, "log_drop_checks", False) is True
                else ""
            )
            if campaign_includes_watch_requirement(campaign) is False:
                # Twitch says none of its drops needs watch time, so watching
                # cannot earn it (a subscription-only campaign, say). Asked
                # after the badge check: a badge needs no watch time either.
                earned_by = f"; earned by: {earn_text}" if earn_text else ""
                self.__log_drop_check(
                    f"campaign '{campaign_label}' on '{streamer.username}' "
                    "can't be earned by watching "
                    f"(Twitch: no watch-time requirement{earned_by}); skipping",
                    level=logging.DEBUG,
                )
                rejected_listed_ids.add(campaign_id)
                continue
            campaign_with_progress = self.__with_inventory_drop_progress(campaign)
            sub_gated_drops = (
                [
                    str(drop.get("name") or drop.get("id") or "Unknown drop")
                    for drop in campaign_with_progress.get("timeBasedDrops") or []
                    if isinstance(drop, dict) and drop_sub_requirement_unmet(drop)
                ]
                if getattr(self, "log_drop_checks", False) is True
                else []
            )
            if sub_gated_drops:
                twitch_says = f" (Twitch: {earn_text})" if earn_text else ""
                self.__log_drop_check(
                    f"campaign '{campaign_label}' on '{streamer.username}': "
                    f"{', '.join(sub_gated_drops)} "
                    f"{'needs' if len(sub_gated_drops) == 1 else 'need'} a "
                    "subscription the account hasn't made; not watching for "
                    f"{'it' if len(sub_gated_drops) == 1 else 'them'}{twitch_says}",
                    level=logging.DEBUG,
                )
            # Finished drops are deliberately not passed here: dropping a
            # finished campaign at this point would send the channel to the
            # fallback campaigns below instead of the count that rules it out.
            if (
                self.__active_incomplete_drop_deadline(
                    campaign_with_progress,
                    set(),
                    set(),
                    set(),
                    log_status=False,
                )
                is None
            ):
                # The account-wide evaluation doesn't always see the same
                # campaign this channel-specific query does (it can rotate
                # out of the dashboard/reward query independently), so
                # reward_campaign_ids alone isn't reliable here. Fall back to
                # asking the same question the eligibility count below asks:
                # does this campaign currently have any drop that's watchable
                # (in its date window, requires real minutes watched, not
                # already claimed)? A purchase-gated campaign's drop reports
                # zero required minutes and fails this the same way a fully
                # claimed or not-yet-started campaign would -- in every case,
                # nothing is gained by anchoring this channel's campaign_ids
                # to it instead of falling through to the gist/authoritative
                # fallback below, which may know about a separate, genuinely
                # incomplete campaign for this same channel.
                rejected_listed_ids.add(campaign_id)
                continue
            normalized_campaign = self.__normalize_advertised_campaign(campaign)
            advertised_campaigns.append(normalized_campaign)
            self.advertised_drop_campaigns[campaign_id] = normalized_campaign
            self.campaign_channel_ids[campaign_id] = str(streamer.channel_id)

        detail_candidates = [
            campaign
            for campaign in advertised_campaigns
            if (
                str(campaign.get("id")),
                str(streamer.channel_id),
            )
            not in self.campaign_detail_attempts
        ]
        if detail_candidates:
            contexts = {
                str(campaign["id"]): str(streamer.channel_id)
                for campaign in detail_candidates
            }
            for attempt in contexts.items():
                self.campaign_detail_attempts.add(attempt)
            for campaign in self.__get_campaigns_details(
                detail_candidates,
                campaign_channel_id_by_id=contexts,
            ):
                campaign_id = str(campaign.get("id") or "")
                if campaign_id:
                    normalized_campaign = self.__normalize_advertised_campaign(
                        self.__with_listing_requirements(
                            campaign, self.advertised_drop_campaigns.get(campaign_id)
                        )
                    )
                    self.advertised_drop_campaigns[campaign_id] = normalized_campaign

        authoritative_campaigns = self.__without_quests_named_closed(
            getattr(self, "active_drop_campaigns", {}).get(game_slug, [])
        )
        # The gist listing one for all channels does vouch for it. Twitch's
        # channel query (for this client) can omit such a campaign on every
        # channel it runs on while watching there still earns it: Hunt:
        # Showdown 1896's weekly campaigns progress on any Drops-enabled
        # Hunt channel without ever being listed, even on channels that list
        # the game's Halloween campaign.
        open_reported_names = (
            getattr(self, "twitchdrops_app_open_reported_names", None) or {}
        ).get(game_slug, set())
        gist_open_ids = {
            str(campaign.get("id"))
            for campaign in authoritative_campaigns
            if campaign.get("id")
            and str(campaign.get("id")) not in rejected_listed_ids
            and campaign_channel_scope(campaign)[0] is CampaignChannelScope.OPEN
            and self.__campaign_name_key(campaign.get("name")) in open_reported_names
        }

        if advertised_campaigns:
            advertised_campaigns = [
                self.advertised_drop_campaigns[str(campaign["id"])]
                for campaign in advertised_campaigns
            ]
            if (
                getattr(streamer, "from_wildcard_category", False) is True
                and fallback_campaigns
            ):
                expected_names = {
                    str(campaign.get("name") or "").strip().casefold()
                    for campaign in fallback_campaigns
                    if str(campaign.get("name") or "").strip()
                }
                if expected_names:
                    advertised_campaigns = [
                        campaign
                        for campaign in advertised_campaigns
                        if str(campaign.get("name") or "").strip().casefold()
                        in expected_names
                        # The catalog does not list reward campaigns; this
                        # one passed the account-wide evaluation instead.
                        or is_watch_reward_campaign(campaign)
                    ]
            self.__log_drop_check_json(
                f"Twitch channel campaigns for '{streamer.username}'",
                [
                    self.__campaign_debug_summary(campaign)
                    for campaign in advertised_campaigns
                ],
                level=logging.DEBUG,
            )

            if (
                getattr(streamer, "from_wildcard_category", False) is True
                and fallback_campaigns
                and not advertised_campaigns
            ):
                self.__record_channel_verdict(
                    game_slug, streamer.username, (0, len(fallback_campaigns))
                )
                self.__log_drop_check(
                    f"Skipping provisional wildcard channel "
                    f"'{streamer.username}' for {streamer.stream.game_name()}: "
                    "Twitch advertised a different campaign",
                    level=logging.DEBUG,
                )
                return [], None, channel_query_answered

            advertised_ids = [str(campaign["id"]) for campaign in advertised_campaigns]
            # The gist's all-channel campaigns the channel did not list. They
            # already passed the account-wide evaluation, which stored them
            # in active_drop_campaigns, so only completion is checked here.
            gist_open_extra_ids = sorted(gist_open_ids - set(advertised_ids))
            self.__extend_finished_drops(advertised_campaigns)
            if is_drop_discovered(streamer):
                completed_drop_ids = self.__finished_drop_ids()
                (
                    awarded_benefit_ids,
                    awarded_benefit_fingerprints,
                ) = self.__awarded_benefits({})
                (
                    ambiguous_benefit_ids,
                    ambiguous_benefit_names,
                ) = self.__ambiguous_campaign_benefits(advertised_campaigns)
                eligible_campaigns = sum(
                    1
                    for campaign in advertised_campaigns
                    if str(campaign.get("id")) not in self.completed_drop_campaigns
                    and self.__active_incomplete_drop_deadline(
                        self.__with_inventory_drop_progress(campaign),
                        completed_drop_ids,
                        awarded_benefit_ids,
                        awarded_benefit_fingerprints,
                        log_status=False,
                        ambiguous_benefit_ids=ambiguous_benefit_ids,
                        ambiguous_benefit_names=ambiguous_benefit_names,
                    )
                    is not None
                )
                eligible_campaigns += sum(
                    1
                    for campaign_id in gist_open_extra_ids
                    if campaign_id not in self.completed_drop_campaigns
                )
                self.__record_channel_verdict(
                    game_slug,
                    streamer.username,
                    (
                        eligible_campaigns,
                        len(advertised_campaigns) + len(gist_open_extra_ids),
                    ),
                )

            # Only the listed campaigns prove they run on this channel.
            return (
                advertised_ids + gist_open_extra_ids,
                advertised_ids,
                channel_query_answered,
            )

        # Campaign-restricted categories (e.g. Pokémon GO) resolve their
        # allow-listed channels from Twitch's own authoritative campaign data
        # rather than the external gist index, so that index stays empty for
        # them by design. A channel can still be allow-listed there even when
        # its own advertised-campaigns query comes back empty -- this is
        # common for official co-stream/viewing-party channels -- so check it
        # before concluding the channel is ineligible.
        # Only a genuine, non-empty allow-list containing this channel counts
        # as evidence to distrust the channel's own (empty) query result. An
        # unrestricted authoritative campaign alone says nothing about this
        # specific channel: some (per-streamer Rust drops) expose no
        # allow-list yet only progress where the channel query lists them.
        allowlisted_elsewhere = any(
            streamer.username in campaign_channel_scope(campaign)[1]
            for campaign in authoritative_campaigns
        )
        if (
            getattr(streamer, "from_wildcard_category", False) is True
            and fallback_campaigns
            and not allowlisted_elsewhere
        ):
            # External-only wildcard campaigns are provisional discoveries.
            # Unlike a category the user explicitly requested, they must not
            # enter the watch pool unless Twitch advertises the campaign on the
            # selected live channel. The advertised-campaign branch above has
            # already returned when that verification succeeded.
            failures = (
                0
                if channel_query_answered
                else self.__count_channel_query_failure(game_slug, streamer.username)
            )
            if channel_query_answered or failures >= CHANNEL_QUERY_FAILURE_LIMIT:
                # A single failed query is not a verdict, but one that keeps
                # failing is treated as one: otherwise every category refresh
                # re-seeds the channel as eligible and it can briefly take
                # the Drops slot.
                self.__record_channel_verdict(
                    game_slug, streamer.username, (0, len(fallback_campaigns))
                )
            else:
                # An older positive verdict left in place is harmless: only
                # negative verdicts outrank discovery's seed.
                with self.__eligibility_lock():
                    self.category_campaign_eligibility[
                        (game_slug, streamer.username)
                    ] = (0, len(fallback_campaigns))
            self.__log_drop_check(
                f"Skipping provisional wildcard channel '{streamer.username}' "
                f"for {streamer.stream.game_name()}: Twitch did not advertise "
                "the external campaign on that channel",
                level=logging.DEBUG,
            )
            return [], None, channel_query_answered
        if campaign_data_available:
            if not is_drop_discovered(streamer) or (
                fallback_campaigns == []
                and not allowlisted_elsewhere
                and not running_badge_listed
                and not gist_open_ids
            ):
                if is_drop_discovered(streamer):
                    self.__record_channel_verdict(game_slug, streamer.username, (0, 0))
                self.__log_drop_check(
                    f"Twitch channel '{streamer.username}' advertises no active "
                    f"campaign for {streamer.stream.game_name()}",
                    level=logging.DEBUG,
                )
                return [], None, channel_query_answered

            if fallback_campaigns:
                # Twitch can omit an account-ineligible campaign from the
                # channel response even though its official Drops-enabled
                # directory entry and the external campaign index made it
                # eligible for discovery. Resolve the fallback campaigns below
                # instead of recording (0, 0).
                self.__log_drop_check(
                    f"Twitch channel '{streamer.username}' did not expose the "
                    f"fallback campaign for {streamer.stream.game_name()}; "
                    "checking the fallback campaigns instead",
                    level=logging.DEBUG,
                )
            elif running_badge_listed and not allowlisted_elsewhere:
                self.__log_drop_check(
                    f"Twitch channel '{streamer.username}' lists only a "
                    f"zero-minute badge campaign for {streamer.stream.game_name()}, "
                    "which shows Drops are enabled there; checking the game's "
                    "game-wide Twitch campaigns",
                    level=logging.DEBUG,
                )
            elif gist_open_ids and not allowlisted_elsewhere:
                self.__log_drop_check(
                    f"Twitch channel '{streamer.username}' did not list "
                    f"{len(gist_open_ids)} campaign(s) for "
                    f"{streamer.stream.game_name()} that the Twitch Drops gist "
                    "lists for all channels; checking those campaigns instead",
                    level=logging.DEBUG,
                )
            else:
                # No gist fallback exists here at all (it's intentionally
                # skipped once Twitch's inventory is authoritative for this
                # game). This channel is only being kept because it's
                # allow-listed in an authoritative campaign.
                self.__log_drop_check(
                    f"Twitch channel '{streamer.username}' did not expose its "
                    f"campaign for {streamer.stream.game_name()} directly, but is "
                    "allow-listed in an authoritative restricted campaign; "
                    "keeping category discovery eligibility",
                    level=logging.DEBUG,
                )

        # Twitch answered this channel's query without advertising any
        # watchable campaign. A Twitch-sourced campaign with no allow-list
        # then says nothing about this channel: some campaigns (e.g.
        # per-streamer Rust item drops) expose no allow-list yet only
        # progress on the channels whose own query advertises them. Only an
        # explicit allow-list entry still qualifies. There are two exceptions.
        # A listed running badge (see running_badge_listed) proves Drops are
        # enabled for the game here, so the account-wide evaluation's
        # campaigns with an empty allow-list apply. And a campaign the gist
        # lists for all channels (see gist_open_ids) applies on its own.
        # Those come from full campaign data, with reward campaigns and
        # expired deadlines already left out; dashboard summaries carry no
        # allow-list at all and keep needing an explicit entry. The external
        # gist index is kept as before, since Twitch can omit its campaigns
        # from the channel query.
        require_twitch_allowlist = channel_query_answered and is_category_tier(streamer)
        campaign_ids = set()
        possible_campaigns = [(campaign, "gist") for campaign in fallback_campaigns]
        # Purchase-gated reward campaigns are never watch campaigns, and a
        # game-less one would otherwise match every game below.
        possible_campaigns.extend(
            (campaign, "dashboard")
            for campaign in self.discovered_open_drop_campaigns or []
            if not self.__is_known_reward_campaign(campaign)
        )
        possible_campaigns.extend(
            (campaign, "authoritative") for campaign in authoritative_campaigns
        )
        for campaign, source in possible_campaigns:
            if not isinstance(campaign, dict):
                continue
            game = campaign.get("game") or {}
            campaign_game_slug = self.__slugify(
                game.get("displayName")
                or game.get("name")
                or campaign.get("game_name")
                or ""
            )
            if campaign_game_slug not in ("", game_slug):
                continue
            scope, channels = campaign_channel_scope(campaign)
            if scope is CampaignChannelScope.UNKNOWN and source == "gist":
                # A catalog record scraped without its channel list says it is
                # not open yet names nobody. A dashboard summary, which never
                # carries an allow-list, stands in for an unrestricted
                # campaign below, as before.
                continue
            campaign_id = campaign.get("id")
            if not campaign_id:
                continue
            if str(campaign_id) in rejected_listed_ids:
                # The channel listed this campaign and it was already judged
                # above; another copy must not bypass that check.
                continue
            if not self.__quest_participates(str(campaign_id), streamer):
                # A quest tied to one game counts only where the channel's
                # tray lists it (#563), and this one's did not recently (or,
                # for the channel watched for it, said it doesn't any more):
                # the evaluation's allow-list may be older than that.
                continue
            unrestricted_applies = (
                source == "gist"
                or not require_twitch_allowlist
                or (source == "authoritative" and running_badge_listed)
                or (source == "authoritative" and str(campaign_id) in gist_open_ids)
            )
            if streamer.username in channels or (
                scope is not CampaignChannelScope.RESTRICTED and unrestricted_applies
            ):
                campaign_ids.add(str(campaign_id))

        if require_twitch_allowlist and not campaign_ids:
            self.__record_channel_verdict(game_slug, streamer.username, (0, 0))
            self.__log_drop_check(
                f"Twitch channel '{streamer.username}' advertises no active "
                f"campaign for {streamer.stream.game_name()}",
                level=logging.DEBUG,
            )
        elif campaign_ids and channel_query_answered and is_drop_discovered(streamer):
            # Twitch answered and the channel qualifies through the fallback
            # campaigns: record that, replacing any earlier negative verdict.
            # These summaries carry no drops, so apply what is known:
            # completed campaigns, the game's campaign deadline and, when
            # Twitch already returned the full campaign elsewhere, whether its
            # remaining drops can still finish in time.
            deadline = (getattr(self, "category_campaign_deadlines", None) or {}).get(
                game_slug
            )
            eligible_ids = (
                []
                if deadline is not None and deadline <= utc_now()
                else [
                    campaign_id
                    for campaign_id in campaign_ids
                    if campaign_id
                    not in (getattr(self, "completed_drop_campaigns", None) or set())
                ]
            )
            # Campaigns in active_drop_campaigns already passed this check in
            # the account-wide evaluation, with the account's own progress;
            # the cached copies below carry none and could contradict it.
            evaluated_ids = {
                str(campaign.get("id") or "") for campaign in authoritative_campaigns
            }
            full_campaigns = {
                campaign_id: full_campaign
                for campaign_id in eligible_ids
                if campaign_id not in evaluated_ids
                and (full_campaign := self.__full_campaign_with_drops(campaign_id))
                is not None
            }
            if full_campaigns:
                self.__extend_finished_drops(full_campaigns.values())
                finished_drop_ids = self.__finished_drop_ids()
                (
                    awarded_benefit_ids,
                    awarded_benefit_fingerprints,
                ) = self.__awarded_benefits({})
                (
                    ambiguous_benefit_ids,
                    ambiguous_benefit_names,
                ) = self.__ambiguous_campaign_benefits(list(full_campaigns.values()))
                eligible_ids = [
                    campaign_id
                    for campaign_id in eligible_ids
                    if campaign_id not in full_campaigns
                    or self.__active_incomplete_drop_deadline(
                        self.__with_inventory_drop_progress(
                            full_campaigns[campaign_id]
                        ),
                        finished_drop_ids,
                        awarded_benefit_ids,
                        awarded_benefit_fingerprints,
                        log_status=False,
                        ambiguous_benefit_ids=ambiguous_benefit_ids,
                        ambiguous_benefit_names=ambiguous_benefit_names,
                    )
                    is not None
                ]
            self.__record_channel_verdict(
                game_slug,
                streamer.username,
                (len(eligible_ids), len(campaign_ids)),
            )
        return list(campaign_ids), None, channel_query_answered

    def __full_campaign_with_drops(self, campaign_id: str) -> Optional[dict]:
        """Return the full Twitch campaign (with its drops) for an ID, when
        Twitch already returned it to a channel query or the open campaign
        discovery; None when only a summary is known."""
        candidates = [
            (getattr(self, "advertised_drop_campaigns", None) or {}).get(campaign_id)
        ]
        candidates.extend(
            campaign
            for campaign in getattr(self, "discovered_open_drop_campaigns", None) or []
            if isinstance(campaign, dict)
            and str(campaign.get("id") or "") == campaign_id
        )
        for campaign in candidates:
            if isinstance(campaign, dict) and any(
                isinstance(drop, dict) for drop in campaign.get("timeBasedDrops") or []
            ):
                return campaign
        return None

    @staticmethod
    def __campaign_earn_text(campaign: dict, channel, category) -> str:
        """How the channel listing says the campaign is earned
        (localizedContent.actionItems), as one plain-text line with the
        channel and category filled in; "" when it did not say."""
        content = campaign.get("localizedContent")
        items = content.get("actionItems") if isinstance(content, dict) else None
        if not isinstance(items, list):
            return ""
        placeholders = {"Channel": channel, "Category": category}
        return "; ".join(
            text
            for text in (twitch_plain_text(item, placeholders) for item in items)
            if text
        )

    @staticmethod
    def __with_listing_requirements(campaign: dict, listing) -> dict:
        """The detailed campaign, with the earn requirements only the channel
        listing (DropsHighlightService_AvailableDrops) sent filled in: the
        campaign summary and localized text, and each drop's requiredSubs."""
        if not isinstance(listing, dict):
            return campaign
        merged = copy.deepcopy(campaign)
        for key in ["summary", "localizedContent"]:
            if merged.get(key) is None and listing.get(key) is not None:
                merged[key] = copy.deepcopy(listing[key])
        listed_subs = {
            str(drop.get("id")): drop_required_subs(drop)
            for drop in listing.get("timeBasedDrops") or []
            if isinstance(drop, dict) and drop.get("id") not in [None, ""]
        }
        for drop in merged.get("timeBasedDrops") or []:
            if not isinstance(drop, dict) or drop_required_subs(drop) is not None:
                continue
            required_subs = listed_subs.get(str(drop.get("id")))
            if required_subs is not None:
                drop["requiredSubs"] = required_subs
        return merged

    def __normalize_advertised_campaign(self, campaign: dict) -> dict:
        normalized = copy.deepcopy(campaign)
        drops = [
            drop
            for drop in normalized.get("timeBasedDrops", []) or []
            if isinstance(drop, dict)
        ]
        if not normalized.get("startAt") and not normalized.get("startsAt"):
            starts = [drop.get("startAt") for drop in drops if drop.get("startAt")]
            if starts:
                normalized["startAt"] = min(starts)
        if not normalized.get("endAt") and not normalized.get("endsAt"):
            ends = [drop.get("endAt") for drop in drops if drop.get("endAt")]
            if ends:
                normalized["endAt"] = max(ends)
        normalized.setdefault("status", "ACTIVE")
        allow = normalized.get("allow")
        if isinstance(allow, dict):
            allow.setdefault("channels", None)
        else:
            # A channel's listing carries no allow block. Inventing one would
            # make the campaign read as open to every channel instead of as
            # unknown (see campaign_channel_scope); the Campaign entity
            # copes without one.
            normalized.pop("allow", None)
        return normalized

    @staticmethod
    def __campaign_debug_summary(campaign: dict) -> dict:
        game = campaign.get("game") or {}
        summary = campaign.get("summary")
        return {
            "id": campaign.get("id"),
            "name": campaign.get("name"),
            "game": game.get("displayName") or game.get("name"),
            "start_at": campaign.get("startAt") or campaign.get("startsAt"),
            "end_at": campaign.get("endAt") or campaign.get("endsAt"),
            "sitewide": (
                summary.get("isSitewide") if isinstance(summary, dict) else None
            ),
            "drops": [
                {
                    "id": drop.get("id"),
                    "name": drop.get("name"),
                    "start_at": drop.get("startAt"),
                    "end_at": drop.get("endAt"),
                    "required_subs": drop_required_subs(drop),
                    "self": drop.get("self"),
                    "benefits": [
                        {
                            "id": benefit.get("id"),
                            "name": benefit.get("name"),
                        }
                        for edge in drop.get("benefitEdges", []) or []
                        for benefit in [
                            edge.get("benefit") if isinstance(edge, dict) else None
                        ]
                        if isinstance(benefit, dict)
                    ],
                }
                for drop in campaign.get("timeBasedDrops", []) or []
                if isinstance(drop, dict)
            ],
        }

    def __channel_progress_query_retired(self):
        # Defensive getattr: some tests construct Twitch via __new__.
        retired_until = getattr(self, "channel_progress_query_retired_until", None)
        return retired_until is not None and time.time() < retired_until

    def __retire_channel_progress_query(self):
        # Checked and set under the lock so concurrent channel checks that all
        # hit the unknown hash warn once rather than once per thread.
        with _channel_progress_query_lock(self):
            if self.__channel_progress_query_retired():
                return
            self.channel_progress_query_retired_until = (
                time.time() + CHANNEL_PROGRESS_QUERY_RETRY_SECONDS
            )
        logger.warning(
            "Twitch no longer recognizes the DropChannelCampaignsProgress query; "
            "using each channel's drops listing and trying it again in "
            f"{CHANNEL_PROGRESS_QUERY_RETRY_SECONDS // 60} minutes",
            extra={"emoji": ":warning:"},
        )

    @staticmethod
    def __accepts_before_send(query) -> bool:
        # Whether a channel query takes the before_send hook: test stubs and
        # older callers don't, and are called as before.
        try:
            parameters = inspect.signature(query).parameters.values()
        except (TypeError, ValueError):
            return False
        return any(
            parameter.name == "before_send"
            or parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in parameters
        )

    def __send_stamped(self, call, *args, **kwargs):
        """(call(*args, **kwargs), its request order): the order is taken
        right before every send, retries and the raw-query resend included,
        through call's before_send hook, so the answer is ordered by the
        send it came from, as a channel listing's is (see
        __get_campaigns_from_channel_id). A listing whose first send failed
        and whose retry answers after a listing that started later is newer
        than that one, and its word on a quest is taken (#563). A call
        without the hook (a test stub) gets the order taken before it."""
        stamp = [next(_WATCH_REWARD_REQUEST_ORDER)]

        def before_send():
            stamp[0] = next(_WATCH_REWARD_REQUEST_ORDER)

        if self.__accepts_before_send(call):
            kwargs["before_send"] = before_send
        result = call(*args, **kwargs)
        return result, stamp[0]

    def __get_campaigns_from_channel_id(
        self, channel_id: str, login=None, fallback=True
    ) -> Tuple[List[dict], bool, bool]:
        """Return (campaigns, campaign_data_available, query_answered).

        Campaigns come from DropChannelCampaignsProgress, falling back to
        DropsHighlightService_AvailableDrops when that request fails or returns
        no list. After Twitch reports the DropChannelCampaignsProgress hash as
        unknown, only the listing is queried for
        CHANNEL_PROGRESS_QUERY_RETRY_SECONDS.

        query_answered is True whenever Twitch answered the channel query,
        including a null campaign list, and False only when the request or
        its parsing failed.

        Only DropChannelCampaignsProgress says which drops the account has
        finished (FINISHED_GROUP_KEY, see __remember_finished_reward_groups).
        The fallback listing carries no per-account status (its campaigns
        list timeBasedDrops without "self" or rewardGroups), so nothing is
        recorded from it, and what the progress query recorded stays as it
        was: a claimed drop stays finished, and one waiting for a game
        account link lapses once no progress listing confirmed it for
        __reward_group_link_wait_seconds. Until the progress query answers
        again, such a drop then reads as watchable, as it did before
        progress listings were read.

        Every answer of the progress query (a null list included) is also
        what the channel's tray says of the game-tied quests (#563): each is
        recorded as listed there or not, by the request order of the answer
        (see QuestParticipation.record_tray), under login (the channel's,
        when known). A failed one records nothing. Without fallback, the
        progress query is not followed by the drops listing: a failed one
        answers ([], False, False), and a null list, which Twitch answered
        (every game-tied quest absent there), ([], False, True).
        """
        # getattr keeps gql stubs that only implement get_available_drops working.
        progress_query = getattr(self.gql, "get_channel_drop_campaigns_progress", None)
        if callable(progress_query) and self.__channel_progress_query_retired():
            self.__log_drop_check(
                f"skipping channel campaign progress for {channel_id}: Twitch "
                "doesn't recognize the query; using the channel's drops listing",
                level=logging.DEBUG,
            )
        elif callable(progress_query):
            try:
                # Stamped again right before every send, retries included:
                # the answer comes from the last one, and a retry can answer
                # after a listing that started later (issue #362). The
                # stamp taken here stands for queries without the hook.
                stamp = [(time.time(), next(_WATCH_REWARD_REQUEST_ORDER))]

                def before_send():
                    stamp[0] = (time.time(), next(_WATCH_REWARD_REQUEST_ORDER))

                if self.__accepts_before_send(progress_query):
                    response = progress_query(str(channel_id), before_send=before_send)
                else:
                    response = progress_query(str(channel_id))
                requested = stamp[0]
                if response.campaigns_available:
                    self.__remember_finished_reward_groups(
                        response.campaigns, requested
                    )
                    self.__remember_claimed_listed_campaigns(
                        response.campaigns, requested
                    )
                    # Stored all the same: what it says of progress and
                    # claims still holds.
                    listed = self.__store_listed_watch_rewards(
                        response.campaigns, requested
                    )
                    # After storing: a game-tied quest stored now is known.
                    # Every campaign the tray listed takes part there, those
                    # its conversion left out included (one whose groups all
                    # await a lane selection, say): that says nothing of
                    # whether the channel lists it.
                    listed_ids = getattr(response, "listed_campaign_ids", None)
                    if listed_ids is None:
                        # An answer that doesn't say (a stand-in): the
                        # campaigns kept are all it is known to list.
                        listed_ids = [
                            campaign.get("id")
                            for campaign in listed
                            if isinstance(campaign, dict)
                        ]
                    self.__quest_participation().record_tray(
                        channel_id, login, listed_ids, requested[1]
                    )
                    campaigns = self.__without_quests_named_closed(listed)
                    # The conversion noted its quests' tracks.
                    self.__refresh_track_selections()
                    return campaigns, True, True
                # Nothing listed there: no game-tied quest either.
                self.__quest_participation().record_tray(
                    channel_id, login, [], requested[1]
                )
                # A null list is an answer too: the tracks earlier listings
                # noted are read when due all the same, or a channel that
                # keeps answering so would hold every read back.
                self.__refresh_track_selections()
                if not fallback:
                    # Answered, with nothing listed: no failed read, so a
                    # tray search doesn't back off for it.
                    return [], False, True
            except RetryError as error:
                if is_persisted_query_not_found(error):
                    self.__retire_channel_progress_query()
                self.__log_drop_check(
                    f"unable to load channel campaign progress for {channel_id}: "
                    f"{error}; using the channel's drops listing",
                    level=logging.DEBUG,
                )
            except (AttributeError, KeyError, TypeError, ValueError) as error:
                self.__log_drop_check(
                    f"invalid channel campaign progress response for {channel_id}: "
                    f"{error}; using the channel's drops listing",
                    level=logging.DEBUG,
                )
        if not fallback:
            return [], False, False
        try:
            response = self.gql.get_available_drops(str(channel_id))
            campaigns = response.campaigns
            if callable(progress_query):
                # Asked in place of the progress query, this listing holds
                # the channel's Drop campaigns only. A sitewide reward
                # campaign counts on every channel of its categories, listed
                # or not: left out here, it would read as not running on
                # this channel for as long as the progress query fails.
                campaigns = self.__with_stored_watch_rewards(
                    campaigns, channel_id, login
                )
            return campaigns, response.campaigns_available, True
        except RetryError as error:
            self.__log_drop_check(
                f"unable to load channel-advertised campaigns for {channel_id}: "
                f"{error}",
                level=logging.DEBUG,
            )
            return [], False, False
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            self.__log_drop_check(
                f"invalid channel-advertised campaign response for {channel_id}: "
                f"{error}",
                level=logging.DEBUG,
            )
            return [], False, False

    def __refresh_track_selections(self):
        """Read which lane the account selected on each quest track the
        conversions have named, when a read is due (see
        TrackSelections.begin_read): every track in one request, and one
        read at a time. Called after a listing (one that answered, a null
        list included) or a reward-group lookup is converted, and on every
        pass of the campaign sync (see __follow_quest_lanes), it raises no
        Exception, so a failed read can't break either; a BaseException
        (KeyboardInterrupt, SystemExit) propagates once the read is
        released (see TrackSelections.end_read).

        What it reads takes effect from the next conversion (channel
        listings come every few seconds); the listing isn't asked for
        again. Drops stored before are judged by it at once wherever the
        miner decides what to watch for (see
        RewardCampaign.lane_drop_selected), and a change on a track a stored
        quest has a drop on has the categories refreshed (see
        __wake_for_lane_changes). A failed read keeps every lane last
        known, and a track never read stays unknown, so its choice lanes
        stay left out; the next read waits out a backoff (see TrackSelections.fail_read). Only
        reads: the miner never changes the account's selection."""
        selections = getattr(self, "reward_track_selections", None)
        if selections is None:
            return
        tracks = selections.begin_read()
        if not tracks:
            return
        try:
            try:
                lanes = self.gql.get_reward_track_selections(tracks)
                # Taking the answer can fail too (an answer that is no
                # mapping): a failed read like any other.
                changes = selections.finish_read(tracks, lanes)
            except Exception as error:
                failures, delay = selections.fail_read()
                message = (
                    f"Unable to read the lanes selected on {len(tracks)} reward "
                    f"track{'' if len(tracks) == 1 else 's'}: {error}; trying "
                    f"again in {delay}s"
                )
                logger.debug(message)
                if failures == 1:
                    # Once per run of failures; the lanes last known stand.
                    logger.warning(message, extra={"emoji": ":warning:"})
                return
        finally:
            # A read cut short otherwise (KeyboardInterrupt, SystemExit) is
            # released before that propagates, with no backoff: it was no
            # answer from Twitch, and left out, it would hold every later
            # read back for good. After finish_read or fail_read, nothing.
            selections.end_read(tracks)
        self.__wake_for_lane_changes(
            {change[0] for change in changes},
            {change[0] for change in changes if change[3] is not None},
        )
        if changes:
            self.__wake_waiting_lane_lookups()
        for track, known, before, lane in changes:
            if lane is not None:
                logger.info(
                    f"Reward track {track}: following the lane selected on "
                    f"the account ({lane})",
                    extra={"emoji": ":mag:"},
                )
            elif known:
                logger.info(
                    f"Reward track {track}: no lane is selected on the "
                    "account any more",
                    extra={"emoji": ":mag:"},
                )
            else:
                # A track with one lane usually has no selection: the lane
                # wait log says when a choice waits for one.
                logger.debug(f"Reward track {track}: no lane selected")

    def __open_stored_quests(self) -> list:
        """The stored quest records still running that no listing has named
        as closed. Records are replaced whole, never changed in place, so
        they are read without the lock."""
        return [
            stored
            for campaign_id, stored in list(self.__watch_reward_campaigns().items())
            if self.__is_open_drop_campaign(stored) is True
            and not self.__quest_named_closed(campaign_id)
        ]

    def __wake_for_lane_changes(self, tracks, picked=()):
        """Have the categories refreshed now when the lane selected on one
        of tracks changed and a stored quest that still runs names that
        track (see __stored_quest_lane_tracks), whether or not it has a
        drop on it: one picked again is watchable from now on, and one
        un-picked or switched is not.

        Without this nothing would look at the category again before the
        ordinary refresh, hours off: once nothing was left to watch for in
        it, the miner left it, and no channel of it is checked. The
        evaluation the refresh makes judges the stored drops by the lanes
        read (see __active_incomplete_drop_deadline).

        A quest naming one of picked, the tracks now read with a lane
        selected, also has its reward-group lookup and its progress read
        ordered (see __order_lane_reads): its record, read before, may hold
        neither the lane's groups nor the categories they count in."""
        if not tracks:
            return
        with _watch_reward_lock(self):
            # Read under the lock a listing stores a record under: one
            # stored just before, converted with the lanes before this
            # read's, is woken too.
            woken = [
                stored
                for stored in self.__open_stored_quests()
                if Twitch.__stored_quest_lane_tracks(stored) & set(tracks)
            ]
            if not woken:
                return
            for stored in woken:
                if Twitch.__stored_quest_lane_tracks(stored) & set(picked):
                    self.__order_lane_reads(str(stored["id"]))
            self.__note_watch_reward_starts({utc_now()})

    def __order_lane_reads(self, campaign_id) -> int:
        """Have a quest's reward-group lookup and its progress read made at
        the next evaluation, whatever their usual waits (see
        __recheck_watch_reward_categories, __refresh_watch_reward_progress,
        __load_watch_reward_campaign): a lane was picked on a track it
        names. The record read before may have nothing left to watch for,
        whose progress is read again only after an hour, and its categories
        may not hold the one the lane's groups count in, with no configured
        category left to read its progress from.

        The entry (of watch_reward_lane_reads) stays until each read has
        answered, requested after it: "lookup" until a lookup whose groups
        all came back does (see __lane_lookup_done), and the entry itself
        until a listing stores
        the record with progress (see __remember_watch_reward_campaign).
        One that does not answer is made again
        WATCH_REWARD_PROGRESS_REFRESH_SECONDS later (see __retry_lane_read).
        Returns the entry's request order. Called with watch_reward_lock
        held; entries are replaced whole, never changed in place."""
        reads = getattr(self, "watch_reward_lane_reads", None)
        if reads is None:
            reads = self.watch_reward_lane_reads = {}
        order = next(_WATCH_REWARD_REQUEST_ORDER)
        reads[campaign_id] = {
            "order": order,
            "lookup": True,
            "lookup_tried_at": None,
            "progress_tried_at": None,
            "lookup_retries": 0,
            "progress_retries": 0,
        }
        return order

    @staticmethod
    def __lanes_picked_since_conversion(stored, lanes) -> bool:
        """Whether lanes (a snapshot of the selections) has a lane picked on
        a track the stored record's conversion read otherwise ("converted_lanes",
        see campaign_from_reward_groups): un-picked, another lane, or not
        known yet. Such a record may hold neither the lane's groups nor the
        categories they count in.

        A record converted with no selection at all, or stored before records
        said which lanes they were converted with, is never taken for one:
        nothing says what it read, and a guess would order reads at every
        pass. The wake of the read that found the lane covers it (see
        __wake_for_lane_changes)."""
        converted = (stored.get("_watch_reward") or {}).get("converted_lanes")
        if not isinstance(converted, dict) or lanes is None:
            return False
        for track, before in converted.items():
            known, lane = lanes.lane_of(track)
            if lane is not None and [known, lane] != list(before or ()):
                return True
        return False

    def __order_stale_lane_reads(self, stored, lanes) -> bool:
        """Order a stored quest's reward-group lookup and progress read (see
        __order_lane_reads) and have the categories refreshed now when its
        record was converted before a lane picked in lanes (a snapshot; see
        __lanes_picked_since_conversion) and no lane read is ordered for it
        yet. Returns whether it ordered them.

        It compares what is known now with what the record was converted
        with, rather than reacting to a read's changes, so no order of a
        listing's storage and a read's wake can lose it: the record stored
        after the wake looked is caught when it is stored, and at the sync's
        next pass (see __follow_quest_lanes). One already ordered is left as
        it is, its waits and request order included; a listing converted
        with the lane read clears it (see __remember_watch_reward_campaign),
        and one still converted before it orders it again. Called with
        watch_reward_lock held."""
        campaign_id = str(stored["id"])
        if (
            self.__lane_read(campaign_id) is not None
            or self.__is_open_drop_campaign(stored) is not True
            or not Twitch.__lanes_picked_since_conversion(stored, lanes)
        ):
            return False
        self.__order_lane_reads(campaign_id)
        self.__note_watch_reward_starts({utc_now()})
        return True

    def __order_reads_for_stale_quests(self):
        """On every pass of the campaign sync: order the reads of each open
        stored quest converted before a lane picked now (see
        __order_stale_lane_reads)."""
        selections = getattr(self, "reward_track_selections", None)
        if selections is None:
            return
        with _watch_reward_lock(self):
            # The records and the lanes read together under the lock every
            # record is stored under.
            lanes = selections.snapshot()
            for stored in self.__open_stored_quests():
                self.__order_stale_lane_reads(stored, lanes)

    def __lane_read(self, campaign_id):
        """The reads a lane picked still orders for a quest (an entry of
        watch_reward_lane_reads, see __order_lane_reads), or None."""
        return (getattr(self, "watch_reward_lane_reads", None) or {}).get(campaign_id)

    @staticmethod
    def __lane_read_order(lane_read) -> Optional[int]:
        """The request order a lane read (or None) needs progress read
        after: a tray answer requested before the lane was picked holds only
        the groups of the lane selected then (see
        QuestParticipation._holds_progress). None without a lane read."""
        return None if lane_read is None else lane_read["order"]

    @staticmethod
    def __lane_read_due(lane_read, part) -> bool:
        """Whether a lane read's part ("lookup" or "progress") is to be
        made now: never tried since it was ordered, or tried
        WATCH_REWARD_PROGRESS_REFRESH_SECONDS ago without an answer."""
        tried_at = lane_read[f"{part}_tried_at"]
        return (
            tried_at is None
            or (time.time() - tried_at) >= WATCH_REWARD_PROGRESS_REFRESH_SECONDS
        )

    def __note_lane_read_tried(self, campaign_id, lane_read, part):
        """Note that the part ("lookup" or "progress") of lane_read is being
        made now, unless a newer lane read replaced it. Called with
        watch_reward_lock held."""
        reads = getattr(self, "watch_reward_lane_reads", None) or {}
        if reads.get(campaign_id) is lane_read:
            reads[campaign_id] = {**lane_read, f"{part}_tried_at": time.time()}

    def __forget_lane_read_try(self, campaign_id, lane_read, part):
        """Put the part ("lookup" or "progress") of a lane read back as
        tried when lane_read (the entry as it was before the try) says,
        unless a newer lane read replaced it: a try that is not to back off
        (see __finish_game_tied_progress). Called with watch_reward_lock
        held."""
        reads = getattr(self, "watch_reward_lane_reads", None) or {}
        current = reads.get(campaign_id)
        if current is not None and current["order"] == lane_read["order"]:
            reads[campaign_id] = {
                **current,
                f"{part}_tried_at": lane_read[f"{part}_tried_at"],
            }

    def __lane_lookup_answered(self, campaign_id, request_order):
        """A reward-group lookup requested as request_order answered: the
        lookup a lane read ordered before it is made. The progress read is
        still due for a stored record; with none, nothing is left to read.
        Called with watch_reward_lock held."""
        reads = getattr(self, "watch_reward_lane_reads", None) or {}
        lane_read = reads.get(campaign_id)
        if lane_read is None or lane_read["order"] > request_order:
            return
        if campaign_id in self.__watch_reward_campaigns():
            if lane_read["lookup"]:
                reads[campaign_id] = {**lane_read, "lookup": False}
        else:
            del reads[campaign_id]

    def __lane_lookup_done(self, campaign_id, request_order, incomplete):
        """A reward-group lookup requested as request_order came back, with
        incomplete as __request_watch_reward_groups says it: the lookup a
        lane read ordered before it is made only when every group answered
        (incomplete False; see __lane_lookup_answered). One whose groups
        partly failed may have lost the lane's, and one that found no answer
        brought none: either is made again soon (see __retry_lane_read),
        though what it did convert is used as before. Called with
        watch_reward_lock held."""
        if incomplete is False:
            self.__lane_lookup_answered(campaign_id, request_order)
        else:
            self.__retry_lane_read(campaign_id, request_order, "lookup")

    def __retry_lane_read(self, campaign_id, request_order, part):
        """A read requested as request_order, the part ("lookup" or
        "progress") of the lane read ordered before it, found no answer:
        have the categories refreshed again when it is next due,
        WATCH_REWARD_PROGRESS_REFRESH_SECONDS from now, up to
        WATCH_REWARD_UNREAD_RETRIES times in a row. Past that it is still
        due at every evaluation, which the ordinary refresh makes. A newer
        lane read has the refresh made already. Called with
        watch_reward_lock held."""
        reads = getattr(self, "watch_reward_lane_reads", None) or {}
        lane_read = reads.get(campaign_id)
        if lane_read is None or lane_read["order"] > request_order:
            return
        retries = lane_read[f"{part}_retries"]
        if retries >= WATCH_REWARD_UNREAD_RETRIES:
            return
        reads[campaign_id] = {**lane_read, f"{part}_retries": retries + 1}
        self.__note_watch_reward_starts(
            {utc_now() + timedelta(seconds=WATCH_REWARD_PROGRESS_REFRESH_SECONDS)}
        )

    def __forget_lane_reads(self):
        """Forget the lane reads of quests no longer followed (see
        __followed_quest_lanes): closed or ended before their reads
        answered.

        Which quests are followed is read under the lock that every record
        stored, waiting lookup noted and lane read ordered takes: read
        before it, a lane read ordered meanwhile for a quest a channel
        listing just stored would be taken for a closed quest's, and the
        reads it orders never made."""
        with _watch_reward_lock(self):
            reads = getattr(self, "watch_reward_lane_reads", None)
            if not reads:
                return
            _, followed = self.__followed_quest_lanes()
            for campaign_id in [
                campaign_id for campaign_id in reads if campaign_id not in followed
            ]:
                del reads[campaign_id]

    def __followed_quest_lanes(self):
        """(the tracks, the quest IDs) of the open stored quests (see
        __open_stored_quests, __stored_quest_lane_tracks) and the quests
        waiting for a lane (see __waiting_lane_lookups). Takes no lock."""
        tracks = set()
        followed = set()
        for stored in self.__open_stored_quests():
            tracks |= Twitch.__stored_quest_lane_tracks(stored)
            followed.add(str(stored["id"]))
        for campaign_id, said in self.__waiting_lane_lookups().items():
            tracks |= set(said["lane_tracks"])
            followed.add(campaign_id)
        return tracks, followed

    @staticmethod
    def __stored_quest_lane_tracks(stored) -> set:
        """Every track a stored quest record names with a lane: those of all
        its groups, left out or not (see campaign_from_reward_groups), and
        those its drops, kept or kept aside (earlier_drops), are on, for a
        record stored before it said which. A quest whose drops are all on
        no lane can still have a group waiting for a lane to be picked."""
        details = stored.get("_watch_reward") or {}
        return (
            {str(track) for track in details.get("lane_tracks") or ()}
            | lane_drop_tracks(stored.get("timeBasedDrops"))
            | lane_drop_tracks((details.get("earlier_drops") or {}).values())
        )

    def __waiting_lane_lookups(self) -> dict:
        """The quests with no stored record whose reward-group lookup found
        every group waiting for a lane to be picked, by ID: what the lookup
        said (an entry of watch_reward_unwatchable), whose "lane_tracks" are
        the lanes it was converted with (see __load_watch_reward_campaign).
        Not one a listing has named as closed or whose end date has passed:
        nothing would be watched for in it. Read without the lock: entries
        are replaced whole, never changed in place."""
        stored = getattr(self, "watch_reward_campaigns", None) or {}
        words = getattr(self, "watch_reward_listing_word", None) or {}
        now = utc_now()
        waiting = {}
        for campaign_id, said in list(
            (getattr(self, "watch_reward_unwatchable", None) or {}).items()
        ):
            if (
                not isinstance(said, dict)
                or not said.get("lane_tracks")
                or said.get("asks_for_no_watch_time") is True
                or campaign_id in stored
                or self.__quest_named_closed(campaign_id)
            ):
                continue
            word = words.get(campaign_id)
            ends_at = word[4] if word is not None else None
            if ends_at is not None and ends_at <= now:
                continue
            waiting[campaign_id] = said
        return waiting

    def __wake_waiting_lane_lookups(self):
        """End the lookup wait of a quest waiting for a lane (see
        __waiting_lane_lookups) once a track it waits on has a selection
        read that differs from the one its lookup was converted with, and
        have the categories refreshed now: the evaluation that refresh makes
        looks the quest up again, with the lane read (see
        __load_watch_reward_campaign). Without this a lane picked on Twitch
        would wait out WATCH_REWARD_LOOKUP_RETRY_SECONDS, and the ordinary
        refresh, with no record stored for __wake_for_lane_changes to find.

        It compares what is known now with what the lookup used, rather
        than reacting to a read's changes, so a read that lands while a
        lookup is on its way, on another thread, is not missed: the next
        call sees the difference. Each difference is taken once: the entry
        is brought up to date with it. A track no longer known (forgotten)
        wakes nothing."""
        selections = getattr(self, "reward_track_selections", None)
        if selections is None:
            return
        waiting = self.__waiting_lane_lookups()
        if not waiting:
            return
        lanes = selections.snapshot()
        woken = False
        with _watch_reward_lock(self):
            unwatchable_by_id = getattr(self, "watch_reward_unwatchable", None) or {}
            for campaign_id, said in waiting.items():
                if unwatchable_by_id.get(campaign_id) is not said:
                    # Replaced meanwhile (a newer lookup): judged next time.
                    continue
                before = said["lane_tracks"]
                current = {track: list(lanes.lane_of(track)) for track in before}
                if current == before:
                    continue
                unwatchable_by_id[campaign_id] = {**said, "lane_tracks": current}
                if any(
                    current[track] != before[track] and current[track][0]
                    for track in current
                ):
                    failures = getattr(self, "watch_reward_lookup_failures", None)
                    if failures is not None:
                        failures.pop(campaign_id, None)
                    # A lookup on its way, sent before this, was converted
                    # with the lanes before: its failure sets no new wait
                    # (see __load_watch_reward_campaign).
                    wakes = getattr(self, "watch_reward_lane_wakes", None)
                    if wakes is None:
                        wakes = self.watch_reward_lane_wakes = {}
                    # The lookup it calls for is retried soon when Twitch
                    # doesn't answer it (see __order_lane_reads).
                    wakes[campaign_id] = self.__order_lane_reads(campaign_id)
                    woken = True
            if woken:
                self.__note_watch_reward_starts({utc_now()})

    def __follow_quest_lanes(self):
        """On every pass of the campaign sync: keep the tracks the stored
        quests name (see __stored_quest_lane_tracks), and those quests
        waiting for a lane wait on
        (see __waiting_lane_lookups), among those read
        (TrackSelections.note_tracks), read the lanes selected on them when
        a read is due (see __refresh_track_selections), order the reads of a
        stored quest converted before a lane picked now (see
        __order_reads_for_stale_quests), and end the lookup wait of a quest
        whose lane was picked (see __wake_waiting_lane_lookups).

        Channel listings read them too, but only when a channel is checked:
        once nothing is left to watch for in a quest (its lane un-picked,
        say, or never picked), the miner can leave its categories and check
        no channel that lists it. A lane picked on Twitch is then read here
        within TRACK_SELECTION_REFRESH_SECONDS, and the sync's own views
        (see __campaign_for_stream) and the categories (see
        __wake_for_lane_changes, __wake_waiting_lane_lookups) follow it.

        A read is due here also for tracks only a lookup or a listing noted
        (TrackSelections forgets them in time when nothing notes them
        again); with no track noted, nothing is read."""
        selections = getattr(self, "reward_track_selections", None)
        if selections is None:
            return
        tracks, _ = self.__followed_quest_lanes()
        # A quest that closed or ended before its lane reads answered.
        self.__forget_lane_reads()
        selections.note_tracks(tracks)
        self.__refresh_track_selections()
        # A record stored after the wake of a read looked at the stored
        # quests, converted with the lanes before it.
        self.__order_reads_for_stale_quests()
        self.__wake_waiting_lane_lookups()

    def __with_stored_watch_rewards(
        self, campaigns, channel_id=None, login=None
    ) -> list:
        """`campaigns` followed by the stored reward campaigns that are
        still running and not among them. One Twitch's account-wide listing
        named as closed is not running, whatever its end date: the record
        is all that says it counts on this channel.

        A quest tied to one game (#563) counts only on a channel taking
        part, which only the channel's tray says, and its read just failed:
        it is added only for a channel watched for Drops (see
        __watched_for_drops) whose tray listed it last (see
        QuestParticipation.eligible; channel_id and login are the
        channel's)."""
        campaigns = list(campaigns or [])
        current = self.__watched_for_drops(login)
        listed = {
            str(campaign.get("id"))
            for campaign in campaigns
            if isinstance(campaign, dict)
        }
        return campaigns + [
            stored
            for campaign_id, stored in list(
                (getattr(self, "watch_reward_campaigns", None) or {}).items()
            )
            if campaign_id not in listed
            and self.__is_open_drop_campaign(stored) is True
            and not self.__quest_named_closed(campaign_id)
            and (
                not self.__game_tied_quest(campaign_id)
                or self.__quest_participation().eligible(
                    channel_id, campaign_id, current=current
                )
            )
        ]

    def __get_reward_campaigns_raw_query(self, before_send=None):
        # before_send: called right before each send of each page, retries
        # included (see __send_stamped).
        post_raw = self.gql.post_gql_request_raw
        hook = (
            {"before_send": before_send}
            if before_send is not None and self.__accepts_before_send(post_raw)
            else {}
        )
        query_variants = [
            {
                "name": "root_rewardCampaignsAvailableToUser_object",
                "query": (
                    "query MinerRewardCampaignsRaw{"
                    "rewardCampaignsAvailableToUser{"
                    "id name status startsAt endsAt isSitewide "
                    "unlockRequirements{minuteWatchedGoal subsGoal} "
                    "game{id slug displayName name}"
                    "}"
                    "}"
                ),
                "path": ["data", "rewardCampaignsAvailableToUser"],
                "is_connection": False,
            },
        ]

        campaigns_by_id = {}
        debug = {"variants": []}

        for variant in query_variants:
            cursor = None
            pages = 0
            variant_errors = []
            variant_count = 0

            while pages < 20:
                pages += 1
                payload = {
                    "operationName": "MinerRewardCampaignsRaw",
                    "query": variant["query"],
                    "variables": (
                        {"first": 100, "after": cursor}
                        if variant["is_connection"] is True
                        else {}
                    ),
                }

                try:
                    response = post_raw(payload["operationName"], payload, **hook)
                except RetryError as error:
                    variant_errors.append(str(error))
                    break
                if not isinstance(response, dict):
                    break

                if response.get("errors"):
                    variant_errors.extend(response.get("errors") or [])
                    break

                node = response
                for key in variant["path"]:
                    if not isinstance(node, dict):
                        node = None
                        break
                    node = node.get(key)

                if node in [None, {}]:
                    break

                if variant["is_connection"] is True and isinstance(node, dict):
                    edges = node.get("edges", []) or []
                    for edge in edges:
                        campaign = edge.get("node") if isinstance(edge, dict) else None
                        if not isinstance(campaign, dict):
                            continue
                        campaign_id = campaign.get("id")
                        if campaign_id in [None, ""]:
                            continue
                        campaigns_by_id[str(campaign_id)] = campaign
                        variant_count += 1

                    page_info = (
                        node.get("pageInfo", {}) if isinstance(node, dict) else {}
                    )
                    has_next = (
                        page_info.get("hasNextPage") is True
                        if isinstance(page_info, dict)
                        else False
                    )
                    cursor = (
                        page_info.get("endCursor")
                        if isinstance(page_info, dict)
                        else None
                    )
                    if has_next is not True or cursor in [None, ""]:
                        break
                elif isinstance(node, list):
                    for campaign in node:
                        if not isinstance(campaign, dict):
                            continue
                        campaign_id = campaign.get("id")
                        if campaign_id in [None, ""]:
                            continue
                        campaigns_by_id[str(campaign_id)] = campaign
                        variant_count += 1
                    break
                elif isinstance(node, dict):
                    campaign_id = node.get("id")
                    if campaign_id not in [None, ""]:
                        campaigns_by_id[str(campaign_id)] = node
                        variant_count += 1
                    break
                else:
                    break

            debug["variants"].append(
                {
                    "name": variant["name"],
                    "pages": pages,
                    "captured": variant_count,
                    "errors": variant_errors,
                }
            )

        campaigns = list(campaigns_by_id.values())
        for campaign in campaigns:
            if isinstance(campaign, dict):
                campaign["_is_reward_campaign"] = True
        debug["total_unique"] = len(campaigns)
        return campaigns, debug

    @staticmethod
    def __normalize_completed_reward_campaigns(inventory, error_paths):
        """Make completedRewardCampaigns say whether it can be trusted.

        A delivered list is kept when any entry survived: errors inside
        individual entries leave the rest usable (a failed metadata field can
        still leave a valid campaign ID that category discovery must treat as
        completed, and signature matching recovers what it can; see
        completed_badge_campaign_signatures). The field becomes None
        ("errored") when an error covers it (on the list or inside it, on a
        parent path, or without a path) and it carries no entry to read: no
        list, since the failure may have nulled or dropped it, or a list
        whose entries all failed to null, which says no more than a null
        list. Like a null list, it stands discovery down until a usable list
        has loaded once, even if the same entries fail on every read. An
        empty list is kept: a list that failed to resolve comes back null,
        so [] means it resolved and the errors are elsewhere. Otherwise a
        missing list is removed ("missing"): an account with no completions
        gets [], so a null or absent list without an error is a response
        shape the consumers cannot trust as "nothing completed" but also
        must not wait on forever.
        """
        key = "completedRewardCampaigns"
        completions = inventory.get(key)
        completions_path = ("currentUser", "inventory", key)
        errored = any(
            path[:3] == completions_path or completions_path[: len(path)] == path
            for path in error_paths
        )
        if isinstance(completions, list) and not (
            errored
            and completions
            and not any(isinstance(record, dict) for record in completions)
        ):
            return
        if errored:
            inventory[key] = None
        else:
            inventory.pop(key, None)

    def __get_inventory(self):
        _drop_inventory_state.inventory = None
        _drop_inventory_state.started = time.monotonic()
        _drop_inventory_state.error_paths = frozenset()
        try:
            inventory_response = self.gql.get_inventory()
            inventory = getattr(inventory_response, "inventory", None)
            if not isinstance(inventory, dict):
                # An error on currentUser or its inventory nulls the whole
                # object. Report it like any other failed load so callers
                # never receive something they cannot read.
                logger.error(
                    "Unable to load drops inventory: Twitch returned no "
                    "inventory. Errors: "
                    f"{getattr(inventory_response, 'errors', None)}"
                )
                return {}
            error_paths = {
                tuple(error.path or []) for error in inventory_response.errors or []
            }
            self.__normalize_completed_reward_campaigns(inventory, error_paths)
            if inventory_response.errors:
                only_optional_errors = error_paths.issubset(
                    {("currentUser", "inventory", "gameEventDrops")}
                )
                message = (
                    "Twitch returned partial drops inventory data; continuing with "
                    f"the available fields. Errors: {inventory_response.errors}"
                )
                if only_optional_errors:
                    self.__log_drop_check(message, level=logging.DEBUG)
                else:
                    logger.warning(message, extra={"emoji": ":warning:"})
            for awarded_drop in inventory.get("gameEventDrops", []) or []:
                if not isinstance(awarded_drop, dict):
                    continue
                cache_key = awarded_drop.get("id")
                if cache_key in [None, ""]:
                    cache_key = "|".join(
                        [
                            str(awarded_drop.get("name") or ""),
                            str(awarded_drop.get("imageURL") or ""),
                        ]
                    )
                if cache_key:
                    self.awarded_game_event_drops[str(cache_key)] = awarded_drop
            self.__cache_drop_inventory_progress(inventory)
            with self.__inventory_completions_lock():
                self.__merge_completed_drop_campaigns(inventory)
                # Sync and startup inventory reads also observe completions.
                # Keep their evidence even if the next discovery-specific
                # fetch fails.
                self.__record_completed_badge_campaigns(inventory)
            if self.log_drop_checks is True:
                campaigns_in_progress = (
                    inventory.get("dropCampaignsInProgress", []) or []
                )
                awarded_rewards = inventory.get("gameEventDrops", []) or []
                completed_campaigns = (
                    inventory.get("completedRewardCampaigns", []) or []
                )
                self.__log_drop_check(
                    "inventory summary"
                    f" campaigns_in_progress={len(campaigns_in_progress)}"
                    f" game_event_rewards={len(awarded_rewards)}"
                    f" cached_game_event_rewards={len(self.awarded_game_event_drops)}"
                    f" completed_campaigns={len(completed_campaigns)}",
                    level=logging.DEBUG,
                )
            _drop_inventory_state.inventory = inventory
            _drop_inventory_state.error_paths = frozenset(error_paths)
            return inventory
        except RetryError as error:
            logger.error(f"Unable to load drops inventory: {error}")
            return {}
        except (ValueError, KeyError, TypeError):
            self.__log_drop_check("failed to parse inventory response")
            return {}

    def __drops_dashboard_withheld_lock(self):
        # Defensive getattr: some tests construct Twitch via __new__ and skip
        # __init__ (mirroring __completed_drop_campaigns_lock).
        lock = getattr(self, "drops_dashboard_withheld_lock", None)
        if lock is None:
            lock = Lock()
            self.drops_dashboard_withheld_lock = lock
        return lock

    def __get_drops_dashboard(
        self, status=None, return_raw: bool = False, before_send=None
    ):
        # before_send: called right before each send of the request, retries
        # included (see __send_stamped).
        request_failed = False
        try:
            query = self.gql.get_viewer_drops_dashboard
            response = (
                query(before_send=before_send)
                if before_send is not None and self.__accepts_before_send(query)
                else query()
            ).raw_response
        except RetryError as error:
            logger.error(f"Unable to load drops dashboard: {error}")
            request_failed = True
            response = {}
        data = response.get("data") if isinstance(response, dict) else None
        current_user = data.get("currentUser") if isinstance(data, dict) else None
        # Category discovery reads this to tell "the dashboard reported no
        # open campaign" apart from "the dashboard request failed". A reply
        # without the viewer (null currentUser, as an invalid token or a
        # GraphQL error gives) or whose errors nulled its campaign list
        # evaluated nothing either.
        # A null campaign list without errors also evaluated nothing under the
        # Android login (#228). The TV login gets that reply every time,
        # because Twitch withholds the list from it, so there it still counts
        # as loaded: treating it as down would keep the dashboard outage
        # handling on for the whole run. Android may start getting the same
        # reply, so those replies are counted in a streak: the first one is
        # an ERROR, and once the streak reaches DROPS_DASHBOARD_WITHHELD_LIMIT
        # the list counts as withheld and loaded, with one warning. A reply
        # with a list resets the streak. Request failures and replies with
        # errors are not counted.
        android_withheld = (
            not request_failed
            and isinstance(current_user, dict)
            and current_user.get("dropCampaigns") is None
            and not response.get("errors")
            and self.__client_id() == ANDROID_CLIENT_ID
        )
        # The sync and discovery threads share the streak. Update it under a
        # lock and use the value this call wrote, so each count is seen by
        # exactly one call and the warning is logged once.
        with self.__drops_dashboard_withheld_lock():
            if (
                isinstance(current_user, dict)
                and current_user.get("dropCampaigns") is not None
            ):
                self.drops_dashboard_withheld_streak = 0
            elif android_withheld:
                self.drops_dashboard_withheld_streak = (
                    getattr(self, "drops_dashboard_withheld_streak", 0) + 1
                )
            withheld_streak = getattr(self, "drops_dashboard_withheld_streak", 0)
        unavailable = not isinstance(current_user, dict) or (
            current_user.get("dropCampaigns") is None
            and bool(response.get("errors") or self.__client_id() == ANDROID_CLIENT_ID)
        )
        if android_withheld:
            unavailable = withheld_streak < DROPS_DASHBOARD_WITHHELD_LIMIT
        if unavailable and not request_failed:
            errors = response.get("errors") if isinstance(response, dict) else None
            message = (
                "Unable to load drops dashboard: the response carried no "
                f"campaign data (errors: {errors})"
            )
            if android_withheld and withheld_streak > 1:
                self.__log_drop_check(message, level=logging.DEBUG)
            else:
                logger.error(message)
        if android_withheld and withheld_streak == DROPS_DASHBOARD_WITHHELD_LIMIT:
            logger.warning(
                "Twitch has withheld the Drops campaign list from the Android "
                f"app login for {withheld_streak} refreshes in a row, so it is "
                "treated as empty. Drop campaigns come from your inventory, the "
                "channels' listed campaigns and the shared Drops gist instead.",
                extra={"emoji": ":warning:"},
            )
        _drops_dashboard_state.unavailable = unavailable
        if not isinstance(data, dict):
            data = {}
        if not isinstance(current_user, dict):
            current_user = {}
        campaigns = []

        # Twitch's schema splits campaigns by how they're completed, not by
        # what they reward: dropCampaigns* are finished with watch time
        # (regardless of whether the prize is an in-game item or a badge),
        # while rewardCampaigns* require spending money (subscribing,
        # gifting, cheering). Tag each campaign with its earn-mechanism here,
        # at the only point where the source field name is still known, so
        # later eligibility checks can exclude purchase-gated campaigns
        # without touching genuine watch-time badge drops.
        for key, is_reward in [
            ("dropCampaigns", False),
            ("rewardCampaigns", True),
            ("dropCampaignsInProgress", False),
            ("rewardCampaignsInProgress", True),
        ]:
            for campaign in current_user.get(key, []) or []:
                if isinstance(campaign, dict):
                    campaign.setdefault("_is_reward_campaign", is_reward)
                campaigns.append(campaign)

        # Twitch may place globally available reward campaigns here.
        for campaign in list(
            data.get("rewardCampaignsAvailableToUser", []) or []
        ) + list(current_user.get("rewardCampaignsAvailableToUser", []) or []):
            if isinstance(campaign, dict):
                campaign.setdefault("_is_reward_campaign", True)
            campaigns.append(campaign)

        campaigns_by_id = {}
        for campaign in campaigns:
            if not isinstance(campaign, dict):
                continue
            campaign_id = campaign.get("id")
            if campaign_id:
                campaigns_by_id[campaign_id] = campaign
        campaigns = list(campaigns_by_id.values())

        if status is not None:
            normalized_status = status.upper()
            if normalized_status == "OPEN":
                campaigns = [
                    campaign
                    for campaign in campaigns
                    if isinstance(campaign, dict)
                    and self.__is_open_drop_campaign(campaign) is True
                ]
            else:
                campaigns = (
                    list(
                        filter(
                            lambda x: isinstance(x, dict)
                            and str(x.get("status") or "").upper() == normalized_status,
                            campaigns,
                        )
                    )
                    or []
                )

        if return_raw is True:
            return campaigns, response

        return campaigns

    def __watch_reward_campaigns(self) -> dict:
        # Defensive getattr: some tests construct Twitch via __new__.
        campaigns = getattr(self, "watch_reward_campaigns", None)
        if campaigns is None:
            campaigns = self.watch_reward_campaigns = {}
        return campaigns

    def __finished_drop_repeat_state(self):
        # Absent in tests that build Twitch with object.__new__.
        state = getattr(self, "finished_drop_repeat_state", None)
        return state if isinstance(state, tuple) else (MappingProxyType({}), 0)

    def __note_repeat_drop_ids(self, stored):
        """With watch_reward_lock held, once __keep_repeat_drop_ids has
        numbered `stored`, a record with progress: keep what each of its
        repeating groups was stored with, for the finished Drops save to
        write (see FinishedDropsState), so that after a restart the group's
        next listing is numbered after it (#353). Returns whether that made
        a new version to save.

        A reconcile: a listing that shows every group as already kept makes
        no new version, so the steady state saves nothing. A group the
        listing leaves out keeps its entry, as the record keeps its drop
        (earlier_drops). An entry of a campaign with no readable end is
        left out, as it could never be pruned: after a restart its repeats
        are numbered from Twitch's count, as before.

        Replaced whole, never changed in place: a save reads it without a
        lock, end()'s from a signal handler included."""
        campaign_id = str(stored.get("id") or "")
        current, version = self.__finished_drop_repeat_state()
        updated = dict(current)
        for drop in stored.get("timeBasedDrops") or []:
            group = drop["_reward_group"]
            if group.get("repeat") is None:
                continue
            updated[(campaign_id, str(group["id"]))] = FinishedDropRepeat(
                repeat=group["repeat"],
                grants=group.get("grants") or 0,
                claimable=group.get("claimable") is True,
                finished=group.get("finished") is True,
                times=group.get("times"),
                campaign_end=stored.get("endAt"),
            )
        now = time.time()
        kept = normalize_finished_drop_repeats(current, now)
        updated = normalize_finished_drop_repeats(updated, now)
        if updated == kept:
            if kept != dict(current):
                # Only ended ones pruned, which no save writes anyway.
                self.finished_drop_repeat_state = (MappingProxyType(kept), version)
            return False
        self.finished_drop_repeat_state = (MappingProxyType(updated), version + 1)
        return True

    def __remember_watch_reward_campaign(self, campaign, requested=None):
        """Record a reward campaign converted by campaign_from_reward_groups
        and return the stored copy, or None when it is not one.

        The record is what every later reader gets for the campaign, in
        place of Twitch's DropCampaignDetails answer: that one files the
        campaign under "Special Events" and cannot say which repeat of a
        group is current. A record without progress (from the reward-group
        lookup) never replaces one that has it, and neither does a listing
        requested before the stored one was: two threads list channels, and
        the slower answer can be the older one. `requested` is the (time,
        order number) of the listing's send that produced the answer, taken
        again on each retry."""
        if not is_watch_reward_campaign(campaign):
            return None
        campaign_id = str(campaign.get("id") or "")
        if campaign_id == "":
            return None
        known = self.__watch_reward_campaigns()
        twitch_login = getattr(self, "twitch_login", None)
        try:
            user_id = twitch_login.get_user_id() if twitch_login is not None else None
        except Exception as error:
            # The ID can take a request of its own. Without it the record is
            # stored all the same, minus the claim IDs, which the next listing
            # fills in: its caller reads some errors as a failed listing.
            self.__log_drop_check(
                f"unable to get the account's user ID for reward claims: {error}",
                level=logging.DEBUG,
            )
            user_id = None
        stored = with_claim_instance_ids(copy.deepcopy(campaign), user_id)
        # A quest tied to one game (#563) is stored marked so, whichever
        # answer brought it: the tray's carries no isSitewide, the listing
        # does. Marked, it is noted with its game once stored (below). The
        # mark is kept tidy only: readers ask the registry first (see
        # __game_tied_quest), so a word another thread takes after this
        # read, before the record is stored, still holds.
        participation = self.__quest_participation()
        game_tied = participation.game_tied(campaign_id)
        if game_tied is not None and not is_game_tied_campaign(stored):
            stored["_watch_reward"]["game_tied"] = True
            stored["_watch_reward"]["game"] = game_tied or None
        if stored["_watch_reward"].get("progress_known") is not True:
            # Only the reward-group lookup answered, which reads every group
            # as not started. That is no ground to watch: a quest the account
            # finished looks the same, and the inventory's completed flag is
            # not trusted for these. Kept for its categories, where a channel
            # listing will report the progress of a campaign that can be
            # earned.
            stored["timeBasedDrops"] = []
        stored["_is_reward_campaign"] = False
        read_at, request_order = requested or (
            time.time(),
            next(_WATCH_REWARD_REQUEST_ORDER),
        )
        stored["_watch_reward"]["read_at"] = read_at
        stored["_watch_reward"]["request_order"] = request_order
        # Every key the record's readers write later is in it from the
        # start, and they replace values rather than change them in place:
        # other threads deep-copy the record without a lock, and a dict or
        # set that grows meanwhile makes the copy fail.
        stored["_watch_reward"].update(
            {
                "refresh_attempted_at": 0,
                "refresh_offset": 0,
                "refresh_channels_unanswered": frozenset(),
                "unread_retries": 0,
                "categories_checked_at": None,
                "groups_incomplete": (
                    stored["_watch_reward"].get("groups_incomplete") is True
                ),
                # The request order of the answer groups_incomplete and the
                # categories come from (a recheck's can be newer than the
                # listing's).
                "groups_order": request_order,
                "restarted_at": {},
                "earlier_drops": {},
                # A sitewide quest's too: a listing that ties it to a game
                # later marks the stored record (see __apply_quest_word).
                "game_tied": stored["_watch_reward"].get("game_tied") is True,
                "game": stored["_watch_reward"].get("game"),
            }
        )
        # Compared and stored under one lock: the reward-group lookup runs on
        # the discovery thread while a channel listing can arrive on another.
        # Under the report-order lock too: this forgets what was saved for a
        # drop that started over and notes the rewards seen earned, and a
        # row decided on the record before must be written before either
        # (see __save_drop_snapshot_if_new). So a listing waits for a row
        # being written, the main loop's category refresh included; the
        # claim thread and the main loop's checks of what is due do not.
        with _drop_report_order_lock(self), _watch_reward_lock(self):
            previous = known.get(campaign_id)
            # Tidiness only (readers ask the registry first, see
            # __game_tied_quest): no stale mark, and none lost.
            if participation.sitewide(campaign_id):
                # The newest listing says it is sitewide: a mark the
                # conversion took before that word (or from an older one)
                # is stale.
                if is_game_tied_campaign(stored):
                    stored["_watch_reward"]["game_tied"] = False
                    stored["_watch_reward"]["game"] = None
            elif is_game_tied_campaign(previous) and not is_game_tied_campaign(stored):
                # Nor does a record converted without the mark lose it: a
                # tray's carries no isSitewide, and the mark is the word
                # for a quest the registry has none on.
                stored["_watch_reward"]["game_tied"] = True
                stored["_watch_reward"]["game"] = previous["_watch_reward"].get("game")
            _, groups_incomplete = self.__note_groups_word(
                campaign_id,
                request_order,
                stored["_watch_reward"].get("groups_incomplete") is True,
            )
            if (
                previous is not None
                and previous["_watch_reward"].get("progress_known") is True
                and (
                    stored["_watch_reward"].get("progress_known") is not True
                    # An answer that arrives after a newer one would undo it:
                    # a repeat claimed in between would read as waiting to be
                    # claimed again, and the one after it as a repeat more.
                    or (previous["_watch_reward"].get("request_order") or 0)
                    > request_order
                )
            ):
                if request_order > (previous["_watch_reward"].get("groups_order") or 0):
                    # The progress stays, but this answer's word on the
                    # groups is the newer one.
                    self.__take_groups_word(stored, previous)
                self.__set_groups_incomplete(previous, groups_incomplete)
                return previous
            if previous is not None:
                self.__keep_earned_repeats_listed_as_waiting(previous, stored)
                previous_details = previous["_watch_reward"]
                # A track the record before followed stays followed.
                self.__take_lane_tracks(previous_details, stored["_watch_reward"])
                if (previous_details.get("groups_order") or 0) > request_order:
                    # An answer requested after this one (a recheck, or
                    # another lookup) said what the groups are: it stays.
                    self.__take_groups_word(previous, stored)
                    stored["_watch_reward"]["categories_checked_at"] = (
                        previous_details.get("categories_checked_at")
                    )
            # The newest answer's word on the groups, whichever record
            # carried it.
            self.__set_groups_incomplete(stored, groups_incomplete)
            self.__keep_repeat_drop_ids(
                previous, stored, self.__finished_drop_repeat_state()[0]
            )
            repeats_changed = stored["_watch_reward"].get(
                "progress_known"
            ) is True and self.__note_repeat_drop_ids(stored)
            self.__forget_snapshots_of_restarted_drops(previous, stored)
            news = self.__watch_reward_progress_news(previous, stored)
            now = utc_now()
            starts = set()
            for drop in stored.get("timeBasedDrops") or []:
                group = drop["_reward_group"]
                if group.get("finished") is True:
                    continue
                # The drop's own start, or for a repeat waiting to be claimed
                # the window that follows it.
                for value in (drop.get("startAt"), group.get("next_start")):
                    starts_at = self.__parse_twitch_datetime(value)
                    if starts_at is not None and starts_at > now:
                        starts.add(starts_at)
                # A repeat due before the campaign ends is due when its
                # window closes, and starts over in the next one if it is
                # not finished by then. Should its channels go offline
                # first, nothing else would look at the category when that
                # window opens (see __watch_reward_windows_opened).
                ends_at = self.__parse_twitch_datetime(drop.get("endAt"))
                if (
                    group.get("claimable") is not True
                    and drop.get("endAt") != stored.get("endAt")
                    and ends_at is not None
                    and ends_at > now
                ):
                    starts.add(ends_at)
                next_start = self.__parse_twitch_datetime(group.get("next_start"))
                if next_start is not None and next_start <= now:
                    # That window is open already, and this listing still
                    # shows the repeat before it. Looked at again when the
                    # next read is due: its claim is on its way.
                    starts.add(
                        now + timedelta(seconds=WATCH_REWARD_PROGRESS_REFRESH_SECONDS)
                    )
            if user_id is None and any(
                drop["_reward_group"].get("claimable") is True
                for drop in stored.get("timeBasedDrops") or []
            ):
                # A reward to claim, stored without the claim ID made from
                # the account's user ID. Nothing is claimed without one and
                # a reward waiting to be claimed is no reason to watch, so
                # no listing would come to fill it in before the ordinary
                # refresh: read again when the next read is due.
                starts.add(
                    now + timedelta(seconds=WATCH_REWARD_PROGRESS_REFRESH_SECONDS)
                )
            self.__note_watch_reward_starts(starts)
            self.__note_read_for_locked_reward_group(stored, read_at)
            counted = self.__note_earned_reward_rows(previous, stored)
            known[campaign_id] = stored
            lane_reads = getattr(self, "watch_reward_lane_reads", None) or {}
            lane_read = lane_reads.get(campaign_id)
            if (
                lane_read is not None
                and stored["_watch_reward"].get("progress_known") is True
                and request_order > lane_read["order"]
            ):
                # A listing sent after the lane was picked: converted with it,
                # it brings the groups, their categories and progress.
                del lane_reads[campaign_id]
            # Converted before a lane was picked that is read now: the wake
            # that read called for may have looked at the stored quests
            # before this record was among them. Read under this lock, so a
            # read that lands after it is seen by that wake instead.
            selections = getattr(self, "reward_track_selections", None)
            if selections is not None and not self.__quest_named_closed(campaign_id):
                self.__order_stale_lane_reads(stored, selections.snapshot())
        if is_game_tied_campaign(stored):
            # Known by ID to the channel listings, which convert it as a
            # quest (see campaign_from_channel_progress).
            participation.note_game_tied(
                campaign_id,
                stored["_watch_reward"]["game"],
                ends_at=self.__quest_end_time([stored]),
            )
        # Outside every lock, like __record_finished_drops: the miner's
        # listener only wakes its saver.
        listener = getattr(self, "finished_drops_listener", None)
        if repeats_changed and listener is not None:
            try:
                listener()
            except Exception:
                logger.debug(
                    "Unable to schedule the finished Drops save", exc_info=True
                )
        # The inventory lists a reward campaign as completed once any of its
        # groups is (a claimed subscription reward, say), and the account-wide
        # evaluation files every reward campaign as purchase-gated. Neither
        # holds for this one: its own drops say what is left.
        reward_campaign_ids = getattr(self, "reward_campaign_ids", None)
        if reward_campaign_ids:
            reward_campaign_ids.discard(campaign_id)
        with self.__completed_drop_campaigns_lock():
            completed = getattr(self, "completed_drop_campaigns", None) or set()
            if campaign_id in completed:
                self.completed_drop_campaigns = set(completed) - {campaign_id}
        self.__publish_watch_reward_progress(campaign_id)
        self.__finish_earned_reward_rows(stored, counted)
        # A listing may have named it as not open before this record was
        # stored: its rows are ended as when a listing names it so.
        self.__reconcile_quest_rows(campaign_id)
        # Said outside the lock: a log line can go out to a notifier.
        for earned, line in news:
            if earned:
                logger.info(
                    line,
                    extra={"emoji": ":gift:", "event": Events.DROP_CLAIM},
                )
            else:
                logger.info(
                    line,
                    extra={
                        "emoji": ":bar_chart:",
                        "event": Events.DROP_STATUS,
                        **SKIP_NOTIFICATIONS,
                    },
                )
        return stored

    def __note_earned_reward_rows(self, previous, stored) -> dict:
        """Remember the rewards the record being stored shows were earned,
        over `previous`, the record it replaces, for the report rows to be
        marked by (see __finish_earned_reward_rows). Returns the repeats
        Twitch counted by itself, by drop ID, as they were recorded before.
        Called with the watch-reward lock held.

        Earned are

        - the repeat a group was on when its count went up, unless it is
          now waiting to be claimed: its claim writes its row;
        - a drop Twitch reports earned;
        - on the first record of a group in a session, as many of the
          repeats before its current one as Twitch has counted. They are
          numbered from that count alone then, which repairs the rows an
          earlier session left in progress. Only those: a row left as
          failed may be a repeat lost waiting to be claimed, which the
          count does not tell from an earned one.

        A group that pays out once every repeat is in has earned nothing
        until the last: a repeat counted before that is remembered as
        counted, which fills in its row's minutes and leaves it in
        progress. Its rows are earned together, with the reward.

        Not every repeat numbered below the current one: the number also
        moves on from a lost repeat (see __keep_repeat_drop_ids), and a
        count that goes up later does not say which of the repeats before
        it was the one earned.

        Remembered with the record, under its lock: a snapshot is checked
        against both under that lock (see __reward_snapshot_is_stale). Were
        the repeat known as earned only later, a copy of it from before,
        saved as failed in between, could be written over the row marked
        as earned."""
        before = {}
        if (
            previous is not None
            and previous["_watch_reward"].get("progress_known") is True
        ):
            before = {
                **(previous["_watch_reward"].get("earlier_drops") or {}),
                **{
                    drop["_reward_group"]["id"]: drop
                    for drop in previous.get("timeBasedDrops") or []
                },
            }
        # (drop ID, seen earned): True when a record showed it; False for a
        # row taken as earned from the count alone, on a first record or
        # with the last repeat of a group that pays out once; None for a
        # repeat counted toward such a group's reward, not earned yet.
        earned = set()
        counted = {}
        for drop in stored.get("timeBasedDrops") or []:
            group = drop["_reward_group"]
            was = before.get(group["id"])
            grants = group.get("grants") or 0
            toward_one_reward = group.get("complete_all") is True
            unearned = toward_one_reward and grants < (group.get("times") or 1)
            if was is None:
                for number in range(min(group.get("repeat") or 0, grants)):
                    earned.add(
                        (
                            repeat_drop_id(group["id"], number),
                            None if unearned else False,
                        )
                    )
            elif grants > (
                was["_reward_group"].get("grants") or 0
            ) and not self.__counted_repeat_waits_for_its_claim(drop, was):
                earned.add((str(was["id"]), None if unearned else True))
                if not unearned:
                    counted[str(was["id"])] = was
            if (drop.get("self") or {}).get("isClaimed") is True:
                earned.add((str(drop["id"]), True))
                if toward_one_reward:
                    for number in range(group.get("repeat") or 0):
                        earned.add((repeat_drop_id(group["id"], number), False))
        self.watch_reward_earned_rows = frozenset(
            (getattr(self, "watch_reward_earned_rows", None) or frozenset()) | earned
        )
        return counted

    def __finish_earned_reward_rows(self, stored, counted):
        """Mark as earned the report rows of the rewards the stored records
        have shown were earned (see __note_earned_reward_rows). `counted`
        holds the repeats this record shows Twitch counted by itself.

        A reward Twitch counts by itself is never claimed, so nothing else
        writes the last row of a repeat: the report would keep it at the
        minutes of the last listing before the count went up, as in
        progress, for good. The last repeat and a single reward are written
        by the next inventory sync, unless the campaign has ended by then.

        A row is done once per session, when it could be read and written:
        a report file that could not is tried again with the next record.
        A repeat Twitch counted by itself that has no row yet gets one (see
        __save_earned_reward_row), also when the report could not be read
        for the rows it has: its row is written over one the report turns
        out to have. A row that could not be written is kept, and written
        with a later record."""
        mutex = getattr(self, "analytics_mutex", None)
        if mutex is None:
            # No report to repair.
            return
        now_ms = round(time.time() * 1000)
        now_dt = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
        # The drops with a row. Another thread's record may have had this
        # one's rows marked already: it knows which rows are earned, not the
        # repeats this record saw counted.
        rows_found = set()
        try:
            # The file's lock, not analytics_mutex, is held across the file's
            # read-modify-write: a stalled disk would otherwise keep every
            # reader of the in-memory report waiting (#392). It also keeps
            # two of these from both reading the same finished rows.
            with _drops_report_file_lock(self):
                with mutex:
                    known = (
                        getattr(self, "watch_reward_earned_rows", None) or frozenset()
                    )
                    finished = (
                        getattr(self, "watch_reward_finished_rows", None) or frozenset()
                    )
                    pending = known - finished
                    state = getattr(self, "drop_report_state", None) or {}
                    rows_found.update(
                        str(row.get("drop_id") or "")
                        for row in list(state.values())
                        if isinstance(row, dict)
                    )

                def finish(row) -> bool:
                    if not isinstance(row, dict):
                        return False
                    drop_id = str(row.get("drop_id") or "")
                    rows_found.add(drop_id)
                    if row.get("status") == "captured":
                        # A row marked awaiting its claim loses the marker
                        # once the record shows the drop claimed or its
                        # claim was accepted, and only then: a row of a
                        # campaign not listed this session keeps it (see
                        # __reward_row_claim_settled).
                        if row.get(
                            "awaiting_claim"
                        ) is True and self.__reward_row_claim_settled(drop_id):
                            del row["awaiting_claim"]
                            return True
                        return False
                    in_progress = row.get("status") == "in_progress"
                    earned = (drop_id, True) in pending or (
                        (drop_id, False) in pending and in_progress
                    )
                    if not earned and not ((drop_id, None) in pending and in_progress):
                        return False
                    if earned:
                        row["status"] = "captured"
                        row["failed_to_achieve"] = False
                        # Twitch counting a reward is not its claim. A
                        # marker goes only on evidence of the claim: the
                        # record seen claimed, or the claim accepted.
                        if self.__reward_row_awaits_claim(drop_id):
                            row["awaiting_claim"] = True
                        elif (
                            drop_id,
                            True,
                        ) in pending or self.__reward_row_claim_settled(drop_id):
                            row.pop("awaiting_claim", None)
                    row["x"] = now_ms
                    row["datetime"] = now_dt
                    row["current_minutes_watched"] = max(
                        row.get("current_minutes_watched") or 0,
                        row.get("minutes_required") or 0,
                    )
                    row["percentage_progress"] = 100
                    return True

                if pending:
                    with mutex:
                        captured_keys = getattr(self, "drop_report_captured_keys", None)
                        if captured_keys is None:
                            captured_keys = self.drop_report_captured_keys = set()
                        for key, row in list(state.items()):
                            if finish(row) and row.get("status") == "captured":
                                # Captured in this session: kept over a
                                # later write of the drop as anything else
                                # (see __save_drop_claim_analytics).
                                captured_keys.add(key)
                    self.__finish_report_file_rows(finish)
                    with mutex:
                        self.watch_reward_finished_rows = frozenset(finished | pending)
        except (OSError, ValueError) as error:
            # The record is stored all the same, and these rows are looked
            # at again with the next one: the caller reads some errors as a
            # failed listing.
            self.__log_drop_check(
                f"unable to mark earned reward rows in the report: {error}",
                level=logging.DEBUG,
            )
        # Outside the report's lock: a row is decided and recorded under the
        # watch-reward lock and written under the report-order lock, both
        # taken before that one (see __save_drop_snapshot_if_new). The rows
        # an earlier record could not write come first: its repeat is in no
        # later record.
        with _watch_reward_lock(self):
            to_write = dict(getattr(self, "watch_reward_unwritten_rows", None) or {})
        for drop_id, drop in counted.items():
            if drop_id not in rows_found:
                to_write[drop_id] = (stored.get("name"), drop)
        for drop_id, (campaign_name, drop) in to_write.items():
            try:
                self.__save_earned_reward_row(campaign_name, drop)
                written = True
            except (OSError, ValueError) as error:
                written = False
                self.__log_drop_check(
                    f"unable to write the report row of earned reward {drop_id}: "
                    f"{error}; trying again with the next listing",
                    level=logging.DEBUG,
                )
            with _drop_report_order_lock(self), _watch_reward_lock(self):
                unwritten = dict(
                    getattr(self, "watch_reward_unwritten_rows", None) or {}
                )
                if written:
                    unwritten.pop(drop_id, None)
                else:
                    unwritten[drop_id] = (campaign_name, drop)
                    # Recorded as saved before the write was tried: left
                    # so, the next try would pass for one already made.
                    self.__forget_saved_drop_snapshots({drop_id})
                self.watch_reward_unwritten_rows = unwritten

    def __save_earned_reward_row(self, campaign_name, drop):
        """Write the report row of a reward drop seen earned that has none.

        A repeat's row is first written by the minute watcher or the
        inventory sync. One that Twitch counted before either got to it (the
        miner started with the repeat a few minutes short) had no row to
        mark as earned, and none is written for it later: by then the sync
        reads the repeat after it, and the watcher's copy of this one is
        older than the record. So the caller keeps the drop when the write
        fails, and tries again."""
        earned = copy.deepcopy(drop)
        earned["self"] = {
            **(earned.get("self") or {}),
            "isClaimed": True,
            "currentMinutesWatched": earned.get("requiredMinutesWatched") or 0,
        }
        category = earned["_reward_group"]["categories"][0]
        self.__save_drop_snapshot_from_dict(
            earned,
            campaign_name_override=campaign_name,
            category_name_override=category.get("displayName")
            or category.get("name")
            or "Unknown",
            status_override="captured",
        )

    @staticmethod
    def __finish_report_file_rows(finish):
        """Apply `finish` to the rows of the saved report, and save it again
        if it changed one. Called with the report file's lock held, and not
        the analytics lock."""
        if Settings.enable_analytics is not True:
            return
        analytics_file = os.path.join(Settings.analytics_path, "drops_by_category.json")
        if os.path.isfile(analytics_file) is False:
            return
        with open(analytics_file, "r", encoding="utf-8") as current:
            data = json.load(current)
        drops = data.get("drops") if isinstance(data, dict) else None
        if not isinstance(drops, list):
            return
        if not [row for row in drops if finish(row)]:
            return
        temp_file = analytics_file + ".temp"
        with open(temp_file, "w", encoding="utf-8") as temp_handle:
            json.dump(data, temp_handle, indent=4)
        with DROPS_FILE_MUTEX:
            os.replace(temp_file, analytics_file)

    @staticmethod
    def __counted_repeat_waits_for_its_claim(drop, was) -> bool:
        """Whether `drop` is the repeat `was` showed being watched, now
        counted by Twitch and waiting to be claimed. It is not earned until
        the claim is accepted, which is logged and reported then."""
        return drop["_reward_group"].get("claimable") is True and str(
            drop["id"]
        ) == str(was["id"])

    @staticmethod
    def __watch_reward_progress_news(previous, stored):
        """What a listing of a reward campaign shows over `previous`, the
        record it replaces: (earned, line) for each group whose minutes
        started or passed a quarter of the way, and for each one Twitch
        counted without a claim.

        These groups get their minutes from channel listings, not from the
        per-minute reports a drop's progress bar is printed from, and a
        group Twitch counts by itself is never claimed.
        Without these lines the log would not say that a reward campaign is
        being earned, or that it was."""
        if (
            previous is None
            or previous["_watch_reward"].get("progress_known") is not True
            or stored["_watch_reward"].get("progress_known") is not True
        ):
            return []
        before = {
            drop["_reward_group"]["id"]: drop
            for drop in previous.get("timeBasedDrops") or []
        }
        news = []
        waits_for_its_claim = Twitch.__counted_repeat_waits_for_its_claim
        for drop in stored.get("timeBasedDrops") or []:
            group = drop["_reward_group"]
            was = before.get(group["id"])
            if was is None:
                continue
            was_group = was["_reward_group"]
            if group.get("grants", 0) > was_group.get(
                "grants", 0
            ) and not waits_for_its_claim(drop, was):
                # A repeat that was waiting to be claimed is counted by its
                # claim, which has a line of its own.
                if was_group.get("claimable") is not True:
                    if (
                        group.get("complete_all") is True
                        and group["grants"] < group["times"]
                    ):
                        # Counted toward a reward that comes with the last
                        # repeat: not earned yet, and no claim event.
                        news.append(
                            (
                                False,
                                f"{stored.get('name')} - {was['name']}: counted, "
                                f"{group['grants']} of {group['times']} repeats "
                                "in; the reward comes with the last one",
                            )
                        )
                    else:
                        news.append(
                            (
                                True,
                                f"Reward earned: {stored.get('name')} - {was['name']}",
                            )
                        )
                continue
            if drop["id"] != was["id"]:
                continue
            minutes = drop["self"]["currentMinutesWatched"]
            watched = was["self"]["currentMinutesWatched"]
            required = drop["requiredMinutesWatched"]
            # As often as a drop's progress bar: on the first minutes, and
            # on each quarter of the way. A listing arrives every couple of
            # minutes while the group is watched, wherever the minutes are.
            if minutes > watched and (
                watched == 0
                or required <= 0
                or minutes * 4 // required > watched * 4 // required
            ):
                news.append(
                    (
                        False,
                        f"{stored.get('name')} - {drop['name']}: {minutes}/"
                        f"{drop['requiredMinutesWatched']} minutes watched",
                    )
                )
        return news

    def __keep_earned_repeats_listed_as_waiting(self, previous, stored):
        """Give `stored`, a record not yet published, the drop `previous`
        (the record it replaces) has for every group it shows waiting to be
        claimed with a repeat `previous` shows earned: Twitch reported it
        so, the group's next repeat waits for a window that has not opened,
        and the count has not gone up since.

        Twitch can answer a later request from an older state, which the
        order of the requests does not show. Stored, the repeat would be
        taken for the next one turned claimable: its claim sent again under
        that one's ID, and Twitch's answer that it was claimed already
        recorded as the next repeat earned. Once the window has opened the
        next repeat can be the one waiting, and the group is stored as
        listed. The record's other groups are stored as listed either way:
        one of them may have turned claimable in the same answer."""
        now = utc_now()
        before = {
            drop["_reward_group"]["id"]: drop
            for drop in previous.get("timeBasedDrops") or []
        }
        drops = stored.get("timeBasedDrops") or []
        for index, drop in enumerate(drops):
            group = drop["_reward_group"]
            earlier = before.get(group["id"])
            if earlier is None or group.get("claimable") is not True:
                continue
            was = earlier["_reward_group"]
            starts_at = self.__parse_twitch_datetime(earlier.get("startAt"))
            if (
                was.get("earned_before") is True
                and was.get("claimable") is not True
                and was.get("finished") is not True
                and starts_at is not None
                and starts_at > now
                and group.get("grants", 0) <= was.get("grants", 0)
            ):
                self.__log_drop_check(
                    f"reward campaign '{stored.get('name')}': a listing shows "
                    f"'{group.get('name')}' waiting to be claimed again before "
                    "its next window opened; kept what was stored for it",
                    level=logging.DEBUG,
                )
                drops[index] = copy.deepcopy(earlier)

    @staticmethod
    def __saved_repeat(persisted, campaign_id, group):
        """What a previous session saved for a repeating group (see
        __note_repeat_drop_ids), shaped like a stored drop's group for
        __keep_repeat_drop_ids to number after; None when nothing was saved
        or it doesn't fit this listing: another number of repeats, or a
        count below the one saved (Twitch started the group over). The
        group is then numbered from Twitch's count, as with nothing saved.

        A saved number can be the group's number of repeats or more: each
        repeat whose claim never counted takes a number of its own (see
        __keep_repeat_drop_ids), so it is kept like any other."""
        saved = (persisted or {}).get((campaign_id, str(group["id"])))
        if (
            saved is None
            or saved.times != group.get("times")
            or (group.get("grants") or 0) < saved.grants
        ):
            return None
        return {
            "repeat": saved.repeat,
            "grants": saved.grants,
            "claimable": saved.claimable,
            "finished": saved.finished,
        }

    @staticmethod
    def __keep_repeat_drop_ids(previous, stored, persisted=None):
        """Number each repeating group's drop in `stored` after the drop the
        group had in `previous`, the record it replaces: the same repeat
        keeps its ID, and a new repeat gets one no earlier repeat had.

        A repeat's drop ID starts from the number of repeats granted, read
        as Twitch counting a repeat once its minutes are in (see
        _reward_group_drop). Should it count a repeat only when it is
        claimed, the drop watched as "#0" would turn up claimable as "#0"
        with the count unchanged and the next repeat be watched as "#1":
        the same numbers, which is what the rules below keep whichever way
        the count moves. They also keep a repeat's number when the count
        alone would change it, and when listings were missed (a restart, or
        a group left out for a while) by as many repeats as the count moved.

        Whichever way Twitch counts, a repeat watched as #n has the count
        n (plus one for each repeat before it whose claim never counted),
        and one waiting to be claimed has n + 1 when counted on its
        minutes, n when counted on its claim. So from the group's last
        listing, as #L with a count c, to this one, with a count c + d, the
        group moved on by:

        - claimable then and now: d repeats, in either model.
        - watched then and now: d repeats, in either model.
        - claimable after being watched: d - 1 repeats, and none for a d
          of 0 or 1 (the same repeat). Counted on the minutes this is
          exact; counted on the claim it is one too few when a whole
          repeat was both earned and claimed while the group was not
          listed, which no listing shows, so the minutes reading (the
          count's, see _reward_group_drop) is the one taken.
        - watched after being claimable: d repeats counted on the claim
          (d + 1 on the minutes, which the count gives), and at least one:
          with the count unchanged the claim never counted, and this is
          the next repeat.

        No move keeps the number L. Otherwise the repeat is #(L + moves),
        or the number the count gives when that is higher. A count that
        went down (in this session: a group saved with a higher count is
        not used, see __saved_repeat) is a new repeat, numbered L + 1 or
        from the count, as before. Finished is the last
        repeat, which the one before may already be; after a finished one
        comes a new repeat, numbered above it.

        A group with no drop in `previous` (none after a restart, or never
        listed in this session) is numbered by the same rules after what
        an earlier session saved for it, `persisted` ({(campaign ID, group
        ID): FinishedDropRepeat}, see __note_repeat_drop_ids), when that
        fits the listing (see __saved_repeat), so a restart keeps one ID
        per repeat whichever way Twitch counts (#353). Only the numbers
        come from it: it is no drop, and stays out of earlier_drops."""
        campaign_id = str(stored.get("id") or "")
        before = {}
        if previous is not None:
            # A listing can leave a group out for a while (Twitch reports no
            # progress on it): its last drop is kept for when it is back.
            before = {
                **(previous["_watch_reward"].get("earlier_drops") or {}),
                **{
                    drop["_reward_group"]["id"]: drop
                    for drop in previous.get("timeBasedDrops") or []
                },
            }
            listed = {
                drop["_reward_group"]["id"]
                for drop in stored.get("timeBasedDrops") or []
            }
            stored["_watch_reward"]["earlier_drops"] = {
                group_id: drop
                for group_id, drop in before.items()
                if group_id not in listed
            }
        for drop in stored.get("timeBasedDrops") or []:
            group = drop["_reward_group"]
            earlier = before.get(group["id"])
            number = group.get("repeat")
            if number is None:
                continue
            if earlier is not None:
                was = earlier["_reward_group"]
            else:
                was = Twitch.__saved_repeat(persisted, campaign_id, group)
                if was is None:
                    continue
            last = was.get("repeat")
            if last is None:
                continue
            counted = group.get("grants", 0) - was.get("grants", 0)
            claimable = group.get("claimable") is True
            was_claimable = was.get("claimable") is True
            if group.get("finished") is True:
                if last >= number:
                    number = last
            elif was.get("finished") is True:
                number = max(number, last + 1)
            else:
                if counted < 0:
                    moved = 1
                elif claimable and not was_claimable:
                    moved = max(counted - 1, 0)
                elif was_claimable and not claimable:
                    moved = max(counted, 1)
                else:
                    moved = counted
                number = last if moved == 0 else max(number, last + moved)
            group["repeat"] = number
            drop["id"] = repeat_drop_id(group["id"], number)
            drop["name"] = repeat_drop_name(group["name"], number, group["times"])

    def __forget_snapshots_of_restarted_drops(self, previous, stored):
        """Let the progress of a drop that started over be reported again.

        A window that closes before its minutes are in takes them with it,
        and the next one counts from zero under the same drop ID: no repeat
        was granted. Progress is only saved when it rises, so the report
        would keep the old window's minutes until the new one passed them.

        A window started over has fewer minutes than the one before, or,
        read once the new one has more, a later deadline than the one
        before, which has passed. What was saved for the drop is of the
        window before either way, the minute watcher's minutes (which can
        be ahead of the record) too, and a closed quest's drop is failed at
        the most minutes saved for it (see __newest_saved_drop_minutes).

        A group the listing before left out (see __keep_repeat_drop_ids) is
        compared with its drop as last listed: back in a later window, its
        drop keeps its ID, and what was saved for it is of the window
        before. The previous listing's own drops come first."""
        if previous is None:
            return
        before = {
            str(drop["id"]): (
                (drop.get("self") or {}).get("currentMinutesWatched") or 0,
                self.__parse_twitch_datetime(drop.get("endAt")),
            )
            for drop in [
                *(previous["_watch_reward"].get("earlier_drops") or {}).values(),
                *(previous.get("timeBasedDrops") or []),
            ]
        }
        read_at = utc_now()

        def started_over(drop):
            group = drop["_reward_group"]
            if group.get("claimable") is True or group.get("finished") is True:
                return False
            minutes, ended_at = before.get(str(drop["id"]), (0, None))
            if ((drop.get("self") or {}).get("currentMinutesWatched") or 0) < minutes:
                return True
            ends_at = self.__parse_twitch_datetime(drop.get("endAt"))
            return (
                ended_at is not None
                and ends_at is not None
                and ended_at <= read_at < ends_at
            )

        restarted = {
            str(drop["id"])
            for drop in stored.get("timeBasedDrops") or []
            if started_over(drop)
        }
        # When each drop started over, kept while a copy from before can
        # still be around (see __reward_snapshot_is_stale).
        now = time.time()
        stored["_watch_reward"]["restarted_at"] = {
            **{
                drop_id: restarted_at
                for drop_id, restarted_at in (
                    previous["_watch_reward"].get("restarted_at") or {}
                ).items()
                if (now - restarted_at) < WATCH_REWARD_STALE_COPY_SECONDS
            },
            **{drop_id: now for drop_id in restarted},
        }
        self.__forget_saved_drop_snapshots(restarted)

    def __forget_saved_drop_snapshots(self, drop_ids):
        """Forget what was last saved to the report for these drops, so
        that their next snapshot is saved whatever its minutes. Called with
        the report-order and watch-reward locks held."""
        if not drop_ids:
            return
        # Keys are the drop ID alone (the watcher's) or start with it and a
        # separator (see __drop_tracking_key), and are indexed by that drop
        # ID (see SavedDropMarks). A drop ID that is no string matches no
        # key, as before the index.
        for saved in (
            getattr(self, "drop_progress_last_saved", None),
            getattr(self, "drop_status_last_saved", None),
        ):
            if not saved:
                continue
            for drop_id in drop_ids:
                for key in saved.keys_of(drop_id):
                    saved.pop(key, None)

    def __request_watch_reward_groups(self, campaign_id, lane_waits=None):
        """A reward campaign converted from Twitch's answer about its reward
        groups, which carries no progress, why watching earns nothing in it
        (see unwatchable_reward_groups), and whether some of its groups
        failed: (campaign, {}, failed) when watching earns something,
        (None, reasons, False) when it does not, and (None, None, None)
        when Twitch does not answer with the campaign. When part of what
        converting a group reads failed (see __failed_reward_groups), the
        other groups are converted all the same, marked
        "groups_incomplete", and with none of them to watch for the answer
        is (None, None, True).

        lane_waits, a dict when given, gets the lanes the answer was
        converted with: [known, lane] (see SelectedLanes.lane_of) for each
        track its groups name with a lane."""
        request = copy.deepcopy(GQLOperations.RewardCampaignDetails)
        request["variables"] = {"id": campaign_id}
        try:
            response = self.gql.post_gql_request_raw(
                GQLOperations.RewardCampaignDetails["operationName"], request
            )
        except RetryError as error:
            self.__log_drop_check(
                f"unable to load the reward groups of campaign {campaign_id}: "
                f"{error}",
                level=logging.DEBUG,
            )
            return None, None, None
        data = response.get("data") if isinstance(response, dict) else None
        details = data.get("dropsCampaign") if isinstance(data, dict) else None
        if not isinstance(details, dict):
            return None, None, None
        # One read of the selected lanes for the error check and the
        # conversion, so the two can't disagree about a lane.
        selections = getattr(self, "reward_track_selections", None)
        selected = selections.snapshot() if selections is not None else None
        converted = self.__convert_reward_groups(response, details, selected)
        if converted is None:
            return None, None, None
        # The conversion noted the campaign's tracks: a read of them may be
        # due now (on a cold start, the first). What it finds counts for
        # this answer too, converted again with it: left as converted
        # before the read, a quest whose lane the read found selected would
        # read as waiting for one, and not be looked up again for
        # WATCH_REWARD_LOOKUP_RETRY_SECONDS.
        self.__refresh_track_selections()
        if selections is not None:
            refreshed = selections.snapshot()
            if refreshed.lanes() != selected.lanes():
                selected = refreshed
                converted = self.__convert_reward_groups(response, details, selected)
                if converted is None:
                    return None, None, None
        details, campaign, incomplete = converted
        if lane_waits is not None and selected is not None:
            # The lanes this answer was converted with, on each track a group
            # names with a lane (see __wake_waiting_lane_lookups).
            lane_waits.update(
                {
                    track: list(selected.lane_of(track))
                    for track in laned_tracks(details.get("rewardGroups"))
                }
            )
        if campaign is not None:
            # The groups that loaded are watched for as before. One that
            # failed may count in other categories: the record says so
            # until an answer has them all (see
            # __recheck_watch_reward_categories).
            campaign["_watch_reward"]["groups_incomplete"] = incomplete
            return campaign, {}, incomplete
        if incomplete:
            return None, None, True
        return (
            None,
            unwatchable_reward_groups(
                details,
                selected,
                game_tied=self.__quest_participation().game_tied(campaign_id),
            ),
            False,
        )

    def __convert_reward_groups(self, response, details, selected):
        """A RewardCampaignDetails answer (whose dropsCampaign is details)
        converted with one read of the selected lanes (selected, a snapshot;
        None when not read), its error check included: (the details as
        converted, the campaign or None, whether some groups failed), or
        None when the answer says nothing of its groups (see
        __failed_reward_groups). A quest a listing ties to one game (#563)
        is converted as one (see campaign_from_reward_groups's game_tied)."""
        # A field that failed comes back null: a group missing, or its
        # criteria, is no answer about what watching can earn.
        groups = details.get("rewardGroups")
        failed = self.__failed_reward_groups(response.get("errors"), details, selected)
        if failed is None or not isinstance(groups, list):
            return None
        incomplete = bool(failed)
        if incomplete:
            # Converted without the groups that failed, rather than from
            # what of them came back (a group limited to channels by ID
            # whose channels failed would read as open to every channel).
            details = {
                **details,
                "rewardGroups": [
                    None if index in failed else group
                    for index, group in enumerate(groups)
                ],
            }
        game_tied = self.__quest_participation().game_tied(details.get("id"))
        if game_tied is not None and not game_tied:
            # The listing named no game: the answer's own, if any.
            game_tied = details.get("game") or {}
        campaign = campaign_from_reward_groups(
            details, track_selections=selected, game_tied=game_tied
        )
        return details, campaign, incomplete

    @staticmethod
    def __failed_reward_groups(errors, details, track_selections=None):
        """The indexes of the reward groups whose part of a
        RewardCampaignDetails answer (whose dropsCampaign is details) can
        have lost what converting them reads (see
        reward_group_errors_matter), or None when an error can have lost
        part of the campaign itself (its ID or dates) or names no field it
        can be traced to. A group that came back null is failed whatever
        field its error names (a field that cannot be null takes the group
        with it). Errors on other fields (its game, a reward's image, a
        field of a group that a rule reading none of the failed fields
        leaves out anyway) fail nothing. track_selections are the selected
        lanes (a snapshot) the conversion of the answer uses."""
        groups = details.get("rewardGroups")
        failed_fields = {}
        for error in errors if isinstance(errors, list) else []:
            path = error.get("path") if isinstance(error, dict) else None
            if not isinstance(path, list) or len(path) < 2:
                return None
            if path[0] != "dropsCampaign":
                return None
            if path[1] != "rewardGroups":
                if path[1] in ("id", "startAt", "endAt"):
                    return None
                continue
            if len(path) < 3 or not isinstance(groups, list):
                return None
            index = path[2]
            if (
                not isinstance(index, int)
                or isinstance(index, bool)
                or not 0 <= index < len(groups)
            ):
                return None
            # A group that came back null failed as a whole.
            failed_fields.setdefault(index, []).append(
                path[3:] if isinstance(groups[index], dict) else []
            )
        # All of a group's failed fields at once: two of them can each look
        # like what leaves the group out while the other is ignored. Whether
        # a lane leaves a group out depends on the other groups' lanes; a
        # failed track or lane fails its own group whatever else does.
        choice_tracks = lane_choice_tracks(groups)
        return {
            index
            for index, paths in failed_fields.items()
            if [] in paths
            or reward_group_errors_matter(
                groups[index],
                paths,
                choice_tracks=choice_tracks,
                track_selections=track_selections,
            )
        }

    def __recheck_watch_reward_categories(self, stored):
        """Add to a stored reward campaign the categories Twitch has given
        its groups since it was stored, asking at most once every
        WATCH_REWARD_LOOKUP_RETRY_SECONDS, or as soon as a lane picked
        orders it (see __order_lane_reads).

        For a campaign no channel has reported in that time: none of its
        categories is configured, or none has a live channel, so nothing
        else would notice a configured category being added. (A channel's
        listing brings the categories with it.) With the category known,
        the evaluation reads the campaign from a channel there, which brings
        the rest.

        Returns the record stored now, which a channel listing may have
        replaced while the lookup was on its way, or None when there is
        none any more."""
        campaign_id = str(stored["id"])
        with _watch_reward_lock(self):
            # The record stored now: a channel listing may have replaced the
            # one this evaluation read.
            stored = self.__watch_reward_campaigns().get(campaign_id)
            if stored is None:
                return None
            details = stored["_watch_reward"]
            lane_read = self.__lane_read(campaign_id)
            if lane_read is not None and not lane_read["lookup"]:
                lane_read = None
            # Taken here, so that two evaluations don't both ask and the
            # older answer can't land after the newer one.
            if lane_read is not None:
                # The groups of the lane picked may count in a category the
                # record doesn't have.
                if not Twitch.__lane_read_due(lane_read, "lookup"):
                    return stored
                self.__note_lane_read_tried(campaign_id, lane_read, "lookup")
            else:
                checked_at = details.get("categories_checked_at") or details.get(
                    "read_at"
                )
                if (
                    time.time() - (checked_at or 0)
                ) < WATCH_REWARD_LOOKUP_RETRY_SECONDS:
                    return stored
            details["categories_checked_at"] = time.time()
            request_order = next(_WATCH_REWARD_REQUEST_ORDER)
        campaign, _, incomplete = self.__request_watch_reward_groups(campaign_id)
        with _watch_reward_lock(self):
            current = self.__watch_reward_campaigns().get(campaign_id)
            if lane_read is not None:
                self.__lane_lookup_done(campaign_id, request_order, incomplete)
            if incomplete is not None:
                _, groups_incomplete = self.__note_groups_word(
                    campaign_id, request_order, incomplete
                )
                if current is not None:
                    self.__set_groups_incomplete(current, groups_incomplete)
            if (
                current is None
                # No answer: nothing learnt about its groups.
                or incomplete is None
                # A listing requested after the lookup stored the record:
                # its word on the groups is the newer one.
                or (current["_watch_reward"].get("request_order") or 0) > request_order
            ):
                return current
            details = current["_watch_reward"]
            details["categories_checked_at"] = time.time()
            if campaign is not None:
                known_ids = {
                    category["id"] for category in details.get("categories") or []
                }
                added = [
                    category
                    for category in campaign["_watch_reward"].get("categories") or []
                    if category["id"] not in known_ids
                ]
                if added:
                    details["categories"] = (
                        list(details.get("categories") or []) + added
                    )
                self.__take_lane_tracks(campaign["_watch_reward"], details)
            # Whether every group answered this time, whatever was left to
            # watch for: a group may have been added since that failed now,
            # and one that failed before may have answered. A newer recheck
            # that answered first keeps its order (its categories are kept
            # too), so an older listing doesn't count as newer than it.
            details["groups_order"] = max(
                details.get("groups_order") or 0, request_order
            )
            return current

    def __note_groups_word(self, campaign_id, request_order, incomplete):
        """Record what an answer about a quest's reward groups, requested
        as request_order, said: whether some of them failed. Return the
        newest such word, (order, incomplete): an answer requested before
        one already recorded changes nothing. The caller holds
        watch_reward_lock."""
        words = getattr(self, "watch_reward_groups_word", None)
        if words is None:
            words = self.watch_reward_groups_word = {}
        current = words.get(campaign_id)
        if current is None or current[0] < request_order:
            words[campaign_id] = (request_order, incomplete is True)
        return words[campaign_id]

    @staticmethod
    def __set_groups_incomplete(record, incomplete):
        details = record["_watch_reward"]
        if (details.get("groups_incomplete") is True) is not incomplete:
            details["groups_incomplete"] = incomplete

    @staticmethod
    def __take_groups_word(source, target):
        """Give the target record the source record's word on the reward
        groups: whether some failed, as of which request, and the
        categories it found (added to the target's). Values are replaced,
        not changed in place (see __remember_watch_reward_campaign)."""
        source_details = source["_watch_reward"]
        details = target["_watch_reward"]
        known_ids = {category["id"] for category in details.get("categories") or []}
        details["categories"] = list(details.get("categories") or []) + [
            category
            for category in source_details.get("categories") or []
            if category["id"] not in known_ids
        ]
        details["groups_incomplete"] = source_details.get("groups_incomplete") is True
        details["groups_order"] = source_details.get("groups_order") or 0
        Twitch.__take_lane_tracks(source_details, details)

    @staticmethod
    def __take_lane_tracks(source_details, details):
        """Add the laned tracks one answer about a quest found (its
        "_watch_reward" "lane_tracks", see campaign_from_reward_groups) to
        those of the record whose details are `details`, replacing the value:
        following a track the quest no longer names only reads it in vain,
        while missing one would leave a lane picked on it unnoticed."""
        added = set(source_details.get("lane_tracks") or ()) - set(
            details.get("lane_tracks") or ()
        )
        if added:
            details["lane_tracks"] = sorted(
                set(details.get("lane_tracks") or ()) | added
            )

    def __load_watch_reward_campaign(self, listing, listing_order=None):
        """The stored record of a reward campaign the dashboard lists as
        earned by watching, looking up its reward groups when it was never
        seen on a channel, and what that lookup said (an entry of
        watch_reward_unwatchable).

        The record is None when Twitch does not answer, or when watching
        earns nothing in it. What the lookup said is None when no lookup
        was sent; for one that Twitch did not answer it is what an earlier
        answer said, if one did. listing_order is the request order of the
        listing that says it asks for watch time (the lookup's own when not
        given)."""
        campaign_id = str(listing.get("id") or "")
        known = self.__watch_reward_campaigns().get(campaign_id)
        if known is not None:
            return known, None
        failures = getattr(self, "watch_reward_lookup_failures", None)
        if failures is None:
            failures = self.watch_reward_lookup_failures = {}
        failed_at = failures.get(campaign_id)
        lane_read = self.__lane_read(campaign_id)
        if failed_at is not None and (time.time() - failed_at) < (
            # A lookup a lane picked ordered is tried again sooner when
            # Twitch didn't answer it (see __order_lane_reads).
            WATCH_REWARD_PROGRESS_REFRESH_SECONDS
            if lane_read is not None and lane_read["lookup"]
            else WATCH_REWARD_LOOKUP_RETRY_SECONDS
        ):
            if listing_order is None:
                listing_order = next(_WATCH_REWARD_REQUEST_ORDER)
            with _watch_reward_lock(self):
                self.__note_watch_time_listing(campaign_id, listing_order)
            return None, None
        if lane_read is not None and lane_read["lookup"]:
            with _watch_reward_lock(self):
                # Made now: should only part of the answer come, the record
                # it stores is not looked up again before the retry is due
                # (see __recheck_watch_reward_categories).
                self.__note_lane_read_tried(campaign_id, lane_read, "lookup")
        request_order = next(_WATCH_REWARD_REQUEST_ORDER)
        if listing_order is None:
            listing_order = request_order
        lane_waits = {}
        campaign, unwatchable, incomplete = self.__request_watch_reward_groups(
            campaign_id, lane_waits
        )
        unwatchable_by_id = getattr(self, "watch_reward_unwatchable", None)
        if unwatchable_by_id is None:
            unwatchable_by_id = self.watch_reward_unwatchable = {}
        if campaign is None:
            said = {
                "order": request_order,
                "listing": listing_order,
                "groups": unwatchable,
            }
            if waits_for_lane_selection(unwatchable) and lane_waits:
                # The lanes it waits on, as this answer was converted with
                # them: a change on one of those tracks ends the wait for
                # the next lookup (see __wake_waiting_lane_lookups).
                said["lane_tracks"] = lane_waits
            if incomplete is True:
                # Twitch answered, but some of the groups failed: as new as
                # its request, unlike an answer that didn't come.
                said["answered"] = True
            with _watch_reward_lock(self):
                # Wait before looking it up again, unless a lane was picked
                # since this lookup was sent (see __wake_waiting_lane_lookups):
                # that ended the wait for the next one, which this lookup,
                # converted with the lanes before, mustn't bring back.
                wakes = getattr(self, "watch_reward_lane_wakes", None) or {}
                if request_order > wakes.get(campaign_id, 0):
                    failures[campaign_id] = time.time()
                self.__lane_lookup_done(campaign_id, request_order, incomplete)
                # A channel listing on another thread may have stored the
                # campaign meanwhile; its record is the newer word.
                known = self.__watch_reward_campaigns().get(campaign_id)
                if incomplete is not None:
                    # What it said of the groups counts all the same, for
                    # that record or one stored from an older answer later.
                    _, groups_incomplete = self.__note_groups_word(
                        campaign_id, request_order, incomplete
                    )
                    if known is not None:
                        self.__set_groups_incomplete(known, groups_incomplete)
                current = unwatchable_by_id.get(campaign_id)
                if known is None and self.__watch_reward_lookup_replaces(
                    current,
                    request_order,
                    listing_order,
                    unwatchable,
                    answered=incomplete is True,
                ):
                    # The newest no-watch-time marker's order stays with
                    # what replaces it, for a lookup still on its way.
                    said["floor"] = (current or {}).get("floor") or 0
                    if (
                        incomplete is True
                        and "lane_tracks" not in said
                        and (current or {}).get("lane_tracks")
                    ):
                        # Some groups failed: the lane's may be among them,
                        # so the quest still waits on the lanes it did. It
                        # stays followed (see __follow_quest_lanes), and so
                        # does the lookup a lane picked ordered, retried
                        # soon (see __lane_lookup_done).
                        said["lane_tracks"] = {
                            **current["lane_tracks"],
                            **lane_waits,
                        }
                    if (
                        current is not None
                        and current.get("asks_for_no_watch_time") is not True
                    ):
                        # The listing of a lookup it replaces still counts
                        # as having asked for watch time.
                        said["asked"] = max(
                            current.get("asked") or 0,
                            current.get("listing", current["order"]),
                        )
                    unwatchable_by_id[campaign_id] = said
                elif known is None:
                    current = self.__note_watch_time_listing(campaign_id, listing_order)
                    if (
                        unwatchable is None
                        and current is not None
                        and current.get("asks_for_no_watch_time") is not True
                    ):
                        said = current
            if known is not None:
                return known, None
            name = listing.get("name") or campaign_id
            if unwatchable is None:
                # What an earlier answer said still stands for the log.
                self.__log_drop_check(
                    f"reward campaign '{name}' asks for watch time, but "
                    + (
                        "some of its reward groups failed to load"
                        if incomplete is True
                        else "Twitch did not answer with its reward groups"
                    ),
                    level=logging.DEBUG,
                )
                return None, said
            reasons = ", ".join(
                f"{reason} ({len(groups)})" if groups else reason
                for reason, groups in unwatchable.items()
            )
            if waits_for_lane_selection(unwatchable):
                self.__log_drop_check(
                    f"reward campaign '{name}' asks for watch time, but every "
                    "reward group in it is on a lane of a track where the "
                    f"account picks one ({reasons}); waiting for a lane to be "
                    "picked, skipping it",
                    level=logging.DEBUG,
                )
                return None, said
            self.__log_drop_check(
                f"reward campaign '{name}' asks for watch time, but Twitch "
                "reported no reward group that watching a category can "
                f"earn ({reasons}); skipping it",
                level=logging.DEBUG,
            )
            return None, said
        failures.pop(campaign_id, None)
        # As of when it was requested: an older answer that comes back late
        # doesn't undo what a newer one said of the groups.
        record = self.__remember_watch_reward_campaign(
            campaign, (time.time(), request_order)
        )
        with _watch_reward_lock(self):
            # Its progress is read next (see __refresh_watch_reward_progress).
            self.__lane_lookup_done(campaign_id, request_order, incomplete)
        return record, None

    def __note_watch_time_listing(self, campaign_id, listing_order):
        """A listing requested as listing_order says the campaign asks for
        watch time, and what the reward-group lookup said of it stands: a
        listing requested before this one that says it asks for none leaves
        it be (see __forget_watch_reward_lookup), and a marker such a listing
        left gives way to it. Called with watch_reward_lock held; returns
        the campaign's entry."""
        unwatchable_by_id = getattr(self, "watch_reward_unwatchable", None)
        if unwatchable_by_id is None:
            unwatchable_by_id = self.watch_reward_unwatchable = {}
        current = unwatchable_by_id.get(campaign_id)
        if current is None or listing_order < (current.get("floor") or 0):
            return current
        if current.get("asks_for_no_watch_time") is not True:
            current = unwatchable_by_id[campaign_id] = {
                **current,
                "asked": max(current.get("asked") or 0, listing_order),
            }
        elif current.get("listing", current["order"]) < listing_order:
            # Newer than the listing that said it asks for none: it does
            # again, and what its groups are is not known.
            current = unwatchable_by_id[campaign_id] = {
                "order": listing_order,
                "listing": listing_order,
                "groups": None,
                "floor": current.get("floor") or 0,
            }
        return current

    @staticmethod
    def __watch_reward_lookup_replaces(
        previous, request_order, listing_order, groups, answered=False
    ) -> bool:
        """Whether a reward-group lookup sent as request_order, for a listing
        requested as listing_order that says the campaign asks for watch
        time, which found nothing to store (groups None: Twitch did not
        answer, or, with answered, answered with groups that failed, which
        an older answer doesn't replace either),
        replaces what watch_reward_unwatchable holds for the campaign. Two
        threads can ask at once, and the slower answer can be the older
        one. Whether the campaign asks for watch time is as new as the
        listing that says so; what its groups are, as the lookup."""
        if previous is None:
            return True
        if listing_order < (previous.get("floor") or 0):
            # Its listing was requested before one that said it asks for
            # no watch time.
            return False
        if previous.get("asks_for_no_watch_time") is True:
            # A listing requested after that one says it asks for watch
            # time again.
            return previous.get("listing", previous["order"]) < listing_order
        if groups is None and not answered:
            # An answer that says nothing keeps what an earlier one said,
            # and takes the place of an older one that said nothing either.
            # One whose groups failed says the earlier reasons may no longer
            # hold: a group the earlier answer didn't have may be among them.
            # Such an answer is kept, newer or not: in its place, an older
            # answer's reasons would replace what it said.
            return (
                previous["groups"] is None
                and previous.get("answered") is not True
                and previous["order"] < request_order
            )
        if previous["groups"] is None and previous.get("answered") is not True:
            # What it holds is no answer at all.
            return True
        return previous["order"] < request_order

    def __reward_groups_may_count_here(self, campaign, slug_requested) -> bool:
        """Whether a stored reward campaign's view, in a category that is
        not configured, is all the record has because some of its groups
        did not load: none of the categories it knows is configured, so a
        missing group is the only way one could be."""
        if not is_watch_reward_campaign(campaign):
            return False
        if campaign["_watch_reward"].get("groups_incomplete") is not True:
            return False
        return not any(
            slug_requested(
                self.__slugify(category.get("displayName") or category.get("name"))
            )
            for category in watch_reward_categories(campaign)
            if category.get("displayName") or category.get("name")
        )

    def __watch_reward_lookup(self, campaign_id):
        """What the reward-group lookup last said of a campaign that asks
        for watch time (see watch_reward_unwatchable), or None."""
        lookup = (getattr(self, "watch_reward_unwatchable", None) or {}).get(
            campaign_id
        )
        if lookup is None or lookup.get("asks_for_no_watch_time") is True:
            return None
        return lookup

    def __forget_watch_reward_lookup(self, campaign_id, listing_order=None):
        """A listing, requested as listing_order, says the campaign asks for
        no watch time: what the reward-group lookup said before no longer
        holds, for later listings that leave out the requirements either.
        A marker in its place keeps a lookup for a listing requested before
        from bringing it back. What a lookup said for a listing requested
        after this one (or since asked again for one) is the newer word,
        and stays."""
        unwatchable_by_id = getattr(self, "watch_reward_unwatchable", None)
        if unwatchable_by_id is None:
            unwatchable_by_id = self.watch_reward_unwatchable = {}
        with _watch_reward_lock(self):
            if listing_order is None:
                listing_order = next(_WATCH_REWARD_REQUEST_ORDER)
            current = unwatchable_by_id.get(campaign_id)
            if (
                current is not None
                and max(
                    current.get("listing", current["order"]),
                    current.get("asked") or 0,
                )
                > listing_order
            ):
                # Still, nothing sent before the listing comes back.
                unwatchable_by_id[campaign_id] = {
                    **current,
                    "floor": max(current.get("floor") or 0, listing_order),
                }
                return
            unwatchable_by_id[campaign_id] = {
                "order": listing_order,
                "listing": listing_order,
                "groups": None,
                "asks_for_no_watch_time": True,
                "floor": listing_order,
            }

    def __watch_reward_windows_opened(self, campaign) -> list:
        """When the windows opened that the stored campaign's record, read
        before, knows nothing of: the one that follows a repeat waiting to
        be claimed, the one a repeat was waiting for (after the repeat
        before it was earned, or for a window to close whose minutes could
        not be finished in time), and the one that follows a window a
        repeat was being watched in."""
        now = utc_now()
        read_at = datetime.fromtimestamp(
            campaign["_watch_reward"].get("read_at") or 0, timezone.utc
        ).replace(tzinfo=None)
        opened = []
        for drop in campaign.get("timeBasedDrops") or []:
            group = drop["_reward_group"]
            opened.append(self.__parse_twitch_datetime(group.get("next_start")))
            if group.get("claimable") is not True and group.get("finished") is not True:
                starts_at = self.__parse_twitch_datetime(drop.get("startAt"))
                if starts_at is not None and starts_at > read_at:
                    opened.append(starts_at)
                # A repeat due before the campaign ends is due when its
                # window closes. Unfinished by then, it starts over in the
                # next window, which the record says nothing of either.
                ends_at = self.__parse_twitch_datetime(drop.get("endAt"))
                if (
                    drop.get("endAt") != campaign.get("endAt")
                    and ends_at is not None
                    and ends_at > read_at
                ):
                    opened.append(ends_at)
        return [moment for moment in opened if moment is not None and moment <= now]

    def __retry_read_for_opened_window(self, campaign):
        """Have the category refreshed again when the campaign's next read
        is due, if a window of it has opened that its record knows nothing
        of.

        The read made for the opening found no channel reporting the
        campaign, or may not be made yet after one that failed. Without
        this the category would wait for the ordinary refresh, which can be
        hours off."""
        if not self.__watch_reward_windows_opened(campaign):
            return
        attempted_at = campaign["_watch_reward"].get("refresh_attempted_at") or 0
        with _watch_reward_lock(self):
            self.__note_watch_reward_starts(
                {
                    datetime.fromtimestamp(
                        attempted_at + WATCH_REWARD_PROGRESS_REFRESH_SECONDS,
                        timezone.utc,
                    ).replace(tzinfo=None)
                }
            )

    def __refresh_watch_reward_progress(
        self, campaign, preferred_slugs=None, tray_budget=None, game_tied_reads=None
    ):
        """The stored record, read again from a live channel in one of its
        categories when its progress is unknown or older than
        WATCH_REWARD_PROGRESS_REFRESH_SECONDS.

        Nothing else would notice a claimed repeat's next window opening
        once the miner has left the category: only a channel listing reports
        the progress. Categories in preferred_slugs are tried first, and a
        channel whose listing fails or omits the campaign is followed by
        another, up to WATCH_REWARD_REFRESH_CHANNEL_LIMIT. When none answers
        the record is returned as it is, and the read is not tried again for
        WATCH_REWARD_PROGRESS_REFRESH_SECONDS. A read a lane picked ordered
        (see __order_lane_reads) is made whatever the record's age and the
        last attempt's, and then every WATCH_REWARD_PROGRESS_REFRESH_SECONDS
        until a listing answers.

        A quest tied to one game (#563) is read only from the channels that
        could take part, through the same planner and the same reads as the
        search for them (see __read_game_tied_trays): tray_budget, the
        evaluation's TrayReadBudget (a new one when None), caps both. Given
        game_tied_reads (a dict, the evaluation's), its due read is only
        noted there ({quest ID: lane read or None}) and the record returned
        as it is: the evaluation plans it with the other game-tied quests'
        reads and finishes it (see __finish_game_tied_progress), and only a
        failed read backs off: trays that answer without it don't. With no
        read left for it, the read waits for the next evaluation, and is no
        attempt. Nor is it one while a tray read within
        QUEST_TRAY_LISTED_FRESH_SECONDS lists the quest, which brought its
        progress: nothing is read until that listing is stale, when the
        categories are refreshed again (see __read_when_listing_stale)."""
        details = campaign["_watch_reward"]
        # A campaign whose groups are all finished is still read, less often:
        # a group Twitch reported no progress on (one unlocked by earning the
        # others, say) is left out until it does, and Twitch can add groups.
        finished = all(
            drop["_reward_group"].get("finished") is True
            for drop in campaign.get("timeBasedDrops") or []
        )
        if finished and details.get("locked_groups") is True:
            # Sooner when the campaign ends before the hour is up.
            read_after = self.__locked_group_read_seconds(
                campaign, details.get("read_at") or 0
            )
        elif finished:
            read_after = WATCH_REWARD_FINISHED_REFRESH_SECONDS
        else:
            read_after = WATCH_REWARD_PROGRESS_REFRESH_SECONDS
        campaign_id = campaign["id"]
        # A lane picked orders a read (see __order_lane_reads), however
        # recent the record or the last attempt: read before, it holds
        # nothing of the lane's groups.
        lane_read = self.__lane_read(str(campaign_id))
        if lane_read is not None:
            if not Twitch.__lane_read_due(lane_read, "progress"):
                self.__retry_read_for_opened_window(campaign)
                return campaign
        elif (
            details.get("progress_known") is True
            and (time.time() - (details.get("read_at") or 0)) < read_after
            # However recent, a record that still shows a repeat waiting to
            # be claimed after the next window opened says nothing about that
            # window.
            and not self.__watch_reward_windows_opened(campaign)
        ):
            return campaign
        # A read that found nothing is not repeated on every evaluation, which
        # can run every few minutes: the category may simply have no live
        # channel, and each attempt costs a directory request per category.
        attempted_at = details.get("refresh_attempted_at") or 0
        if (
            lane_read is None
            and (time.time() - attempted_at) < WATCH_REWARD_PROGRESS_REFRESH_SECONDS
        ):
            # The refresh a window's opening called for can find the read
            # still backing off.
            self.__retry_read_for_opened_window(campaign)
            return campaign
        if self.__game_tied_campaign(campaign):
            # Its channels are not taken from its categories' directories:
            # any channel there may not take part (#563).
            if (
                self.__quest_participation().fresh_listing_seconds(
                    campaign_id, Twitch.__lane_read_order(lane_read)
                )
                is not None
            ):
                # A tray read that fresh brought its progress: nothing is
                # read, nor tried, until it is stale, when the categories are
                # refreshed again. With a lane picked, only a read requested
                # after the pick did: one from before holds the groups of
                # the lane selected then, and the lane's read is made now.
                self.__read_when_listing_stale(campaign, lane_read)
                return campaign
            if game_tied_reads is not None:
                # Planned with the evaluation's other tray reads.
                game_tied_reads[str(campaign_id)] = lane_read
                return campaign
            progress = {str(campaign_id): (campaign, lane_read)}
            outcomes = self.__read_game_tied_trays(
                progress, [], TrayReadBudget() if tray_budget is None else tray_budget
            )
            return self.__finish_game_tied_progress(
                campaign, lane_read, outcomes[str(campaign_id)]
            )
        if lane_read is not None:
            with _watch_reward_lock(self):
                self.__note_lane_read_tried(str(campaign_id), lane_read, "progress")
        details["refresh_attempted_at"] = time.time()
        known = self.__watch_reward_campaigns()
        queried = 0
        lookup_failed = False
        categories = sorted(
            details.get("categories") or [],
            # False sorts first, and the sort keeps Twitch's order otherwise.
            key=lambda category: preferred_slugs is None
            or self.__slugify(category["displayName"] or category["name"])
            not in preferred_slugs,
        )
        # A campaign can count in dozens of categories, so one read tries as
        # many as it may query channels. A read that finds nothing leaves the
        # next one to start with the categories after these: the only live
        # channels may be in a category far down the list.
        offset = (details.get("refresh_offset") or 0) % max(len(categories), 1)
        categories = categories[offset:] + categories[:offset]
        for tried, category in enumerate(
            categories[:WATCH_REWARD_REFRESH_CHANNEL_LIMIT], start=1
        ):
            if queried >= WATCH_REWARD_REFRESH_CHANNEL_LIMIT:
                break
            # Only the categories tried are passed over: channels that list
            # nothing use the read up before it gets to the fourth.
            details["refresh_offset"] = offset + tried
            directory_slug = self.__get_game_directory_slug(category["id"])
            if not directory_slug:
                # The request for it failed, as far as can be told here.
                lookup_failed = True
                continue
            try:
                # Any channel in the category counts, with the Drops tag or
                # without.
                response = self.__request_drops_directory(
                    directory_slug, directory_slug, drops_tag=False
                )
            except CategoryLookupFailedException:
                lookup_failed = True
                continue
            game = (
                (response.get("data") or {}).get("game")
                if isinstance(response, dict)
                else None
            )
            streams = game.get("streams") if isinstance(game, dict) else None
            channel_ids = []
            logins = {}
            for edge in (
                streams.get("edges") if isinstance(streams, dict) else []
            ) or []:
                node = edge.get("node") if isinstance(edge, dict) else None
                broadcaster = (
                    node.get("broadcaster") if isinstance(node, dict) else None
                )
                channel_id = (
                    broadcaster.get("id") if isinstance(broadcaster, dict) else None
                )
                if channel_id:
                    channel_ids.append(str(channel_id))
                    login = str(broadcaster.get("login") or "").lower().strip()
                    logins[str(channel_id)] = login or None
            # The directory keeps its order from one read to the next, so
            # the channels that answered nothing before are passed over for
            # the ones after them, and asked again once every channel on the
            # page has been.
            unanswered = details.get("refresh_channels_unanswered") or frozenset()
            if all(channel_id in unanswered for channel_id in channel_ids):
                unanswered = unanswered - set(channel_ids)
                details["refresh_channels_unanswered"] = unanswered
            queried_here = 0
            for channel_id in channel_ids:
                if (
                    queried_here >= WATCH_REWARD_REFRESH_CHANNELS_PER_CATEGORY
                    or queried >= WATCH_REWARD_REFRESH_CHANNEL_LIMIT
                ):
                    break
                if channel_id in unanswered:
                    continue
                unanswered = unanswered | {channel_id}
                details["refresh_channels_unanswered"] = unanswered
                queried_here += 1
                queried += 1
                # The listing itself stores what it finds, as a new record:
                # the same one still being stored means this channel's
                # listing failed or left the campaign out.
                self.__get_campaigns_from_channel_id(
                    channel_id, login=logins.get(channel_id)
                )
                refreshed = known.get(campaign_id)
                if (
                    refreshed is not None
                    and refreshed is not campaign
                    and refreshed["_watch_reward"].get("progress_known") is True
                ):
                    return refreshed
        return self.__note_unanswered_progress_read(
            campaign, lane_read, queried, lookup_failed
        )

    def __note_unanswered_progress_read(
        self, campaign, lane_read, queried, lookup_failed
    ):
        """After a progress read of the stored campaign that no channel
        answered (see __refresh_watch_reward_progress, whose lane read it
        made, if any): the trays queried and whether a directory failed to
        load decide when it is tried again. Returns the record stored now."""
        details = campaign["_watch_reward"]
        campaign_id = campaign["id"]
        known = self.__watch_reward_campaigns()
        self.__retry_read_for_opened_window(campaign)
        current = known.get(campaign_id, campaign)
        with _watch_reward_lock(self):
            # No channel answered, so no new record was stored to have the
            # next read made.
            self.__note_read_for_locked_reward_group(
                current, details["refresh_attempted_at"]
            )
            unread = current["_watch_reward"].get("progress_known") is not True and (
                queried or lookup_failed
            )
            if unread:
                details["unread_retries"] = (details.get("unread_retries") or 0) + 1
            if unread and details["unread_retries"] <= WATCH_REWARD_UNREAD_RETRIES:
                # Never read yet, though channels are live there or could
                # not be looked up: another may report it at the next read.
                # Until one does nothing is watched for the campaign, so
                # nothing but the ordinary refresh, hours off, would try.
                # With no channel live the category is left to that refresh,
                # like one with a Drop campaign.
                self.__note_watch_reward_starts(
                    {
                        datetime.fromtimestamp(
                            details["refresh_attempted_at"]
                            + WATCH_REWARD_PROGRESS_REFRESH_SECONDS,
                            timezone.utc,
                        ).replace(tzinfo=None)
                    }
                )
            if lane_read is not None and (queried or lookup_failed):
                # The read a lane picked ordered found no answer, though
                # channels are live there or could not be looked up: tried
                # again soon. With none live, the next evaluation makes it.
                self.__retry_lane_read(str(campaign_id), lane_read["order"], "progress")
        return current

    def __note_read_for_locked_reward_group(self, campaign, since):
        """Have the categories refreshed again
        WATCH_REWARD_FINISHED_REFRESH_SECONDS after `since` (a timestamp), if
        the campaign's record leaves out a group Twitch reported no progress
        on and has nothing left to watch for. Called with the watch-reward
        lock held.

        Such a group can unlock once the others are earned, and only a
        channel listing says so. Nothing else would have one read by then:
        with every other group finished there is no window to wait for and
        no reason to watch the category, and the ordinary refresh can be
        hours off, later than the group can still be earned. A campaign
        without such a group is left to the ordinary refresh."""
        if campaign["_watch_reward"].get("locked_groups") is not True or any(
            self.__reward_group_is_over(drop) is not True
            for drop in campaign.get("timeBasedDrops") or []
        ):
            return
        read_due = datetime.fromtimestamp(
            since + self.__locked_group_read_seconds(campaign, since), timezone.utc
        ).replace(tzinfo=None)
        ends_at = self.__parse_twitch_datetime(campaign.get("endAt"))
        if ends_at is not None and read_due >= ends_at:
            return
        self.__note_watch_reward_starts({read_due})

    def __locked_group_read_seconds(self, campaign, since) -> int:
        """How long after `since` (a timestamp) a campaign with nothing
        left to watch for is read again for a group that can unlock:
        WATCH_REWARD_FINISHED_REFRESH_SECONDS, or as soon as a progress read
        when the campaign ends before that. A group unlocked in the
        campaign's last hour would not be seen in time otherwise."""
        long_read = datetime.fromtimestamp(
            since + WATCH_REWARD_FINISHED_REFRESH_SECONDS, timezone.utc
        ).replace(tzinfo=None)
        ends_at = self.__parse_twitch_datetime(campaign.get("endAt"))
        if ends_at is not None and long_read >= ends_at:
            return WATCH_REWARD_PROGRESS_REFRESH_SECONDS
        return WATCH_REWARD_FINISHED_REFRESH_SECONDS

    def __reward_group_is_over(self, drop) -> bool:
        """Whether nothing more can be earned in a stored reward drop's
        group: Twitch reports it so, or accepted the claim of its last
        repeat. The record keeps saying "claimable" after that claim, until
        a listing replaces it."""
        group = drop["_reward_group"]
        if group.get("finished") is True:
            return True
        number = group.get("repeat")
        return (
            group.get("claimable") is True
            and (number is None or number >= (group.get("times") or 1) - 1)
            and str(drop["id"]) in (getattr(self, "accepted_drop_ids", None) or ())
        )

    def __store_listed_watch_rewards(self, campaigns, requested=None) -> list:
        """A channel listing's campaigns, with each watch-earned reward
        campaign stored and replaced by its stored record.

        Their progress is only ever sent in a channel listing, so this is
        also where a reward is first seen waiting to be claimed. Its claim
        is started right away: the next full campaign sync can be minutes
        off, and the campaign may end before it."""
        listed = []
        stored_now = []
        for campaign in campaigns:
            stored = self.__remember_watch_reward_campaign(campaign, requested)
            listed.append(stored or campaign)
            if stored is not None:
                stored_now.append(stored)
        # Once all are stored: the claim thread takes the reward with the
        # least time left first, of those stored when it starts.
        for stored in stored_now:
            self.__claim_watch_reward_drops_soon(stored)
        return listed

    def __note_listings(self, listings) -> set:
        """Take what account-wide listings (the Drops dashboard, the listing
        query) say, given as [(request order, campaigns)], each requested
        before it was read: whether each campaign is open (see
        __note_listing_word), and of each open quest whether it is tied to
        one game (#563). Every place that reads a listing calls this, so a
        configured or followed channel's tray converts a game-tied quest as
        one whether or not category discovery runs.

        A quest's isSitewide word is the newest listing's to give one, by
        request order (QuestParticipation keeps the newest word across
        calls too): false ties it to its game when a listing says it asks
        for watch time (see is_watch_reward_listing and
        __note_quest_game_tied), true makes it sitewide (see
        __note_quest_sitewide); either way its stored record takes the word
        (see __apply_quest_word). The game is the newest listing's to
        name one, and its end the newest listing's to give one.

        A quest these listings leave out keeps its word (a listing requested
        earlier can finish after a newer one that named it); only quests
        that ended over QUEST_WORD_GRACE_SECONDS ago are forgotten (see
        QuestParticipation.forget_ended)."""
        entries: dict = {}
        for listing_order, campaigns in listings:
            for campaign in campaigns or []:
                if not isinstance(campaign, dict) or campaign.get("id") in [None, ""]:
                    continue
                if self.__is_open_drop_campaign(campaign) is not True:
                    continue
                entries.setdefault(str(campaign["id"]), []).append(
                    (listing_order, campaign)
                )
        participation = self.__quest_participation()
        for campaign_id, listed in entries.items():
            if not any(
                campaign.get("_is_reward_campaign") is True for _, campaign in listed
            ):
                continue
            listed.sort(key=lambda entry: entry[0], reverse=True)
            word = next(
                (
                    (order, campaign["isSitewide"])
                    for order, campaign in listed
                    if campaign.get("isSitewide") is not None
                ),
                None,
            )
            if word is None:
                continue
            order, sitewide = word
            ends_at = self.__quest_end_time(campaign for _, campaign in listed)
            if sitewide is True:
                self.__note_quest_sitewide(campaign_id, order, ends_at)
            elif sitewide is False and any(
                is_watch_reward_listing(campaign) for _, campaign in listed
            ):
                game = next(
                    (
                        game
                        for game in (
                            game_tied_listing_game({**campaign, "isSitewide": False})
                            for _, campaign in listed
                        )
                        if game
                    ),
                    {},
                )
                self.__note_quest_game_tied(campaign_id, game, order, ends_at)
        participation.forget_ended(utc_now().replace(tzinfo=timezone.utc).timestamp())
        for listing_order, campaigns in listings:
            self.__note_listing_word(listing_order, campaigns)

    def __quest_end_time(self, campaigns) -> Optional[float]:
        """The end (endsAt, or endAt) of the first of campaigns (a quest's
        listings or records, newest first) to give one, as a Unix time, or
        None: when its word in QuestParticipation may be forgotten (see
        QuestParticipation.forget_ended)."""
        for campaign in campaigns:
            if not isinstance(campaign, dict):
                continue
            ends = self.__parse_twitch_datetime(
                campaign.get("endsAt") or campaign.get("endAt")
            )
            if ends is not None:
                return ends.replace(tzinfo=timezone.utc).timestamp()
        return None

    def __note_listing_word(self, listing_order, campaigns):
        """Record what an account-wide listing (the Drops dashboard, or the
        listing query), requested as listing_order, says of the campaigns it
        returned: whether it names each as open or as not open (closed early
        or ended; this is what "named closed" means elsewhere). Each listing
        helper returns one entry per ID. One that has not started yet is
        not named: Twitch has not closed it.

        Only what it says of a quest counts (see __quest_named_closed). A
        quest is a campaign the listing tags as a reward campaign, or one
        known as a quest (a stored record, a listing that tagged it, or what
        the reward-group lookup said of it), whichever field the listing
        returned it in. A quest never seen before that a listing returns in
        a field for Drop campaigns carries nothing that tells it from one:
        its word is kept and counts once the campaign is known as a quest,
        as when a channel's listing stores it later. Read as a quest, a Drop
        campaign named as closed would be left out of the sync and of the
        categories Twitch evaluated.

        A listing requested before the one that last named a campaign
        changes nothing of what it said, open or closed: two threads read
        the listings, and the one that finishes last may have asked first.
        Only its tag of the campaign as a quest still counts. A campaign a
        listing leaves out stays as the last listing to name it left it.

        Each word keeps the campaign's end date and when a listing last
        named it, so that the record doesn't grow with every campaign any
        listing ever returned: each listing, even one that is empty or names
        only campaigns that have not started, drops the words that no
        listing has named for more than WATCH_REWARD_LISTING_WORD_GRACE, on
        campaigns that have no stored record (in watch_reward_campaigns or
        watch_reward_unwatchable) and that ended more than as long ago or
        have no end date. A campaign the listings still return keeps its
        word, so the two listings' writes don't drop and restore it in turn.
        So does one with a stored record, and one whose end date is still
        to come or within the grace, such as an untagged word, which counts
        once the campaign is known as a quest.

        Each word in watch_reward_listing_word is a tuple of, in order:
        the order of the newest listing to name the campaign; not_open,
        whether that listing named it as not open; the name a listing gave
        it; whether a listing tagged it as a quest; its end date; when a
        listing last named it; and, while it is named as not open, when the
        first listing to name it so (since it was last named open) did,
        else None. The Drops report dates a closed quest's rows by it (see
        __reconcile_quest_rows).

        "Not open" covers a quest Twitch closed ahead of its end date and
        one whose end date has passed. The listings can't tell the two
        apart: they return quests with status UNKNOWN, ended ones included,
        so a past end date is the only sign of the latter. Either way the
        quest can't be earned any more, and a channel whose last check
        counted it is to be checked again."""
        now = utc_now()
        named = {}
        for campaign in campaigns or []:
            if not isinstance(campaign, dict) or campaign.get("id") in [None, ""]:
                continue
            campaign_id = str(campaign["id"])
            starts_at = self.__parse_twitch_datetime(
                campaign.get("startsAt") or campaign.get("startAt")
            )
            if starts_at is not None and now < starts_at:
                continue
            # Closed early or ended: see the docstring.
            not_open = self.__is_open_drop_campaign(campaign) is not True
            named[campaign_id] = (
                not_open,
                campaign.get("name"),
                campaign.get("_is_reward_campaign") is True,
                self.__parse_twitch_datetime(
                    campaign.get("endsAt") or campaign.get("endAt")
                ),
            )
        if not named:
            # Nothing to record, but the stale words still go: a listing
            # that is empty, or names only campaigns that have not started,
            # would otherwise keep them for as long as no other listing
            # names a started campaign. Replaced only when one goes. Under
            # the report-order lock too, as below.
            with _drop_report_order_lock(self), _watch_reward_lock(self):
                current = getattr(self, "watch_reward_listing_word", None) or {}
                stale = self.__stale_listing_words(current, now)
                if stale:
                    words = dict(current)
                    for campaign_id in stale:
                        del words[campaign_id]
                    self.watch_reward_listing_word = words
            return
        changed = []
        # Under the report-order lock too: a quest's report rows are decided
        # on its word (see __reconcile_quest_rows), and a row checked against
        # it is written before the word changes, as for a stored record (see
        # __remember_watch_reward_campaign). So a listing waits for a row
        # being written; the publish and reconcile below come after both
        # locks are released.
        with _drop_report_order_lock(self), _watch_reward_lock(self):
            # Replaced, never changed in place: readers take it without a
            # lock (see __quest_named_closed).
            words = dict(getattr(self, "watch_reward_listing_word", None) or {})
            for campaign_id, (not_open, name, tagged, ends_at) in named.items():
                previous = words.get(campaign_id)
                if previous is not None and previous[0] > listing_order:
                    # Whether it is a quest doesn't change between listings:
                    # an older one that tagged it still says so, whatever
                    # the newer one said of it. It still named the campaign,
                    # and gives its end date if the newer one gave none.
                    words[campaign_id] = (
                        *previous[:3],
                        previous[3] or tagged,
                        ends_at if previous[4] is None else previous[4],
                        now,
                        previous[6],
                    )
                    if tagged and not previous[3] and previous[1]:
                        changed.append(campaign_id)
                    continue
                words[campaign_id] = (
                    listing_order,
                    not_open,
                    name if name is not None else (previous or (0, False, None))[2],
                    tagged or (previous is not None and previous[3]),
                    (
                        ends_at
                        if ends_at is not None or previous is None
                        else previous[4]
                    ),
                    now,
                    # Named not open since the first listing of this run
                    # that did; open, it has no such time.
                    (
                        (
                            previous[6]
                            if previous is not None
                            and previous[1]
                            and previous[6] is not None
                            else now
                        )
                        if not_open
                        else None
                    ),
                )
                if (previous is not None and previous[1]) is not not_open:
                    changed.append(campaign_id)
            self.__prune_listing_words(words, now)
            self.watch_reward_listing_word = words
        for campaign_id in changed:
            if self.__known_quest(campaign_id):
                # Its rows in the progress cache, which the channel pick
                # reads, follow at once: the next inventory read can be
                # minutes off.
                self.__publish_watch_reward_progress(campaign_id)
                # And so do its rows in the Drops report.
                self.__reconcile_quest_rows(campaign_id)
        # A listing that names a stored quest as before changes nothing, but
        # tries again a write of its rows that did not go through; one that
        # did is not made again.
        self.__reconcile_quests_rows(
            campaign_id for campaign_id in named if campaign_id not in changed
        )

    def __stale_listing_words(self, words, now) -> list:
        """The IDs in `words` (a listing-word dict, read under the
        watch_reward lock) of campaigns that no listing has named for more
        than WATCH_REWARD_LISTING_WORD_GRACE before `now`, that have no
        stored record, and that ended more than as long ago or have no end
        date: Twitch ended them, by their end date if not before, or the
        listings stopped returning them, and no record of the miner reads
        them any more. A campaign with an end date still to come (or within
        the grace) keeps its word however long the listings leave it out.
        A word that doesn't say when a listing last named it is kept."""
        cutoff = now - WATCH_REWARD_LISTING_WORD_GRACE
        records = [
            getattr(self, "watch_reward_campaigns", None) or {},
            getattr(self, "watch_reward_unwatchable", None) or {},
        ]
        return [
            campaign_id
            for campaign_id, word in words.items()
            if word[5] is not None
            and word[5] < cutoff
            and (word[4] is None or word[4] < cutoff)
            and not any(campaign_id in stored for stored in records)
        ]

    def __prune_listing_words(self, words, now):
        """Drop from `words` (a listing-word dict being rebuilt under the
        watch_reward lock) the stale words (see __stale_listing_words)."""
        for campaign_id in self.__stale_listing_words(words, now):
            del words[campaign_id]

    def __word_is_on_a_quest(self, campaign_id, word) -> bool:
        """Whether a listing's word on the campaign is on a quest: the
        listing tagged it as one, or it is known as one now (a stored
        record, or what the reward-group lookup said of it)."""
        return word[3] is True or any(
            campaign_id in (records or {})
            for records in (
                getattr(self, "watch_reward_campaigns", None),
                getattr(self, "watch_reward_unwatchable", None),
            )
        )

    def __quests_named_closed(self) -> dict:
        """The quests the newest listing to name them named as not open
        (closed early or ended), by ID, with the name a listing gave each."""
        words = getattr(self, "watch_reward_listing_word", None) or {}
        return {
            campaign_id: word[2]
            for campaign_id, word in words.items()
            if word[1] and self.__word_is_on_a_quest(campaign_id, word)
        }

    def __without_quests_named_closed(self, campaigns) -> list:
        """`campaigns` (dicts or Campaign entities) without the quests the
        newest listing to name them named as not open (closed early or
        ended): a channel may still list them, and a stored record may still
        have an end date to come, but they can't be earned any more."""
        return [
            campaign
            for campaign in campaigns
            if not self.__quest_named_closed(
                campaign.get("id")
                if isinstance(campaign, dict)
                else getattr(campaign, "id", None)
            )
        ]

    def __quest_named_closed(self, campaign_id) -> bool:
        """Whether the newest listing to name the quest named it as not
        open: closed early (ahead of the end date its record may still
        have) or ended (see __note_listing_word).

        Read without a lock, so that any thread can ask whatever locks it
        holds: the record is replaced whole, never changed in place (see
        __note_listing_word)."""
        campaign_id = str(campaign_id)
        word = (getattr(self, "watch_reward_listing_word", None) or {}).get(campaign_id)
        return (
            word is not None
            and word[1] is True
            and self.__word_is_on_a_quest(campaign_id, word)
        )

    def __known_quest(self, campaign_id) -> bool:
        """Whether the campaign is known as a quest (reward campaign): it has
        a stored record, a listing tagged it as one, or the reward-group
        lookup said it can't be watched. Read without a lock: a lookup in
        each dict, as __quest_named_closed reads the listing record."""
        campaign_id = str(campaign_id)
        word = (getattr(self, "watch_reward_listing_word", None) or {}).get(campaign_id)
        return self.__word_is_on_a_quest(
            campaign_id, word or (0, False, None, False, None, None, None)
        )

    def __quest_closed_at(self, campaign_id) -> datetime:
        """When the quest named as not open closed, as far as the listings
        tell: its end date, if that has passed, else when the first listing
        to name it as not open did. Never later than now."""
        word = (getattr(self, "watch_reward_listing_word", None) or {}).get(
            str(campaign_id)
        )
        times = [utc_now()]
        if word is not None:
            times.extend(when for when in (word[4], word[6]) if when is not None)
        return min(times)

    def __quest_listing_generation(self, campaign_id) -> tuple:
        """What __reconcile_quest_rows decides a quest's rows on, of what
        the listings said of it: whether it is named closed and, if so, when
        it closed as __quest_closed_at gives it (without now, which moves).
        A listing naming it again as before, open or closed since the same
        time, leaves it as it is; a closure after a reopening does not.
        Read without a lock, as __quest_named_closed."""
        if not self.__quest_named_closed(campaign_id):
            return (False, None)
        word = (getattr(self, "watch_reward_listing_word", None) or {}).get(
            str(campaign_id)
        )
        times = [when for when in (word[4], word[6]) if when is not None]
        return (True, min(times) if times else None)

    def __reconcile_quest_rows(self, campaign_id):
        """Bring the Drops report rows of a stored quest's drops not earned
        in line with what the newest listing to name it said.

        - Named as not open (closed early or ended), a drop's row is failed,
          dated by when it closed (see __quest_closed_at). The sync leaves
          such a quest out (see __watch_reward_progress_entries), and a row
          of it in progress is stale (see __reward_snapshot_is_stale), so
          nothing else would end the row it already has: one closed early
          keeps an end date to come, and the dashboard would show it as
          active, in progress, for good. A drop whose minutes are in by the
          newest minutes saved for it was earned, not failed, and is left as
          it is.
        - Named as open again, a drop whose row this failed, and whose
          deadline is still to come, is written again at the status its
          minutes give (in progress, or captured once they are in) with its
          own end date. Nothing else would: its minutes have not moved.

        Either row has the newest minutes saved for the drop in this window
        (see __newest_saved_drop_minutes): the minute watcher can be ahead
        of the record. A drop captured, waiting to be claimed, with its
        claim accepted, or known as earned is left as it is. The drop of a
        group the newest listing left out, as last listed, is included (see
        __omitted_quest_drops), under the same campaign and category, so
        its row is the one the sync or the watcher wrote.

        Each row is written once: a snapshot already saved with the same
        status and minutes is not saved again (see
        __should_save_drop_snapshot), so this costs no write once it has
        gone through, and is called for every listing naming a stored quest
        and every sync pass (see __reconcile_quests_rows). A write that
        fails leaves what was saved for the row, and the drop's rows in the
        in-memory report, as they were before it (see
        __restore_drop_report_rows), as the file is: the next of them tries
        it again, and memory never holds a status the file does not, which
        no later reconcile would put right once the quest's word turned
        back. A drop saved in several writes (one per variant, each its own
        file replace) is rolled back only for the variant whose write
        failed (see __save_drop_snapshot_from_dict): memory and the file
        agree on each row, and the next try writes the variants not
        written.

        What it decides on (the listings' word, see
        __quest_listing_generation, and the stored record) is read before
        the report-order lock. A listing or a record stored meanwhile
        changes it, and runs this itself afterwards: each row is written
        only while both are as they were read, and this gives up at the
        first that is not, so a closure read before a reopening never fails
        a row by its own closure time after a later one. Both are stored
        under the report-order lock (see __note_listing_word and
        __remember_watch_reward_campaign), so neither changes between the
        check and the write.

        Called with no lock held: the write takes the report's locks in
        order (see __save_drop_snapshot_if_new)."""
        if any(
            getattr(self, name, None) is None
            for name in (
                "analytics_mutex",
                "drop_progress_last_saved",
                "drop_status_last_saved",
            )
        ):
            # No report to write (a Twitch built without __init__).
            return
        campaign_id = str(campaign_id)
        generation = self.__quest_listing_generation(campaign_id)
        closed = generation[0]
        closed_at = self.__quest_closed_at(campaign_id)
        with _watch_reward_lock(self):
            stored = self.__watch_reward_campaigns().get(campaign_id)
            if stored is None:
                return
            drops = [
                *(stored.get("timeBasedDrops") or []),
                *self.__omitted_quest_drops(stored, closed_at if closed else None),
            ]
            if not closed and not any(
                self.__drop_saved_as_failed(str(drop["id"])) for drop in drops
            ):
                # Open, with no row failed: nothing to put back.
                return
            entries = self.__watch_reward_category_entries(
                {**stored, "timeBasedDrops": drops}
            )
        accepted_ids = getattr(self, "accepted_drop_ids", None) or ()
        for entry in entries:
            game = entry.get("game") or {}
            category_name = game.get("displayName") or game.get("name") or "Unknown"
            for drop_dict in entry["timeBasedDrops"]:
                drop_id = str(drop_dict["id"])
                drop_self = drop_dict.get("self") or {}
                if (
                    drop_self.get("isClaimed") is True
                    or drop_dict["_reward_group"].get("claimable") is True
                    or drop_id in accepted_ids
                    or self.__is_reward_row_known_earned(drop_id)
                ):
                    continue
                ends_at = self.__parse_twitch_datetime(drop_dict.get("endAt"))
                if closed:
                    if ends_at is None or closed_at < ends_at:
                        drop_dict["endAt"] = closed_at.strftime("%Y-%m-%dT%H:%M:%SZ")
                elif (
                    drop_dict["_reward_group"].get("finished") is True
                    or ends_at is None
                    or ends_at <= utc_now()
                ):
                    # Over: failed is what its row says, quest open or not.
                    continue
                # Decided and written under the report-order lock, as
                # __save_drop_snapshot_if_new does (it is reentrant): the
                # minutes read here are still the newest when the row is
                # written, and what was saved for a row is put back as it
                # was if its write fails.
                with _drop_report_order_lock(self):
                    with _watch_reward_lock(self):
                        if (
                            self.__quest_listing_generation(campaign_id) != generation
                            or self.__watch_reward_campaigns().get(campaign_id)
                            is not stored
                        ):
                            # A listing said otherwise meanwhile (closed
                            # since another time, after a reopening, say), or
                            # stored another record: what this decided on is
                            # stale. Each of them brings the rows in line
                            # itself, once it has stored its word or record.
                            return
                        if not closed and not self.__drop_saved_as_failed(drop_id):
                            continue
                        if drop_id in (
                            getattr(self, "accepted_drop_ids", None) or ()
                        ) or self.__is_reward_row_known_earned(drop_id):
                            # Earned since it was read above: a claim Twitch
                            # accepted meanwhile writes its own row.
                            continue
                        minutes = max(
                            drop_self.get("currentMinutesWatched") or 0,
                            self.__newest_saved_drop_minutes(drop_id),
                        )
                    if (
                        closed
                        and minutes >= (drop_dict.get("requiredMinutesWatched") or 0)
                        and not drop_sub_requirement_unmet(drop_dict)
                    ):
                        # Earned by its minutes: reported captured, by the
                        # sync or the watcher's claim.
                        continue
                    drop_self["currentMinutesWatched"] = minutes
                    try:
                        self.__save_drop_snapshot_from_dict(
                            drop_dict,
                            campaign_name_override=entry.get("name"),
                            category_name_override=category_name,
                            status_override="failed" if closed else None,
                            # From failed, at the minutes it was failed at.
                            status_change=not closed,
                            # Recorded as saved, and stored in memory, before
                            # the write is tried. Both are put back as they
                            # were for a row not written, like the file: left
                            # so, the next try would pass for one already
                            # made, and memory would keep a status the file
                            # does not have even once the quest's word turns
                            # back (nothing is to be written then).
                            restore_on_error=True,
                        )
                    except (OSError, ValueError) as error:
                        self.__log_drop_check(
                            f"unable to report the drop {drop_id} of "
                            + (
                                f"closed quest {campaign_id} as failed"
                                if closed
                                else f"quest {campaign_id} named open again"
                            )
                            + f": {error}",
                            level=logging.DEBUG,
                        )

    def __omitted_quest_drops(self, stored, closed_at=None) -> list:
        """The drops of the stored quest's groups the newest listing left
        out (Twitch reported no progress on them), as last listed (see
        __keep_repeat_drop_ids), whose rows __reconcile_quest_rows brings in
        line too: nothing else writes them while the group is left out, and
        a closed quest's would stay in progress for good.

        `earlier_drops` holds one drop per group left out: the repeat it was
        on when it was last listed. Earlier repeats of a group are not in
        it, and neither is a group listed now. A drop waiting to be claimed,
        claimed or known as earned is left out by the caller's own checks.

        With `closed_at` (the quest named as not open), only a drop whose
        window was still open when the quest closed: one whose deadline
        passed before, while Twitch said nothing of its group, may have
        been counted, or started over in a window not seen, and its row is
        left as it is. Called with the watch-reward lock held."""
        drops = []
        for drop in (stored["_watch_reward"].get("earlier_drops") or {}).values():
            if closed_at is not None:
                ends_at = self.__parse_twitch_datetime(drop.get("endAt"))
                if ends_at is not None and ends_at < closed_at:
                    continue
            drops.append(drop)
        return drops

    def __reconcile_quests_rows(self, campaign_ids=None):
        """__reconcile_quest_rows for each stored quest, of `campaign_ids`
        or all of them: a write of its rows that failed is tried again, and
        one that went through is not made again. Called with no lock
        held."""
        stored = list(self.__watch_reward_campaigns())
        for campaign_id in stored if campaign_ids is None else campaign_ids:
            if str(campaign_id) in stored:
                self.__reconcile_quest_rows(campaign_id)

    def __drop_saved_as_failed(self, drop_id) -> bool:
        """Whether a row of the drop was last saved to the report as failed.
        Called with the watch-reward lock held."""
        return any(
            status == "failed"
            # Indexed as __forget_saved_drop_snapshots says.
            for status in self.drop_status_last_saved.items_of(drop_id).values()
        )

    def __newest_saved_drop_minutes(self, drop_id) -> int:
        """The most minutes saved to the report for the drop, by the sync
        or the minute watcher (-1 for none). Only of its window: a listing
        that finds the window started over forgets what was saved for it
        (see __forget_snapshots_of_restarted_drops), and a copy from before
        that is not saved after it (see __reward_snapshot_is_stale). Nothing
        else forgets it, a quest named open again included, so neither the
        sync nor the watcher saves a lagging copy over minutes it saved
        before (see __should_save_drop_snapshot). Called with the
        report-order and watch-reward locks held."""
        return max(
            # Indexed as __forget_saved_drop_snapshots says.
            self.drop_progress_last_saved.items_of(drop_id).values(),
            default=-1,
        )

    def __saved_drop_snapshot_marks(self, drop_id) -> tuple:
        """What was last saved to the report for the drop, for
        __restore_saved_drop_snapshot_marks: read before each variant's
        write (see __save_drop_snapshot_from_dict). Called with the
        report-order and watch-reward locks held."""
        return tuple(
            saved.items_of(drop_id)
            for saved in (self.drop_progress_last_saved, self.drop_status_last_saved)
        )

    def __restore_saved_drop_snapshot_marks(self, drop_id, marks):
        """Put back what __saved_drop_snapshot_marks read for the drop,
        after the write of one of its variants failed: the variants written
        before it keep their marks, as the file keeps their rows. Called
        with the report-order lock held since it read them, so that nothing
        else saved the drop meanwhile, and the watch-reward lock."""
        for saved, before in zip(
            (self.drop_progress_last_saved, self.drop_status_last_saved), marks
        ):
            for key in saved.keys_of(drop_id):
                if key not in before:
                    del saved[key]
            saved.update(before)

    def __drop_report_rows_of(self, drop_id) -> dict:
        """Copies of the drop's rows in the in-memory report, by report key,
        for __restore_drop_report_rows: read before each variant's write
        (see __save_drop_snapshot_from_dict). Called with the report-order
        and watch-reward locks held."""
        with self.analytics_mutex:
            return {
                key: row.copy()
                for key, row in self.drop_report_state.items()
                if isinstance(row, dict) and str(row.get("drop_id") or "") == drop_id
            }

    def __restore_drop_report_rows(self, drop_id, before):
        """Put the drop's rows in the in-memory report back as
        __drop_report_rows_of read them, after the write of one of its
        variants did not reach the file: the rows of the variants written
        before it are kept, so memory holds what the file does, row by row,
        and the next reconcile writes the rest (see
        __reconcile_quest_rows).

        Called with the report-order lock held since they were read, so no
        progress snapshot of the drop was stored meanwhile (the sync and the
        minute watcher store theirs under it), and the watch-reward lock. A
        row captured in this session meanwhile (an accepted claim, or a row
        finished as earned, neither of which takes that lock) is kept: no
        write of the drop replaces it (see __save_drop_claim_analytics)."""
        with self.analytics_mutex:
            captured_keys = getattr(self, "drop_report_captured_keys", None) or ()
            state = self.drop_report_state
            for key, row in list(state.items()):
                if (
                    isinstance(row, dict)
                    and str(row.get("drop_id") or "") == drop_id
                    and key not in before
                    and key not in captured_keys
                ):
                    del state[key]
            for key, row in before.items():
                current = state.get(key)
                if (
                    key in captured_keys
                    and isinstance(current, dict)
                    and current.get("status") == "captured"
                ):
                    continue
                state[key] = row.copy()

    def __claim_watch_reward_drops_soon(self, campaign):
        """Claim the stored campaigns' waiting rewards on a thread of their
        own.

        Channel listings are read on the thread that sends the
        minute-watched events for every channel. A claim waits for the claim
        lock and then for Twitch, which can take over a minute; done there,
        it would stop the watching meanwhile. One thread does the claiming:
        it goes through every stored campaign, and once more when a listing
        asked for it while it was busy. It stays for as long as a claim
        Twitch refused is to be sent again."""
        if not any(
            (drop.get("self") or {}).get("dropInstanceID")
            and (drop.get("self") or {}).get("isClaimed") is not True
            for drop in campaign.get("timeBasedDrops") or []
        ):
            return
        if self.__start_reward_claim_thread(requested=True) is not True:
            # The next channel listing tries again. Should the campaign end
            # before one comes: noted as a claim to send again, which the
            # main loop has a thread started for when it is due (see
            # start_unattended_watch_reward_claims).
            self.__note_reward_claim_retry(str(campaign.get("id")))

    def __start_reward_claim_thread(self, requested=False) -> bool:
        """Have a claim thread at work: started here, unless one is there
        already or the miner is stopping. `requested` asks it for a pass
        over the waiting rewards now; without it the thread only waits for
        the claims to send again. False when no thread could be started."""
        with _watch_reward_lock(self):
            if getattr(self, "running", True) is not True:
                # Shutting down: a thread started now would not be waited
                # for. The first listing of the next run claims it.
                return True
            if requested is True:
                self.watch_reward_claim_requested = True
            if getattr(self, "watch_reward_claim_thread", None) is not None:
                # It may be waiting for a claim to send again: for a later
                # moment than the one just noted, or with a pass asked for.
                self.__reward_claim_wake().set()
                return True
            thread = Thread(
                target=self.__claim_stored_watch_reward_drops,
                name="Reward campaign claim",
                daemon=True,
            )
            self.watch_reward_claim_thread = thread
        try:
            thread.start()
        except RuntimeError as error:
            # No thread could be had (a container's process limit, say).
            # Left in place, this one would keep every later listing from
            # starting another, and nothing would claim for the whole run.
            with _watch_reward_lock(self):
                if getattr(self, "watch_reward_claim_thread", None) is thread:
                    self.watch_reward_claim_thread = None
            self.__log_drop_check(
                f"unable to start the reward campaign claim thread: {error}; "
                "the next channel listing tries again",
                level=logging.DEBUG,
            )
            # A claim due again that the thread was to send is put off as
            # after a refusal. Left due, the main loop would ask for a
            # thread again at once, and again.
            now = utc_now()
            with _watch_reward_lock(self):
                due = [
                    campaign_id
                    for campaign_id, moment in self.__reward_claim_retries().items()
                    if moment <= now
                ]
            for campaign_id in due:
                self.__note_reward_claim_retry(campaign_id)
            return False
        return True

    def __claim_stored_watch_reward_drops(self):
        """The claim thread: a pass over the waiting rewards when one was
        asked for, and another whenever a claim Twitch refused is due again
        (see __retry_unaccepted_reward_claims). It waits for those moments
        itself and ends once none is left."""
        try:
            while True:
                with _watch_reward_lock(self):
                    requested = (
                        getattr(self, "watch_reward_claim_requested", False) is True
                    )
                    self.watch_reward_claim_requested = False
                    due = self.__take_due_reward_claim_retries()
                if due and not requested:
                    self.__log_drop_check(
                        "sending the reward campaign claims Twitch did not "
                        "accept again",
                        level=logging.DEBUG,
                    )
                if requested or due:
                    try:
                        self.__claim_waiting_watch_rewards_by_deadline()
                    finally:
                        # Before this thread can end, so shutdown's join
                        # waits; also when the pass raises, before the put
                        # back below clears the thread: a drop it captured
                        # first is in the final save. Never raises.
                        self.__sync_finished_drop_evidence_after_work()
                with _watch_reward_lock(self):
                    if self.watch_reward_claim_requested is True:
                        continue
                    retries = self.__reward_claim_retries()
                    if not retries or getattr(self, "running", True) is not True:
                        # Checked and cleared under the lock a listing asks
                        # under, so none is told a thread is at work that has
                        # already decided to stop.
                        self.watch_reward_claim_thread = None
                        self.watch_reward_claim_taken_retries = {}
                        return
                    retry_at = min(retries.values())
                    # Cleared under the lock it is set under: whoever asks
                    # from here on ends the wait below.
                    wake = self.__reward_claim_wake()
                    wake.clear()
                if self.__wait_for_reward_claim_retry(retry_at, wake) is True:
                    continue
                with _watch_reward_lock(self):
                    if (
                        self.watch_reward_claim_requested is True
                        and getattr(self, "running", True) is True
                    ):
                        continue
                    self.watch_reward_claim_thread = None
                    self.watch_reward_claim_taken_retries = {}
                    return
        except BaseException:
            self.__put_back_taken_reward_claim_retries()
            raise

    def __put_back_taken_reward_claim_retries(self):
        """Ending the claim thread on an error: the claims due again that
        it had taken for its pass are put off as after a refusal (#383).

        Taken off the list for the pass, they would be lost with it, and
        their campaigns left with no claim to send again. Put back due, the
        main loop would have a thread started for them at once (see
        start_unattended_watch_reward_claims), and with a pass that keeps
        failing, again and again. __note_reward_claim_retry reads the stored
        record again, so a campaign with nothing left to claim gets no
        moment, and a campaign refused again during the pass keeps the
        moment noted then, as does one another thread noted since.
        Whatever goes wrong here is logged and does not take the place of
        the error the thread ends on.

        A pass a listing asked for while this one ran is put off the same
        way (#512): that listing saw the thread at work and started none,
        and the main loop starts a thread for a moment that is due, not for
        a pass asked for. Each stored campaign with a reward waiting gets a
        moment as after a refusal, and the pass the thread started for it
        then runs sends every waiting claim."""
        with _watch_reward_lock(self):
            taken = getattr(self, "watch_reward_claim_taken_retries", None) or {}
            self.watch_reward_claim_taken_retries = {}
            # Read and cleared with the thread: a listing from here on sets
            # it again for the thread it starts itself, and keeps it.
            requested = getattr(self, "watch_reward_claim_requested", False) is True
            self.watch_reward_claim_requested = False
            stored = list(self.__watch_reward_campaigns()) if requested else []
            # Cleared first, as on the thread's other ways out: a listing
            # from here on starts another thread.
            self.watch_reward_claim_thread = None
        for campaign_id in dict.fromkeys([*taken, *stored]):
            try:
                # Looked for under the lock it is noted under: a moment
                # noted since, by the pass or by another thread, is kept.
                self.__note_reward_claim_retry(campaign_id, keep_noted=True)
            except Exception as error:
                self.__log_drop_check(
                    f"unable to note when to send the claims of reward campaign "
                    f"{campaign_id} again: {error}",
                    level=logging.DEBUG,
                )

    def __wait_for_reward_claim_retry(self, retry_at, wake) -> bool:
        """Wait on the claim thread until `retry_at`, or until `wake` is
        set: a pass was asked for, or a sooner moment noted. False once the
        miner is stopping, which ends the thread.

        The stop is looked for every WATCH_REWARD_CLAIM_STOP_CHECK_SECONDS
        rather than signalled: `running` is cleared in several places, by a
        shutdown, a restart and a login that failed, and a thread that slept
        on would hold the shutdown up until the moment it waits for."""
        while getattr(self, "running", True) is True:
            left = (retry_at - utc_now()).total_seconds()
            if left <= 0 or wake.wait(min(left, WATCH_REWARD_CLAIM_STOP_CHECK_SECONDS)):
                return True
        return False

    def __reward_claim_retries(self) -> dict:
        """When the claim of each stored campaign is sent again, by campaign
        ID. Called with the watch-reward lock held."""
        retries = getattr(self, "watch_reward_claim_retries", None)
        if retries is None:
            retries = self.watch_reward_claim_retries = {}
        return retries

    def __reward_claim_wake(self):
        """What ends the claim thread's wait early. Called with the
        watch-reward lock held."""
        wake = getattr(self, "watch_reward_claim_wake", None)
        if wake is None:
            wake = self.watch_reward_claim_wake = Event()
        return wake

    def __take_due_reward_claim_retries(self) -> bool:
        """Whether a claim is due to be sent again. Those due are taken off
        the list: the pass made for them sends every waiting claim, and
        notes the next moment for what is refused again. What was taken is
        kept in watch_reward_claim_taken_retries until the next call, for
        a pass that fails before it notes anything (see
        __put_back_taken_reward_claim_retries). Called with the
        watch-reward lock held."""
        now = utc_now()
        retries = self.__reward_claim_retries()
        due = [campaign_id for campaign_id, moment in retries.items() if moment <= now]
        self.watch_reward_claim_taken_retries = {
            campaign_id: retries.pop(campaign_id) for campaign_id in due
        }
        return bool(due)

    def __claim_waiting_watch_rewards_by_deadline(self, tried=None):
        """Send the claim of every reward of the open stored campaigns that
        is waiting to be claimed, the one that can be claimed for the
        shortest time first, whichever campaign it belongs to.

        Every sender of these claims goes through here: the claim thread,
        the campaign sync and the category evaluation. Sent by any of them
        in the order the campaigns and their groups are stored, a claim
        that takes over a minute could use up the time another has left.

        Each claim is sent once: `tried` holds those sent, for a caller
        that comes back here before it is done."""
        tried = set() if tried is None else tried
        # Shutting down waits for the claim being sent and no longer than
        # that: what is left is claimed from the first listing of the next
        # run.
        while getattr(self, "running", True) is True:
            # One sender at a time chooses and claims. Chosen while another
            # was still waiting for its answer, a claim would go out behind
            # that one whatever was listed meanwhile: a second try of the
            # same slow claim, say, ahead of a reward about to end.
            with _watch_reward_claim_pass_lock(self):
                if getattr(self, "running", True) is not True:
                    break
                # Read again after every claim, which can take over a
                # minute: a reward listed meanwhile may have less time left
                # than the rest. A campaign that is over is left out: a
                # claim that kept failing would be sent again ahead of every
                # reward that can still be had.
                waiting = self.__waiting_reward_claims_by_deadline(
                    [
                        campaign
                        for campaign in list(self.__watch_reward_campaigns().values())
                        if self.__is_open_drop_campaign(campaign) is True
                    ],
                    tried,
                )
                if not waiting:
                    break
                campaign, drop_dict = waiting[0]
                tried.add(self.__reward_claim_key(campaign, drop_dict))
                try:
                    self.__claim_watch_reward_drop(campaign, drop_dict)
                except Exception as error:
                    # The next sync or listing sends the claim again.
                    self.__log_drop_check(
                        "unable to claim the rewards of campaign "
                        f"{campaign.get('id')}: {error}",
                        level=logging.DEBUG,
                    )
            if not any(other is campaign for other, _ in waiting[1:]):
                # The campaign's last: unless it ends before the sync's next
                # pass, or the next listing. Then what was not accepted is
                # sent again ahead of the end.
                self.__retry_unaccepted_reward_claims(str(campaign.get("id")))

    def __claim_watch_reward_drop(self, campaign, drop_dict):
        # A copy: the record is shared, and a claim accepted on another
        # thread takes the claim ID out of it. Checked here and read again
        # below, it could be gone in between and the claim be sent without
        # one.
        drop_self = dict(drop_dict.get("self") or {})
        if drop_self.get("isClaimed") is True or not drop_self.get("dropInstanceID"):
            return
        categories = drop_dict["_reward_group"].get("categories") or [{}]
        try:
            drop = Drop(drop_dict)
            drop.update(drop_self)
        except (KeyError, TypeError, ValueError):
            return
        self.claim_drop(
            drop,
            campaign_name_override=campaign.get("name"),
            category_name_override=categories[0].get("displayName") or "Unknown",
            campaign_id_override=campaign.get("id"),
            reward_group=True,
            # The next waiting reward's claim is not held up by this one's
            # report rows: a write stalled on disk could use up its time
            # (#377).
            defer_report=True,
        )

    @staticmethod
    def __reward_claim_key(campaign, drop_dict) -> tuple:
        return (
            str(campaign.get("id")),
            str(drop_dict.get("id")),
            (drop_dict.get("self") or {}).get("dropInstanceID"),
        )

    def __reward_claim_ends_at(self, stored, drop_dict, now):
        """The moment a waiting drop of the stored campaign can be claimed
        until: the campaign's end, or the moment the repeat after it opens,
        if that comes first (a repeat may not be there to claim once the
        next has started). None when no such moment is ahead."""
        ends = [
            moment
            for moment in (
                self.__parse_twitch_datetime(stored.get("endAt")),
                self.__parse_twitch_datetime(
                    (drop_dict.get("_reward_group") or {}).get("next_start")
                ),
            )
            if moment is not None and moment > now
        ]
        return min(ends) if ends else None

    def __waiting_reward_claims(self, stored, now) -> tuple:
        """The stored campaign's drops waiting to be claimed, and the moment
        the first of them can be claimed until (see __reward_claim_ends_at).
        None when no such moment is ahead."""
        waiting = [
            drop
            for drop in stored.get("timeBasedDrops") or []
            if (drop.get("self") or {}).get("isClaimed") is not True
            and (drop.get("self") or {}).get("dropInstanceID")
        ]
        ends = [
            ends_at
            for ends_at in (
                self.__reward_claim_ends_at(stored, drop, now) for drop in waiting
            )
            if ends_at is not None
        ]
        return waiting, (min(ends) if ends else None)

    def __waiting_reward_claims_by_deadline(self, campaigns, tried=()) -> list:
        """A (campaign, drop) for every reward of the stored campaigns that
        is waiting to be claimed and not among the tried, the one that can
        be claimed for the shortest time first.

        A claim Twitch keeps refusing can take over a minute with its
        retries. Sent in the order the rewards were stored, it could use up
        the time another has left, of the same campaign or a later one."""
        now = utc_now()
        found = []
        for campaign in campaigns:
            for drop_dict in self.__waiting_reward_claims(campaign, now)[0]:
                if self.__reward_claim_key(campaign, drop_dict) in tried:
                    continue
                ends_at = self.__reward_claim_ends_at(campaign, drop_dict, now)
                # Compared as they are: the moments are UTC without a
                # timezone, which timestamp() would read as local time, out
                # of order across a change of the clocks.
                found.append(
                    (
                        # Last, whatever time it has left: Twitch may still
                        # accept the claim of a reward earned in a campaign
                        # it has since named as closed, but not at the cost
                        # of one in a campaign that runs.
                        self.__quest_named_closed(campaign.get("id")),
                        ends_at or datetime.max,
                        campaign,
                        drop_dict,
                    )
                )
        found.sort(key=lambda entry: entry[:2])
        return [(campaign, drop_dict) for _, _, campaign, drop_dict in found]

    def __retry_unaccepted_reward_claims(self, campaign_id):
        """Have the claim thread send the claims again when a progress read
        would next be due, if a reward of the stored campaign is still
        waiting to be claimed after its claim was sent.

        A reward waiting to be claimed gives no reason to load a streamer,
        so with nothing else to watch no campaign sync runs to send the
        claim again, and the ordinary category refresh can be hours off:
        later than the campaign's end. So is that read, for a campaign
        about to end: its claim is sent WATCH_REWARD_LAST_CLAIM_SECONDS
        before the end instead, every minute from then, and in the last
        minute halfway to the end, so that a try is always due before it.

        The end is the campaign's, or the moment the repeat after a waiting
        one opens, if that comes first: a repeat may not be there to claim
        once the next has started.

        The claim thread waits for the moment itself, and is started for
        it when the claim was sent by another (the campaign sync, the
        category evaluation). Left to the main loop, the claim would wait
        for whatever that is busy with: a report written to a stalled disk,
        or a category refresh, can take longer than the reward has left.

        The thread takes the watch-reward lock to read these moments. A row
        of the report is decided and recorded under that lock and written
        under the report-order lock (see __save_drop_snapshot_if_new), so a
        write stalled on disk does not hold up reading them. Nor does it hold
        up sending the claim: the rows of a quest claim Twitch accepted are
        written after the claim pass moves on, holding neither the claim
        lock nor the claim pass lock (see __defer_claim_report; #377). An
        accepted claim of a game's Drop still holds the claim lock while its
        rows are written."""
        if self.__note_reward_claim_retry(campaign_id) is True:
            self.__start_reward_claim_thread()

    def __note_reward_claim_retry(self, campaign_id, keep_noted=False) -> bool:
        """Note when the stored campaign's claims are next sent again (see
        __retry_unaccepted_reward_claims), counted from now. One moment a
        campaign: the one from its last try. False, and nothing is left
        noted for it, when no reward of it is waiting to be claimed.

        The record is read under the lock the moment is noted under, which
        is the one a listing stores a record under. Read before it, a
        record with nothing to claim could be replaced by one with a reward
        waiting, that reward's claim be refused and its moment noted, all
        before the lock was had here: the moment would then be taken away
        for a record that is no longer the stored one, and the thread
        waiting for it would end with the claim still to send.

        A moment sooner than every one noted before it, or the first one,
        ends the claim thread's wait under the same lock (#382): a thread
        waiting for a later moment would otherwise send the claim only then.
        Nothing waits on that when no thread is there, which is for the
        caller to see to (see __retry_unaccepted_reward_claims).

        `keep_noted` leaves a moment already noted for the campaign as it
        is (True is returned), for a caller putting back one it had taken
        (see __put_back_taken_reward_claim_retries)."""
        with _watch_reward_lock(self):
            if keep_noted is True and campaign_id in self.__reward_claim_retries():
                return True
            stored = self.__watch_reward_campaigns().get(campaign_id)
            retry_at = None
            if stored is not None and self.__is_open_drop_campaign(stored) is True:
                now = utc_now()
                waiting, ends_at = self.__waiting_reward_claims(stored, now)
                if waiting:
                    retry_at = now + timedelta(
                        seconds=WATCH_REWARD_PROGRESS_REFRESH_SECONDS
                    )
                    if ends_at is not None and retry_at >= ends_at:
                        retry_at = max(
                            ends_at
                            - timedelta(seconds=WATCH_REWARD_LAST_CLAIM_SECONDS),
                            now + min(timedelta(seconds=60), (ends_at - now) / 2),
                        )
            retries = self.__reward_claim_retries()
            if retry_at is not None:
                if not retries or retry_at < min(retries.values()):
                    # Set with no thread waiting, it does no harm: a thread
                    # clears it under this lock before each wait.
                    self.__reward_claim_wake().set()
                retries[campaign_id] = retry_at
                return True
            if retries.pop(campaign_id, None) is not None:
                # A thread waiting for this moment alone has nothing left
                # to wait for.
                self.__reward_claim_wake().set()
            return False

    def __category_has_watch_reward(self, twitch_campaigns) -> bool:
        """Whether one of the campaigns a category is searched for is a
        watch-earned reward campaign."""
        watch_rewards = getattr(self, "watch_reward_campaigns", None) or {}
        return any(
            str(campaign.get("id")) in watch_rewards for campaign in twitch_campaigns
        )

    def __category_runs_only_watch_rewards(
        self, twitch_campaigns, catalog_campaigns
    ) -> bool:
        """Whether every campaign a category is searched for is a
        watch-earned reward campaign. A Drop campaign beside one keeps the
        search on Drops-tagged channels first, which earn both."""
        watch_rewards = getattr(self, "watch_reward_campaigns", None) or {}
        return (
            bool(twitch_campaigns)
            and not catalog_campaigns
            and all(
                str(campaign.get("id")) in watch_rewards
                for campaign in twitch_campaigns
            )
        )

    @staticmethod
    def __watch_reward_category_entries(campaign) -> list:
        """The stored campaign split by category: one copy per category,
        named for it and holding the drops filed under it. A drop that counts
        in several categories is filed under its first, so progress and
        claims are reported once, under one game."""
        entries = {}
        for drop in campaign.get("timeBasedDrops") or []:
            category = drop["_reward_group"]["categories"][0]
            entry = entries.setdefault(
                category["id"],
                {**campaign, "game": dict(category), "timeBasedDrops": []},
            )
            entry["timeBasedDrops"].append(drop)
        return copy.deepcopy(list(entries.values()))

    def __watch_reward_entries_after_their_claims(self, entries):
        """The entries of __watch_reward_progress_entries for the sync, read
        again once the waiting rewards are claimed, the least time left
        first: the entries are in the order the campaigns and their
        categories are stored. A generator, so that the claims are sent
        when the sync gets to these entries, after the inventory's own."""
        if not entries:
            return
        self.__claim_waiting_watch_rewards_by_deadline()
        yield from self.__watch_reward_progress_entries()

    def __watch_reward_progress_entries(self) -> list:
        """The watch-earned reward campaigns as inventory
        dropCampaignsInProgress entries, one per category. The inventory
        never lists them, so the sync reads their progress and claims from
        these."""
        return [
            {**entry, "self": {"isAccountConnected": True}}
            for campaign in list(self.__watch_reward_campaigns().values())
            if self.__is_open_drop_campaign(campaign) is True
            # Its record keeps the dates it was stored with: a listing may
            # have named it as closed since.
            and not self.__quest_named_closed(campaign.get("id"))
            for entry in self.__watch_reward_category_entries(campaign)
        ]

    def __is_known_reward_campaign(self, campaign) -> bool:
        """Whether a campaign is known to be subscription/gift/cheer-gated."""
        if not isinstance(campaign, dict):
            return False
        if campaign.get("_is_reward_campaign") is True:
            return True
        campaign_id = str(campaign.get("id") or "")
        return campaign_id != "" and campaign_id in (
            getattr(self, "reward_campaign_ids", None) or set()
        )

    def __is_open_drop_campaign(self, campaign: dict) -> bool:
        status = str(campaign.get("status") or "").upper()
        now = utc_now()

        starts_at_raw = campaign.get("startsAt") or campaign.get("startAt")
        ends_at_raw = campaign.get("endsAt") or campaign.get("endAt")

        starts_at = self.__parse_twitch_datetime(starts_at_raw)
        ends_at = self.__parse_twitch_datetime(ends_at_raw)

        if starts_at is not None and now < starts_at:
            return False

        if ends_at is not None and now > ends_at:
            return False

        if status in ["", "UNKNOWN"]:
            return True

        if status in ["ACTIVE", "IN_PROGRESS", "ONGOING", "ENABLED"]:
            return True

        if status in ["EXPIRED", "ENDED", "INACTIVE", "DISABLED"]:
            return False

        # Keep unknown statuses to avoid hiding campaigns unexpectedly.
        return True

    def __is_running_badge_campaign(self, campaign: dict) -> bool:
        """Whether a channel-listed campaign is a running zero-minute badge.

        True when it has time-based drops, none of them needs watch time or
        a subscription, and at least one is inside its date window now. A
        drop with no watch time that needs a subscription is a sub reward,
        not a badge, and its campaign may be limited to some channels.
        """
        drops = [
            drop
            for drop in campaign.get("timeBasedDrops") or []
            if isinstance(drop, dict)
        ]
        if not drops:
            return False
        for drop in drops:
            minutes = drop.get("requiredMinutesWatched")
            if not isinstance(minutes, (int, float)) or minutes > 0:
                return False
            if drop_required_subs(drop):
                return False
        now = utc_now()
        for drop in drops:
            starts_at = self.__parse_twitch_datetime(
                drop.get("startAt") or campaign.get("startAt")
            )
            ends_at = self.__parse_twitch_datetime(
                drop.get("endAt") or campaign.get("endAt")
            )
            if (starts_at is None or starts_at <= now) and (
                ends_at is None or now < ends_at
            ):
                return True
        return False

    def __parse_twitch_datetime(
        self, datetime_str: Optional[str]
    ) -> Optional[datetime]:
        if not datetime_str:
            return None

        for fmt in ["%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ"]:
            try:
                return datetime.strptime(datetime_str, fmt)
            except (TypeError, ValueError):
                continue

        for fmt in ["%Y-%m-%dT%H:%M:%S.%f+00:00", "%Y-%m-%dT%H:%M:%S+00:00"]:
            try:
                return datetime.strptime(datetime_str, fmt)
            except (TypeError, ValueError):
                continue

        return None

    def __get_campaigns_details(
        self,
        campaigns,
        campaign_channel_id_by_id: Optional[Dict[str, str]] = None,
        may_be_stale: bool = False,
        failed_ids: Optional[set] = None,
    ):
        # failed_ids, when given, collects the IDs whose request failed (as
        # opposed to Twitch answering with no campaign), so a caller can keep
        # what it already knew about them instead of dropping them.
        def extract_drop_campaign(response_item):
            if not isinstance(response_item, dict):
                return None
            data = response_item.get("data")
            if not isinstance(data, dict):
                return None
            for parent_name in ("user", "currentUser"):
                parent = data.get(parent_name)
                if isinstance(parent, dict) and parent.get("dropCampaign") is not None:
                    return parent["dropCampaign"]
            return data.get("dropCampaign")

        def withheld(response_item):
            # Twitch answered without errors but sent no campaign, as it does
            # for every campaign when the login is the TV client's.
            if not isinstance(response_item, dict) or response_item.get("errors"):
                return False
            data = response_item.get("data")
            if not isinstance(data, dict):
                return False
            # Same response shapes as extract_drop_campaign.
            for parent in (data.get("user"), data.get("currentUser"), data):
                if isinstance(parent, dict) and "dropCampaign" in parent:
                    return parent["dropCampaign"] is None
            return False

        result = []
        misses = 0
        withheld_misses = 0
        # A watch-earned reward campaign is answered from its stored record:
        # DropCampaignDetails files it under "Special Events" with every
        # reward group as a plain drop, subscriptions and repeats included.
        # Kept apart from the result until the end: they say nothing about
        # whether Twitch is withholding details.
        stored_campaigns = []
        watch_rewards = self.__watch_reward_campaigns()
        if watch_rewards:
            requested = []
            for campaign in campaigns:
                stored = watch_rewards.get(str(campaign.get("id") or ""))
                if stored is None:
                    requested.append(campaign)
                else:
                    # In the category the caller filed it under, or else its
                    # first: a group only earns in its own categories.
                    view = None
                    if is_watch_reward_campaign(campaign):
                        view = with_reward_category(
                            stored, game_id=(campaign.get("game") or {}).get("id")
                        )
                    if view is None:
                        view = with_reward_category(
                            stored, game_id=stored["game"].get("id")
                        )
                    stored_campaigns.append(copy.deepcopy(view))
            campaigns = requested
        viewer_context = str(
            self.twitch_login.get_user_id() or self.twitch_login.username
        )
        campaign_channel_id_by_id = campaign_channel_id_by_id or {}
        chunks = create_chunks(campaigns, 20)
        for chunk in chunks:
            json_data = []
            requested_channel_contexts = []
            for campaign in chunk:
                campaign_id = str(campaign.get("id") or "")
                channel_context = str(
                    campaign_channel_id_by_id.get(campaign_id) or viewer_context
                )
                requested_channel_contexts.append(channel_context)

                json_data.append(copy.deepcopy(GQLOperations.DropCampaignDetails))
                json_data[-1]["variables"] = {
                    "dropID": campaign["id"],
                    # Twitch accepts a broadcaster/viewer ID or login here despite
                    # the legacy GraphQL variable name.
                    "channelLogin": channel_context,
                }

            try:
                response = self.gql.post_gql_request_batch_raw(
                    GQLOperations.DropCampaignDetails["operationName"], json_data
                )
            except RetryError as error:
                logger.debug(f"Unable to load campaign details: {error}")
                misses += len(chunk)
                if failed_ids is not None:
                    failed_ids.update(str(campaign.get("id")) for campaign in chunk)
                continue
            retry_campaigns = []
            for index, campaign in enumerate(chunk):
                response_item = response[index] if index < len(response) else {}
                drop_campaign = extract_drop_campaign(response_item)
                if drop_campaign is not None:
                    result.append(drop_campaign)
                elif requested_channel_contexts[index] != viewer_context:
                    retry_campaigns.append(campaign)
                else:
                    misses += 1
                    withheld_misses += withheld(response_item)

            if retry_campaigns:
                retry_data = []
                for campaign in retry_campaigns:
                    retry_data.append(copy.deepcopy(GQLOperations.DropCampaignDetails))
                    retry_data[-1]["variables"] = {
                        "dropID": campaign["id"],
                        "channelLogin": viewer_context,
                    }

                try:
                    retry_response = self.gql.post_gql_request_batch_raw(
                        GQLOperations.DropCampaignDetails["operationName"],
                        retry_data,
                    )
                except RetryError as error:
                    logger.debug(f"Unable to retry campaign details: {error}")
                    misses += len(retry_campaigns)
                    if failed_ids is not None:
                        failed_ids.update(
                            str(campaign.get("id")) for campaign in retry_campaigns
                        )
                    continue
                for index in range(len(retry_campaigns)):
                    response_item = (
                        retry_response[index] if index < len(retry_response) else {}
                    )
                    drop_campaign = extract_drop_campaign(response_item)
                    if drop_campaign is not None:
                        result.append(drop_campaign)
                    else:
                        misses += 1
                        withheld_misses += withheld(response_item)

        if self.log_drop_checks is True and misses > 0:
            self.__log_drop_check(
                f"DropCampaignDetails misses={misses} withheld={withheld_misses} "
                f"campaigns={len(campaigns)}",
                level=logging.DEBUG,
            )

        # A working login also gets a null campaign for a stale or unknown ID,
        # so misses from lookups of IDs that may be stale (finished campaigns)
        # don't count. Warn only once misses for open campaigns pile up
        # across calls with no campaign loaded in between.
        if result:
            self.campaign_details_withheld_streak = 0
        elif not may_be_stale:
            self.campaign_details_withheld_streak = (
                getattr(self, "campaign_details_withheld_streak", 0) + withheld_misses
            )
        if self.campaign_details_withheld_streak >= 5 and not getattr(
            self, "campaign_details_withheld_logged", False
        ):
            self.campaign_details_withheld_logged = True
            if self.__client_id() == ANDROID_CLIENT_ID:
                cause = (
                    "Twitch withheld campaign details from the Android app " "login too"
                )
                hint = ""
            else:
                cause = (
                    "Twitch withholds campaign details from the TV login "
                    "this miner uses by default"
                )
                hint = (
                    ' Set "android_login": True in MINER_CONFIG to log in as '
                    "Twitch's Android app, which gets the full details (see "
                    "the README's Android login section)."
                )
            logger.warning(
                "Twitch returned no details for "
                f"{self.campaign_details_withheld_streak} Drop campaign "
                f"requests in a row. {cause}, so Drop names, allowed channels "
                "and drop lists come from your inventory, the channels' listed "
                f"campaigns and the shared Drops gist instead.{hint}",
                extra={"emoji": ":warning:"},
            )

        return result + stored_campaigns

    @staticmethod
    def __drop_reward_names(drop):
        names = {
            str(value or "").strip()
            for value in (getattr(drop, "name", None), getattr(drop, "benefit", None))
            if str(value or "").strip()
        }
        for edge in getattr(drop, "benefit_edges", []) or []:
            benefit = edge.get("benefit") if isinstance(edge, dict) else None
            if not isinstance(benefit, dict):
                continue
            name = str(benefit.get("name") or "").strip()
            if name:
                names.add(name)
        return names

    @staticmethod
    def __drop_badge_games(campaign, drop) -> list:
        """The game names a drop's badge catalog entries are looked up under
        (see __drop_badge_skip_reason). For a watch-reward campaign (a
        quest), every category the drop counts in
        (Campaign.reward_drop_category_ids), in the quest's order, with the
        campaign's game first when it is one of them: a quest can count in
        several categories while its entity, or a view of it, names only one
        as its game, and a badge reward's catalog entry names the category it
        was listed under, which may be another of them. A category the drop
        doesn't count in isn't one, the entity's game included (the quest's
        first category, which a drop of another category doesn't count in).
        Otherwise (a Drop campaign, or a drop whose categories aren't known)
        the campaign's game alone. Names are deduplicated; empty ones are
        left out."""
        campaign_game = getattr(campaign, "game", None) or {}
        game_name = campaign_game.get("displayName") or campaign_game.get("name") or ""
        counted_ids = (getattr(campaign, "reward_drop_category_ids", None) or {}).get(
            getattr(drop, "id", None), ()
        )
        counted = [
            category.get("displayName") or category.get("name") or ""
            for category in getattr(campaign, "reward_categories", None) or []
            if isinstance(category, dict) and category.get("id") in counted_ids
        ]
        if not any(counted):
            names = [game_name]
        elif campaign_game.get("id") in counted_ids:
            names = [game_name, *counted]
        else:
            names = counted
        return list(dict.fromkeys(name for name in names if name))

    def __drop_badge_skip_reason(self, campaign, drop):
        """Why the Drop badge catalog takes a drop out ("non-watch badge" or
        "owned badge"), or None when it doesn't. A catalog entry applies when
        it names the campaign, or one of the drop's games (see
        __drop_badge_games: for a quest, the categories the drop counts in,
        whichever the entity or view names as its game), and its badge
        names match the drop's reward names. The game whose entry matched
        is the one the names are compared under."""
        owned_badges = getattr(self, "available_badge_names", None)
        badge_rewards = getattr(self, "drop_badge_rewards", []) or []
        if not badge_rewards:
            return None

        campaign_game = getattr(campaign, "game", None) or {}
        campaign_game_name = (
            campaign_game.get("displayName") or campaign_game.get("name") or ""
        )
        drop_games = [
            (name, self.__slugify(name))
            for name in Twitch.__drop_badge_games(campaign, drop)
        ]
        campaign_name = str(getattr(campaign, "name", "") or "").strip().casefold()
        live_reward_names = self.__drop_reward_names(drop)

        for reward in badge_rewards:
            if not isinstance(reward, dict):
                continue
            catalog_game_slug = self.__slugify(
                reward.get("game_slug") or reward.get("game") or ""
            )
            catalog_campaign_name = str(reward.get("campaign") or "").strip().casefold()
            same_game_names = [
                name
                for name, slug in drop_games
                if slug and catalog_game_slug and slug == catalog_game_slug
            ]
            same_campaign = (
                bool(campaign_name)
                and bool(catalog_campaign_name)
                and campaign_name == catalog_campaign_name
            )
            if not (same_game_names or same_campaign):
                continue
            game_name = same_game_names[0] if same_game_names else campaign_game_name

            catalog_badge_names = {
                str(name or "").strip()
                for name in reward.get("badge_names", []) or []
                if str(name or "").strip()
            }
            reward_name = str(reward.get("reward_name") or "").strip()
            if reward_name:
                catalog_badge_names.add(reward_name)
            if not catalog_badge_names:
                continue

            recognized_badge = any(
                self.__reward_name_is_owned(
                    live_reward_name, catalog_badge_names, game_name
                )
                for live_reward_name in live_reward_names
            )
            if recognized_badge is not True:
                continue

            if reward.get("watch_eligible") is False:
                return "non-watch badge"

            if owned_badges and any(
                self.__reward_name_is_owned(catalog_badge_name, owned_badges, game_name)
                for catalog_badge_name in catalog_badge_names
            ):
                return "owned badge"

        return None

    def __remove_ineligible_badge_drops(self, campaigns):
        if (
            getattr(self, "drop_badge_rewards", [])
            and getattr(self, "available_badge_names", None) is None
        ):
            # The catalog can be enabled without category or automatic badge
            # discovery, so campaign sync may be the first feature that needs
            # the account's badge inventory. This method caches successful
            # results and leaves rewards untouched when Twitch cannot provide it.
            self.get_earned_badge_names()
        for campaign in campaigns:
            removed = [
                (drop, reason)
                for drop in campaign.drops
                for reason in [self.__drop_badge_skip_reason(campaign, drop)]
                if reason is not None
            ]
            if not removed:
                continue
            removed_drops = [drop for drop, _ in removed]
            campaign.drops = [
                drop for drop in campaign.drops if drop not in removed_drops
            ]
            self.__log_drop_check(
                f"campaign {campaign.id} ignored ineligible badge rewards: "
                + ", ".join(
                    sorted(f"{drop.name} ({reason})" for drop, reason in removed)
                ),
                level=logging.DEBUG,
            )

    def __sync_campaigns(self, campaigns):
        self.__log_drop_check("sync cycle: checking inventory for drop progress")
        # We need the inventory only for get the real updated value/progress
        # Get data from inventory and sync current status with streamers.campaigns
        # Per-call, per-thread evidence: another inventory reader must not
        # change whether this sync's nullable progress field loaded.
        _drop_inventory_state.inventory = None
        pending_generation = self.__pending_drop_claims_generation()
        inventory = self.__get_inventory()
        campaigns_in_progress = (
            inventory.get("dropCampaignsInProgress")
            if isinstance(inventory, dict)
            else None
        )
        error_paths = (
            getattr(_drop_inventory_state, "error_paths", ())
            if getattr(_drop_inventory_state, "inventory", None) is inventory
            else ()
        )
        progress_path = ("currentUser", "inventory", "dropCampaignsInProgress")
        progress_errored = any(
            progress_path[: len(path)] == path
            or path[: len(progress_path)] == progress_path
            or path[:1] == ("dropCampaignsInProgress",)
            for path in error_paths
        )
        self.drop_full_inventory_loaded = (
            isinstance(inventory, dict)
            and bool(inventory)
            and (
                isinstance(campaigns_in_progress, list)
                or (
                    "dropCampaignsInProgress" in inventory
                    and campaigns_in_progress is None
                    and not progress_errored
                )
            )
        )
        # Null says nothing about a pending drop's continued existence.
        if isinstance(campaigns_in_progress, list):
            self.__reconcile_pending_drop_claims(
                campaigns_in_progress, read_generation=pending_generation
            )
            self.__reconcile_unlinked_claims(campaigns_in_progress)
        # The rows of a stored quest named closed, which the sync leaves out,
        # are failed, and put back once it is named open again (see
        # __reconcile_quest_rows): a write of them that did not go through is
        # tried again here, and none is made once one has.
        self.__reconcile_quests_rows()
        # The watch-earned reward campaigns the inventory never lists. They
        # are synced even when the inventory sent no progress list at all.
        watch_reward_entries = self.__watch_reward_progress_entries()
        if campaigns_in_progress not in [None, {}] or watch_reward_entries:
            campaigns_by_id = {campaign.id: campaign for campaign in campaigns}
            for campaign in campaigns:
                campaign.clear_drops()  # Remove all the claimed drops

            # Iterate all campaigns currently in progress from our inventory,
            # then the watch-earned reward campaigns it never lists.
            for progress in itertools.chain(
                list(campaigns_in_progress or []),
                self.__watch_reward_entries_after_their_claims(watch_reward_entries),
            ):
                if not isinstance(progress, dict):
                    continue
                campaign_ref = campaigns_by_id.get(progress.get("id"))
                # sync_drops() below only claims a drop if its id is already
                # present in campaign_ref.drops - a drop added to the campaign
                # after campaign_ref was built, or one earlier filtered out by
                # __remove_ineligible_badge_drops, is not in there and would
                # otherwise be silently skipped by both this and the fallback
                # below. Snapshot which ids it actually covers before it runs.
                campaign_tracked_drop_ids = set()
                # Whether the campaign's game account is linked, and where to
                # link it: the Campaign entity does not carry this.
                campaign_link = self.__campaign_link_from_inventory(progress)
                # Its claims were sent above; one still waiting was tried.
                is_reward_entry = is_watch_reward_campaign(progress)

                if campaign_ref is not None:
                    campaign_ref.in_inventory = True
                    campaign_tracked_drop_ids = {drop.id for drop in campaign_ref.drops}
                    claim = functools.partial(
                        self.claim_drop, campaign_link=campaign_link
                    )
                    if is_reward_entry:
                        claim = _reward_claim_already_sent
                    campaign_ref.sync_drops(progress.get("timeBasedDrops", []), claim)
                    # Remove all the claimed drops
                    campaign_ref.clear_drops()

                # Persist progress snapshots from inventory sync as fallback path.
                # This captures progress even when dashboard campaign details are stale.
                progress_game = progress.get("game") or {}
                category_name_override = (
                    progress_game.get("displayName")
                    or progress_game.get("name")
                    or "Unknown"
                )
                campaign_name_override = progress.get("name")

                for drop_dict in progress.get("timeBasedDrops", []):
                    drop_self = drop_dict.get("self") or {}
                    if isinstance(drop_self, dict):
                        is_claimed = drop_self.get("isClaimed") is True
                        drop_instance_id = drop_self.get("dropInstanceID")
                        # campaign_ref.sync_drops() above already attempts to claim
                        # any drop it actually tracks, so only fall back to
                        # claiming here when this specific drop wasn't one of
                        # them - either there's no local campaign at all, or the
                        # campaign exists but doesn't (yet) track this drop id.
                        is_claimable = (
                            (is_claimed is False)
                            and (drop_instance_id is not None)
                            and (drop_dict.get("id") not in campaign_tracked_drop_ids)
                            and not is_reward_entry
                        )
                        if is_claimable is True:
                            try:
                                drop_to_claim = Drop(drop_dict)
                                drop_to_claim.update(drop_self)
                                self.claim_drop(
                                    drop_to_claim,
                                    campaign=campaign_ref,
                                    streamer_username=None,
                                    campaign_name_override=campaign_name_override,
                                    category_name_override=category_name_override,
                                    campaign_link=campaign_link,
                                )
                            except (KeyError, TypeError, ValueError):
                                pass

                    self.__save_drop_snapshot_from_dict(
                        drop_dict,
                        campaign=campaign_ref,
                        streamer_username=None,
                        campaign_name_override=campaign_name_override,
                        category_name_override=category_name_override,
                    )
        self.__remove_ineligible_badge_drops(campaigns)
        return campaigns

    @staticmethod
    def __drop_report_identity_key(entry):
        # Mirrors the dedup key in assets/script.js (dashboard rendering): the
        # same drop_id can be recorded under different item_name values across
        # its lifecycle (a friendly display name while actively watched vs. a
        # shorter internal name from the periodic full-inventory sync), so a
        # composite key including item_name let a completed drop's "captured"
        # snapshot land under a different key than its earlier "in_progress"
        # snapshot - leaving a stale ghost row that never collapsed. Key on
        # drop_id alone when available; fall back to the old composite key
        # only when drop_id itself is missing.
        drop_id = str(entry.get("drop_id") or "")
        category = str(entry.get("category") or "") or "unknown"
        if drop_id:
            return "|".join(["id", drop_id, category])
        return "|".join(
            [
                "",
                str(entry.get("item_art_url") or ""),
                str(entry.get("item_name") or "") or "unknown",
                str(entry.get("campaign") or "") or "unknown",
                category,
            ]
        )

    def _watch_reason(
        self, streamer, index, streamer_source, streak_selected_indexes=None
    ):
        """Why a selected streamer is watched: badge, drops, streak or points.

        A pending watch streak outranks the points fallback, so report the
        streak rather than implying the channel is watched only to accrue
        channel points. Drops and badge campaigns keep their own label because
        those streams may earn a reward as well.
        """
        source = streamer_source(index)
        if source == StreamerSource.BADGES:
            return "badge"
        if source in (
            StreamerSource.CATEGORIES,
            StreamerSource.WILDCARD_CATEGORIES,
        ):
            return "drops"
        if self._watching_for_streak(
            streamer, index in (streak_selected_indexes or ())
        ):
            return "streak"
        return "points"

    def __save_now_watching_analytics(
        self,
        streamers_snapshot,
        streamers_watching,
        streamer_source,
        streak_selected_indexes=None,
    ):
        if getattr(Settings, "enable_analytics", False) is not True:
            return

        entries = []
        for index in streamers_watching:
            streamer = streamers_snapshot[index]
            reason = self._watch_reason(
                streamer, index, streamer_source, streak_selected_indexes
            )

            game = streamer.stream.game or {}
            game_name = (game.get("displayName") or game.get("name")) if game else None

            entries.append(
                {
                    "username": streamer.username,
                    "reason": reason,
                    "game": game_name,
                    "channel_points": streamer.channel_points,
                }
            )

        analytics_file = os.path.join(Settings.analytics_path, "now_watching.json")
        temp_file = analytics_file + ".temp"

        with _now_watching_file_lock(self):
            with open(temp_file, "w", encoding="utf-8") as temp_handle:
                json.dump(entries, temp_handle, indent=4)
            os.replace(temp_file, analytics_file)

    @staticmethod
    def __drop_report_category(
        campaign, campaign_name_override=None, category_name_override=None
    ):
        """``(category, campaign name)`` a drop is reported under: the
        dashboard's Drops data and History's drops use the same category, so
        History can tell which of its claims the Drops data already holds."""
        category_name = category_name_override or "Unknown"
        campaign_name = campaign_name_override
        if campaign is not None:
            campaign_name = campaign_name or campaign.name
            game = campaign.game or {}
            category_name = (
                category_name_override
                or game.get("displayName")
                or game.get("name")
                or "Unknown"
            )
        return category_name, campaign_name

    def __journal_drop_claim(
        self,
        drop,
        variants,
        campaign=None,
        campaign_name_override=None,
        category_name_override=None,
        campaign_id=None,
        already_claimed=False,
    ):
        """Write a claim Twitch accepted to History's journal; never raises."""
        try:
            category_name, campaign_name = self.__drop_report_category(
                campaign, campaign_name_override, category_name_override
            )
            image = None
            if getattr(self, "track_drop_item_art", False) is True:
                image = next(
                    (
                        variant.get("item_art_url")
                        for variant in variants
                        if variant.get("item_art_url")
                    ),
                    None,
                ) or getattr(drop, "item_art_url", None)
            # Every reward the drop gives: the Drops tab shows a quest as one
            # row (see __drop_variant_entries_from_drop), but it may give
            # several.
            benefits = [
                (edge.get("benefit") or {}).get("name")
                for edge in getattr(drop, "benefit_edges", None) or []
                if isinstance(edge, dict) and isinstance(edge.get("benefit"), dict)
            ]
            if not any(benefits):
                benefits = [variant.get("benefit") for variant in variants] or [
                    getattr(drop, "benefit", None)
                ]
            history_journal.JOURNAL.record_drop(
                drop.id,
                f"{drop.drop_instance_id}|{drop.id}",
                name=getattr(drop, "name", None),
                benefits=benefits,
                campaign=campaign_name,
                campaign_id=str(campaign_id) if campaign_id else None,
                game=category_name,
                quest=self.__is_watch_reward_drop(drop.id),
                minutes_required=getattr(drop, "minutes_required", None),
                image=image,
                already_claimed=already_claimed,
            )
        except Exception:
            logger.debug("Unable to journal a drop claim", exc_info=True)

    def __save_drop_claim_analytics(
        self,
        drop,
        campaign=None,
        streamer_username=None,
        status="captured",
        campaign_name_override=None,
        category_name_override=None,
        status_override=None,
        item_name_override=None,
        benefit_override=None,
        item_art_url_override=None,
    ):
        category_name, campaign_name = self.__drop_report_category(
            campaign, campaign_name_override, category_name_override
        )

        # Ignore uncategorized drop entries to keep category views clean.
        if category_name == "Unknown":
            return

        payload = {
            "x": round(time.time() * 1000),
            "datetime": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
            "category": category_name,
            "campaign": campaign_name,
            "item_name": item_name_override or drop.name,
            "benefit": benefit_override or drop.benefit,
            "streamer": streamer_username,
            "drop_id": drop.id,
            "status": status_override or status,
            "current_minutes_watched": min(
                drop.current_minutes_watched, drop.minutes_required
            ),
            "minutes_required": drop.minutes_required,
            "percentage_progress": min(100, drop.percentage_progress),
            "drop_end_at": (
                drop.end_at.strftime("%Y-%m-%dT%H:%M:%SZ")
                if getattr(drop, "end_at", None) is not None
                else None
            ),
            "failed_to_achieve": (
                # Reported failed with its minutes in: the subscription it
                # also needed was not made by its deadline.
                status_override == "failed"
                or (
                    status != "captured"
                    and getattr(drop, "end_at", None) is not None
                    and utc_now() > drop.end_at
                    and drop.current_minutes_watched < drop.minutes_required
                )
            ),
            "item_art_url": (
                item_art_url_override
                if item_art_url_override is not None
                and self.track_drop_item_art is True
                else (drop.item_art_url if self.track_drop_item_art is True else None)
            ),
        }
        # A stored reward campaign's drop with its minutes in can still wait
        # for its claim, possibly for a game account link: the row says so,
        # and restore_captured_drops does not save it across restarts. The
        # payload replaces the whole row, so a row written once the drop is
        # claimed or its claim accepted has no marker.
        if payload["status"] == "captured" and self.__reward_row_awaits_claim(
            drop.id,
            getattr(drop, "is_claimed", None),
            getattr(drop, "drop_instance_id", None),
        ):
            payload["awaiting_claim"] = True

        report_key = self.__drop_report_identity_key(payload)
        with self.analytics_mutex:
            stored = self.drop_report_state.get(report_key)
            captured_keys = getattr(self, "drop_report_captured_keys", None)
            if captured_keys is None:
                captured_keys = self.drop_report_captured_keys = set()
            # A row confirmed captured in this session is never put back to
            # in progress or failed. It is confirmed once Twitch accepted the
            # claim (the claim path, the one caller whose own status is
            # captured) or a record showed the reward earned, and a write of
            # the drop as anything else after that is from an older copy: a
            # game drop is not a quest, so __reward_snapshot_is_stale lets the
            # minute watcher's copy of it through after its claim. The file
            # write below takes the row from here, so the file keeps captured
            # too. A progress snapshot reads as captured once its minutes are
            # in (status_override), before any claim: that row is not
            # confirmed, and a claim that never goes through leaves the drop
            # to be reported failed.
            # Within a session no new instance of the drop comes under the
            # same key: a claimed drop is done for the session
            # (accepted_drop_ids only grows), a repeat earned is followed by
            # one with a higher number (see __keep_repeat_drop_ids), and a
            # quest window that starts over was never earned (see
            # __forget_snapshots_of_restarted_drops). A captured row restored
            # from an earlier session (restore_drop_report_state) is kept the
            # same way, unless it is a quest repeat's (repeat numbers can
            # start over after a restart when nothing was saved for the
            # group, so a new repeat can come under the key of one captured
            # before it) or still awaits its claim.
            if payload["status"] == "captured":
                self.drop_report_state[report_key] = payload.copy()
                if status == "captured" and status_override is None:
                    captured_keys.add(report_key)
            elif not (
                isinstance(stored, dict)
                and stored.get("status") == "captured"
                and report_key in captured_keys
            ):
                self.drop_report_state[report_key] = payload.copy()

        if Settings.enable_analytics is not True:
            return

        analytics_file = os.path.join(Settings.analytics_path, "drops_by_category.json")
        temp_file = analytics_file + ".temp"

        # Not under analytics_mutex: that would keep the in-memory report's
        # readers waiting on the disk.
        with _drops_report_file_lock(self):
            # The drop's row as the in-memory report holds it now, not this
            # call's: another write of the drop can be stored after this one
            # and reach the file first, and a quest's earned row can have
            # been finished in memory meanwhile. Either way the file keeps
            # what the report holds.
            with self.analytics_mutex:
                stored = self.drop_report_state.get(report_key)
                row = stored.copy() if isinstance(stored, dict) else payload
            with open(temp_file, "w", encoding="utf-8") as temp_handle:
                data = {}
                if os.path.isfile(analytics_file):
                    with open(analytics_file, "r", encoding="utf-8") as current:
                        try:
                            data = json.load(current)
                        except json.JSONDecodeError:
                            data = {}

                if "drops" not in data:
                    data["drops"] = []
                data["version"] = ANALYTICS_DATA_VERSION

                compacted = {}
                for item in data["drops"]:
                    identity_key = self.__drop_report_identity_key(item)
                    previous = compacted.get(identity_key)
                    if previous is None or (item.get("x") or 0) >= (
                        previous.get("x") or 0
                    ):
                        compacted[identity_key] = item

                data["drops"] = list(compacted.values())

                identity_index = next(
                    (
                        i
                        for i, item in enumerate(data["drops"])
                        if self.__drop_report_identity_key(item) == report_key
                    ),
                    None,
                )

                if identity_index is None:
                    data["drops"].append(row)
                else:
                    data["drops"][identity_index] = row

                json.dump(data, temp_handle, indent=4)

            with DROPS_FILE_MUTEX:
                os.replace(temp_file, analytics_file)

    def drop_report_snapshot(self):
        """Return the latest structured drop state tracked by this session."""
        with self.analytics_mutex:
            return {
                tracking_key: payload.copy()
                for tracking_key, payload in self.drop_report_state.items()
            }

    @staticmethod
    def __restored_row_is_kept(payload):
        """Whether a restored row is kept over a later write of its drop as
        anything but captured, like a row captured in this session (see
        restore_drop_report_state)."""
        drop_id = payload.get("drop_id")
        return (
            payload.get("status") == "captured"
            and payload.get("awaiting_claim") is not True
            and drop_id not in [None, ""]
            and not is_repeat_drop_id(drop_id)
        )

    def rekey_drop_report_snapshot(self, snapshot):
        """A copy of a saved drop report with each row of a drop under the
        key this session writes the drop under (__drop_report_identity_key).

        Older versions keyed rows differently, so a saved report can hold a
        drop under a key no write of it reaches now, or hold the same drop
        under two keys. A row without a drop_id keeps its saved key, and
        anything but a dict is left out. The snapshot is not changed.

        The rows that come under one key are replayed in the order they were
        written (their "x", oldest first; a row without a numeric "x" counts
        as oldest, and rows written at the same time keep the snapshot's
        order), with the rule __save_drop_claim_analytics applies to a
        restored row: a captured row always replaces the one before it, and
        any other row replaces it unless that row is one
        restore_drop_report_state keeps (captured, not awaiting its claim,
        not a quest repeat). So such a captured row stays over a newer row
        in progress or failed, which is how a stale write left the drop
        under two keys (#483, #500); otherwise, as among captured rows, the
        newer row is kept."""
        if not isinstance(snapshot, dict):
            return {}

        def written_at(row):
            x = row[1].get("x")
            if isinstance(x, bool) or not isinstance(x, (int, float)) or x != x:
                return float("-inf")
            return x

        rows = []
        for tracking_key, payload in snapshot.items():
            if not isinstance(payload, dict):
                continue
            if str(payload.get("drop_id") or ""):
                tracking_key = self.__drop_report_identity_key(payload)
            rows.append((tracking_key, payload))

        kept = {}
        for tracking_key, payload in sorted(rows, key=written_at):
            current = kept.get(tracking_key)
            if (
                current is None
                or payload.get("status") == "captured"
                or not self.__restored_row_is_kept(current)
            ):
                kept[tracking_key] = payload
        # In the snapshot's order, each drop where its first row was.
        return {
            tracking_key: kept[tracking_key].copy()
            for tracking_key in dict.fromkeys(key for key, _ in rows)
        }

    def restore_drop_report_state(self, snapshot):
        """Seed the drop state from a previous session without overriding
        newer entries.

        The snapshot's rows are first put under the keys this session
        writes their drops under (rekey_drop_report_snapshot): a row kept
        under an older version's key would sit next to the drop's next
        write instead of being replaced or kept over it (#500). Where the
        snapshot held a drop under several keys, that picks the row its
        writes would have left.

        A captured row this session has none of its own for is kept like
        one captured in this session: a later write of the drop
        as anything else is from an older copy, such as a stale startup
        inventory, and saved it would make the next restart forget the drop
        is finished. A quest repeat's row is not kept, since repeat numbers
        can start over after a restart when nothing was saved for the group
        (see __keep_repeat_drop_ids) and a new repeat can come under its
        key, nor is a row still awaiting its claim, which is finished for this
        session only (a listing that shows the claim settled keeps it, see
        __finish_earned_reward_rows)."""
        if not isinstance(snapshot, dict):
            return
        rekeyed = self.rekey_drop_report_snapshot(snapshot)
        with self.analytics_mutex:
            captured_keys = getattr(self, "drop_report_captured_keys", None)
            if captured_keys is None:
                captured_keys = self.drop_report_captured_keys = set()
            for tracking_key, payload in rekeyed.items():
                if tracking_key in self.drop_report_state:
                    continue
                self.drop_report_state[tracking_key] = payload
                if self.__restored_row_is_kept(payload):
                    captured_keys.add(tracking_key)
        # A captured row means the drop needed no more watch time when the
        # previous session saved it, which matters once Twitch's inventory no
        # longer lists its campaign. Given the snapshot as saved, as the miner
        # gives it too: it reads the rows only, not their keys.
        self.restore_captured_drops(snapshot)

    def __save_drop_progress_analytics(
        self,
        drop,
        campaign=None,
        streamer_username=None,
        campaign_name_override=None,
        category_name_override=None,
        status_override=None,
        item_name_override=None,
        benefit_override=None,
        item_art_url_override=None,
    ):
        self.__save_drop_claim_analytics(
            drop,
            campaign=campaign,
            streamer_username=streamer_username,
            status="in_progress",
            campaign_name_override=campaign_name_override,
            category_name_override=category_name_override,
            status_override=status_override,
            item_name_override=item_name_override,
            benefit_override=benefit_override,
            item_art_url_override=item_art_url_override,
        )

    def __reconcile_awarded_game_event_drops(self, inventory):
        if Settings.enable_analytics is not True:
            return 0

        if not isinstance(inventory, dict):
            return 0

        rewards = inventory.get("gameEventDrops") or []
        if not isinstance(rewards, list) or rewards == []:
            return 0

        awarded_by_name = {}
        for reward in rewards:
            if not isinstance(reward, dict):
                continue
            if reward.get("lastAwardedAt") in [None, ""]:
                continue

            reward_name = reward.get("name")
            if reward_name in [None, ""]:
                continue

            reward_image = reward.get("imageURL")
            if reward_name not in awarded_by_name:
                awarded_by_name[reward_name] = set()
            if reward_image not in [None, ""]:
                awarded_by_name[reward_name].add(reward_image)

        if awarded_by_name == {}:
            return 0

        analytics_file = os.path.join(Settings.analytics_path, "drops_by_category.json")
        if os.path.isfile(analytics_file) is False:
            return 0

        temp_file = analytics_file + ".temp"
        now_ms = round(time.time() * 1000)
        now_dt = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
        updated = 0
        # Copies of the rows marked captured, for History once they are saved.
        journalled = []

        # Only the file is changed, as before #392, so analytics_mutex isn't
        # needed. The in-memory row is left as it was: the reward is matched
        # by its name, and an award of it for another drop or an earlier
        # window would show in the session and daily reports, which read
        # memory, as minutes the drop was never watched. So this is the one
        # writer whose row the file can hold and memory not, until the
        # drop's next write puts memory's row back in the file, and the
        # next inventory scrape reconciles it again.
        with _drops_report_file_lock(self):
            with open(analytics_file, "r", encoding="utf-8") as current:
                try:
                    data = json.load(current)
                except json.JSONDecodeError:
                    data = {}

            drops = data.get("drops")
            if not isinstance(drops, list):
                drops = []

            for item in drops:
                if not isinstance(item, dict):
                    continue
                if item.get("status") == "captured":
                    continue

                item_name = item.get("item_name")
                if item_name not in awarded_by_name:
                    continue

                known_images = awarded_by_name.get(item_name, set())
                item_art_url = item.get("item_art_url")
                if (
                    known_images
                    and item_art_url not in [None, ""]
                    and item_art_url not in known_images
                ):
                    continue

                item["status"] = "captured"
                item["failed_to_achieve"] = False
                item["x"] = now_ms
                item["datetime"] = now_dt

                minutes_required = item.get("minutes_required") or 0
                current_minutes = item.get("current_minutes_watched") or 0
                item["current_minutes_watched"] = max(current_minutes, minutes_required)

                percentage_progress = item.get("percentage_progress") or 0
                item["percentage_progress"] = max(percentage_progress, 100)
                updated += 1
                journalled.append(dict(item))

            data["drops"] = drops
            data["version"] = ANALYTICS_DATA_VERSION

            with open(temp_file, "w", encoding="utf-8") as temp_handle:
                json.dump(data, temp_handle, indent=4)

            with DROPS_FILE_MUTEX:
                os.replace(temp_file, analytics_file)

        # Outside the file lock, and only once the file was saved.
        self.__journal_awarded_game_event_drops(rewards, journalled, drops)

        if updated > 0:
            self.__log_drop_check(
                f"reconciled {updated} analytics entries from awarded gameEventDrops"
            )

        return updated

    def __journal_awarded_game_event_drops(self, rewards, items, rows):
        """Write to History's journal the rewards Twitch awarded without a
        claim (the inventory's gameEventDrops), one record per report row
        __reconcile_awarded_game_event_drops marked captured and saved.

        History records only what that reconcile marks captured, so nothing
        is recorded while analytics is off or drops_by_category.json is
        missing (it returns before marking anything).  A row is recorded
        only in the pass that marks it captured: one already captured (by
        an older version, or while the journal wasn't running) is skipped
        by the reconcile and never recorded here; only the one-time Drops
        data import (history/backfill.py) can count it.  The claim key is the
        reward and when it was awarded, so an award reported again (another
        inventory pass, a restart, its row reconciled again after memory's
        row overwrote the file) counts once, and a new award of the same
        reward counts as a new claim.

        An award names only its reward, and the reconcile matches rows by
        that name (and image), so an award can match a row of another drop,
        e.g. an earlier drop's row that memory put back in progress.  A
        captured row is recorded only when the award behind it is the one
        award it can be (see __game_event_award_candidates), and that award
        can be no other drop's: no other row in the file (``rows``, all the
        rows just saved, captured ones too) could be it.  Otherwise the first
        row recorded would take the award's claim key, and History would
        count the award for the wrong drop and never for its own.  A row
        captured in an earlier pass counts too, as memory can put only one
        of the drops' rows back in progress.  Never raises."""
        try:
            resolved = []
            for item in items:
                try:
                    claim = self.__awarded_game_event_drop_claim(rewards, item)
                except Exception:
                    claim = None
                    logger.debug(
                        "Unable to read an awarded game event drop", exc_info=True
                    )
                if claim is not None:
                    resolved.append(claim)

            # Every drop each award recorded here could be, from every row
            # that could be it, also one that can't tell its own award.
            drops_by_award = {claim["award"]: set() for claim in resolved}
            names = {claim["name"] for claim in resolved}
            for index, row in enumerate(rows if resolved else ()):
                if not isinstance(row, dict) or row.get("item_name") not in names:
                    continue
                try:
                    candidates = self.__game_event_award_candidates(rewards, row)
                except Exception:
                    continue
                drop_id = row.get("drop_id")
                drop_id = str(drop_id).strip() if drop_id not in [None, ""] else ""
                # A row without a drop ID is a drop of its own.
                drop = drop_id or ("row", index)
                for award in candidates:
                    if award in drops_by_award:
                        drops_by_award[award].add(drop)

            for claim in resolved:
                competing = drops_by_award[claim["award"]] | {claim["drop_id"]}
                if len(competing) > 1:
                    logger.debug(
                        "Not recording awarded game event drop"
                        f" {claim['name']!r} in History: the award matches"
                        f" {len(competing)} drops"
                    )
                    continue
                try:
                    history_journal.JOURNAL.record_drop(
                        claim["drop_id"],
                        claim["claim_key"],
                        name=claim["name"],
                        benefits=claim["benefits"],
                        campaign=claim["campaign"],
                        campaign_id=None,
                        game=claim["game"],
                        quest=claim["quest"],
                        minutes_required=claim["minutes_required"],
                        image=claim["image"],
                        already_claimed=False,
                        claimed_at=claim["claimed_at"],
                    )
                except Exception:
                    logger.debug(
                        "Unable to journal an awarded game event drop", exc_info=True
                    )
        except Exception:
            logger.debug(
                "Unable to journal the awarded game event drops", exc_info=True
            )

    def __game_event_award_candidates(self, rewards, item):
        """The awards a report row could be, as {(reward identity, award
        time): (reward, award time as a naive UTC datetime, or None when it
        can't be read)}: the awards (those with a lastAwardedAt) whose name
        is the row's item name; none when the row has an image and the
        awards have images but not the row's (the reconcile rejects that
        row too).  This is stricter than the reconcile's match rule: the
        reconcile marks a row captured when its image is any of the awards'
        images, while this also narrows the awards to those with the row's
        image and those without one, so an award with another image isn't
        counted as one the row could be.  An award made after the row's drop
        ended (its drop_end_at) can't be the drop's and is left out."""
        item_name = item.get("item_name")
        if item_name in [None, ""]:
            return {}
        named = [
            reward
            for reward in rewards
            if isinstance(reward, dict)
            and reward.get("lastAwardedAt") not in [None, ""]
            and reward.get("name") == item_name
        ]
        known_images = {
            reward.get("imageURL")
            for reward in named
            if reward.get("imageURL") not in [None, ""]
        }
        item_art_url = item.get("item_art_url")
        if item_art_url not in [None, ""] and known_images:
            if item_art_url not in known_images:
                return {}
            named = [
                reward
                for reward in named
                if reward.get("imageURL") in [None, "", item_art_url]
            ]

        drop_end_at = item.get("drop_end_at")
        ends_at = (
            self.__parse_twitch_datetime(drop_end_at)
            if isinstance(drop_end_at, str)
            else None
        )
        candidates = {}
        for reward in named:
            awarded_at = self.__parse_twitch_datetime(reward.get("lastAwardedAt"))
            if awarded_at is not None and ends_at is not None and awarded_at > ends_at:
                continue
            when = (
                awarded_at.isoformat()
                if awarded_at is not None
                else str(reward.get("lastAwardedAt"))
            )
            candidates.setdefault(
                (self.__game_event_reward_identity(reward), when),
                (reward, awarded_at),
            )
        return candidates

    @staticmethod
    def __game_event_reward_identity(reward):
        # The reward's ID, else its name and image, as get_drops_inventory
        # keys its cache of awarded rewards.
        reward_id = reward.get("id")
        if reward_id not in [None, ""]:
            return str(reward_id)
        return "|".join(
            [str(reward.get("name") or ""), str(reward.get("imageURL") or "")]
        )

    def __awarded_game_event_drop_claim(self, rewards, item):
        """What History records for a captured row: a dict of the record's
        fields, or None when the row has no drop ID, or it isn't exactly one
        award it can be (see __game_event_award_candidates) with an award
        time that can be read."""
        item_name = item.get("item_name")
        drop_id = item.get("drop_id")
        drop_id = str(drop_id).strip() if drop_id not in [None, ""] else ""
        if not drop_id:
            logger.debug(
                f"Not recording awarded game event drop {item_name!r} in History:"
                " its row has no drop id"
            )
            return None
        candidates = self.__game_event_award_candidates(rewards, item)
        if len(candidates) != 1:
            logger.debug(
                f"Not recording awarded game event drop {item_name!r} in History:"
                f" {len(candidates)} awards it can be"
            )
            return None
        award, (reward, awarded_at) = next(iter(candidates.items()))
        if awarded_at is None:
            logger.debug(
                f"Not recording awarded game event drop {item_name!r} in History:"
                " its award time can't be read"
            )
            return None
        awarded_at = awarded_at.replace(tzinfo=timezone.utc)
        claim_key = "|".join(
            [
                "game-event",
                self.__game_event_reward_identity(reward),
                # One form for the same instant however Twitch wrote it.
                awarded_at.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            ]
        )
        benefit = item.get("benefit")
        benefits = [
            benefit if isinstance(benefit, str) and benefit.strip() else reward["name"]
        ]
        try:
            quest = self.__is_watch_reward_drop(drop_id)
        except Exception:
            quest = False
        image = None
        if getattr(self, "track_drop_item_art", False) is True:
            image = reward.get("imageURL") or item.get("item_art_url")
        # The drop's own ID: the History import and the Drops data import
        # count one claim per drop, so this merges with the drop's copy from
        # the Drops data and any claim of it, and it goes to the channel
        # noted for the drop.
        return {
            "award": award,
            "drop_id": drop_id,
            "claim_key": claim_key,
            "name": item_name,
            "benefits": benefits,
            "campaign": item.get("campaign"),
            "game": item.get("category"),
            "quest": quest,
            "minutes_required": item.get("minutes_required"),
            "image": image,
            "claimed_at": awarded_at.timestamp(),
        }

    def __claim_lock(self):
        # Defensive getattr: some tests construct Twitch via __new__ and skip
        # __init__ (mirroring __eligibility_lock).
        lock = getattr(self, "claim_drop_lock", None)
        if lock is None:
            lock = Lock()
            self.claim_drop_lock = lock
        return lock

    def __forget_inventory_minutes(self, drop):
        # The inventory snapshot still lists a claimed drop as in progress
        # until the next sync, or longer when Twitch is slow to confirm the
        # claim; stop applying it to channel checks so a just-finished
        # campaign does not look earnable.
        with self.__drop_state_lock("drop_inventory_cache_lock"):
            minutes_by_drop_id = (
                getattr(self, "drop_inventory_minutes_by_drop_id", None) or {}
            )
            forgotten = str(drop.id or "")
            if forgotten in minutes_by_drop_id:
                self.drop_inventory_minutes_by_drop_id = {
                    drop_id: minutes
                    for drop_id, minutes in minutes_by_drop_id.items()
                    if drop_id != forgotten
                }
            # The progress tuple goes too: light passes keep this cache fresh
            # for up to the full-read interval, so a leftover tuple would make
            # the accepted drop look incomplete to channel picks and the
            # stall check until then.
            progress = getattr(self, "drop_inventory_progress", None) or {}
            if forgotten and any(
                row[2] == forgotten for rows in progress.values() for row in rows
            ):
                remaining = {
                    game: tuple(row for row in rows if row[2] != forgotten)
                    for game, rows in progress.items()
                }
                self.drop_inventory_progress = {
                    game: rows for game, rows in remaining.items() if rows
                }

    def __defer_claim_report(self, work):
        """Have `work`, the report part of a quest claim Twitch accepted (see
        __mark_drop_accepted), done after the claim pass moves on: a write
        stalled on disk would otherwise hold up the next waiting reward's
        claim, which can run out of time meanwhile (#377).

        Done in the order queued, one at a time, under the report-order lock
        (see __write_claim_reports), by a claim thread that shutdown waits
        for. Done here instead when none can be started: the miner is
        stopping, or no thread could be. Never takes the claim lock or the
        claim pass lock, which the caller may hold."""
        lock = self.__drop_state_lock("drop_claim_report_lock")
        with lock:
            reports = getattr(self, "drop_claim_reports", None)
            if reports is None:
                reports = self.drop_claim_reports = deque()
            reports.append(work)
            if getattr(self, "drop_claim_report_writing", False) is True:
                # The writer drains it after the ones before it.
                return
            self.drop_claim_report_writing = True
        # Outside the leaf lock: starting a thread takes the claim threads'.
        if not self.__start_drop_claim_thread(
            self.__write_claim_reports, "Drop claim report"
        ):
            self.__write_claim_reports()

    def __write_claim_reports(self):
        """Do the queued report work of accepted quest claims until none is
        left (see __defer_claim_report). Not stopped by a stop of the miner:
        draining is the shutdown's flush of them.

        Only the writer marked active runs this. It is marked inactive only
        once it finds nothing queued after the last item finished, so no
        writer active means every queued write is done, and two never run at
        once or out of order."""
        lock = self.__drop_state_lock("drop_claim_report_lock")
        try:
            while True:
                with lock:
                    reports = getattr(self, "drop_claim_reports", None)
                    if not reports:
                        self.drop_claim_report_writing = False
                        return
                    work = reports.popleft()
                try:
                    # Behind every row decided before the claim was
                    # accepted, which holds this lock until written (see
                    # __mark_drop_accepted).
                    with _drop_report_order_lock(self):
                        work()
                except Exception:
                    logger.debug(
                        "Unable to write an accepted claim's rows to the Drops data",
                        exc_info=True,
                    )
        except BaseException:
            # A later deferral starts a writer for whatever is left. None
            # comes once the miner is stopping, so the rows still queued are
            # never written: log how many.
            with lock:
                self.drop_claim_report_writing = False
                left = len(getattr(self, "drop_claim_reports", None) or ())
            if left:
                logger.debug(
                    "Drop claim report writer stopped with %d accepted claim(s)"
                    " still queued; their rows wait for the next accepted claim",
                    left,
                )
            raise

    def __mark_drop_accepted(self, drop, defer_report=False):
        # Twitch accepted the claim (even one it will not deliver until the
        # game account is linked), so the drop has nothing left to watch
        # while the inventory keeps listing it unclaimed. Called under the
        # claim lock; inventory syncs never write this. Also under the leaf
        # reward_group_finished_lock, which a listing holds from reading this
        # set until it has logged its account-link warning: a claim accepted
        # in between would make that warning wrong.
        if drop.id:
            with self.__drop_state_lock("reward_group_finished_lock"):
                self.accepted_drop_ids = frozenset(
                    getattr(self, "accepted_drop_ids", None) or ()
                ) | {str(drop.id)}
            # After the leaf lock above: recording takes the finished-drop
            # record lock.
            self.__record_finished_drops(
                {
                    str(drop.id): self.__finished_drop_expiry(
                        getattr(drop, "end_at", None)
                    )
                }
            )
        if drop.id:
            self.__update_pending_drop_claim(str(drop.id), clear=True)
            # A reward group's stored record keeps saying "claimable" until a
            # channel listing replaces it, which can be hours off once the
            # miner has left the category. Without its claim ID nothing
            # sends the claim again in the meantime; a listing that still
            # reports it claimable brings the ID back.
            claimed_in = []
            # This can note rewards as earned, like a listing (see
            # __remember_watch_reward_campaign), so a row decided before it
            # must be written before what follows from it in the report.
            #
            # Inline (an ordinary claim), that is done by waiting for the
            # report-order lock here, under the claim lock, which the caller
            # also holds while it writes the claim's rows.
            #
            # Deferred (the quest claim pass, #377), the claim pass does not
            # wait for a write: the stored record is changed under the
            # watch-reward lock alone, and the rows (below and the caller's)
            # are queued for the claim report writer, which takes the
            # report-order lock for each. Every row is decided under the
            # watch-reward lock and holds the report-order lock from its
            # decision through its write (see __save_drop_snapshot_if_new),
            # so a row decided before this change is still written before
            # the claim's rows, and one decided after it sees the claim
            # accepted.
            with (
                nullcontext() if defer_report else _drop_report_order_lock(self)
            ), _watch_reward_lock(self):
                for campaign in list(
                    (getattr(self, "watch_reward_campaigns", None) or {}).values()
                ):
                    for stored_drop in campaign.get("timeBasedDrops") or []:
                        if str(stored_drop.get("id")) != str(drop.id):
                            continue
                        stored_drop["self"]["dropInstanceID"] = None
                        claimed_in.append(campaign)
                        self.__note_accepted_reward_claim(campaign, stored_drop)

            # Outside those locks: a row is decided and recorded under the
            # watch-reward lock and written under the report-order lock alone
            # (see __save_drop_snapshot_if_new). The claim is accepted
            # whatever the Drops data does: its caller still records and
            # reports it.
            def finish_earned_rows():
                for campaign in claimed_in:
                    try:
                        self.__finish_earned_reward_rows(campaign, {})
                    except Exception:
                        logger.debug(
                            "Unable to update a quest's rows in the Drops data",
                            exc_info=True,
                        )

            if defer_report and claimed_in:
                self.__defer_claim_report(finish_earned_rows)
            else:
                finish_earned_rows()
        self.__forget_inventory_minutes(drop)

    def __note_accepted_reward_claim(self, campaign, drop):
        """What follows from Twitch accepting the claim of a stored reward
        drop, which no record shows until a listing replaces this one: with
        nothing left to watch for, none may come before the ordinary
        refresh. Called with the watch-reward lock held.

        - A group Twitch reported no progress on can unlock now: a listing
          is read for it as after a record that shows the others finished.
        - The repeats before the last of a group that pays out once are
          earned with it: their rows are still in progress."""
        self.__note_read_for_locked_reward_group(campaign, time.time())
        group = drop["_reward_group"]
        if group.get("complete_all") is True:
            self.watch_reward_earned_rows = frozenset(
                getattr(self, "watch_reward_earned_rows", None) or frozenset()
            ) | {
                (repeat_drop_id(group["id"], number), False)
                for number in range(group.get("repeat") or 0)
            }

    def __finished_drop_ids(self):
        # Without these, a finished drop that a channel still advertises gets
        # no inventory minutes and looks unwatched, so the channel stays
        # Drop-eligible when Twitch never confirms the claim (for example,
        # when the game account is not linked).
        #
        # Not all of it is finished for good: a drop a listing reports
        # claimable but waiting for a game account link counts only while
        # listings keep confirming it (see __reward_group_finished_ids).
        # Nothing that carries finished drops across a restart may record
        # it: today that is only a captured report row, which
        # restore_drop_report_state turns into restored_finished_drop_ids,
        # and such a row comes from a drop's own minutes or claim, never
        # from these IDs.
        return (
            frozenset(getattr(self, "drop_inventory_finished_ids", None) or ())
            | frozenset(getattr(self, "accepted_drop_ids", None) or ())
            | frozenset(getattr(self, "restored_finished_drop_ids", None) or ())
            | self.__reward_group_finished_ids()
        )

    def __reward_group_link_wait_seconds(self):
        """How long a listing's word that a drop waits for a game account
        link lasts: REWARD_GROUP_LINK_WAIT_SECONDS, or twice the longest gap
        between the miner's category evaluations when that is longer, so a
        drop still waiting stays counted until the next listing confirms it
        (see REWARD_GROUP_LINK_WAIT_SECONDS)."""
        refresh = getattr(self, "channel_listing_refresh_seconds", None) or 0
        if refresh > 0:
            return max(REWARD_GROUP_LINK_WAIT_SECONDS, 2 * refresh)
        return REWARD_GROUP_LINK_WAIT_SECONDS

    def __reward_group_prune_grace_seconds(self):
        """How long after its campaign's end a listing's entry is kept:
        REWARD_GROUP_PRUNE_GRACE_SECONDS, or twice the longest gap between
        the miner's category evaluations when that is longer (see
        REWARD_GROUP_PRUNE_GRACE_SECONDS)."""
        refresh = getattr(self, "channel_listing_refresh_seconds", None) or 0
        if refresh > 0:
            return max(REWARD_GROUP_PRUNE_GRACE_SECONDS, 2 * refresh)
        return REWARD_GROUP_PRUNE_GRACE_SECONDS

    def __reward_group_finished_ids(self):
        """The drops channel listings report finished (see
        __remember_finished_reward_groups).

        One a listing reports claimed is finished for good. One it reports
        claimable but waiting for a game account link is finished only for
        now: no listing confirming it for __reward_group_link_wait_seconds,
        it no longer counts, or a drop whose account gets linked could be
        left unclaimed once no channel the miner loads lists its campaign
        any more. So anything that persists finished drop IDs (today only
        the captured report rows restore_drop_report_state reads) must not
        record these.

        Entries whose campaign ended more than the prune grace ago are
        pruned here too, once the earliest end among them plus the grace
        has passed (reward_group_prune_at), so the listings' memory stays
        bounded when no new listing arrives."""
        finished = getattr(self, "reward_group_finished_ids", None)
        if (
            not finished
            and not getattr(self, "reward_group_latest_status", None)
            # A refused claim's link warning can still be due for pruning.
            and getattr(self, "reward_group_prune_at", None) is None
        ):
            return frozenset()
        now = time.monotonic()
        wait = self.__reward_group_link_wait_seconds()
        with self.__drop_state_lock("reward_group_finished_lock"):
            due = getattr(self, "reward_group_prune_at", None)
            if due is not None:
                today = utc_now()
                if today > due:
                    self.__prune_ended_reward_groups(today)
            finished = frozenset(getattr(self, "reward_group_finished_ids", None) or ())
            latest = getattr(self, "reward_group_latest_status", None) or {}
        lapsed = frozenset(
            drop_id
            for drop_id in finished
            if drop_id in latest
            and latest[drop_id][1] == CLAIMABLE_GROUP_STATUS
            and now - latest[drop_id][3] >= wait
        )
        return finished - lapsed if lapsed else finished

    def __prune_ended_reward_groups(self, now):
        """Forget the listings' word for drops whose campaign ended more
        than the prune grace before `now` (a naive UTC datetime), and the
        link warnings of campaigns with no drop left. Called under the leaf
        reward_group_finished_lock.

        Nothing watches an ended campaign once the campaign sync's next
        refresh has left it out (the evaluations skip a drop past its endAt
        themselves), so after the grace its drops need not count finished
        any more, and nothing lists it again for a warning to repeat. Until
        then the entity the sync built while it ran still says it is running
        (see REWARD_GROUP_PRUNE_GRACE_SECONDS), so the entry stays. An entry
        without an end time is never pruned: kept as it is, a claimed drop
        stays finished and a link-waiting one still lapses. Every converted
        listing has one (campaign_from_channel_progress drops a campaign
        whose endAt does not parse), so none is kept for good in practice.
        Sets reward_group_prune_at to the earliest end left plus the
        grace.

        A campaign a refused claim put in reward_group_link_warned (see
        __record_unlinked_claim) leaves it the same way once its end plus
        the grace has passed, from reward_group_claim_warned_ends; one whose
        end the claim did not know stays until a restart."""
        grace = timedelta(seconds=self.__reward_group_prune_grace_seconds())
        latest = getattr(self, "reward_group_latest_status", None) or {}
        ended = {
            drop_id
            for drop_id, entry in latest.items()
            if entry[5] is not None and now > entry[5] + grace
        }
        ended_campaigns = set()
        if ended:
            kept = {
                drop_id: entry
                for drop_id, entry in latest.items()
                if drop_id not in ended
            }
            self.reward_group_latest_status = kept
            self.reward_group_finished_ids = (
                frozenset(getattr(self, "reward_group_finished_ids", None) or ())
                - ended
            )
            ended_campaigns = {latest[drop_id][4] for drop_id in ended}
            latest = kept
        claim_ends = getattr(self, "reward_group_claim_warned_ends", None) or {}
        claims_ended = {
            campaign_id
            for campaign_id, ends_at in claim_ends.items()
            if ends_at is not None and now > ends_at + grace
        }
        if claims_ended:
            claim_ends = {
                campaign_id: ends_at
                for campaign_id, ends_at in claim_ends.items()
                if campaign_id not in claims_ended
            }
            self.reward_group_claim_warned_ends = claim_ends
            ended_campaigns |= claims_ended
        # A campaign with a drop still remembered keeps its warning: its
        # drops share the campaign's end in practice anyway.
        ended_campaigns -= {entry[4] for entry in latest.values()}
        warned = frozenset(getattr(self, "reward_group_link_warned", None) or ())
        if warned & ended_campaigns:
            self.reward_group_link_warned = warned - ended_campaigns
        earliest_end = min(
            [entry[5] for entry in latest.values() if entry[5] is not None]
            + [ends_at for ends_at in claim_ends.values() if ends_at is not None],
            default=None,
        )
        self.reward_group_prune_at = (
            None if earliest_end is None else earliest_end + grace
        )

    def __remember_finished_reward_groups(self, campaigns, requested=None):
        """Count finished the drops a channel's DropChannelCampaignsProgress
        listing reports so (FINISHED_GROUP_KEY), for __finished_drop_ids.

        The inventory never lists some campaigns: a drop whose code reward
        Twitch holds until the game account is linked stays claimable, never
        claimed, and nothing else says it was watched in full. Without this
        it reads as unwatched and keeps a channel in the Drops slot until
        the campaign ends.

        Only a drop nothing is left to do for counts: one claimed already,
        or one that can't be claimed until a game account is linked. Any
        other claimable drop is a claim in progress, left to the inventory,
        which brings its claim forward once it reports 100%. The newest
        listing for a drop (`requested`, the order its request was sent in;
        None for now) decides: requests to several channels finish out of
        order, and a drop whose account gets linked is claimable like any.
        One waiting for a link counts only while listings keep saying so
        (see __reward_group_finished_ids).

        A game account to link is warned about once per campaign (again
        only after a newer listing stopped asking for the link), unless
        Twitch accepted the drop's claim (the reward went out) or a refused
        claim already warned about the campaign (see
        __record_unlinked_claim). reward_group_finished_lock is a leaf lock:
        it covers both checks, so the two paths can't both warn.

        Each drop's entry keeps its end time, and the entries of campaigns
        that ended more than the prune grace ago are pruned (see
        __prune_ended_reward_groups). A drop just past its end is still
        recorded, so the campaign sync's entity of it, built while it ran,
        doesn't read as watchable again; one past its end plus the grace is
        neither recorded nor warned about."""
        now = utc_now()
        grace = timedelta(seconds=self.__reward_group_prune_grace_seconds())
        found = {}
        ends = {}
        for campaign in campaigns or []:
            if not isinstance(campaign, dict):
                continue
            for drop in campaign.get("timeBasedDrops") or []:
                if not isinstance(drop, dict):
                    continue
                mark = drop.get(FINISHED_GROUP_KEY)
                drop_id = str(drop.get("id") or "")
                if drop_id and isinstance(mark, dict):
                    ends_at = self.__parse_twitch_datetime(
                        drop.get("endAt") or campaign.get("endAt")
                    )
                    if ends_at is not None and now > ends_at + grace:
                        continue
                    found[drop_id] = (campaign, drop, mark)
                    ends[drop_id] = ends_at
        if not found:
            # Nothing to record, but what ended more than the grace ago is
            # still pruned.
            due = getattr(self, "reward_group_prune_at", None)
            if due is not None and now > due:
                with self.__drop_state_lock("reward_group_finished_lock"):
                    self.__prune_ended_reward_groups(now)
            return
        if requested is None:
            requested = (time.time(), next(_WATCH_REWARD_REQUEST_ORDER))
        to_warn = []
        newly_finished = []
        with self.__drop_state_lock("reward_group_finished_lock"):
            latest = dict(getattr(self, "reward_group_latest_status", None) or {})
            newest = set()
            for drop_id, (campaign, _, mark) in found.items():
                previous = latest.get(drop_id)
                # The request counter, not the clock: a clock set back
                # would otherwise keep a newer listing from replacing an
                # older one until it caught up.
                if previous is None or previous[0][1] <= requested[1]:
                    # (request order, status, link to ask for, when it was
                    # read, campaign ID, end time or None)
                    latest[drop_id] = (
                        requested,
                        mark.get("status"),
                        mark.get("account_link_url"),
                        time.monotonic(),
                        str(campaign.get("id") or ""),
                        ends[drop_id],
                    )
                    newest.add(drop_id)
            self.reward_group_latest_status = latest
            # Before `known` is read: a drop of a campaign that ended more
            # than the grace ago is no longer finished, and is not newly
            # finished either.
            self.__prune_ended_reward_groups(now)
            latest = self.reward_group_latest_status
            known = frozenset(getattr(self, "reward_group_finished_ids", None) or ())
            finished = frozenset(
                drop_id
                for drop_id, entry in latest.items()
                if entry[1] in CLAIMED_GROUP_STATUSES
                or (entry[1] == CLAIMABLE_GROUP_STATUS and entry[2])
            )
            newly_finished = sorted(finished - known)
            self.reward_group_finished_ids = finished
            accepted = frozenset(getattr(self, "accepted_drop_ids", None) or ())
            links = {}
            for drop_id in sorted(newest - accepted):
                campaign, _, mark = found[drop_id]
                campaign_id = str(campaign.get("id") or "")
                if (
                    campaign_id
                    and mark.get("status") == CLAIMABLE_GROUP_STATUS
                    and mark.get("account_link_url")
                ):
                    links.setdefault(campaign_id, (campaign, mark["account_link_url"]))
            warned = frozenset(getattr(self, "reward_group_link_warned", None) or ())
            # A campaign whose drops this listing has the newest word for and
            # none of which waits for a link any more (claimed, or linked) is
            # warned about again if a later listing asks for a link again.
            listed = set()
            still_waiting = set()
            for drop_id, (campaign, _, mark) in found.items():
                campaign_id = str(campaign.get("id") or "")
                listed.add(campaign_id)
                if drop_id not in newest or (
                    mark.get("status") == CLAIMABLE_GROUP_STATUS
                    and mark.get("account_link_url")
                ):
                    still_waiting.add(campaign_id)
            no_longer_waiting = frozenset(listed - still_waiting - {""})
            if warned & no_longer_waiting:
                warned = warned - no_longer_waiting
                self.reward_group_link_warned = warned
            fresh = [campaign_id for campaign_id in links if campaign_id not in warned]
            if fresh:
                self.reward_group_link_warned = warned | frozenset(fresh)
                claim_warned = {
                    entry.get("campaign_id")
                    for entry in (
                        getattr(self, "unlinked_drop_claims", None) or {}
                    ).values()
                    if isinstance(entry, dict)
                }
                to_warn = [
                    links[campaign_id]
                    for campaign_id in fresh
                    if campaign_id not in claim_warned
                ]
            # Logged before the lock is let go, or a newer listing saying the
            # reward was claimed could be recorded between the check and the
            # warning. The logger only queues the record (see logger.py), so
            # no notification is sent under the lock.
            for campaign, url in to_warn:
                game = campaign.get("game")
                game = game if isinstance(game, dict) else {}
                category_name = game.get("displayName") or game.get("name")
                logger.warning(
                    f'Can\'t claim Drops from "{campaign.get("name") or "Unknown campaign"}" '
                    f"({category_name or 'Unknown game'}): link your game account "
                    f"at {url}. Earned Drops stay claimable for a while after linking.",
                    extra={"emoji": ":warning:", "event": Events.DROP_LINK_REQUIRED},
                )
        for drop_id in newly_finished:
            campaign, drop, mark = found.get(drop_id, ({}, {}, {}))
            self.__log_drop_check(
                f"drop '{drop.get('name') or drop_id}' of campaign "
                f"'{campaign.get('name') or campaign.get('id')}' is finished "
                f"(Twitch: {mark.get('status')})",
                level=logging.DEBUG,
            )

    @staticmethod
    def __finished_drop_expiry(drop_end, campaign_end=None, recorded_at=None):
        """When a finished drop's ID stops mattering: a year
        (FINISHED_DROP_EXPIRY_GRACE) after its campaign ends, or after its
        own end if later. A channel listing gives a Drop its campaign's
        dates, so it can look watchable there past its own end.

        Without the campaign's end (an accepted claim, a report row), it is
        kept FINISHED_DROP_UNKNOWN_END_SECONDS from when it was recorded,
        or to a year after the drop's end if later. Keeping one longer than
        needed costs nothing but a line: a finished drop never needs
        watching again."""

        def aware(end):
            if not isinstance(end, datetime):
                return None
            return end if end.tzinfo is not None else end.replace(tzinfo=timezone.utc)

        drop_end, campaign_end = aware(drop_end), aware(campaign_end)
        if campaign_end is not None:
            last = max(campaign_end, drop_end or campaign_end)
            return (last + FINISHED_DROP_EXPIRY_GRACE).timestamp()
        recorded_at = time.time() if recorded_at is None else recorded_at
        expires_at = recorded_at + FINISHED_DROP_UNKNOWN_END_SECONDS
        if drop_end is not None:
            expires_at = max(
                expires_at, (drop_end + FINISHED_DROP_EXPIRY_GRACE).timestamp()
            )
        return expires_at

    def __finished_inventory_drops(self, campaign) -> dict:
        """{drop_id: expires_at} for an inventory campaign's drops with
        nothing left to watch: claimed (or with an accepted claim), or fully
        watched. Neither can become unwatched again, and the next session may
        never see the campaign listed: the reward can be claimed elsewhere
        while the miner is stopped.

        Fully watched counts as the daily report counts it captured, with no
        claim instance needed (#470): the saved report already makes such a
        drop finished after a restart, and this keeps the two in step. The
        reply's own minutes only: a light pass's newer ones are recorded by
        the light pass, against the requirement its session reported."""
        accepted_ids = getattr(self, "accepted_drop_ids", None) or ()
        accepted_claims = getattr(self, "accepted_drop_claims", None) or {}
        campaign_end = self.__parse_twitch_datetime(campaign.get("endAt"))
        finished = {}
        for drop in campaign.get("timeBasedDrops", []) or []:
            if not isinstance(drop, dict) or drop.get("id") in [None, ""]:
                continue
            drop_id = str(drop["id"])
            drop_self = drop.get("self")
            if not isinstance(drop_self, dict):
                drop_self = {}
            instance_id = drop_self.get("dropInstanceID")
            required = drop.get("requiredMinutesWatched") or 0
            current = drop_self.get("currentMinutesWatched") or 0
            if (
                drop_self.get("isClaimed") is True
                or (instance_id and instance_id in accepted_claims)
                or drop_id in accepted_ids
                or (
                    0 < required <= current
                    and drop_self.get("hasPreconditionsMet") is not False
                    and not drop_sub_requirement_unmet(drop)
                )
            ):
                finished[drop_id] = self.__finished_drop_expiry(
                    self.__parse_twitch_datetime(drop.get("endAt")), campaign_end
                )
        return finished

    def __extend_finished_drops(self, campaigns):
        """Keep a recorded finished drop for as long as a channel advertises
        its campaign: Twitch can extend one it no longer lists in the
        inventory, past the end the drop was recorded with."""
        record, _version = self.__finished_drop_entries()
        if not record:
            return
        extended = {}
        for campaign in campaigns or ():
            if not isinstance(campaign, dict):
                continue
            campaign_end = self.__parse_twitch_datetime(
                campaign.get("endAt") or campaign.get("endsAt")
            )
            if campaign_end is None:
                continue
            for drop in campaign.get("timeBasedDrops") or []:
                drop_id = str(drop.get("id") or "") if isinstance(drop, dict) else ""
                if drop_id in record:
                    extended[drop_id] = self.__finished_drop_expiry(
                        self.__parse_twitch_datetime(drop.get("endAt")), campaign_end
                    )
        # Only ever later: the record takes an ID's expiry when it is more
        # than FINISHED_DROP_EXPIRY_MIN_EXTENSION_SECONDS later, and keeps a
        # drop a year past its campaign's end anyway.
        self.__record_finished_drops(extended)

    def __finished_reward_drops(self, campaigns, finished_ids) -> dict:
        """{drop_id: expires_at} for the stored reward campaigns' drops among
        finished_ids with nothing left to claim: claimed, or with an accepted
        claim. A channel listing after a restart may come later than the
        channel checks, or not at all once the miner has left the category.

        A drop that is only claimable is finished for this session (see
        __watch_reward_progress_rows) but not saved: Twitch can hold a
        group's reward until a game account is linked, and once it is, no
        channel check would hand a drop saved as finished back to the claim.
        After a restart, the next listing decides again."""
        accepted_ids = getattr(self, "accepted_drop_ids", None) or ()
        accepted_claims = getattr(self, "accepted_drop_claims", None) or {}
        finished = {}
        for campaign in campaigns:
            campaign_end = self.__parse_twitch_datetime(campaign.get("endAt"))
            for drop in campaign.get("timeBasedDrops") or []:
                drop_id = str(drop.get("id") or "")
                drop_self = drop.get("self") or {}
                instance_id = drop_self.get("dropInstanceID")
                nothing_to_claim = (
                    drop_self.get("isClaimed") is True
                    or drop_id in accepted_ids
                    or (instance_id and instance_id in accepted_claims)
                )
                if drop_id and drop_id in finished_ids and nothing_to_claim:
                    expires_at = self.__finished_drop_expiry(
                        self.__parse_twitch_datetime(drop.get("endAt")), campaign_end
                    )
                    finished[drop_id] = max(
                        expires_at, finished.get(drop_id, expires_at)
                    )
        return finished

    def __finished_drop_record_lock(self):
        # Reentrant: end() saves the record as a signal handler on the main
        # thread, which may be interrupted while updating it. Created lazily
        # for tests that build Twitch with object.__new__.
        lock = getattr(self, "finished_drop_record_lock", None)
        if lock is None:
            lock = RLock()
            self.finished_drop_record_lock = lock
        return lock

    def __finished_drop_state(self):
        state = getattr(self, "finished_drop_state", None)
        return state if isinstance(state, tuple) else ({}, 0)

    def __finished_drop_entries(self):
        """(record, version) with the unlocked updates merged in. The version
        then also holds them, so a save sees one as a change, and two reads
        with the same version hold the same entries, apart from those that
        expired in between.

        An update's entry already expired is left out: only the next change
        made with the lock folds the updates in, and until then only the next
        update made without it removes those that have fully expired (see
        __prune_expired_unlocked_updates). The version still holds an entry
        left in, so that read and a later one with the same version differ
        only by entries expired since, which no save writes anyway (see
        finished_drops_to_save). A removed update changes the version. The
        record's own expired entries are left in, as before, for the save to
        filter.

        The updates are read before the record: a fold assigns the record
        before it removes the updates it took, so read in this order each is
        in one or the other (or both, which merges to the same entries)."""
        updates = tuple(getattr(self, "finished_drop_unlocked_updates", None) or ())
        record, version = self.__finished_drop_state()
        if not updates:
            return record, version
        now = time.time()
        record = dict(record)
        for expiries in updates:
            for drop_id, expires_at in expiries.items():
                if expires_at <= now:
                    continue
                if record.get(drop_id, float("-inf")) < expires_at:
                    record[drop_id] = expires_at
        return record, (version, updates)

    def __update_finished_drop_state(self, expiries, adds_count=True, changed=False):
        """With the record lock held: merge expiries into the record, fold
        the unlocked updates in, and drop the expired entries. Returns
        whether the version changed.

        A new ID counts as a change when adds_count; an ID already there only
        when its expiry is more than FINISHED_DROP_EXPIRY_MIN_EXTENSION_SECONDS
        later (a shorter extension is not kept). Anything folded or dropped,
        or changed True, counts too. With adds_count False the expiries are
        merged keeping the later one of an ID, as restored from the file."""
        updates = getattr(self, "finished_drop_unlocked_updates", None)
        while True:
            state = getattr(self, "finished_drop_state", None)
            # Only these: others may be appended meanwhile, and stay for later.
            taken = list(updates or ())
            record, version = self.__finished_drop_state()
            record = dict(record)
            for pending in taken:
                for drop_id, expires_at in pending.items():
                    if record.get(drop_id, float("-inf")) < expires_at:
                        record[drop_id] = expires_at
            update_changed = changed
            for drop_id, expires_at in expiries.items():
                known = record.get(drop_id)
                if known is None:
                    record[drop_id] = expires_at
                    update_changed = update_changed or adds_count
                elif not adds_count:
                    record[drop_id] = max(known, expires_at)
                elif expires_at > known + FINISHED_DROP_EXPIRY_MIN_EXTENSION_SECONDS:
                    record[drop_id] = expires_at
                    update_changed = True
            now = time.time()
            expired = [
                drop_id for drop_id, expires_at in record.items() if expires_at <= now
            ]
            for drop_id in expired:
                del record[drop_id]
            # The lock is reentrant: a signal handler's save on this thread
            # may have folded and saved meanwhile (see restore_finished_drops).
            # Assigning this record would undo that, so start again from it.
            if getattr(self, "finished_drop_state", None) is not state:
                continue
            if not (update_changed or taken or expired):
                if not adds_count:
                    # Restored from the file, so already in it: no new version.
                    self.finished_drop_state = (record, version)
                return False
            # One assignment, before the folded updates are removed: a signal
            # handler's save between two would see the new record as already
            # saved, or miss the folded updates. Versions only grow, so the
            # new one was never saved with other entries.
            self.finished_drop_state = (record, version + 1)
            for pending in taken:
                # By value, one at a time: a handler's fold may have removed
                # it already, and one with the same entries is folded too.
                try:
                    updates.remove(pending)
                except ValueError:
                    pass
            return True

    @staticmethod
    def __prune_expired_unlocked_updates(updates):
        """Remove the unlocked updates whose entries have all expired, in
        place and without the record lock. Partly expired ones are left
        whole: a save may be reading them, and the reads leave out their
        expired entries anyway (see __finished_drop_entries)."""
        now = time.time()
        for pending in tuple(updates):
            if all(expires_at <= now for expires_at in pending.values()):
                # By value, like a fold: any update equal to it has expired
                # too, and one a fold already removed is simply gone.
                try:
                    updates.remove(pending)
                except ValueError:
                    pass

    def __record_finished_drops(self, expiries):
        """Add finished drops to the record saved across restarts. An ID
        already there takes a new expiry only when it is more than
        FINISHED_DROP_EXPIRY_MIN_EXTENSION_SECONDS later, so a drop stamped
        a year from now each time it is seen doesn't rewrite the file.

        A repeat of a reward group is left out: its "#N" ID is numbered by
        this session and can name another repeat after a restart."""
        expiries = {
            str(drop_id): expires_at
            for drop_id, expires_at in (expiries or {}).items()
            if drop_id not in [None, ""] and not is_repeat_drop_id(drop_id)
        }
        if not expiries:
            return
        lock = self.__finished_drop_record_lock()
        # A claim thread must not wait here for a thread end() interrupted
        # holding the lock: shutdown waits for that claim thread and would
        # save without its drop.
        if lock.acquire(timeout=FINISHED_DROP_RECORD_LOCK_WAIT_SECONDS):
            try:
                changed = self.__update_finished_drop_state(expiries)
            finally:
                lock.release()
        else:
            updates = getattr(self, "finished_drop_unlocked_updates", None)
            if updates is None:
                updates = self.finished_drop_unlocked_updates = []
            # Only the next change made with the lock folds these in, and
            # that can be far off, so the ones that have fully expired are
            # dropped here to keep the list bounded, and an entry already
            # expired is never added. Each goes with one list.remove, which
            # another thread's append or a fold's own removal can't
            # interleave with, and the list stays the same object. A save
            # needn't see an expired entry anywhere, and the version holds
            # the updates themselves, so a read after this one has another
            # version (or the same entries).
            self.__prune_expired_unlocked_updates(updates)
            now = time.time()
            expiries = {
                drop_id: expires_at
                for drop_id, expires_at in expiries.items()
                if expires_at > now
            }
            record, _version = self.__finished_drop_entries()
            changed = any(
                drop_id not in record
                or expires_at
                > record[drop_id] + FINISHED_DROP_EXPIRY_MIN_EXTENSION_SECONDS
                for drop_id, expires_at in expiries.items()
            )
            if changed:
                # Appended, never replaced, so two such changes can't
                # overwrite each other or one made under the lock; every save
                # reads them, and the next change made with the lock folds
                # them in.
                updates.append(expiries)
        # Outside the record lock. The miner's listener only wakes its saver,
        # so callers holding the inventory or claim lock never wait on disk.
        listener = getattr(self, "finished_drops_listener", None)
        if changed and listener is not None:
            try:
                listener()
            except Exception:
                logger.debug(
                    "Unable to schedule the finished Drops save", exc_info=True
                )

    def __restore_finished_drop_repeats(self, repeats, wait):
        """Merge the reward groups' repeat numbers a previous session saved
        (FinishedDropsLoad.repeats) into those this session keeps (see
        __note_repeat_drop_ids). An entry this session already has stays:
        it is newer. False when watch_reward_lock wasn't taken.

        Under watch_reward_lock, like every change of them, so a listing
        storing a record meanwhile loses nothing. Held only for this merge
        in memory. With wait False it is waited for only as long as a
        change waits for the record lock: the miner's save calls this, and
        must not wait on a thread end() interrupted holding it.

        Already in the file, so they make no new version to save, unless
        this session holds entries the file lacks."""
        if not isinstance(repeats, Mapping):
            repeats = {}
        lock = _watch_reward_lock(self)
        if not lock.acquire(
            timeout=-1 if wait else FINISHED_DROP_RECORD_LOCK_WAIT_SECONDS
        ):
            return False
        try:
            current, version = self.__finished_drop_repeat_state()
            now = time.time()
            saved = normalize_finished_drop_repeats(repeats, now)
            merged = normalize_finished_drop_repeats({**saved, **current}, now)
            if merged != dict(current):
                if merged != saved:
                    version += 1
                self.finished_drop_repeat_state = (MappingProxyType(merged), version)
        finally:
            lock.release()
        return True

    def restore_finished_drops(
        self, entries, changed=False, wait=True, evidence=None, repeats=None
    ):
        """Take the finished drops a previous session saved: they count as
        finished in channel checks and category discovery, though Twitch may
        no longer list their campaign. They are not accepted claims, so a
        claim the previous session never got accepted can still be sent.
        The gist-match evidence saved with them (FinishedDropsLoad.evidence)
        is taken too, and so are the reward groups' repeat numbers
        (FinishedDropsLoad.repeats, see __restore_finished_drop_repeats).

        They are already in the file, so they make no new version to save
        unless changed is True (the file also held entries to leave out).
        With wait False the record lock is waited for only as long as a
        change waits for it, and False is returned when it wasn't taken: the
        miner's save calls this, and must not wait on a thread end()
        interrupted holding it."""
        if not isinstance(entries, dict):
            entries = {}
        entries = {
            str(drop_id): expires_at
            for drop_id, expires_at in entries.items()
            if drop_id not in [None, ""] and not is_repeat_drop_id(drop_id)
        }
        # Before the record lock, never under it: that is a leaf. Merged
        # again, to the same entries, when the record lock isn't taken.
        if not self.__restore_finished_drop_repeats(repeats, wait):
            return False
        lock = self.__finished_drop_record_lock()
        if not lock.acquire(
            timeout=-1 if wait else FINISHED_DROP_RECORD_LOCK_WAIT_SECONDS
        ):
            return False
        try:
            self.__merge_finished_drop_evidence(evidence or (), from_file=True)
            self.__update_finished_drop_state(
                entries, adds_count=False, changed=changed
            )
            if entries:
                self.restored_finished_drop_ids = frozenset(
                    getattr(self, "restored_finished_drop_ids", None) or ()
                ) | frozenset(entries)
        finally:
            lock.release()
        return True

    def restore_captured_drops(self, snapshot, now=None):
        """Take the drops a saved daily-report snapshot shows captured as
        finished, and add them to the record saved across restarts, so they
        stay finished once the daily report is turned off.

        A row marked "awaiting_claim" (a stored reward campaign's drop not
        yet claimed, see __reward_row_awaits_claim) is finished for this
        session only, as every captured row was before the record: it is
        not saved, since Twitch can hold its reward until a game account is
        linked, and a drop saved as finished would not be handed back to
        the claim then. A row an older version wrote has no marker and is
        saved as before.

        Their gist-match evidence is saved too (see
        __finished_drop_evidence_of), so it migrates from the daily-report
        state along with the IDs."""
        if not isinstance(snapshot, dict):
            return
        self.__add_finished_drop_evidence(
            self.__finished_drop_evidence_of(snapshot.values()), wait=True
        )
        now = time.time() if now is None else now
        captured = {}
        awaiting_claim = set()
        for payload in snapshot.values():
            if not isinstance(payload, dict) or payload.get("status") != "captured":
                continue
            drop_id = payload.get("drop_id")
            if drop_id in [None, ""] or is_repeat_drop_id(drop_id):
                continue
            if payload.get("awaiting_claim") is True:
                awaiting_claim.add(str(drop_id))
                continue
            recorded_ms = payload.get("x")
            expires_at = self.__finished_drop_expiry(
                self.__parse_twitch_datetime(payload.get("drop_end_at")),
                recorded_at=(
                    recorded_ms / 1000
                    if isinstance(recorded_ms, (int, float))
                    and not isinstance(recorded_ms, bool)
                    else None
                ),
            )
            if expires_at > now:
                captured[str(drop_id)] = max(
                    expires_at, captured.get(str(drop_id), expires_at)
                )
        # A drop with rows under several categories is saved only when none
        # of them awaits its claim.
        captured = {
            drop_id: expires_at
            for drop_id, expires_at in captured.items()
            if drop_id not in awaiting_claim
        }
        if not captured and not awaiting_claim:
            return
        if captured:
            self.__record_finished_drops(captured)
        with self.__finished_drop_record_lock():
            self.restored_finished_drop_ids = (
                frozenset(getattr(self, "restored_finished_drop_ids", None) or ())
                | frozenset(captured)
                | frozenset(awaiting_claim)
            )

    def finished_drops_to_save(self, now=None, with_evidence=False, with_repeats=False):
        """(entries, token) when the record, the gist-match evidence or the
        reward groups' repeat numbers changed since they were last saved,
        without the expired entries; None otherwise. With with_evidence,
        (entries, token, evidence): also the evidence still needed, and with
        with_repeats as well, (entries, token, evidence, repeats): also the
        repeat numbers still needed, for save_finished_drops. The token is
        for finished_drops_saved.

        The token covers the record's version, the evidence's (its version
        and the evidence added without the record lock) and the repeat
        numbers' version, so a save holding an older token never marks
        newer evidence or numbers saved. It is the record's version alone
        until there is evidence or a changed number to save, as before
        #479, and without a changed number, what it was before #353.

        Takes no lock, nor does finished_drops_saved: end() saves as a signal
        handler, possibly on a thread interrupted while holding the record
        lock, and the saver must not wait on that thread either."""
        now = time.time() if now is None else now
        held, evidence_version, pending = self.__finished_drop_evidence_parts()
        repeats, repeats_version = self.__finished_drop_repeat_state()
        record, version = self.__finished_drop_entries()
        if repeats_version:
            token = (version, evidence_version, pending, repeats_version)
        elif evidence_version or pending:
            token = (version, evidence_version, pending)
        else:
            token = version
        if token == getattr(self, "finished_drop_record_saved_version", 0):
            return None
        entries = {
            drop_id: expires_at
            for drop_id, expires_at in record.items()
            if expires_at > now
        }
        if not with_evidence:
            return entries, token
        evidence = normalize_finished_drop_evidence(held.union(*pending), now)
        if not with_repeats:
            return entries, token, evidence
        return entries, token, evidence, normalize_finished_drop_repeats(repeats, now)

    def finished_drops_saved(self, token):
        """The file now holds what finished_drops_to_save returned with this
        token. Not the newest saved: a save interrupted by a signal handler's
        own can finish last, putting an older one back, which the next save
        must replace."""
        self.finished_drop_record_saved_version = token

    def __finished_drop_evidence_state(self):
        # (frozenset of (category, campaign, item_name, drop_end_at) tuples,
        # version), replaced whole with the record lock held, so the evidence
        # and its version are read together without a lock. Absent before the
        # first evidence, and in tests that build Twitch with object.__new__.
        state = getattr(self, "finished_drop_evidence_state", None)
        return state if isinstance(state, tuple) else (frozenset(), 0)

    def __finished_drop_evidence_parts(self):
        """(held, version, pending) without a lock: the held evidence, its
        version, and the evidence added without the record lock, as a tuple
        of the entry tuples each addition appended.

        Pending is read first: a fold assigns the held evidence before it
        removes what it took, so read in this order each entry is in one or
        the other (or both)."""
        pending = tuple(getattr(self, "finished_drop_unlocked_evidence", None) or ())
        held, version = self.__finished_drop_evidence_state()
        return held, version, pending

    def __finished_drop_evidence(self):
        """Every evidence entry held, with those added without the record
        lock: what the gist match reads and the next save writes."""
        held, _version, pending = self.__finished_drop_evidence_parts()
        return held.union(*pending)

    @staticmethod
    def __finished_drop_evidence_of(rows):
        """The gist-match evidence of captured report rows: their category,
        campaign, item name and drop end exactly as the rows hold them, as
        the analytics file gives them to the match when analytics is on.

        Left out like the IDs restore_captured_drops saves: a row awaiting
        its claim (and every row of a drop with one), since Twitch may still
        hold that reward until a game account is linked, and a repeat of a
        reward group, since one repeat earned doesn't finish its reward. A
        row without a usable end can never match, and is left out too. This
        session still matches all of them from memory, or from the analytics
        file (see __captured_drop_history)."""
        captured = []
        awaiting_claim = set()
        for row in rows or ():
            if not isinstance(row, dict) or row.get("status") != "captured":
                continue
            drop_id = row.get("drop_id")
            drop_id = None if drop_id in [None, ""] else str(drop_id)
            if drop_id is not None and is_repeat_drop_id(drop_id):
                continue
            if row.get("awaiting_claim") is True:
                if drop_id is not None:
                    awaiting_claim.add(drop_id)
                continue
            captured.append((drop_id, row))
        entries = set()
        for drop_id, row in captured:
            if drop_id is not None and drop_id in awaiting_claim:
                continue
            entry = finished_drop_evidence_entry(row)
            if entry is not None:
                entries.add(entry)
        return entries

    def __merge_finished_drop_evidence(self, entries, from_file=False):
        """With the record lock held: merge evidence entries, and fold in
        those added without the lock, leaving out the ones no longer needed.
        Returns whether any was added.

        The evidence and its new version are one assignment: a signal
        handler's save reads either the old pair or the new, never new
        evidence under a version already saved. The version is new unless
        nothing was added or folded (pruning alone makes none: a save leaves
        those out anyway), or the merge restored the file's evidence
        (from_file) and holds nothing else: that is already in the file."""
        unlocked = getattr(self, "finished_drop_unlocked_evidence", None)
        while True:
            before = getattr(self, "finished_drop_evidence_state", None)
            # Only these: others may be appended meanwhile, and stay for later.
            taken = list(unlocked or ())
            current, version = self.__finished_drop_evidence_state()
            now = time.time()
            merged = frozenset(
                normalize_finished_drop_evidence(current.union(entries, *taken), now)
            )
            added = bool(merged - current)
            # Reentrant lock: a signal handler's save on this thread may have
            # restored the file's evidence meanwhile; start again from it.
            if getattr(self, "finished_drop_evidence_state", None) is not before:
                continue
            if not added and not taken:
                if merged != current:
                    self.finished_drop_evidence_state = (merged, version)
                return False
            if (
                from_file
                and not taken
                and merged == frozenset(normalize_finished_drop_evidence(entries, now))
            ):
                new_version = version
            else:
                new_version = next(_FINISHED_DROP_EVIDENCE_VERSIONS)
            self.finished_drop_evidence_state = (merged, new_version)
            for pending in taken:
                # By value, one at a time, after the assignment (see
                # __finished_drop_evidence_parts): a handler's fold may have
                # removed it already, and one with the same entries is folded.
                try:
                    unlocked.remove(pending)
                except ValueError:
                    pass
            return added

    def __add_unlocked_finished_drop_evidence(self, entries):
        """Without the record lock, held by a thread end() interrupted: keep
        the new evidence entries where every save reads them (see
        finished_drops_to_save), like the record's unlocked updates, for the
        next merge made with the lock to fold in. Returns whether any was
        new.

        Appended, never replaced, so two additions can't overwrite each
        other or a fold. An addition whose entries no save would write any
        more (ended past the grace) is dropped here, to keep the list
        bounded, with one list.remove, which an append or a fold's own
        removal can't interleave with."""
        unlocked = getattr(self, "finished_drop_unlocked_evidence", None)
        if unlocked is None:
            with _FINISHED_DROP_UNLOCKED_EVIDENCE_CREATE_LOCK:
                unlocked = getattr(self, "finished_drop_unlocked_evidence", None)
                if unlocked is None:
                    unlocked = self.finished_drop_unlocked_evidence = []
        now = time.time()
        for pending in tuple(unlocked):
            if not normalize_finished_drop_evidence(pending, now):
                try:
                    unlocked.remove(pending)
                except ValueError:
                    pass
        new = frozenset(entries) - self.__finished_drop_evidence()
        if not new:
            return False
        unlocked.append(tuple(sorted(new)))
        return True

    def __add_finished_drop_evidence(self, entries, wait=False):
        """Merge evidence entries, saving the new ones. Idempotent: entries
        already held take no lock and make no version. Without wait the
        record lock is waited for only as long as a change waits for it;
        when it isn't taken, the new entries are added without it (see
        __add_unlocked_finished_drop_evidence), so a save made after that,
        end()'s included, still writes them."""
        entries = frozenset(normalize_finished_drop_evidence(entries))
        if not entries or entries <= self.__finished_drop_evidence():
            return False
        lock = self.__finished_drop_record_lock()
        if lock.acquire(timeout=-1 if wait else FINISHED_DROP_RECORD_LOCK_WAIT_SECONDS):
            try:
                added = self.__merge_finished_drop_evidence(entries)
            finally:
                lock.release()
        else:
            added = self.__add_unlocked_finished_drop_evidence(entries)
        # Outside the record lock, like __record_finished_drops.
        listener = getattr(self, "finished_drops_listener", None)
        if added and listener is not None:
            try:
                listener()
            except Exception:
                logger.debug(
                    "Unable to schedule the finished Drops save", exc_info=True
                )
        return added

    def sync_finished_drop_evidence(self, timeout=None):
        """Save the gist-match evidence of the captured rows the drop report
        holds in memory (with analytics on or off), so a gist-only campaign
        this account finished stays finished after a restart (#479).

        The claim path records a drop's ID and stores its report row at
        different moments, so this reconciles rather than hooking either: it
        runs before each gist match, on every main loop pass, at startup,
        before a requested restart saves, and as each worker that claims
        drops finishes (see __sync_finished_drop_evidence_after_work), so a
        claim shutdown waits for is in its final save. It changes nothing (no
        version, no write) once the evidence is held.

        Takes analytics_mutex, waiting at most timeout seconds when given
        (False, nothing taken, when it wasn't had), then, after releasing it,
        the record lock with a timeout; the evidence is kept for the saves
        without it when that times out (a thread end() interrupted holds it).
        Not for end(), nor with either lock held."""
        mutex = getattr(self, "analytics_mutex", None)
        if mutex is None or timeout is None:
            with mutex if mutex is not None else nullcontext():
                entries = self.__captured_finished_drop_evidence()
        elif mutex.acquire(timeout=timeout):
            try:
                entries = self.__captured_finished_drop_evidence()
            finally:
                mutex.release()
        else:
            return False
        return self.__add_finished_drop_evidence(entries)

    def __captured_finished_drop_evidence(self):
        # With analytics_mutex held.
        return self.__finished_drop_evidence_of(
            row
            for row in (getattr(self, "drop_report_state", None) or {}).values()
            if isinstance(row, dict) and row.get("status") == "captured"
        )

    def __sync_finished_drop_evidence_after_work(self):
        """On a worker thread that may have claimed drops, as it finishes a
        claim or a pass: take the evidence of the rows it captured. The main
        loop's sync may have run for the last time already (shutdown waits
        for these workers, then saves without another sync, as end() can't
        take analytics_mutex), so this is what puts them in that save.

        Never on a signal handler (they run on the main thread), and with a
        bounded wait, since shutdown waits for this thread. Never raises."""
        try:
            self.sync_finished_drop_evidence(
                timeout=FINISHED_DROP_EVIDENCE_SYNC_WAIT_SECONDS
            )
        except Exception:
            logger.debug("Unable to update the finished Drops evidence", exc_info=True)

    @staticmethod
    def __campaign_link_from_inventory(campaign):
        # The game-account link state of an inventory dropCampaignsInProgress
        # entry, for claim_drop's campaign_link. "connected" is None when
        # Twitch sent no self edge. The campaign's name and game are not
        # carried: the call sites already pass them as overrides.
        if not isinstance(campaign, dict):
            return None
        self_edge = campaign.get("self")
        connected = (
            self_edge.get("isAccountConnected") if isinstance(self_edge, dict) else None
        )
        return {
            "campaign_id": campaign.get("id"),
            "connected": connected if isinstance(connected, bool) else None,
            "url": campaign.get("accountLinkURL") or None,
            # Raw: the campaign's end, for a refused claim's link warning.
            "ends_at": campaign.get("endAt") or None,
        }

    @staticmethod
    def __link_campaign_id(campaign, campaign_link):
        if isinstance(campaign_link, dict) and campaign_link.get("campaign_id"):
            return str(campaign_link["campaign_id"])
        campaign_id = getattr(campaign, "id", None)
        return str(campaign_id) if campaign_id else None

    def __unlinked_drop_claims_alive(self, now):
        # Age is the backstop for entries the sync pass never reconciles
        # (the inventory stopped loading, say). "seen" is the last sync that
        # listed the drop unclaimed; the retry stamp alone would age out an
        # entry whose claim is skipped for 12h.
        entries = getattr(self, "unlinked_drop_claims", None) or {}
        if not entries:
            return {}
        return {
            instance_id: entry
            for instance_id, entry in entries.items()
            if (now - max(entry["stamp"], entry.get("seen", entry["stamp"])))
            < 2 * UNLINKED_CLAIM_RETRY_SECONDS
        }

    def __reconcile_unlinked_claims(self, campaigns_in_progress):
        # Entries are refreshed only when a claim pass visits the drop. A drop
        # the inventory stopped listing as unclaimed (delivered after the
        # account got linked, claimed on Twitch, or its campaign ended) must
        # not sit in the daily report until it ages out. A drop missing for
        # less than the grace period is kept: forgetting it on a transient
        # short or empty inventory would re-send the claim and re-warn on
        # the next full one.
        if not (getattr(self, "unlinked_drop_claims", None) or {}):
            return
        now = time.monotonic()
        pending_instance_ids = set()
        delivered_instance_ids = set()
        # (campaign id, drop id): a claimed listing of the same drop id under
        # another campaign is not this instance's delivery.
        delivered_campaign_drops = set()
        for campaign in campaigns_in_progress:
            if not isinstance(campaign, dict):
                continue
            campaign_id = str(campaign["id"]) if campaign.get("id") else None
            for drop in campaign.get("timeBasedDrops", []) or []:
                drop_self = drop.get("self") if isinstance(drop, dict) else None
                if not isinstance(drop_self, dict):
                    continue
                instance_id = drop_self.get("dropInstanceID")
                if drop_self.get("isClaimed") is True:
                    if instance_id:
                        delivered_instance_ids.add(instance_id)
                    if campaign_id and drop.get("id"):
                        delivered_campaign_drops.add((campaign_id, str(drop["id"])))
                elif instance_id:
                    pending_instance_ids.add(instance_id)
        with self.__claim_lock():
            alive = self.__unlinked_drop_claims_alive(now)
            self.unlinked_drop_claims = {
                instance_id: (
                    {**entry, "seen": now, "missing_since": None}
                    if instance_id in pending_instance_ids
                    else {
                        **entry,
                        "missing_since": entry.get("missing_since") or now,
                    }
                )
                for instance_id, entry in alive.items()
            }
            for instance_id, entry in list(self.unlinked_drop_claims.items()):
                # A repeatable drop lists its earlier, claimed instance next
                # to the pending one; the pending one is not delivered.
                delivered = instance_id in delivered_instance_ids or (
                    instance_id not in pending_instance_ids
                    and (entry["campaign_id"], entry.get("drop_id"))
                    in delivered_campaign_drops
                )
                if not delivered and (
                    entry["missing_since"] is None
                    or (now - entry["missing_since"])
                    < UNLINKED_CLAIM_MISSING_GRACE_SECONDS
                ):
                    continue
                if not delivered:
                    self.__log_drop_check(
                        f"drop {entry.get('drop_id')} of campaign "
                        f"{entry['campaign_id']} left the inventory; forgetting "
                        "its unlinked claim",
                        level=logging.DEBUG,
                    )
                self.__forget_unlinked_claim(instance_id, entry, delivered)

    def unlinked_drop_report(self):
        """Return the finished Drops Twitch accepted but will not deliver
        until the campaign's game account is linked, grouped by campaign and
        sorted by game and campaign name."""
        by_campaign = {}
        for instance_id, entry in self.__unlinked_drop_claims_alive(
            time.monotonic()
        ).items():
            # Without a campaign id, each drop is its own group rather than
            # all of them merging under one name and URL.
            group = by_campaign.setdefault(
                entry["campaign_id"] or instance_id,
                {
                    "campaign_id": entry["campaign_id"],
                    "campaign": entry["campaign"],
                    "category": entry["category"],
                    "url": entry["url"],
                    # The inventory now reports the account linked; the claim
                    # endpoint has not caught up, so the drop is still waiting.
                    "linked": False,
                    "names": {},
                    "count": 0,
                },
            )
            group["names"][entry["drop"]] = group["names"].get(entry["drop"], 0) + 1
            group["count"] += 1
            if group["url"] is None:
                group["url"] = entry["url"]
            if entry.get("connected") is True:
                group["linked"] = True
        report = []
        for group in by_campaign.values():
            names = group.pop("names")
            group["drops"] = [
                name if times == 1 else f"{name} ×{times}"
                for name, times in sorted(names.items())
            ]
            report.append(group)
        return sorted(
            report,
            key=lambda group: (
                str(group["category"] or ""),
                str(group["campaign"] or ""),
            ),
        )

    def __record_unlinked_claim(
        self,
        drop,
        now,
        campaign=None,
        campaign_link=None,
        campaign_name_override=None,
        category_name_override=None,
    ):
        # Twitch accepted the claim but will not deliver the reward until the
        # campaign's game account is linked, and the inventory keeps listing
        # the drop unclaimed. Not a claim: no Claim log, no DROP_CLAIM, no
        # analytics, and the caller keeps is_claimed False. Warn once per
        # campaign (again after a restart, as a reminder) and back off until
        # the inventory reports the account linked. The campaign is recorded
        # in reward_group_link_warned too, so neither path warns again once
        # this entry ages out or the inventory stops listing the drop; it
        # leaves the set the way a listing's warning does (a newer listing
        # no longer asking for the link, or the campaign's end), or once the
        # reward is delivered (see __forget_unlinked_claim).
        instance_id = drop.drop_instance_id
        self.accepted_drop_claims.pop(instance_id, None)
        campaign_id = self.__link_campaign_id(campaign, campaign_link)
        campaign_name = campaign_name_override or getattr(campaign, "name", None)
        category_name = category_name_override
        if category_name is None and campaign is not None:
            game = campaign.game or {}
            category_name = game.get("displayName") or game.get("name")
        url = campaign_link.get("url") if isinstance(campaign_link, dict) else None
        ends_at = (
            self.__parse_twitch_datetime(campaign_link.get("ends_at"))
            if isinstance(campaign_link, dict)
            and isinstance(campaign_link.get("ends_at"), str)
            else None
        )
        if ends_at is None and campaign_id is not None:
            entity_end = getattr(campaign, "end_at", None)
            if (
                isinstance(entity_end, datetime)
                and str(getattr(campaign, "id", None) or "") == campaign_id
            ):
                ends_at = entity_end
        # Under the same leaf lock as __remember_finished_reward_groups, which
        # also warns about a link: whichever path comes first warns.
        with self.__drop_state_lock("reward_group_finished_lock"):
            alive = self.unlinked_drop_claims
            already_warned = (
                instance_id in alive
                or (
                    campaign_id is not None
                    and any(
                        entry["campaign_id"] == campaign_id for entry in alive.values()
                    )
                )
                or campaign_id
                in (getattr(self, "reward_group_link_warned", None) or ())
            )
            if campaign_id is not None:
                warned = frozenset(
                    getattr(self, "reward_group_link_warned", None) or ()
                )
                if campaign_id not in warned:
                    self.reward_group_link_warned = warned | {campaign_id}
                # Its end, for __prune_ended_reward_groups: a campaign no
                # listing reports leaves the set once it ended.
                claim_ends = dict(
                    getattr(self, "reward_group_claim_warned_ends", None) or {}
                )
                if ends_at is not None or campaign_id not in claim_ends:
                    claim_ends[campaign_id] = ends_at
                self.reward_group_claim_warned_ends = claim_ends
                if ends_at is not None:
                    due = ends_at + timedelta(
                        seconds=self.__reward_group_prune_grace_seconds()
                    )
                    prune_at = getattr(self, "reward_group_prune_at", None)
                    if prune_at is None or due < prune_at:
                        self.reward_group_prune_at = due
            self.unlinked_drop_claims = {
                **alive,
                instance_id: {
                    "stamp": now,
                    "campaign_id": campaign_id,
                    "drop_id": str(drop.id) if getattr(drop, "id", None) else None,
                    "campaign": campaign_name,
                    "category": category_name,
                    "url": url,
                    "drop": str(getattr(drop, "name", None) or "Unknown drop"),
                    "connected": (
                        campaign_link.get("connected")
                        if isinstance(campaign_link, dict)
                        else None
                    ),
                },
            }
        self.__mark_drop_accepted(drop)
        if not already_warned:
            logger.warning(
                f'Can\'t claim Drops from "{campaign_name or "Unknown campaign"}" '
                f"({category_name or 'Unknown game'}): link your game account"
                + (f" at {url}" if url else "")
                + ". Earned Drops stay claimable for a while after linking.",
                extra={"emoji": ":warning:", "event": Events.DROP_LINK_REQUIRED},
            )
        return False

    def __clear_link_warning_after_delivery(self, campaign_id):
        # Called under the claim lock, once no refused claim of the campaign
        # is left. A reward of the campaign went out, so the account got
        # linked: the campaign is warned about again if a later claim or
        # listing needs a link, unless the newest listing of one of its drops
        # still asks for one (that listing's warning stands until a newer one
        # stops asking, see __remember_finished_reward_groups).
        with self.__drop_state_lock("reward_group_finished_lock"):
            warned = frozenset(getattr(self, "reward_group_link_warned", None) or ())
            if campaign_id not in warned:
                return
            listed_waiting = any(
                status[4] == campaign_id
                and status[1] == CLAIMABLE_GROUP_STATUS
                and status[2]
                for status in (
                    getattr(self, "reward_group_latest_status", None) or {}
                ).values()
            )
            if listed_waiting:
                return
            self.reward_group_link_warned = warned - {campaign_id}
            claim_ends = getattr(self, "reward_group_claim_warned_ends", None) or {}
            if campaign_id in claim_ends:
                self.reward_group_claim_warned_ends = {
                    other: ends_at
                    for other, ends_at in claim_ends.items()
                    if other != campaign_id
                }

    def __forget_unlinked_claim(self, instance_id, entry, delivered):
        # Called under the claim lock. The reward is delivered, so the
        # account got linked; or the inventory stopped listing the drop.
        self.unlinked_drop_claims = {
            other_id: other
            for other_id, other in self.unlinked_drop_claims.items()
            if other_id != instance_id
        }
        if not delivered:
            return
        campaign_id = entry["campaign_id"]
        if campaign_id is not None and any(
            other["campaign_id"] == campaign_id
            for other in self.unlinked_drop_claims.values()
        ):
            return
        if campaign_id is not None:
            self.__clear_link_warning_after_delivery(campaign_id)
        # Says what was observed: the inventory does not tell who claimed it.
        logger.info(
            f'Drops from "{entry["campaign"] or "Unknown campaign"}" have been '
            "claimed; no longer waiting on a game account link",
            extra={"emoji": ":link:", "event": Events.DROP_LINK_REQUIRED},
        )

    def claim_drop(
        self,
        drop,
        campaign=None,
        streamer_username=None,
        campaign_name_override=None,
        category_name_override=None,
        campaign_link=None,
        campaign_id_override=None,
        reward_group=False,
        defer_report=False,
    ):
        # Held across the request so a concurrent pass sees the accepted claim
        # instead of claiming and notifying a second time. With defer_report
        # (the quest claim pass), an accepted claim's report rows are written
        # after this returns, by the claim report writer (see
        # __defer_claim_report); otherwise before, under this lock.
        with self.__claim_lock():
            result = self.__claim_drop(
                drop,
                campaign=campaign,
                streamer_username=streamer_username,
                campaign_name_override=campaign_name_override,
                category_name_override=category_name_override,
                campaign_link=campaign_link,
                campaign_id_override=campaign_id_override,
                reward_group=reward_group,
                defer_report=defer_report,
            )
            if getattr(drop, "id", None):
                self.__update_pending_drop_claim(
                    str(drop.id), drop.drop_instance_id, clear=result is True
                )
            return result

    def __claim_drop(
        self,
        drop,
        campaign=None,
        streamer_username=None,
        campaign_name_override=None,
        category_name_override=None,
        campaign_link=None,
        campaign_id_override=None,
        reward_group=False,
        defer_report=False,
    ):
        # A reward group of a reward campaign (a quest): sent by
        # __claim_watch_reward_drop (reward_group=True), or by a sync of a
        # Campaign built from a converted reward campaign, whose
        # reward_categories are never empty. campaign_from_reward_groups
        # keeps only the groups a channel of a category can earn (one
        # limited to channels by ID is left out), of a sitewide quest or of
        # one tied to a game (#563, see __game_tied_quest; which
        # channels count is decided before watching, not here). Either's
        # claim is judged as Twitch's own drops page judges it (see the
        # response checks below), with no game account link asked for.
        reward_group = reward_group is True or bool(
            getattr(campaign, "reward_categories", None)
        )
        if getattr(self, "accepted_drop_claims", None) is None:
            self.accepted_drop_claims = {}
        now = time.monotonic()
        self.unlinked_drop_claims = self.__unlinked_drop_claims_alive(now)
        instance_id = drop.drop_instance_id
        inventory_connected = (
            campaign_link.get("connected") if isinstance(campaign_link, dict) else None
        )
        unlinked = self.unlinked_drop_claims.get(instance_id)
        if unlinked is not None:
            if inventory_connected is True and unlinked.get("connected") is not True:
                # The inventory just started reporting the account as linked:
                # retry now. Only on that edge, because the sync pass runs
                # every minute and a stale flag must not send a claim a
                # minute. Record the flag before sending, so a retry that
                # still fails waits a full interval.
                self.__log_drop_check(
                    f"inventory reports the game account for campaign "
                    f"{unlinked['campaign_id']} linked; retrying claim of drop "
                    f"{drop.id}",
                    level=logging.DEBUG,
                )
                self.unlinked_drop_claims = {
                    **self.unlinked_drop_claims,
                    instance_id: {**unlinked, "stamp": now, "connected": True},
                }
            elif (now - unlinked["stamp"]) < (
                # The inventory says linked but the last claim said not: the
                # claim endpoint can lag the link, so retry like an accepted
                # claim rather than waiting the full unlinked interval.
                ACCEPTED_CLAIM_RETRY_SECONDS
                if inventory_connected is True
                else UNLINKED_CLAIM_RETRY_SECONDS
            ):
                # Repeats on every claim pass while the account stays unlinked.
                self.__log_drop_check(
                    f"skipping claim of drop {drop.id}; the game account for "
                    f"campaign {unlinked['campaign_id']} is not linked",
                    level=logging.DEBUG,
                )
                link_url = (
                    campaign_link.get("url")
                    if isinstance(campaign_link, dict)
                    else None
                )
                if link_url and unlinked.get("url") != link_url:
                    # Recorded from a pass without the inventory's link URL:
                    # the daily report should still carry it.
                    self.unlinked_drop_claims = {
                        **self.unlinked_drop_claims,
                        instance_id: {**unlinked, "url": link_url},
                    }
                self.__mark_drop_accepted(drop, defer_report=defer_report)
                return False
            else:
                # Stamp the retry before sending it, as for accepted claims.
                self.unlinked_drop_claims = {
                    **self.unlinked_drop_claims,
                    instance_id: {**unlinked, "stamp": now},
                }

        def journal_claim(already_claimed):
            # Before the Drops data entry, which can only be written later.
            # Never raises: on the retry paths it runs before the claim
            # request, which must still be sent.  Returns the drop's reward
            # variants, for the Drops data entry ([] when unreadable).
            variants = []
            try:
                try:
                    variants = self.__drop_variant_entries_from_drop(drop)
                except Exception:
                    logger.debug("Unable to read a drop's rewards", exc_info=True)
                    variants = []
                self.__journal_drop_claim(
                    drop,
                    variants,
                    campaign=campaign,
                    campaign_name_override=campaign_name_override,
                    category_name_override=category_name_override,
                    campaign_id=self.__link_campaign_id(campaign, campaign_link)
                    or campaign_id_override,
                    already_claimed=already_claimed,
                )
            except Exception:
                logger.debug("Unable to journal a drop claim", exc_info=True)
            return variants

        def has_unwritten_claim():
            try:
                return bool(
                    getattr(drop, "id", None)
                ) and history_journal.JOURNAL.has_unwritten_claim(
                    f"{drop.drop_instance_id}|{drop.id}"
                )
            except Exception:
                logger.debug("Unable to read History's journal", exc_info=True)
                return False

        accepted_at = self.accepted_drop_claims.get(instance_id)
        accepted_for = getattr(self, "accepted_claim_drop_ids", None)
        if accepted_for is None:
            accepted_for = self.accepted_claim_drop_ids = {}
        if accepted_at is not None and accepted_for.get(instance_id) not in [
            None,
            str(drop.id),
        ]:
            # A repeating reward group is claimed under one ID once per
            # repeat, and each repeat is a different drop: this is a new
            # claim, not a retry of the accepted one.
            accepted_at = None
        if accepted_at is not None:
            # Twitch accepted it in this process.  Writes nothing once
            # History has the claim; a record that could not be written then
            # is written now, whatever this pass does with the claim.
            journal_claim(False)
            if (now - accepted_at) < ACCEPTED_CLAIM_RETRY_SECONDS:
                # Repeats on every claim pass while the inventory lags.
                self.__log_drop_check(
                    f"skipping claim of drop {drop.id}; Twitch already accepted "
                    "it and the inventory has not caught up yet",
                    level=logging.DEBUG,
                )
                self.__mark_drop_accepted(drop, defer_report=defer_report)
                return True
            # Stamp the retry before sending it, so a failed retry also waits
            # a full interval instead of repeating on every pass.
            self.accepted_drop_claims[drop.drop_instance_id] = now
            logger.info(
                f"Retrying claim of {drop}; the inventory still lists it as "
                "unclaimed after Twitch accepted it",
                extra={"emoji": ":package:"},
            )
        elif has_unwritten_claim():
            # Twitch accepted it before, but History's record could not be
            # written then, and the accepted claim is no longer remembered
            # here: written now, whatever this request does.
            journal_claim(False)

        if self.__claims_stopping():
            # The miner stopped while this claim waited for the claim lock:
            # no new request (one already sent is finished by its caller).
            return False
        self.claim_requests_sent = getattr(self, "claim_requests_sent", 0) + 1
        send_claim = self.gql.claim_drop_rewards
        if reward_group:
            # Reads an answer without a status instead of failing it as
            # malformed. A client without it (a test stand-in) sends the
            # claim the strict way.
            send_claim = (
                getattr(self.gql, "claim_reward_group_rewards", None) or send_claim
            )
        try:
            response = send_claim(drop.drop_instance_id)
        except RetryError as error:
            logger.error(f"Unable to claim {drop}: {error}")
            return False
        try:
            if response.errors:
                logger.error(f"Unable to claim {drop}: {response.errors}")
                return False
            status = response.status
            if reward_group and (
                status == "LIMITED"
                or (status is None and getattr(response, "claim_present", None) is True)
            ):
                # Twitch's drops page counts a reward group's claim as
                # accepted when the answer has a payload whose status is
                # LIMITED or missing, as well as ELIGIBLE_FOR_ALL or
                # DROP_INSTANCE_ALREADY_CLAIMED; a null payload is still a
                # failure. Neither says the reward went out earlier, so it
                # is recorded and notified as a fresh claim, like
                # ELIGIBLE_FOR_ALL. A Drop claim answered so stays a failure.
                self.__log_drop_check(
                    f"Twitch answered the claim of drop {drop.id} with "
                    f"{status or 'no status'}; counted as accepted, as for "
                    "any reward group",
                    level=logging.DEBUG,
                )
                status = "ELIGIBLE_FOR_ALL"
            # Checked before the accepted statuses: an unlinked response is
            # accepted by Twitch but delivers nothing, and must not re-stamp
            # the accepted claim or count as one. An already-claimed drop is
            # delivered whatever the flag says. A quest's reward group, of a
            # sitewide quest or of one tied to a game (#563), is accepted
            # whatever its flag says: a sitewide one has no game account to
            # link, and a game-tied one's CODE reward (World Pets, Fallout
            # 76) went from CLAIMABLE to CLAIMED with its tray still saying
            # isAccountConnected false. No ClaimDropRewards answer for a
            # game-tied group has been captured.
            if (
                status == "ELIGIBLE_FOR_ALL"
                and getattr(response, "is_user_account_connected", None) is False
                and not reward_group
            ):
                return self.__record_unlinked_claim(
                    drop,
                    now,
                    campaign=campaign,
                    campaign_link=campaign_link,
                    campaign_name_override=campaign_name_override,
                    category_name_override=category_name_override,
                )
            if status in [
                "ELIGIBLE_FOR_ALL",
                "DROP_INSTANCE_ALREADY_CLAIMED",
            ]:
                # Entries the inventory has stopped listing are no longer
                # refreshed by retries, so prune them once they age out.
                self.accepted_drop_claims = {
                    instance_id: stamp
                    for instance_id, stamp in self.accepted_drop_claims.items()
                    if (now - stamp) < 2 * ACCEPTED_CLAIM_RETRY_SECONDS
                }
                self.accepted_drop_claims[drop.drop_instance_id] = now
                self.accepted_claim_drop_ids = {
                    **{
                        instance_id: drop_id
                        for instance_id, drop_id in accepted_for.items()
                        if instance_id in self.accepted_drop_claims
                    },
                    drop.drop_instance_id: str(drop.id),
                }
                self.__mark_drop_accepted(drop, defer_report=defer_report)
                if accepted_at is not None:
                    return True
                if status == "DROP_INSTANCE_ALREADY_CLAIMED":
                    # Claimed earlier, for example before a restart: that
                    # claim already sent the notification.
                    logger.info(
                        f"Drop already claimed: {drop}",
                        extra={"emoji": ":package:"},
                    )
                else:
                    logger.info(
                        f"Claim {drop}",
                        extra={"emoji": ":package:", "event": Events.DROP_CLAIM},
                    )
                if unlinked is not None:
                    self.__forget_unlinked_claim(instance_id, unlinked, True)
                elif (
                    status == "ELIGIBLE_FOR_ALL"
                    # A reward group's claim accepted with the flag false
                    # doesn't say the account got linked.
                    and getattr(response, "is_user_account_connected", None)
                    is not False
                ):
                    # Delivered with the account linked: a campaign a refused
                    # claim warned about, whose entry is gone, is warned about
                    # again if it needs a link later.
                    linked_campaign_id = (
                        self.__link_campaign_id(campaign, campaign_link)
                        or campaign_id_override
                    )
                    if linked_campaign_id and not any(
                        entry["campaign_id"] == str(linked_campaign_id)
                        for entry in self.unlinked_drop_claims.values()
                    ):
                        self.__clear_link_warning_after_delivery(
                            str(linked_campaign_id)
                        )
                if campaign is not None:
                    remaining_drops = [
                        campaign_drop
                        for campaign_drop in campaign.drops
                        if campaign_drop.dt_match is True
                        and campaign_drop.is_claimed is False
                        and campaign_drop.id != drop.id
                    ]
                    if not remaining_drops:
                        self.__log_drop_check(
                            f"campaign {campaign.id} final drop {drop.id} claimed; "
                            "waiting for inventory completion confirmation"
                        )
                variants = journal_claim(status == "DROP_INSTANCE_ALREADY_CLAIMED")

                def save_claim_rows():
                    # Twitch accepted the claim: the Drops data entries can't
                    # make this report it as failed, and one reward that fails
                    # to save doesn't stop the others.
                    for variant in variants:
                        try:
                            self.__save_drop_claim_analytics(
                                drop,
                                campaign=campaign,
                                streamer_username=streamer_username,
                                campaign_name_override=campaign_name_override,
                                category_name_override=category_name_override,
                                item_name_override=variant.get("name"),
                                benefit_override=variant.get("benefit"),
                                item_art_url_override=variant.get("item_art_url"),
                            )
                        except Exception:
                            logger.debug(
                                "Unable to save a claimed drop to the Drops data",
                                exc_info=True,
                            )

                if defer_report:
                    if variants:
                        # After the rows __mark_drop_accepted queued: written
                        # in that order (see __defer_claim_report).
                        self.__defer_claim_report(save_claim_rows)
                else:
                    save_claim_rows()
                return True
            logger.error(f"Unable to claim {drop}: unexpected status {response.status}")
            return False
        except (AttributeError, TypeError):
            return False

    def claim_all_drops_from_inventory(self):
        inventory = self.__get_inventory()
        if inventory not in [None, {}]:
            if inventory.get("dropCampaignsInProgress") not in [None, {}]:
                for campaign in inventory["dropCampaignsInProgress"]:
                    if not isinstance(campaign, dict):
                        continue
                    progress_game = campaign.get("game") or {}
                    category_name_override = (
                        progress_game.get("displayName")
                        or progress_game.get("name")
                        or "Unknown"
                    )
                    campaign_name_override = campaign.get("name")
                    campaign_drops = []
                    for drop_dict in campaign.get("timeBasedDrops") or []:
                        # Twitch can send a null self (or drop); one such
                        # entry must not abort claiming for every campaign.
                        if not isinstance(drop_dict, dict) or not isinstance(
                            drop_dict.get("self"), dict
                        ):
                            continue
                        drop = Drop(drop_dict)
                        drop.update(drop_dict["self"])
                        campaign_drops.append(drop)
                        # Once the miner stops, nothing more is claimed (a
                        # request already sent still completes); the drops
                        # are still listed, so the checks below stay right.
                        if drop.is_claimable is True and not self.__claims_stopping():
                            sent_before = getattr(self, "claim_requests_sent", 0)
                            drop.is_claimed = self.claim_drop(
                                drop,
                                campaign_name_override=campaign_name_override,
                                category_name_override=category_name_override,
                                campaign_link=self.__campaign_link_from_inventory(
                                    campaign
                                ),
                            )
                            # Pace requests only; a claim skipped by its
                            # backoff sent nothing.
                            if getattr(self, "claim_requests_sent", 0) != sent_before:
                                self.__pause_claims(random.uniform(5, 10))
                    if campaign_drops and all(
                        drop.is_claimed is True for drop in campaign_drops
                    ):
                        campaign_id = campaign.get("id")
                        if campaign_id:
                            self.__log_drop_check(
                                f"campaign {campaign_id} final inventory drop claimed; "
                                "waiting for inventory completion confirmation"
                            )

    def claim_drops_from_event(self, data):
        """Handles a PubSub user-drop-events 'drop-claim' message: a drop just became
        claimable, so sweep the inventory now instead of waiting for the next sync.
        Runs the sweep on a background thread; the websocket thread never blocks."""
        if not isinstance(data, dict):
            return
        logger.debug(f"PubSub drop-claim received: {data}")
        if not data.get("drop_instance_id"):
            return
        self.__start_drop_claim_thread(
            self.__claim_drops_from_event_worker, "Drop claim (PubSub)"
        )

    def __claim_drops_from_event_worker(self):
        # Give the inventory a moment to reflect the new dropInstanceID; a
        # stop ends the wait at once.
        if self.__pause_claims(random.uniform(2, 5)):
            return
        # A running pass may hold an inventory that predates this drop: wait for
        # it to finish, then run our own sweep rather than dropping the event.
        # Waits in short steps, so a stop is noticed while waiting.
        deadline = time.monotonic() + DROP_CLAIM_LOCK_WAIT_SECONDS
        while not self.prompt_claim_pass_lock.acquire(
            timeout=DROP_CLAIM_LOCK_POLL_SECONDS
        ):
            if self.__claims_stopping():
                return
            if time.monotonic() >= deadline:
                logger.warning(
                    "Drop claim after PubSub event timed out waiting for a running "
                    "claim pass"
                )
                return
        try:
            if self.__claims_stopping():
                return
            self.claim_all_drops_from_inventory()
        except Exception:
            logger.error(
                "Claim after PubSub drop-claim event failed; the sync cycle will retry",
                exc_info=True,
            )
        finally:
            self.prompt_claim_pass_lock.release()

    def __claim_completed_drop_promptly(self, drop, campaign):
        # A drop that just reached 100% needs no more watch time, but waiting
        # for the next sync cycle (up to 30 minutes) delays the claim and keeps
        # the campaign in the "watchable" limbo. Claim in the background,
        # debounced so repeated progress saves cannot spam the claim pass.
        if drop.minutes_required <= 0 or drop.drop_instance_id is None:
            return
        now = time.monotonic()
        with self.prompt_claim_lock:
            last = self.prompt_claim_last.get(drop.drop_instance_id)
            if last is not None and (now - last) < PROMPT_CLAIM_DEBOUNCE_SECONDS:
                return
            self.prompt_claim_last[drop.drop_instance_id] = now
            self.prompt_claim_last = {
                instance_id: stamp
                for instance_id, stamp in self.prompt_claim_last.items()
                if (now - stamp) < PROMPT_CLAIM_DEBOUNCE_SECONDS
            }
        if not self.__start_drop_claim_thread(
            self.__run_prompt_claim, f"prompt-claim-{campaign.id}", (drop, campaign)
        ):
            self.__clear_prompt_claim_debounce(drop.drop_instance_id)

    def __clear_prompt_claim_debounce(self, drop_instance_id):
        # The debounce entry is written optimistically, before the claim is
        # known to succeed. The call site (__claim_completed_drop_promptly's
        # caller) is edge-triggered on drop_progress_last_saved, which
        # saturates on the same tick that triggers it, so this can't be
        # re-entered for the same drop - there is no near-term retry through
        # this path either way. Clearing here just avoids leaving an unusable
        # entry behind when lock contention or an exception meant nothing was
        # actually claimed; the real fallback is still the periodic
        # sync_campaigns claim pass, same as before this debounce existed.
        with self.prompt_claim_lock:
            self.prompt_claim_last.pop(drop_instance_id, None)

    def __run_prompt_claim(self, drop, campaign):
        if not self.prompt_claim_pass_lock.acquire(blocking=False):
            logger.info(
                "Prompt claim skipped; an inventory claim pass is already running"
            )
            self.__clear_prompt_claim_debounce(drop.drop_instance_id)
            return
        try:
            if self.__claims_stopping():
                self.__clear_prompt_claim_debounce(drop.drop_instance_id)
                return
            logger.info(
                f"Drop '{drop.name}' of campaign '{campaign.name}' reached 100%; "
                "claiming inventory drops promptly"
            )
            self.claim_all_drops_from_inventory()
        except Exception:
            logger.error(
                "Prompt claim after drop capture failed; the sync cycle will retry",
                exc_info=True,
            )
            self.__clear_prompt_claim_debounce(drop.drop_instance_id)
        finally:
            self.prompt_claim_pass_lock.release()

    def __drop_claim_threads_lock(self):
        # Reentrant: a claim thread's own end takes it, also when the thread
        # ends inside start() (tests run threads synchronously).
        lock = getattr(self, "drop_claim_threads_lock", None)
        if lock is None:
            with _drop_progress_lock_init:
                lock = getattr(self, "drop_claim_threads_lock", None)
                if lock is None:
                    lock = self.drop_claim_threads_lock = RLock()
        return lock

    def __claims_stopping(self):
        """The miner is stopping: no new claim work starts."""

        event = getattr(self, "drop_claim_stop_event", None)
        return getattr(self, "running", True) is False or (
            event is not None and event.is_set()
        )

    def __pause_claims(self, seconds):
        """Wait between claim steps.  Returns True (at once, when a stop ends
        the wait) when the miner is stopping."""

        event = getattr(self, "drop_claim_stop_event", None)
        if event is None:
            # Built without __init__ (tests): nothing can wake the wait.
            time.sleep(seconds)
        else:
            event.wait(seconds)
        return self.__claims_stopping()

    def __start_drop_claim_thread(self, target, name, args=()):
        """Start a claim thread that stop_drop_claim_workers and
        join_drop_claim_workers know of.  Starts none once the miner is
        stopping; returns whether it started one."""

        lock = self.__drop_claim_threads_lock()

        def run():
            try:
                target(*args)
            finally:
                # Still listed, so join_drop_claim_workers waits for this too.
                self.__sync_finished_drop_evidence_after_work()
                with lock:
                    threads.discard(thread)

        with lock:
            # Under the lock that join_drop_claim_workers takes to list the
            # threads: either it sees this one, or this one sees the stop.
            if self.__claims_stopping():
                return False
            thread = Thread(target=run, name=name, daemon=True)
            threads = getattr(self, "drop_claim_threads", None)
            if threads is None:
                threads = self.drop_claim_threads = set()
            threads.add(thread)
            try:
                thread.start()
            except RuntimeError:
                # No thread could be started (a thread limit): nothing to
                # wait for at shutdown; the next claim pass claims the drop.
                threads.discard(thread)
                logger.warning(
                    f"Unable to start the {name} thread; the next claim pass "
                    "will claim the drop",
                    exc_info=True,
                )
                return False
        return True

    def stop_drop_claim_workers(self):
        """Start no more claim threads, and wake those waiting to claim (they
        then end without claiming)."""

        lock = self.__drop_claim_threads_lock()
        with lock:
            event = getattr(self, "drop_claim_stop_event", None)
            if event is None:
                event = self.drop_claim_stop_event = Event()
        event.set()

    def join_drop_claim_workers(self, timeout):
        """Stop the claim threads and wait for them, up to ``timeout`` seconds
        in all; a claim Twitch is answering is finished first.  Returns the
        names of those still running."""

        self.stop_drop_claim_workers()
        lock = self.__drop_claim_threads_lock()
        with lock:
            threads = list(getattr(self, "drop_claim_threads", None) or ())
        deadline = time.monotonic() + timeout
        for thread in threads:
            if thread is not current_thread():
                thread.join(max(0.0, deadline - time.monotonic()))
        return [thread.name for thread in threads if thread.is_alive()]

    def __drop_state_lock(self, name):
        lock = getattr(self, name, None)
        if lock is None:
            # Websocket, inventory and claim workers can all be first to arrive.
            with _drop_progress_lock_init:
                lock = getattr(self, name, None)
                if lock is None:
                    lock = Lock()
                    setattr(self, name, lock)
        return lock

    @staticmethod
    def __valid_drop_minutes(value, positive=False):
        return (
            isinstance(value, int)
            and not isinstance(value, bool)
            and value >= (1 if positive else 0)
        )

    def record_drop_progress_event(self, data):
        """Keep the newest valid PubSub progress without raising into the socket."""
        try:
            if not isinstance(data, dict):
                return
            drop_id = data.get("drop_id")
            minutes = data.get("current_progress_min")
            if not isinstance(drop_id, str) or not drop_id.strip():
                return
            if not self.__valid_drop_minutes(minutes):
                return
            required = data.get("required_progress_min")
            if not self.__valid_drop_minutes(required, positive=True):
                required = None
            now = time.monotonic()
            with self.__drop_state_lock("drop_progress_events_lock"):
                events = {
                    key: event
                    for key, event in getattr(self, "drop_progress_events", {}).items()
                    if now - event[4] <= 10 * 60
                }
                previous = events.get(drop_id)
                if (
                    previous is not None
                    and now - previous[4] <= DROP_PROGRESS_EVENT_REORDER_SECONDS
                    and previous[1] > minutes
                ):
                    # An older message delivered late: keep the newer minutes.
                    minutes = previous[1]
                    required = required or previous[2]
                events[drop_id] = (
                    drop_id,
                    minutes,
                    required,
                    data.get("channel_id"),
                    now,
                )
                self.drop_progress_events = events
        except Exception:
            # Invalid external payloads must never stop the websocket thread.
            return

    def __recent_drop_progress_events(self, now, previous_step):
        cutoff = min(previous_step, now - 90)
        with self.__drop_state_lock("drop_progress_events_lock"):
            return [
                event
                for event in getattr(self, "drop_progress_events", {}).values()
                if event[4] >= cutoff
            ]

    def __pending_drop_claims_alive(self, now):
        # Caller holds the pending-claims lock; publish new containers only.
        accepted = getattr(self, "accepted_drop_ids", ()) or ()
        self.drop_complete_last_full = {
            drop_id: stamp
            for drop_id, stamp in getattr(self, "drop_complete_last_full", {}).items()
            if now - stamp <= 24 * 60 * 60
        }
        pending = {}
        for drop_id, entry in getattr(self, "drop_claims_pending", {}).items():
            if now - entry["since"] > 24 * 60 * 60:
                self.__log_drop_check(
                    f"expired pending claim for drop {drop_id}", level=logging.DEBUG
                )
            elif drop_id not in accepted:
                pending[drop_id] = entry
        return pending

    def __publish_pending_drop_claims(self, pending):
        # Caller holds the pending lock. Claim workers enqueue invalidations;
        # only the sync thread writes the light notification history itself.
        cleared = getattr(self, "drop_claims_pending", {}).keys() - pending.keys()
        self.drop_light_applied_clear_ids = (
            getattr(self, "drop_light_applied_clear_ids", frozenset()) | cleared
        )
        self.drop_claims_pending = pending

    def __prune_light_drop_minutes(self, now):
        with self.__drop_state_lock("drop_claims_pending_lock"):
            cleared = getattr(self, "drop_light_applied_clear_ids", frozenset())
            self.drop_light_applied_clear_ids = frozenset()
        # Values are (highest applied minutes, last report monotonic time).
        self.drop_light_applied_minutes = {
            drop_id: record
            for drop_id, record in getattr(
                self, "drop_light_applied_minutes", {}
            ).items()
            if drop_id not in cleared and now - record[1] <= 24 * 60 * 60
        }

    def __update_pending_drop_claim(self, drop_id, instance_id=None, clear=False):
        now = time.monotonic()
        with self.__drop_state_lock("drop_claims_pending_lock"):
            pending = self.__pending_drop_claims_alive(now)
            if clear or drop_id in (getattr(self, "accepted_drop_ids", ()) or ()):
                pending.pop(drop_id, None)
            else:
                old = pending.get(drop_id, {})
                # Each write gets a new generation so a full pass can tell an
                # entry written while its Inventory request was in flight.
                generation = getattr(self, "drop_claims_pending_generation", 0) + 1
                self.drop_claims_pending_generation = generation
                pending[drop_id] = {
                    "instance_id": old.get("instance_id") or instance_id,
                    "since": old.get("since", now),
                    "last_full": old.get(
                        "last_full",
                        getattr(self, "drop_complete_last_full", {}).get(drop_id),
                    ),
                    "generation": generation,
                }
            self.__publish_pending_drop_claims(pending)

    def __pending_drop_claims_generation(self):
        with self.__drop_state_lock("drop_claims_pending_lock"):
            return getattr(self, "drop_claims_pending_generation", 0)

    def __reconcile_pending_drop_claims(
        self, campaigns_in_progress, read_generation=None
    ):
        """Clear pending entries this inventory shows as claimed or gone.

        read_generation is the tracker generation captured before the
        Inventory request was sent. An entry written after it (for example
        a PubSub claim worker's failed claim, recorded from a newer read)
        is newer than this response and is kept whatever the response says.

        An entry that holds a claim ID survives reads that do not list its
        drop for DROP_PENDING_CLAIM_MISSING_GRACE_SECONDS, so one short or
        partial reply cannot stop the claim retries.
        """
        now = time.monotonic()
        listed = {}
        for campaign in campaigns_in_progress:
            if not isinstance(campaign, dict):
                continue
            for drop in campaign.get("timeBasedDrops", []) or []:
                if isinstance(drop, dict) and drop.get("id"):
                    listed[str(drop["id"])] = drop
        claimed_ids = {
            drop_id
            for drop_id, drop in listed.items()
            if isinstance(drop.get("self"), dict)
            and drop["self"].get("isClaimed") is True
        }
        with self.__drop_state_lock("drop_claims_pending_lock"):
            accepted = getattr(self, "accepted_drop_ids", ()) or ()
            pending = {}
            for drop_id, entry in self.__pending_drop_claims_alive(now).items():
                newer = (
                    read_generation is not None
                    and entry.get("generation", 0) > read_generation
                )
                if newer:
                    pending[drop_id] = entry
                elif drop_id in listed:
                    if drop_id not in claimed_ids:
                        pending[drop_id] = {**entry, "missing_since": None}
                elif entry.get("instance_id"):
                    missing_since = entry.get("missing_since")
                    if missing_since is None:
                        missing_since = now
                    if now - missing_since < DROP_PENDING_CLAIM_MISSING_GRACE_SECONDS:
                        pending[drop_id] = {**entry, "missing_since": missing_since}
            for drop_id, drop in listed.items():
                edge = drop.get("self") or {}
                if not isinstance(edge, dict):
                    continue
                current = edge.get("currentMinutesWatched")
                required = drop.get("requiredMinutesWatched")
                if (
                    drop_id not in accepted
                    and edge.get("isClaimed") is not True
                    and not edge.get("dropInstanceID")
                    and self.__valid_drop_minutes(current)
                    and self.__valid_drop_minutes(required, positive=True)
                    and current >= required
                    and drop_id not in pending
                ):
                    stamps = getattr(self, "drop_complete_last_full", {})
                    stamp = stamps.get(drop_id, now)
                    self.drop_complete_last_full = {**stamps, drop_id: stamp}
                    pending[drop_id] = {
                        "instance_id": None,
                        "since": now,
                        "last_full": stamp,
                        # Seeded from this read, so a later read may clear it.
                        "generation": read_generation or 0,
                    }
            self.__publish_pending_drop_claims(pending)

    def __pending_drop_progress_reason(self, campaigns, now):
        with self.__drop_state_lock("drop_claims_pending_lock"):
            pending = self.__pending_drop_claims_alive(now)
            self.__publish_pending_drop_claims(pending)
            if any(entry["instance_id"] for entry in pending.values()):
                return "pending_claim"
            claimable = [
                str(drop.id)
                for campaign in campaigns
                for drop in campaign.drops
                if drop.is_claimable is True
            ]
            # Read once, and only when a drop is claimable: it is built
            # from several sets.
            if claimable and not self.__finished_drop_ids().issuperset(claimable):
                return "pending_claim"
            if any(
                entry["last_full"] is None
                or now - entry["last_full"] >= PROMPT_CLAIM_DEBOUNCE_SECONDS
                for entry in pending.values()
            ):
                return "drop_complete"
        return None

    def __mark_pending_drop_full_pass(self, now):
        with self.__drop_state_lock("drop_claims_pending_lock"):
            pending = self.__pending_drop_claims_alive(now)
            stamps = dict(getattr(self, "drop_complete_last_full", {}))
            for drop_id, entry in pending.items():
                last_full = entry["last_full"]
                if not entry["instance_id"] and (
                    last_full is None
                    or now - last_full >= PROMPT_CLAIM_DEBOUNCE_SECONDS
                ):
                    stamps[drop_id] = now
                    pending[drop_id] = {**entry, "last_full": now}
            self.drop_complete_last_full = stamps
            self.__publish_pending_drop_claims(pending)

    def __drop_progress_escalation_due(self, reason, drop_id, now):
        attempts = getattr(self, "drop_progress_escalations", {})
        key = (reason, drop_id)
        last = attempts.get(key)
        if last is not None and now - last < DROP_FULL_INVENTORY_SYNC_SECONDS:
            return False
        self.drop_progress_escalations = {
            **{
                key: stamp
                for key, stamp in attempts.items()
                if now - stamp < DROP_FULL_INVENTORY_SYNC_SECONDS
            },
            key: now,
        }
        return True

    def __patch_light_drop_progress(
        self, updates, refresh_timestamp=True, cache_only=None
    ):
        """Serialize the entire cache read/build/publish with inventory writers.

        updates maps IDs to (minutes, required, locked). Return IDs whose
        eligibility needs a full inventory rebuild, leaving their caches alone.
        cache_only maps IDs with no local Drop to their reported minutes; those
        only update tuples the inventory already cached, using the cached
        requirement, and never add cache membership or escalate.
        """
        with self.__drop_state_lock("drop_inventory_cache_lock"):
            progress = getattr(self, "drop_inventory_progress", {}) or {}
            minutes = getattr(self, "drop_inventory_minutes_by_drop_id", {}) or {}
            cached_rows = {row[2]: row for rows in progress.values() for row in rows}
            eligibility_changed = {
                drop_id
                for drop_id, (current, required, locked) in updates.items()
                if locked or (current < required and drop_id not in cached_rows)
            }
            finished_ids = self.__finished_drop_ids()
            patches = {
                drop_id: (current, required)
                for drop_id, (current, required, _) in updates.items()
                if drop_id not in eligibility_changed and drop_id not in finished_ids
            }
            for drop_id, current in (cache_only or {}).items():
                if drop_id in cached_rows and drop_id not in finished_ids:
                    patches.setdefault(drop_id, (current, cached_rows[drop_id][5]))
            # A light report can be older than minutes another thread's
            # inventory read just published; never move the caches backwards.
            patches = {
                drop_id: (
                    max(
                        current,
                        (
                            cached_rows[drop_id][4]
                            if drop_id in cached_rows
                            else minutes.get(drop_id, current)
                        ),
                    ),
                    required,
                )
                for drop_id, (current, required) in patches.items()
            }
            patched_progress = {
                game: tuple(
                    (
                        (*row[:4], patches[row[2]][0], *row[5:])
                        if row[2] in patches
                        else row
                    )
                    for row in rows
                    if row[2] not in patches or patches[row[2]][0] < row[5]
                )
                for game, rows in progress.items()
            }
            # Like a full rebuild, a game with no incomplete drop has no key:
            # readers treat a present key as "this game has progress".
            # Finished and accepted drops never stay in a publication this
            # pass marks fresh, whichever writer put them there.
            patched_progress = {
                game: tuple(row for row in rows if row[2] not in finished_ids)
                for game, rows in patched_progress.items()
            }
            self.drop_inventory_progress = {
                game: rows for game, rows in patched_progress.items() if rows
            }
            self.drop_inventory_minutes_by_drop_id = {
                drop_id: patches[drop_id][0] if drop_id in patches else current
                for drop_id, current in minutes.items()
                if drop_id not in finished_ids
                and (
                    drop_id not in patches or patches[drop_id][0] < patches[drop_id][1]
                )
            }
            patched_at = time.monotonic()
            self.drop_light_patched = {
                **{
                    drop_id: record
                    for drop_id, record in (
                        getattr(self, "drop_light_patched", None) or {}
                    ).items()
                    if patched_at - record[1] <= DROP_LIGHT_PATCH_MEMORY_SECONDS
                    and drop_id not in finished_ids
                },
                **{
                    drop_id: (current, patched_at)
                    for drop_id, (current, _) in patches.items()
                },
            }
            if refresh_timestamp:
                self.drop_inventory_progress_updated_at = time.time()
        return eligibility_changed

    @staticmethod
    def __session_channel(streamers, session):
        """The channel a drop session credits: the miner's streamer with
        the session's channel id, else the session's channel login, else
        None."""

        channel_id = getattr(session, "channel_id", None)
        if channel_id:
            for streamer in list(streamers):
                if getattr(streamer, "channel_id", None) == channel_id:
                    return streamer
        login = getattr(session, "channel_login", None)
        if isinstance(login, str) and login.strip():
            return login
        return None

    def __light_drop_progress(self, campaigns, streamers, events, now):
        reports = [(event[0], event[1], event[2]) for event in events]
        request_failed = False
        disabled_until = getattr(self, "drop_session_disabled_until", 0)
        if disabled_until and now >= disabled_until:
            self.drop_session_disabled_until = 0
            self.drop_session_failures = 0
        covered_channels = tuple(event[3] for event in events if event[3])
        # One stable snapshot; a PubSub event covers only its own channel.
        watched = [
            streamer
            for streamer in list(streamers)
            if streamer.is_online
            and streamer.is_watching
            and streamer.channel_id
            and streamer.channel_id not in covered_channels
        ]
        if watched and now < disabled_until:
            request_failed = True
        else:
            sent_request = False
            try:
                for streamer in watched:
                    if streamer not in streamers:
                        continue
                    sent_request = True
                    session = self.gql.get_drop_current_session(streamer.channel_id)
                    if session.errors:
                        raise ValueError("current drop session returned errors")
                    if session.has_session:
                        # The channel credited with the drop, for History:
                        # the one the session names.  The session is the
                        # account's, so it can name a channel other than
                        # the one asked about (and a reply without one
                        # names none).
                        credited = self.__session_channel(streamers, session)
                        if credited is not None:
                            history_journal.JOURNAL.note_drop_channel(
                                credited, session.drop_id
                            )
                        reports.append(
                            (
                                session.drop_id,
                                session.current_minutes_watched,
                                session.required_minutes_watched,
                            )
                        )
            except (GQLError, ValueError, TypeError, KeyError, AttributeError):
                failures = getattr(self, "drop_session_failures", 0) + 1
                self.drop_session_failures = failures
                if failures >= 3:
                    self.drop_session_disabled_until = (
                        now + DROP_SESSION_BREAKER_SECONDS
                    )
                    logger.warning(
                        "Drop session progress is unavailable; falling back to full "
                        "inventory reads for 60 minutes",
                        extra={"emoji": ":warning:"},
                    )
                request_failed = True
            if sent_request and not request_failed:
                self.drop_session_failures = 0

        self.__prune_light_drop_minutes(now)
        applied_minutes = dict(getattr(self, "drop_light_applied_minutes", {}))
        drops_by_id = {}
        campaign_end_by_drop_id = {}
        for campaign in campaigns:
            for drop in campaign.drops:
                drop.is_printable = False
                drops_by_id.setdefault(drop.id, []).append(drop)
                campaign_end_by_drop_id[drop.id] = getattr(campaign, "end_at", None)
        finished_ids = self.__finished_drop_ids()
        # A stored reward campaign's drops are saved from its record, once
        # claimed or accepted (see __finished_reward_drops): fully watched,
        # the reward can still wait for a game account link.
        reward_drop_ids = self.__stored_reward_drop_ids()
        # One report per drop per pass, keeping the highest valid minutes: a
        # PubSub event and a session reply for the same drop would otherwise
        # set and then clear a milestone's is_printable within one pass.
        combined = {}
        for drop_id, current, required in reports:
            if not isinstance(drop_id, str) or not drop_id.strip():
                continue
            if not self.__valid_drop_minutes(current) or drop_id in finished_ids:
                continue
            if not self.__valid_drop_minutes(required, positive=True):
                required = None
            previous = combined.get(drop_id)
            if previous is not None:
                current = max(current, previous[0])
                required = required or previous[1]
            combined[drop_id] = (current, required)
        updates = {}
        cache_only = {}
        reason = None
        for drop_id, (current, required) in combined.items():
            drops = drops_by_id.get(drop_id, [])
            if not drops:
                # No local Drop, but the inventory may still cache this drop;
                # keep its minutes moving so the stall check stays honest.
                cache_only[drop_id] = current
                if required is not None and current >= required:
                    self.__update_pending_drop_claim(drop_id)
                    # Its progress row says its preconditions were met and no
                    # subscription is missing; its campaign's end is unknown.
                    # Its requirement must be met too, should it be higher.
                    cached_required = self.__cached_inventory_requirement(drop_id)
                    if (
                        cached_required is not None
                        and current >= cached_required
                        and drop_id not in reward_drop_ids
                    ):
                        self.__record_finished_drops(
                            {drop_id: self.__finished_drop_expiry(None)}
                        )
                if self.__drop_progress_escalation_due("unknown_drop", drop_id, now):
                    reason = "unknown_drop"
                continue
            previous_applied = applied_minutes.get(drop_id, (-1, now))[0]
            applied = False
            for drop in drops:
                if current < drop.current_minutes_watched:
                    continue
                drop.update_minutes(current)
                if current <= previous_applied:
                    drop.is_printable = False
                applied = True
                if current >= drop.minutes_required and drop.minutes_required > 0:
                    self.__update_pending_drop_claim(drop_id, drop.drop_instance_id)
                    # Finished as the report counts it captured: an Inventory
                    # read after this pass can still lag behind it, and the
                    # miner can stop before one catches up (#473).
                    # By the session's and the last Inventory's requirements
                    # too, should either be higher (campaign details don't
                    # update it): a saved drop stays finished after a restart.
                    # Only while that Inventory lists it in progress: one that
                    # left it out for unmet preconditions or a missing
                    # subscription is recorded once an Inventory read says so.
                    cached_required = self.__cached_inventory_requirement(drop_id)
                    if (
                        current >= (required or 0)
                        and cached_required is not None
                        and current >= cached_required
                        and drop.has_preconditions_met is not False
                        and drop.needs_subscription() is False
                        and drop_id not in reward_drop_ids
                    ):
                        self.__record_finished_drops(
                            {
                                str(drop_id): self.__finished_drop_expiry(
                                    getattr(drop, "end_at", None),
                                    campaign_end_by_drop_id.get(drop_id),
                                )
                            }
                        )
                previous = updates.get(drop_id, (current, 0, False))
                updates[drop_id] = (
                    current,
                    max(drop.minutes_required, previous[1]),
                    drop.has_preconditions_met is False or previous[2],
                )
            if applied:
                applied_minutes[drop_id] = (max(current, previous_applied), now)
        self.drop_light_applied_minutes = applied_minutes
        eligibility_changed = self.__patch_light_drop_progress(
            updates, refresh_timestamp=not request_failed, cache_only=cache_only
        )
        for drop_id in eligibility_changed:
            if self.__drop_progress_escalation_due("eligibility_changed", drop_id, now):
                reason = reason or "eligibility_changed"
        if request_failed:
            return "light_unavailable"
        return reason or self.__pending_drop_progress_reason(campaigns, now)

    def __stored_reward_drop_ids(self):
        # Read without the watch-reward lock, as the inventory sync reads the
        # records: only the drop IDs are read, which a stored record never
        # changes in place.
        return frozenset(
            str(drop.get("id"))
            for campaign in list(self.__watch_reward_campaigns().values())
            for drop in campaign.get("timeBasedDrops") or []
            if isinstance(drop, dict) and drop.get("id") not in [None, ""]
        )

    def __cached_inventory_requirement(self, drop_id):
        """The highest minutes the last Inventory read required for this
        drop, or None when it didn't list it in progress: watchable, its
        preconditions met and no subscription missing."""
        required = [
            row[5]
            for rows in (getattr(self, "drop_inventory_progress", None) or {}).values()
            for row in rows
            if row[2] == drop_id
        ]
        return max(required) if required else None

    def __sync_drop_progress(
        self, campaigns, streamers, campaign_refresh, last_full_success, previous_step
    ):
        now = time.monotonic()
        reason = None
        if campaign_refresh:
            reason = "campaign_refresh"
        elif not getattr(self, "drop_full_inventory_loaded", False):
            reason = "full_retry"
        else:
            reason = self.__pending_drop_progress_reason(campaigns, now)
            if reason is None and (
                last_full_success is None
                or now - last_full_success >= DROP_FULL_INVENTORY_SYNC_SECONDS
            ):
                reason = "interval"
        if reason is None:
            events = self.__recent_drop_progress_events(now, previous_step)
            reason = self.__light_drop_progress(campaigns, streamers, events, now)
        if reason is not None:
            self.__log_drop_check(
                f"sync cycle: full inventory pass (reason={reason})",
                level=logging.DEBUG,
            )
            self.drop_full_inventory_loaded = False
            # Preserve the attempt even when reconciliation clears the entry.
            self.__mark_pending_drop_full_pass(now)
            campaigns = self.__sync_campaigns(campaigns)
            self.__mark_pending_drop_full_pass(now)
            self.__prune_light_drop_minutes(now)
            if getattr(self, "drop_full_inventory_loaded", False):
                last_full_success = time.monotonic()
        else:
            self.__remove_ineligible_badge_drops(campaigns)
        return campaigns, last_full_success, now

    def __without_unclaimable_finished_drops(self, campaigns):
        """`campaigns` without the drops a channel's progress listing reports
        finished (see __remember_finished_reward_groups) that Twitch has
        issued no drop instance for, and without a campaign left with none.

        Their entities come from campaign details that carry no progress,
        and an inventory that never lists them never updates them, so they
        read as unwatched: a configured or followed streamer, whose Drops
        eligibility is read from these entities, would keep the Drops slot.
        A drop with an instance is kept for the claim. A campaign that loses
        a drop comes back as a copy holding the same Drop entities, so
        progress synced into the sync's own campaigns shows in it too, and
        the next pass, which starts from those again, puts back a drop that
        no longer counts finished."""
        finished = self.__reward_group_finished_ids()
        if not finished:
            return campaigns
        kept_campaigns = []
        for campaign in campaigns:
            kept = [
                drop
                for drop in campaign.drops
                if str(drop.id) not in finished or drop.drop_instance_id is not None
            ]
            if not kept:
                continue
            if len(kept) != len(campaign.drops):
                campaign = copy.copy(campaign)
                campaign.drops = kept
            kept_campaigns.append(campaign)
        return kept_campaigns

    def __stopped_watching_reason(self, listed_campaigns, previous_campaigns=()):
        """Why a channel watched for Drops has none left to watch, for the
        status line. `listed_campaigns` are its campaigns before
        __without_unclaimable_finished_drops: a drop that filter took out
        while a channel listing says it waits for a game account link was
        not captured, and the DROP_LINK_REQUIRED warning says so.
        `previous_campaigns` are those the channel was watched for: a quest
        drop among them on a lane no longer selected was not captured either
        (see __campaign_for_stream)."""
        selections = getattr(self, "reward_track_selections", None)
        if any(
            campaign.without_unselected_lanes(selections).drops != campaign.drops
            for campaign in previous_campaigns
            if getattr(campaign, "reward_categories", None)
            and callable(getattr(campaign, "without_unselected_lanes", None))
        ):
            return "the lane it was watched for is no longer the one selected on Twitch"
        latest = getattr(self, "reward_group_latest_status", None) or {}
        waiting = {
            drop_id
            for drop_id, entry in list(latest.items())
            if entry[1] == CLAIMABLE_GROUP_STATUS and entry[2]
        }
        if waiting and any(
            str(drop.id) in waiting
            for campaign in listed_campaigns or []
            for drop in campaign.drops
        ):
            return "no drops are left to watch (some wait for a game account link)"
        return "all drops were captured"

    @staticmethod
    def __running_campaign_entity(details):
        """The entity the campaign sync keeps for a campaign's details: None
        unless the campaign is running, else the campaign with the drops
        that are inside their own dates. A campaign with no such drop comes
        back without drops, for the caller to leave out."""
        campaign = Campaign(details)
        if campaign.dt_match is not True:
            return None
        # Remove all the drops already claimed or with dt not matching
        campaign.clear_drops()
        return campaign

    def __add_opened_watch_reward_drops(self, campaigns, refreshed_ids):
        """Between two refreshes of the campaigns, add what the stored
        records of the watch-earned reward campaigns have for the sync to
        watch that `campaigns` lacks, and return the campaigns.

        A refresh leaves out a drop that is outside its dates, and a
        campaign with no drop inside them: a repeat waiting for its window
        to open, once the one before it is claimed. The sync between two
        refreshes only updates the drops a campaign has. A repeat whose
        window has opened would then go unwatched until the next refresh, up
        to 15 minutes away, on a channel with nothing else to earn (#371).

        Nothing is asked of Twitch. The record is what a refresh builds a
        reward campaign from, and what the sync reads its progress from, so
        a drop added here is the one a refresh made now would hold after
        its sync: built by the same step and updated the same way.

        Only added to: a drop that is over or claimed is taken out by the
        sync, and a campaign by the next refresh. (With a repeat added, the
        campaign loses a drop the record no longer has, which is the repeat
        before it.) And only for the campaigns a refresh would take without
        asking: those the last one took (`refreshed_ids`) and those a
        channel has listed. A campaign that is over, or that Twitch's
        account-wide listing named as closed, is left as the last refresh
        had it."""
        try:
            return self.__with_opened_watch_reward_drops(campaigns, refreshed_ids)
        except Exception as error:
            # The campaigns are every Drop's: they are synced as they were.
            self.__log_drop_check(
                f"unable to add the reward campaign repeats that opened: {error}",
                level=logging.DEBUG,
            )
            return campaigns

    def __with_opened_watch_reward_drops(self, campaigns, refreshed_ids):
        watch_rewards = self.__watch_reward_campaigns()
        if not watch_rewards:
            return campaigns
        advertised = getattr(self, "advertised_drop_campaigns", None) or {}
        # Each record whole, as a refresh takes it; a stream then gets its
        # own category's part (see __campaign_for_stream). Copied under the
        # lock the records are stored under, and worked on outside it.
        with _watch_reward_lock(self):
            records = {
                campaign_id: copy.deepcopy(stored)
                for campaign_id, stored in watch_rewards.items()
            }
        result = list(campaigns)
        held = {str(campaign.id): index for index, campaign in enumerate(result)}
        for campaign_id, details in records.items():
            listed = advertised.get(campaign_id)
            if campaign_id not in refreshed_ids and not (
                isinstance(listed, dict)
                and self.__is_open_drop_campaign(listed) is True
            ):
                continue
            if self.__is_open_drop_campaign(
                details
            ) is not True or self.__quest_named_closed(campaign_id):
                continue
            entity = self.__running_campaign_entity(details)
            if entity is None:
                continue
            # What the sync after a refresh makes of it: the record's own
            # progress, and a claimed drop taken out. Its claims are sent
            # from the record, not from here.
            entity.sync_drops(details["timeBasedDrops"], _reward_claim_already_sent)
            entity.clear_drops()
            entity.in_inventory = True
            index = held.get(campaign_id)
            current = result[index] if index is not None else None
            if current is not None and not getattr(current, "reward_categories", None):
                # Built before the record was stored, from Twitch's details
                # of the campaign as a Drop campaign, which no stream is
                # matched to. A refresh puts the record's in its place.
                current = None
            known = set() if current is None else {drop.id for drop in current.drops}
            # One on a lane not selected now isn't watched for (see
            # __campaign_for_stream): added once its lane is, on that pass.
            lanes = entity.without_unselected_lanes(
                getattr(self, "reward_track_selections", None)
            )
            opened = [
                drop
                for drop in lanes.drops
                if drop.id not in known
                # The sync takes a badge the account has out again.
                and self.__drop_badge_skip_reason(entity, drop) is None
            ]
            if not opened:
                continue
            if current is None:
                entity.drops = opened
                if index is None:
                    held[campaign_id] = len(result)
                    result.append(entity)
                else:
                    result[index] = entity
            else:
                # In the record's order, as a refresh would hold them. The
                # drops the campaign has stay the objects they are: the
                # streams' views share them, with their progress. Except
                # one the record no longer has: it holds one drop for a
                # group, so the repeat added takes the place of the one
                # before it, which the campaign may still hold.
                order = {
                    drop["id"]: position
                    for position, drop in enumerate(details["timeBasedDrops"])
                }
                current.reward_categories = entity.reward_categories
                current.reward_drop_category_ids = entity.reward_drop_category_ids
                current.reward_drop_report_categories = (
                    entity.reward_drop_report_categories
                )
                current.drops = sorted(
                    [drop for drop in current.drops if drop.id in order] + opened,
                    key=lambda drop: order[drop.id],
                )
            self.__log_drop_check(
                f"reward campaign {campaign_id}: watching for "
                + ", ".join(sorted(drop.name for drop in opened))
                + " from this sync on; opened since the campaigns were refreshed",
                level=logging.DEBUG,
            )
        return result

    def sync_campaigns(self, streamers, chunk_size=3):
        """The campaign sync and inventory claim thread."""
        try:
            self.__sync_campaigns_loop(streamers, chunk_size)
        finally:
            # A claim of its last pass, which shutdown waits for, is in
            # shutdown's final save (see sync_finished_drop_evidence).
            self.__sync_finished_drop_evidence_after_work()

    def __sync_campaigns_loop(self, streamers, chunk_size):
        # Full dashboard refresh every 15 minutes. A failed refresh keeps the
        # previous campaigns and is retried after CAMPAIGNS_RETRY_SECONDS
        # rather than blanking every stream's campaigns until the next slot.
        CAMPAIGNS_REFRESH_SECONDS = 15 * 60
        CAMPAIGNS_RETRY_SECONDS = 5 * 60
        next_campaigns_refresh = 0
        campaigns = []
        # The watch-earned reward campaigns the last refresh took, with or
        # without a drop to keep (see __add_opened_watch_reward_drops).
        refreshed_reward_ids = set()
        last_full_success = None
        previous_progress_step = time.monotonic()
        while self.running:
            try:
                held_campaigns = list(campaigns)
                campaign_refresh = time.time() >= next_campaigns_refresh
                if campaign_refresh:
                    # Stays at the retry delay unless the refresh completes.
                    next_campaigns_refresh = time.time() + CAMPAIGNS_RETRY_SECONDS

                    # TEMPORARY AUTO DROP CLAIMING FIX
                    # Share prompt_claim_pass_lock with __run_prompt_claim so a
                    # background prompt claim and this periodic pass can never
                    # run claim_all_drops_from_inventory concurrently.
                    with self.prompt_claim_pass_lock:
                        self.claim_all_drops_from_inventory()
                    #####################################

                    # Expand dashboard campaigns together with exact campaigns
                    # advertised by live channels. Twitch can omit a completed
                    # campaign from the viewer dashboard while a channel still
                    # exposes its campaign ID and drop metadata.
                    campaign_candidates = {}
                    # Ordered by the send its answer came from, retries
                    # included (see __send_stamped).
                    dashboard, dashboard_order = self.__send_stamped(
                        self.__get_drops_dashboard
                    )
                    self.__note_listings([(dashboard_order, dashboard)])
                    # The dashboard helper reports a failed request as an
                    # empty list; tell that apart from "no open campaigns".
                    dashboard_unavailable = bool(
                        getattr(_drops_dashboard_state, "unavailable", False)
                    )
                    for candidate in dashboard:
                        if isinstance(candidate, dict) and candidate.get("id"):
                            campaign_candidates[str(candidate["id"])] = candidate
                    for campaign_id, candidate in getattr(
                        self, "advertised_drop_campaigns", {}
                    ).items():
                        if (
                            isinstance(candidate, dict)
                            and self.__is_open_drop_campaign(candidate) is True
                        ):
                            campaign_candidates[str(campaign_id)] = candidate

                    campaign_candidate_list = list(campaign_candidates.values())
                    campaign_channel_ids = getattr(self, "campaign_channel_ids", {})
                    detail_contexts = {
                        campaign_id: campaign_channel_ids[campaign_id]
                        for campaign_id in campaign_candidates
                        if campaign_id in campaign_channel_ids
                    }
                    failed_detail_ids = set()
                    campaigns_details = self.__get_campaigns_details(
                        campaign_candidate_list,
                        campaign_channel_id_by_id=detail_contexts,
                        failed_ids=failed_detail_ids,
                    )
                    detailed_ids = {
                        str(campaign.get("id"))
                        for campaign in campaigns_details
                        if isinstance(campaign, dict) and campaign.get("id")
                    }
                    campaigns_details.extend(
                        copy.deepcopy(candidate)
                        for campaign_id, candidate in campaign_candidates.items()
                        if campaign_id not in detailed_ids
                        and campaign_id
                        in getattr(self, "advertised_drop_campaigns", {})
                    )

                    # A watch-earned reward campaign is tracked whole, with
                    # the groups of every category it counts in; each stream
                    # then gets its own category's part (see
                    # __campaign_for_stream).
                    watch_rewards = self.__watch_reward_campaigns()
                    campaigns_details = [
                        (
                            copy.deepcopy(
                                watch_rewards.get(str(details.get("id")), details)
                            )
                            if is_watch_reward_campaign(details)
                            else details
                        )
                        for details in campaigns_details
                    ]
                    reward_ids = {
                        str(details.get("id"))
                        for details in campaigns_details
                        if is_watch_reward_campaign(details)
                    }

                    # A reward campaign's drops are reported under the
                    # category each counts in, not all under its first.
                    for campaign_details in [
                        entry
                        for details in campaigns_details
                        for entry in (
                            self.__watch_reward_category_entries(details)
                            if is_watch_reward_campaign(details)
                            else [details]
                        )
                    ]:
                        if campaign_details is None:
                            continue
                        progress_game = campaign_details.get("game") or {}
                        category_name_override = (
                            progress_game.get("displayName")
                            or progress_game.get("name")
                            or "Unknown"
                        )
                        campaign_name_override = campaign_details.get("name")
                        for drop_dict in campaign_details.get("timeBasedDrops") or []:
                            self.__save_drop_snapshot_from_dict(
                                drop_dict,
                                campaign=None,
                                streamer_username=None,
                                campaign_name_override=campaign_name_override,
                                category_name_override=category_name_override,
                            )

                    refreshed_campaigns = []

                    # Going to clear array and structure. Remove all the timeBasedDrops expired or not started yet
                    for index in range(0, len(campaigns_details)):
                        if campaigns_details[index] is not None:
                            campaign = self.__running_campaign_entity(
                                campaigns_details[index]
                            )
                            if campaign is not None and campaign.drops != []:
                                refreshed_campaigns.append(campaign)
                        else:
                            continue
                    # Keep what a failed request could not refresh: every
                    # previous campaign if the dashboard itself failed, else
                    # those whose detail lookup failed. The retry deadline set
                    # above then stays in place.
                    refreshed_ids = {campaign.id for campaign in refreshed_campaigns}
                    kept_campaigns = [
                        campaign
                        for campaign in campaigns
                        if campaign.id not in refreshed_ids
                        and (dashboard_unavailable or campaign.id in failed_detail_ids)
                    ]
                    campaigns = refreshed_campaigns + kept_campaigns
                    # Without the dashboard, the reward campaigns it named
                    # last time are kept like the campaigns above.
                    refreshed_reward_ids = reward_ids | (
                        refreshed_reward_ids if dashboard_unavailable else set()
                    )
                    if dashboard_unavailable or failed_detail_ids:
                        logger.warning(
                            "Drops campaign refresh was incomplete; keeping the "
                            "previous campaign data and retrying in "
                            f"{CAMPAIGNS_RETRY_SECONDS // 60} minutes"
                        )
                    else:
                        next_campaigns_refresh = time.time() + CAMPAIGNS_REFRESH_SECONDS
                else:
                    campaigns = self.__add_opened_watch_reward_drops(
                        campaigns, refreshed_reward_ids
                    )
                # Every pass, the refresh's and those between: a quest an
                # account-wide listing (this refresh's dashboard, or an
                # evaluation's listing on another thread) has named as
                # closed since is not watched for from its record. Read once,
                # for the log lines below too, over the campaigns held before
                # a refresh as well: one the refresh no longer lists may be
                # gone because Twitch closed it.
                closed_ids = {
                    campaign.id
                    for campaign in held_campaigns + campaigns
                    if self.__quest_named_closed(campaign.id)
                }
                campaigns = [
                    campaign for campaign in campaigns if campaign.id not in closed_ids
                ]
                # The lanes this pass's views of the quests follow (see
                # __campaign_for_stream), read again when due.
                self.__follow_quest_lanes()

                # Divide et impera :)
                campaigns, last_full_success, previous_progress_step = (
                    self.__sync_drop_progress(
                        campaigns,
                        streamers,
                        campaign_refresh,
                        last_full_success,
                        previous_progress_step,
                    )
                )

                # Check if user It's currently streaming the same game present in campaigns_details
                for streamer in list(streamers):
                    # Iterate a snapshot (other threads retire streamers by
                    # shrinking the shared list in place) but skip any that
                    # were retired since it was taken.
                    if streamer not in streamers:
                        continue
                    if (
                        streamer.settings.claim_drops is True
                        and streamer.is_online is True
                        and (
                            streamer.stream.campaigns_ids != []
                            # A channel check that left the quest out as
                            # closed can leave the stream no IDs: what it
                            # held still goes, with the reason.
                            or any(
                                self.__quest_named_closed(campaign.id)
                                for campaign in streamer.stream.campaigns
                            )
                        )
                    ):
                        previous_campaigns = list(streamer.stream.campaigns)
                        # yes! The streamer has the drops_tags enabled and we It's currently stream a game with campaign active!
                        # With 'campaigns_ids' we are also sure that this streamer have the campaign active.
                        # yes! The streamer has the drops_tags enabled and we It's currently stream a game with campaign active!
                        current_campaigns = [
                            campaign
                            for campaign in (
                                self.__campaign_for_stream(x, streamer.stream)
                                for x in campaigns
                                if x.id in streamer.stream.campaigns_ids
                            )
                            if campaign is not None and campaign.drops != []
                        ]
                        listed_campaigns = current_campaigns
                        current_campaigns = self.__without_unclaimable_finished_drops(
                            current_campaigns
                        )

                        previous_signature = self.__campaign_signature(
                            previous_campaigns
                        )
                        current_signature = self.__campaign_signature(current_campaigns)
                        game_label = self.__stream_game_label(streamer.stream)
                        if (
                            previous_signature != current_signature
                            and is_drop_discovered(streamer)
                        ):
                            # A stream's campaigns can be older than this
                            # pass's lists: one held while the channel was
                            # offline is in neither.
                            closed_campaigns = [
                                campaign
                                for campaign in previous_campaigns
                                if campaign.id in closed_ids
                                or self.__quest_named_closed(campaign.id)
                            ]
                            if (
                                previous_signature != ""
                                and current_signature == ""
                                and closed_campaigns
                                and self.__category_drops_condition(streamer) is True
                            ):
                                # The channel's last count, which may
                                # include the quest, stands until its next
                                # check, which is asked for now.
                                request_refresh = getattr(
                                    streamer.stream, "request_refresh", None
                                )
                                if callable(request_refresh):
                                    request_refresh()
                                logger.info(
                                    f"{self.__describe_campaigns(closed_campaigns)} ended on category channel {streamer.username} for {game_label}; checking the channel again for its other Drops campaigns",
                                    extra={
                                        "event": Events.DROP_STATUS,
                                        **SKIP_NOTIFICATIONS,
                                    },
                                )
                            elif previous_signature != "" and current_signature == "":
                                # The closed quests were left out because
                                # Twitch closed them; the other campaigns
                                # because their drops were captured. Each is
                                # named with its own reason.
                                closed_campaign_ids = {
                                    campaign.id for campaign in closed_campaigns
                                }
                                captured_campaigns = [
                                    campaign
                                    for campaign in previous_campaigns
                                    if campaign.id not in closed_campaign_ids
                                ]
                                reasons = []
                                if captured_campaigns:
                                    # Captured, or (master's #474) waiting
                                    # for a game account link.
                                    reason = self.__stopped_watching_reason(
                                        listed_campaigns, captured_campaigns
                                    )
                                    reasons.append(
                                        f"{reason} for {self.__describe_campaigns(captured_campaigns)}"
                                    )
                                if closed_campaigns:
                                    reasons.append(
                                        f"{self.__describe_campaigns(closed_campaigns)} ended"
                                    )
                                logger.info(
                                    f"{Fore.RED}Stopped watching category channel {streamer.username} for {game_label} because {' and '.join(reasons)}{Fore.RESET}",
                                    extra={
                                        "event": Events.DROP_STATUS,
                                        **SKIP_NOTIFICATIONS,
                                    },
                                )
                            elif previous_signature == "" and current_signature != "":
                                logger.info(
                                    f"{Fore.GREEN}Watching category channel {streamer.username} for {game_label} - {self.__describe_campaigns(current_campaigns)}{Fore.RESET}",
                                    extra={
                                        "event": Events.DROP_STATUS,
                                        **SKIP_NOTIFICATIONS,
                                    },
                                )

                        streamer.stream.campaigns = current_campaigns

            except (ValueError, KeyError, requests.exceptions.ConnectionError) as e:
                logger.error(f"Error while syncing inventory: {e}")
                self.__check_connection_handler(chunk_size)
            except Exception:
                # Nothing restarts this thread, so an unexpected error must not
                # end periodic claiming and campaign sync for the session.
                logger.error("Unexpected error while syncing inventory", exc_info=True)

            self.__chuncked_sleep(60, chunk_size=chunk_size)

    def contribute_to_community_goals(self, streamer):
        # Don't bother doing the request if no goal is currently started or in stock
        if any(
            goal.status == "STARTED" and goal.is_in_stock
            for goal in streamer.community_goals.values()
        ):
            try:
                response = self.gql.get_user_points_contribution(streamer.username)
            except RetryError as error:
                logger.error(
                    f"Unable to load community-goal contributions for {streamer}: {error}"
                )
                return
            user_goal_contributions = response.goal_contributions

            logger.debug(
                f"Found {len(user_goal_contributions)} community goals for the current stream"
            )

            for goal_contribution in user_goal_contributions:
                goal_id = goal_contribution.id
                goal = streamer.community_goals.get(goal_id)
                if goal is None:
                    # TODO should this trigger a new load context request
                    logger.error(
                        f"Unable to find context data for community goal {goal_id}"
                    )
                else:
                    user_stream_contribution = (
                        goal_contribution.user_points_contributed_this_stream
                    )
                    user_left_to_contribute = (
                        goal.per_stream_user_maximum_contribution
                        - user_stream_contribution
                    )
                    amount = min(
                        goal.amount_left(),
                        user_left_to_contribute,
                        streamer.channel_points,
                    )
                    if amount > 0:
                        self.contribute_to_community_goal(
                            streamer, goal_id, goal.title, amount
                        )
                    else:
                        logger.debug(
                            f"Not contributing to community goal {goal.title}, user channel points {streamer.channel_points}, user stream contribution {user_stream_contribution}, all users total contribution {goal.points_contributed}"
                        )

    def contribute_to_community_goal(self, streamer, goal_id, title, amount):
        # Registered while it runs, so stopping the miner waits for its spend
        # record (see Journal.spend_in_progress).
        with history_journal.JOURNAL.spend_in_progress() as admitted:
            if not admitted:
                logger.info(
                    f"Not contributing to community goal '{title}': the miner is stopping"
                )
                return
            self._contribute_to_community_goal(streamer, goal_id, title, amount)

    def _contribute_to_community_goal(self, streamer, goal_id, title, amount):
        try:
            response = self.gql.contribute_to_community_goal(
                streamer.channel_id, goal_id, amount
            )
        except RetryError as error:
            logger.error(
                f"Unable to contribute channel points to community goal '{title}', reason '{error}'"
            )
            return
        if response.error:
            logger.error(
                f"Unable to contribute channel points to community goal '{title}', reason '{response.error}'"
            )
        else:
            logger.info(
                f"Contributed {amount} channel points to community goal '{title}'"
            )
            streamer.channel_points -= amount
            history_journal.JOURNAL.record_spend(
                streamer,
                "goal",
                amount,
                f"goal:{goal_id}:{uuid.uuid4().hex}",
                title=title,
            )
