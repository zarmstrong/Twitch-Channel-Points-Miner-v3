from datetime import datetime
from enum import Enum, auto
from typing import Optional

from TwitchChannelPointsMiner.classes.entities.Drop import Drop, utc_now
from TwitchChannelPointsMiner.classes.entities.RewardCampaign import (
    REWARD_GROUP_KEY,
    campaign_from_reward_groups,
    lane_is_selected,
    watch_reward_categories,
)
from TwitchChannelPointsMiner.classes.Settings import Settings

# The reward group statuses that say the account has watched all a group
# asks for: its reward is claimable, or already claimed.
CLAIMABLE_GROUP_STATUS = "CLAIMABLE"
CLAIMED_GROUP_STATUSES = frozenset(["CLAIMED", "FULFILLED"])
FINISHED_GROUP_STATUSES = CLAIMED_GROUP_STATUSES | {CLAIMABLE_GROUP_STATUS}
# The reward distribution types Twitch holds until a game account is linked.
# A claimable reward of any other type that reports no linked account is
# left to the inventory and its claim.
LINK_GATED_DISTRIBUTION_TYPES = frozenset(["CODE"])
# Marks a drop converted from such a group. Its value is a dict:
# {"status": the group's status, "account_link_url": where to link the game
# account when a claimable reward needs one that isn't linked, else None}.
FINISHED_GROUP_KEY = "_reward_group_finished"
# Marks a campaign converted from a channel's progress listing whose every
# reward group, including the ones the conversion skips, reports a
# CLAIMED_GROUP_STATUSES status. Its timeBasedDrops cannot say so: they leave
# out the groups the miner does not model.
CAMPAIGN_CLAIMED_KEY = "_every_reward_group_claimed"


def _every_reward_group_claimed(groups) -> bool:
    """Whether a progress listing's reward groups are all claimed for good.
    A repeatable group can be earned again, so it never counts as claimed."""
    if not isinstance(groups, list) or not groups:
        return False
    for group in groups:
        if not isinstance(group, dict):
            return False
        criteria = group.get("progressCriteria")
        if isinstance(criteria, dict) and criteria.get("isRepeatable") is True:
            return False
        group_self = group.get("self")
        if not isinstance(group_self, dict):
            return False
        if group_self.get("status") not in CLAIMED_GROUP_STATUSES:
            return False
    return True


