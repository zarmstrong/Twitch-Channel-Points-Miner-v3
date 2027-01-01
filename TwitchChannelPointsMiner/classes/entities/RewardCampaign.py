"""Twitch reward campaigns (quests) that are earned by watching.

Twitch lists these apart from Drop campaigns, in the dashboard's
rewardCampaignsAvailableToUser. Most are sitewide and carry no game: each
reward group names the categories whose channels count instead, and a group
can repeat, earning once per window (a day, say) a set number of times.

Some are tied to one game instead (isSitewide false, with the listing's
"game"; #563). A reward group of such a quest that names no category counts
in that game, and the quest counts only on the channels that take part in
it: those whose own Drops tray (DropChannelCampaignsProgress) lists it.
QuestParticipation keeps what the trays read said of that.

The account's progress on a reward group comes only from a channel's
DropChannelCampaignsProgress listing ("self" on each group), in the record
the miner keeps of each campaign. In the answers the miner has received,
the Inventory query did not list these campaigns in progress, and it can
report one as completed while some of its groups are still in progress, so
it does not say what is left to watch.
ViewerRewardDropInventory does list reward campaigns in progress, with
each listed group's "self", but the miner reads it only for the names of
rewards already earned (the earnedReward of groups with status CLAIMABLE
or CLAIMED).

The functions here turn such a campaign into the Drop campaign shape the rest
of the miner reads, with one time-based drop per watchable reward group.
"""

import copy
import logging
import threading
import time
from datetime import datetime, timedelta
from typing import Optional

from TwitchChannelPointsMiner.classes.entities.Drop import REWARD_GROUP_KEY, utc_now

logger = logging.getLogger(__name__)

# Marks a converted campaign, and each of its drops, with what the Drop
# campaign shape cannot carry. REWARD_GROUP_KEY, which marks each drop, is
# defined with the Drop entity, which reads the drop's lane from it.
WATCH_REWARD_KEY = "_watch_reward"

# The reward group statuses Twitch's own Drops tray knows. A group reporting
# any other is not mined.
KNOWN_GROUP_STATUSES = frozenset(
    ["IN_PROGRESS", "CLAIMABLE", "CLAIMED", "FULFILLED", "EXPIRED"]
)
EARNED_GROUP_STATUSES = frozenset(["CLAIMED", "FULFILLED"])

# The (group ID, status) pairs of unknown group statuses already logged in
# this process, so a listing read every few minutes logs each one once.
# Conversions run on several threads (channel listings, campaign details), so
# the set is only read and changed under its lock. It only grows by a group
# that reports a status the miner does not know, and Twitch has a handful of
# statuses and a campaign a handful of groups, so it stays small; it is
# never cleared, so a pair is never logged twice.
_logged_unknown_statuses: set[tuple[str, str]] = set()
_logged_unknown_statuses_lock = threading.Lock()


def _log_unknown_group_status(group, campaign, status) -> None:
    """Log, once per (group, status) in this process, that a reward group
    reports a status the miner does not know, and is left out for it."""
    key = (str(group.get("id")), str(status))
    with _logged_unknown_statuses_lock:
        if key in _logged_unknown_statuses:
            return
        _logged_unknown_statuses.add(key)
    logger.info(
        f'Reward group "{group.get("name") or group.get("id")}" '
        f"({group.get('id')}) of reward campaign {campaign.get('id')} reports "
        f"status {status!r}, which the miner does not know; not watching for "
        "it",
        extra={"emoji": ":mag:"},
    )


TWITCH_DATETIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def _parse_datetime(value) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%S.%fZ", TWITCH_DATETIME_FORMAT):
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            continue
    return None


def _count(value) -> int:
    # bool is an int subclass, but never a count.
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return max(value, 0)


def is_watch_reward_listing(listing) -> bool:
    """Whether a rewardCampaignsAvailableToUser entry can be earned, at least
    in part, by watching: it asks for watch time. A sitewide quest and one
    tied to a game (isSitewide false, see game_tied_listing_game) both can.

    An entry that asks only for subscriptions is not, and neither is one that
    does not say what it asks for."""
    if not isinstance(listing, dict):
        return False
    requirements = listing.get("unlockRequirements")
    if not isinstance(requirements, dict):
        return False
    return _count(requirements.get("minuteWatchedGoal")) > 0


def _game_category(game) -> Optional[dict]:
    """A listing's or campaign's game in the shape of a reward group's
    category ({"id", "displayName", "name"}), or None without an ID."""
    if not isinstance(game, dict) or game.get("id") in [None, ""]:
        return None
    return {
        "id": str(game["id"]),
        "displayName": game.get("displayName") or game.get("name") or "",
        "name": game.get("name") or game.get("displayName") or "",
    }


def game_tied_listing_game(listing) -> Optional[dict]:
    """For a rewardCampaignsAvailableToUser entry Twitch says is tied to a
    game (isSitewide false), that game as a category (see _game_category),
    or {} when the entry names none. None for any other entry: a sitewide
    one, or one that does not say."""
    if not isinstance(listing, dict) or listing.get("isSitewide") is not False:
        return None
    return _game_category(listing.get("game")) or {}


def asks_for_no_watch_time(listing) -> bool:
    """Whether a rewardCampaignsAvailableToUser entry says it asks for no
    watch time (subscriptions, say). False when it does not say: no
    requirements, or no watch-time goal, which a field that failed to load
    comes back as."""
    if not isinstance(listing, dict):
        return False
    requirements = listing.get("unlockRequirements")
    if not isinstance(requirements, dict):
        return False
    goal = requirements.get("minuteWatchedGoal")
    return isinstance(goal, int) and not isinstance(goal, bool) and goal <= 0


def reward_drop_instance_id(user_id, campaign_id, group_id) -> str:
    """The ID DropsPage_ClaimDropRewards takes to claim a reward group."""
    return f"{user_id}#{campaign_id}#{group_id}"


def is_watch_reward_campaign(campaign) -> bool:
    return isinstance(campaign, dict) and isinstance(
        campaign.get(WATCH_REWARD_KEY), dict
    )


def is_game_tied_campaign(campaign) -> bool:
    """Whether a converted campaign is a quest tied to one game (see
    campaign_from_reward_groups's game_tied): it counts only on the channels
    whose tray lists it."""
    return (
        is_watch_reward_campaign(campaign)
        and campaign[WATCH_REWARD_KEY].get("game_tied") is True
    )


def watch_reward_categories(campaign) -> list:
    """The categories ({"id", "displayName", "name"}) whose channels count
    toward a converted campaign."""
    if not is_watch_reward_campaign(campaign):
        return []
    return list(campaign[WATCH_REWARD_KEY].get("categories") or [])


def _group_minutes_watched(criteria) -> int:
    requirements = criteria.get("requirements")
    return _count(
        requirements.get("minutesWatched") if isinstance(requirements, dict) else None
    )


def _lane_is_a_choice(group, choice_tracks) -> bool:
    """Whether a reward group is on a lane the account has to pick among
    others. Without choice_tracks (see lane_choice_tracks) every lane is
    taken for one, as is a lane whose track isn't named (no track, or an
    object without an ID). Tracks are compared as _selection_key gives
    them, as lane_choice_tracks keys them."""
    if group.get("lane") is None:
        return False
    track = _selection_key(group.get("track"))
    return choice_tracks is None or track is None or track in choice_tracks


def _lane_left_out(group, choice_tracks, selections) -> bool:
    """Whether a reward group's lane leaves it out (the "lane" rule).

    Only the lane the account selected on a track earns progress. A lane
    that is a choice (see _lane_is_a_choice) is mined only when selections
    (a SelectedLanes, or None) know that lane is the one selected; a lane
    whose track isn't named never is. A lane that is the only one on its
    track is mined as any other group, unless selections know another
    lane is selected there: the miner never mines a lane the account did
    not pick."""
    if group.get("lane") is None:
        return False
    if group.get("track") is None:
        return True
    # A lane with no ID to compare (an object without one) is never the
    # selected one.
    lane = _selection_key(group.get("lane"))
    known, selected = (
        selections.lane_of(group.get("track"))
        if selections is not None
        else (False, None)
    )
    if _lane_is_a_choice(group, choice_tracks):
        return lane is None or not known or selected != lane
    return known and selected is not None and selected != lane


# The rules that leave a reward group out of watching, in the order they are
# checked: the reason the campaign evaluation log uses, the field of the
# group (as a path within it) the rule reads, and whether it applies, given
# the group, its progressCriteria ({} when that isn't a dict), the
# campaign's choice tracks (see lane_choice_tracks; None when not known) and
# the lanes selected on the account (a SelectedLanes; None when not read).
# Only the lane rule reads the last two.
# Both _watch_group_exclusion and reward_group_errors_matter read this
# table, so a rule added here is known to both.
_GROUP_EXCLUSION_RULES = (
    ("malformed_group", ("id",), lambda group, criteria, *_: not group.get("id")),
    # Only the lane the account selected on a track earns progress (see
    # _lane_left_out). A group on a track without a lane is not a choice,
    # and earns like any other.
    (
        "lane",
        ("lane",),
        lambda group, criteria, tracks, selections: _lane_left_out(
            group, tracks, selections
        ),
    ),
    (
        "no_watch_requirement",
        ("progressCriteria", "requirementType"),
        lambda group, criteria, *_: criteria.get("requirementType") != "WATCH",
    ),
    (
        "no_watch_requirement",
        ("progressCriteria", "requirements", "minutesWatched"),
        lambda group, criteria, *_: _group_minutes_watched(criteria) <= 0,
    ),
    # A group limited to channels by ID cannot be matched to a category.
    (
        "channel_limited",
        ("progressCriteria", "channels"),
        lambda group, criteria, *_: bool(criteria.get("channels")),
    ),
    (
        "no_category",
        ("progressCriteria", "categories"),
        lambda group, criteria, *_: not _group_categories(criteria),
    ),
)


def _group_criteria(group) -> dict:
    criteria = group.get("progressCriteria")
    return criteria if isinstance(criteria, dict) else {}


def _watch_group_exclusion(group, choice_tracks=None, selections=None) -> Optional[str]:
    """Why watching a category cannot earn a reward group, whatever its
    progress, or None when it can. The reasons are the names the campaign
    evaluation log uses. choice_tracks are the campaign's (see
    lane_choice_tracks); without them any lane leaves the group out, unless
    selections (a SelectedLanes) know it is the lane selected."""
    if not isinstance(group, dict):
        return "malformed_group"
    criteria = _group_criteria(group)
    for reason, _field, applies in _GROUP_EXCLUSION_RULES:
        if applies(group, criteria, choice_tracks, selections):
            return reason
    return None


def _group_exclusion_fields(group, choice_tracks=None, selections=None) -> list:
    """The fields of a reward group (as paths within it) read by each rule
    of _GROUP_EXCLUSION_RULES that leaves the group out. Each of those rules
    alone is enough to leave it out."""
    criteria = _group_criteria(group)
    return [
        field
        for _reason, field, applies in _GROUP_EXCLUSION_RULES
        if applies(group, criteria, choice_tracks, selections)
    ]


# The fields of a reward group (as paths within it) that converting it
# reads. A reward's own fields (its image, say) and a group's name are left
# out: they don't change what is watched for or how often. Nor is a
# repeating group's resetIntervalSeconds, which only a log reads (see
# open_repeats_reachable).
_GROUP_FIELDS_READ = (
    ("id",),
    ("track",),
    ("lane",),
    ("progressCriteria", "requirementType"),
    ("progressCriteria", "requirements"),
    ("progressCriteria", "channels"),
    ("progressCriteria", "categories"),
    ("progressCriteria", "repeatableConfig", "repeatableTimes"),
    ("progressCriteria", "repeatableConfig", "shouldCompleteAllRepeatsToEarn"),
)


