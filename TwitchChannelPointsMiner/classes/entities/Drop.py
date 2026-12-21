from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Optional, cast

from TwitchChannelPointsMiner.classes.Settings import Settings
from TwitchChannelPointsMiner.utils import percentage

# The key under which each drop of a converted watch-earned reward campaign
# (see RewardCampaign.py, which imports it from here) keeps what the Drop
# campaign shape cannot carry about its reward group.
REWARD_GROUP_KEY = "_reward_group"

# A reward Twitch delivers as a code to redeem outside Twitch.
CODE_DISTRIBUTION_TYPE = "CODE"

# Where a claimed code can be read.
DROPS_INVENTORY_URL = "https://www.twitch.tv/drops/inventory"


def parse_datetime(datetime_str):
    for fmt in ("%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            return datetime.strptime(datetime_str, fmt)
        except ValueError:
            continue
    raise ValueError(f"time data '{datetime_str}' does not match format")


def utc_now():
    """The current UTC time as a naive datetime, comparable with parse_datetime.
    Twitch timestamps are UTC, so the local clock would shift every window by
    the machine's UTC offset."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def drop_required_subs(drop) -> Optional[int]:
    """The subscriptions a raw Twitch drop needs (requiredSubs), or None when
    Twitch did not say: not every operation or response version sends it."""
    if not isinstance(drop, Mapping):
        return None
    required_subs = drop.get("requiredSubs")
    # bool is an int subclass, but never a count.
    if isinstance(required_subs, bool) or not isinstance(required_subs, int):
        return None
    return max(required_subs, 0)


def drop_sub_requirement_unmet(drop) -> bool:
    """Whether a raw Twitch drop still needs a subscription the account has
    not made, so watching alone cannot earn it.

    An unknown requirement is not unmet: callers then fall back on the
    requiredMinutesWatched checks they always made."""
    required_subs = drop_required_subs(drop)
    if not required_subs:
        return False
    drop_self = drop.get("self")
    current_subs = (
        drop_self.get("currentSubs") if isinstance(drop_self, Mapping) else None
    )
    if isinstance(current_subs, bool) or not isinstance(current_subs, int):
        current_subs = 0
    return current_subs < required_subs


class Drop(object):
    __slots__ = [
        "id",
        "name",
        "benefit",
        "benefit_edges",
        "item_art_url",
        "minutes_required",
        "subs_required",
        "current_subs",
        "has_preconditions_met",
        "current_minutes_watched",
        "drop_instance_id",
        "is_claimed",
        "is_claimable",
        "percentage_progress",
        "end_at",
        "start_at",
        "dt_match",
        "is_printable",
        "reward_lane",
    ]

    def __init__(self, dict):
        self.id = dict["id"]
        self.name = dict["name"]
        self.benefit_edges = dict.get("benefitEdges", []) or []
        benefit_names = []
        for edge in self.benefit_edges:
            benefit = edge.get("benefit") if isinstance(edge, Mapping) else None
            name = benefit.get("name") if isinstance(benefit, Mapping) else None
            if name and name not in benefit_names:
                benefit_names.append(name)
        self.benefit = ", ".join(benefit_names)
        self.item_art_url = self.__extract_item_art_url(self.benefit_edges)
        self.minutes_required = dict["requiredMinutesWatched"] or 0
        # None when Twitch did not say whether the drop needs a subscription.
        self.subs_required = drop_required_subs(dict)
        self.current_subs = 0

        self.has_preconditions_met = None  # [True, False], None we don't know
        self.current_minutes_watched = 0
        self.drop_instance_id = None
        self.is_claimed = False
        self.is_claimable = False
        self.is_printable = False
        self.percentage_progress = 0

        self.end_at = parse_datetime(dict["endAt"])
        self.start_at = parse_datetime(dict["startAt"])
        self.dt_match = self.start_at < utc_now() < self.end_at
        # The lane a quest drop is on (see RewardCampaign._drop_lane), None
        # for a drop on none. Carried by the drop itself, so every campaign
        # and view that holds it judges it by its lane (see
        # Campaign.without_unselected_lanes), however the drop got there.
        reward_group = dict.get(REWARD_GROUP_KEY)
        lane = reward_group.get("lane") if isinstance(reward_group, Mapping) else None
        # ("dict" is the argument here, hence Mapping.)
        self.reward_lane = lane if isinstance(lane, Mapping) else None

    def has_code_reward(self) -> bool:
        """Whether a reward of this drop is a code (``distributionType``
        ``CODE``): Twitch delivers it to the Drops inventory, where the code
        has to be read and redeemed by hand."""

        for edge in self.benefit_edges:
            benefit = edge.get("benefit") if isinstance(edge, Mapping) else None
            if (
                isinstance(benefit, Mapping)
                and benefit.get("distributionType") == CODE_DISTRIBUTION_TYPE
            ):
                return True
        return False

    def __extract_item_art_url(self, benefit_edges):
        for edge in benefit_edges:
            benefit = edge.get("benefit") if isinstance(edge, Mapping) else None
            if not isinstance(benefit, Mapping):
                continue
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

    def update(
        self,
        progress,
    ):
        self.has_preconditions_met = progress["hasPreconditionsMet"]
        current_subs = progress.get("currentSubs")
        if isinstance(current_subs, int) and not isinstance(current_subs, bool):
            self.current_subs = current_subs

        self.update_minutes(progress["currentMinutesWatched"])
        self.drop_instance_id = progress["dropInstanceID"]
        self.is_claimed = progress["isClaimed"]
        self.is_claimable = (
            self.is_claimed is False and self.drop_instance_id is not None
        )

    def set_window(self, start_at, end_at):
        """Take the dates a later record gives the drop. A reward campaign's
        repeat keeps its drop ID when its window closes short of its minutes
        and the next one opens."""
        self.start_at, self.end_at = parse_datetime(start_at), parse_datetime(end_at)
        self.dt_match = self.start_at < utc_now() < self.end_at

    def update_minutes(self, current_minutes):
        """Update watch progress without changing inventory-only claim state."""
        updated_percentage = percentage(current_minutes, self.minutes_required)
        quarter = round((updated_percentage / 25), 4).is_integer()
        self.is_printable = (
            # The new currentMinutesWatched are GT than previous
            current_minutes > self.current_minutes_watched
            and (
                # The drop is printable when we have a new updated values and:
                #  - also the percentage It's different and  quarter is True (self.current_minutes_watched != 0 for skip boostrap phase)
                #  - or we have watched 1 and the previous value is 0 - We are collecting a new drop :)
                (
                    updated_percentage > self.percentage_progress
                    and quarter is True
                    and self.current_minutes_watched != 0
                )
                or (current_minutes == 1 and self.current_minutes_watched == 0)
            )
        )

        self.current_minutes_watched = current_minutes
        self.percentage_progress = updated_percentage

    def needs_subscription(self) -> bool:
        """Whether the drop still needs a subscription the account has not
        made; False when Twitch did not say it needs one."""
        # bool() is True only for a non-zero int, never for None.
        return bool(self.subs_required) and self.current_subs < cast(
            int, self.subs_required
        )

    def __repr__(self):
        return f"Drop(id={self.id}, name={self.name}, benefit={self.benefit}, minutes_required={self.minutes_required}, subs_required={self.subs_required}, has_preconditions_met={self.has_preconditions_met}, current_minutes_watched={self.current_minutes_watched}, percentage_progress={self.percentage_progress}%, drop_instance_id={self.drop_instance_id}, is_claimed={self.is_claimed})"

    def __str__(self):
        requirement = (
            f" - requires {self.subs_required} sub(s)"
            if self.needs_subscription()
            else ""
        )
        return (
            f"{self.name} ({self.benefit}) {self.current_minutes_watched}/{self.minutes_required} ({self.percentage_progress}%){requirement}"
            if Settings.logger.less
            else self.__repr__()
        )

    def progress_bar(self):
        progress = self.percentage_progress // 2
        remaining = (100 - self.percentage_progress) // 2
        if remaining + progress < 50:
            remaining += 50 - (remaining + progress)
        return f"|{('█' * progress)}{(' ' * remaining)}|\t{self.percentage_progress}% [{self.current_minutes_watched}/{self.minutes_required}]"

    def __eq__(self, other):
        if isinstance(other, self.__class__):
            return self.id == other.id
        else:
            return False