def parse_datetime(datetime_str):
    for fmt in ("%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            return datetime.strptime(datetime_str, fmt)
        except ValueError:
            continue
    raise ValueError(f"time data '{datetime_str}' does not match format")


class CampaignChannelScope(Enum):
    """Which channels can earn a Drop campaign, as far as the miner knows."""

    OPEN = auto()  # Any channel streaming the game.
    RESTRICTED = auto()  # Only the channels on its allow-list.
    UNKNOWN = auto()  # Its channel list was never loaded.


def _campaign_channel_entries(campaign: dict) -> list:
    """The raw entries of the campaign's own "channels" list, else of
    Twitch's allow block."""
    channels = campaign.get("channels")
    if channels is None:
        allow = campaign.get("allow")
        channels = allow.get("channels") if isinstance(allow, dict) else None
    return channels or []


def campaign_channel_logins(campaign: dict) -> list:
    """The campaign's allow-listed logins, lowercased and in allow-list order,
    from its own "channels" list or Twitch's allow block."""
    logins: dict[str, None] = {}
    for channel in _campaign_channel_entries(campaign):
        # Whatever the record holds until str() below.
        login: object
        if isinstance(channel, str):
            login = channel
        elif isinstance(channel, dict):
            login = channel.get("name") or channel.get("login")
        else:
            continue
        login = str(login or "").lower().strip()
        if login:
            logins.setdefault(login, None)
    return list(logins)


def campaign_channel_scope(campaign) -> tuple:
    """(scope, allow-listed logins) of a campaign record from any source; the
    logins are empty unless the scope is RESTRICTED.

    A twitchdrops.app catalog record says outright whether it is open to all
    channels (all_channels), and so do Twitch's own campaigns once stored in
    active_drop_campaigns; one that is not open yet names no channel was
    stored without its channel list. Otherwise a record naming channels is
    restricted, and one carrying a "channels" list or Twitch's allow block
    without any is open: Twitch sends {"channels": null} for a game-wide
    campaign. A record with neither, such as a dashboard summary or a
    campaign whose details failed to load, says nothing about who can earn
    it, and neither does a channel list with no login the miner can read."""
    if not isinstance(campaign, dict):
        return CampaignChannelScope.UNKNOWN, []
    all_channels = campaign.get("all_channels")
    if all_channels is True:
        return CampaignChannelScope.OPEN, []
    logins = campaign_channel_logins(campaign)
    if logins:
        return CampaignChannelScope.RESTRICTED, logins
    if all_channels is False or _campaign_channel_entries(campaign):
        return CampaignChannelScope.UNKNOWN, []
    if isinstance(campaign.get("channels"), list):
        return CampaignChannelScope.OPEN, []
    if isinstance(campaign.get("allow"), dict):
        return CampaignChannelScope.OPEN, []
    return CampaignChannelScope.UNKNOWN, []


def campaign_includes_watch_requirement(campaign) -> Optional[bool]:
    """Whether Twitch says any of the campaign's drops needs watch time
    (summary.includesMWRequirement), or None when it did not say.

    Only DropsHighlightService_AvailableDrops sends the summary. False means
    watching cannot earn the campaign; True does not mean the account can,
    since a drop may also need a subscription."""
    if not isinstance(campaign, dict):
        return None
    summary = campaign.get("summary")
    if not isinstance(summary, dict):
        return None
    includes_watch_requirement = summary.get("includesMWRequirement")
    if isinstance(includes_watch_requirement, bool):
        return includes_watch_requirement
    return None


def _int_or_zero(value) -> int:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return 0


def campaign_from_channel_progress(
    campaign, track_selections=None, game_tied_quests=None
) -> Optional[dict]:
    """Convert one item of Twitch's DropChannelCampaignsProgress
    data.channelDropCampaignsProgress list into the DropCampaignDetails /
    listing shape the rest of the miner reads.

    The TV-client login gets this data while DropCampaignDetails returns null
    (#223), so the channel's drops listing is built from it. Track/lane and
    repeatable reward groups, and groups whose requirementType is neither
    WATCH nor SUB, are skipped: the miner does not model them.
    A group's "self" is not copied: its status is unreliable (unstarted
    campaigns report IN_PROGRESS with currentMinutesWatched null), and
    inventory supplies progress elsewhere. A status that says the group is
    finished (FINISHED_GROUP_STATUSES) is the exception: the inventory never
    lists some campaigns, such as one whose code reward waits for a game
    account link, so the drop of such a group carries FINISHED_GROUP_KEY
    instead. Returns None when the campaign is
    malformed or no reward group is kept.

    A campaign without a game that watching a category can earn is a sitewide
    reward campaign (a quest), which campaign_from_reward_groups converts
    instead: its repeatable groups are kept, and "self" is its only source of
    progress. track_selections, the lanes selected on the account (a
    RewardCampaign.TrackSelections), are passed on to it.

    So is a quest tied to one game (#563): it has a game, and the tray does
    not say it is a quest (no isSitewide there), but the account's listing
    does. game_tied_quests (a RewardCampaign.QuestParticipation, or None)
    knows those by ID; one it knows is converted as a game-tied quest, or
    left out (None) when nothing in it can be earned by watching, and never
    read as a Drop campaign of its game. So is one the newest listing calls
    sitewide while the tray still names a game (a quest Twitch turned
    sitewide): converted as a sitewide quest, keeping its progress."""
    if not isinstance(campaign, dict):
        return None
    known = game_tied_quests is not None and campaign.get("id") not in [None, ""]
    game_tied = game_tied_quests.game_tied(campaign["id"]) if known else None
    if game_tied is not None:
        return campaign_from_reward_groups(
            campaign,
            track_selections=track_selections,
            # The listing's game, else the tray's own.
            game_tied=game_tied or campaign.get("game") or {},
        )
    if known and campaign.get("game") and game_tied_quests.sitewide(campaign["id"]):
        return campaign_from_reward_groups(campaign, track_selections=track_selections)
    if "game" in campaign and not campaign["game"]:
        reward_campaign = campaign_from_reward_groups(
            campaign, track_selections=track_selections
        )
        if reward_campaign is not None:
            return reward_campaign
    campaign_id = campaign.get("id")
    start_at = campaign.get("startAt")
    end_at = campaign.get("endAt")
    if not campaign_id or not start_at or not end_at:
        return None
    try:
        parse_datetime(start_at)
        parse_datetime(end_at)
    except (TypeError, ValueError):
        return None
    campaign_name = campaign.get("name")

    drops = []
    allow_channels: dict[str, None] = {}
    groups = campaign.get("rewardGroups")
    for group in groups if isinstance(groups, list) else []:
        if not isinstance(group, dict):
            continue
        if group.get("track") is not None or group.get("lane") is not None:
            continue
        criteria = group.get("progressCriteria")
        if not isinstance(criteria, dict):
            criteria = {}
        if criteria.get("isRepeatable") is True:
            continue
        # Only watch-time and subscription groups map onto time-based drops.
        # Any other requirement would read as a zero-minute badge.
        if criteria.get("requirementType") not in ["WATCH", "SUB"]:
            continue
        requirements = criteria.get("requirements")
        if not isinstance(requirements, dict):
            requirements = {}
        rewards = group.get("rewards")
        rewards = rewards if isinstance(rewards, list) else []
        drop_extra = {}
        group_self = group.get("self")
        group_status = (
            group_self.get("status") if isinstance(group_self, dict) else None
        )
        if group_status in FINISHED_GROUP_STATUSES:
            # Only a reward still to be claimed can be waiting for a link:
            # Twitch reports claimed rewards, a delivered badge among them,
            # as not connected too. And only one of a type Twitch holds for
            # a link (LINK_GATED_DISTRIBUTION_TYPES).
            link_urls = [
                reward.get("accountLinkURL")
                for reward in rewards
                if group_status == CLAIMABLE_GROUP_STATUS
                and isinstance(reward, dict)
                and reward.get("distributionType") in LINK_GATED_DISTRIBUTION_TYPES
                and reward.get("isAccountConnected") is False
                and isinstance(reward.get("accountLinkURL"), str)
                and reward.get("accountLinkURL")
            ]
            drop_extra[FINISHED_GROUP_KEY] = {
                "status": group_status,
                "account_link_url": link_urls[0] if link_urls else None,
            }
        drops.append(
            {
                "id": group.get("id"),
                "name": group.get("name") or campaign_name or campaign_id,
                "startAt": start_at,
                "endAt": end_at,
                "requiredMinutesWatched": _int_or_zero(
                    requirements.get("minutesWatched")
                ),
                "requiredSubs": _int_or_zero(requirements.get("subs")),
                "benefitEdges": [
                    {
                        "benefit": {
                            "id": reward.get("id"),
                            "name": reward.get("name") or "",
                            "distributionType": reward.get("distributionType"),
                        }
                    }
                    for reward in rewards
                    if isinstance(reward, dict)
                ],
                **drop_extra,
            }
        )
        channels = criteria.get("channels")
        if isinstance(channels, list):
            for channel in channels:
                if isinstance(channel, dict) and channel.get("id"):
                    allow_channels.setdefault(str(channel["id"]), None)
    if not drops:
        return None

    game = campaign.get("game")
    converted = {
        "id": campaign_id,
        "name": campaign_name or campaign_id,
        "status": "ACTIVE",
        "game": game if isinstance(game, dict) else {},
        "startAt": start_at,
        "endAt": end_at,
        "summary": {
            "includesMWRequirement": any(
                drop["requiredMinutesWatched"] > 0 for drop in drops
            ),
            "includesSubRequirement": any(drop["requiredSubs"] > 0 for drop in drops),
        },
        "timeBasedDrops": drops,
    }
    if _every_reward_group_claimed(groups):
        converted[CAMPAIGN_CLAIMED_KEY] = True
    # Twitch sends channels: null for channel-restricted campaigns too, so a
    # missing or empty list says nothing about who can earn the campaign.
    # Leave the allow block out, as a channel's listing does, so the campaign
    # reads as unknown and a remembered allow-list still applies: an empty
    # allow block would read as open to every channel.
    if allow_channels:
        converted["allow"] = {
            "channels": [{"id": channel_id} for channel_id in allow_channels]
        }
    return converted


class Campaign(object):
    __slots__ = [
        "id",
        "game",
        "name",
        "status",
        "in_inventory",
        "end_at",
        "start_at",
        "dt_match",
        "drops",
        "channels",
        "reward_categories",
        "reward_drop_category_ids",
        "reward_drop_report_categories",
    ]

    def __init__(self, dict):
        self.id = dict["id"]
        self.game = dict["game"]
        self.name = dict["name"]
        self.status = dict["status"]
        allow = dict.get("allow") or {}
        self.channels = (
            []
            if allow.get("channels") is None
            else list(map(lambda x: x["id"], allow["channels"]))
        )
        self.in_inventory = False

        self.end_at = parse_datetime(dict["endAt"])
        self.start_at = parse_datetime(dict["startAt"])
        self.dt_match = self.start_at < utc_now() < self.end_at

        self.drops = list(map(lambda x: Drop(x), dict["timeBasedDrops"]))
        # A watch-earned reward campaign (see RewardCampaign.py) counts in
        # several categories, each drop in its own: the categories, and the
        # IDs of those each drop counts in. Empty for a Drop campaign.
        self.reward_categories = watch_reward_categories(dict)
        self.reward_drop_category_ids = {
            drop["id"]: {
                category["id"] for category in drop[REWARD_GROUP_KEY]["categories"]
            }
            for drop in (dict["timeBasedDrops"] if self.reward_categories else [])
            if REWARD_GROUP_KEY in drop
        }
        # The name of the one category each drop's progress and claim are
        # reported under: its first, whichever of them a stream was watched
        # in.
        self.reward_drop_report_categories = {
            drop["id"]: (
                drop[REWARD_GROUP_KEY]["categories"][0].get("displayName")
                or drop[REWARD_GROUP_KEY]["categories"][0].get("name")
            )
            for drop in (dict["timeBasedDrops"] if self.reward_categories else [])
            if (drop.get(REWARD_GROUP_KEY) or {}).get("categories")
        }

    def __repr__(self):
        return f"Campaign(id={self.id}, name={self.name}, game={self.game}, in_inventory={self.in_inventory})"

    def __str__(self):
        # A campaign listed on a channel names its game without displayName.
        game = self.game or {}
        game_name = game.get("displayName") or game.get("name") or "Unknown"
        return (
            f"{self.name}, Game: {game_name} - Drops: {len(self.drops)} pcs. - In inventory: {self.in_inventory}"
            if Settings.logger.less
            else self.__repr__()
        )

    def reward_category_for(self, game_id, game_slug, slugify):
        """The category of this reward campaign a stream of the given game
        counts in, matched by game ID or else by slugified name; None when it
        counts in none of them, or this is a Drop campaign."""
        for category in self.reward_categories:
            if game_id not in [None, ""] and category["id"] == str(game_id):
                return category
        for category in self.reward_categories:
            if game_slug and slugify(category["displayName"] or category["name"]) == (
                game_slug
            ):
                return category
        return None

    def in_reward_category(self, category):
        """This reward campaign as channels of one of its categories earn it:
        that category as its game, and the drops that count there. The drops
        are shared with this campaign, so progress synced into either shows in
        both."""
        view = object.__new__(Campaign)
        for slot in Campaign.__slots__:
            setattr(view, slot, getattr(self, slot, None))
        view.game = category
        view.drops = [
            drop
            for drop in self.drops
            if category["id"] in self.reward_drop_category_ids.get(drop.id, ())
        ]
        return view

    def without_unselected_lanes(self, track_selections):
        """This reward campaign without the drops on a lane that is not the
        one selected now (see RewardCampaign.lane_drop_selected), as a view
        sharing the drops it keeps, like in_reward_category; itself when
        none is left out. track_selections are the account's (a
        TrackSelections or a snapshot of one; None when not read).

        Never changes this campaign: the sync keeps every drop its record
        has, so a lane picked again is watched for from the next view.

        Each drop's lane is the one the drop carries (Drop.reward_lane), not
        a map of the campaign's: a drop added to a campaign later (a repeat
        opened between refreshes, say) is judged by its own lane, with
        nothing to copy along with it."""
        if not any(getattr(drop, "reward_lane", None) for drop in self.drops):
            return self
        selections = None if track_selections is None else track_selections.snapshot()
        kept = [
            drop
            for drop in self.drops
            if lane_is_selected(getattr(drop, "reward_lane", None), selections)
        ]
        if len(kept) == len(self.drops):
            return self
        view = object.__new__(Campaign)
        for slot in Campaign.__slots__:
            setattr(view, slot, getattr(self, slot, None))
        view.drops = kept
        return view

    def clear_drops(self):
        self.drops = list(
            filter(lambda x: x.dt_match is True and x.is_claimed is False, self.drops)
        )

    def watchable_drops(self):
        """The drops watching can add minutes to now."""
        return [
            drop
            for drop in self.drops
            if drop.dt_match is True
            and drop.is_claimed is False
            and drop.current_minutes_watched < drop.minutes_required
            and drop.needs_subscription() is False
        ]

    def has_watchable_drops(self):
        return bool(self.watchable_drops())

    def __eq__(self, other):
        if isinstance(other, self.__class__):
            return self.id == other.id
        else:
            return False

    def sync_drops(self, drops, callback):
        # Iterate all the drops from inventory
        for drop in drops:
            # Iterate all the drops from out campaigns array
            # After id match update with:
            # [currentMinutesWatched, hasPreconditionsMet, dropInstanceID, isClaimed]
            for i in range(len(self.drops)):
                current_id = self.drops[i].id
                if drop["id"] == current_id:
                    if REWARD_GROUP_KEY in drop:
                        # A repeat whose window started over is listed
                        # under the same ID with the new window's dates.
                        # Left with the old ones, its progress would be
                        # reported against a deadline already past.
                        self.drops[i].set_window(drop["startAt"], drop["endAt"])
                    self.drops[i].update(drop["self"])
                    # If after update we all conditions are meet we can claim the drop
                    if self.drops[i].is_claimable is True:
                        claimed = callback(self.drops[i], campaign=self)
                        self.drops[i].is_claimed = claimed
                    break