# Fields converting a group reads only as empty or not: whatever failed
# within one came back inside it, so it isn't empty.
_READ_AS_EMPTY_OR_NOT = (("progressCriteria", "channels"),)


def _paths_overlap(first, second) -> bool:
    return first[: len(second)] == second or second[: len(first)] == first


def _failed_field(group, path) -> tuple:
    """The field of a group a failed field at path took with it: the
    nearest of its parents that came back null (a field that cannot be
    null nulls its parent), or path itself."""
    node = group
    for depth, key in enumerate(path[:-1]):
        if isinstance(node, dict):
            node = node.get(key)
        elif (
            isinstance(node, list)
            and isinstance(key, int)
            and not isinstance(key, bool)
            and 0 <= key < len(node)
        ):
            node = node[key]
        else:
            return path[:depth]
        if node is None:
            return path[: depth + 1]
    return path


# The fields that say which lanes a campaign's tracks have. One that failed
# on any group can hide a track's second lane, or make its only one look
# like two, whatever leaves that group out.
_LANE_FIELDS = (("track",), ("lane",))


def reward_group_errors_matter(
    group, paths, choice_tracks=None, track_selections=None
) -> bool:
    """Whether fields of a reward group that failed to load (paths within
    it, such as ["lane"] or ["progressCriteria", "channels"]) can change
    what converting it, or its campaign, gives: one is its track or lane
    (see _LANE_FIELDS), or at least one is a field it reads and no rule of
    _GROUP_EXCLUSION_RULES that reads none of them leaves the group out
    anyway. choice_tracks are the campaign's (see lane_choice_tracks);
    without them any lane leaves the group out. track_selections (a
    TrackSelections or a snapshot of one) are the lanes selected on the
    account; pass the snapshot the conversion uses, so both agree."""
    if not isinstance(group, dict):
        return True
    paths = [_failed_field(group, tuple(path)) for path in paths if path]
    if any(_paths_overlap(path, field) for path in paths for field in _LANE_FIELDS):
        return True
    failed = [
        path
        for path in paths
        if any(_paths_overlap(path, fields) for fields in _GROUP_FIELDS_READ)
        and not any(
            len(path) > len(fields) and path[: len(fields)] == fields
            for fields in _READ_AS_EMPTY_OR_NOT
        )
    ]
    if not failed:
        return False
    return not any(
        not any(_paths_overlap(path, fields) for path in failed)
        for fields in _group_exclusion_fields(
            group, choice_tracks, _snapshot_of(track_selections)
        )
    )


def _group_categories(criteria) -> list:
    return [
        {
            "id": str(category["id"]),
            "displayName": category.get("displayName") or category.get("name") or "",
            "name": category.get("name") or category.get("displayName") or "",
        }
        for category in criteria.get("categories") or []
        if isinstance(category, dict) and category.get("id")
    ]


def _watch_group_categories(group, choice_tracks=None, selections=None) -> list:
    """The categories ({"id", "displayName", "name"}) a reward group counts
    in when watching one of them can earn it, whatever its progress; empty
    when watching a category cannot earn it."""
    if _watch_group_exclusion(group, choice_tracks, selections) is not None:
        return []
    return _group_categories(group["progressCriteria"])


def unwatchable_reward_groups(
    campaign: object, track_selections=None, game_tied=None
) -> dict[str, list[str]]:
    """Why campaign_from_reward_groups found nothing to watch for in a
    reward campaign: each reason (see _watch_group_exclusion) with the names
    of the groups it left out, in Twitch's order. Pass the track_selections
    (snapshot) and game_tied the conversion used.

    "malformed_campaign" means the campaign itself could not be read, and
    "no_reward_groups" that Twitch listed no group in it. Empty when the
    campaign has a group watching a category can earn."""
    if (
        not isinstance(campaign, dict)
        or not campaign.get("id")
        or not _parse_datetime(campaign.get("startAt"))
        or not _parse_datetime(campaign.get("endAt"))
    ):
        return {"malformed_campaign": []}
    groups = campaign.get("rewardGroups")
    if not isinstance(groups, list) or not groups:
        return {"no_reward_groups": []}
    groups = with_game_category(groups, game_tied)
    choice_tracks = lane_choice_tracks(groups)
    selections = _snapshot_of(track_selections)
    excluded: dict[str, list[str]] = {}
    for group in groups:
        reason = _watch_group_exclusion(group, choice_tracks, selections)
        if reason is None:
            return {}
        name = (
            (group.get("name") or group.get("id")) if isinstance(group, dict) else None
        )
        excluded.setdefault(reason, []).append(str(name or ""))
    return excluded


def lane_choice_tracks(groups) -> Optional[frozenset]:
    """The tracks (as _selection_key gives them) on which the account has to
    pick a lane: those two or more of a campaign's reward groups (all of its
    rewardGroups, as one listing or answer sends them) name with distinct
    lanes. Tracks and lanes are keyed by _selection_key, so a track or lane
    named as an object on one group and as its ID on another is the same
    one. A lane object without an ID counts as a lane of its own. A group
    on any other track earns like one on no track. This trusts groups to list
    every lane of a track: a lane Twitch leaves out of them makes a track
    with two lanes look like it has one, and its listed lane is mined.

    None when that can't be told: groups is no list, or one of its entries
    is no group (one that failed to load may be another lane of a track).
    Readers then take every lane for a choice."""
    if not isinstance(groups, list) or not all(
        isinstance(group, dict) for group in groups
    ):
        return None
    lanes: dict = {}
    for group in groups:
        if group.get("lane") is None:
            continue
        # A track without an ID is never a choice track here:
        # _lane_is_a_choice takes its lanes for choices anyway.
        track = _selection_key(group.get("track"))
        if track is None:
            continue
        lane = _selection_key(group.get("lane"))
        # A lane without an ID can't be told apart from the others, so it
        # counts as another lane.
        lanes.setdefault(track, set()).add(lane if lane is not None else object())
    return frozenset(track for track, named in lanes.items() if len(named) > 1)


def waits_for_lane_selection(unwatchable) -> bool:
    """Whether every group unwatchable_reward_groups names was left out for
    its lane: the campaign waits for a lane to be picked."""
    return isinstance(unwatchable, dict) and set(unwatchable) == {"lane"}


def _selection_key(value) -> Optional[str]:
    """A track or lane ID as trackSelections names it: the value itself, or
    the "id" of an object (as DropChannelCampaignsProgress can send them).
    None when there is none."""
    if isinstance(value, dict):
        value = value.get("id")
    if value is None or value == "":
        return None
    return str(value)


def laned_tracks(groups) -> set:
    """The tracks (see _selection_key) a campaign's groups name with a lane,
    on a choice track or not: those whose selection the miner reads."""
    tracks = set()
    for group in groups if isinstance(groups, list) else []:
        if not isinstance(group, dict) or _selection_key(group.get("lane")) is None:
            continue
        track = _selection_key(group.get("track"))
        if track is not None:
            tracks.add(track)
    return tracks


# How often the lanes selected on the account are read again after a good
# read: a lane changed on Twitch is followed within this.
TRACK_SELECTION_REFRESH_SECONDS = 10 * 60
# The wait after a failed read, doubled after each failure in a row up to
# the maximum.
TRACK_SELECTION_RETRY_SECONDS = 30
TRACK_SELECTION_RETRY_MAX_SECONDS = 5 * 60
# A track no conversion has named for this long (its quest ended, or is no
# longer listed) is forgotten with its lane, so the request stays small.
TRACK_SELECTION_FORGET_SECONDS = 6 * 60 * 60


class SelectedLanes:
    """One consistent read of TrackSelections, which a conversion uses
    throughout, so its rules (and the error check of the same answer) can't
    see two different selections. A copy: later reads don't change it.

    Like the store, it has snapshot() (itself) and note_groups() (passed to
    the store it came from), so a conversion can take either."""

    __slots__ = ("_lanes", "_store")

    def __init__(self, lanes, store=None):
        self._lanes = dict(lanes)
        self._store = store

    def snapshot(self) -> "SelectedLanes":
        return self

    def note_groups(self, groups) -> None:
        if self._store is not None:
            self._store.note_groups(groups)

    def lane_of(self, track) -> tuple:
        """(known, lane) for a track: whether a good read covered it, and
        the lane selected on it (as str), None when none is."""
        key = _selection_key(track)
        if key is None or key not in self._lanes:
            return False, None
        return True, self._lanes[key]

    def lanes(self) -> dict:
        """{track: lane, or None when none is selected} for every known
        track."""
        return dict(self._lanes)


class TrackSelections:
    """The lane the account selected on each quest (reward campaign) track,
    as the miner last read it with trackSelections, and the tracks
    conversions have named, which are the ones read.

    Each Twitch (account) owns one. Per track it holds the lane last read,
    or that no lane is selected (a good read left the track out), or
    nothing (never read). A failed read changes none of that: the lanes
    last known are kept, and a track never read stays unknown, whose
    choice lanes are left out.

    It also says when a read is due (begin_read) and takes its outcome
    (finish_read, fail_read), or releases a read that ended without one
    (end_read). Every field is read and changed under the lock, and only
    one read is out at a time, so an older answer can't overwrite a newer
    one. clock is a monotonic clock in seconds."""

    __slots__ = (
        "_lock",
        "_clock",
        "_lanes",
        "_seen",
        "_read_at",
        "_failures",
        "_retry_at",
        "_reading",
    )

    def __init__(self, clock=time.monotonic):
        self._lock = threading.Lock()
        self._clock = clock
        # {track: lane, or None when a good read said none is selected}.
        self._lanes: dict = {}
        # {track: when a conversion last named it}.
        self._seen: dict = {}
        # When the last good read was answered; None before the first.
        self._read_at: Optional[float] = None
        # Failed reads in a row, and when the next may be sent after them.
        self._failures = 0
        self._retry_at: Optional[float] = None
        # The list begin_read gave the read that is out (compared by
        # identity, see end_read), or None when none is.
        self._reading: Optional[list] = None

    def snapshot(self) -> SelectedLanes:
        with self._lock:
            return SelectedLanes(self._lanes, self)

    def note_groups(self, groups) -> None:
        """Note the tracks a campaign's reward groups name with a lane (see
        laned_tracks), as seen now."""
        self.note_tracks(laned_tracks(groups))

    def note_tracks(self, tracks) -> None:
        """Note tracks (as _selection_key gives them) as seen now, so they
        are read and not forgotten."""
        tracks = {track for track in tracks or () if track is not None}
        if not tracks:
            return
        with self._lock:
            now = self._clock()
            for track in tracks:
                self._seen[track] = now

    def begin_read(self) -> Optional[list]:
        """The tracks to read now (sorted), marking a read as out, or None
        when none is due or one is already out.

        A read is due when a failed one's retry time has come, or, with no
        retry waiting, when a track seen has never been read or the last
        good read is TRACK_SELECTION_REFRESH_SECONDS old. Tracks not seen
        for TRACK_SELECTION_FORGET_SECONDS are forgotten first."""
        with self._lock:
            if self._reading is not None:
                return None
            now = self._clock()
            for track, seen in list(self._seen.items()):
                if now - seen >= TRACK_SELECTION_FORGET_SECONDS:
                    del self._seen[track]
                    self._lanes.pop(track, None)
            if not self._seen:
                return None
            if self._retry_at is not None:
                due = now >= self._retry_at
            else:
                due = (
                    self._read_at is None
                    or now - self._read_at >= TRACK_SELECTION_REFRESH_SECONDS
                    or any(track not in self._lanes for track in self._seen)
                )
            if not due:
                return None
            self._reading = sorted(self._seen)
            return self._reading

    def finish_read(self, tracks, lanes) -> list:
        """Take a good read of tracks (as begin_read gave them): each gets
        its lane in lanes ({track: lane}), or none selected when left out.
        Ends the backoff. Returns the changes as (track, known before, lane
        before, lane now).

        Should taking it raise (lanes not a mapping, say), nothing changes
        and the read is still out: the caller fails it (fail_read) or
        releases it (end_read)."""
        with self._lock:
            # All that can raise comes before the first change.
            read_at = self._clock()
            read = {
                # A track forgotten while the read was out stays forgotten.
                track: lanes.get(track)
                for track in tracks
                if track in self._seen
            }
            changes = [
                (track, track in self._lanes, self._lanes.get(track), lane)
                for track, lane in read.items()
                if track not in self._lanes or self._lanes[track] != lane
            ]
            self._lanes.update(read)
            self._failures = 0
            self._retry_at = None
            self._read_at = read_at
            self._reading = None
        return changes

    def fail_read(self) -> tuple:
        """Take a failed read: the lanes known are kept, and the next read
        waits TRACK_SELECTION_RETRY_SECONDS, doubled for each failure in a
        row up to TRACK_SELECTION_RETRY_MAX_SECONDS. Returns (failures in a
        row, seconds until the next read)."""
        with self._lock:
            self._reading = None
            self._failures += 1
            delay = min(
                TRACK_SELECTION_RETRY_SECONDS * 2 ** min(self._failures - 1, 16),
                TRACK_SELECTION_RETRY_MAX_SECONDS,
            )
            self._retry_at = self._clock() + delay
            return self._failures, delay

    def end_read(self, tracks) -> None:
        """Release the read of tracks (the list begin_read gave it) if it is
        still out, taking no outcome: for a read that ended in neither an
        answer nor a failure, such as one a KeyboardInterrupt or SystemExit
        cut short. Nothing known changes and no backoff starts, so the next
        read is due as if this one had never been sent. Safe to call after
        finish_read or fail_read took the read, and never releases a read
        begun since."""
        with self._lock:
            if self._reading is tracks:
                self._reading = None


def _snapshot_of(track_selections) -> Optional[SelectedLanes]:
    """One consistent read of track_selections (a TrackSelections or a
    SelectedLanes), or None without any."""
    return None if track_selections is None else track_selections.snapshot()


# The (campaign ID, track) pairs whose wait for a lane to be picked has been
# logged in this process, read and changed under its lock like
# _logged_unknown_statuses. Never cleared, so each is logged once. A pair
# logged at DEBUG while the selection was not known yet carries a third
# item, "unknown", so the INFO line still follows once it is known.
_LaneWaitKey = tuple[str, str] | tuple[str, str, str]
_logged_lane_waits: set[_LaneWaitKey] = set()
_logged_lane_waits_lock = threading.Lock()


def _first_lane_wait_log(key: _LaneWaitKey) -> bool:
    """Whether key (see _logged_lane_waits) is logged for the first time,
    noting it."""
    with _logged_lane_waits_lock:
        if key in _logged_lane_waits:
            return False
        _logged_lane_waits.add(key)
        return True


def _log_lane_waits(groups, campaign, choice_tracks, selections=None) -> None:
    """Log, once per (campaign, track) in this process, that the groups on
    a track with several lanes are left out until a lane is picked.

    With selections (a SelectedLanes) that is logged only once a good read
    says no lane is selected on the track. While the selection is not known
    yet, the next read can show one, so the wait is logged at DEBUG only.
    Without selections (a conversion outside Twitch) the selection isn't
    known there, and the line says so."""
    if not choice_tracks:
        return
    waiting: dict = {}
    for group in groups:
        if (
            isinstance(group, dict)
            and _selection_key(group.get("track")) in choice_tracks
            and _watch_group_exclusion(group, choice_tracks, selections) == "lane"
        ):
            waiting.setdefault(_selection_key(group["track"]), []).append(group)
    for track, on_track in waiting.items():
        known, selected = (
            selections.lane_of(on_track[0]["track"])
            if selections is not None
            else (False, None)
        )
        if known and selected is not None:
            # A lane is selected: these groups are on the others.
            continue
        lanes = len(
            {
                _selection_key(group["lane"]) or object()
                for group in groups
                if isinstance(group, dict)
                and group.get("lane") is not None
                and _selection_key(group.get("track")) == track
            }
        )
        text = (
            f'Reward campaign "{campaign.get("name")}" ({campaign.get("id")}): '
            f"{len(on_track)} reward group{'' if len(on_track) == 1 else 's'} "
            f"on track {track}, which has {lanes} lanes"
        )
        key = (str(campaign.get("id")), track)
        if selections is not None and not known:
            if _first_lane_wait_log(key + ("unknown",)):
                logger.debug(
                    f"{text}; left out until the lane selected on the account "
                    "is read"
                )
            continue
        if not _first_lane_wait_log(key):
            continue
        if selections is not None:
            reason = (
                "on Twitch - the miner never picks one itself, so it leaves " "them out"
            )
        else:
            reason = (
                "- the lane selected on the account is not known here, so it "
                "leaves them out"
            )
        logger.info(
            f"{text}; waiting for a lane to be picked {reason}",
            extra={"emoji": ":mag:"},
        )


def _interval_text(seconds) -> str:
    if seconds % 3600 == 0:
        return f"{seconds // 3600}h"
    if seconds % 60 == 0:
        return f"{seconds // 60}min"
    return f"{seconds}s"


def open_repeats_reachable(group, campaign_end, now) -> Optional[tuple]:
    """(open, reachable) for a repeating reward group with known progress:
    how many of its repeats are still to be earned, and how many of those
    can be before campaign_end. None when there is nothing to tell or it
    can't be told: the group earns once, is finished, reports a status the
    miner does not know, or a field this reads is missing or invalid.

    An estimate, for a log. Each repeat is earned in its own window of
    resetIntervalSeconds, which Twitch opens at the account's first
    counted minute (currentWindow.startedAt; its expiresAt is that plus
    the interval), and a window earns at most one repeat. So:

    - open is repeatableTimes less grantCount (the repeats whose minutes
      are in, the claimable one among them).
    - A window open now (expiresAt after now) whose minutes are not all in
      earns its repeat when now plus the minutes left is no later than
      both expiresAt and campaign_end. The next window can open at
      expiresAt.
    - A window open now whose minutes are in (or a CLAIMABLE or earned
      status) is done: the next opens at nextEligibleAt when Twitch names
      it, else at expiresAt.
    - Without an open window, the next opens at nextEligibleAt when that
      is still to come, else now.
    - From there each window opens one interval after the one before, and
      earns a repeat when it opens at least minutesWatched before
      campaign_end and the interval is at least minutesWatched long.

    grantCount, and currentMinutesWatched while a window is open and not
    yet earned, must be counts: without them this returns None.

    Every repeat is taken to be watched as soon as its window can open,
    so the reachable count is the most that can still be earned."""
    if not isinstance(group, dict) or not isinstance(campaign_end, datetime):
        return None
    group_self = group.get("self")
    if not isinstance(group_self, dict):
        return None
    criteria = _group_criteria(group)
    repeat = criteria.get("repeatableConfig")
    if not isinstance(repeat, dict):
        return None
    times = _count(repeat.get("repeatableTimes"))
    interval = repeat.get("resetIntervalSeconds")
    required = _group_minutes_watched(criteria)
    if (
        times <= 1
        or isinstance(interval, bool)
        or not isinstance(interval, int)
        or interval <= 0
        or required <= 0
        or campaign_end <= now
    ):
        return None
    status = group_self.get("status")
    if status not in KNOWN_GROUP_STATUSES or status == "EXPIRED":
        return None
    grants = group_self.get("grantCount")
    if isinstance(grants, bool) or not isinstance(grants, int) or grants < 0:
        # Without the count, how many repeats are open is a guess.
        return None
    open_repeats = times - grants
    next_window = _parse_datetime(group_self.get("nextEligibleAt"))
    complete_all = repeat.get("shouldCompleteAllRepeatsToEarn") is True
    if open_repeats <= 0 or (
        # Earned for good, as _reward_group_drop reads it.
        status in EARNED_GROUP_STATUSES
        and (complete_all or next_window is None)
    ):
        return None
    window = group_self.get("currentWindow")
    window_expires = _parse_datetime(
        window.get("expiresAt") if isinstance(window, dict) else None
    )
    needed = timedelta(minutes=required)
    step = timedelta(seconds=interval)
    reachable = 0
    if window_expires is not None and window_expires > now:
        done = status in EARNED_GROUP_STATUSES or status == "CLAIMABLE"
        watched = group_self.get("currentMinutesWatched")
        if done:
            watched = required
        elif isinstance(watched, bool) or not isinstance(watched, int) or watched < 0:
            # The minutes left in the open window are unknown.
            return None
        if watched < required:
            if now + needed - timedelta(minutes=watched) <= min(
                window_expires, campaign_end
            ):
                reachable = 1
            start = window_expires
        else:
            start = max(next_window or window_expires, now)
    elif next_window is not None and next_window > now:
        start = next_window
    else:
        start = now
    # A window shorter than the minutes a repeat asks for earns nothing.
    while (
        needed <= step and reachable < open_repeats and start + needed <= campaign_end
    ):
        reachable += 1
        start += step
    return open_repeats, reachable


# The last (open, reachable) logged for each (campaign ID, group ID) whose
# open repeats can't all be earned (see _log_unreachable_repeats), read and
# changed under its lock. One entry per repeating group seen short of time.
_logged_unreachable_repeats: dict = {}
_logged_unreachable_repeats_lock = threading.Lock()


def _log_unreachable_repeats(group, campaign, now) -> None:
    """Log when a repeating group's open repeats can't all be earned before
    the campaign ends (see open_repeats_reachable): once, and again only
    when the counts change."""
    campaign_end = _parse_datetime(campaign.get("endAt"))
    counts = open_repeats_reachable(group, campaign_end, now)
    if counts is None or counts[1] >= counts[0]:
        return
    key = (str(campaign.get("id")), str(group.get("id")))
    with _logged_unreachable_repeats_lock:
        if _logged_unreachable_repeats.get(key) == counts:
            return
        _logged_unreachable_repeats[key] = counts
    open_repeats, reachable = counts
    interval = group["progressCriteria"]["repeatableConfig"]["resetIntervalSeconds"]
    logger.info(
        f'Reward campaign "{campaign.get("name")}" ({campaign.get("id")}) - '
        f'"{group.get("name") or group.get("id")}": {open_repeats} '
        f"repeat{'' if open_repeats == 1 else 's'} still open, but "
        + (f"only {reachable}" if reachable else "none")
        + " can be earned before the campaign ends on "
        f"{campaign.get('endAt')} (each needs its own "
        f"{_interval_text(interval)} window)",
        extra={"emoji": ":hourglass:"},
    )


# The pool contents last seen for each reward ID (see _pool_contents), so a
# pool reward that comes without them still gets its real name. The channel
# listing (DropChannelCampaignsProgress) is a persisted query: its fields are
# fixed by its hash, and which of a pool's subfields it sends is not known.
# The campaign details lookup (RewardCampaignDetails) asks for them, and its
# answer goes through campaign_from_reward_groups too. Conversions run on
# several threads, so the cache is only read and changed under its lock. It
# keeps the most recently used _POOL_CONTENTS_LIMIT rewards: a reward ID is
# reused by a few groups, and a handful of quests run at a time.
# Remembered contents are only replaced by an answer that has them again (the
# details lookup) and are otherwise only dropped by that limit:
# clear_remembered_pool_contents is for tests. So if Twitch changes a pool's
# contents under the same reward ID, a listing without them keeps the old
# names until such an answer or a restart. The name is not only shown: the
# Drop badge catalog's filter matches it too (Twitch.__drop_badge_skip_reason,
# through __drop_reward_names), so a pool named after an old single badge
# can be skipped, or kept, by that old badge until then.
_POOL_CONTENTS_LIMIT = 512
# A dict keeps the order keys were (re)inserted in: the first is the least
# recently used.
_remembered_pool_contents: dict = {}
_remembered_pool_contents_lock = threading.Lock()

# How many entries of a pool its reward's name lists before "and N more".
_POOL_NAMES_LISTED = 3

# The longest a pool entry's name is kept: a longer one is cut to this many
# characters, ending in "...", so one oversized name from Twitch can't carry
# into logs and report rows whole.
_POOL_ENTRY_NAME_LIMIT = 100


def clear_remembered_pool_contents() -> None:
    """Forget every pool's contents seen so far. Nothing in the miner calls
    this (see _POOL_CONTENTS_LIMIT); tests do."""
    with _remembered_pool_contents_lock:
        _remembered_pool_contents.clear()


def _pool_entry_name(name: str) -> str:
    """A pool entry's name, cut to _POOL_ENTRY_NAME_LIMIT characters."""
    if len(name) <= _POOL_ENTRY_NAME_LIMIT:
        return name
    return name[: _POOL_ENTRY_NAME_LIMIT - 3] + "..."


def _pool_contents(reward) -> Optional[dict]:
    """What a pool reward can hold, as {"kind", "rewards"}, or None when its
    answer does not say: no pool, an empty one, or an entry without a name.

    The kind is "BADGE" when every entry is a badge, "ITEM" when an entry
    says it is none (its dropDetail or its badge is null; an emote, say),
    and None when an entry doesn't say (it leaves dropDetail or its badge
    out, as an answer that asks for fewer of its fields would, or sends
    something else there)."""
    pool = reward.get("pool")
    entries = pool.get("rewards") if isinstance(pool, dict) else None
    if not isinstance(entries, list) or not entries:
        return None
    if not all(
        isinstance(entry, dict) and isinstance(entry.get("name"), str) and entry["name"]
        for entry in entries
    ):
        return None
    kinds: set[Optional[str]] = set()
    rewards = []
    for entry in entries:
        detail = entry.get("dropDetail")
        badge = detail.get("badge") if isinstance(detail, dict) else None
        if isinstance(badge, dict):
            kinds.add("BADGE")
        elif ("dropDetail" in entry and detail is None) or (
            isinstance(detail, dict) and "badge" in detail and badge is None
        ):
            kinds.add("ITEM")
        else:
            kinds.add(None)
        badge_id = badge.get("id") if isinstance(badge, dict) else None
        thumbnail = entry.get("thumbnailURL")
        rewards.append(
            {
                "id": None if entry.get("id") is None else str(entry["id"]),
                "name": _pool_entry_name(entry["name"]),
                "thumbnailURL": thumbnail if isinstance(thumbnail, str) else None,
                "badgeID": None if badge_id is None else str(badge_id),
            }
        )
    # One entry that is no badge makes the pool an item pool, whatever the
    # others leave out.
    kind: Optional[str] = (
        "ITEM" if "ITEM" in kinds else "BADGE" if kinds == {"BADGE"} else None
    )
    return {"kind": kind, "rewards": rewards}


def _reward_pool_contents(reward) -> Optional[dict]:
    """A reward's pool contents (see _pool_contents): those in its answer,
    remembered under its ID, or else, for a pool reward that comes without
    them, the ones last seen for the same reward ID."""
    contents = _pool_contents(reward)
    reward_id = reward.get("id")
    if reward_id is None or str(reward_id) == "":
        return contents
    key = str(reward_id)
    with _remembered_pool_contents_lock:
        if contents is not None:
            _remembered_pool_contents.pop(key, None)
            _remembered_pool_contents[key] = copy.deepcopy(contents)
            while len(_remembered_pool_contents) > _POOL_CONTENTS_LIMIT:
                del _remembered_pool_contents[next(iter(_remembered_pool_contents))]
            return contents
        if reward.get("distributionType") != "POOL":
            return None
        remembered = _remembered_pool_contents.pop(key, None)
        if remembered is None:
            return None
        _remembered_pool_contents[key] = remembered
        return copy.deepcopy(remembered)


def _pool_reward_name(name, contents) -> str:
    """The name of a pool reward with known contents: the one thing it
    holds, or its own name followed by what it can hold, such as "Sub Badge
    Chest (one of 3 badges: A, B, C)"."""
    names = []
    for entry in contents["rewards"]:
        if entry["name"] not in names:
            names.append(entry["name"])
    if len(names) == 1:
        return names[0]
    kind = {"BADGE": " badges", "ITEM": " items"}.get(contents["kind"], "")
    listed = ", ".join(names[:_POOL_NAMES_LISTED])
    if len(names) > _POOL_NAMES_LISTED:
        listed += f" and {len(names) - _POOL_NAMES_LISTED} more"
    held = f"one of {len(names)}{kind}: {listed}"
    return f"{name} ({held})" if name else held


def _reward_benefit(reward) -> dict:
    """A reward group's reward as a drop benefit. A pool reward whose
    contents are known (see _reward_pool_contents) is named after them, as
    Twitch's generic pool name (a themed Poke Ball, a chest) says little,
    and keeps them under "pool".

    The name is what logs and report rows show, and what the Drop badge
    catalog's filter matches against the badges it knows
    (Twitch.__drop_badge_skip_reason): a pool that holds one badge is
    checked as that badge, so one the account owns, or one the catalog
    says is not earned by watching, is not mined.

    Only the benefit's name changes. Its ID, image and distributionType
    stay Twitch's, and so does the drop's name (the group's): the report
    row of a quest drop is keyed and reconciled with the inventory's awards
    by the drop's name and the benefit's image (see
    Twitch.__drop_variant_entries_from_drop and
    __reconcile_awarded_game_event_drops), and which name and image Twitch
    gives a pool's award there is not known."""
    benefit = {
        "id": reward.get("id"),
        "name": reward.get("name") or "",
        "distributionType": reward.get("distributionType"),
        "imageAssetURL": reward.get("thumbnailURL"),
    }
    contents = _reward_pool_contents(reward)
    if contents is None:
        return benefit
    benefit["name"] = _pool_reward_name(benefit["name"], contents)
    benefit["pool"] = contents
    return benefit


def repeat_drop_id(group_id, repeat_number) -> str:
    """The drop ID of one repeat of a repeating reward group."""
    return f"{group_id}#{repeat_number}"


def is_repeat_drop_id(drop_id) -> bool:
    """Whether a drop ID names one repeat of a repeating reward group. Twitch's
    own drop IDs never contain "#"."""
    return "#" in str(drop_id)


def repeat_drop_name(group_name, repeat_number, times) -> str:
    """The name of one repeat of a repeating reward group. It says which
    repeat the drop is, not how many Twitch has counted: that number moves
    while the repeat is watched for, claimed and reported."""
    return f"{group_name} (repeat {min(repeat_number + 1, times)} of {times})"


def _lane_held_categories(group, choice_tracks, selections) -> list:
    """The categories of a reward group that only the lane rule leaves out
    (see _lane_left_out): watching them would earn it were its lane the one
    selected. Empty for any other group."""
    if _watch_group_exclusion(group, choice_tracks, selections) != "lane":
        return []
    criteria = _group_criteria(group)
    if any(
        applies(group, criteria, choice_tracks, selections)
        for reason, _field, applies in _GROUP_EXCLUSION_RULES
        if reason != "lane"
    ):
        return []
    return _group_categories(criteria)


def _drop_lane(group, choice_tracks) -> Optional[dict]:
    """What a reward group's drop keeps of its lane (REWARD_GROUP_KEY's
    "lane"): None for a group on no lane, else its track and lane (as
    _selection_key gives them, None when there is no ID) and whether the
    lane was a choice when converted (see _lane_is_a_choice). That is all
    _lane_left_out reads, so lane_drop_selected applies the same rule to
    the drop later, without the campaign's other groups."""
    if group.get("lane") is None:
        return None
    return {
        "track": _selection_key(group.get("track")),
        "lane": _selection_key(group.get("lane")),
        "choice": _lane_is_a_choice(group, choice_tracks),
    }


def lane_drop_selected(drop, track_selections=None) -> bool:
    """Whether watching may count toward a converted reward drop, by its
    lane, as the lanes selected on the account (track_selections, a
    TrackSelections or a snapshot of one; None when not read) are now: the
    rule campaign_from_reward_groups converted it under (see
    _lane_left_out), applied again.

    A drop stays in a stored record, and in the sync's campaigns, after the
    lane it is on stops being the one selected: the account un-picked or
    switched it, or the drop was converted only for its claim (see
    _reward_group_drop). Every reader that decides whether to watch for a
    quest drop asks this, each time it decides, so a lane picked again
    counts again at once, with nothing to rewrite.

    True for any drop that isn't on a lane, a drop stored without the
    lane's word (converted when no choice lane was ever kept) among them.
    Only for watching: a reward waiting to be claimed is claimed whatever
    this says."""
    group = drop.get(REWARD_GROUP_KEY) if isinstance(drop, dict) else None
    return lane_is_selected(
        group.get("lane") if isinstance(group, dict) else None, track_selections
    )


def lane_is_selected(lane, track_selections=None) -> bool:
    """lane_drop_selected for a drop's lane (REWARD_GROUP_KEY's "lane", see
    _drop_lane), as the Campaign entity keeps it."""
    if not isinstance(lane, dict):
        return True
    track = lane.get("track")
    if track is None:
        return False
    selections = _snapshot_of(track_selections)
    known, selected = (
        selections.lane_of(track) if selections is not None else (False, None)
    )
    if lane.get("choice") is not False:
        return lane.get("lane") is not None and known and selected == lane["lane"]
    return not (known and selected is not None and selected != lane.get("lane"))


def lane_drop_tracks(drops) -> set:
    """The tracks of the lanes converted reward drops (dicts) are on."""
    tracks = set()
    for drop in drops or []:
        group = drop.get(REWARD_GROUP_KEY) if isinstance(drop, dict) else None
        lane = group.get("lane") if isinstance(group, dict) else None
        if isinstance(lane, dict) and lane.get("track") is not None:
            tracks.add(lane["track"])
    return tracks


def _reward_group_drop(
    group, campaign, progress_known, now, choice_tracks=None, selections=None
) -> Optional[dict]:
    """One reward group as a time-based drop, or None when watching cannot
    earn it or its state is unknown. choice_tracks are the campaign's (see
    lane_choice_tracks), and selections the lanes selected on the account
    (a SelectedLanes, or None).

    A repeating group becomes the drop for its current repeat, with the
    number of repeats granted so far in its ID, so each repeat is its own
    drop to the rest of the miner.

    A group the lane rule alone leaves out (see _lane_held_categories) is
    converted only when it reports a reward to claim: earned while its lane
    was selected, it is claimed as any other, though watching never counts
    toward it now (see lane_drop_selected). Its categories are its own, and
    the campaign's are not taken from it (see campaign_from_reward_groups)."""
    categories = _watch_group_categories(group, choice_tracks, selections)
    held_by_lane = False
    if not categories:
        categories = _lane_held_categories(group, choice_tracks, selections)
        if not categories:
            return None
        held_by_lane = True
    criteria = group["progressCriteria"]
    required = _count(criteria["requirements"].get("minutesWatched"))

    group_self = group.get("self")
    if not isinstance(group_self, dict):
        if progress_known:
            # Twitch reports progress on the campaign's other groups but none
            # on this one: something other than watching unlocks it.
            return None
        group_self = {}
    status = group_self.get("status")
    if status is not None and status not in KNOWN_GROUP_STATUSES:
        _log_unknown_group_status(group, campaign, status)
        return None

    repeat = criteria.get("repeatableConfig")
    if not isinstance(repeat, dict):
        repeat = {}
    times = max(_count(repeat.get("repeatableTimes")), 1)
    complete_all = repeat.get("shouldCompleteAllRepeatsToEarn") is True and times > 1
    grants = _count(group_self.get("grantCount"))

    window = group_self.get("currentWindow")
    window_expires = _parse_datetime(
        window.get("expiresAt") if isinstance(window, dict) else None
    )
    window_open = window_expires is None or window_expires > now
    watched = (
        min(_count(group_self.get("currentMinutesWatched")), required)
        if window_open
        else 0
    )
    next_window = _parse_datetime(group_self.get("nextEligibleAt"))

    start_at = campaign["startAt"]
    end_at = campaign["endAt"]
    claimed = False
    claimable = False
    expired = False
    # Twitch names the moment a repeating group can be earned again: a
    # repeat reported claimed is then not the group's last, whatever its
    # status says, before that moment or after it. Its minutes are the
    # claimed repeat's, not the next one's.
    reopens = grants < times and not complete_all and next_window is not None
    earned_before = status in EARNED_GROUP_STATUSES and reopens
    if earned_before:
        watched = 0
    if status in EARNED_GROUP_STATUSES and not reopens:
        claimed = True
        watched = required
    elif status == "EXPIRED":
        # Over without being earned: nothing to watch for, and not a reward
        # the account got. A drop whose own window has closed says both.
        expired = True
        end_at = start_at
    elif status == "CLAIMABLE" and (not complete_all or grants >= times):
        # A group that pays out only once every repeat is in reports
        # CLAIMABLE after each one, and Twitch's own drops tray offers the
        # claim only with all of them counted. Until then it is a repeat
        # like any other, handled below.
        claimable = True
        watched = required
    elif grants >= times:
        claimed = True
        watched = required
    elif next_window is not None and next_window > now:
        # Earned for this window; nothing counts until the next one opens.
        start_at = next_window.strftime(TWITCH_DATETIME_FORMAT)
        watched = 0
    elif window_open and window_expires is not None:
        minutes_left = (window_expires - now).total_seconds() / 60
        if watched >= required or (required - watched) > minutes_left:
            # Either this window's minutes are in, or they cannot be before
            # it ends and takes the progress with it. Watching counts again
            # once it has ended.
            start_at = window_expires.strftime(TWITCH_DATETIME_FORMAT)
            watched = 0
        else:
            # The minutes are due before the window closes, not before the
            # campaign does: a daily repeat is ranked and reported by today's
            # deadline.
            campaign_end = _parse_datetime(end_at)
            if campaign_end is None or window_expires < campaign_end:
                end_at = window_expires.strftime(TWITCH_DATETIME_FORMAT)
    elif complete_all and watched >= required:
        # A group that pays out once every repeat is in, with repeats still
        # to come and no window named to wait out: the minutes are those of
        # the repeat counted last. Left in, the next repeat would read as
        # earned by them, and as nothing left to watch for.
        watched = 0

    if held_by_lane and not claimable:
        # Nothing to claim, and watching can't earn it now.
        return None

    # When the repeat after a claimable one opens, as far as Twitch says:
    # once claimed, the group has nothing to watch for until then. A moment
    # already past is kept too. It says the next window is open, which a
    # listing that still shows this repeat waiting to be claimed (the claim
    # is on its way, or the answer was slow) does not show otherwise.
    next_start = None
    if claimable and grants < times:
        # Twitch's own word for when the group can be earned again, else
        # the end of the window the repeat was earned in.
        opens = next_window if next_window is not None else window_expires
        if opens is not None:
            next_start = opens.strftime(TWITCH_DATETIME_FORMAT)

    drop_id = str(group["id"])
    name = group.get("name") or campaign["name"]
    drop_name = name
    repeat_number = None
    if times > 1:
        # The count is read as the repeats whose minutes are in, the way
        # Twitch's drops tray reads it (it offers the claim of a group that
        # pays out once every repeat is in when the count reaches the
        # number of repeats). So the repeat being watched has the count for
        # its number, and the one earned or waiting to be claimed is the
        # last one counted. This is only where the number starts: should
        # Twitch count a repeat only when it is claimed, a repeat waiting to
        # be claimed would be numbered one too low. The miner numbers each
        # repeat after what the group was last stored with (see
        # Twitch.__keep_repeat_drop_ids), kept across a restart in the
        # finished Drops state, so a repeat keeps one ID whichever way
        # Twitch counts. Only with nothing saved for the group (or nothing
        # that fits) does a restart number it from the count alone (#353).
        repeat_number = grants
        if claimed or claimable:
            repeat_number = max(min(grants, times) - 1, 0)
        drop_id = repeat_drop_id(group["id"], repeat_number)
        drop_name = repeat_drop_name(name, repeat_number, times)
    rewards = group.get("rewards")
    return {
        "id": drop_id,
        "name": drop_name,
        "startAt": start_at,
        "endAt": end_at,
        "requiredMinutesWatched": required,
        # A watch group that asks for subscriptions as well is left to the
        # checks every drop with a subscription requirement gets.
        "requiredSubs": _count(criteria["requirements"].get("subs")),
        "benefitEdges": [
            {"benefit": _reward_benefit(reward)}
            for reward in (rewards if isinstance(rewards, list) else [])
            if isinstance(reward, dict)
        ],
        "self": {
            "isClaimed": claimed,
            "hasPreconditionsMet": True,
            "currentMinutesWatched": watched,
            "currentSubs": _count(group_self.get("currentSubs")),
            # Filled in by with_claim_instance_ids, which knows the viewer.
            "dropInstanceID": None,
        },
        REWARD_GROUP_KEY: {
            "id": str(group["id"]),
            "claimable": claimable,
            # Nothing more can be earned in the group as Twitch reports it.
            "finished": claimed or expired,
            "grants": grants,
            # The number in a repeating group's drop ID; None for a group
            # earned once.
            "repeat": repeat_number,
            "times": times,
            # The reward comes with the last repeat, not with each one.
            "complete_all": complete_all,
            "name": name,
            "next_start": next_start,
            # Twitch reports the repeat before this drop's as earned: the
            # drop stands for the one after it.
            "earned_before": earned_before,
            "categories": categories,
            # The lane the group is on, for lane_drop_selected to judge
            # again against the lanes selected when the drop is watched for.
            "lane": _drop_lane(group, choice_tracks),
        },
    }


def with_game_category(groups, game_tied) -> list:
    """A game-tied quest's reward groups (see campaign_from_reward_groups's
    game_tied), each group that names no category given the quest's game as
    its one category. A group whose criteria are no dict is left as it is,
    and so is every group of a sitewide quest (game_tied None) or of one
    whose game is not known ({}): for those, the "no_category" rule still
    applies. Copies only the groups it changes."""
    category = _game_category(game_tied)
    if category is None or not isinstance(groups, list):
        return groups
    filled = []
    for group in groups:
        criteria = group.get("progressCriteria") if isinstance(group, dict) else None
        if isinstance(criteria, dict) and not _group_categories(criteria):
            group = {
                **group,
                "progressCriteria": {**criteria, "categories": [dict(category)]},
            }
        filled.append(group)
    return filled


def _channel_limited_watch_group(group) -> bool:
    """Whether a reward group earns by watching (a WATCH requirement with
    minutes to watch) but only on channels it names by ID, which the
    conversion leaves out (the channel_limited rule): no category says where
    it counts, so the categories kept don't say where its campaign can't be
    earned (#709)."""
    criteria = _group_criteria(group)
    return (
        criteria.get("requirementType") == "WATCH"
        and _group_minutes_watched(criteria) > 0
        and bool(criteria.get("channels"))
    )


def campaign_from_reward_groups(
    campaign: object,
    now: Optional[datetime] = None,
    track_selections=None,
    game_tied=None,
) -> Optional[dict]:
    """Convert a reward campaign, as DropChannelCampaignsProgress or the
    dropsCampaign query sends it, into the Drop campaign shape, keeping only
    the reward groups watching can earn.

    game_tied is None for a sitewide quest. For one tied to a game (see
    game_tied_listing_game) it is that game as a category ({} when the
    listing names none): a group that names no category counts in that game
    (see with_game_category), and the result's WATCH_REWARD_KEY carries
    "game_tied" (True) and "game" (the category, or None). Readers take that
    to mean the quest counts only on the channels taking part (see
    QuestParticipation). In the trays seen so far Twitch's own groups name
    the game already, so the game is only a fallback.

    The result holds every watchable group, whatever category it counts in,
    and names the first category as its game. Readers that watch for it take
    one category's view of it (in_reward_category), since a group only earns
    in its own categories. Each drop's "self" is filled from the group's own
    progress. Without any (the
    dropsCampaign query sends none) every group reads as not started, which
    is only good for finding its categories: "progress_known" says which.

    track_selections (a TrackSelections, or a SelectedLanes taken from one)
    are the lanes selected on the account, which decide the groups on lanes
    (see _lane_left_out); the conversion reads them once. The campaign's
    laned tracks are noted in them whether or not it converts to anything,
    so that the account's selection on them is read: a quest whose groups
    are all on lanes converts to None until it is. Without any, no
    selection is known.

    Returns None when the campaign is malformed or has no group watching a
    category could earn."""
    if not isinstance(campaign, dict):
        return None
    campaign_id = campaign.get("id")
    start_at = campaign.get("startAt")
    end_at = campaign.get("endAt")
    if not campaign_id or not _parse_datetime(start_at) or not _parse_datetime(end_at):
        return None
    now = now or utc_now()
    groups = with_game_category(campaign.get("rewardGroups"), game_tied)
    selections = _snapshot_of(track_selections)
    if selections is not None:
        selections.note_groups(groups)
    # Read from every entry: one that is no group leaves the lanes unknown.
    choice_tracks = lane_choice_tracks(groups)
    groups = [group for group in groups or [] if isinstance(group, dict)]
    progress_known = any(isinstance(group.get("self"), dict) for group in groups)
    base = {
        "id": str(campaign_id),
        "name": campaign.get("name") or str(campaign_id),
        "startAt": start_at,
        "endAt": end_at,
    }
    _log_lane_waits(groups, base, choice_tracks, selections)
    drops = []
    for group in groups:
        drop = _reward_group_drop(
            group, base, progress_known, now, choice_tracks, selections
        )
        if drop is None:
            continue
        drops.append(drop)
        if progress_known and lane_drop_selected(drop, selections):
            _log_unreachable_repeats(group, base, now)
    # Every category watching can count in, including those of the groups
    # left out for now: a group Twitch reports no progress on can unlock
    # later, and its category is where that will show.
    categories_by_id: dict[str, dict] = {}
    for group in groups:
        for category in _watch_group_categories(group, choice_tracks, selections):
            categories_by_id.setdefault(category["id"], category)
    # A drop converted only for its claim (see _reward_group_drop) adds no
    # category: the campaign is watched for in, and read from, those
    # watching can count in. Its own names the game only when no group
    # counts anywhere, so that its claim is still stored and sent.
    watched_drops = [
        drop for drop in drops if lane_drop_selected(drop, selections) is True
    ]
    if not categories_by_id:
        for drop in drops:
            for category in drop[REWARD_GROUP_KEY]["categories"]:
                categories_by_id.setdefault(category["id"], category)
    if not categories_by_id:
        return None
    # The first category of a kept group names the game. A campaign whose
    # watch groups are all left out keeps its (empty) record: it says, on the
    # word of a channel listing, that nothing can be watched for right now.
    first = next(
        (
            category
            for drop in watched_drops
            for category in drop[REWARD_GROUP_KEY]["categories"][:1]
            if category["id"] in categories_by_id
        ),
        next(iter(categories_by_id.values())),
    )
    categories = [first] + [
        category
        for category in categories_by_id.values()
        if category["id"] != first["id"]
    ]
    # A group watching could earn that Twitch reports no progress on, while
    # it does on others: one left out above until something unlocks it.
    locked = progress_known and any(
        not isinstance(group.get("self"), dict)
        and _watch_group_categories(group, choice_tracks, selections)
        for group in groups
    )
    # Only on a game-tied quest's record, so a sitewide one's is as before.
    game_tied_marks = (
        {}
        if game_tied is None
        else {"game_tied": True, "game": _game_category(game_tied)}
    )
    return {
        **base,
        "status": "ACTIVE",
        "game": dict(categories[0]),
        # Any channel in the category counts toward a sitewide quest. Which
        # channels count toward a game-tied one is QuestParticipation's to
        # say, which this shape can't carry: readers check "game_tied".
        "allow": {"channels": None, "isEnabled": False},
        "summary": {"includesMWRequirement": True, "includesSubRequirement": False},
        "timeBasedDrops": drops,
        WATCH_REWARD_KEY: {
            "categories": categories,
            "progress_known": progress_known,
            "locked_groups": locked,
            # A watch group limited to channels by ID is left out (no
            # category says where it counts): the categories kept don't say
            # where the campaign can't be earned.
            "channel_limited_groups": any(
                _channel_limited_watch_group(group) for group in groups
            ),
            # Every track its groups name with a lane, those left out for
            # their lane included: what the miner follows the selection on
            # for a stored quest, whose drops may be on none of them.
            "lane_tracks": sorted(laned_tracks(groups)),
            # The lanes this conversion read on each of them, as
            # [known, lane] (see SelectedLanes.lane_of); None when it read
            # no selection at all. A stored record whose lanes were picked
            # since has its reads ordered (see Twitch.__order_stale_lane_reads).
            "converted_lanes": (
                None
                if selections is None
                else {
                    track: list(selections.lane_of(track))
                    for track in sorted(laned_tracks(groups))
                }
            ),
            **game_tied_marks,
        },
    }


def in_reward_category(campaign, category) -> dict:
    """The converted campaign as channels of one of its categories earn it:
    that category as its game, and only the drops that count there."""
    return {
        **campaign,
        "game": dict(category),
        "timeBasedDrops": [
            drop
            for drop in campaign.get("timeBasedDrops") or []
            if any(
                counted["id"] == category["id"]
                for counted in drop[REWARD_GROUP_KEY]["categories"]
            )
        ],
    }


def reward_category_views(campaign, game_slugs=None, slugify=None) -> list:
    """in_reward_category for every category of the converted campaign, or
    only for those whose slugified name is in game_slugs when it is given."""
    return [
        in_reward_category(campaign, category)
        for category in watch_reward_categories(campaign)
        if game_slugs is None
        or (
            slugify is not None
            and slugify(category["displayName"] or category["name"]) in game_slugs
        )
    ]


def with_reward_category(campaign, game_id=None, game_slugs=None, slugify=None):
    """in_reward_category for the category matching game_id, or else the
    first whose slugified name is in game_slugs. None when none matches."""
    categories = watch_reward_categories(campaign)
    if game_id not in [None, ""]:
        for category in categories:
            if category["id"] == str(game_id):
                return in_reward_category(campaign, category)
    views = (
        reward_category_views(campaign, game_slugs, slugify)
        if game_slugs is not None
        else []
    )
    return views[0] if views else None


def with_claim_instance_ids(campaign, user_id):
    """Fill in the claim ID of every drop waiting to be claimed, in place."""
    if not is_watch_reward_campaign(campaign) or user_id in [None, ""]:
        return campaign
    for drop in campaign.get("timeBasedDrops") or []:
        group = drop.get(REWARD_GROUP_KEY) if isinstance(drop, dict) else None
        if isinstance(group, dict) and group.get("claimable") is True:
            drop["self"]["dropInstanceID"] = reward_drop_instance_id(
                user_id, campaign["id"], group["id"]
            )
    return campaign


# Which channels take part in a game-tied quest (#563), as their trays
# (DropChannelCampaignsProgress) said. A quest tied to one game counts only on
# some of its channels: lurkloot saw the top Drops-enabled Fallout 76 stream's
# tray leave out a quest another channel's tray listed.
#
# A tray that lists the quest is trusted this long: only a listing this fresh
# makes a channel a new pick for the quest.
QUEST_TRAY_LISTED_FRESH_SECONDS = 5 * 60
# How old a tray listing may be for the category evaluation to still publish
# its channel in a game-tied quest's allow-list (Twitch.__published_quest_logins),
# while no newer answer left the quest out and the channel still counts as
# live. The search finds a participant and asks for a category refresh, but
# the refresh's inventory, listing and detail work can take longer than
# QUEST_TRAY_LISTED_FRESH_SECONDS: held to that, the listing would expire
# before the refresh publishes it, and the channel would never be added. Once
# the channel is tracked, the Drops path re-reads its tray every couple of
# minutes, which keeps the five-minute rule meaningful for picking a channel
# to watch.
QUEST_PUBLISH_LISTING_SECONDS = 30 * 60
# A tray that answered without the quest is trusted this long: the channel is
# neither watched for the quest nor read again for it until then.
QUEST_TRAY_ABSENT_FRESH_SECONDS = 60 * 60
# How long any tray observation is kept. A listing past
# QUEST_TRAY_LISTED_FRESH_SECONDS keeps the channel already watched for the
# quest (its re-read is pending, or failed) until then, and no longer.
QUEST_TRAY_KEEP_SECONDS = 60 * 60
# How often, at most, recording a tray answer also forgets the observations
# older than QUEST_TRAY_KEEP_SECONDS (see QuestParticipation.record_tray).
QUEST_TRAY_EXPIRY_SWEEP_SECONDS = 60
# How long after its listing's end a quest's word (game-tied or sitewide) is
# kept (see QuestParticipation.forget_ended). A listing that leaves a quest
# out says nothing of it: the word is kept until the quest has ended.
QUEST_WORD_GRACE_SECONDS = 24 * 60 * 60
# The search for the channels taking part in each game-tied quest
# (Twitch.run_game_tied_quest_search) runs from the miner's main loop, and
# serves a quest again no sooner than this after it last did.
QUEST_SEARCH_INTERVAL_SECONDS = 60
# How often, at most, one game-tied quest asks for a category refresh: a run
# of the search asks for one when a live channel taking part in the quest is
# not tracked by the miner. A refresh that does not add it (a lookup failed,
# or discovery left it out for now) is asked again this long after.
QUEST_REFRESH_ASK_SECONDS = 10 * 60
# How long the search leaves a quest alone after a read for it failed (a
# tray, or its game's Drops-enabled directory), or when it had no channel
# left to read; and how long it passes over a channel whose tray read failed
# for a quest, so the next run reads the channels after it.
QUEST_TRAY_RETRY_SECONDS = 10 * 60
# How long the search reuses a game's Drops-enabled directory it loaded.
QUEST_DIRECTORY_FRESH_SECONDS = 60
# The most trays one run of the search reads, planned round-robin over the
# quests due a read (QuestParticipation.plan_reads): a quest no tray lists
# can't use up every read.
QUEST_TRAY_READS_PER_REFRESH = 4
# How many channels of the game's Drops-enabled directory, in its order, are
# candidates for those reads (after the channels known to list the quest).
QUEST_TRAY_DIRECTORY_CANDIDATES = 30

# What QuestParticipation.state says of a (channel, quest) pair.
TRAY_LISTED = "listed"  # listed within QUEST_TRAY_LISTED_FRESH_SECONDS
TRAY_LISTED_STALE = "listed_stale"  # listed, longer ago (kept, see above)
TRAY_ABSENT = "absent"  # left out within QUEST_TRAY_ABSENT_FRESH_SECONDS


class QuestParticipation:
    """The game-tied quests the account's listings named (by campaign ID,
    with their game), the newest listing word on each quest (game-tied or
    sitewide, by the listing's request order; see note_sitewide) and, for
    each (channel ID, quest ID), what the newest
    tray answer of the channel said: listed or not, when that was taken (the
    clock's time) and the request order of the answer, so an older answer
    that lands later never replaces a newer one, a listing or an absence. A
    tray read that failed, or that answered with a null list, is recorded
    nowhere.

    A tray answer is taken as an absence of a quest only when it can say
    so (see record_tray): the quest was registered (noted game-tied) by a
    listing or record requested before the tray was, so a tray request sent
    before the quest opened can't hide it; and the channel was streaming the
    quest's game when read, so an absence taken while it streamed another
    game doesn't outlast a switch to the quest's.

    Each Twitch (account) owns one, and the channel-listing parser reads the
    quests from it. Every field is read and changed under its lock, a leaf
    lock: it calls only the clock under it, so pass it only time.monotonic
    (or a test clock) and plain strings, ints and dicts.

    Observations older than QUEST_TRAY_KEEP_SECONDS are forgotten by the
    store itself, at most every QUEST_TRAY_EXPIRY_SWEEP_SECONDS, as tray
    answers are recorded (see record_tray). A quest's word is kept until
    QUEST_WORD_GRACE_SECONDS after the quest's end (see forget_ended), not
    dropped when a listing leaves the quest out: a listing requested before
    the word was taken can finish after it, and only a newer listing's word
    changes it."""

    __slots__ = (
        "_lock",
        "_clock",
        "_games",
        "_registered",
        "_words",
        "_watch_time",
        "_ends",
        "_seen",
        "_turn",
        "_swept_at",
    )

    def __init__(self, clock=time.monotonic):
        self._lock = threading.Lock()
        self._clock = clock
        # {quest ID: its game as a category, or {} when not named}.
        self._games: dict = {}
        # {quest ID: the request order it was registered (noted game-tied)
        # as, the lowest one known while it stays registered; 0 when that
        # is not known}: a tray answer requested before it says nothing of
        # the quest's absence (see record_tray).
        self._registered: dict = {}
        # {quest ID: (request order, game-tied)}: the newest listing word on
        # whether the quest is tied to one game (isSitewide false) or
        # sitewide (true), with the request order of its listing.
        self._words: dict = {}
        # {quest ID: (request order, asks for watch time)}: explicit listing
        # requirements only; bootstrap refreshes need the newest such word.
        self._watch_time: dict = {}
        # {quest ID: when it ends, as a Unix time}, when a listing or stored
        # record said (see forget_ended).
        self._ends: dict = {}
        # {(channel ID, quest ID): (listed, taken at, request order, login)}.
        self._seen: dict = {}
        # Which due quest the next plan_reads starts its round with.
        self._turn = 0
        # When record_tray last forgot expired observations (clock time).
        self._swept_at = None

    def _forget_expired(self, now) -> None:
        """Forget every observation older than QUEST_TRAY_KEEP_SECONDS.
        Called with the lock held."""
        for key in [
            key
            for key, seen in self._seen.items()
            if now - seen[1] >= QUEST_TRAY_KEEP_SECONDS
        ]:
            del self._seen[key]

    def _word_is_older(self, key, order) -> bool:
        """Whether a listing word requested as order is older than the one
        taken for the quest (see _words). Called with the lock held."""
        word = self._words.get(key)
        return word is not None and word[0] >= order

    def _note_end(self, key, ends_at) -> None:
        """Keep when the quest ends (a Unix time; None changes nothing).
        Called with the lock held."""
        if ends_at is not None:
            self._ends[key] = float(ends_at)

    def _note_registered(self, key, order) -> None:
        """The quest is registered (noted game-tied) as of request order
        (None when not known: 0 for a quest not registered yet, else no
        change): keep the lowest order known while it stays registered (see
        _registered). Called with the lock held."""
        current = self._registered.get(key)
        if order is None:
            if current is None:
                self._registered[key] = 0
        elif current is None or order < current:
            self._registered[key] = order

    def note_game_tied(
        self,
        campaign_id,
        game=None,
        order=None,
        ends_at=None,
        registered_order=None,
    ) -> None:
        """Note a quest as tied to a game (game as a category, or {} or
        None when not known; a known game is not replaced by none), ending
        at ends_at (a Unix time, or None when not known; see forget_ended).
        The quest counts as registered as of order, or, without one, as of
        registered_order (the request order of the answer a stored record
        came from), or of 0 when neither is given (see record_tray).

        order is the request order of the listing that said so. A listing
        requested before the newest word taken (see note_sitewide) changes
        nothing. Without an order (a stored record's mark, which may have
        been converted before the newest listing was taken), it never
        overrides a listing's word: with one that the quest is sitewide it
        changes nothing, and with one that it is game-tied it only fills in
        the game and end the listing did not name."""
        if campaign_id in [None, ""]:
            return
        key = str(campaign_id)
        category = _game_category(game) or {}
        with self._lock:
            if order is None:
                word = self._words.get(key)
                if word is not None:
                    if not word[1]:
                        return
                    if key not in self._ends:
                        self._note_end(key, ends_at)
                    if category and not self._games.get(key):
                        self._games[key] = category
                    if key in self._games:
                        self._note_registered(key, registered_order)
                    return
            elif self._word_is_older(key, order):
                return
            else:
                self._words[key] = (order, True)
            self._note_end(key, ends_at)
            self._note_registered(key, order if order is not None else registered_order)
            current = self._games.get(key)
            if current and not category:
                return
            self._games[key] = category

    def note_sitewide(self, campaign_id, order=None, ends_at=None) -> bool:
        """A listing requested as order says the quest is sitewide: forget
        it was game-tied, with what its channels' trays said, unless a
        listing requested after it said otherwise. Without an order it is
        taken as the newest word. ends_at is as for note_game_tied. Returns
        whether it was taken."""
        key = str(campaign_id)
        with self._lock:
            if order is not None and self._word_is_older(key, order):
                return False
            word = self._words.get(key)
            self._words[key] = (
                order if order is not None else (word[0] if word else 0),
                False,
            )
            self._note_end(key, ends_at)
            self._games.pop(key, None)
            self._registered.pop(key, None)
            for seen in [seen for seen in self._seen if seen[1] == key]:
                del self._seen[seen]
        return True

    def forget_ended(self, now) -> None:
        """Forget every quest that ended more than QUEST_WORD_GRACE_SECONDS
        before now (a Unix time, the caller's wall clock: this store's own
        clock is monotonic): its word, its game and what its channels'
        trays said. A quest whose end is not known is kept: the store holds
        the handful of quests the account's listings named."""
        with self._lock:
            ended = [
                key
                for key, ends_at in self._ends.items()
                if now - ends_at > QUEST_WORD_GRACE_SECONDS
            ]
            for key in ended:
                self._games.pop(key, None)
                self._registered.pop(key, None)
                self._words.pop(key, None)
                self._watch_time.pop(key, None)
                del self._ends[key]
            ended_keys = set(ended)
            for seen in [seen for seen in self._seen if seen[1] in ended_keys]:
                del self._seen[seen]

    def sitewide(self, campaign_id) -> bool:
        """Whether the newest listing word on the quest says it is sitewide
        (see note_sitewide): a stored record's game-tied mark is stale then,
        and is neither kept nor taken from it."""
        with self._lock:
            word = self._words.get(str(campaign_id))
            return word is not None and not word[1]

    def game_tied(self, campaign_id) -> Optional[dict]:
        """The quest's game (a copy; {} when not known) when it is noted as
        game-tied, else None."""
        with self._lock:
            game = self._games.get(str(campaign_id))
            return None if game is None else dict(game)

    def game_tied_ids(self) -> frozenset:
        with self._lock:
            return frozenset(self._games)

    def note_watch_time(self, campaign_id, watching, order, ends_at=None) -> None:
        """Keep explicit listing requirements by send order for bootstrap
        refreshes only. Missing requirements make no observation. This does
        not change classification or existing records' eligibility."""
        key = str(campaign_id)
        with self._lock:
            current = self._watch_time.get(key)
            if current is None or order > current[0]:
                self._watch_time[key] = (order, watching)
                if key not in self._ends:
                    self._note_end(key, ends_at)

    def listed_game_tied(self) -> dict:
        """{quest ID: (its game (a copy; {} when not named), when it ends
        as a Unix time or None when no listing or record said)} for every
        quest whose newest listing word ties it to a game, unless its newest
        explicit requirements say it no longer asks for watch time. Only a
        listing gives a word (see note_game_tied): a stored record's mark
        alone doesn't count here."""
        with self._lock:
            return {
                key: (dict(self._games.get(key) or {}), self._ends.get(key))
                for key, word in self._words.items()
                if word[1]
                and key in self._games
                and self._watch_time.get(key, (0, True))[1]
            }

    def record_tray(
        self, channel_id, login, listed_ids, order, absent_game_id=None
    ) -> list:
        """Take a tray answer from channel_id (its login, or None),
        requested as order (from the same counter as the listings' orders):
        every game-tied quest noted is listed there when its ID is in
        listed_ids. A quest left out is taken as absent only when both hold:
        - it was registered (see _registered) as of an order before this
          answer's: a tray request sent before a listing that learned of a
          newly opened quest says nothing of that quest;
        - its game is absent_game_id, the game the channel was streaming
          when read (None when not known: no absence is taken). What a tray
          says of another game's quest wouldn't outlast the channel
          switching to that game.
        Otherwise what is known of the pair stays as it is. An answer
        requested before the one already taken for a pair changes nothing
        for it. Returns the [(quest ID, listed)] it took.

        Then, when QUEST_TRAY_EXPIRY_SWEEP_SECONDS have passed since it last
        did, it forgets every observation older than QUEST_TRAY_KEEP_SECONDS,
        so channel listings never grow the store without bound."""
        if channel_id in [None, ""]:
            return []
        channel_id = str(channel_id)
        listed_ids = {str(campaign_id) for campaign_id in listed_ids or ()}
        taken = []
        with self._lock:
            now = self._clock()
            absent_game_id = (
                None if absent_game_id in [None, ""] else str(absent_game_id)
            )
            for campaign_id in sorted(self._games):
                key = (channel_id, campaign_id)
                current = self._seen.get(key)
                if current is not None and current[2] >= order:
                    continue
                listed = campaign_id in listed_ids
                if not listed and (
                    absent_game_id is None
                    or str(self._games[campaign_id].get("id") or "") != absent_game_id
                    or self._registered.get(campaign_id, 0) >= order
                ):
                    continue
                self._seen[key] = (
                    listed,
                    now,
                    order,
                    login or (current[3] if current is not None else None),
                )
                taken.append((campaign_id, listed))
            if (
                self._swept_at is None
                or now - self._swept_at >= QUEST_TRAY_EXPIRY_SWEEP_SECONDS
            ):
                self._swept_at = now
                self._forget_expired(now)
        return taken

    def note_logins(self, channels) -> None:
        """Fill in the login of the channels ([(channel ID, login)]) whose
        observations were taken without one: a login is what an allow-list
        names."""
        logins = {
            str(channel_id): login for channel_id, login in channels or () if login
        }
        if not logins:
            return
        with self._lock:
            for key, seen in list(self._seen.items()):
                if seen[3] is None and key[0] in logins:
                    self._seen[key] = seen[:3] + (logins[key[0]],)

    def _state(self, key, now) -> Optional[str]:
        seen = self._seen.get(key)
        if seen is None:
            return None
        age = now - seen[1]
        if seen[0]:
            if age < QUEST_TRAY_LISTED_FRESH_SECONDS:
                return TRAY_LISTED
            return TRAY_LISTED_STALE if age < QUEST_TRAY_KEEP_SECONDS else None
        return TRAY_ABSENT if age < QUEST_TRAY_ABSENT_FRESH_SECONDS else None

    def state(self, channel_id, campaign_id) -> Optional[str]:
        """TRAY_LISTED, TRAY_LISTED_STALE or TRAY_ABSENT for what the newest
        tray answer of the channel said of the quest, or None when nothing
        known is recent enough to count."""
        with self._lock:
            return self._state((str(channel_id), str(campaign_id)), self._clock())

    def eligible(self, channel_id, campaign_id, current=False) -> bool:
        """Whether watching the channel counts toward the game-tied quest:
        its tray listed the quest within QUEST_TRAY_LISTED_FRESH_SECONDS,
        or, for the channel already watched for it (current), listed it
        last, however long ago that is kept. A fresh absence ends that."""
        state = self.state(channel_id, campaign_id)
        return state == TRAY_LISTED or (current and state == TRAY_LISTED_STALE)

    def eligible_login(self, login, campaign_id, current=False) -> bool:
        """eligible for the channel known by login: what the newest tray
        answer taken under that login said of the quest. False when none
        was taken under it (an answer taken without a login names no one)."""
        login = str(login or "").strip().lower()
        if not login:
            return False
        campaign_id = str(campaign_id)
        with self._lock:
            now = self._clock()
            newest = max(
                (
                    (seen[2], key)
                    for key, seen in self._seen.items()
                    if key[1] == campaign_id
                    and str(seen[3] or "").strip().lower() == login
                ),
                default=None,
            )
            state = None if newest is None else self._state(newest[1], now)
        return state == TRAY_LISTED or (current and state == TRAY_LISTED_STALE)

    def _holds_progress(self, key, now, after_order) -> bool:
        """Whether the observation of key is a listing within
        QUEST_TRAY_LISTED_FRESH_SECONDS that holds the quest's progress:
        with after_order (a request order) given, only an answer requested
        after it does. A lane picked on the quest needs progress read after
        the pick (see Twitch.__order_lane_reads); a listing from before it
        holds only the groups of the lane selected then. Called with the
        lock held."""
        if self._state(key, now) != TRAY_LISTED:
            return False
        return after_order is None or self._seen[key][2] > after_order

    def listing_channels(
        self, campaign_id, after_order=None, listed_within=None
    ) -> list:
        """[(channel ID, login, fresh)] for the channels whose newest tray
        answer listed the quest, newest answer first; fresh says whether it
        is within QUEST_TRAY_LISTED_FRESH_SECONDS, and, with after_order
        given, whether it was requested after that order too (see
        _holds_progress). With listed_within (seconds) given, fresh says
        instead whether it is within that long (see
        QUEST_PUBLISH_LISTING_SECONDS), after_order aside."""
        campaign_id = str(campaign_id)
        with self._lock:
            now = self._clock()
            found = [
                (
                    seen[2],
                    key[0],
                    seen[3],
                    (
                        self._holds_progress(key, now, after_order)
                        if listed_within is None
                        else now - seen[1] < listed_within
                    ),
                )
                for key, seen in self._seen.items()
                if key[1] == campaign_id
                and self._state(key, now) in (TRAY_LISTED, TRAY_LISTED_STALE)
            ]
        found.sort(key=lambda entry: entry[0], reverse=True)
        return [(channel_id, login, fresh) for _, channel_id, login, fresh in found]

    def fresh_listing_seconds(self, campaign_id, after_order=None) -> Optional[float]:
        """How long, in seconds, until no tray answer taken under a login
        lists the quest within QUEST_TRAY_LISTED_FRESH_SECONDS any more, or
        None when none does now: while one does, it holds the quest's
        progress and its channel, and no tray is read for it. With
        after_order given, only answers requested after it count (see
        _holds_progress)."""
        campaign_id = str(campaign_id)
        with self._lock:
            now = self._clock()
            left = [
                QUEST_TRAY_LISTED_FRESH_SECONDS - (now - seen[1])
                for key, seen in self._seen.items()
                if key[1] == campaign_id
                and seen[3]
                and self._holds_progress(key, now, after_order)
            ]
        return max(left) if left else None

    def has_unread(self, campaign_id, channels) -> bool:
        """Whether any of channels ([(channel ID, login)], a quest's
        candidates) has no fresh answer for the quest: neither a fresh
        absence nor a fresh listing (see _passed_over), so its tray is
        still to be read."""
        campaign_id = str(campaign_id)
        with self._lock:
            now = self._clock()
            return any(
                channel_id not in [None, ""]
                and not self._passed_over((str(channel_id), campaign_id), now, None)
                for channel_id, _ in channels or ()
            )

    def _passed_over(self, key, now, after_order) -> bool:
        """Whether plan_reads passes the observation's channel over for its
        quest: its tray freshly left the quest out, or freshly listed it in
        an answer that holds the quest's progress (see _holds_progress).
        Called with the lock held."""
        return self._state(key, now) == TRAY_ABSENT or self._holds_progress(
            key, now, after_order
        )

    def plan_reads(
        self,
        candidates,
        budget=QUEST_TRAY_READS_PER_REFRESH,
        after_orders=None,
    ) -> list:
        """The trays to read now, at most budget: [(channel ID, login)].
        candidates are {quest ID: [(channel ID, login)]}, every due quest's
        candidates in the order to try them, planned together: the quests
        take turns, one read each per round, starting one quest later than
        the last plan (a cursor kept here, under the lock), so no quest can
        use up the reads of a run, and with more due quests than reads
        each still gets a turn within a few plans. A channel whose tray
        listed the quest freshly, or freshly left it out, is passed over. A
        channel already planned for another quest answers for this one too
        (a tray lists all of its campaigns): that is this quest's turn.

        after_orders, {quest ID: request order} when given, names the
        quests whose progress must be read after that order (a lane was
        picked on them): a fresh listing requested before it holds no such
        progress, so its channel is read again."""
        after_orders = {
            str(campaign_id): order
            for campaign_id, order in (after_orders or {}).items()
        }
        if budget <= 0:
            return []
        with self._lock:
            now = self._clock()
            ids = sorted(str(campaign_id) for campaign_id in candidates)
            if not ids:
                return []
            start = self._turn % len(ids)
            self._turn += 1
            order = ids[start:] + ids[:start]
            queues = {
                campaign_id: [
                    (str(channel_id), login)
                    for channel_id, login in candidates.get(campaign_id) or ()
                    if channel_id not in [None, ""]
                ]
                for campaign_id in order
            }
            planned: list = []
            planned_ids: set = set()
            while len(planned) < budget and any(queues.values()):
                for campaign_id in order:
                    if len(planned) >= budget:
                        break
                    queue = queues[campaign_id]
                    while queue:
                        channel_id, login = queue.pop(0)
                        if channel_id in planned_ids:
                            break
                        if self._passed_over(
                            (channel_id, campaign_id),
                            now,
                            after_orders.get(campaign_id),
                        ):
                            continue
                        planned.append((channel_id, login))
                        planned_ids.add(channel_id)
                        break
        return planned


class QuestSearch:
    """What the search for the channels taking part in the game-tied quests
    (#563, Twitch.run_game_tied_quest_search) keeps from one run to the
    next:

    - when each quest is next served (clock time; a quest with none is
      served at the next run it is due);
    - when a tray read made for a quest failed, by (quest ID, channel ID):
      that channel is passed over for the quest for QUEST_TRAY_RETRY_SECONDS
      and at the quest's next serving, however late that comes (see
      skipped_channels), so that serving reads the channels after it;
    - when a tray read made for a quest answered without it while the
      channel was not known to stream the quest's game, by (quest ID,
      channel ID): such a tray records no absence (see
      QuestParticipation.record_tray), so the search passes that channel
      over for the quest until it is known to stream the game again, or for
      QUEST_TRAY_KEEP_SECONDS (see unplaced_channels); else channels that
      left the game would take every read of the quest;
    - each game's Drops-enabled directory as last loaded, by game ID:
      (loaded at, [(channel ID, login)]), the list None when it failed to
      load, which says nothing of which channels are live;
      Kept with it: whether the loader found the whole directory (see
      Twitch.__get_drops_enabled_directory), and what the Helix live lookup
      said, since that load, of channels taking part that the directory
      left out (login: live in the game or not): whole or not, it lists
      only channels with the Drops tag, which a quest does not need;
    - when each quest last asked for a category refresh, so it asks at most
      once every QUEST_REFRESH_ASK_SECONDS (see take_refresh), also while
      no category evaluation has stored it.

    Each Twitch owns one. Every field is read and changed under its lock, a
    leaf lock: only the clock is called under it, so pass it only
    time.monotonic (or a test clock), and plain strings, numbers, lists and
    frozensets."""

    __slots__ = (
        "_lock",
        "_clock",
        "_next",
        "_failed",
        "_unplaced",
        "_directories",
        "_asked",
    )

    def __init__(self, clock=time.monotonic):
        self._lock = threading.Lock()
        self._clock = clock
        self._next: dict = {}
        self._failed: dict = {}
        # (quest ID, channel ID): the clock time of the read
        self._unplaced: dict = {}
        self._directories: dict = {}
        # quest ID: the clock time it last asked for a category refresh
        self._asked: dict = {}

    def now(self) -> float:
        return self._clock()

    def waiting(self, campaign_id, now) -> bool:
        """Whether the quest is not to be served before a later run."""
        with self._lock:
            next_at = self._next.get(str(campaign_id))
        return next_at is not None and now < next_at

    def schedule(self, campaign_id, at) -> None:
        with self._lock:
            self._next[str(campaign_id)] = at

    def note_failed_read(self, campaign_id, channel_id, now) -> None:
        with self._lock:
            # (failed at, whether a serving of the quest passed it over yet)
            self._failed[(str(campaign_id), str(channel_id))] = (now, False)

    def skipped_channels(self, campaign_id, now) -> set:
        """The channels a serving of the quest now passes over: those whose
        tray read for it failed within QUEST_TRAY_RETRY_SECONDS of now, or
        that no serving has passed over since their read failed. A quest
        whose reads failed waits QUEST_TRAY_RETRY_SECONDS itself, so a
        failure is passed over at its next serving even when that comes
        after the failure's own wait: else the same failing channels would
        take every read of it. Call once per serving."""
        campaign_id = str(campaign_id)
        with self._lock:
            skipped = set()
            for key, (failed_at, passed_over) in list(self._failed.items()):
                if now - failed_at >= QUEST_TRAY_RETRY_SECONDS and passed_over:
                    del self._failed[key]
                elif key[0] == campaign_id:
                    skipped.add(key[1])
                    self._failed[key] = (failed_at, True)
            return skipped

    def note_unplaced_read(self, campaign_id, channel_id, now) -> None:
        with self._lock:
            self._unplaced[(str(campaign_id), str(channel_id))] = now

    def unplaced_channels(self, campaign_id, now) -> set:
        """The channels whose tray, read for the quest within
        QUEST_TRAY_KEEP_SECONDS of now, answered without it while they were
        not known to stream its game (see note_unplaced_read). The search
        passes them over for the quest while they still aren't; older ones
        are forgotten."""
        campaign_id = str(campaign_id)
        with self._lock:
            unplaced = set()
            for key, read_at in list(self._unplaced.items()):
                if now - read_at >= QUEST_TRAY_KEEP_SECONDS:
                    del self._unplaced[key]
                elif key[0] == campaign_id:
                    unplaced.add(key[1])
            return unplaced

    def directory(self, game_id) -> Optional[tuple]:
        """(loaded at, [(channel ID, login)] or None, whether that is the
        whole directory, {login: live in the game} from the live lookups
        since) as the game's directory was last loaded, or None when it
        never was."""
        with self._lock:
            entry = self._directories.get(str(game_id))
            if entry is None:
                return None
            loaded_at, channels, complete, checked = entry
            return (
                loaded_at,
                None if channels is None else list(channels),
                complete,
                dict(checked),
            )

    def note_directory(self, game_id, now, channels, complete=False) -> None:
        """The game's directory as loaded now: [(channel ID, login)], or
        None when it failed to load; complete when the loader found all of
        it. The live lookups made against the one before are forgotten."""
        with self._lock:
            self._directories[str(game_id)] = (
                now,
                None if channels is None else list(channels),
                channels is not None and bool(complete),
                {},
            )

    def note_live_checks(self, game_id, loaded_at, checked) -> None:
        """What a live lookup said ({login: live in the game}) of channels
        the game's directory, loaded at loaded_at, left out. Dropped when
        the directory was loaded again since."""
        with self._lock:
            entry = self._directories.get(str(game_id))
            if entry is not None and entry[0] == loaded_at:
                entry[3].update(checked)

    def take_refresh(self, campaign_id, now) -> bool:
        """Whether a run at now, which found a live channel taking part in
        the quest that the miner does not track, or found the quest named
        game-tied by a listing with no stored record, is to ask for a
        category refresh: the quest did not ask within
        QUEST_REFRESH_ASK_SECONDS before now, for either reason. Taken, now
        is its last ask."""
        campaign_id = str(campaign_id)
        with self._lock:
            asked_at = self._asked.get(campaign_id)
            if asked_at is not None and now - asked_at < QUEST_REFRESH_ASK_SECONDS:
                return False
            self._asked[campaign_id] = now
            return True

    def forget_others(self, campaign_ids) -> None:
        """Forget the quests that are not in campaign_ids (those the search
        still serves, and those a listing names game-tied that no category
        evaluation stored yet, whose last ask is kept): ended, finished or
        no longer covered."""
        keep = {str(campaign_id) for campaign_id in campaign_ids}
        with self._lock:
            for store in (self._next, self._asked):
                for key in [key for key in store if key not in keep]:
                    del store[key]
            for failures in (self._failed, self._unplaced):
                for key in [key for key in failures if key[0] not in keep]:
                    del failures[key]
