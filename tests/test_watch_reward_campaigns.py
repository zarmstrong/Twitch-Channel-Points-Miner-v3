"""Reward campaigns (quests) earned by watching (#348).

The payloads follow what Twitch sent for a real sitewide campaign: no game,
one repeating watch-time group, subscription groups, and a final group Twitch
reports no progress on.
"""

import copy
import functools
import importlib
import inspect
import json
import logging
import re
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import requests

from TwitchChannelPointsMiner.classes import DropReport as drop_report_module
from TwitchChannelPointsMiner.classes import Twitch as twitch_module
from TwitchChannelPointsMiner.classes.ClientSession import ClientSession
from TwitchChannelPointsMiner.classes.entities import (
    RewardCampaign as reward_campaign_module,
)
from TwitchChannelPointsMiner.classes.entities.Campaign import (
    Campaign,
    CampaignChannelScope,
    campaign_channel_scope,
    campaign_from_channel_progress,
)
from TwitchChannelPointsMiner.classes.entities.Drop import (
    Drop,
    drop_sub_requirement_unmet,
    utc_now,
)
from TwitchChannelPointsMiner.classes.entities.RewardCampaign import (
    QuestParticipation,
    campaign_from_reward_groups,
    is_watch_reward_campaign,
    is_watch_reward_listing,
    reward_category_views,
    reward_group_errors_matter,
    unwatchable_reward_groups,
    with_claim_instance_ids,
    with_reward_category,
)
from TwitchChannelPointsMiner.classes.entities.Stream import Stream
from TwitchChannelPointsMiner.classes.gql.Errors import RetryError
from TwitchChannelPointsMiner.classes.gql.Integration import GQL
from TwitchChannelPointsMiner.classes.Settings import Events
from TwitchChannelPointsMiner.classes.Twitch import (
    DROP_FULL_INVENTORY_SYNC_SECONDS,
    UNLINKED_CLAIM_MISSING_GRACE_SECONDS,
    UNLINKED_CLAIM_RETRY_SECONDS,
    WATCH_REWARD_FINISHED_REFRESH_SECONDS,
    WATCH_REWARD_PROGRESS_REFRESH_SECONDS,
    WATCH_REWARD_UNREAD_RETRIES,
    WATCH_REWARD_STALE_COPY_SECONDS,
    WATCH_REWARD_UNLISTED_SECONDS,
    Twitch,
)
from TwitchChannelPointsMiner.TwitchChannelPointsMiner import (
    MAIN_LOOP_REWARD_CHECK_SECONDS,
    TwitchChannelPointsMiner,
)
from TwitchChannelPointsMiner.utils import AttemptStrategy

miner_module = importlib.import_module(
    "TwitchChannelPointsMiner.TwitchChannelPointsMiner"
)
attempt_strategy_module = importlib.import_module(
    "TwitchChannelPointsMiner.utils.AttemptStrategy"
)
# The claim thread's wait for a claim it is to send again, which the tests
# that run the thread inline replace (see claims_run_inline).
REAL_CLAIM_RETRY_WAIT = Twitch._Twitch__wait_for_reward_claim_retry

# The real clock when the running test started (see clock_at_test_start):
# the Twitch-level tests convert through the channel listing, which reads
# it. Windows and waits below are minutes to hours away from NOW, so a test
# taking a few seconds changes nothing, however long after this module was
# imported it runs. None outside a test, so that a value worked out from it
# at import, such as a parametrize argument, fails at collection instead of
# going stale.
NOW = None
START_AT = "2020-01-01T00:00:00Z"
END_AT = "2099-01-01T00:00:00Z"
CATEGORY = {"id": "777", "displayName": "Example Game", "__typename": "Game"}
OTHER_CATEGORY = {"id": "888", "displayName": "Other Game", "__typename": "Game"}


# The name of the thread that writes the report rows of accepted quest
# claims (see Twitch.__defer_claim_report). The thread doubles below run it
# at once and leave it out of `started`, which counts the claim threads.
REPORT_WRITER = "Drop claim report"


class InlineThread:
    """Stands in for the thread a channel listing claims on: the claim
    runs when it is started, so a test sees its result at once."""

    started = []

    def __init__(self, target, name=None, **kwargs):
        self.target = target
        self.name = name

    def start(self):
        if self.name != REPORT_WRITER:
            InlineThread.started.append(self)
        self.target()

    def is_alive(self):
        return False


class HeldThread(InlineThread):
    """A claim thread that has started and not finished."""

    def start(self):
        if self.name == REPORT_WRITER:
            self.target()
            return
        InlineThread.started.append(self)

    def is_alive(self):
        return self.name != REPORT_WRITER


@pytest.fixture(autouse=True)
def clock_at_test_start(monkeypatch):
    monkeypatch.setitem(globals(), "NOW", utc_now().replace(microsecond=0))


@pytest.fixture(autouse=True)
def claims_run_inline(monkeypatch):
    monkeypatch.setattr(InlineThread, "started", [])
    monkeypatch.setattr(twitch_module, "Thread", InlineThread)
    # Run inline, the claim thread cannot wait for the moment a refused
    # claim is due again: it ends there, as it does when the miner stops,
    # and leaves the moment noted (see claim_again_when_due).
    monkeypatch.setattr(
        twitch_module.Twitch,
        "_Twitch__wait_for_reward_claim_retry",
        lambda self, retry_at, wake: False,
    )


def claim_on_the_claim_thread(twitch):
    """Ask the claim thread for a pass over the waiting rewards, as a
    channel listing does for the campaigns it stores."""
    for campaign in list(twitch.watch_reward_campaigns.values()):
        twitch._Twitch__claim_watch_reward_drops_soon(campaign)


def claim_retries(twitch) -> dict:
    """When the claim thread sends each campaign's claims again."""
    return getattr(twitch, "watch_reward_claim_retries", None) or {}


def claim_again_when_due(twitch):
    """The claim thread once the moment has come for every claim it is to
    send again."""
    assert claim_retries(twitch)
    for campaign_id in twitch.watch_reward_claim_retries:
        twitch.watch_reward_claim_retries[campaign_id] = utc_now() - timedelta(
            seconds=1
        )
    twitch._Twitch__claim_stored_watch_reward_drops()


def stamp(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def watch_group(group_self="unset", times=6, categories=None, **criteria):
    group = {
        "id": "group-watch",
        "name": "Daily Chest",
        "track": None,
        "lane": None,
        "progressCriteria": {
            "requirementType": "WATCH",
            "requirements": {"minutesWatched": 60, "subs": None},
            "isRepeatable": times > 1,
            "repeatableConfig": (
                {
                    "repeatableTimes": times,
                    "resetIntervalSeconds": 86400,
                    "shouldCompleteAllRepeatsToEarn": False,
                }
                if times > 1
                else None
            ),
            "channels": None,
            "categories": [CATEGORY] if categories is None else categories,
            **criteria,
        },
        "rewards": [
            {"id": "reward-chest", "name": "Chest", "distributionType": "POOL"}
        ],
    }
    if group_self != "unset":
        group["self"] = group_self
    return group


def progress(status="IN_PROGRESS", minutes=0, grants=0, window=None, next_at=None):
    return {
        "status": status,
        "currentMinutesWatched": minutes,
        "currentSubs": 0,
        "grantCount": grants,
        "nextEligibleAt": next_at,
        "currentWindow": window,
    }


def open_window():
    return {
        "startedAt": stamp(NOW - timedelta(hours=1)),
        "expiresAt": stamp(NOW + timedelta(hours=23)),
    }


def sub_group():
    return {
        "id": "group-sub",
        "name": "Sub Badge",
        "track": None,
        "lane": None,
        "progressCriteria": {
            "requirementType": "SUB",
            "requirements": {"minutesWatched": None, "subs": 1},
            "isRepeatable": False,
            "repeatableConfig": None,
            "channels": None,
            "categories": [CATEGORY],
        },
        "rewards": [{"id": "reward-sub", "name": "Sub Badge"}],
        "self": progress(status="CLAIMED"),
    }


def final_group():
    # Unlocked by earning everything else: Twitch sends no progress for it.
    group = watch_group(times=1)
    group["id"] = "group-final"
    group["name"] = "Ultimate Reward"
    group["self"] = None
    return group


def reward_campaign(*groups):
    return {
        "id": "quest-1",
        "name": "Launch Celebration",
        "startAt": START_AT,
        "endAt": END_AT,
        "game": None,
        "rewardGroups": list(groups),
    }


def convert(*groups):
    return campaign_from_reward_groups(reward_campaign(*groups), now=NOW)


def listing(**overrides):
    return {
        "id": "quest-1",
        "name": "Launch Celebration",
        "status": "UNKNOWN",
        "startsAt": "2020-01-01T00:00:00Z",
        "endsAt": "2099-01-01T00:00:00Z",
        "isSitewide": True,
        "game": None,
        "unlockRequirements": {"subsGoal": 0, "minuteWatchedGoal": 60},
        "_is_reward_campaign": True,
        **overrides,
    }


LANE_GROUP = watch_group() | {"track": "track-1", "lane": "lane-1"}
CRITERIA = "progressCriteria"


@pytest.mark.parametrize(
    "group,paths,matters",
    [
        # The lane leaves the group out whatever its criteria or ID hold.
        (LANE_GROUP, [[CRITERIA, "channels"]], False),
        (LANE_GROUP, [[CRITERIA]], False),
        (LANE_GROUP, [["id"]], False),
        (LANE_GROUP, [["lane"]], True),
        (watch_group(channels=["1"]), [[CRITERIA, "categories"]], False),
        (watch_group(channels=["1"]), [[CRITERIA, "requirements"]], False),
        (watch_group(channels=["1"]), [[CRITERIA, "channels"]], True),
        # A failed track or lane can hide another group's lane, so it
        # decides whatever leaves the group out.
        (sub_group(), [["lane"]], True),
        (sub_group(), [["track"]], True),
        (sub_group(), [["track", "id"]], True),
        (watch_group(), [["track"]], True),
        # A subscription group's type and its minutes each leave it out.
        (sub_group(), [[CRITERIA, "channels"]], False),
        (sub_group(), [[CRITERIA, "requirementType"]], False),
        (sub_group(), [[CRITERIA, "requirements", "subs"]], False),
        (
            sub_group(),
            [[CRITERIA, "requirementType"], [CRITERIA, "requirements"]],
            True,
        ),
        (sub_group() | {CRITERIA: None}, [[CRITERIA]], True),
        (watch_group(categories=[]), [[CRITERIA, "categories"]], True),
        # Two failed fields can't each excuse the other.
        (
            watch_group(categories=[], requirements={"minutesWatched": None}),
            [[CRITERIA, "requirements", "minutesWatched"], [CRITERIA, "categories"]],
            True,
        ),
        (watch_group(), [[CRITERIA, "channels"]], True),
        (watch_group(), [[CRITERIA, "repeatableConfig"]], True),
        (watch_group(), [[CRITERIA, "repeatableConfig", "repeatableTimes"]], True),
        # Fields converting a group doesn't read.
        (watch_group(), [[CRITERIA, "isRepeatable"]], False),
        (
            watch_group(),
            [[CRITERIA, "repeatableConfig", "resetIntervalSeconds"]],
            False,
        ),
        (watch_group(), [["name"]], False),
        (watch_group(), [["rewards", 0, "thumbnailURL"]], False),
        (watch_group(categories=[]), [[CRITERIA, "isRepeatable"]], False),
        (watch_group() | {"id": None}, [["lane"]], True),
        (watch_group() | {"id": None}, [[CRITERIA, "channels"]], False),
        # A failed field that nulled its parent took the parent with it.
        (
            watch_group() | {CRITERIA: None},
            [[CRITERIA, "requirementType"]],
            True,
        ),
        (
            watch_group(requirements=None),
            [[CRITERIA, "requirements", "minutesWatched"]],
            True,
        ),
        (
            LANE_GROUP | {CRITERIA: None},
            [[CRITERIA, "requirementType"]],
            False,
        ),
        # Only whether the channel list is empty is read: what failed within
        # it came back inside it.
        (
            watch_group(channels=[{"id": None}, {"id": "4242"}]),
            [[CRITERIA, "channels", 0, "id"]],
            False,
        ),
        (watch_group(), [[CRITERIA, "channels", 0, "id"]], True),
        # Zero minutes leaves it out whatever its other requirements say.
        (
            watch_group(requirements={"minutesWatched": 0, "subs": None}),
            [[CRITERIA, "requirements", "subs"]],
            False,
        ),
        (
            watch_group(requirements=None),
            [[CRITERIA, "requirements", "subs"]],
            True,
        ),
    ],
)
def test_group_errors_matter_unless_something_else_decides(group, paths, matters):
    assert reward_group_errors_matter(group, paths) is matters


# For each rule of _GROUP_EXCLUSION_RULES, a group only that rule leaves out.
ONE_RULE_GROUPS = {
    ("id",): watch_group() | {"id": None},
    ("lane",): LANE_GROUP,
    (CRITERIA, "requirementType"): watch_group(requirementType="SUB"),
    (CRITERIA, "requirements", "minutesWatched"): watch_group(
        requirements={"minutesWatched": 0, "subs": None}
    ),
    (CRITERIA, "channels"): watch_group(channels=["1"]),
    (CRITERIA, "categories"): watch_group(categories=[]),
}


def test_every_exclusion_rule_is_read_by_both_helpers():
    # A rule added to the table needs a group here, and the field it reads
    # must be one converting a group reads, or its errors would be ignored.
    rules = reward_campaign_module._GROUP_EXCLUSION_RULES
    assert {field for _reason, field, _applies in rules} == set(ONE_RULE_GROUPS)
    for _reason, field, _applies in rules:
        assert any(
            reward_campaign_module._paths_overlap(field, read)
            for read in reward_campaign_module._GROUP_FIELDS_READ
        ), field
    assert reward_campaign_module._watch_group_exclusion(watch_group()) is None
    assert reward_campaign_module._group_exclusion_fields(watch_group()) == []


@pytest.mark.parametrize(
    "reason,field",
    [
        (reason, field)
        for reason, field, _applies in reward_campaign_module._GROUP_EXCLUSION_RULES
    ],
)
def test_exclusion_and_its_error_rule_agree(reason, field):
    group = ONE_RULE_GROUPS[field]
    assert reward_campaign_module._watch_group_exclusion(group) == reason
    assert reward_campaign_module._group_exclusion_fields(group) == [field]
    # The only rule leaving it out read the failed field, so the failure
    # decides; a failure elsewhere doesn't, since that rule still applies.
    assert reward_group_errors_matter(group, [list(field)]) is True
    for other in ONE_RULE_GROUPS:
        if other == ("lane",):
            # A failed lane can change another group's lane: it always
            # decides.
            assert reward_group_errors_matter(group, [list(other)]) is True
        elif not reward_campaign_module._paths_overlap(other, field):
            assert reward_group_errors_matter(group, [list(other)]) is False, other


@pytest.mark.parametrize(
    "entry,expected",
    [
        (listing(), True),
        (listing(unlockRequirements={"subsGoal": 3, "minuteWatchedGoal": 60}), True),
        (listing(unlockRequirements={"subsGoal": 1, "minuteWatchedGoal": 0}), False),
        (listing(unlockRequirements=None), False),
        # Tied to one game (#563): earned by watching too.
        (listing(isSitewide=False), True),
        (
            listing(
                isSitewide=False,
                unlockRequirements={"subsGoal": 1, "minuteWatchedGoal": 0},
            ),
            False,
        ),
        (listing(isSitewide=False, unlockRequirements=None), False),
        (None, False),
    ],
)
def test_listing_is_watch_earned_only_when_it_asks_for_watch_time(entry, expected):
    assert is_watch_reward_listing(entry) is expected


def test_campaign_takes_its_game_from_the_watch_groups_category():
    result = convert(
        watch_group(progress(minutes=12, window=open_window())),
        sub_group(),
        final_group(),
    )

    assert result["game"] == {
        "id": "777",
        "displayName": "Example Game",
        "name": "Example Game",
    }
    assert campaign_channel_scope(result) == (CampaignChannelScope.OPEN, [])
    # The subscription group and the group without progress are left out.
    [drop] = result["timeBasedDrops"]
    assert drop["id"] == "group-watch#0"
    assert drop["name"] == "Daily Chest (repeat 1 of 6)"
    assert drop["requiredMinutesWatched"] == 60
    # Due before today's window closes, not before the campaign does.
    assert drop["startAt"] == START_AT
    assert drop["endAt"] == open_window()["expiresAt"]
    assert drop["self"] == {
        "isClaimed": False,
        "hasPreconditionsMet": True,
        "currentMinutesWatched": 12,
        "currentSubs": 0,
        "dropInstanceID": None,
    }
    assert result["_watch_reward"]["progress_known"] is True
    # The entities read the converted shape as it is.
    campaign = Campaign(copy.deepcopy(result))
    assert [entity.minutes_required for entity in campaign.drops] == [60]
    Drop(drop).update(drop["self"])


def test_claimable_repeat_keeps_its_drop_id_and_gets_a_claim_id():
    result = convert(
        watch_group(progress(status="CLAIMABLE", minutes=60, window=open_window()))
    )

    [drop] = with_claim_instance_ids(result, "viewer-1")["timeBasedDrops"]
    assert drop["id"] == "group-watch#0"
    assert drop["self"]["currentMinutesWatched"] == 60
    assert drop["self"]["dropInstanceID"] == "viewer-1#quest-1#group-watch"


def test_only_claimable_drops_get_a_claim_id():
    result = convert(watch_group(progress(minutes=59, window=open_window())))

    [drop] = with_claim_instance_ids(result, "viewer-1")["timeBasedDrops"]
    assert drop["self"]["dropInstanceID"] is None


@pytest.mark.parametrize(
    "group_self,starts_in",
    [
        # Twitch names the next window.
        (
            lambda: progress(grants=1, next_at=stamp(NOW + timedelta(hours=5))),
            timedelta(hours=5),
        ),
        # This window's minutes are in; nothing counts until it ends.
        (
            lambda: progress(minutes=60, grants=1, window=open_window()),
            timedelta(hours=23),
        ),
    ],
    ids=["next window named", "window minutes in"],
)
def test_earned_repeat_waits_for_the_next_window(group_self, starts_in):
    [drop] = convert(watch_group(group_self()))["timeBasedDrops"]

    assert drop["id"] == "group-watch#1"
    assert drop["startAt"] == stamp(NOW + starts_in)
    assert drop["self"]["currentMinutesWatched"] == 0
    assert drop["self"]["isClaimed"] is False
    assert Drop(drop).dt_match is False


def test_minutes_from_an_expired_window_do_not_count():
    expired = {
        "startedAt": stamp(NOW - timedelta(hours=30)),
        "expiresAt": stamp(NOW - timedelta(hours=6)),
    }

    [drop] = convert(watch_group(progress(minutes=40, window=expired)))[
        "timeBasedDrops"
    ]

    assert drop["startAt"] == START_AT
    assert drop["self"]["currentMinutesWatched"] == 0


@pytest.mark.parametrize(
    "group_self",
    [progress(grants=6), progress(status="CLAIMED", grants=2), progress("FULFILLED")],
)
def test_finished_group_reads_as_claimed(group_self):
    [drop] = convert(watch_group(group_self))["timeBasedDrops"]

    assert drop["self"]["isClaimed"] is True
    assert drop["_reward_group"]["finished"] is True


def test_expired_group_is_over_but_not_claimed():
    # Twitch gave up on the group before it was earned.
    [drop] = convert(watch_group(progress(status="EXPIRED", minutes=10)))[
        "timeBasedDrops"
    ]

    assert drop["self"]["isClaimed"] is False
    assert drop["self"]["currentMinutesWatched"] == 10
    assert drop["_reward_group"]["finished"] is True
    assert Drop(drop).dt_match is False


def test_progress_that_cannot_finish_before_its_window_ends_is_lost():
    closing = {
        "startedAt": stamp(NOW - timedelta(hours=23, minutes=55)),
        "expiresAt": stamp(NOW + timedelta(minutes=5)),
    }

    # 50 minutes to go, five left: the window takes the 10 minutes with it.
    [drop] = convert(watch_group(progress(minutes=10, window=closing)))[
        "timeBasedDrops"
    ]
    assert drop["startAt"] == closing["expiresAt"]
    assert drop["self"]["currentMinutesWatched"] == 0

    # Three minutes to go, five left: still worth finishing.
    [drop] = convert(watch_group(progress(minutes=57, window=closing)))[
        "timeBasedDrops"
    ]
    assert drop["startAt"] == START_AT
    assert drop["self"]["currentMinutesWatched"] == 57


def test_repeat_is_due_when_its_window_closes_or_the_campaign_ends():
    window = open_window()
    [drop] = convert(watch_group(progress(minutes=12, window=window)))["timeBasedDrops"]
    assert drop["endAt"] == window["expiresAt"]

    # No window yet: the campaign's end is the only deadline known.
    [drop] = convert(watch_group(progress(minutes=0)))["timeBasedDrops"]
    assert drop["endAt"] == END_AT

    # The campaign ends before the window would.
    ending = reward_campaign(watch_group(progress(minutes=12, window=window)))
    ending["endAt"] = stamp(NOW + timedelta(hours=2))
    [drop] = campaign_from_reward_groups(ending, now=NOW)["timeBasedDrops"]
    assert drop["endAt"] == ending["endAt"]

    # A reward waiting to be claimed is not lost with the window.
    [drop] = convert(
        watch_group(progress(status="CLAIMABLE", minutes=60, window=window))
    )["timeBasedDrops"]
    assert drop["endAt"] == END_AT


def test_single_grant_group_keeps_its_group_id():
    [drop] = convert(watch_group(progress(minutes=5), times=1))["timeBasedDrops"]

    assert drop["id"] == "group-watch"
    assert drop["name"] == "Daily Chest"


def test_groups_without_progress_read_as_not_started_when_none_has_any():
    # The dropsCampaign lookup sends no "self" at all.
    result = convert(watch_group(), sub_group() | {"self": None}, final_group())

    assert result["_watch_reward"]["progress_known"] is False
    assert [drop["id"] for drop in result["timeBasedDrops"]] == [
        "group-watch#0",
        "group-final",
    ]
    assert all(
        drop["self"]["currentMinutesWatched"] == 0 for drop in result["timeBasedDrops"]
    )


@pytest.mark.parametrize(
    "group",
    [
        # A lane whose track isn't named (a lane that is its track's only
        # one is mined: see test_reward_campaign_lanes.py).
        watch_group(progress()) | {"lane": "lane-1"},
        watch_group(progress(), channels=[{"id": "1"}]),
        watch_group(progress(), categories=[]),
        watch_group(progress(), requirements={"minutesWatched": 0, "subs": None}),
        watch_group(progress(), requirementType="CHEER"),
    ],
)
def test_groups_watching_a_category_cannot_earn_are_left_out(group):
    assert convert(group) is None


def test_group_on_a_track_without_a_lane_is_kept():
    # Only a lane is a choice the account has to make.
    result = convert(watch_group(progress(minutes=5)) | {"track": "track-1"})

    assert [drop["id"] for drop in result["timeBasedDrops"]] == ["group-watch#0"]


def test_campaign_whose_watch_groups_are_all_left_out_keeps_an_empty_record():
    # A status the miner does not know, and a group Twitch reports no
    # progress on beside a subscription group it does: nothing to watch for,
    # but still a reward campaign, with the categories to look in later.
    for groups in (
        [watch_group(progress(status="SOMETHING_NEW"))],
        [final_group(), sub_group()],
    ):
        result = convert(*groups)

        assert result["timeBasedDrops"] == []
        assert result["game"]["id"] == "777"
        assert result["_watch_reward"]["progress_known"] is True
        assert [c["id"] for c in result["_watch_reward"]["categories"]] == ["777"]
        assert Campaign(result).drops == []


def unknown_status_logs(caplog):
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == reward_campaign_module.__name__
        and "does not know" in record.getMessage()
    ]


def test_unknown_group_status_is_logged_once_per_group_and_status(monkeypatch, caplog):
    monkeypatch.setattr(reward_campaign_module, "_logged_unknown_statuses", set())
    other = watch_group(progress(status="SOMETHING_NEW"))
    other["id"] = "group-other"
    other["name"] = "Weekly Chest"

    with caplog.at_level(logging.INFO):
        first = convert(watch_group(progress(status="SOMETHING_NEW")))
        # A later listing with the same group and status logs nothing more.
        again = convert(watch_group(progress(status="SOMETHING_NEW")))
        assert len(unknown_status_logs(caplog)) == 1
        # Another status of the group, or the status on another group, does.
        convert(watch_group(progress(status="SOMETHING_NEWER")))
        convert(other)
        convert(other, watch_group(progress(status="SOMETHING_NEWER")))

    logs = unknown_status_logs(caplog)
    assert len(logs) == 3
    assert logs[0] == (
        'Reward group "Daily Chest" (group-watch) of reward campaign quest-1 '
        "reports status 'SOMETHING_NEW', which the miner does not know; not "
        "watching for it"
    )
    assert "'SOMETHING_NEWER'" in logs[1] and "(group-watch)" in logs[1]
    assert "'SOMETHING_NEW'" in logs[2] and "(group-other)" in logs[2]
    # The group is still left out.
    for result in (first, again):
        assert result["timeBasedDrops"] == []
        assert result["_watch_reward"]["progress_known"] is True


def test_unknown_group_status_is_never_logged_twice_however_many_pairs(
    monkeypatch, caplog
):
    # The record of logged pairs is never cleared: after many other pairs,
    # the first one still logs nothing more.
    monkeypatch.setattr(reward_campaign_module, "_logged_unknown_statuses", set())
    campaign = {"id": "quest-1"}

    with caplog.at_level(logging.INFO):
        for index in range(2000):
            reward_campaign_module._log_unknown_group_status(
                {"id": f"group-{index}"}, campaign, "SOMETHING_NEW"
            )
        reward_campaign_module._log_unknown_group_status(
            {"id": "group-0"}, campaign, "SOMETHING_NEW"
        )

    logs = unknown_status_logs(caplog)
    assert len(logs) == 2000
    assert sum("(group-0)" in log for log in logs) == 1


def test_known_group_statuses_log_nothing(monkeypatch, caplog):
    monkeypatch.setattr(reward_campaign_module, "_logged_unknown_statuses", set())

    with caplog.at_level(logging.DEBUG):
        for status in ("IN_PROGRESS", "CLAIMABLE", "CLAIMED", "EXPIRED", None):
            convert(watch_group(progress(status=status, window=open_window())))

    assert unknown_status_logs(caplog) == []


def test_unknown_group_status_logs_once_across_threads(monkeypatch, caplog):
    monkeypatch.setattr(reward_campaign_module, "_logged_unknown_statuses", set())
    start = threading.Barrier(8)

    def convert_after_the_others_start():
        start.wait(5)
        convert(watch_group(progress(status="SOMETHING_NEW")))

    threads = [
        threading.Thread(target=convert_after_the_others_start) for _ in range(8)
    ]
    with caplog.at_level(logging.INFO):
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)

    assert not any(thread.is_alive() for thread in threads)
    assert len(unknown_status_logs(caplog)) == 1


def test_channel_listing_claim_answered_limited_is_accepted(monkeypatch):
    # #358: __claim_watch_reward_drop sends a quest's claim as a reward
    # group's, which counts LIMITED as accepted.
    gql, _ = channel_listing(
        watch_group(progress(status="CLAIMABLE", minutes=60, window=open_window()))
    )
    gql.claim_drop_rewards = lambda instance_id: gql.claims.append(
        instance_id
    ) or SimpleNamespace(status="LIMITED", errors=[])
    twitch = bare_twitch(gql)
    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )

    twitch._Twitch__get_campaigns_from_channel_id("1")

    assert gql.claims == ["viewer-1#quest-1#group-watch"]
    assert "viewer-1#quest-1#group-watch" in twitch.accepted_drop_claims
    # Accepted, so the next listing still reporting it claimable sends
    # nothing.
    twitch._Twitch__get_campaigns_from_channel_id("1")
    assert gql.claims == ["viewer-1#quest-1#group-watch"]


def test_malformed_campaign_is_not_converted():
    campaign = reward_campaign(watch_group(progress()))
    del campaign["endAt"]

    assert campaign_from_reward_groups(campaign, now=NOW) is None
    assert campaign_from_reward_groups(None, now=NOW) is None


def test_channel_listing_converts_a_campaign_without_a_game():
    result = campaign_from_channel_progress(
        reward_campaign(watch_group(progress(minutes=3)), sub_group())
    )

    assert is_watch_reward_campaign(result)
    assert result["game"]["displayName"] == "Example Game"
    assert [drop["id"] for drop in result["timeBasedDrops"]] == ["group-watch#0"]


def slugify(name):
    return name.lower().replace(" ", "-")


def test_category_is_chosen_by_game_id_then_by_slug():
    result = convert(
        watch_group(progress(), categories=[CATEGORY, OTHER_CATEGORY]),
    )

    assert with_reward_category(result, game_id="777")["game"]["id"] == "777"
    assert with_reward_category(result, game_id="888")["game"]["id"] == "888"
    assert (
        with_reward_category(result, game_slugs={"other-game"}, slugify=slugify)[
            "game"
        ]["displayName"]
        == "Other Game"
    )
    assert with_reward_category(result, game_id="999") is None
    assert [
        view["game"]["id"]
        for view in reward_category_views(result, {"other-game"}, slugify)
    ] == ["888"]
    assert [view["game"]["id"] for view in reward_category_views(result)] == [
        "777",
        "888",
    ]


def two_category_groups(first_self, second_self):
    """One group that counts only in CATEGORY and one only in OTHER_CATEGORY."""
    second = watch_group(second_self, categories=[OTHER_CATEGORY])
    second["id"] = "group-other"
    return watch_group(first_self), second


def test_category_view_holds_only_the_groups_that_count_there():
    result = convert(
        *two_category_groups(progress(status="CLAIMED", grants=6), progress(minutes=5))
    )

    assert [drop["id"] for drop in result["timeBasedDrops"]] == [
        "group-watch#5",
        "group-other#0",
    ]
    first = with_reward_category(result, game_id="777")
    second = with_reward_category(result, game_id="888")
    assert [drop["id"] for drop in first["timeBasedDrops"]] == ["group-watch#5"]
    assert [drop["id"] for drop in second["timeBasedDrops"]] == ["group-other#0"]
    # The stored record itself is left whole.
    assert len(result["timeBasedDrops"]) == 2


def bare_twitch(gql=None):
    twitch = object.__new__(Twitch)
    twitch.campaign_lookup_unavailable = False
    twitch.unevaluated_category_slugs = set()
    twitch.completed_drop_campaigns = set()
    twitch.campaign_game_slugs = {}
    twitch.reward_campaign_ids = set()
    twitch.log_drop_checks = False
    twitch.category_log_level = logging.INFO
    twitch.category_campaign_eligibility = {}
    twitch.evaluated_category_campaigns = set()
    twitch.twitchdrops_app_campaigns = {}
    twitch.advertised_drop_campaigns = {}
    twitch.campaign_channel_ids = {}
    twitch.campaign_detail_attempts = set()
    twitch.awarded_game_event_drops = {}
    twitch.twitch_login = SimpleNamespace(
        get_user_id=lambda: "viewer-1", username="viewer"
    )
    twitch.gql = gql or SimpleNamespace()
    return twitch


def channel_listing(*groups, silent_channels=()):
    """A gql stub whose channel listing holds the campaign with these groups,
    except on silent_channels, which list nothing. Claims are recorded on
    gql.claims."""
    calls = []

    def progress_query(channel_id):
        calls.append(channel_id)
        converted = (
            None
            if channel_id in silent_channels
            else campaign_from_channel_progress(reward_campaign(*groups))
        )
        return SimpleNamespace(
            campaigns=[] if converted is None else [converted],
            campaigns_available=True,
        )

    gql = SimpleNamespace(get_channel_drop_campaigns_progress=progress_query)
    gql.claims = []
    gql.claim_drop_rewards = lambda instance_id: gql.claims.append(
        instance_id
    ) or SimpleNamespace(status="ELIGIBLE_FOR_ALL", errors=[])
    return gql, calls


def test_channel_listing_stores_the_campaign_and_reopens_it(monkeypatch):
    gql, _ = channel_listing(
        watch_group(progress(status="CLAIMABLE", minutes=60, window=open_window()))
    )
    twitch = bare_twitch(gql)
    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )
    # The inventory reported it completed, and an earlier evaluation filed it
    # as purchase-gated.
    twitch.completed_drop_campaigns = {"quest-1", "other"}
    twitch.reward_campaign_ids = {"quest-1"}

    campaigns, available, answered = twitch._Twitch__get_campaigns_from_channel_id("1")

    assert (available, answered) == (True, True)
    [campaign] = campaigns
    assert campaign is twitch.watch_reward_campaigns["quest-1"]
    assert campaign["_is_reward_campaign"] is False
    assert twitch.completed_drop_campaigns == {"other"}
    assert twitch.reward_campaign_ids == set()
    # Seen waiting to be claimed, so claimed without waiting for a sync.
    assert gql.claims == ["viewer-1#quest-1#group-watch"]

    # The next listing still reports it claimable: not sent twice.
    twitch._Twitch__get_campaigns_from_channel_id("1")
    assert gql.claims == ["viewer-1#quest-1#group-watch"]


def test_failed_claim_does_not_lose_the_channel_listing():
    gql, _ = channel_listing(watch_group(progress(status="CLAIMABLE", minutes=60)))
    del gql.claim_drop_rewards
    twitch = bare_twitch(gql)

    campaigns, available, answered = twitch._Twitch__get_campaigns_from_channel_id("1")

    assert (available, answered) == (True, True)
    assert [campaign["id"] for campaign in campaigns] == ["quest-1"]


def test_lookup_without_progress_does_not_replace_known_progress():
    twitch = bare_twitch()
    known = twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=30, window=open_window())))
    )

    kept = twitch._Twitch__remember_watch_reward_campaign(convert(watch_group()))

    assert kept is known
    assert known["timeBasedDrops"][0]["self"]["currentMinutesWatched"] == 30


def test_lookup_racing_a_channel_listing_does_not_overwrite_its_progress(monkeypatch):
    # The reward-group lookup (discovery thread) is preparing its record
    # when a channel listing (another thread) stores one with progress.
    twitch = bare_twitch()
    with_progress = convert(watch_group(progress(minutes=30, window=open_window())))
    real = twitch_module.with_claim_instance_ids
    interleaved = []

    def prepare(campaign, user_id):
        prepared = real(campaign, user_id)
        if not interleaved:
            interleaved.append(True)
            twitch._Twitch__remember_watch_reward_campaign(with_progress)
        return prepared

    monkeypatch.setattr(twitch_module, "with_claim_instance_ids", prepare)

    twitch._Twitch__remember_watch_reward_campaign(convert(watch_group()))

    [drop] = twitch.watch_reward_campaigns["quest-1"]["timeBasedDrops"]
    assert drop["self"]["currentMinutesWatched"] == 30


def test_inventory_completed_flag_is_ignored_for_a_stored_campaign():
    twitch = bare_twitch()
    inventory = {
        "completedRewardCampaigns": [
            {"id": "quest-1", "status": "COMPLETED"},
            {"id": "quest-2", "status": "COMPLETED"},
        ]
    }
    assert twitch._Twitch__completed_campaign_ids_from_inventory(inventory) == {
        "quest-1",
        "quest-2",
    }

    twitch._Twitch__remember_watch_reward_campaign(convert(watch_group(progress())))

    assert twitch._Twitch__completed_campaign_ids_from_inventory(inventory) == {
        "quest-2"
    }


def test_campaign_details_answer_a_stored_campaign_without_asking_twitch():
    requested = []

    def batch(operation_name, payload):
        requested.append([item["variables"]["dropID"] for item in payload])
        return [{"data": {"user": {"dropCampaign": {"id": "campaign-1", "game": {}}}}}]

    twitch = bare_twitch(SimpleNamespace(post_gql_request_batch_raw=batch))
    twitch.campaign_details_withheld_streak = 0
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(), categories=[CATEGORY, OTHER_CATEGORY]))
    )
    filed = with_reward_category(
        twitch.watch_reward_campaigns["quest-1"], game_id="888"
    )

    details = twitch._Twitch__get_campaigns_details(
        [{"id": "campaign-1"}, filed, {"id": "quest-1"}]
    )

    assert requested == [["campaign-1"]]
    assert [campaign["id"] for campaign in details] == [
        "campaign-1",
        "quest-1",
        "quest-1",
    ]
    # The category the caller filed it under is kept; a bare ID gets the first.
    assert [campaign["game"].get("id") for campaign in details[1:]] == ["888", "777"]
    assert details[1] is not twitch.watch_reward_campaigns["quest-1"]


def evaluate(
    monkeypatch,
    twitch,
    dashboard,
    inventory=None,
    requested=("example-game",),
    channels=("4242",),
    directory_calls=None,
    raw_query_patched=False,
):
    """Run the account-wide evaluation. Every category's directory lists
    `channels`; each directory request is appended to directory_calls. The
    hand-written listing query returns nothing unless the test patched it."""

    def get_drops_dashboard(self, status=None):
        campaigns = dashboard(self) if callable(dashboard) else copy.deepcopy(dashboard)
        if status is not None and status.upper() == "OPEN":
            # As the real one filters the campaigns it read.
            campaigns = [
                campaign
                for campaign in campaigns
                if isinstance(campaign, dict)
                and self._Twitch__is_open_drop_campaign(campaign) is True
            ]
        return campaigns

    monkeypatch.setattr(Twitch, "_Twitch__get_drops_dashboard", get_drops_dashboard)
    if not raw_query_patched:
        monkeypatch.setattr(
            Twitch, "_Twitch__get_reward_campaigns_raw_query", lambda self: ([], [])
        )
    monkeypatch.setattr(
        Twitch, "_Twitch__awarded_benefits", lambda self, inventory: (set(), set())
    )
    monkeypatch.setattr(
        Twitch,
        "_Twitch__get_game_directory_slug",
        lambda self, game_id: f"slug-{game_id}",
    )
    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )

    def directory(self, request_slug, game_slug, cursor=None, drops_tag=True):
        if directory_calls is not None:
            directory_calls.append((request_slug, drops_tag))
        return {
            "data": {
                "game": {
                    "streams": {
                        "edges": [
                            {"node": {"broadcaster": {"id": channel_id}}}
                            for channel_id in channels
                        ]
                    }
                }
            }
        }

    monkeypatch.setattr(Twitch, "_Twitch__request_drops_directory", directory)
    return twitch._Twitch__active_drop_category_slugs_from_campaigns(
        inventory or {}, None if requested is None else set(requested)
    )


def evaluation_twitch(*groups, structure="default", silent_channels=()):
    """Twitch whose reward-group lookup returns the structure and whose
    channel listing returns the campaign with these groups."""
    gql, listing_calls = channel_listing(*groups, silent_channels=silent_channels)
    lookups = []
    if structure == "default":
        structure = reward_campaign(watch_group(), sub_group() | {"self": None})

    def post_gql_request_raw(operation_name, payload):
        lookups.append((operation_name, payload["variables"]))
        return {"data": {"dropsCampaign": copy.deepcopy(structure)}}

    gql.post_gql_request_raw = post_gql_request_raw
    gql.post_gql_request_batch_raw = lambda operation_name, payload: pytest.fail(
        "DropCampaignDetails must not be asked for a stored reward campaign"
    )
    return bare_twitch(gql), lookups, listing_calls


def test_evaluation_marks_the_category_of_a_watch_earned_reward_campaign(monkeypatch):
    twitch, lookups, listing_calls = evaluation_twitch(
        watch_group(progress(minutes=12, window=open_window())), sub_group()
    )
    # Twitch lists the campaign as completed as soon as a sub reward is claimed.
    inventory = {"completedRewardCampaigns": [{"id": "quest-1", "status": "COMPLETED"}]}

    deadlines, twitch_games = evaluate(monkeypatch, twitch, [listing()], inventory)

    assert lookups == [("RewardCampaignDetails", {"id": "quest-1"})]
    # Progress comes from one live channel of the category.
    assert listing_calls == ["4242"]
    assert set(deadlines) == {"example-game"}
    assert twitch_games == {"example-game"}
    assert twitch.active_drop_campaigns["example-game"] == [
        {
            "id": "quest-1",
            "name": "Launch Celebration",
            "all_channels": True,
            "channels": [],
        }
    ]
    assert "quest-1" not in twitch.reward_campaign_ids
    assert "quest-1" not in twitch.completed_drop_campaigns

    # A second evaluation reuses the stored record and its recent progress.
    evaluate(monkeypatch, twitch, [listing()], inventory)
    assert len(lookups) == 1 and listing_calls == ["4242"]


def test_evaluation_reads_progress_again_once_it_is_old(monkeypatch):
    twitch, _, listing_calls = evaluation_twitch(watch_group(progress(minutes=12)))
    evaluate(monkeypatch, twitch, [listing()])
    twitch.watch_reward_campaigns["quest-1"]["_watch_reward"]["read_at"] -= 3600

    evaluate(monkeypatch, twitch, [listing()])

    assert listing_calls == ["4242", "4242"]


def test_evaluation_reads_a_finished_campaign_again_but_less_often(monkeypatch):
    # A group Twitch reported no progress on can unlock once the others are
    # earned, so a finished campaign is not final.
    twitch, _, listing_calls = evaluation_twitch(
        watch_group(progress(status="CLAIMED", grants=6))
    )
    evaluate(monkeypatch, twitch, [listing()])
    details = twitch.watch_reward_campaigns["quest-1"]["_watch_reward"]

    details["read_at"] -= WATCH_REWARD_FINISHED_REFRESH_SECONDS - 60
    evaluate(monkeypatch, twitch, [listing()])
    assert listing_calls == ["4242"]

    details["read_at"] -= 120
    evaluate(monkeypatch, twitch, [listing()])
    assert listing_calls == ["4242", "4242"]


def test_evaluation_finds_a_group_that_unlocks_after_the_others_finish(monkeypatch):
    groups = [watch_group(progress(status="CLAIMED", grants=6)), final_group()]
    gql, _ = channel_listing()
    gql.get_channel_drop_campaigns_progress = lambda channel_id: SimpleNamespace(
        campaigns=[campaign_from_channel_progress(reward_campaign(*groups))],
        campaigns_available=True,
    )
    gql.post_gql_request_raw = lambda operation_name, payload: {
        "data": {"dropsCampaign": reward_campaign(watch_group(), final_group())}
    }
    twitch = bare_twitch(gql)
    assert evaluate(monkeypatch, twitch, [listing()])[0] == {}

    groups[1] = final_group() | {"self": progress(minutes=0)}
    twitch.watch_reward_campaigns["quest-1"]["_watch_reward"]["read_at"] -= (
        WATCH_REWARD_FINISHED_REFRESH_SECONDS + 1
    )

    deadlines, _ = evaluate(monkeypatch, twitch, [listing()])
    assert set(deadlines) == {"example-game"}


def test_evaluation_marks_every_configured_category_of_the_campaign(monkeypatch):
    twitch, _, _ = evaluation_twitch(
        watch_group(progress(minutes=5), categories=[CATEGORY, OTHER_CATEGORY]),
        structure=reward_campaign(watch_group(categories=[CATEGORY, OTHER_CATEGORY])),
    )

    deadlines, twitch_games = evaluate(
        monkeypatch, twitch, [listing()], requested=("example-game", "other-game")
    )

    assert set(deadlines) == {"example-game", "other-game"}
    assert twitch_games == {"example-game", "other-game"}
    assert [
        [campaign["id"] for campaign in twitch.active_drop_campaigns[slug]]
        for slug in ("example-game", "other-game")
    ] == [["quest-1"], ["quest-1"]]


def test_evaluation_leaves_out_a_category_whose_own_group_is_finished(monkeypatch):
    groups = two_category_groups(
        progress(status="CLAIMED", grants=6), progress(minutes=5)
    )
    twitch, _, _ = evaluation_twitch(
        *groups, structure=reward_campaign(*two_category_groups("unset", "unset"))
    )

    deadlines, _ = evaluate(
        monkeypatch, twitch, [listing()], requested=("example-game", "other-game")
    )

    assert set(deadlines) == {"other-game"}
    assert set(twitch.active_drop_campaigns) == {"other-game"}


@pytest.mark.parametrize(
    "group_self",
    [
        # Today's repeat is earned; the next window opens tomorrow.
        progress(grants=1, next_at="2099-01-01T00:00:00Z"),
        # Waiting to be claimed: nothing left to watch for.
        progress(status="CLAIMABLE", minutes=60),
        # Every repeat is in.
        progress(status="CLAIMED", grants=6),
    ],
)
def test_evaluation_leaves_the_category_out_while_nothing_can_be_watched(
    monkeypatch, group_self
):
    twitch, _, _ = evaluation_twitch(watch_group(group_self))

    deadlines, _ = evaluate(monkeypatch, twitch, [listing()])

    assert deadlines == {}
    assert twitch.active_drop_campaigns == {}


def test_evaluation_still_skips_a_subscription_only_reward_campaign(monkeypatch):
    twitch, lookups, listing_calls = evaluation_twitch(watch_group(progress()))
    sub_only = listing(unlockRequirements={"subsGoal": 1, "minuteWatchedGoal": 0})

    deadlines, _ = evaluate(monkeypatch, twitch, [sub_only])

    assert deadlines == {}
    assert lookups == [] and listing_calls == []
    assert twitch.reward_campaign_ids == {"quest-1"}
    assert twitch._Twitch__watch_reward_campaigns() == {}


def test_evaluation_skips_a_campaign_whose_groups_watching_cannot_earn(monkeypatch):
    twitch, lookups, _ = evaluation_twitch(
        structure=reward_campaign(sub_group() | {"self": None})
    )

    deadlines, _ = evaluate(monkeypatch, twitch, [listing()])
    evaluate(monkeypatch, twitch, [listing()])

    assert deadlines == {}
    # The failed lookup is not repeated on the next refresh.
    assert len(lookups) == 1
    assert twitch.reward_campaign_ids == {"quest-1"}


def test_evaluation_does_not_probe_a_category_that_is_not_configured(monkeypatch):
    twitch, lookups, listing_calls = evaluation_twitch(watch_group(progress()))

    deadlines, _ = evaluate(
        monkeypatch, twitch, [listing()], requested=("something-else",)
    )

    assert deadlines == {}
    assert len(lookups) == 1 and listing_calls == []


COMPLETED_QUEST = {
    "completedRewardCampaigns": [{"id": "quest-1", "status": "COMPLETED"}]
}
SUB_ONLY = {"subsGoal": 1, "minuteWatchedGoal": 0}


def lane_group(name="Pick a Pokemon", lane="lane-1"):
    group = watch_group(progress()) | {"track": "track-1", "lane": lane}
    group["id"] = f"group-{name}"
    group["name"] = name
    return group


# The names of the groups of lane_choice().
LANE_CHOICE_NAMES = ["Pick a Pokemon", "Pick a Digimon"]


def lane_choice():
    """Two groups on the two lanes of one track: the account picks one, and
    the miner, with no selection known, leaves both out."""
    return [lane_group(), lane_group(LANE_CHOICE_NAMES[1], lane="lane-2")]


def fire_or_water():
    return [lane_group("Fire"), lane_group("Water", lane="lane-2")]


@pytest.mark.parametrize(
    "groups,expected",
    [
        (
            [lane_group("Fire"), lane_group("Water", lane="lane-2")],
            {"lane": ["Fire", "Water"]},
        ),
        (
            [
                watch_group(channels=[{"id": "1"}]),
                watch_group(requirementType="CHEER") | {"name": "Cheer"},
                watch_group(requirements={"minutesWatched": 0, "subs": None})
                | {"name": "Zero"},
                watch_group(categories=[]) | {"name": "Nowhere"},
                sub_group(),
                {"name": "No ID"},
                "not a group",
            ],
            {
                "channel_limited": ["Daily Chest"],
                "no_watch_requirement": ["Cheer", "Zero", "Sub Badge"],
                "no_category": ["Nowhere"],
                "malformed_group": ["No ID", ""],
            },
        ),
        ([], {"no_reward_groups": []}),
        # One group watching can earn: nothing to explain.
        ([lane_group(), watch_group()], {}),
    ],
)
def test_unwatchable_reward_groups_names_the_rule_that_left_each_out(groups, expected):
    campaign = reward_campaign(*groups)

    assert unwatchable_reward_groups(campaign) == expected
    assert (campaign_from_reward_groups(campaign, now=NOW) is None) is bool(expected)


def test_unwatchable_reward_groups_of_a_malformed_campaign():
    campaign = reward_campaign(*lane_choice())
    del campaign["startAt"]

    assert unwatchable_reward_groups(campaign) == {"malformed_campaign": []}
    assert unwatchable_reward_groups(None) == {"malformed_campaign": []}


def evaluation_entries(monkeypatch, twitch, dashboard, inventory=None, **kwargs):
    """Run evaluate() and return the campaign evaluation log's entries."""
    logged = []
    real = Twitch._Twitch__log_drop_check_json

    def capture(self, label, payload, *args, **log_kwargs):
        if label == "Twitch campaign evaluation for configured categories":
            logged.append(copy.deepcopy(payload))
        return real(self, label, payload, *args, **log_kwargs)

    monkeypatch.setattr(Twitch, "_Twitch__log_drop_check_json", capture)
    result = evaluate(monkeypatch, twitch, dashboard, inventory, **kwargs)
    assert len(logged) == 1
    return result, logged[0]


@pytest.mark.parametrize(
    "inventory",
    [
        # Twitch lists the quest as completed once any one reward is claimed.
        {"completedRewardCampaigns": [{"id": "quest-1", "status": "COMPLETED"}]},
        {},
    ],
)
def test_evaluation_says_why_a_watch_quest_cannot_be_watched_for(
    monkeypatch, caplog, inventory
):
    twitch, lookups, listing_calls = evaluation_twitch(
        structure=reward_campaign(
            lane_group("Fire"), lane_group("Water", lane="lane-2"), sub_group()
        )
    )
    twitch.log_drop_checks = True

    with caplog.at_level(logging.DEBUG, logger=twitch_module.__name__):
        (deadlines, _), entries = evaluation_entries(
            monkeypatch, twitch, [listing()], inventory
        )

    expected = {
        "campaign": "Launch Celebration",
        "campaign_id": "quest-1",
        "game": "",
        "game_slug": "",
        "matches_configured_category": False,
        "drops": [],
        "active_incomplete": None,
        # Not every group left out waits for a lane.
        "skip_reason": "reward_campaign_not_watchable",
        "excluded_reward_groups": {
            "lane": ["Fire", "Water"],
            "no_watch_requirement": ["Sub Badge"],
        },
    }
    assert entries == [expected]
    assert deadlines == {} and listing_calls == []
    assert twitch.reward_campaign_ids == {"quest-1"}
    assert any(
        "no reward group that watching a category can earn "
        "(lane (2), no_watch_requirement (1))" in record.getMessage()
        for record in caplog.records
    )

    # Within the retry window the lookup is not repeated, and the reason is
    # still given.
    _, entries = evaluation_entries(monkeypatch, twitch, [listing()], inventory)
    assert entries == [expected]
    assert len(lookups) == 1


@pytest.mark.parametrize(
    "answer",
    [
        RetryError("RewardCampaignDetails", []),
        {"data": {"dropsCampaign": None}},
        {"errors": [{"message": "service error"}]},
        # A field that failed comes back null beside the error.
        {
            "data": {"dropsCampaign": reward_campaign() | {"rewardGroups": None}},
            "errors": [{"message": "service error", "path": ["dropsCampaign"]}],
        },
        {
            "data": {
                "dropsCampaign": reward_campaign(
                    lane_group() | {"progressCriteria": None}
                )
            },
            "errors": [{"message": "service error"}],
        },
    ],
)
def test_evaluation_says_when_a_watch_quests_groups_were_not_loaded(
    monkeypatch, caplog, answer
):
    twitch, _, _ = evaluation_twitch()

    def post_gql_request_raw(operation_name, payload):
        if isinstance(answer, Exception):
            raise answer
        return copy.deepcopy(answer)

    twitch.gql.post_gql_request_raw = post_gql_request_raw
    twitch.log_drop_checks = True

    with caplog.at_level(logging.DEBUG, logger=twitch_module.__name__):
        _, entries = evaluation_entries(monkeypatch, twitch, [listing()])

    assert [entry["skip_reason"] for entry in entries] == ["reward_groups_not_loaded"]
    assert "excluded_reward_groups" not in entries[0]
    assert not any(
        "no reward group that watching" in record.getMessage()
        for record in caplog.records
    )
    assert any(
        "did not answer with its reward groups" in record.getMessage()
        for record in caplog.records
    )


def test_failed_lookup_keeps_the_reason_an_earlier_answer_gave(monkeypatch):
    answers = [
        {"data": {"dropsCampaign": reward_campaign(*fire_or_water())}},
        RetryError("RewardCampaignDetails", []),
        {"data": {"dropsCampaign": reward_campaign(watch_group())}},
    ]
    twitch, _, _ = evaluation_twitch(watch_group(progress(minutes=5)))

    def post_gql_request_raw(operation_name, payload):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return copy.deepcopy(answer)

    twitch.gql.post_gql_request_raw = post_gql_request_raw

    def after_the_retry_window():
        for campaign_id in twitch.watch_reward_lookup_failures:
            twitch.watch_reward_lookup_failures[campaign_id] -= 7 * 86400

    _, entries = evaluation_entries(monkeypatch, twitch, [listing()])
    assert entries[0]["excluded_reward_groups"] == {"lane": ["Fire", "Water"]}

    after_the_retry_window()
    _, entries = evaluation_entries(monkeypatch, twitch, [listing()])
    assert entries[0]["skip_reason"] == "waiting_for_lane_selection"
    assert entries[0]["excluded_reward_groups"] == {"lane": ["Fire", "Water"]}

    # Once a group can be watched for, the campaign is evaluated as such.
    after_the_retry_window()
    (deadlines, _), entries = evaluation_entries(monkeypatch, twitch, [listing()])
    assert set(deadlines) == {"example-game"}
    assert [entry.get("skip_reason") for entry in entries] == [None]
    assert answers == []


@pytest.mark.parametrize(
    "answer",
    [
        {"data": {"dropsCampaign": reward_campaign(*lane_choice())}},
        RetryError("RewardCampaignDetails", []),
    ],
)
def test_lookup_finding_nothing_does_not_outlive_a_listing_stored_meanwhile(
    monkeypatch, answer
):
    # A channel listing on another thread stores the campaign while the
    # reward-group lookup, sent before, is on its way back.
    twitch, lookups, _ = evaluation_twitch(watch_group(progress(minutes=5)))

    def post_gql_request_raw(operation_name, payload):
        lookups.append(operation_name)
        twitch._Twitch__remember_watch_reward_campaign(
            campaign_from_channel_progress(
                reward_campaign(watch_group(progress(minutes=5)))
            )
        )
        if isinstance(answer, Exception):
            raise answer
        return copy.deepcopy(answer)

    twitch.gql.post_gql_request_raw = post_gql_request_raw

    (deadlines, _), entries = evaluation_entries(monkeypatch, twitch, [listing()])

    assert lookups == ["RewardCampaignDetails"]
    assert set(deadlines) == {"example-game"}
    assert [entry.get("skip_reason") for entry in entries] == [None]
    assert twitch.watch_reward_unwatchable == {}


COMPLETED_QUEST_WITH_GAME = {
    # Some inventory responses carry the whole completed campaign, filed
    # under "Special Events".
    "completedRewardCampaigns": [
        {
            "id": "quest-1",
            "name": "Launch Celebration",
            "status": "COMPLETED",
            "game": {"id": "509663", "displayName": "Special Events"},
        }
    ]
}


@pytest.mark.parametrize("inventory", [COMPLETED_QUEST, COMPLETED_QUEST_WITH_GAME, {}])
def test_reason_stands_when_a_later_listing_leaves_out_the_requirements(
    monkeypatch, inventory
):
    twitch, lookups, _ = evaluation_twitch(structure=reward_campaign(*lane_choice()))
    evaluation_entries(monkeypatch, twitch, [listing()])

    _, entries = evaluation_entries(
        monkeypatch, twitch, [listing(unlockRequirements=None)], inventory
    )

    assert [entry["skip_reason"] for entry in entries] == ["waiting_for_lane_selection"]
    assert entries[0]["excluded_reward_groups"] == {"lane": LANE_CHOICE_NAMES}
    assert len(lookups) == 1
    assert "quest-1" not in twitch.campaign_game_slugs


@pytest.mark.parametrize("inventory", [COMPLETED_QUEST, COMPLETED_QUEST_WITH_GAME, {}])
def test_failed_lookup_stands_when_a_later_listing_leaves_out_the_requirements(
    monkeypatch, inventory
):
    twitch, _, _ = evaluation_twitch()

    def post_gql_request_raw(operation_name, payload):
        raise RetryError("RewardCampaignDetails", [])

    twitch.gql.post_gql_request_raw = post_gql_request_raw
    evaluation_entries(monkeypatch, twitch, [listing()])

    _, entries = evaluation_entries(
        monkeypatch, twitch, [listing(unlockRequirements=None)], inventory
    )

    assert [entry["skip_reason"] for entry in entries] == ["reward_groups_not_loaded"]


@pytest.mark.parametrize(
    "inventory,expected",
    [
        ({}, "requires_subscription_or_purchase"),
        (COMPLETED_QUEST, "completed_campaign"),
        # The completed record replaces the listing that says so.
        (COMPLETED_QUEST_WITH_GAME, "completed_campaign"),
    ],
)
def test_listing_that_now_asks_for_no_watch_time_outranks_the_lookup(
    monkeypatch, inventory, expected
):
    twitch, _, _ = evaluation_twitch(structure=reward_campaign(*lane_choice()))
    evaluation_entries(monkeypatch, twitch, [listing()])

    _, entries = evaluation_entries(
        monkeypatch, twitch, [listing(unlockRequirements=SUB_ONLY)], inventory
    )

    assert [entry["skip_reason"] for entry in entries] == [expected]
    # A later listing that leaves the requirements out does not bring the
    # lookup's old reason back.
    _, entries = evaluation_entries(
        monkeypatch, twitch, [listing(unlockRequirements=None)], COMPLETED_QUEST
    )
    assert [entry["skip_reason"] for entry in entries] == ["completed_campaign"]


def test_lookup_sent_before_a_no_watch_time_listing_does_not_undo_it(monkeypatch):
    # Another evaluation gets a listing that asks for no watch time while
    # this one's reward-group lookup is on its way back.
    twitch, _, _ = evaluation_twitch()
    calls = []

    def post_gql_request_raw(operation_name, payload):
        calls.append(operation_name)
        evaluation_entries(monkeypatch, twitch, [listing(unlockRequirements=SUB_ONLY)])
        return {"data": {"dropsCampaign": reward_campaign(*lane_choice())}}

    twitch.gql.post_gql_request_raw = post_gql_request_raw

    assert twitch._Twitch__load_watch_reward_campaign(listing())[0] is None

    assert calls == ["RewardCampaignDetails"]
    _, entries = evaluation_entries(
        monkeypatch, twitch, [listing(unlockRequirements=None)]
    )
    assert [entry["skip_reason"] for entry in entries] == ["missing_game_metadata"]

    # A lookup sent once a listing asks for watch time again does count.
    twitch.watch_reward_lookup_failures.clear()
    twitch.gql.post_gql_request_raw = lambda operation_name, payload: {
        "data": {"dropsCampaign": reward_campaign(*lane_choice())}
    }
    _, entries = evaluation_entries(monkeypatch, twitch, [listing()])
    assert [entry["skip_reason"] for entry in entries] == ["waiting_for_lane_selection"]


def test_completed_record_stands_in_for_an_unlisted_quest_the_lookup_knows(
    monkeypatch,
):
    # Neither listing source names the quest this pass; the inventory carries
    # its completed record, filed under "Special Events".
    twitch, _, _ = evaluation_twitch(structure=reward_campaign(*lane_choice()))
    evaluation_entries(monkeypatch, twitch, [listing()])

    for _ in range(2):
        (_, twitch_games), entries = evaluation_entries(
            monkeypatch, twitch, [], COMPLETED_QUEST_WITH_GAME
        )

        assert [entry["skip_reason"] for entry in entries] == [
            "waiting_for_lane_selection"
        ]
        assert entries[0]["excluded_reward_groups"] == {"lane": LANE_CHOICE_NAMES}
        assert "special-events" not in twitch_games


def test_completed_record_of_an_ended_quest_is_reported_completed(monkeypatch):
    twitch, _, _ = evaluation_twitch(structure=reward_campaign(*lane_choice()))
    evaluation_entries(monkeypatch, twitch, [listing()])
    inventory = copy.deepcopy(COMPLETED_QUEST_WITH_GAME)
    inventory["completedRewardCampaigns"][0]["endAt"] = "2020-02-01T00:00:00Z"

    _, entries = evaluation_entries(monkeypatch, twitch, [], inventory)

    assert [entry["skip_reason"] for entry in entries] == ["completed_campaign"]


# Twitch names a quest it has closed ahead of its end date with an end date
# that has passed (the status of a quest it lists is always UNKNOWN), or with
# a closed status.
CLOSED_LISTINGS = [listing(endsAt="2020-02-01T00:00:00Z"), listing(status="EXPIRED")]
CLOSED_IDS = ["ended early", "expired"]


def listing_sources(monkeypatch, dashboard, raw_query):
    """Have the listing query return what raw_query holds when it is asked
    (a list the test can change between passes), and return the dashboard
    argument for evaluate()."""
    monkeypatch.setattr(
        Twitch,
        "_Twitch__get_reward_campaigns_raw_query",
        lambda self: (copy.deepcopy(raw_query), []),
    )
    return lambda self: copy.deepcopy(dashboard)


def all_evaluation_entries(monkeypatch, twitch, dashboard, inventory=None, **kwargs):
    """Run evaluate() and return every campaign evaluation log logged while
    it ran (another evaluation run from inside it logs its own first)."""
    logged = []
    real = Twitch._Twitch__log_drop_check_json

    def capture(self, label, payload, *args, **log_kwargs):
        if label == "Twitch campaign evaluation for configured categories":
            logged.append(copy.deepcopy(payload))
        return real(self, label, payload, *args, **log_kwargs)

    monkeypatch.setattr(Twitch, "_Twitch__log_drop_check_json", capture)
    return evaluate(monkeypatch, twitch, dashboard, inventory, **kwargs), logged


def name_closed(twitch, campaign_id="quest-1"):
    """Have an account-wide listing name the quest as closed."""
    twitch._Twitch__note_listing_word(
        next(twitch_module._WATCH_REWARD_REQUEST_ORDER),
        [{**CLOSED_LISTINGS[0], "id": campaign_id}],
    )


def skip_reasons(entries):
    return [entry.get("skip_reason") for entry in entries]


@pytest.mark.parametrize("closed", CLOSED_LISTINGS, ids=CLOSED_IDS)
@pytest.mark.parametrize("source", ["dashboard", "listing query"])
def test_completed_record_does_not_stand_in_for_a_quest_named_closed(
    monkeypatch, closed, source
):
    # The lookup found every group on a lane. Twitch then closes the quest:
    # a listing names it as closed, and the inventory has its completed
    # record, filed under "Special Events".
    twitch, lookups, _ = evaluation_twitch(structure=reward_campaign(*lane_choice()))
    evaluation_entries(monkeypatch, twitch, [listing()])
    raw_query = [closed] if source == "listing query" else []
    dashboard = listing_sources(
        monkeypatch, [closed] if source == "dashboard" else [], raw_query
    )

    (_, twitch_games), entries = evaluation_entries(
        monkeypatch,
        twitch,
        dashboard,
        COMPLETED_QUEST_WITH_GAME,
        raw_query_patched=True,
    )

    assert skip_reasons(entries) == ["completed_campaign"]
    # Still no Drop campaign of the category its record is filed under.
    assert "special-events" not in twitch_games

    # Later listings leave it out: it is still closed.
    raw_query.clear()
    (_, twitch_games), entries = evaluation_entries(
        monkeypatch, twitch, [], COMPLETED_QUEST_WITH_GAME, raw_query_patched=True
    )
    assert skip_reasons(entries) == ["completed_campaign"]
    assert "special-events" not in twitch_games
    assert len(lookups) == 1


def test_quest_the_dashboard_names_closed_among_drop_campaigns_is_still_a_quest(
    monkeypatch,
):
    # Known from the lookup, not stored. The dashboard returns it in a field
    # it tags as a Drop campaign's, as ended; its completed record has a
    # date to come.
    twitch, _, _ = evaluation_twitch(structure=reward_campaign(*lane_choice()))
    evaluation_entries(monkeypatch, twitch, [listing()])
    inventory = copy.deepcopy(COMPLETED_QUEST_WITH_GAME)
    inventory["completedRewardCampaigns"][0]["endAt"] = END_AT

    _, entries = evaluation_entries(
        monkeypatch,
        twitch,
        [{**CLOSED_LISTINGS[0], "_is_reward_campaign": False}],
        inventory,
    )

    assert skip_reasons(entries) == ["completed_campaign"]


@pytest.mark.parametrize("known_by", ["stored record", "reward-group lookup"])
def test_completed_quest_no_listing_named_is_no_drop_campaign_of_its_category(
    monkeypatch, known_by
):
    # An earlier pass filed its completed record under "Special Events"; no
    # listing has named it since the miner started.
    twitch, _, _ = evaluation_twitch()
    if known_by == "stored record":
        twitch._Twitch__remember_watch_reward_campaign(
            convert(watch_group(progress(minutes=12, window=open_window())))
        )
    else:
        twitch.watch_reward_unwatchable = {"quest-1": {"groups": None}}
    twitch.completed_drop_campaigns = {"quest-1"}
    twitch.campaign_game_slugs = {"quest-1": "special-events"}
    assert getattr(twitch, "watch_reward_listing_word", {}) == {}

    _, twitch_games = evaluate(monkeypatch, twitch, [])

    assert "special-events" not in twitch_games


def test_closure_a_listing_gave_before_the_campaign_was_known_as_a_quest_counts(
    monkeypatch,
):
    # The dashboard returns a quest never seen before among Drop campaigns,
    # as ended; a channel's listing stores it later, with its own end date
    # to come.
    twitch, _, _ = evaluation_twitch()
    twitch._Twitch__note_listing_word(
        next(twitch_module._WATCH_REWARD_REQUEST_ORDER),
        [{**CLOSED_LISTINGS[0], "_is_reward_campaign": False}],
    )
    # A Drop campaign as far as anything can tell.
    assert not twitch._Twitch__quest_named_closed("quest-1")
    assert not twitch._Twitch__known_quest("quest-1")

    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=12, window=open_window())))
    )

    assert twitch._Twitch__quest_named_closed("quest-1")
    (deadlines, _), entries = evaluation_entries(monkeypatch, twitch, [])
    assert deadlines == {}
    assert skip_reasons(entries) == ["completed_campaign"]


def test_older_listing_that_tags_a_quest_finishing_last_still_says_it_is_one():
    # The listing query asks first and tags the quest; the dashboard asks
    # later, returns it among Drop campaigns as ended, and finishes first.
    twitch = bare_twitch()
    older = next(twitch_module._WATCH_REWARD_REQUEST_ORDER)
    twitch._Twitch__note_listing_word(
        next(twitch_module._WATCH_REWARD_REQUEST_ORDER),
        [{**CLOSED_LISTINGS[0], "_is_reward_campaign": False}],
    )
    assert not twitch._Twitch__quest_named_closed("quest-1")

    twitch._Twitch__note_listing_word(older, [listing()])

    # Named closed by the newer listing, and a quest by the older one: an
    # evaluation reads it among the closed quests.
    assert twitch._Twitch__known_quest("quest-1")
    assert twitch._Twitch__quest_named_closed("quest-1")
    assert twitch._Twitch__quests_named_closed() == {"quest-1": "Launch Celebration"}


def test_bare_completed_id_of_a_quest_named_closed_is_logged_without_details(
    monkeypatch,
):
    # As above, with an inventory that gives only the quest's ID. Its
    # details, were they looked up, would be filed under "Special Events".
    twitch, _, _ = evaluation_twitch(structure=reward_campaign(*lane_choice()))
    evaluation_entries(monkeypatch, twitch, [listing()])
    resolved = []

    def details(self, campaigns, may_be_stale=False, **_):
        resolved.extend(campaign["id"] for campaign in campaigns)
        return [
            {
                "id": campaign["id"],
                "name": "Launch Celebration",
                "status": "ACTIVE",
                "startAt": START_AT,
                "endAt": END_AT,
                "game": {"id": "509663", "displayName": "Special Events"},
                "timeBasedDrops": [],
            }
            for campaign in campaigns
        ]

    monkeypatch.setattr(Twitch, "_Twitch__get_campaigns_details", details)

    (_, twitch_games), entries = evaluation_entries(
        monkeypatch, twitch, [CLOSED_LISTINGS[0]], COMPLETED_QUEST
    )

    # What the listing called it is enough: its details aren't asked for.
    assert resolved == []
    assert entries == [
        {
            "campaign": "Launch Celebration",
            "campaign_id": "quest-1",
            "game": None,
            "active_incomplete": False,
            "skip_reason": "completed_campaign",
        }
    ]
    assert "special-events" not in twitch_games

    # Nor on later passes, which log it all the same.
    (_, twitch_games), entries = evaluation_entries(
        monkeypatch, twitch, [], COMPLETED_QUEST
    )
    assert resolved == []
    assert skip_reasons(entries) == ["completed_campaign"]
    assert "special-events" not in twitch_games


def test_quest_the_listing_query_names_closed_after_the_dashboard_is_not_looked_up(
    monkeypatch,
):
    # Never looked up: the dashboard names it as open, the listing query,
    # requested after it, as closed.
    twitch, lookups, _ = evaluation_twitch(structure=reward_campaign(*lane_choice()))
    dashboard = listing_sources(monkeypatch, [listing()], [CLOSED_LISTINGS[0]])

    (_, twitch_games), entries = evaluation_entries(
        monkeypatch,
        twitch,
        dashboard,
        COMPLETED_QUEST_WITH_GAME,
        raw_query_patched=True,
    )

    assert skip_reasons(entries) == ["completed_campaign"]
    assert lookups == []
    assert "special-events" not in twitch_games


@pytest.mark.parametrize(
    "inventory",
    [{}, COMPLETED_QUEST, COMPLETED_QUEST_WITH_GAME],
    ids=["no record", "bare ID", "record with a game"],
)
@pytest.mark.parametrize("closed", CLOSED_LISTINGS, ids=CLOSED_IDS)
@pytest.mark.parametrize("source", ["dashboard", "listing query"])
def test_stored_quest_named_closed_is_reported_completed(
    monkeypatch, source, closed, inventory
):
    twitch, _, _ = evaluation_twitch(watch_group(progress(minutes=5)))
    (deadlines, _), _ = evaluation_entries(monkeypatch, twitch, [listing()])
    assert set(deadlines) == {"example-game"}
    raw_query = [closed] if source == "listing query" else []
    dashboard = listing_sources(
        monkeypatch, [closed] if source == "dashboard" else [], raw_query
    )

    (deadlines, twitch_games), entries = evaluation_entries(
        monkeypatch, twitch, dashboard, inventory, raw_query_patched=True
    )

    assert deadlines == {}
    assert skip_reasons(entries) == ["completed_campaign"]
    assert "special-events" not in twitch_games

    # Nor watched for when later listings leave it out.
    raw_query.clear()
    (deadlines, _), entries = evaluation_entries(
        monkeypatch, twitch, [], inventory, raw_query_patched=True
    )
    assert deadlines == {}
    assert skip_reasons(entries) == ["completed_campaign"]


@pytest.mark.parametrize("closed", CLOSED_LISTINGS, ids=CLOSED_IDS)
def test_quest_only_a_listing_names_closed_is_reported_completed(monkeypatch, closed):
    # Never looked up nor stored, and the inventory has no record of it.
    twitch, lookups, _ = evaluation_twitch()

    _, entries = evaluation_entries(monkeypatch, twitch, [closed])

    assert skip_reasons(entries) == ["completed_campaign"]
    assert lookups == []


def test_quest_that_has_not_started_is_not_named_closed(monkeypatch):
    # Listed before its start: once it starts, a listing that leaves it out
    # must not leave it closed.
    twitch, _, _ = evaluation_twitch(watch_group(progress(minutes=5)))
    starts_at = stamp(utc_now() + timedelta(minutes=1))

    _, entries = evaluation_entries(monkeypatch, twitch, [listing(startsAt=starts_at)])

    assert entries == []
    assert getattr(twitch, "watch_reward_listing_word", {}) == {}


def quest_channel(campaigns_ids=("quest-1",)):
    return SimpleNamespace(
        username="quest-channel",
        from_category=True,
        is_online=True,
        settings=SimpleNamespace(claim_drops=True),
        stream=SimpleNamespace(
            game_name=lambda: "Example Game",
            campaigns_ids=list(campaigns_ids),
            campaigns_ids_game_slug="example-game",
        ),
    )


@pytest.mark.parametrize("checked", ["by the channel's check", "not yet"])
def test_channel_counted_for_a_quest_named_closed_stops_being_watched(checked):
    # The channel's last check counted the quest, or no check has yet and
    # the last evaluation filed the quest as open to every channel. Either
    # stays until the next check or evaluation; the closure counts at once.
    twitch = bare_twitch()
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=12, window=open_window())))
    )
    if checked == "not yet":
        twitch.active_drop_campaigns = {
            "example-game": [
                {"id": "quest-1", "name": "Launch Celebration", "all_channels": True}
            ]
        }
    else:
        twitch.category_campaign_eligibility = {
            ("example-game", "quest-channel"): (1, 1)
        }
    streamer = quest_channel(() if checked == "not yet" else ("quest-1",))
    assert twitch._Twitch__category_drops_condition(streamer) is True

    name_closed(twitch)

    assert twitch._Twitch__category_drops_condition(streamer) is False


@pytest.mark.parametrize("evaluated", ["before", "after"])
def test_discovery_count_of_a_channel_is_checked_again_at_the_closure(evaluated):
    # Discovery counted the channel from the last evaluation's campaigns;
    # no channel check has said which campaigns it is for. Only a check can
    # say what is left there: it is asked for at once, and the count stands
    # until it answers.
    twitch = bare_twitch()
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=12, window=open_window())))
    )
    quest = {"id": "quest-1", "name": "Launch Celebration", "all_channels": True}
    twitch.active_drop_campaigns = {"example-game": [quest]}
    twitch.category_campaign_eligibility = {("example-game", "quest-channel"): (1, 1)}
    streamer = quest_channel(())
    refreshes = []
    streamer.stream.request_refresh = lambda: refreshes.append(True)
    assert twitch._Twitch__category_drops_condition(streamer) is True
    assert refreshes == []

    name_closed(twitch)
    if evaluated == "after":
        # The next evaluation leaves the quest out of the category's
        # campaigns: the stored record still says where it counts.
        twitch.active_drop_campaigns = {"example-game": []}

    assert twitch._Twitch__category_drops_condition(streamer) is True
    assert refreshes == [True]

    # A newer listing names the quest open again: nothing to check.
    twitch._Twitch__note_listing_word(
        next(twitch_module._WATCH_REWARD_REQUEST_ORDER), [listing()]
    )
    assert twitch._Twitch__category_drops_condition(streamer) is True
    assert refreshes == [True]


def test_channel_whose_check_listed_no_closed_quest_is_not_checked_again():
    twitch = bare_twitch()
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=12, window=open_window())))
    )
    twitch.category_campaign_eligibility = {("example-game", "quest-channel"): (1, 1)}
    streamer = quest_channel(("drop-campaign",))
    refreshes = []
    streamer.stream.request_refresh = lambda: refreshes.append(True)

    name_closed(twitch)

    assert twitch._Twitch__category_drops_condition(streamer) is True
    assert refreshes == []


def test_failed_channel_check_does_not_bring_back_a_quest_named_closed():
    # The channel's last check counted the quest; the one after the closure
    # gets no answer from Twitch, which is no verdict on the channel.
    def failing(channel_id):
        raise RetryError("DropChannelCampaignsProgress", [])

    twitch = bare_twitch(
        SimpleNamespace(
            get_channel_drop_campaigns_progress=failing, get_available_drops=failing
        )
    )
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=12, window=open_window())))
    )
    twitch.category_campaign_eligibility = {("example-game", "quest-channel"): (1, 1)}
    streamer = quest_channel()
    streamer.channel_id = "4242"
    twitch.discovered_open_drop_campaigns = []
    name_closed(twitch)

    twitch._update_stream_campaigns(streamer)

    assert streamer.stream.campaigns_ids == ["quest-1"]
    assert twitch._Twitch__category_drops_condition(streamer) is False


def test_failed_channel_check_keeps_the_count_of_a_channel_with_another_campaign():
    # The channel's last check counted the quest and a Drop campaign the
    # fallbacks can't resolve; the one after the closure gets no answer.
    def failing(channel_id):
        raise RetryError("DropChannelCampaignsProgress", [])

    twitch = bare_twitch(
        SimpleNamespace(
            get_channel_drop_campaigns_progress=failing, get_available_drops=failing
        )
    )
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=12, window=open_window())))
    )
    twitch.category_campaign_eligibility = {("example-game", "quest-channel"): (2, 2)}
    streamer = quest_channel(("quest-1", "drop-campaign"))
    streamer.channel_id = "4242"
    twitch.discovered_open_drop_campaigns = []
    name_closed(twitch)

    twitch._update_stream_campaigns(streamer)

    # No verdict: the channel keeps what its last check said.
    assert streamer.stream.campaigns_ids == ["quest-1", "drop-campaign"]
    assert twitch._Twitch__category_drops_condition(streamer) is True


@pytest.mark.parametrize("left", ["the game", "a campaign of another game"])
def test_failed_channel_check_keeps_no_campaign_of_a_game_the_channel_left(left):
    def failing(channel_id):
        raise RetryError("DropChannelCampaignsProgress", [])

    twitch = bare_twitch(
        SimpleNamespace(
            get_channel_drop_campaigns_progress=failing, get_available_drops=failing
        )
    )
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=12, window=open_window())))
    )
    twitch.campaign_game_slugs = {"old-campaign": "other-game"}
    streamer = quest_channel(("quest-1", "drop-campaign", "old-campaign"))
    if left == "the game":
        # The channel switched to another game since its last check.
        streamer.stream.game_name = lambda: "Other Game"
    streamer.channel_id = "4242"
    twitch.discovered_open_drop_campaigns = []
    name_closed(twitch)

    twitch._update_stream_campaigns(streamer)

    assert streamer.stream.campaigns_ids == (
        [] if left == "the game" else ["quest-1", "drop-campaign"]
    )


@pytest.mark.parametrize("resolved_for", ["old-game", None])
def test_failed_channel_check_keeps_no_campaign_resolved_for_another_game(
    resolved_for,
):
    # The channel's IDs were resolved for another game (or it is not known
    # which), and hold a campaign of unknown game with a quest that counts
    # in the channel's game now too.
    def failing(channel_id):
        raise RetryError("DropChannelCampaignsProgress", [])

    twitch = bare_twitch(
        SimpleNamespace(
            get_channel_drop_campaigns_progress=failing, get_available_drops=failing
        )
    )
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=12, window=open_window())))
    )
    streamer = quest_channel(("quest-1", "old-campaign"))
    streamer.stream.campaigns_ids_game_slug = resolved_for
    streamer.channel_id = "4242"
    twitch.discovered_open_drop_campaigns = []
    name_closed(twitch)

    twitch._update_stream_campaigns(streamer)

    assert streamer.stream.campaigns_ids == []
    # The next check reads the IDs as this game's.
    assert streamer.stream.campaigns_ids_game_slug == "example-game"


@pytest.mark.parametrize("between", [None, "failed", "answered"])
def test_failed_check_back_on_a_game_keeps_nothing_resolved_before_another_game(
    between,
):
    # The channel's check on Example Game counted a quest of that game (one
    # that counts in Other Game too) and a campaign of unknown game. The
    # quest is named closed; the channel switches to Other Game, gets a
    # check there, and switches back, where its check fails.
    answering = [False]

    def channel_query(channel_id):
        if not answering[0]:
            raise RetryError("DropChannelCampaignsProgress", [])
        return SimpleNamespace(campaigns=[], campaigns_available=True)

    twitch = bare_twitch(
        SimpleNamespace(
            get_channel_drop_campaigns_progress=channel_query,
            get_available_drops=channel_query,
        )
    )
    twitch._Twitch__remember_watch_reward_campaign(
        convert(
            watch_group(
                progress(minutes=12, window=open_window()),
                categories=[CATEGORY, OTHER_CATEGORY],
            )
        )
    )
    streamer = quest_channel(("quest-1", "unknown-campaign"))
    streamer.channel_id = "4242"
    twitch.discovered_open_drop_campaigns = []
    name_closed(twitch)
    if between is not None:
        streamer.stream.game_name = lambda: "Other Game"
        answering[0] = between == "answered"
        twitch._update_stream_campaigns(streamer)
        assert streamer.stream.campaigns_ids_game_slug == "other-game"
        answering[0] = False
        streamer.stream.game_name = lambda: "Example Game"

    twitch._update_stream_campaigns(streamer)

    # With no check in between, the IDs were resolved for this game and are
    # kept. After one on another game, nothing resolved for this game is.
    assert streamer.stream.campaigns_ids == (
        ["quest-1", "unknown-campaign"] if between is None else []
    )
    assert streamer.stream.campaigns_ids_game_slug == "example-game"


def test_quest_named_closed_is_no_inventory_entry_of_the_sync():
    # Its record keeps the end date it was stored with.
    twitch = bare_twitch()
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=12, window=open_window())))
    )
    assert twitch._Twitch__watch_reward_progress_entries() != []

    name_closed(twitch)

    assert twitch._Twitch__watch_reward_progress_entries() == []


def test_configured_channel_holding_a_quest_named_closed_stops_being_watched():
    # A channel the user configured keeps the campaigns the sync gave its
    # stream, the quest's included, until the sync's next pass.
    from TwitchChannelPointsMiner.classes.entities.Streamer import Streamer

    twitch = bare_twitch()
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=12, window=open_window())))
    )
    entity = twitch._Twitch__running_campaign_entity(
        twitch.watch_reward_campaigns["quest-1"]
    )
    streamer = quest_channel()
    streamer.from_category = False
    streamer.stream.campaigns = [entity]
    streamer.drops_condition = functools.partial(Streamer.drops_condition, streamer)
    assert twitch._Twitch__drops_condition(streamer) is True

    name_closed(twitch)

    assert twitch._Twitch__drops_condition(streamer) is False


def test_configured_channel_with_a_quest_named_closed_and_a_completed_campaign():
    # A campaign the account completed is no reason to watch either, even
    # while its drops still read as watchable: with the quest named closed,
    # nothing is left to watch the channel for.
    import copy

    from TwitchChannelPointsMiner.classes.entities.Streamer import Streamer

    twitch = bare_twitch()
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=12, window=open_window())))
    )
    quest = twitch._Twitch__running_campaign_entity(
        twitch.watch_reward_campaigns["quest-1"]
    )
    completed = copy.copy(quest)
    completed.id = "drop-campaign"
    assert completed.has_watchable_drops()
    streamer = quest_channel(("quest-1", "drop-campaign"))
    streamer.from_category = False
    streamer.stream.campaigns = [quest, completed]
    streamer.drops_condition = functools.partial(Streamer.drops_condition, streamer)
    name_closed(twitch)
    assert twitch._Twitch__drops_condition(streamer) is True

    twitch.completed_drop_campaigns.add("drop-campaign")

    assert twitch._Twitch__drops_condition(streamer) is False


def test_channel_with_another_campaign_than_a_quest_named_closed_stays_watched():
    # Until its next check, which is asked for at once: the count may have
    # been for the quest alone (the other campaign's drops can all be in).
    twitch = bare_twitch()
    twitch.category_campaign_eligibility = {("example-game", "quest-channel"): (1, 2)}
    streamer = quest_channel(("quest-1", "drop-campaign"))
    refreshes = []
    streamer.stream.request_refresh = lambda: refreshes.append(True)
    assert twitch._Twitch__category_drops_condition(streamer) is True
    assert refreshes == []

    name_closed(twitch)

    assert twitch._Twitch__category_drops_condition(streamer) is True
    assert refreshes == [True]


def quest_category_search(monkeypatch):
    """Twitch whose last evaluation filed the stored quest under Example Game
    as open to every channel, where two channels are live and none carries
    the Drops tag."""
    twitch = bare_twitch(
        SimpleNamespace(
            post_gql_request_raw=lambda operation, request: {
                "data": {
                    "game": {
                        "id": "777",
                        "streams": {"edges": [], "pageInfo": {"hasNextPage": False}},
                    }
                }
            }
        )
    )
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=12, window=open_window())))
    )
    twitch.active_drop_campaigns = {
        "example-game": [
            {
                "id": "quest-1",
                "name": "Launch Celebration",
                "all_channels": True,
                "channels": [],
            }
        ]
    }
    twitch.twitchdrops_app_game_names = {}
    live = {"big": 300, "mid": 200}

    def helix_get(self, endpoint, params):
        if endpoint == "search/categories":
            return {"data": [{"id": "777", "name": "Example Game"}]}
        if "after" in params or "user_login" in params:
            return {"data": []}
        return {
            "data": [
                {"user_login": login, "game_id": "777", "viewer_count": viewers}
                for login, viewers in live.items()
            ],
            "pagination": {"cursor": "next-page"},
        }

    monkeypatch.setattr(Twitch, "_Twitch__helix_get", helix_get)
    monkeypatch.setattr(Twitch, "_Twitch__log_category", lambda *args, **kwargs: None)
    return twitch


@pytest.mark.parametrize("closed", [False, True])
def test_category_search_leaves_out_a_quest_named_closed(monkeypatch, closed):
    # Any channel of the category counts toward an open quest, Drops tag or
    # not. Named closed, the quest is no campaign of the category: with
    # nothing else running there, no channel is picked for it.
    twitch = quest_category_search(monkeypatch)
    if closed:
        name_closed(twitch)

    usernames = twitch.get_live_streamers_for_category(
        "Example Game", drops_enabled=True, limit=2
    )

    expected = [] if closed else ["big", "mid"]
    assert usernames == expected
    assert twitch.category_campaign_eligibility == {
        ("example-game", login): (1, 1) for login in expected
    }


@pytest.mark.parametrize("closed", [False, True])
def test_drops_description_leaves_out_a_quest_named_closed(closed):
    # The last evaluation filed the quest under the channel's game, open to
    # every channel; no check of the channel has counted its campaigns yet.
    twitch = bare_twitch()
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=12, window=open_window())))
    )
    twitch.active_drop_campaigns = {
        "example-game": [
            {"id": "quest-1", "name": "Launch Celebration", "all_channels": True}
        ]
    }
    twitch.discovered_open_drop_campaigns = []
    if closed:
        name_closed(twitch)

    description = twitch._Twitch__streamer_drops_description(quest_channel(()))

    assert description == (None if closed else "Example Game drops")


@pytest.mark.parametrize("counted_by", ["the channel's check", "discovery"])
def test_closed_quest_asks_for_one_refresh_per_broadcast(monkeypatch, counted_by):
    # The channel's last check counted the quest with another campaign (and
    # a failed check since kept its ID), or discovery counted the category's
    # campaigns with no check since. Asking on every evaluation would fetch
    # stream info every cycle: Stream.update clears the request each time,
    # whether or not the channel check after it answers.
    from TwitchChannelPointsMiner.classes.entities.Stream import Stream

    requests = []
    real_request = Stream.request_refresh

    def counting_request(self):
        requests.append(True)
        real_request(self)

    monkeypatch.setattr(Stream, "request_refresh", counting_request)
    game = {"id": "777", "name": "Example Game", "displayName": "Example Game"}
    stream = Stream()
    stream.update("broadcast-1", "Title", game, [], 10)
    by_check = counted_by == "the channel's check"
    stream.campaigns_ids = ["quest-1", "quest-2", "drop-campaign"] if by_check else []
    stream.campaigns_ids_game_slug = "example-game"
    streamer = quest_channel()
    streamer.stream = stream
    twitch = bare_twitch()
    twitch.active_drop_campaigns = {
        "example-game": [
            {"id": quest, "name": "Launch Celebration", "all_channels": True}
            for quest in ("quest-1", "quest-2")
        ]
    }
    twitch.category_campaign_eligibility = {("example-game", "quest-channel"): (2, 3)}
    name_closed(twitch, "quest-1")

    for _ in range(3):
        assert twitch._Twitch__category_drops_condition(streamer) is True
    assert requests == [True]
    assert stream.refresh_requested() is True

    # The stream-info fetch clears the request; the channel check after it
    # fails, or answers with a count that still includes the quest.
    stream.update("broadcast-1", "Title", game, [], 10)
    assert stream.refresh_requested() is False
    for _ in range(3):
        assert twitch._Twitch__category_drops_condition(streamer) is True
    assert requests == [True]
    assert stream.refresh_requested() is False

    # Another quest the channel counted is named closed: one more request.
    name_closed(twitch, "quest-2")
    for _ in range(3):
        assert twitch._Twitch__category_drops_condition(streamer) is True
    assert requests == [True, True]

    # A new broadcast: what was asked for on the last one counts for nothing.
    stream.update("broadcast-2", "Title", game, [], 10)
    for _ in range(3):
        assert twitch._Twitch__category_drops_condition(streamer) is True
    assert requests == [True, True, True]


def test_listing_words_on_long_ended_campaigns_are_dropped(monkeypatch):
    clock = [utc_now().replace(microsecond=0)]
    monkeypatch.setattr(twitch_module, "utc_now", lambda: clock[0])
    start = clock[0]
    long_ended = stamp(start - timedelta(days=2))
    twitch = bare_twitch()
    # Known as a quest from the reward-group lookup.
    twitch.watch_reward_unwatchable = {"stored-quest": {"groups": None}}
    twitch._Twitch__note_listing_word(
        next(twitch_module._WATCH_REWARD_REQUEST_ORDER),
        [
            # Tagged as a quest by the listing alone.
            listing(id="tagged-quest", endsAt=long_ended),
            # Among Drop campaigns: nothing tells it from one.
            listing(id="untagged", endsAt=long_ended, _is_reward_campaign=False),
            listing(id="still-listed", endsAt=long_ended),
            listing(id="stored-quest", endsAt=long_ended),
            # Closed early; its end date is a little later, within the
            # grace at the next listing.
            listing(
                id="recent-quest",
                status="EXPIRED",
                endsAt=stamp(start + timedelta(hours=2)),
            ),
            listing(id="open-untagged", _is_reward_campaign=False),
            # No end date: kept only while named, or while it has a record.
            listing(id="no-end", endsAt=None),
            listing(id="no-end-stored", endsAt=None),
            listing(id="no-end-unwatchable", endsAt=None),
            listing(id="no-end-named-again", endsAt=None),
        ],
    )
    words = twitch.watch_reward_listing_word
    assert set(words) == {
        "tagged-quest",
        "untagged",
        "still-listed",
        "stored-quest",
        "recent-quest",
        "open-untagged",
        "no-end",
        "no-end-stored",
        "no-end-unwatchable",
        "no-end-named-again",
    }
    # A listing that names an ended campaign keeps its word for now.
    assert twitch._Twitch__quest_named_closed("tagged-quest")

    # Stored after the listing named them, as a channel's listing does.
    twitch.watch_reward_campaigns = {"no-end-stored": {"id": "no-end-stored"}}
    twitch.watch_reward_unwatchable = {
        **twitch.watch_reward_unwatchable,
        "no-end-unwatchable": {"groups": None},
    }
    clock[0] = start + timedelta(hours=5)
    twitch._Twitch__note_listing_word(
        next(twitch_module._WATCH_REWARD_REQUEST_ORDER),
        [listing(id="no-end-named-again", endsAt=None)],
    )

    clock[0] = start + timedelta(hours=25)
    twitch._Twitch__note_listing_word(
        next(twitch_module._WATCH_REWARD_REQUEST_ORDER),
        [listing(id="still-listed", endsAt=long_ended)],
    )

    assert set(twitch.watch_reward_listing_word) == {
        # Still returned by the listings.
        "still-listed",
        # Has a stored record.
        "stored-quest",
        # Ended 23 hours ago.
        "recent-quest",
        # Has not ended: counts once the campaign is known as a quest.
        "open-untagged",
        # No end date, but a stored record (either kind).
        "no-end-stored",
        "no-end-unwatchable",
        # No end date, last named 20 hours ago.
        "no-end-named-again",
        # Gone: "no-end", with no end date, no record and not named for 25
        # hours, as "tagged-quest" and "untagged", which ended long ago.
    }
    assert not twitch._Twitch__quest_named_closed("tagged-quest")
    assert twitch._Twitch__quest_named_closed("stored-quest")
    assert twitch._Twitch__quest_named_closed("recent-quest")

    # A word that doesn't say when a listing last named it is kept.
    assert (
        twitch._Twitch__stale_listing_words(
            {"unknown": (0, True, None, True, None, None)}, clock[0]
        )
        == []
    )


@pytest.mark.parametrize("later_listing", ["empty", "not started"])
def test_listing_words_are_dropped_by_a_listing_naming_no_started_campaign(
    monkeypatch, later_listing
):
    # A later listing that records nothing still drops the stale words:
    # otherwise they'd stay until some listing named a started campaign.
    clock = [utc_now().replace(microsecond=0)]
    monkeypatch.setattr(twitch_module, "utc_now", lambda: clock[0])
    start = clock[0]
    long_ended = stamp(start - timedelta(days=2))
    twitch = bare_twitch()
    no_end = ["no-end", "no-end-stored", "no-end-unwatchable", "no-end-named-again"]
    twitch._Twitch__note_listing_word(
        next(twitch_module._WATCH_REWARD_REQUEST_ORDER),
        [
            listing(id="tagged-quest", endsAt=long_ended),
            *(listing(id=campaign_id, endsAt=None) for campaign_id in no_end),
        ],
    )
    assert set(twitch.watch_reward_listing_word) == {"tagged-quest", *no_end}
    assert twitch._Twitch__quest_named_closed("tagged-quest")

    twitch.watch_reward_campaigns = {"no-end-stored": {"id": "no-end-stored"}}
    twitch.watch_reward_unwatchable = {"no-end-unwatchable": {"groups": None}}
    clock[0] = start + timedelta(hours=5)
    twitch._Twitch__note_listing_word(
        next(twitch_module._WATCH_REWARD_REQUEST_ORDER),
        [listing(id="no-end-named-again", endsAt=None)],
    )

    clock[0] = start + timedelta(hours=25)
    later = (
        []
        if later_listing == "empty"
        else [
            listing(
                id="future-quest",
                startsAt=stamp(clock[0] + timedelta(days=1)),
                endsAt=stamp(clock[0] + timedelta(days=8)),
            )
        ]
    )
    twitch._Twitch__note_listing_word(
        next(twitch_module._WATCH_REWARD_REQUEST_ORDER), later
    )

    # Long ended, unrecorded and not named since: dropped, as is one with no
    # end date, no record and not named since. One with no end date stays
    # while it has a record, or while a listing named it within the grace.
    # The campaign that has not started is not recorded.
    assert set(twitch.watch_reward_listing_word) == {
        "no-end-stored",
        "no-end-unwatchable",
        "no-end-named-again",
    }
    assert not twitch._Twitch__quest_named_closed("tagged-quest")


def test_startup_listings_say_which_quests_are_closed(monkeypatch):
    # The open campaigns logged at startup come from the same two listings.
    twitch = drops_listing_twitch(failing_progress_query)
    monkeypatch.setattr(
        Twitch,
        "_Twitch__get_drops_dashboard",
        lambda self, status=None, return_raw=False: ([CLOSED_LISTINGS[0]], {}),
    )
    monkeypatch.setattr(
        Twitch, "_Twitch__get_reward_campaigns_raw_query", lambda self: ([], {})
    )

    assert twitch.log_open_drop_campaigns() == []

    campaigns, _, _ = twitch._Twitch__get_campaigns_from_channel_id("1")
    assert [campaign["id"] for campaign in campaigns] == ["drop-campaign"]


def test_startup_listing_naming_a_stored_quest_closed_updates_the_progress_cache(
    monkeypatch,
):
    # The channel pick reads the progress cache, which only an inventory
    # read rebuilds: the quest's rows go as soon as the listing names it.
    twitch = bare_twitch()
    twitch._Twitch__cache_drop_inventory_progress({})
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=12, window=open_window())))
    )
    [row] = twitch.drop_inventory_progress["example-game"]
    assert row[0] == "quest-1"
    monkeypatch.setattr(
        Twitch,
        "_Twitch__get_drops_dashboard",
        lambda self, status=None, return_raw=False: ([CLOSED_LISTINGS[0]], {}),
    )
    monkeypatch.setattr(
        Twitch, "_Twitch__get_reward_campaigns_raw_query", lambda self: ([], {})
    )
    monkeypatch.setattr(
        Twitch,
        "_Twitch__get_inventory",
        lambda self, *args, **kwargs: pytest.fail("no inventory read is needed"),
    )

    assert twitch.log_open_drop_campaigns() == []

    assert "example-game" not in twitch.drop_inventory_progress


def test_stored_quest_named_closed_is_left_out_of_a_channel_listing(monkeypatch):
    twitch = drops_listing_twitch(failing_progress_query)
    evaluate(monkeypatch, twitch, [CLOSED_LISTINGS[0]])

    campaigns, _, _ = twitch._Twitch__get_campaigns_from_channel_id("1")

    assert [campaign["id"] for campaign in campaigns] == ["drop-campaign"]


def test_channel_progress_of_a_quest_named_closed_is_stored_but_not_listed(
    monkeypatch,
):
    # The channel's progress query still lists the quest.
    twitch, _, listing_calls = evaluation_twitch(watch_group(progress(minutes=5)))
    evaluate(monkeypatch, twitch, [listing()])
    name_closed(twitch)
    twitch.watch_reward_campaigns["quest-1"]["_watch_reward"]["read_at"] = 0

    campaigns, available, answered = twitch._Twitch__get_campaigns_from_channel_id(
        "4242"
    )

    assert listing_calls == ["4242", "4242"]
    assert campaigns == [] and (available, answered) == (True, True)
    # What it said of the progress is kept.
    assert twitch.watch_reward_campaigns["quest-1"]["_watch_reward"]["read_at"] > 0


@pytest.mark.parametrize("closed_first", [False, True])
def test_quest_takes_the_word_of_the_listing_requested_last(monkeypatch, closed_first):
    # While this evaluation's dashboard request is on its way, another
    # evaluation's, requested after it, names the stored quest the other
    # way. This evaluation's listing query leaves it out.
    twitch, _, _ = evaluation_twitch(watch_group(progress(minutes=5)))
    evaluation_entries(monkeypatch, twitch, [listing()])
    older, newer = (
        (CLOSED_LISTINGS[0], listing())
        if closed_first
        else (listing(), CLOSED_LISTINGS[0])
    )

    def dashboard(self):
        evaluate(monkeypatch, twitch, [newer])
        monkeypatch.setattr(
            Twitch, "_Twitch__get_reward_campaigns_raw_query", lambda self: ([], [])
        )
        return [copy.deepcopy(older)]

    (deadlines, _), logged = all_evaluation_entries(monkeypatch, twitch, dashboard)

    mined = {"example-game"} if closed_first else set()
    assert set(deadlines) == mined
    assert skip_reasons(logged[-1]) == [None if closed_first else "completed_campaign"]
    # And so it stays while later listings leave it out.
    (deadlines, _), entries = evaluation_entries(monkeypatch, twitch, [])
    assert set(deadlines) == mined
    assert skip_reasons(entries) == [None if closed_first else "completed_campaign"]


def test_closure_noted_after_a_pass_checked_the_quest_is_left_to_the_next(
    monkeypatch,
):
    # Another evaluation names the stored quest as closed while this one
    # brings its record up to date, after it checked what the listings said.
    twitch, _, _ = evaluation_twitch(watch_group(progress(minutes=5)))
    evaluation_entries(monkeypatch, twitch, [listing()])
    real = Twitch._Twitch__recheck_watch_reward_categories
    closed = []

    def recheck(self, stored):
        if not closed:
            closed.append(True)
            evaluate(monkeypatch, twitch, [CLOSED_LISTINGS[0]])
        return real(self, stored)

    monkeypatch.setattr(Twitch, "_Twitch__recheck_watch_reward_categories", recheck)

    (deadlines, _), logged = all_evaluation_entries(monkeypatch, twitch, [listing()])

    assert closed
    # This pass acts on what it checked.
    assert set(deadlines) == {"example-game"}
    assert skip_reasons(logged[-1]) == [None]
    # The next one on the closure.
    (deadlines, _), entries = evaluation_entries(monkeypatch, twitch, [])
    assert deadlines == {}
    assert skip_reasons(entries) == ["completed_campaign"]


def test_stand_in_for_an_unlisted_quest_does_not_exclude_it_from_channels(
    monkeypatch,
):
    # A channel listing on another thread stores the quest (and drops it
    # from the reward-campaign exclusions) while this evaluation holds the
    # completed record standing in for it.
    twitch, _, _ = evaluation_twitch(structure=reward_campaign(*lane_choice()))
    evaluation_entries(monkeypatch, twitch, [listing()])
    twitch.reward_campaign_ids.discard("quest-1")

    _, entries = evaluation_entries(monkeypatch, twitch, [], COMPLETED_QUEST_WITH_GAME)

    assert [entry["skip_reason"] for entry in entries] == ["waiting_for_lane_selection"]
    assert "quest-1" not in twitch.reward_campaign_ids


@pytest.mark.parametrize(
    "answer,expected",
    [
        (
            {"data": {"dropsCampaign": reward_campaign(*lane_choice())}},
            "waiting_for_lane_selection",
        ),
        (RetryError("RewardCampaignDetails", []), "reward_groups_not_loaded"),
    ],
)
def test_no_watch_time_listing_elsewhere_does_not_change_this_pass(
    monkeypatch, answer, expected
):
    # Another evaluation gets a listing that asks for no watch time after
    # this one looked the quest up, before this one logs it.
    twitch, _, _ = evaluation_twitch()

    def post_gql_request_raw(operation_name, payload):
        if isinstance(answer, Exception):
            raise answer
        return copy.deepcopy(answer)

    twitch.gql.post_gql_request_raw = post_gql_request_raw
    real = Twitch._Twitch__completed_drop_ids_from_inventory

    def other_evaluation_meanwhile(self, inventory):
        self._Twitch__forget_watch_reward_lookup("quest-1")
        return real(self, inventory)

    monkeypatch.setattr(
        Twitch,
        "_Twitch__completed_drop_ids_from_inventory",
        other_evaluation_meanwhile,
    )

    _, entries = evaluation_entries(monkeypatch, twitch, [listing()])

    assert [entry["skip_reason"] for entry in entries] == [expected]


@pytest.mark.parametrize(
    "path,expected",
    [
        (["dropsCampaign", "game"], "waiting_for_lane_selection"),
        (["dropsCampaign", "game", "displayName"], "waiting_for_lane_selection"),
        # A reward's own image says nothing of whether watching earns it.
        (
            ["dropsCampaign", "rewardGroups", 0, "rewards", 0, "thumbnailURL"],
            "waiting_for_lane_selection",
        ),
        # The group's lane leaves it out whatever its criteria say.
        (
            ["dropsCampaign", "rewardGroups", 0, "progressCriteria", "channels"],
            "waiting_for_lane_selection",
        ),
        (
            ["dropsCampaign", "rewardGroups", 0, "progressCriteria"],
            "waiting_for_lane_selection",
        ),
        (["dropsCampaign", "rewardGroups", 0, "lane"], "reward_groups_not_loaded"),
        (["dropsCampaign", "rewardGroups", 0, "id"], "waiting_for_lane_selection"),
        (["dropsCampaign", "rewardGroups", 0], "reward_groups_not_loaded"),
        # Converting the campaign reads its dates.
        (["dropsCampaign", "startAt"], "reward_groups_not_loaded"),
        (["dropsCampaign", "endAt"], "reward_groups_not_loaded"),
        (["dropsCampaign"], "reward_groups_not_loaded"),
        (None, "reward_groups_not_loaded"),
    ],
)
def test_error_elsewhere_in_the_answer_does_not_hide_the_groups(
    monkeypatch, path, expected
):
    error = {"message": "service error"}
    if path is not None:
        error["path"] = path
    twitch, _, _ = evaluation_twitch()
    twitch.gql.post_gql_request_raw = lambda operation_name, payload: {
        "data": {"dropsCampaign": reward_campaign(*lane_choice())},
        "errors": [error],
    }

    _, entries = evaluation_entries(monkeypatch, twitch, [listing()])

    assert [entry["skip_reason"] for entry in entries] == [expected]


def test_error_that_took_its_group_with_it_leaves_the_groups_unknown(monkeypatch):
    # A group's field that cannot be null failed, and Twitch nulled the
    # group in its place.
    twitch, _, _ = evaluation_twitch()
    structure = reward_campaign(*lane_choice())
    structure["rewardGroups"] = [None]
    twitch.gql.post_gql_request_raw = lambda operation_name, payload: {
        "data": {"dropsCampaign": structure},
        "errors": [
            {
                "message": "service error",
                "path": ["dropsCampaign", "rewardGroups", 0, "name"],
            }
        ],
    }

    _, entries = evaluation_entries(monkeypatch, twitch, [listing()])

    assert [entry["skip_reason"] for entry in entries] == ["reward_groups_not_loaded"]


def test_answer_with_one_failed_group_says_the_groups_did_not_all_load(monkeypatch):
    # The group in the configured category lost its criteria; the other
    # group, in a category that isn't configured, came back whole.
    twitch, _, _ = evaluation_twitch(watch_group(progress(minutes=5)))
    failed = watch_group()
    failed["progressCriteria"] = None
    answers = [
        {
            "data": {
                "dropsCampaign": reward_campaign(
                    watch_group(categories=[OTHER_CATEGORY]) | {"id": "group-other"},
                    failed,
                )
            },
            "errors": [
                {
                    "message": "service error",
                    "path": ["dropsCampaign", "rewardGroups", 1, "progressCriteria"],
                }
            ],
        }
    ]
    twitch.gql.post_gql_request_raw = lambda operation_name, payload: copy.deepcopy(
        answers[0]
    )

    (deadlines, _), entries = evaluation_entries(monkeypatch, twitch, [listing()])

    # Stored for the group that loaded, as before; logged as not loaded
    # rather than as in a category that isn't configured.
    assert [entry["skip_reason"] for entry in entries] == ["reward_groups_not_loaded"]
    assert deadlines == {}
    details = twitch.watch_reward_campaigns["quest-1"]["_watch_reward"]
    assert details["groups_incomplete"] is True

    # The next lookup has every group: the missing category is added.
    answers[0] = {
        "data": {
            "dropsCampaign": reward_campaign(
                watch_group(categories=[OTHER_CATEGORY]) | {"id": "group-other"},
                watch_group(),
            )
        }
    }
    details["categories_checked_at"] = 0
    details["read_at"] = 0

    (deadlines, _), entries = evaluation_entries(monkeypatch, twitch, [listing()])

    assert (
        twitch.watch_reward_campaigns["quest-1"]["_watch_reward"]["groups_incomplete"]
        is False
    )
    assert set(deadlines) == {"example-game"}


def test_recheck_with_a_failed_group_says_the_groups_did_not_all_load(monkeypatch):
    # Stored from a whole answer with a group in a category that isn't
    # configured. Twitch then adds a group, whose criteria fail.
    twitch, _, _ = evaluation_twitch(watch_group(progress(minutes=5)))
    other = watch_group(categories=[OTHER_CATEGORY]) | {"id": "group-other"}
    answers = [{"data": {"dropsCampaign": reward_campaign(other)}}]
    twitch.gql.post_gql_request_raw = lambda operation_name, payload: copy.deepcopy(
        answers[0]
    )
    _, entries = evaluation_entries(monkeypatch, twitch, [listing()])
    assert [entry["skip_reason"] for entry in entries] == ["category_not_configured"]

    added = watch_group()
    added["progressCriteria"] = None
    answers[0] = {
        "data": {"dropsCampaign": reward_campaign(other, added)},
        "errors": [
            {
                "message": "service error",
                "path": ["dropsCampaign", "rewardGroups", 1, "progressCriteria"],
            }
        ],
    }
    details = twitch.watch_reward_campaigns["quest-1"]["_watch_reward"]
    details["categories_checked_at"] = 0
    details["read_at"] = 0

    _, entries = evaluation_entries(monkeypatch, twitch, [listing()])

    assert [entry["skip_reason"] for entry in entries] == ["reward_groups_not_loaded"]


def test_recheck_whose_watchable_groups_all_failed_says_they_did_not_load(
    monkeypatch,
):
    # Stored from a whole answer, its only group in a category that isn't
    # configured. A recheck then gets that group back with its criteria
    # failed: nothing converts.
    twitch, _, _ = evaluation_twitch(watch_group(progress(minutes=5)))
    other = watch_group(categories=[OTHER_CATEGORY]) | {"id": "group-other"}
    answers = [{"data": {"dropsCampaign": reward_campaign(other)}}]
    twitch.gql.post_gql_request_raw = lambda operation_name, payload: copy.deepcopy(
        answers[0]
    )
    _, entries = evaluation_entries(monkeypatch, twitch, [listing()])
    assert [entry["skip_reason"] for entry in entries] == ["category_not_configured"]

    failed = copy.deepcopy(other)
    failed["progressCriteria"] = None
    answers[0] = {
        "data": {"dropsCampaign": reward_campaign(failed)},
        "errors": [
            {
                "message": "service error",
                "path": ["dropsCampaign", "rewardGroups", 0, "progressCriteria"],
            }
        ],
    }
    details = twitch.watch_reward_campaigns["quest-1"]["_watch_reward"]
    details["categories_checked_at"] = 0
    details["read_at"] = 0

    _, entries = evaluation_entries(monkeypatch, twitch, [listing()])

    assert [entry["skip_reason"] for entry in entries] == ["reward_groups_not_loaded"]


def test_recheck_with_every_group_answered_clears_the_flag_without_a_group_to_watch(
    monkeypatch,
):
    # Stored from an answer whose group in the configured category failed.
    # A recheck answers every group, but none watching can earn now.
    twitch, _, _ = evaluation_twitch(watch_group(progress(minutes=5)))
    other = watch_group(categories=[OTHER_CATEGORY]) | {"id": "group-other"}
    failed = watch_group()
    failed["progressCriteria"] = None
    answers = [
        {
            "data": {"dropsCampaign": reward_campaign(other, failed)},
            "errors": [
                {
                    "message": "service error",
                    "path": ["dropsCampaign", "rewardGroups", 1, "progressCriteria"],
                }
            ],
        }
    ]
    twitch.gql.post_gql_request_raw = lambda operation_name, payload: copy.deepcopy(
        answers[0]
    )
    _, entries = evaluation_entries(monkeypatch, twitch, [listing()])
    assert [entry["skip_reason"] for entry in entries] == ["reward_groups_not_loaded"]

    answers[0] = {"data": {"dropsCampaign": reward_campaign(*lane_choice())}}
    details = twitch.watch_reward_campaigns["quest-1"]["_watch_reward"]
    details["categories_checked_at"] = 0
    details["read_at"] = 0

    _, entries = evaluation_entries(monkeypatch, twitch, [listing()])

    assert [entry["skip_reason"] for entry in entries] == ["category_not_configured"]


def test_recheck_is_taken_under_the_lock(monkeypatch):
    # Two evaluations can find the recheck due at once: the one that asks
    # notes it under the lock, so the other sees it taken and doesn't ask
    # (its answer could otherwise land after a newer one).
    twitch, _, _ = evaluation_twitch(watch_group(progress(minutes=5)))
    other = watch_group(categories=[OTHER_CATEGORY]) | {"id": "group-other"}
    requests = []

    def post_gql_request_raw(operation_name, payload):
        requests.append(operation_name)
        return {"data": {"dropsCampaign": reward_campaign(other)}}

    twitch.gql.post_gql_request_raw = post_gql_request_raw
    evaluation_entries(monkeypatch, twitch, [listing()])
    stored = twitch.watch_reward_campaigns["quest-1"]
    stored["_watch_reward"]["categories_checked_at"] = 0
    stored["_watch_reward"]["read_at"] = 0
    requests.clear()
    lock = twitch_module._watch_reward_lock(twitch)
    free_while_checking = []

    def probe():
        if lock.acquire(blocking=False):
            lock.release()
            free_while_checking.append(True)
        else:
            free_while_checking.append(False)

    class Clock:
        def __getattr__(self, name):
            return getattr(time, name)

        def time(self):
            if not free_while_checking:
                other_thread = threading.Thread(target=probe)
                other_thread.start()
                other_thread.join(timeout=5)
            return time.time()

    monkeypatch.setattr(twitch_module, "time", Clock())

    twitch._Twitch__recheck_watch_reward_categories(stored)
    twitch._Twitch__recheck_watch_reward_categories(stored)

    assert free_while_checking == [False]
    assert requests == ["RewardCampaignDetails"]


def test_recheck_answer_goes_to_the_record_stored_when_it_comes_back(monkeypatch):
    # A channel listing replaces the stored record while the recheck's
    # request is on its way; the answer has a group that failed.
    twitch, _, _ = evaluation_twitch(watch_group(progress(minutes=5)))
    other = watch_group(categories=[OTHER_CATEGORY]) | {"id": "group-other"}
    twitch.gql.post_gql_request_raw = lambda operation_name, payload: {
        "data": {"dropsCampaign": reward_campaign(other)}
    }
    evaluation_entries(monkeypatch, twitch, [listing()])
    stored = twitch.watch_reward_campaigns["quest-1"]
    stored["_watch_reward"]["categories_checked_at"] = 0
    stored["_watch_reward"]["read_at"] = 0
    failed = watch_group()
    failed["progressCriteria"] = None

    def post_gql_request_raw(operation_name, payload):
        twitch.watch_reward_campaigns["quest-1"] = copy.deepcopy(stored)
        return {
            "data": {"dropsCampaign": reward_campaign(other, failed)},
            "errors": [
                {
                    "message": "service error",
                    "path": ["dropsCampaign", "rewardGroups", 1, "progressCriteria"],
                }
            ],
        }

    twitch.gql.post_gql_request_raw = post_gql_request_raw

    twitch._Twitch__recheck_watch_reward_categories(stored)

    current = twitch.watch_reward_campaigns["quest-1"]
    assert current is not stored
    assert current["_watch_reward"]["groups_incomplete"] is True


def test_recheck_not_due_gives_the_record_stored_now(monkeypatch):
    # A channel listing replaced the record this evaluation read.
    twitch, _, _ = evaluation_twitch(watch_group(progress(minutes=5)))
    evaluation_entries(monkeypatch, twitch, [listing()])
    read = twitch.watch_reward_campaigns["quest-1"]
    twitch._Twitch__remember_watch_reward_campaign(copy.deepcopy(read))
    current = twitch.watch_reward_campaigns["quest-1"]
    assert current is not read

    assert twitch._Twitch__recheck_watch_reward_categories(read) is current


def test_evaluation_uses_the_record_a_recheck_answered_for(monkeypatch):
    # A channel listing, requested before the recheck, replaces the stored
    # record while the recheck's request is on its way; the recheck finds
    # a group in the configured category.
    twitch, _, _ = evaluation_twitch(watch_group(progress(minutes=5)))
    other = watch_group(categories=[OTHER_CATEGORY]) | {"id": "group-other"}
    twitch.gql.post_gql_request_raw = lambda operation_name, payload: {
        "data": {"dropsCampaign": reward_campaign(other)}
    }
    _, entries = evaluation_entries(monkeypatch, twitch, [listing()])
    assert [entry["skip_reason"] for entry in entries] == ["category_not_configured"]
    stored = twitch.watch_reward_campaigns["quest-1"]
    stored["_watch_reward"]["categories_checked_at"] = 0
    stored["_watch_reward"]["read_at"] = 0

    def post_gql_request_raw(operation_name, payload):
        twitch.watch_reward_campaigns["quest-1"] = copy.deepcopy(stored)
        return {"data": {"dropsCampaign": reward_campaign(other, watch_group())}}

    twitch.gql.post_gql_request_raw = post_gql_request_raw

    (deadlines, _), _ = evaluation_entries(monkeypatch, twitch, [listing()])

    assert set(deadlines) == {"example-game"}


def test_older_recheck_answering_last_does_not_date_back_a_newer_ones_word(
    monkeypatch,
):
    # Recheck A is on its way past the retry interval; a channel listing is
    # requested, then recheck B, which finds a group in the configured
    # category; A answers after B, and the listing last.
    twitch, _, _ = evaluation_twitch(watch_group(progress(minutes=5)))
    other = watch_group(categories=[OTHER_CATEGORY]) | {"id": "group-other"}
    twitch.gql.post_gql_request_raw = lambda operation_name, payload: {
        "data": {"dropsCampaign": reward_campaign(other)}
    }
    evaluation_entries(monkeypatch, twitch, [listing()])
    stored = twitch.watch_reward_campaigns["quest-1"]
    assert [c["id"] for c in stored["_watch_reward"]["categories"]] == ["888"]
    older_listing = copy.deepcopy(stored)
    stored["_watch_reward"]["categories_checked_at"] = 0
    stored["_watch_reward"]["read_at"] = 0
    listing_requested = []

    def recheck_a(operation_name, payload):
        listing_requested.append(
            (time.time(), next(twitch_module._WATCH_REWARD_REQUEST_ORDER))
        )
        # The retry interval has passed since A was sent.
        twitch.watch_reward_campaigns["quest-1"]["_watch_reward"][
            "categories_checked_at"
        ] = 0
        twitch.gql.post_gql_request_raw = lambda operation_name, payload: {
            "data": {"dropsCampaign": reward_campaign(other, watch_group())}
        }
        twitch._Twitch__recheck_watch_reward_categories(stored)
        return {"data": {"dropsCampaign": reward_campaign(other)}}

    twitch.gql.post_gql_request_raw = recheck_a
    twitch._Twitch__recheck_watch_reward_categories(stored)
    assert {
        c["id"]
        for c in twitch.watch_reward_campaigns["quest-1"]["_watch_reward"]["categories"]
    } == {"777", "888"}

    twitch._Twitch__remember_watch_reward_campaign(
        older_listing, requested=listing_requested[0]
    )

    current = twitch.watch_reward_campaigns["quest-1"]
    assert {c["id"] for c in current["_watch_reward"]["categories"]} == {"777", "888"}


def test_older_channel_listing_does_not_undo_a_newer_recheck(monkeypatch):
    # A channel listing is requested; a recheck requested after it finds a
    # group that failed; the listing's answer, every group whole, comes in
    # last.
    twitch, _, _ = evaluation_twitch(watch_group(progress(minutes=5)))
    other = watch_group(categories=[OTHER_CATEGORY]) | {"id": "group-other"}
    twitch.gql.post_gql_request_raw = lambda operation_name, payload: {
        "data": {"dropsCampaign": reward_campaign(other)}
    }
    evaluation_entries(monkeypatch, twitch, [listing()])
    stored = twitch.watch_reward_campaigns["quest-1"]
    older_listing = copy.deepcopy(stored)
    listing_requested = (time.time(), next(twitch_module._WATCH_REWARD_REQUEST_ORDER))
    stored["_watch_reward"]["categories_checked_at"] = 0
    stored["_watch_reward"]["read_at"] = 0
    failed = watch_group()
    failed["progressCriteria"] = None
    twitch.gql.post_gql_request_raw = lambda operation_name, payload: {
        "data": {"dropsCampaign": reward_campaign(other, failed)},
        "errors": [
            {
                "message": "service error",
                "path": ["dropsCampaign", "rewardGroups", 1, "progressCriteria"],
            }
        ],
    }
    twitch._Twitch__recheck_watch_reward_categories(stored)
    assert stored["_watch_reward"]["groups_incomplete"] is True

    twitch._Twitch__remember_watch_reward_campaign(
        older_listing, requested=listing_requested
    )

    current = twitch.watch_reward_campaigns["quest-1"]
    assert current is not stored
    assert current["_watch_reward"]["groups_incomplete"] is True


def partly_failed_answer(*groups):
    """A RewardCampaignDetails answer with the groups and one more, whose
    criteria failed."""
    failed = watch_group()
    failed["progressCriteria"] = None
    return {
        "data": {"dropsCampaign": reward_campaign(*groups, failed)},
        "errors": [
            {
                "message": "service error",
                "path": [
                    "dropsCampaign",
                    "rewardGroups",
                    len(groups),
                    "progressCriteria",
                ],
            }
        ],
    }


def test_older_lookup_does_not_undo_a_newer_ones_word_on_the_groups(monkeypatch):
    # Two evaluations look the quest up; the newer answer (a group failed)
    # is stored first, then the older one (every group) comes in.
    twitch, _, _ = evaluation_twitch(watch_group(progress(minutes=5)))
    other = watch_group(categories=[OTHER_CATEGORY]) | {"id": "group-other"}
    calls = []

    def post_gql_request_raw(operation_name, payload):
        calls.append(operation_name)
        if len(calls) == 1:
            twitch._Twitch__load_watch_reward_campaign(listing())
            return {"data": {"dropsCampaign": reward_campaign(other)}}
        return partly_failed_answer(other)

    twitch.gql.post_gql_request_raw = post_gql_request_raw

    twitch._Twitch__load_watch_reward_campaign(listing())

    assert len(calls) == 2
    details = twitch.watch_reward_campaigns["quest-1"]["_watch_reward"]
    assert details["groups_incomplete"] is True


def test_partly_failed_answer_replaces_an_earlier_reason(monkeypatch):
    # The first answer had only a lane group; the next adds a group that
    # watching could earn, whose criteria failed.
    twitch, _, _ = evaluation_twitch(structure=reward_campaign(*lane_choice()))
    _, entries = evaluation_entries(monkeypatch, twitch, [listing()])
    assert [entry["skip_reason"] for entry in entries] == ["waiting_for_lane_selection"]
    twitch.watch_reward_lookup_failures.clear()
    twitch.gql.post_gql_request_raw = (
        lambda operation_name, payload: partly_failed_answer(lane_group())
    )

    _, entries = evaluation_entries(monkeypatch, twitch, [listing()])

    assert [entry["skip_reason"] for entry in entries] == ["reward_groups_not_loaded"]


def test_older_lookup_does_not_undo_a_newer_one_that_converted_nothing(
    monkeypatch,
):
    # The newer answer has only the group that failed: nothing converts.
    twitch, _, _ = evaluation_twitch(watch_group(progress(minutes=5)))
    other = watch_group(categories=[OTHER_CATEGORY]) | {"id": "group-other"}
    calls = []

    def post_gql_request_raw(operation_name, payload):
        calls.append(operation_name)
        if len(calls) == 1:
            twitch._Twitch__load_watch_reward_campaign(listing())
            return {"data": {"dropsCampaign": reward_campaign(other)}}
        return partly_failed_answer()

    twitch.gql.post_gql_request_raw = post_gql_request_raw

    twitch._Twitch__load_watch_reward_campaign(listing())

    assert len(calls) == 2
    details = twitch.watch_reward_campaigns["quest-1"]["_watch_reward"]
    assert details["groups_incomplete"] is True


def test_older_unwatchable_answer_does_not_undo_a_newer_partly_failed_one(
    monkeypatch,
):
    # Neither answer converts: the newer one (a lane group and a group that
    # failed) is in first, then the older one (the lane group only).
    twitch, _, _ = evaluation_twitch(structure=reward_campaign(*lane_choice()))
    calls = []

    def post_gql_request_raw(operation_name, payload):
        calls.append(operation_name)
        if len(calls) == 1:
            twitch._Twitch__load_watch_reward_campaign(listing())
            return {"data": {"dropsCampaign": reward_campaign(*lane_choice())}}
        return partly_failed_answer(lane_group())

    twitch.gql.post_gql_request_raw = post_gql_request_raw

    twitch._Twitch__load_watch_reward_campaign(listing())

    assert len(calls) == 2
    assert "quest-1" not in twitch.watch_reward_campaigns
    _, entries = evaluation_entries(monkeypatch, twitch, [listing()])
    assert len(calls) == 2
    assert [entry["skip_reason"] for entry in entries] == ["reward_groups_not_loaded"]


def test_lookup_without_an_answer_keeps_a_partly_failed_answers_word(monkeypatch):
    # Lookups A, B and C are requested in that order. B answers first (a
    # lane group and a group that failed), then C gets no answer, then A
    # comes in with the lane group only.
    twitch, _, _ = evaluation_twitch(structure=reward_campaign(*lane_choice()))
    calls = []

    def post_gql_request_raw(operation_name, payload):
        calls.append(operation_name)
        if len(calls) == 1:
            twitch._Twitch__load_watch_reward_campaign(listing())
            # C was sent before B's answer was in.
            twitch.watch_reward_lookup_failures.clear()
            twitch._Twitch__load_watch_reward_campaign(listing())
            return {"data": {"dropsCampaign": reward_campaign(*lane_choice())}}
        if len(calls) == 2:
            return partly_failed_answer(lane_group())
        return {}

    twitch.gql.post_gql_request_raw = post_gql_request_raw

    twitch._Twitch__load_watch_reward_campaign(listing())

    assert len(calls) == 3
    _, entries = evaluation_entries(monkeypatch, twitch, [listing()])
    assert len(calls) == 3
    assert [entry["skip_reason"] for entry in entries] == ["reward_groups_not_loaded"]


@pytest.mark.parametrize("survivors", [True, False])
def test_lookup_answer_after_an_older_channel_listing_keeps_its_word(
    monkeypatch, survivors
):
    # A channel listing is requested, then the lookup; the listing's record,
    # with progress, is stored while the lookup (a group failed) is on its
    # way.
    twitch, _, _ = evaluation_twitch(watch_group(progress(minutes=5)))
    other = watch_group(categories=[OTHER_CATEGORY]) | {"id": "group-other"}
    twitch.gql.post_gql_request_raw = lambda operation_name, payload: {
        "data": {"dropsCampaign": reward_campaign(other, watch_group())}
    }
    evaluation_entries(monkeypatch, twitch, [listing()])
    channel_record = copy.deepcopy(twitch.watch_reward_campaigns.pop("quest-1"))
    assert channel_record["_watch_reward"]["progress_known"] is True
    listing_requested = (time.time(), next(twitch_module._WATCH_REWARD_REQUEST_ORDER))

    def post_gql_request_raw(operation_name, payload):
        twitch._Twitch__remember_watch_reward_campaign(
            channel_record, requested=listing_requested
        )
        return partly_failed_answer(other) if survivors else partly_failed_answer()

    twitch.gql.post_gql_request_raw = post_gql_request_raw

    twitch._Twitch__load_watch_reward_campaign(listing())

    details = twitch.watch_reward_campaigns["quest-1"]["_watch_reward"]
    assert details["progress_known"] is True
    assert details["groups_incomplete"] is True


def test_recheck_answer_does_not_undo_a_newer_listing(monkeypatch):
    # A channel listing requested after the recheck stores the record, every
    # group answered, before the recheck's answer (one group failed) is in.
    twitch, _, _ = evaluation_twitch(watch_group(progress(minutes=5)))
    other = watch_group(categories=[OTHER_CATEGORY]) | {"id": "group-other"}
    twitch.gql.post_gql_request_raw = lambda operation_name, payload: {
        "data": {"dropsCampaign": reward_campaign(other)}
    }
    evaluation_entries(monkeypatch, twitch, [listing()])
    stored = twitch.watch_reward_campaigns["quest-1"]
    stored["_watch_reward"]["categories_checked_at"] = 0
    stored["_watch_reward"]["read_at"] = 0
    failed = watch_group()
    failed["progressCriteria"] = None

    def post_gql_request_raw(operation_name, payload):
        twitch._Twitch__remember_watch_reward_campaign(
            copy.deepcopy(stored),
            requested=(time.time(), next(twitch_module._WATCH_REWARD_REQUEST_ORDER)),
        )
        return {
            "data": {"dropsCampaign": reward_campaign(other, failed)},
            "errors": [
                {
                    "message": "service error",
                    "path": ["dropsCampaign", "rewardGroups", 1, "progressCriteria"],
                }
            ],
        }

    twitch.gql.post_gql_request_raw = post_gql_request_raw

    twitch._Twitch__recheck_watch_reward_categories(stored)

    current = twitch.watch_reward_campaigns["quest-1"]
    assert current["_watch_reward"]["groups_incomplete"] is False


def test_failed_group_does_not_stop_mining_the_groups_that_loaded(monkeypatch):
    twitch, _, _ = evaluation_twitch(watch_group(progress(minutes=5)))
    failed = watch_group(categories=[OTHER_CATEGORY]) | {"id": "group-other"}
    failed["progressCriteria"] = None
    twitch.gql.post_gql_request_raw = lambda operation_name, payload: {
        "data": {"dropsCampaign": reward_campaign(watch_group(), failed)},
        "errors": [
            {
                "message": "service error",
                "path": ["dropsCampaign", "rewardGroups", 1, "progressCriteria"],
            }
        ],
    }

    (deadlines, _), _ = evaluation_entries(monkeypatch, twitch, [listing()])

    assert set(deadlines) == {"example-game"}


def test_failed_criteria_of_a_group_watching_could_earn_leave_the_groups_unknown(
    monkeypatch, caplog
):
    twitch, _, _ = evaluation_twitch()
    twitch.log_drop_checks = True
    twitch.gql.post_gql_request_raw = lambda operation_name, payload: {
        "data": {"dropsCampaign": reward_campaign(watch_group())},
        "errors": [
            {
                "message": "service error",
                "path": [
                    "dropsCampaign",
                    "rewardGroups",
                    0,
                    "progressCriteria",
                    "channels",
                ],
            }
        ],
    }

    with caplog.at_level(logging.DEBUG, logger=twitch_module.__name__):
        _, entries = evaluation_entries(monkeypatch, twitch, [listing()])

    assert [entry["skip_reason"] for entry in entries] == ["reward_groups_not_loaded"]
    # Twitch answered: the log says which groups failed, not that it didn't.
    messages = [record.getMessage() for record in caplog.records]
    assert not any("did not answer" in message for message in messages)
    assert any("reward groups failed to load" in message for message in messages)


def test_failed_criterion_that_nulled_its_criteria_leaves_the_groups_unknown(
    monkeypatch,
):
    # requirementType cannot be null, so Twitch nulled the criteria with it.
    twitch, _, _ = evaluation_twitch()
    group = watch_group()
    group["progressCriteria"] = None
    twitch.gql.post_gql_request_raw = lambda operation_name, payload: {
        "data": {"dropsCampaign": reward_campaign(group)},
        "errors": [
            {
                "message": "service error",
                "path": [
                    "dropsCampaign",
                    "rewardGroups",
                    0,
                    "progressCriteria",
                    "requirementType",
                ],
            }
        ],
    }

    _, entries = evaluation_entries(monkeypatch, twitch, [listing()])

    assert [entry["skip_reason"] for entry in entries] == ["reward_groups_not_loaded"]


def test_two_failed_fields_of_a_group_leave_the_groups_unknown(monkeypatch):
    # Its minutes and its categories both came back null: neither says the
    # group can't be watched for while the other is unknown.
    twitch, _, _ = evaluation_twitch()
    group = watch_group(categories=None, requirements={"minutesWatched": None})
    group["progressCriteria"]["categories"] = None
    twitch.gql.post_gql_request_raw = lambda operation_name, payload: {
        "data": {"dropsCampaign": reward_campaign(group)},
        "errors": [
            {
                "message": "service error",
                "path": ["dropsCampaign", "rewardGroups", 0, *field],
            }
            for field in (
                ["progressCriteria", "requirements", "minutesWatched"],
                ["progressCriteria", "categories"],
            )
        ],
    }

    _, entries = evaluation_entries(monkeypatch, twitch, [listing()])

    assert [entry["skip_reason"] for entry in entries] == ["reward_groups_not_loaded"]
    assert twitch.watch_reward_unwatchable["quest-1"]["groups"] is None


@pytest.mark.parametrize(
    "field",
    [
        ["progressCriteria", "isRepeatable"],
        ["progressCriteria", "repeatableConfig", "resetIntervalSeconds"],
    ],
)
def test_error_on_a_field_converting_does_not_read_keeps_the_quest(monkeypatch, field):
    twitch, _, _ = evaluation_twitch(watch_group(progress(minutes=5)))
    group = watch_group()
    target = group
    for key in field[:-1]:
        target = target[key]
    target[field[-1]] = None
    twitch.gql.post_gql_request_raw = lambda operation_name, payload: {
        "data": {"dropsCampaign": reward_campaign(group)},
        "errors": [
            {
                "message": "service error",
                "path": ["dropsCampaign", "rewardGroups", 0, *field],
            }
        ],
    }

    (deadlines, _), _ = evaluation_entries(monkeypatch, twitch, [listing()])

    assert set(deadlines) == {"example-game"}
    assert "quest-1" in twitch.watch_reward_campaigns


@pytest.mark.parametrize(
    "left_out,field",
    [
        # The lane leaves the group out whatever its channels are.
        ("lane", ["progressCriteria", "channels"]),
        # Its subscription requirement does, whatever its lane is.
        ("sub", ["lane"]),
    ],
)
def test_error_on_a_group_left_out_anyway_does_not_stop_the_others(
    monkeypatch, left_out, field
):
    # The other group can be watched for.
    twitch, _, _ = evaluation_twitch(watch_group(progress(minutes=5)))
    # The reward-group lookup carries no progress.
    other = lane_group() if left_out == "lane" else sub_group()
    del other["self"]
    twitch.gql.post_gql_request_raw = lambda operation_name, payload: {
        "data": {"dropsCampaign": reward_campaign(other, watch_group())},
        "errors": [
            {
                "message": "service error",
                "path": ["dropsCampaign", "rewardGroups", 0, *field],
            }
        ],
    }

    (deadlines, _), _ = evaluation_entries(monkeypatch, twitch, [listing()])

    assert set(deadlines) == {"example-game"}
    assert "quest-1" in twitch.watch_reward_campaigns


def test_null_reward_groups_leave_the_groups_unknown(monkeypatch):
    twitch, _, _ = evaluation_twitch()
    structure = reward_campaign()
    structure["rewardGroups"] = None
    twitch.gql.post_gql_request_raw = lambda operation_name, payload: {
        "data": {"dropsCampaign": structure}
    }

    _, entries = evaluation_entries(monkeypatch, twitch, [listing()])

    assert [entry["skip_reason"] for entry in entries] == ["reward_groups_not_loaded"]


def test_watch_time_listing_during_the_lookup_cooldown_undoes_a_no_watch_one(
    monkeypatch,
):
    # A lookup failed; a listing then said the quest asks for no watch time,
    # and a newer one says it asks for watch time while the lookup waits out
    # its retry delay.
    twitch, _, _ = evaluation_twitch()

    def post_gql_request_raw(operation_name, payload):
        raise RetryError("RewardCampaignDetails", [])

    twitch.gql.post_gql_request_raw = post_gql_request_raw
    evaluation_entries(monkeypatch, twitch, [listing()])
    evaluation_entries(monkeypatch, twitch, [listing(unlockRequirements=SUB_ONLY)])
    evaluation_entries(monkeypatch, twitch, [listing()])

    _, entries = evaluation_entries(
        monkeypatch, twitch, [listing(unlockRequirements=None)]
    )
    assert [entry["skip_reason"] for entry in entries] == ["reward_groups_not_loaded"]


def test_watch_time_listing_during_the_lookup_cooldown_outranks_an_older_one(
    monkeypatch,
):
    # A lookup found every group on a lane. Evaluation A requests a listing
    # that says the quest asks for no watch time; before it answers,
    # evaluation B reads a newer one that says it asks for watch time, while
    # the lookup waits out its retry delay.
    twitch, _, _ = evaluation_twitch(structure=reward_campaign(*lane_choice()))
    evaluation_entries(monkeypatch, twitch, [listing()])

    def dashboard(self):
        _, entries = evaluation_entries(monkeypatch, twitch, [listing()])
        assert [entry["skip_reason"] for entry in entries] == [
            "waiting_for_lane_selection"
        ]
        return [listing(unlockRequirements=SUB_ONLY)]

    monkeypatch.setattr(
        Twitch, "_Twitch__get_reward_campaigns_raw_query", lambda self: ([], [])
    )
    monkeypatch.setattr(
        Twitch, "_Twitch__awarded_benefits", lambda self, inventory: (set(), set())
    )
    monkeypatch.setattr(
        Twitch,
        "_Twitch__get_drops_dashboard",
        lambda self, status="OPEN": dashboard(self),
    )
    twitch._Twitch__active_drop_category_slugs_from_campaigns({}, {"example-game"})

    _, entries = evaluation_entries(
        monkeypatch, twitch, [listing(unlockRequirements=None)]
    )
    assert [entry["skip_reason"] for entry in entries] == ["waiting_for_lane_selection"]
    assert entries[0]["excluded_reward_groups"] == {"lane": LANE_CHOICE_NAMES}


def test_lookup_sent_before_a_no_watch_time_listing_stays_out_after_a_failure(
    monkeypatch,
):
    # Lookup A is on its way back while another evaluation gets a listing
    # that asks for no watch time, and then a listing that asks for watch
    # time again sends lookup B, which fails.
    twitch, _, _ = evaluation_twitch()
    calls = []

    def post_gql_request_raw(operation_name, payload):
        calls.append(operation_name)
        if len(calls) == 1:
            twitch._Twitch__forget_watch_reward_lookup("quest-1")
            assert twitch._Twitch__load_watch_reward_campaign(listing()) == (
                None,
                {
                    "order": twitch.watch_reward_unwatchable["quest-1"]["order"],
                    "listing": twitch.watch_reward_unwatchable["quest-1"]["order"],
                    "groups": None,
                    "floor": twitch.watch_reward_unwatchable["quest-1"]["floor"],
                },
            )
            return {"data": {"dropsCampaign": reward_campaign(*lane_choice())}}
        raise RetryError("RewardCampaignDetails", [])

    twitch.gql.post_gql_request_raw = post_gql_request_raw

    assert twitch._Twitch__load_watch_reward_campaign(listing())[0] is None

    assert len(calls) == 2
    assert twitch.watch_reward_unwatchable["quest-1"]["groups"] is None
    _, entries = evaluation_entries(
        monkeypatch, twitch, [listing(unlockRequirements=None)]
    )
    assert [entry["skip_reason"] for entry in entries] == ["reward_groups_not_loaded"]


def test_lookup_for_a_listing_older_than_a_no_watch_time_one_does_not_undo_it(
    monkeypatch,
):
    # Evaluation A reads a listing that asks for watch time; before it sends
    # the lookup, evaluation B reads a newer listing that asks for none. A's
    # lookup, sent last, fails.
    twitch, _, _ = evaluation_twitch()

    def post_gql_request_raw(operation_name, payload):
        raise RetryError("RewardCampaignDetails", [])

    twitch.gql.post_gql_request_raw = post_gql_request_raw

    def dashboard(self):
        if not getattr(dashboard, "ran", False):
            dashboard.ran = True
            _, entries = evaluation_entries(
                monkeypatch, twitch, [listing(unlockRequirements=SUB_ONLY)]
            )
            assert [entry["skip_reason"] for entry in entries] == [
                "requires_subscription_or_purchase"
            ]
            monkeypatch.setattr(
                Twitch,
                "_Twitch__get_drops_dashboard",
                lambda self, status="OPEN": [listing()],
            )
        return [listing()]

    # A's listing is requested (and its order taken) before B runs inside it.
    monkeypatch.setattr(
        Twitch, "_Twitch__get_reward_campaigns_raw_query", lambda self: ([], [])
    )
    monkeypatch.setattr(
        Twitch, "_Twitch__awarded_benefits", lambda self, inventory: (set(), set())
    )
    monkeypatch.setattr(
        Twitch,
        "_Twitch__get_drops_dashboard",
        lambda self, status="OPEN": dashboard(self),
    )
    twitch._Twitch__active_drop_category_slugs_from_campaigns({}, {"example-game"})

    _, entries = evaluation_entries(
        monkeypatch, twitch, [listing(unlockRequirements=None)]
    )
    assert [entry["skip_reason"] for entry in entries] == ["missing_game_metadata"]


def test_resolved_details_stand_in_for_an_unlisted_quest_the_lookup_knows(
    monkeypatch,
):
    # Neither listing source names the quest this pass, and the inventory
    # gives only its ID: its details are looked up, filed under "Special
    # Events".
    twitch, _, _ = evaluation_twitch(structure=reward_campaign(*lane_choice()))
    evaluation_entries(monkeypatch, twitch, [listing()])
    resolved = []

    def details(self, campaigns, may_be_stale=False, **_):
        resolved.extend(campaign["id"] for campaign in campaigns)
        return [
            {
                "id": campaign["id"],
                "name": "Launch Celebration",
                "status": "ACTIVE",
                "startAt": START_AT,
                "endAt": END_AT,
                "game": {"id": "509663", "displayName": "Special Events"},
                "timeBasedDrops": [],
            }
            for campaign in campaigns
        ]

    monkeypatch.setattr(Twitch, "_Twitch__get_campaigns_details", details)

    (_, twitch_games), entries = evaluation_entries(
        monkeypatch, twitch, [], COMPLETED_QUEST
    )

    assert resolved == ["quest-1"]
    assert [entry["skip_reason"] for entry in entries] == ["waiting_for_lane_selection"]
    assert "special-events" not in twitch_games

    # Resolved once, as a completed Drop campaign's details are.
    (_, twitch_games), entries = evaluation_entries(
        monkeypatch, twitch, [], COMPLETED_QUEST
    )
    assert resolved == ["quest-1"]
    assert "special-events" not in twitch_games


def test_quest_filed_under_a_category_before_its_lookup_is_not_counted_there(
    monkeypatch,
):
    # A pass before any lookup files the quest's completed record under
    # "Special Events". Its lookup then finds every group on a lane; later
    # the inventory gives only its ID and no listing names it.
    twitch, _, _ = evaluation_twitch(structure=reward_campaign(*lane_choice()))
    evaluation_entries(monkeypatch, twitch, [], COMPLETED_QUEST_WITH_GAME)
    assert twitch.campaign_game_slugs.get("quest-1") == "special-events"
    evaluation_entries(monkeypatch, twitch, [listing()])
    resolved = []

    def details(self, campaigns, may_be_stale=False, **_):
        resolved.extend(campaign["id"] for campaign in campaigns)
        return []

    monkeypatch.setattr(Twitch, "_Twitch__get_campaigns_details", details)

    (_, twitch_games), _ = evaluation_entries(monkeypatch, twitch, [], COMPLETED_QUEST)

    # Not asked for again, as for a completed Drop campaign.
    assert resolved == []
    assert "special-events" not in twitch_games


def test_no_watch_time_listing_requested_before_a_lookup_does_not_undo_it(
    monkeypatch,
):
    # This evaluation's listing, requested first, says the quest asks for no
    # watch time; another evaluation's reward-group lookup, sent after it was
    # requested, answers before it is read.
    twitch, _, _ = evaluation_twitch(structure=reward_campaign(*lane_choice()))

    def raw_query(self):
        assert self._Twitch__load_watch_reward_campaign(listing())[0] is None
        return [], []

    monkeypatch.setattr(Twitch, "_Twitch__get_reward_campaigns_raw_query", raw_query)
    _, entries = evaluation_entries(
        monkeypatch,
        twitch,
        [listing(unlockRequirements=SUB_ONLY)],
        raw_query_patched=True,
    )
    assert [entry["skip_reason"] for entry in entries] == [
        "requires_subscription_or_purchase"
    ]

    monkeypatch.setattr(
        Twitch, "_Twitch__get_reward_campaigns_raw_query", lambda self: ([], [])
    )
    _, entries = evaluation_entries(
        monkeypatch, twitch, [listing(unlockRequirements=None)], raw_query_patched=True
    )
    assert [entry["skip_reason"] for entry in entries] == ["waiting_for_lane_selection"]


@pytest.mark.parametrize("in_flight", [False, True])
def test_quest_stored_while_its_details_resolve_waits_for_the_next_evaluation(
    monkeypatch, in_flight
):
    # An earlier lookup failed. Neither listing source names the quest as
    # open this pass, and the inventory gives only its ID; a channel listing
    # on another thread stores the quest before its details are looked up
    # (which then answer from that record), or while Twitch answers them.
    twitch, _, _ = evaluation_twitch()

    def post_gql_request_raw(operation_name, payload):
        raise RetryError("RewardCampaignDetails", [])

    twitch.gql.post_gql_request_raw = post_gql_request_raw
    evaluation_entries(monkeypatch, twitch, [listing()])
    real = Twitch._Twitch__get_campaigns_details

    def details(self, campaigns, *args, **kwargs):
        if not (kwargs.get("may_be_stale") and campaigns):
            return real(self, campaigns, *args, **kwargs)
        self._Twitch__remember_watch_reward_campaign(
            campaign_from_channel_progress(
                reward_campaign(watch_group(progress(minutes=5)))
            )
        )
        if not in_flight:
            return real(self, campaigns, *args, **kwargs)
        # Twitch's own answer, sent before the quest was stored.
        assert [campaign["id"] for campaign in campaigns] == ["quest-1"]
        return [
            {
                "id": "quest-1",
                "name": "Launch Celebration",
                "status": "ACTIVE",
                "startAt": START_AT,
                "endAt": END_AT,
                "game": {"id": "509663", "displayName": "Special Events"},
                "timeBasedDrops": [],
            }
        ]

    monkeypatch.setattr(Twitch, "_Twitch__get_campaigns_details", details)

    (deadlines, _), entries = evaluation_entries(
        monkeypatch, twitch, [], COMPLETED_QUEST
    )

    # Not read as completed, nor watched for from a record this pass did not
    # check against the listings.
    assert entries == [] and deadlines == {}
    assert "quest-1" not in twitch.reward_campaign_ids
    assert "quest-1" not in twitch.campaign_game_slugs

    monkeypatch.setattr(Twitch, "_Twitch__get_campaigns_details", real)
    (deadlines, _), entries = evaluation_entries(
        monkeypatch, twitch, [], COMPLETED_QUEST
    )
    assert set(deadlines) == {"example-game"}


def test_failed_lookup_after_a_known_reason_outranks_an_older_no_watch_listing(
    monkeypatch,
):
    # A lookup found every group on a lane. Later, while this evaluation's
    # listing (which says the quest asks for no watch time) is on its way,
    # another evaluation's lookup is sent and fails.
    twitch, _, _ = evaluation_twitch(structure=reward_campaign(*lane_choice()))
    evaluation_entries(monkeypatch, twitch, [listing()])
    twitch.watch_reward_lookup_failures.clear()

    def post_gql_request_raw(operation_name, payload):
        raise RetryError("RewardCampaignDetails", [])

    twitch.gql.post_gql_request_raw = post_gql_request_raw

    def dashboard(self):
        assert self._Twitch__load_watch_reward_campaign(listing())[0] is None
        return [listing(unlockRequirements=SUB_ONLY)]

    evaluation_entries(monkeypatch, twitch, dashboard)

    _, entries = evaluation_entries(
        monkeypatch, twitch, [listing(unlockRequirements=None)]
    )
    assert [entry["skip_reason"] for entry in entries] == ["waiting_for_lane_selection"]
    assert entries[0]["excluded_reward_groups"] == {"lane": LANE_CHOICE_NAMES}


def test_newer_failed_lookup_outranks_a_no_watch_time_listing_sent_before_it(
    monkeypatch,
):
    # A failed lookup is on record. Later, while this evaluation's listing
    # (which says the quest asks for no watch time) is on its way, another
    # evaluation's lookup is sent and fails too.
    twitch, _, _ = evaluation_twitch()

    def post_gql_request_raw(operation_name, payload):
        raise RetryError("RewardCampaignDetails", [])

    twitch.gql.post_gql_request_raw = post_gql_request_raw
    evaluation_entries(monkeypatch, twitch, [listing()])
    twitch.watch_reward_lookup_failures.clear()

    def dashboard(self):
        assert self._Twitch__load_watch_reward_campaign(listing())[0] is None
        return [listing(unlockRequirements=SUB_ONLY)]

    evaluation_entries(monkeypatch, twitch, dashboard)

    _, entries = evaluation_entries(
        monkeypatch, twitch, [listing(unlockRequirements=None)]
    )
    assert [entry["skip_reason"] for entry in entries] == ["reward_groups_not_loaded"]


def test_raw_listing_requested_after_a_lookup_outranks_it(monkeypatch):
    # While the dashboard request (which leaves out the requirements) is on
    # its way, another evaluation's lookup answers; the listing query, sent
    # after that, says the quest asks for no watch time.
    twitch, _, _ = evaluation_twitch(structure=reward_campaign(*lane_choice()))

    def dashboard(self):
        assert self._Twitch__load_watch_reward_campaign(listing())[0] is None
        return [listing(unlockRequirements=None)]

    monkeypatch.setattr(
        Twitch,
        "_Twitch__get_reward_campaigns_raw_query",
        lambda self: ([listing(unlockRequirements=SUB_ONLY)], []),
    )
    _, entries = evaluation_entries(
        monkeypatch, twitch, dashboard, raw_query_patched=True
    )
    assert [entry["skip_reason"] for entry in entries] == [
        "requires_subscription_or_purchase"
    ]

    monkeypatch.setattr(
        Twitch, "_Twitch__get_reward_campaigns_raw_query", lambda self: ([], [])
    )
    _, entries = evaluation_entries(
        monkeypatch, twitch, [listing(unlockRequirements=None)], raw_query_patched=True
    )
    assert [entry["skip_reason"] for entry in entries] == ["missing_game_metadata"]


def channel_limited_group():
    group = watch_group(channels=[{"id": "1"}])
    group["name"] = "Channel Chest"
    return group


@pytest.mark.parametrize(
    "older,newer,expected",
    [
        # The slower, older answer does not replace the newer one.
        (
            reward_campaign(*fire_or_water()),
            reward_campaign(channel_limited_group()),
            {"channel_limited": ["Channel Chest"]},
        ),
        # An answer that says nothing keeps what one that did said.
        (
            RetryError("RewardCampaignDetails", []),
            reward_campaign(*fire_or_water()),
            {"lane": ["Fire", "Water"]},
        ),
        (
            reward_campaign(*fire_or_water()),
            RetryError("RewardCampaignDetails", []),
            {"lane": ["Fire", "Water"]},
        ),
    ],
)
def test_lookups_answered_out_of_order_keep_the_newer_word(older, newer, expected):
    # Two evaluation threads look the campaign up at once; the second is
    # sent and answered while the first is on its way back.
    twitch = bare_twitch(SimpleNamespace())
    answers = []

    def answer(value):
        if isinstance(value, Exception):
            raise value
        return {"data": {"dropsCampaign": copy.deepcopy(value)}}

    def post_gql_request_raw(operation_name, payload):
        answers.append(operation_name)
        if len(answers) == 1:
            assert twitch._Twitch__load_watch_reward_campaign(listing())[0] is None
            return answer(older)
        return answer(newer)

    twitch.gql.post_gql_request_raw = post_gql_request_raw

    assert twitch._Twitch__load_watch_reward_campaign(listing())[0] is None

    assert len(answers) == 2
    assert twitch.watch_reward_unwatchable["quest-1"]["groups"] == expected


@pytest.mark.parametrize("requirements", [listing()["unlockRequirements"], None])
def test_listing_stored_later_outranks_what_the_lookup_found(monkeypatch, requirements):
    twitch, _, _ = evaluation_twitch(
        watch_group(progress(minutes=5)), structure=reward_campaign(*lane_choice())
    )
    _, entries = evaluation_entries(monkeypatch, twitch, [listing()])
    assert entries[0]["skip_reason"] == "waiting_for_lane_selection"

    twitch._Twitch__remember_watch_reward_campaign(
        campaign_from_channel_progress(
            reward_campaign(watch_group(progress(minutes=5)))
        )
    )

    (deadlines, _), entries = evaluation_entries(
        monkeypatch, twitch, [listing(unlockRequirements=requirements)]
    )
    assert set(deadlines) == {"example-game"}
    assert [entry.get("skip_reason") for entry in entries] == [None]


def test_listing_stored_during_the_evaluation_keeps_the_reason_it_skipped(
    monkeypatch,
):
    # Another thread stores the campaign after this evaluation found nothing
    # to watch for in it, before the evaluation logs it.
    twitch, _, _ = evaluation_twitch(
        watch_group(progress(minutes=5)), structure=reward_campaign(*lane_choice())
    )
    real = Twitch._Twitch__completed_drop_ids_from_inventory

    def store_meanwhile(self, inventory):
        self._Twitch__remember_watch_reward_campaign(
            campaign_from_channel_progress(
                reward_campaign(watch_group(progress(minutes=5)))
            )
        )
        return real(self, inventory)

    monkeypatch.setattr(
        Twitch, "_Twitch__completed_drop_ids_from_inventory", store_meanwhile
    )

    _, entries = evaluation_entries(monkeypatch, twitch, [listing()])

    assert [entry["skip_reason"] for entry in entries] == ["waiting_for_lane_selection"]
    assert entries[0]["excluded_reward_groups"] == {"lane": LANE_CHOICE_NAMES}
    assert "quest-1" in twitch.watch_reward_campaigns
    # Stored, so channel discovery may pick it.
    assert "quest-1" not in twitch.reward_campaign_ids


def test_quest_stored_during_an_evaluation_without_requirements_stays_eligible(
    monkeypatch,
):
    # A lookup found every group on a lane. This evaluation's listing leaves
    # out the requirements, and the inventory has the completed record; a
    # channel listing on another thread stores the quest after conversion.
    twitch, _, _ = evaluation_twitch(structure=reward_campaign(*lane_choice()))
    evaluation_entries(monkeypatch, twitch, [listing()])
    twitch.reward_campaign_ids.discard("quest-1")
    real = Twitch._Twitch__completed_drop_ids_from_inventory

    def store_meanwhile(self, inventory):
        self._Twitch__remember_watch_reward_campaign(
            campaign_from_channel_progress(
                reward_campaign(watch_group(progress(minutes=5)))
            )
        )
        return real(self, inventory)

    monkeypatch.setattr(
        Twitch, "_Twitch__completed_drop_ids_from_inventory", store_meanwhile
    )

    evaluation_entries(
        monkeypatch,
        twitch,
        [listing(unlockRequirements=None)],
        COMPLETED_QUEST_WITH_GAME,
    )

    assert "quest-1" in twitch.watch_reward_campaigns
    assert "quest-1" not in twitch.reward_campaign_ids


@pytest.mark.parametrize(
    "overrides,inventory,expected",
    [
        ({"unlockRequirements": SUB_ONLY}, {}, "requires_subscription_or_purchase"),
        ({"unlockRequirements": SUB_ONLY}, COMPLETED_QUEST, "completed_campaign"),
        # Nothing says what it asks for: no ground to call it purchase-gated.
        ({"unlockRequirements": None}, {}, "missing_game_metadata"),
        ({"unlockRequirements": {}}, {}, "missing_game_metadata"),
        ({"unlockRequirements": {"subsGoal": 0}}, {}, "missing_game_metadata"),
        (
            {"unlockRequirements": {"subsGoal": None, "minuteWatchedGoal": None}},
            {},
            "missing_game_metadata",
        ),
        # Tied to one game (#563) and asking only for subscriptions: still
        # not watched for. One that asks for watch time is (see
        # test_game_tied_listing_is_looked_up_and_stored_game_tied).
        (
            {"isSitewide": False, "unlockRequirements": SUB_ONLY},
            {},
            "requires_subscription_or_purchase",
        ),
    ],
)
def test_evaluation_says_a_quest_that_watching_does_not_earn_is_not_minable(
    monkeypatch, overrides, inventory, expected
):
    twitch, lookups, _ = evaluation_twitch()
    sub_only = listing(**overrides)

    _, entries = evaluation_entries(monkeypatch, twitch, [sub_only], inventory)

    assert [entry["skip_reason"] for entry in entries] == [expected]
    assert lookups == []


def test_drop_campaign_without_a_game_is_still_missing_game_metadata(monkeypatch):
    twitch, _, _ = evaluation_twitch()
    campaign = {
        "id": "drop-1",
        "name": "No Game",
        "status": "ACTIVE",
        "startAt": START_AT,
        "endAt": END_AT,
        "game": None,
        "timeBasedDrops": [],
    }
    monkeypatch.setattr(
        Twitch, "_Twitch__get_campaigns_details", lambda self, campaigns, **_: []
    )

    _, entries = evaluation_entries(monkeypatch, twitch, [campaign])

    assert [entry["skip_reason"] for entry in entries] == ["missing_game_metadata"]


def category_streamer():
    return SimpleNamespace(
        username="quest-channel",
        channel_id="4242",
        from_category=True,
        from_badge_campaign=False,
        stream=SimpleNamespace(
            game_name=lambda: "Other Game", game={"id": "888", "name": "Other Game"}
        ),
    )


def test_channel_check_counts_the_campaign_under_the_streamed_category(monkeypatch):
    gql, _ = channel_listing(
        watch_group(
            progress(minutes=12, window=open_window()),
            categories=[CATEGORY, OTHER_CATEGORY],
        ),
        sub_group(),
    )
    twitch = bare_twitch(gql)
    twitch.campaign_details_withheld_streak = 0
    # A stale account-wide verdict must not exclude it by ID.
    twitch.reward_campaign_ids = {"quest-1"}
    twitch.completed_drop_campaigns = {"quest-1"}

    assert twitch._Twitch__get_campaign_ids_from_streamer(category_streamer()) == [
        "quest-1"
    ]
    assert twitch.category_campaign_eligibility[("other-game", "quest-channel")] == (
        1,
        1,
    )
    assert twitch.advertised_drop_campaigns["quest-1"]["game"]["id"] == "888"


def test_restored_captured_repeat_does_not_finish_the_repeat_listed_under_its_id(
    monkeypatch,
):
    # #483: repeat numbers start over after a restart. The previous session
    # captured "group-watch#1"; this session's listing has a new repeat #1
    # at 5 of 60 minutes, which must not count as finished.
    gql, _ = channel_listing(
        watch_group(
            progress(minutes=5, grants=1, window=open_window()),
            categories=[OTHER_CATEGORY],
        )
    )
    twitch = bare_twitch(gql)
    twitch.campaign_details_withheld_streak = 0
    twitch.analytics_mutex = threading.RLock()
    twitch.drop_report_state = {}
    twitch.restore_drop_report_state(
        {
            "group-watch#1|chest": {
                "drop_id": "group-watch#1",
                "status": "captured",
                "current_minutes_watched": 60,
                "minutes_required": 60,
            }
        }
    )

    assert "group-watch#1" not in (
        getattr(twitch, "restored_finished_drop_ids", None) or ()
    )
    assert twitch._Twitch__get_campaign_ids_from_streamer(category_streamer()) == [
        "quest-1"
    ]
    assert [
        drop["id"]
        for drop in twitch.watch_reward_campaigns["quest-1"]["timeBasedDrops"]
    ] == ["group-watch#1"]
    assert "group-watch#1" not in twitch._Twitch__finished_drop_ids()
    assert "group-watch#1" not in (
        getattr(twitch, "restored_finished_drop_ids", None) or ()
    )
    assert twitch.category_campaign_eligibility[("other-game", "quest-channel")] == (
        1,
        1,
    )


def test_channel_check_rejects_the_campaign_while_it_waits_for_the_next_window(
    monkeypatch,
):
    gql, _ = channel_listing(
        watch_group(
            progress(grants=1, next_at="2099-01-01T00:00:00Z"),
            categories=[OTHER_CATEGORY],
        )
    )
    twitch = bare_twitch(gql)
    twitch.campaign_details_withheld_streak = 0

    assert twitch._Twitch__get_campaign_ids_from_streamer(category_streamer()) == []


@pytest.mark.parametrize("in_progress", [[], None])
def test_sync_claims_a_claimable_reward_group_the_inventory_never_lists(
    monkeypatch, in_progress
):
    # Twitch can also send no in-progress list at all (null).
    claimed = []
    twitch = bare_twitch(
        SimpleNamespace(
            claim_drop_rewards=lambda instance_id: claimed.append(instance_id)
            or SimpleNamespace(status="ELIGIBLE_FOR_ALL", errors=[])
        )
    )
    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )
    monkeypatch.setattr(
        Twitch,
        "_Twitch__get_inventory",
        lambda self: {"dropCampaignsInProgress": in_progress},
    )
    monkeypatch.setattr(
        Twitch, "_Twitch__save_drop_snapshot_from_dict", lambda self, *a, **k: None
    )
    stored = twitch._Twitch__remember_watch_reward_campaign(
        campaign_from_reward_groups(
            {
                **reward_campaign(
                    watch_group(progress(status="CLAIMABLE", minutes=60))
                ),
                "startAt": "2020-01-01T00:00:00Z",
                "endAt": "2099-01-01T00:00:00Z",
            }
        )
    )

    twitch._Twitch__sync_campaigns([Campaign(copy.deepcopy(stored))])

    assert claimed == ["viewer-1#quest-1#group-watch"]
    assert "group-watch#0" in twitch.accepted_drop_ids


def test_next_repeat_claimable_within_the_hour_is_sent_to_twitch(monkeypatch):
    # Both repeats share the claim ID; only the drop tells them apart.
    sent = []
    twitch = bare_twitch(
        SimpleNamespace(
            claim_drop_rewards=lambda instance_id: sent.append(instance_id)
            or SimpleNamespace(status="ELIGIBLE_FOR_ALL", errors=[])
        )
    )
    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )
    instance_id = "viewer-1#quest-1#group-watch"

    def claimable(grants):
        [drop_data] = convert(
            watch_group(progress(status="CLAIMABLE", minutes=60, grants=grants))
        )["timeBasedDrops"]
        drop = Drop(drop_data)
        drop.update({**drop_data["self"], "dropInstanceID": instance_id})
        return drop

    assert twitch.claim_drop(claimable(1)) is True
    # The same repeat again, before the listing catches up: not re-sent.
    assert twitch.claim_drop(claimable(1)) is True
    assert sent == [instance_id]

    assert twitch.claim_drop(claimable(2)) is True
    assert sent == [instance_id, instance_id]
    assert twitch.accepted_drop_ids >= {"group-watch#0", "group-watch#1"}


def test_accepted_claim_does_not_hide_the_next_repeat():
    twitch = bare_twitch()
    twitch.accepted_drop_ids = frozenset({"group-watch#0", "other-drop"})

    def listed(group_self):
        [drop] = twitch._Twitch__remember_watch_reward_campaign(
            convert(watch_group(group_self))
        )["timeBasedDrops"]
        return drop["id"]

    assert listed(progress(status="CLAIMABLE", minutes=60, grants=1)) == (
        "group-watch#0"
    )
    # The next repeat is a drop of its own, so the accepted claim stays.
    assert listed(progress(minutes=0, grants=1)) == "group-watch#1"
    assert twitch.accepted_drop_ids == {"group-watch#0", "other-drop"}


def test_evaluation_claims_a_reward_waiting_to_be_claimed(monkeypatch):
    # Nothing is left to watch, so no streamer is loaded and no campaign sync
    # may be running to claim it.
    twitch, _, _ = evaluation_twitch(
        watch_group(progress(status="CLAIMABLE", minutes=60))
    )

    deadlines, _ = evaluate(monkeypatch, twitch, [listing()])

    assert deadlines == {}
    assert twitch.gql.claims == ["viewer-1#quest-1#group-watch"]


def test_evaluation_retries_a_claim_that_failed_when_it_was_listed(monkeypatch):
    twitch, _, _ = evaluation_twitch(
        watch_group(progress(status="CLAIMABLE", minutes=60))
    )
    working_claim = twitch.gql.claim_drop_rewards
    twitch.gql.claim_drop_rewards = lambda instance_id: SimpleNamespace(
        status=None, errors=["service unavailable"]
    )
    evaluate(monkeypatch, twitch, [listing()])
    assert twitch.gql.claims == []

    # The record is still recent, so no listing is read; the claim is retried.
    twitch.gql.claim_drop_rewards = working_claim
    evaluate(monkeypatch, twitch, [listing()])

    assert twitch.gql.claims == ["viewer-1#quest-1#group-watch"]


def test_completed_record_with_a_game_does_not_replace_the_listing(monkeypatch):
    # Some inventory responses carry the whole completed campaign, filed
    # under "Special Events".
    twitch, lookups, _ = evaluation_twitch(watch_group(progress(minutes=12)))
    inventory = {
        "completedRewardCampaigns": [
            {
                "id": "quest-1",
                "name": "Launch Celebration",
                "status": "COMPLETED",
                "game": {"id": "509663", "displayName": "Special Events"},
            }
        ]
    }

    for _ in range(2):
        deadlines, _ = evaluate(monkeypatch, twitch, [listing()], inventory)
        assert set(deadlines) == {"example-game"}
    assert len(lookups) == 1
    assert "quest-1" not in twitch.completed_drop_campaigns


def test_progress_is_read_from_any_live_channel_not_only_drops_tagged_ones(
    monkeypatch,
):
    twitch, _, _ = evaluation_twitch(watch_group(progress(minutes=12)))
    directory_calls = []

    evaluate(monkeypatch, twitch, [listing()], directory_calls=directory_calls)

    assert directory_calls == [("slug-777", False)]


def test_progress_read_moves_on_when_a_channel_does_not_list_the_campaign(
    monkeypatch,
):
    twitch, _, listing_calls = evaluation_twitch(
        watch_group(progress(grants=1, next_at="2099-01-01T00:00:00Z")),
        silent_channels={"1"},
    )
    evaluate(monkeypatch, twitch, [listing()], channels=("1", "2", "3"))
    # First read: the lookup's record has no progress, "1" lists nothing.
    assert listing_calls == ["1", "2"]

    # Later the same stale leader must not keep the old progress in place.
    twitch.watch_reward_campaigns["quest-1"]["_watch_reward"]["read_at"] -= 3600
    evaluate(monkeypatch, twitch, [listing()], channels=("1", "2", "3"))
    assert listing_calls == ["1", "2", "1", "2"]


def test_progress_read_gives_up_after_a_few_channels(monkeypatch):
    twitch, _, listing_calls = evaluation_twitch(
        watch_group(progress(), categories=[CATEGORY, OTHER_CATEGORY]),
        structure=reward_campaign(watch_group(categories=[CATEGORY, OTHER_CATEGORY])),
        silent_channels={"1", "2", "3", "4", "5"},
    )
    directory_calls = []

    evaluate(
        monkeypatch,
        twitch,
        [listing()],
        requested=("other-game",),
        channels=("1", "2", "3", "4", "5"),
        directory_calls=directory_calls,
    )

    # The configured category first, two channels in each, four in all.
    assert directory_calls == [("slug-888", False), ("slug-777", False)]
    assert listing_calls == ["1", "2", "3", "4"]


def test_progress_read_asks_the_channels_after_those_that_did_not_answer(
    monkeypatch,
):
    # One category whose directory keeps its order: the first two channels
    # never list the campaign, the third does.
    twitch, _, listing_calls = evaluation_twitch(
        watch_group(progress(minutes=12)), silent_channels={"1", "2"}
    )

    def read():
        del listing_calls[:]
        evaluate(monkeypatch, twitch, [listing()], channels=("1", "2", "3"))
        return list(listing_calls)

    assert read() == ["1", "2"]
    details = twitch.watch_reward_campaigns["quest-1"]["_watch_reward"]
    assert details.get("progress_known") is not True

    details["refresh_attempted_at"] -= WATCH_REWARD_PROGRESS_REFRESH_SECONDS + 1
    assert read() == ["3"]
    assert (
        twitch.watch_reward_campaigns["quest-1"]["_watch_reward"]["progress_known"]
        is True
    )


def test_progress_read_starts_over_once_every_channel_was_asked(monkeypatch):
    twitch, _, listing_calls = evaluation_twitch(
        watch_group(progress(minutes=12)), silent_channels={"1", "2", "3"}
    )

    def read():
        del listing_calls[:]
        evaluate(monkeypatch, twitch, [listing()], channels=("1", "2", "3"))
        details = twitch.watch_reward_campaigns["quest-1"]["_watch_reward"]
        details["refresh_attempted_at"] -= WATCH_REWARD_PROGRESS_REFRESH_SECONDS + 1
        return list(listing_calls)

    assert [read(), read(), read()] == [["1", "2"], ["3"], ["1", "2"]]


def locked_group_twitch(monkeypatch, *groups, moment=None):
    """A Twitch at `moment` (NOW when not given) that stored a listing of the
    groups, and the time it was stored at."""
    moment = moment or NOW
    stored_at = moment.replace(tzinfo=timezone.utc).timestamp()
    monkeypatch.setattr(twitch_module, "utc_now", lambda: moment)
    monkeypatch.setattr(twitch_module.time, "time", lambda: stored_at)
    twitch = bare_twitch()
    twitch._Twitch__remember_watch_reward_campaign(convert(*groups))
    return twitch, stored_at


def test_group_that_can_unlock_is_read_for_after_the_last_claim_is_accepted(
    monkeypatch,
):
    # The record goes on saying "claimable" until a listing replaces it, and
    # with nothing left to watch for none comes before the ordinary refresh.
    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)

    twitch._Twitch__store_listed_watch_rewards(
        [
            convert(
                watch_group(progress(status="CLAIMABLE", minutes=60), times=1),
                final_group(),
            )
        ]
    )

    assert gql.claims == ["viewer-1#quest-1#group-watch"]
    [read_due] = twitch.watch_reward_pending_starts
    assert (read_due - utc_now()).total_seconds() == pytest.approx(
        WATCH_REWARD_FINISHED_REFRESH_SECONDS, abs=5
    )


def test_no_read_is_set_for_a_locked_group_while_a_repeat_is_still_to_come(
    monkeypatch,
):
    # The claimed repeat is not its group's last: its next window brings
    # the miner back.
    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)
    window = open_window()

    twitch._Twitch__store_listed_watch_rewards(
        [
            convert(
                watch_group(
                    progress(status="CLAIMABLE", minutes=60, grants=1, window=window)
                ),
                final_group(),
            )
        ]
    )

    assert gql.claims == ["viewer-1#quest-1#group-watch"]
    assert twitch.watch_reward_pending_starts == {NOW + timedelta(hours=23)}


def test_group_that_unlocks_after_the_others_finish_is_read_for_within_the_hour(
    monkeypatch,
):
    # Every other group is finished, so no window is waited for and nothing
    # is watched in the category: only the ordinary refresh, hours off, read
    # a channel listing again, which can be after the group's deadline.
    twitch, stored_at = locked_group_twitch(
        monkeypatch, watch_group(progress(status="CLAIMED", grants=6)), final_group()
    )

    read_due = NOW + timedelta(seconds=WATCH_REWARD_FINISHED_REFRESH_SECONDS)
    assert twitch.watch_reward_pending_starts == {read_due}
    assert twitch.take_opened_watch_reward_start() is False

    monkeypatch.setattr(twitch_module, "utc_now", lambda: read_due)
    assert twitch.take_opened_watch_reward_start() is True
    # The read made then is due: the record is as old as a finished
    # campaign's may get.
    monkeypatch.setattr(
        twitch_module.time,
        "time",
        lambda: stored_at + WATCH_REWARD_FINISHED_REFRESH_SECONDS,
    )
    asked = []
    monkeypatch.setattr(
        Twitch,
        "_Twitch__get_game_directory_slug",
        lambda self, game_id: asked.append(game_id),
    )
    twitch._Twitch__refresh_watch_reward_progress(
        twitch.watch_reward_campaigns["quest-1"]
    )
    assert asked == ["777"]
    # No channel answered: asked again an hour on, not left to the ordinary
    # refresh.
    assert twitch.watch_reward_pending_starts == {
        read_due + timedelta(seconds=WATCH_REWARD_FINISHED_REFRESH_SECONDS)
    }


@pytest.mark.parametrize(
    "groups",
    [
        # Nothing left out: Twitch reports on every group.
        lambda: [watch_group(progress(status="CLAIMED", grants=6))],
        # A repeat still to watch: its listings are read while it is.
        lambda: [
            watch_group(progress(minutes=10, window=open_window())),
            final_group(),
        ],
    ],
    ids=["every group reported", "repeat still to watch"],
)
def test_campaign_without_a_locked_group_to_wait_for_is_not_read_for(
    monkeypatch, groups
):
    twitch, _ = locked_group_twitch(monkeypatch, *groups())

    assert not [
        moment
        for moment in twitch.watch_reward_pending_starts
        if moment == NOW + timedelta(seconds=WATCH_REWARD_FINISHED_REFRESH_SECONDS)
    ]


def test_locked_group_is_not_read_for_after_the_campaign_ends(monkeypatch):
    ends_at = datetime.strptime(END_AT, "%Y-%m-%dT%H:%M:%SZ")
    twitch, _ = locked_group_twitch(
        monkeypatch,
        watch_group(progress(status="CLAIMED", grants=6)),
        final_group(),
        moment=ends_at - timedelta(minutes=5),
    )

    assert not twitch.watch_reward_pending_starts


def test_locked_group_is_read_for_sooner_when_the_campaign_ends_within_the_hour(
    monkeypatch,
):
    # The last of the other groups is earned 45 minutes before the end, and
    # the group it unlocks takes 15: the read an hour on would be too late.
    ends_at = datetime.strptime(END_AT, "%Y-%m-%dT%H:%M:%SZ")
    stored_at = ends_at - timedelta(minutes=45)
    groups = (watch_group(progress(status="CLAIMED", grants=6)), final_group())
    twitch, _, listing_calls = evaluation_twitch(*groups)
    clock = [stored_at]
    monkeypatch.setattr(twitch_module, "utc_now", lambda: clock[0])
    monkeypatch.setattr(
        twitch_module.time,
        "time",
        lambda: clock[0].replace(tzinfo=timezone.utc).timestamp(),
    )
    twitch._Twitch__remember_watch_reward_campaign(convert(*groups))

    read_due = stored_at + timedelta(seconds=WATCH_REWARD_PROGRESS_REFRESH_SECONDS)
    assert twitch.watch_reward_pending_starts == {read_due}

    # And the read is made then, not held back for the hour.
    clock[0] = read_due + timedelta(seconds=1)
    evaluate(monkeypatch, twitch, [listing()])
    assert listing_calls == ["4242"]


def test_locked_groups_category_is_kept_so_its_unlock_is_noticed(monkeypatch):
    # The only group with progress counts in a category that is not
    # configured; the locked one counts in the configured category.
    locked = final_group()
    locked["progressCriteria"]["categories"] = [OTHER_CATEGORY]
    groups = [watch_group(progress(status="CLAIMED", grants=6)), locked]
    gql, listing_calls = channel_listing()
    gql.get_channel_drop_campaigns_progress = lambda channel_id: (
        listing_calls.append(channel_id)
        or SimpleNamespace(
            campaigns=[campaign_from_channel_progress(reward_campaign(*groups))],
            campaigns_available=True,
        )
    )
    gql.post_gql_request_raw = lambda operation_name, payload: {
        "data": {"dropsCampaign": reward_campaign(watch_group(), locked)}
    }
    twitch = bare_twitch(gql)

    assert (
        evaluate(monkeypatch, twitch, [listing()], requested=("other-game",))[0] == {}
    )
    stored = twitch.watch_reward_campaigns["quest-1"]
    assert [c["id"] for c in stored["_watch_reward"]["categories"]] == ["777", "888"]
    assert stored["game"]["id"] == "777"

    groups[1] = locked | {"self": progress(minutes=0)}
    stored["_watch_reward"]["read_at"] -= WATCH_REWARD_FINISHED_REFRESH_SECONDS + 1
    deadlines, _ = evaluate(monkeypatch, twitch, [listing()], requested=("other-game",))

    assert set(deadlines) == {"other-game"}


def test_stream_gets_the_part_of_the_campaign_that_counts_in_its_category():
    twitch = bare_twitch()
    campaign = Campaign(
        convert(*two_category_groups(progress(minutes=5), progress(minutes=7)))
    )

    def view_for(game):
        return twitch._Twitch__campaign_for_stream(campaign, SimpleNamespace(game=game))

    first = view_for({"id": "777", "name": "Example Game"})
    # Without a game ID the name decides.
    second = view_for({"displayName": "Other Game"})

    assert first.game["id"] == "777"
    assert [drop.id for drop in first.drops] == ["group-watch#0"]
    assert second.game["id"] == "888"
    assert [drop.id for drop in second.drops] == ["group-other#0"]
    assert first.id == second.id == "quest-1"
    assert view_for({"id": "999", "name": "Unrelated"}) is None
    # The drops are shared with the whole campaign: synced progress shows.
    campaign.drops[1].update_minutes(30)
    assert second.drops[0].current_minutes_watched == 30


def test_drop_campaign_is_matched_to_a_stream_by_its_game():
    twitch = bare_twitch()
    campaign = Campaign(
        {
            "id": "campaign-1",
            "name": "Drops",
            "status": "ACTIVE",
            "game": {"id": "777", "displayName": "Example Game"},
            "startAt": START_AT,
            "endAt": END_AT,
            "timeBasedDrops": [],
        }
    )

    def view_for(game_id):
        return twitch._Twitch__campaign_for_stream(
            campaign, SimpleNamespace(game={"id": game_id})
        )

    assert campaign.reward_categories == []
    assert view_for("777") is campaign
    assert view_for("888") is None


def test_listing_with_every_watch_group_locked_replaces_the_optimistic_lookup(
    monkeypatch,
):
    # The lookup sends no progress, so its record reads every group as not
    # started. The channel then reports progress only on the subscription
    # group: the watch group is locked, and the category must not be mined.
    twitch, _, _ = evaluation_twitch(
        final_group(),
        sub_group(),
        structure=reward_campaign(final_group(), sub_group() | {"self": None}),
    )

    deadlines, _ = evaluate(monkeypatch, twitch, [listing()])

    assert deadlines == {}
    stored = twitch.watch_reward_campaigns["quest-1"]
    assert stored["_watch_reward"]["progress_known"] is True
    assert stored["timeBasedDrops"] == []


def test_repeat_after_one_seen_claimable_first_is_claimed_too(monkeypatch):
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)
    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )

    def listed(group_self):
        twitch._Twitch__store_listed_watch_rewards(
            [campaign_from_channel_progress(reward_campaign(watch_group(group_self)))]
        )

    listed(progress(status="CLAIMABLE", minutes=60, grants=1))
    assert len(gql.claims) == 1
    # Twitch counted the repeat before its claim, so the next one starts
    # with the same count, and is claimable again within the hour.
    listed(progress(minutes=10, grants=1))
    listed(progress(status="CLAIMABLE", minutes=60, grants=1))

    assert len(gql.claims) == 2


def test_progress_entries_file_each_group_under_its_own_category():
    twitch = bare_twitch()
    both = watch_group(progress(minutes=3), categories=[OTHER_CATEGORY, CATEGORY])
    both["id"] = "group-both"
    twitch._Twitch__remember_watch_reward_campaign(
        convert(*two_category_groups(progress(minutes=5), progress(minutes=7)), both)
    )

    entries = twitch._Twitch__watch_reward_progress_entries()

    # A group that counts in two categories is reported once, under its first.
    assert [
        (entry["game"]["displayName"], [drop["id"] for drop in entry["timeBasedDrops"]])
        for entry in entries
    ] == [
        ("Example Game", ["group-watch#0"]),
        ("Other Game", ["group-other#0", "group-both#0"]),
    ]
    assert all(entry["id"] == "quest-1" for entry in entries)
    # Copies: the sync may change them freely.
    entries[0]["timeBasedDrops"][0]["self"]["currentMinutesWatched"] = 99
    stored = twitch.watch_reward_campaigns["quest-1"]
    assert stored["timeBasedDrops"][0]["self"]["currentMinutesWatched"] == 5


def test_accepted_claim_is_not_sent_again_from_the_stored_record(monkeypatch):
    # No channel listing replaces the record for hours once the miner has
    # left the category; the claim must not be re-sent every hour meanwhile.
    gql, _ = channel_listing(watch_group(progress(status="CLAIMABLE", minutes=60)))
    twitch = bare_twitch(gql)
    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )
    twitch._Twitch__get_campaigns_from_channel_id("1")
    assert len(gql.claims) == 1
    stored = twitch.watch_reward_campaigns["quest-1"]
    assert stored["timeBasedDrops"][0]["self"]["dropInstanceID"] is None

    # Long after the claim's debounce has run out.
    twitch.accepted_drop_claims = {}
    twitch._Twitch__claim_waiting_watch_rewards_by_deadline()
    assert len(gql.claims) == 1

    # A listing that still reports it claimable brings the claim back.
    twitch._Twitch__get_campaigns_from_channel_id("1")
    assert len(gql.claims) == 2


def test_error_while_claiming_does_not_fail_the_channel_listing(monkeypatch):
    gql, _ = channel_listing(watch_group(progress(status="CLAIMABLE", minutes=60)))
    twitch = bare_twitch(gql)

    def broken_claim(self, campaign, drop_dict):
        raise OSError("analytics disk full")

    monkeypatch.setattr(Twitch, "_Twitch__claim_watch_reward_drop", broken_claim)

    campaigns, available, answered = twitch._Twitch__get_campaigns_from_channel_id("1")

    assert (available, answered) == (True, True)
    assert [campaign["id"] for campaign in campaigns] == ["quest-1"]


def test_reward_campaign_belongs_to_every_category_it_counts_in():
    # A forced category streamer is checked against the channel's listing,
    # whose record names only the campaign's first category.
    twitch = bare_twitch()
    campaign = convert(watch_group(progress(), categories=[CATEGORY, OTHER_CATEGORY]))

    assert twitch._Twitch__campaign_is_for_game(campaign, "777", "example-game")
    assert twitch._Twitch__campaign_is_for_game(campaign, "888", "other-game")
    assert twitch._Twitch__campaign_is_for_game(campaign, None, "other-game")
    assert not twitch._Twitch__campaign_is_for_game(campaign, "999", "unrelated")


def test_watch_requirements_from_the_second_listing_source_are_kept(monkeypatch):
    # The dashboard's entry is kept for an ID both sources list; here only
    # the hand-written query says what the campaign asks for.
    twitch, _, _ = evaluation_twitch(watch_group(progress(minutes=12)))
    dashboard_entry = listing()
    del dashboard_entry["unlockRequirements"], dashboard_entry["isSitewide"]
    monkeypatch.setattr(
        Twitch,
        "_Twitch__get_reward_campaigns_raw_query",
        lambda self: ([listing()], {}),
    )

    deadlines, _ = evaluate(
        monkeypatch, twitch, [dashboard_entry], raw_query_patched=True
    )

    assert set(deadlines) == {"example-game"}


def test_campaign_no_channel_reports_progress_for_is_not_watched_for(monkeypatch):
    # Only the reward-group lookup answers. It reads every group as not
    # started, which is also how a quest the account already finished looks.
    twitch, lookups, listing_calls = evaluation_twitch(
        watch_group(progress(minutes=5)), silent_channels={"1", "2", "3"}
    )

    deadlines, twitch_games = evaluate(
        monkeypatch, twitch, [listing()], channels=("1", "2", "3")
    )

    assert deadlines == {}
    assert twitch.active_drop_campaigns == {}
    assert listing_calls == ["1", "2"]
    assert (
        twitch.watch_reward_campaigns["quest-1"]["_watch_reward"]["progress_known"]
        is False
    )

    # The failed read is not repeated on the next evaluation, which can come
    # minutes later.
    evaluate(monkeypatch, twitch, [listing()], channels=("4",))
    assert listing_calls == ["1", "2"]

    # Later, once a channel lists it, the category is active.
    twitch.watch_reward_campaigns["quest-1"]["_watch_reward"][
        "refresh_attempted_at"
    ] -= 3600
    deadlines, _ = evaluate(monkeypatch, twitch, [listing()], channels=("4",))
    assert set(deadlines) == {"example-game"}
    assert listing_calls == ["1", "2", "4"]
    assert len(lookups) == 1


def test_user_id_failure_does_not_lose_the_channel_listing():
    gql, _ = channel_listing(watch_group(progress(status="CLAIMABLE", minutes=60)))
    twitch = bare_twitch(gql)

    def no_user_id():
        raise ConnectionError("no route to host")

    twitch.twitch_login = SimpleNamespace(get_user_id=no_user_id, username="viewer")

    campaigns, available, answered = twitch._Twitch__get_campaigns_from_channel_id("1")

    assert (available, answered) == (True, True)
    [campaign] = campaigns
    # Stored without a claim ID, so nothing is claimed until a later listing.
    assert campaign["timeBasedDrops"][0]["self"]["dropInstanceID"] is None
    assert gql.claims == []
    # Which is read for when the next read is due: nothing is watched for a
    # reward waiting to be claimed, so none would come by itself.
    [read_due] = twitch.watch_reward_pending_starts
    assert (read_due - utc_now()).total_seconds() == pytest.approx(
        WATCH_REWARD_PROGRESS_REFRESH_SECONDS, abs=5
    )


def test_progress_read_tries_only_a_few_of_a_campaigns_many_categories(monkeypatch):
    many = [
        {"id": str(number), "displayName": f"Game {number}"} for number in range(20)
    ]
    twitch, _, listing_calls = evaluation_twitch(
        watch_group(progress(), categories=many),
        structure=reward_campaign(watch_group(categories=many)),
    )
    directory_calls = []

    # No category has a live channel.
    evaluate(
        monkeypatch,
        twitch,
        [listing()],
        requested=("game-7",),
        channels=(),
        directory_calls=directory_calls,
    )

    # The configured category first, then the campaign's own order.
    assert [slug for slug, _ in directory_calls] == [
        "slug-7",
        "slug-0",
        "slug-1",
        "slug-2",
    ]
    assert listing_calls == []

    # Still nothing ten minutes later: the read goes on down the list, so a
    # live channel in any category is found in the end.
    details = twitch.watch_reward_campaigns["quest-1"]["_watch_reward"]
    seen = set()
    for _ in range(5):
        del directory_calls[:]
        details["refresh_attempted_at"] -= WATCH_REWARD_PROGRESS_REFRESH_SECONDS + 1
        evaluate(
            monkeypatch,
            twitch,
            [listing()],
            requested=("game-7",),
            channels=(),
            directory_calls=directory_calls,
        )
        assert len(directory_calls) == 4
        seen.update(slug for slug, _ in directory_calls)
    assert seen == {f"slug-{number}" for number in range(20)}


def test_stored_campaign_the_listings_leave_out_is_still_evaluated(monkeypatch):
    # Whether Twitch keeps listing a campaign between its repeats is not
    # known; the record of one seen on a channel does not depend on it.
    twitch, _, listing_calls = evaluation_twitch(
        watch_group(progress(minutes=12, window=open_window()))
    )
    assert set(evaluate(monkeypatch, twitch, [listing()])[0]) == {"example-game"}
    details = twitch.watch_reward_campaigns["quest-1"]["_watch_reward"]

    assert set(evaluate(monkeypatch, twitch, [])[0]) == {"example-game"}

    # Its progress is still kept up to date.
    details["read_at"] -= WATCH_REWARD_PROGRESS_REFRESH_SECONDS + 1
    assert set(evaluate(monkeypatch, twitch, [])[0]) == {"example-game"}
    assert listing_calls == ["4242", "4242"]


def test_unlisted_campaign_no_channel_reports_any_more_is_not_watched_for(
    monkeypatch,
):
    # Twitch may have withdrawn it: neither the listings nor any channel
    # name it, so the stored progress is no ground to stay in the category.
    twitch, _, _ = evaluation_twitch(
        watch_group(progress(minutes=12, window=open_window())),
        silent_channels=("9",),
    )
    evaluate(monkeypatch, twitch, [listing()])
    details = twitch.watch_reward_campaigns["quest-1"]["_watch_reward"]
    details["read_at"] -= WATCH_REWARD_UNLISTED_SECONDS + 1
    # A channel the miner watched advertised it earlier in the session;
    # that record is no newer.
    twitch.advertised_drop_campaigns = {
        "quest-1": twitch.watch_reward_campaigns["quest-1"]
    }

    assert evaluate(monkeypatch, twitch, [], channels=("9",))[0] == {}
    # Listed, the same record is still trusted.
    details["refresh_attempted_at"] = 0
    deadlines = evaluate(monkeypatch, twitch, [listing()], channels=("9",))[0]
    assert set(deadlines) == {"example-game"}


def test_ended_campaign_left_in_the_store_is_not_evaluated(monkeypatch):
    twitch, _, _ = evaluation_twitch(
        watch_group(progress(minutes=12, window=open_window()))
    )
    evaluate(monkeypatch, twitch, [listing()])
    twitch.watch_reward_campaigns["quest-1"]["endAt"] = "2020-06-01T00:00:00Z"

    assert evaluate(monkeypatch, twitch, [])[0] == {}


def test_slow_listing_does_not_undo_a_claim_made_from_a_newer_one(monkeypatch):
    # Two threads list channels. The one that asked first is answered last,
    # after the other saw the reward claimable and claimed it.
    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )
    in_progress = watch_group(progress(minutes=59, window=open_window()))
    claimable = watch_group(
        progress(status="CLAIMABLE", minutes=60, window=open_window())
    )
    gql, _ = channel_listing(claimable)
    twitch = bare_twitch(gql)
    newer = gql.get_channel_drop_campaigns_progress
    interleaved = []
    # A coarse clock stamps both requests alike; their order still counts.
    stopped = time.time()
    monkeypatch.setattr(twitch_module.time, "time", lambda: stopped)

    def slow(channel_id):
        if not interleaved:
            interleaved.append(True)
            twitch._Twitch__get_campaigns_from_channel_id("2")
            return SimpleNamespace(
                campaigns=[
                    campaign_from_channel_progress(reward_campaign(in_progress))
                ],
                campaigns_available=True,
            )
        return newer(channel_id)

    gql.get_channel_drop_campaigns_progress = slow

    [campaign], _, _ = twitch._Twitch__get_campaigns_from_channel_id("1")

    assert gql.claims == ["viewer-1#quest-1#group-watch"]
    # The older answer is dropped: its caller gets the record in force.
    assert campaign is twitch.watch_reward_campaigns["quest-1"]
    [drop] = campaign["timeBasedDrops"]
    assert drop["_reward_group"]["claimable"] is True

    # Still claimable on the next listing, and still not sent twice.
    twitch._Twitch__get_campaigns_from_channel_id("1")
    assert gql.claims == ["viewer-1#quest-1#group-watch"]


def test_retried_listing_is_ordered_by_the_retry_not_the_first_attempt(monkeypatch):
    # Issue #362: a listing fails and waits to retry. Meanwhile another
    # thread lists the quest at 59 of 60 minutes. The retry, sent after that,
    # answers that the reward is claimable: it is the newer answer.
    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )
    in_progress = watch_group(progress(minutes=59, window=open_window()))
    claimable = watch_group(
        progress(status="CLAIMABLE", minutes=60, window=open_window())
    )
    sends = []

    def post(url, json, headers):
        channel_id = json["variables"]["channelID"]
        sends.append(channel_id)
        if sends == ["1"]:
            raise requests.ConnectionError("temporary")
        group = in_progress if channel_id == "2" else claimable
        return SimpleNamespace(
            status_code=200,
            text="",
            raise_for_status=lambda: None,
            json=lambda: {
                "data": {"channelDropCampaignsProgress": [reward_campaign(group)]},
                "extensions": {"operationName": "DropChannelCampaignsProgress"},
            },
        )

    login = SimpleNamespace(get_auth_token=lambda: "token", get_user_id=lambda: "1")
    gql = GQL(
        ClientSession(
            login=login,
            user_agent="test-agent",
            version="test-version",
            device_id="test-device",
            session_id="test-session",
        ),
        attempt_strategy=AttemptStrategy(attempts=2, attempt_interval_seconds=1),
        post_request=post,
    )
    gql.claims = []
    # A quest claim goes through the reward-group claim, not claim_drop_rewards.
    gql.claim_reward_group_rewards = lambda instance_id: gql.claims.append(
        instance_id
    ) or SimpleNamespace(status="ELIGIBLE_FOR_ALL", errors=[])
    twitch = bare_twitch(gql)
    # A coarse clock stamps every send alike; their order still counts.
    stopped = time.time()
    monkeypatch.setattr(twitch_module.time, "time", lambda: stopped)

    def retry_wait(seconds):
        # The other thread's listing runs while this one waits to retry.
        twitch._Twitch__get_campaigns_from_channel_id("2")
        [drop] = twitch.watch_reward_campaigns["quest-1"]["timeBasedDrops"]
        assert drop["_reward_group"]["claimable"] is False

    monkeypatch.setattr(
        attempt_strategy_module, "time", SimpleNamespace(sleep=retry_wait)
    )

    [campaign], _, _ = twitch._Twitch__get_campaigns_from_channel_id("1")

    assert sends == ["1", "2", "1"]
    assert campaign is twitch.watch_reward_campaigns["quest-1"]
    [drop] = campaign["timeBasedDrops"]
    assert drop["_reward_group"]["claimable"] is True
    assert gql.claims == ["viewer-1#quest-1#group-watch"]


def test_channel_query_without_before_send_is_called_as_before():
    # Stubs and queries without the hook keep the stamp taken before the call.
    calls = []

    def progress_query(channel_id):
        calls.append(channel_id)
        return SimpleNamespace(campaigns=[], campaigns_available=True)

    assert Twitch._Twitch__accepts_before_send(progress_query) is False
    assert Twitch._Twitch__accepts_before_send(lambda channel_id, **kwargs: None)
    assert Twitch._Twitch__accepts_before_send(GQL.get_channel_drop_campaigns_progress)
    twitch = bare_twitch(
        SimpleNamespace(get_channel_drop_campaigns_progress=progress_query)
    )

    assert twitch._Twitch__get_campaigns_from_channel_id("1") == ([], True, True)
    assert calls == ["1"]


def test_progress_read_passes_over_only_the_categories_it_tried(monkeypatch):
    # Channels that list nothing use up the read's four channel listings
    # after two categories; the other two are tried by the next read.
    four = [{"id": str(number), "displayName": f"Game {number}"} for number in range(4)]
    twitch, _, listing_calls = evaluation_twitch(
        watch_group(progress(), categories=four),
        structure=reward_campaign(watch_group(categories=four)),
        silent_channels=("8", "9"),
    )
    directory_calls = []

    def read():
        del directory_calls[:]
        evaluate(
            monkeypatch,
            twitch,
            [listing()],
            requested=("game-0",),
            channels=("8", "9"),
            directory_calls=directory_calls,
        )
        return [slug for slug, _ in directory_calls]

    assert read() == ["slug-0", "slug-1"]
    details = twitch.watch_reward_campaigns["quest-1"]["_watch_reward"]
    details["refresh_attempted_at"] -= WATCH_REWARD_PROGRESS_REFRESH_SECONDS + 1
    assert read() == ["slug-2", "slug-3"]
    assert listing_calls == ["8", "9"] * 4


def test_claim_answered_after_the_next_repeat_was_listed_does_not_hide_it(
    monkeypatch,
):
    # Twitch counts the repeat before its claim, so the next repeat has the
    # claimed one's count. Another thread stores it while the claim request
    # is on its way.
    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )
    groups = [
        watch_group(
            progress(status="CLAIMABLE", minutes=60, grants=1, window=open_window())
        )
    ]
    gql, _ = channel_listing()
    gql.get_channel_drop_campaigns_progress = lambda channel_id: SimpleNamespace(
        campaigns=[campaign_from_channel_progress(reward_campaign(*groups))],
        campaigns_available=True,
    )
    twitch = bare_twitch(gql)
    accept = gql.claim_drop_rewards

    def slow_claim(instance_id):
        if not gql.claims:
            twitch._Twitch__remember_watch_reward_campaign(
                convert(
                    watch_group(progress(minutes=5, grants=1, window=open_window()))
                )
            )
        return accept(instance_id)

    gql.claim_drop_rewards = slow_claim

    twitch._Twitch__get_campaigns_from_channel_id("1")

    assert gql.claims == ["viewer-1#quest-1#group-watch"]
    assert twitch.accepted_drop_ids == {"group-watch#0"}
    [drop] = twitch.watch_reward_campaigns["quest-1"]["timeBasedDrops"]
    assert drop["id"] == "group-watch#1"

    # The repeat stored meanwhile is claimed in its turn.
    twitch._Twitch__get_campaigns_from_channel_id("1")
    assert gql.claims == ["viewer-1#quest-1#group-watch"] * 2


def test_window_opening_of_a_waiting_repeat_is_reported_once(monkeypatch):
    twitch = bare_twitch()
    assert twitch.take_opened_watch_reward_start() is False
    opens = NOW + timedelta(hours=1)
    waiting = convert(watch_group(progress(grants=1, next_at=stamp(opens))))

    # Listed twice with the same opening.
    twitch._Twitch__remember_watch_reward_campaign(waiting)
    twitch._Twitch__remember_watch_reward_campaign(waiting)
    assert twitch.take_opened_watch_reward_start() is False

    # The window opens between two passes of the main loop: the pass after
    # it is still told, once.
    monkeypatch.setattr(twitch_module, "utc_now", lambda: opens + timedelta(seconds=40))
    assert twitch.take_opened_watch_reward_start() is True
    assert twitch.take_opened_watch_reward_start() is False


def test_listing_claims_on_a_thread_of_its_own(monkeypatch):
    # Listings are read on the thread that sends the minute-watched events,
    # which a slow claim must not hold up.
    monkeypatch.setattr(twitch_module, "Thread", HeldThread)
    gql, _ = channel_listing(
        watch_group(progress(status="CLAIMABLE", minutes=60, window=open_window()))
    )
    twitch = bare_twitch(gql)

    [campaign], _, _ = twitch._Twitch__get_campaigns_from_channel_id("1")

    assert campaign["timeBasedDrops"][0]["_reward_group"]["claimable"] is True
    [thread] = InlineThread.started
    assert gql.claims == []

    # No second thread while that one runs.
    twitch._Twitch__get_campaigns_from_channel_id("1")
    assert InlineThread.started == [thread]

    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )
    thread.target()
    assert gql.claims == ["viewer-1#quest-1#group-watch"]


def test_listing_starts_no_claim_thread_once_the_miner_is_stopping(monkeypatch):
    # Shutdown has looked for the claim thread by then, and would not wait
    # for one started after.
    monkeypatch.setattr(twitch_module, "Thread", HeldThread)
    claimable = progress(status="CLAIMABLE", minutes=60, window=open_window())
    gql, _ = channel_listing(watch_group(claimable))
    twitch = bare_twitch(gql)
    twitch.running = False

    twitch._Twitch__get_campaigns_from_channel_id("1")

    assert InlineThread.started == []
    assert getattr(twitch, "watch_reward_claim_thread", None) is None


def test_listing_starts_no_claim_thread_once_the_claim_workers_are_stopped(
    monkeypatch,
):
    # stop_drop_claim_workers() on its own, with `running` still True (#569):
    # every other claim thread starts no more from then on, and this one is
    # in no list join_drop_claim_workers waits for.
    monkeypatch.setattr(twitch_module, "Thread", HeldThread)
    claimable = progress(status="CLAIMABLE", minutes=60, window=open_window())
    gql, _ = channel_listing(watch_group(claimable))
    twitch = bare_twitch(gql)
    twitch.running = True
    twitch.stop_drop_claim_workers()

    twitch._Twitch__get_campaigns_from_channel_id("1")
    assert twitch._Twitch__start_reward_claim_thread(requested=True) is True

    assert twitch.running is True
    assert InlineThread.started == []
    assert getattr(twitch, "watch_reward_claim_thread", None) is None
    assert getattr(twitch, "watch_reward_claim_requested", False) is False
    assert gql.claims == []


def test_listing_starts_no_claim_thread_after_the_restart_join(monkeypatch):
    # The production trigger (#569): a requested restart leaves `running`
    # True and has runner.py call join_drop_claim_workers(), which stops
    # the claim workers. No reward-claim thread starts after it.
    monkeypatch.setattr(twitch_module, "Thread", HeldThread)
    claimable = progress(status="CLAIMABLE", minutes=60, window=open_window())
    gql, _ = channel_listing(watch_group(claimable))
    twitch = bare_twitch(gql)
    twitch.running = True

    assert twitch.join_drop_claim_workers(timeout=5) == []

    twitch._Twitch__get_campaigns_from_channel_id("1")
    assert twitch._Twitch__start_reward_claim_thread(requested=True) is True

    assert twitch.running is True
    assert InlineThread.started == []
    assert getattr(twitch, "watch_reward_claim_thread", None) is None
    assert getattr(twitch, "watch_reward_claim_requested", False) is False
    assert gql.claims == []


def test_listing_with_nothing_to_claim_starts_no_thread():
    gql, _ = channel_listing(watch_group(progress(minutes=12, window=open_window())))

    bare_twitch(gql)._Twitch__get_campaigns_from_channel_id("1")

    assert InlineThread.started == []


def test_repeat_keeps_its_drop_id_when_twitch_counts_it_before_the_claim():
    # Watched as "#0", claimable with one repeat counted, and the next
    # repeat watched with that same count: three listings, two repeats.
    twitch = bare_twitch()

    def listed(group_self):
        [drop] = twitch._Twitch__remember_watch_reward_campaign(
            convert(watch_group(group_self))
        )["timeBasedDrops"]
        return drop["id"], drop["name"]

    first = ("group-watch#0", "Daily Chest (repeat 1 of 6)")
    assert listed(progress(minutes=59, window=open_window())) == first
    claimable = progress(status="CLAIMABLE", minutes=60, grants=1, window=open_window())
    assert listed(claimable) == first
    # Still waiting to be claimed on the next listing.
    assert listed(claimable) == first
    assert listed(progress(minutes=5, grants=1, window=open_window())) == (
        "group-watch#1",
        "Daily Chest (repeat 2 of 6)",
    )


def claimed_repeat_twitch(monkeypatch, opens_again):
    """A Twitch that claimed the first repeat of a group and then read it
    as claimed, the next to be earned from `opens_again`; with the gql stub
    and the window the repeat was earned in."""
    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)
    window = open_window()
    for group_self in (
        progress(status="CLAIMABLE", minutes=60, grants=1, window=window),
        progress(
            status="CLAIMED",
            minutes=60,
            grants=1,
            window=window,
            next_at=stamp(opens_again),
        ),
    ):
        twitch._Twitch__store_listed_watch_rewards([convert(watch_group(group_self))])
    assert gql.claims == ["viewer-1#quest-1#group-watch"]
    # Long after the claim's debounce has run out.
    twitch.accepted_drop_claims = {}
    return twitch, gql, window


def test_listing_of_a_claimed_repeat_as_waiting_again_is_not_the_next_repeat(
    monkeypatch,
):
    # Twitch answers a later request from before the claim. The next repeat
    # cannot be earned before its window opens.
    twitch, gql, window = claimed_repeat_twitch(
        monkeypatch, datetime.now(timezone.utc) + timedelta(hours=23)
    )
    [waiting] = twitch.watch_reward_campaigns["quest-1"]["timeBasedDrops"]
    assert waiting["id"] == "group-watch#1"

    twitch._Twitch__store_listed_watch_rewards(
        [
            convert(
                watch_group(
                    progress(status="CLAIMABLE", minutes=60, grants=1, window=window)
                )
            )
        ]
    )

    assert twitch.watch_reward_campaigns["quest-1"]["timeBasedDrops"] == [waiting]
    assert gql.claims == ["viewer-1#quest-1#group-watch"]
    assert twitch.accepted_drop_ids == {"group-watch#0"}


def test_group_claimable_in_an_answer_with_an_older_state_of_another_is_claimed(
    monkeypatch,
):
    # The answer shows the claimed repeat waiting again, and a second group
    # that has its minutes in since: that one is not held back with it.
    twitch, gql, window = claimed_repeat_twitch(
        monkeypatch, datetime.now(timezone.utc) + timedelta(hours=23)
    )
    [waiting] = twitch.watch_reward_campaigns["quest-1"]["timeBasedDrops"]
    second = watch_group(progress(status="CLAIMABLE", minutes=60, window=window)) | {
        "id": "group-two",
        "name": "Weekly Chest",
    }

    twitch._Twitch__store_listed_watch_rewards(
        [
            convert(
                watch_group(
                    progress(status="CLAIMABLE", minutes=60, grants=1, window=window)
                ),
                second,
            )
        ]
    )

    stored = twitch.watch_reward_campaigns["quest-1"]["timeBasedDrops"]
    assert stored[0] == waiting
    assert stored[0] is not waiting
    assert gql.claims == [
        "viewer-1#quest-1#group-watch",
        "viewer-1#quest-1#group-two",
    ]
    assert "group-watch#1" not in twitch.accepted_drop_ids


def test_repeat_claimable_once_its_window_has_opened_is_stored_and_claimed(
    monkeypatch,
):
    # The window the stored record waited for has opened: the next repeat
    # can be the one waiting now.
    twitch, gql, window = claimed_repeat_twitch(
        monkeypatch, datetime.now(timezone.utc) + timedelta(hours=23)
    )
    [waiting] = twitch.watch_reward_campaigns["quest-1"]["timeBasedDrops"]
    waiting["startAt"] = stamp(datetime.now(timezone.utc) - timedelta(minutes=61))

    twitch._Twitch__store_listed_watch_rewards(
        [
            convert(
                watch_group(
                    progress(status="CLAIMABLE", minutes=60, grants=1, window=window)
                )
            )
        ]
    )

    assert gql.claims == ["viewer-1#quest-1#group-watch"] * 2
    assert twitch.accepted_drop_ids == {"group-watch#0", "group-watch#1"}


def test_claimable_repeat_seen_first_does_not_take_an_older_repeats_id():
    # The stored record is of a repeat claimed long ago; the listing reports
    # a later one claimable. Nothing says they are the same repeat.
    twitch = bare_twitch()
    stale = progress(status="CLAIMABLE", minutes=60, grants=0, window=open_window())
    newer = progress(status="CLAIMABLE", minutes=60, grants=1, window=open_window())

    twitch._Twitch__remember_watch_reward_campaign(convert(watch_group(stale)))
    [drop] = twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(newer))
    )["timeBasedDrops"]

    assert drop["id"] == "group-watch#1"


def repeat_ids(listings, restart_between=False):
    """The drop ID each listing of a three-repeat group is stored under, by
    one miner or by one started anew before every listing."""
    twitch = bare_twitch()
    ids = []
    for group_self in listings:
        if restart_between:
            twitch = bare_twitch()
        [drop] = twitch._Twitch__remember_watch_reward_campaign(
            convert(watch_group(group_self, times=3))
        )["timeBasedDrops"]
        ids.append(drop["id"])
    return ids


def claimable_repeat(grants):
    return progress(status="CLAIMABLE", minutes=60, grants=grants, window=open_window())


def watched_repeat(grants, minutes=5):
    return progress(minutes=minutes, grants=grants, window=open_window())


@pytest.mark.parametrize("restart_between", [False, True])
def test_each_repeat_has_a_drop_id_no_earlier_repeat_had(restart_between):
    # Twitch counts each repeat once its minutes are in. The numbers come
    # from what it sends alone, so a restart at any point changes none.
    assert repeat_ids(
        [
            watched_repeat(0),
            claimable_repeat(1),
            watched_repeat(1),
            # A window that starts over is the same repeat: none was granted.
            watched_repeat(1, minutes=0),
            claimable_repeat(2),
            watched_repeat(2),
            claimable_repeat(3),
            progress(status="CLAIMED", grants=3),
        ],
        restart_between=restart_between,
    ) == [f"group-watch#{number}" for number in (0, 0, 1, 1, 1, 2, 2, 2)]


def test_repeats_are_numbered_the_same_if_twitch_counts_them_when_claimed():
    assert repeat_ids(
        [
            watched_repeat(0),
            claimable_repeat(0),
            watched_repeat(1),
            claimable_repeat(1),
            watched_repeat(2),
            claimable_repeat(2),
            progress(status="CLAIMED", grants=3),
        ]
    ) == [f"group-watch#{number}" for number in (0, 0, 1, 1, 2, 2, 2)]


def test_repeat_after_one_never_counted_gets_a_number_of_its_own():
    # Counted when claimed, and the claim was never made: the next repeat
    # is watched with the count the lost one had.
    assert repeat_ids([watched_repeat(0), claimable_repeat(0), watched_repeat(0)]) == [
        "group-watch#0",
        "group-watch#0",
        "group-watch#1",
    ]


def save_repeat_state(twitch, path):
    """Write what the finished Drops save would (see
    TwitchChannelPointsMiner.save_finished_drops), when anything changed."""
    from TwitchChannelPointsMiner.FinishedDropsState import save_finished_drops

    pending = twitch.finished_drops_to_save(with_evidence=True, with_repeats=True)
    if pending is None:
        return False
    entries, token, evidence, repeats = pending
    assert save_finished_drops(path, entries, evidence=evidence, repeats=repeats)
    twitch.finished_drops_saved(token)
    return True


def restarted_twitch(path, now=None):
    """A miner started anew, with the finished Drops state read back as the
    miner reads it at startup."""
    from TwitchChannelPointsMiner.FinishedDropsState import read_finished_drops

    twitch = bare_twitch()
    loaded = read_finished_drops(path, now=now)
    twitch.restore_finished_drops(
        loaded.drops,
        changed=loaded.stale,
        evidence=loaded.evidence,
        repeats=loaded.repeats,
    )
    return twitch


def listed_repeat_id(twitch, group_self, times=3):
    [drop] = twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(group_self, times=times))
    )["timeBasedDrops"]
    return drop["id"]


def repeat_ids_restarting(listings, path, restarts):
    """repeat_ids, with the miner restarted before each listing whose index
    is in restarts, the finished Drops state saved after every listing and
    read back on each restart."""
    twitch = bare_twitch()
    ids = []
    for index, group_self in enumerate(listings):
        if index in restarts:
            twitch = restarted_twitch(path)
        ids.append(listed_repeat_id(twitch, group_self))
        save_repeat_state(twitch, path)
    return ids


def minutes_counted():
    # Twitch counts each repeat once its minutes are in.
    return [
        watched_repeat(0),
        claimable_repeat(1),
        watched_repeat(1),
        watched_repeat(1, minutes=0),
        claimable_repeat(2),
        watched_repeat(2),
        claimable_repeat(3),
        progress(status="CLAIMED", grants=3),
    ]


def claim_counted():
    # Twitch counts each repeat once it is claimed.
    return [
        watched_repeat(0),
        claimable_repeat(0),
        watched_repeat(1),
        claimable_repeat(1),
        watched_repeat(2),
        claimable_repeat(2),
        progress(status="CLAIMED", grants=3),
    ]


def lost_claim():
    # Counted when claimed, and the first claim was never made.
    return [
        watched_repeat(0),
        claimable_repeat(0),
        watched_repeat(0),
        claimable_repeat(0),
        watched_repeat(1),
    ]


@pytest.mark.parametrize(
    "listings,numbers",
    [
        (minutes_counted, (0, 0, 1, 1, 1, 2, 2, 2)),
        (claim_counted, (0, 0, 1, 1, 2, 2, 2)),
        (lost_claim, (0, 0, 1, 1, 2)),
    ],
    ids=["minutes-counted", "claim-counted", "lost-claim"],
)
def test_restart_with_saved_state_keeps_one_id_per_repeat(tmp_path, listings, numbers):
    # #353: whichever way Twitch counts, a miner restarted at any point (or
    # before every listing) numbers each repeat as the running miner does.
    listings = listings()
    running = repeat_ids(listings)
    assert running == [f"group-watch#{number}" for number in numbers]
    for restart_at in range(1, len(listings)):
        path = tmp_path / f"restart-{restart_at}.json"
        assert (
            repeat_ids_restarting(listings, path, {restart_at}) == running
        ), f"restarted before listing {restart_at}"
    path = tmp_path / "every.json"
    assert (
        repeat_ids_restarting(listings, path, set(range(1, len(listings)))) == running
    )


def test_restart_keeps_the_offset_when_repeats_were_claimed_while_down(tmp_path):
    # Counted on the claim: saved as #0 waiting to be claimed with the count
    # 0. While the miner was down the first two repeats were claimed, so
    # the last one is waiting with the count 2: #2, and still #2 once
    # claimed (count 3).
    path = tmp_path / "finished_drops.viewer.json"
    running = bare_twitch()
    assert listed_repeat_id(running, watched_repeat(0)) == "group-watch#0"
    assert listed_repeat_id(running, claimable_repeat(0)) == "group-watch#0"
    assert save_repeat_state(running, path)

    restarted = restarted_twitch(path)

    assert listed_repeat_id(restarted, claimable_repeat(2)) == "group-watch#2"
    assert (
        listed_repeat_id(restarted, progress(status="CLAIMED", grants=3))
        == "group-watch#2"
    )


def watched_as(number, _model):
    """The listing of repeat #number being watched. Either way Twitch counts,
    the count is the number of repeats before it."""
    return watched_repeat(number)


def claimable_as(number, model):
    """The listing of repeat #number waiting to be claimed: counted once its
    minutes are in, or only once it is claimed."""
    return claimable_repeat(number + 1 if model == "minutes" else number)


def every_repeat(model, times=8):
    """Each repeat of a group of `times` watched, then waiting to be
    claimed, but the last: [(state, number, listing)]."""
    return [
        (state, number, listing(number, model))
        for number in range(times - 1)
        for state, listing in (("watched", watched_as), ("claimable", claimable_as))
    ]


def ids_listed(twitch, listings, times=8):
    return [listed_repeat_id(twitch, listing, times=times) for listing in listings]


@pytest.mark.parametrize("restart", [False, True], ids=["running", "restarted"])
@pytest.mark.parametrize("model", ["minutes", "claim"])
@pytest.mark.parametrize(
    "seen_last,listed_next",
    [
        ("claimable", "claimable"),
        ("watched", "watched"),
        ("claimable", "watched"),
        ("watched", "claimable"),
    ],
)
def test_listings_missed_move_the_number_by_the_repeats_counted(
    tmp_path, restart, model, seen_last, listed_next
):
    # Repeats 0 and 1 seen; then nothing listed until repeat 5 (the miner
    # down, or the group left out of the listings). The number moves on by
    # as many repeats as the count, not by one.
    path = tmp_path / "finished_drops.viewer.json"
    listings = every_repeat(model)
    assert ids_listed(bare_twitch(), [listing for *_, listing in listings]) == [
        f"group-watch#{number}" for _state, number, _listing in listings
    ]
    last = next(
        index
        for index, (state, number, _listing) in enumerate(listings)
        if (state, number) == (seen_last, 1)
    )
    twitch = bare_twitch()
    ids_listed(twitch, [listing for *_, listing in listings[: last + 1]])
    if restart:
        assert save_repeat_state(twitch, path)
        twitch = restarted_twitch(path)

    later = (watched_as if listed_next == "watched" else claimable_as)(5, model)
    number = listed_repeat_id(twitch, later, times=8)

    if (seen_last, listed_next, model) == ("watched", "claimable", "claim"):
        # Ambiguous: watched #1 with the count 1, then waiting to be claimed
        # with the count 5 reads, counted on the minutes, as #4 earned with
        # #1-#3 earned and claimed meanwhile; counted on the claim, as #5
        # with #1-#4 claimed. No listing tells them apart, and the minutes
        # reading (how _reward_group_drop reads the count) is taken.
        assert number == "group-watch#4"
    else:
        assert number == "group-watch#5"


@pytest.mark.parametrize("restart", [False, True], ids=["running", "restarted"])
@pytest.mark.parametrize(
    "seen_last",
    [
        # #1 watched with the count 0 (#0's claim never counted), then #2
        # and #3 claimed while not listed: #4 watched with the count 3.
        "watched",
        # #1 waiting to be claimed with the count 0, then #1-#3 claimed
        # while not listed: #4 watched with the count 3.
        "claimable",
    ],
)
def test_listings_missed_keep_a_lost_claims_offset(tmp_path, restart, seen_last):
    # Counted on the claim, a repeat whose claim never counted puts the
    # numbers one above the count. Repeats counted while nothing was listed
    # move the number by the count, keeping that offset: the count alone
    # would give #3, the ID of a repeat claimed while it was not listed.
    path = tmp_path / "finished_drops.viewer.json"
    seen = [watched_repeat(0), claimable_repeat(0), watched_repeat(0)]
    if seen_last == "claimable":
        seen.append(claimable_repeat(0))
    twitch = bare_twitch()
    assert ids_listed(twitch, seen, times=8)[-1] == "group-watch#1"
    if restart:
        assert save_repeat_state(twitch, path)
        twitch = restarted_twitch(path)

    assert listed_repeat_id(twitch, watched_repeat(3), times=8) == "group-watch#4"


def lost_claims_past_the_last_repeat():
    # Counted when claimed, and no claim was ever made: each repeat watched
    # after one waiting to be claimed is a new one, with the count still 0.
    return [watched_repeat(0), claimable_repeat(0)] * 3 + [watched_repeat(0)]


def test_lost_claims_number_repeats_past_the_number_of_repeats():
    assert ids_listed(bare_twitch(), lost_claims_past_the_last_repeat(), times=3) == [
        f"group-watch#{number}" for number in (0, 0, 1, 1, 2, 2, 3)
    ]


def test_restart_keeps_a_repeat_number_past_the_number_of_repeats(tmp_path):
    path = tmp_path / "finished_drops.viewer.json"
    running = bare_twitch()
    ids_listed(running, lost_claims_past_the_last_repeat(), times=3)
    assert save_repeat_state(running, path)

    restarted = restarted_twitch(path)

    assert listed_repeat_id(restarted, watched_repeat(0)) == "group-watch#3"
    # The name still says the last of 3.
    [drop] = restarted._Twitch__watch_reward_campaigns()["quest-1"]["timeBasedDrops"]
    assert drop["name"].endswith("(repeat 3 of 3)")


def test_repeat_waiting_to_be_claimed_keeps_its_id_after_a_restart(tmp_path):
    # The issue: counted on the claim, the first repeat was claimed and the
    # second watched as #1. A restart while it waits to be claimed (count
    # still 1) numbered it #0 from the count, the first repeat's ID.
    path = tmp_path / "finished_drops.viewer.json"
    running = bare_twitch()
    assert listed_repeat_id(running, watched_repeat(1)) == "group-watch#1"
    assert listed_repeat_id(running, claimable_repeat(1)) == "group-watch#1"
    assert save_repeat_state(running, path)

    restarted = restarted_twitch(path)

    assert listed_repeat_id(restarted, claimable_repeat(1)) == "group-watch#1"
    # Only the numbers come from the file: it is no drop of the record.
    stored = restarted._Twitch__watch_reward_campaigns()["quest-1"]
    assert stored["_watch_reward"]["earlier_drops"] == {}


def test_saved_repeat_numbers_a_listing_after_a_progressless_record(tmp_path):
    # After a restart the reward-group lookup can store the campaign, without
    # progress, before the first channel listing.
    path = tmp_path / "finished_drops.viewer.json"
    running = bare_twitch()
    listed_repeat_id(running, watched_repeat(1))
    listed_repeat_id(running, claimable_repeat(1))
    save_repeat_state(running, path)

    restarted = restarted_twitch(path)
    restarted._Twitch__remember_watch_reward_campaign(convert(watch_group(times=3)))

    assert listed_repeat_id(restarted, claimable_repeat(1)) == "group-watch#1"


def test_restart_without_saved_state_numbers_repeats_from_the_count(tmp_path):
    restarted = restarted_twitch(tmp_path / "missing.json")

    assert listed_repeat_id(restarted, claimable_repeat(1)) == "group-watch#0"


@pytest.mark.parametrize(
    "times,grants",
    [
        # Another number of repeats: not the group saved.
        (4, 1),
        # A count below the saved one: the group started over.
        (3, 0),
    ],
    ids=["other-times", "lower-count"],
)
def test_saved_repeat_that_does_not_fit_is_not_used(tmp_path, times, grants):
    path = tmp_path / "finished_drops.viewer.json"
    running = bare_twitch()
    listed_repeat_id(running, watched_repeat(1))
    listed_repeat_id(running, watched_repeat(2))
    save_repeat_state(running, path)

    restarted = restarted_twitch(path)

    # From the count alone, as with nothing saved.
    later = claimable_repeat(grants)
    assert listed_repeat_id(restarted, later, times=times) == "group-watch#0"
    assert listed_repeat_id(bare_twitch(), later, times=times) == "group-watch#0"


def test_saved_repeat_of_an_ended_campaign_is_pruned(tmp_path):
    from TwitchChannelPointsMiner.FinishedDropsState import (
        FINISHED_DROPS_REPEATS_GRACE_SECONDS,
    )

    path = tmp_path / "finished_drops.viewer.json"
    running = bare_twitch()
    listed_repeat_id(running, watched_repeat(1))
    listed_repeat_id(running, claimable_repeat(1))
    save_repeat_state(running, path)
    ended = (
        datetime.strptime(END_AT, "%Y-%m-%dT%H:%M:%SZ")
        .replace(tzinfo=timezone.utc)
        .timestamp()
    )

    within_grace = restarted_twitch(path, now=ended + 60)
    past_grace = restarted_twitch(
        path, now=ended + FINISHED_DROPS_REPEATS_GRACE_SECONDS + 60
    )

    assert listed_repeat_id(within_grace, claimable_repeat(1)) == "group-watch#1"
    assert listed_repeat_id(past_grace, claimable_repeat(1)) == "group-watch#0"


def test_unchanged_repeat_numbers_make_no_new_save(tmp_path):
    path = tmp_path / "finished_drops.viewer.json"
    twitch = bare_twitch()
    assert twitch.finished_drops_to_save() is None

    listed_repeat_id(twitch, watched_repeat(1))
    assert save_repeat_state(twitch, path)
    # Listed again as stored: nothing to save.
    listed_repeat_id(twitch, watched_repeat(1, minutes=30))
    assert twitch.finished_drops_to_save() is None
    # Restored alone, and listed as saved: nothing to save either.
    restarted = restarted_twitch(path)
    assert restarted.finished_drops_to_save() is None
    listed_repeat_id(restarted, watched_repeat(1, minutes=40))
    assert restarted.finished_drops_to_save() is None
    # A progress-less record changes nothing saved.
    restarted._Twitch__remember_watch_reward_campaign(convert(watch_group(times=3)))
    assert restarted.finished_drops_to_save() is None
    # Claimable now: saved.
    listed_repeat_id(restarted, claimable_repeat(2))
    assert save_repeat_state(restarted, path)


def test_group_a_listing_leaves_out_keeps_its_saved_repeat(tmp_path):
    other = watch_group(watched_repeat(0), times=3)
    other["id"] = "group-other"
    twitch = bare_twitch()
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(watched_repeat(1), times=3), other)
    )
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(claimable_repeat(1), times=3))
    )

    _entries, _token, _evidence, repeats = twitch.finished_drops_to_save(
        with_evidence=True, with_repeats=True
    )
    assert {key: entry.repeat for key, entry in repeats.items()} == {
        ("quest-1", "group-other"): 0,
        ("quest-1", "group-watch"): 1,
    }
    assert repeats[("quest-1", "group-watch")].claimable is True


def test_saved_repeat_never_overrides_one_this_session_recorded(tmp_path):
    from TwitchChannelPointsMiner.FinishedDropsState import read_finished_drops

    path = tmp_path / "finished_drops.viewer.json"
    earlier = bare_twitch()
    listed_repeat_id(earlier, watched_repeat(0))
    save_repeat_state(earlier, path)
    twitch = bare_twitch()
    listed_repeat_id(twitch, watched_repeat(2))
    _entries, token = twitch.finished_drops_to_save()

    loaded = read_finished_drops(path)
    assert twitch.restore_finished_drops(
        loaded.drops, wait=False, repeats=loaded.repeats
    )

    _entries, _token, _evidence, repeats = twitch.finished_drops_to_save(
        with_evidence=True, with_repeats=True
    )
    assert repeats[("quest-1", "group-watch")].repeat == 2
    # Still this session's, unsaved: the same token.
    assert _token == token


def saving_miner(twitch, path):
    miner = miner_module.TwitchChannelPointsMiner.__new__(
        miner_module.TwitchChannelPointsMiner
    )
    miner.twitch = twitch
    miner.finished_drops_state_path = path
    miner.finished_drops_save_failing = False
    return miner


def saved_repeats(path):
    from TwitchChannelPointsMiner.FinishedDropsState import read_finished_drops

    return {
        key: (entry.repeat, entry.grants, entry.claimable)
        for key, entry in read_finished_drops(path).repeats.items()
    }


def test_miner_saves_the_repeat_numbers_a_listing_changes(tmp_path):
    path = tmp_path / "finished_drops.viewer.json"
    twitch = bare_twitch()
    woken = []
    twitch.finished_drops_listener = lambda: woken.append(True)
    miner = saving_miner(twitch, path)

    listed_repeat_id(twitch, watched_repeat(1))
    assert woken == [True]
    miner.save_finished_drops()
    assert saved_repeats(path) == {("quest-1", "group-watch"): (1, 1, False)}
    assert twitch.finished_drops_to_save() is None

    # The same numbers: no new save, and the saver isn't woken.
    listed_repeat_id(twitch, watched_repeat(1, minutes=30))
    assert twitch.finished_drops_to_save() is None
    assert woken == [True]

    listed_repeat_id(twitch, claimable_repeat(1))
    assert woken == [True, True]
    assert twitch.finished_drops_to_save() is not None
    miner.save_finished_drops()
    assert saved_repeats(path) == {("quest-1", "group-watch"): (1, 1, True)}
    assert twitch.finished_drops_to_save() is None


def test_miner_save_merges_the_repeats_of_a_file_it_could_not_read(tmp_path):
    # A file locked at startup is read again before the first save: its
    # repeat numbers are merged in, this session's own kept over them.
    path = tmp_path / "finished_drops.viewer.json"
    earlier = bare_twitch()
    other = watch_group(watched_repeat(0), times=3)
    other["id"] = "group-other"
    earlier._Twitch__remember_watch_reward_campaign(
        convert(watch_group(watched_repeat(0), times=3), other)
    )
    save_repeat_state(earlier, path)
    twitch = bare_twitch()
    miner = saving_miner(twitch, path)
    miner.finished_drops_save_blocked = True
    listed_repeat_id(twitch, watched_repeat(2))

    miner.save_finished_drops()

    assert miner.finished_drops_save_blocked is False
    assert saved_repeats(path) == {
        ("quest-1", "group-other"): (0, 0, False),
        ("quest-1", "group-watch"): (2, 2, False),
    }
    assert twitch.finished_drops_to_save() is None


def test_repeat_is_named_for_its_number_not_for_the_count():
    # Announced when it is claimed, by which time Twitch may have counted
    # it: the first repeat earned is not "0 earned", nor the second.
    twitch = bare_twitch()

    def listed(group_self):
        [drop] = twitch._Twitch__remember_watch_reward_campaign(
            convert(watch_group(group_self, times=3))
        )["timeBasedDrops"]
        return drop["name"]

    assert [
        listed(watched_repeat(0)),
        listed(claimable_repeat(1)),
        listed(watched_repeat(1)),
        # Counted when claimed after all, and this claim never made: the
        # stored record numbers the next repeat, and names it to match.
        listed(claimable_repeat(1)),
        listed(watched_repeat(1)),
        listed(progress(status="CLAIMED", grants=3)),
    ] == [
        "Daily Chest (repeat 1 of 3)",
        "Daily Chest (repeat 1 of 3)",
        "Daily Chest (repeat 2 of 3)",
        "Daily Chest (repeat 2 of 3)",
        "Daily Chest (repeat 3 of 3)",
        "Daily Chest (repeat 3 of 3)",
    ]
    # A group earned once keeps its own name.
    [once] = convert(watch_group(progress(minutes=5), times=1))["timeBasedDrops"]
    assert once["name"] == "Daily Chest"


def test_repeat_is_numbered_after_the_one_before_a_listing_left_the_group_out():
    twitch = bare_twitch()

    def listed(*groups):
        return [
            drop["id"]
            for drop in twitch._Twitch__remember_watch_reward_campaign(
                convert(*groups)
            )["timeBasedDrops"]
        ]

    other = watch_group(progress(minutes=3), times=1) | {"id": "group-other"}
    claimable = progress(status="CLAIMABLE", minutes=60)
    assert listed(watch_group(claimable), other) == ["group-watch#0", "group-other"]
    # Twitch reports the other group's progress but none on this one.
    assert listed(watch_group(None), other) == ["group-other"]
    assert listed(watch_group(progress(minutes=5)), other) == [
        "group-watch#1",
        "group-other",
    ]


def test_progress_cache_holds_the_reward_drops_that_can_be_watched_now():
    # The stall check and the channel pick read this cache; the inventory
    # it is built from never lists a reward campaign.
    twitch = bare_twitch()
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=12, window=open_window())))
    )

    twitch._Twitch__cache_drop_inventory_progress({"dropCampaignsInProgress": None})

    assert twitch.drop_inventory_progress == {
        "example-game": (
            (
                "quest-1",
                "Launch Celebration",
                "group-watch#0",
                "Daily Chest (repeat 1 of 6)",
                12,
                60,
                None,
            ),
        )
    }

    # A newer listing reaches the cache without waiting for the next
    # inventory read: left at 12 minutes, the channel would look stalled.
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=22, window=open_window())))
    )
    [row] = twitch.drop_inventory_progress["example-game"]
    assert row[4] == 22
    assert twitch.drop_inventory_minutes_by_drop_id == {"group-watch#0": 22}

    # A repeat waiting for its next window is not progress to watch for.
    twitch._Twitch__remember_watch_reward_campaign(
        convert(
            watch_group(progress(grants=1, next_at=stamp(NOW + timedelta(hours=1))))
        )
    )
    assert twitch.drop_inventory_progress == {}
    twitch._Twitch__cache_drop_inventory_progress({})
    assert twitch.drop_inventory_progress == {}


def test_progress_cache_leaves_out_a_quest_named_closed():
    # The channel pick keeps a channel that still has a reward to earn.
    twitch = bare_twitch()
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=12, window=open_window())))
    )
    twitch._Twitch__cache_drop_inventory_progress({})
    assert set(twitch.drop_inventory_progress) == {"example-game"}

    # At once, not at the next inventory read.
    name_closed(twitch)
    assert twitch.drop_inventory_progress == {}
    twitch._Twitch__cache_drop_inventory_progress({})
    assert twitch.drop_inventory_progress == {}

    # A newer listing that names it as open brings it back.
    twitch._Twitch__note_listing_word(
        next(twitch_module._WATCH_REWARD_REQUEST_ORDER), [listing()]
    )
    assert set(twitch.drop_inventory_progress) == {"example-game"}


def test_progress_cache_is_not_built_by_a_listing_alone():
    # Readers take a built cache as the inventory's word on every game; a
    # listing only updates one an inventory read has built.
    twitch = bare_twitch()
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=12, window=open_window())))
    )

    assert not getattr(twitch, "drop_inventory_progress", None)


def test_progress_cache_lists_a_drop_under_every_category_it_counts_in():
    # The stall check looks up the game being watched, which can be the
    # second category of the group.
    twitch = bare_twitch()
    twitch._Twitch__remember_watch_reward_campaign(
        convert(
            watch_group(
                progress(minutes=12, window=open_window()),
                categories=[CATEGORY, OTHER_CATEGORY],
            )
        )
    )

    twitch._Twitch__cache_drop_inventory_progress({})

    assert set(twitch.drop_inventory_progress) == {"example-game", "other-game"}
    assert twitch.drop_inventory_minutes_by_drop_id == {"group-watch#0": 12}


def test_claimable_reward_goes_into_the_cache_as_finished():
    twitch = bare_twitch()
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=12, window=open_window())))
    )
    twitch._Twitch__cache_drop_inventory_progress({})

    twitch._Twitch__remember_watch_reward_campaign(
        convert(
            watch_group(progress(status="CLAIMABLE", minutes=60, window=open_window()))
        )
    )

    assert twitch.drop_inventory_progress == {}
    assert twitch.drop_inventory_minutes_by_drop_id == {}
    assert twitch.drop_inventory_finished_ids == {"group-watch#0"}


# -- The stall check on a quest's rows (#712) --------------------------------


class WallClock:
    """The time module as Twitch reads it, with time() set by the test, so
    that a listing's read time, the cache's freshness and the stall
    check's now are on one clock."""

    def __init__(self, now):
        self.now = now

    def time(self):
        return self.now

    def __getattr__(self, name):
        return getattr(time, name)


def stall_channel(username):
    """A category channel live in the quest's category."""
    return SimpleNamespace(
        username=username,
        channel_id=f"{username}-id",
        from_category=True,
        from_badge_campaign=False,
        from_wildcard_category=False,
        from_followers=False,
        explicitly_configured=False,
        is_online=True,
        is_watching=False,
        online_at=0,
        settings=SimpleNamespace(claim_drops=True),
        stream=SimpleNamespace(
            game=dict(CATEGORY),
            game_name=lambda: CATEGORY["displayName"],
            campaigns_ids=["quest-1"],
            broadcast_id=None,
        ),
    )


def list_quest(twitch, minutes):
    """A channel listing, sent now, that reports the quest at minutes."""
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=minutes, window=open_window())))
    )


def quest_stall_case(monkeypatch):
    """A quest listed at 12 of 60 minutes, in a progress cache an inventory
    read built, watched on a category channel in its category with another
    one live there to rotate to; and the clock, at the listing."""
    clock = WallClock(time.time())
    monkeypatch.setattr(twitch_module, "time", clock)
    twitch = bare_twitch()
    twitch.active_drop_campaigns = {}
    list_quest(twitch, minutes=12)
    twitch._Twitch__cache_drop_inventory_progress({"dropCampaignsInProgress": None})
    [row] = twitch.drop_inventory_progress["example-game"]
    assert (row[0], row[2], row[4]) == ("quest-1", "group-watch#0", 12)
    pick, alternative = stall_channel("quest-channel"), stall_channel("alternative")
    pick.is_watching = True
    for streamer in (pick, alternative):
        twitch.category_campaign_eligibility[("example-game", streamer.username)] = (
            1,
            1,
        )
    return twitch, [pick, alternative], clock


def stall_pass(twitch, streamers, clock):
    return twitch._Twitch__drop_progress_streamer_cooldowns(
        streamers, now=clock.now, stall_seconds=600
    )


def light_pass(twitch, clock, updates=None):
    """The light progress pass, which marks the cache fresh and reads no
    reward record."""
    assert twitch._Twitch__patch_light_drop_progress(updates or {}) == set()
    assert twitch.drop_inventory_progress_updated_at == clock.now


@pytest.mark.parametrize(
    "listed_again_after", [None, 300], ids=["no-newer-listing", "listed-at-300s"]
)
def test_quest_row_no_listing_confirmed_for_the_window_does_not_rotate_the_pick(
    monkeypatch, caplog, listed_again_after
):
    # #712: the light pass and inventory rebuilds keep the cache marked
    # fresh, but only a listing that stores a newer record moves a quest's
    # row. Listings failing, leaving it out or slow, the row is frozen at
    # its last read and says nothing of the minutes since.
    twitch, streamers, clock = quest_stall_case(monkeypatch)
    start = clock.now
    assert stall_pass(twitch, streamers, clock) == set()
    if listed_again_after is not None:
        clock.now = start + listed_again_after
        list_quest(twitch, minutes=12)

    clock.now = start + 700
    light_pass(twitch, clock)
    assert stall_pass(twitch, streamers, clock) == set()
    # Nor does an inventory rebuild, which takes the rows from the record.
    clock.now = start + 800
    twitch._Twitch__cache_drop_inventory_progress({"dropCampaignsInProgress": None})
    assert stall_pass(twitch, streamers, clock) == set()

    assert "rotating" not in caplog.text
    state = twitch.drop_watch_health["example-game"]
    assert (state["username"], state["last_progress_at"]) == ("quest-channel", start)


def test_quest_listed_again_with_the_same_minutes_still_rotates_the_pick(
    monkeypatch, caplog
):
    # A listing at 650 s confirms the 12 minutes of the start: stalled for
    # the window, the pick is rotated as before.
    twitch, streamers, clock = quest_stall_case(monkeypatch)
    start = clock.now
    assert stall_pass(twitch, streamers, clock) == set()
    clock.now = start + 650
    list_quest(twitch, minutes=12)
    clock.now = start + 700
    light_pass(twitch, clock)

    assert stall_pass(twitch, streamers, clock) == {("example-game", "quest-channel")}
    assert (
        "has not changed for 11m on quest-channel; rotating to another eligible "
        "Example Game channel (alternative)" in caplog.text
    )


def test_quest_row_a_light_pass_moved_waits_for_a_listing_to_confirm_it(
    monkeypatch, caplog
):
    # Moved ahead of its record by a light pass, the row is progress; frozen
    # there, it is a stall only once a listing reports the same minutes.
    twitch, streamers, clock = quest_stall_case(monkeypatch)
    start = clock.now
    assert stall_pass(twitch, streamers, clock) == set()
    clock.now = start + 60
    light_pass(twitch, clock, {"group-watch#0": (20, 60, False)})
    [row] = twitch.drop_inventory_progress["example-game"]
    assert row[4] == 20
    assert stall_pass(twitch, streamers, clock) == set()
    assert twitch.drop_watch_health["example-game"]["last_progress_at"] == start + 60

    clock.now = start + 700
    light_pass(twitch, clock)
    assert stall_pass(twitch, streamers, clock) == set()
    clock.now = start + 1000
    list_quest(twitch, minutes=20)
    light_pass(twitch, clock)
    assert stall_pass(twitch, streamers, clock) == {("example-game", "quest-channel")}
    assert "rotating to another eligible Example Game channel" in caplog.text


def test_finished_one_time_reward_is_kept_across_a_restart():
    # #473: a channel listing after a restart can come later than the channel
    # checks, so a quest reward already claimed is saved like a Drop.
    twitch = bare_twitch()
    twitch._Twitch__remember_watch_reward_campaign(
        convert(
            watch_group(
                progress(status="CLAIMED", minutes=60, grants=1, window=open_window()),
                times=1,
            )
        )
    )
    twitch._Twitch__cache_drop_inventory_progress({})

    entries, _version = twitch.finished_drops_to_save()

    assert set(entries) == {"group-watch"}


def _one_time_group(group_id, status):
    group = watch_group(
        progress(
            status=status,
            minutes=60,
            grants=1 if status == "CLAIMED" else 0,
            window=open_window(),
        ),
        times=1,
    )
    group["id"] = group_id
    group["name"] = f"Reward {group_id}"
    group["rewards"] = [{"id": f"reward-{group_id}", "name": group_id}]
    return group


def test_claimable_reward_is_finished_this_session_but_not_after_a_restart(
    monkeypatch, tmp_path
):
    # Twitch can hold a claimable group's reward until a game account is
    # linked. Saved as finished, it would stay out of the watch set for a
    # year after a restart, and once the account is linked no channel check
    # would hand it back to the claim. Claimed and accepted ones are saved.
    from TwitchChannelPointsMiner.FinishedDropsState import (
        load_finished_drops,
        save_finished_drops,
    )

    twitch = bare_twitch()
    twitch.accepted_drop_ids = frozenset({"group-accepted"})
    stored = twitch._Twitch__remember_watch_reward_campaign(
        convert(
            _one_time_group("group-claimable", "CLAIMABLE"),
            _one_time_group("group-claimed", "CLAIMED"),
            _one_time_group("group-accepted", "CLAIMABLE"),
            _one_time_group("group-instance", "CLAIMABLE"),
        )
    )
    [instance_id] = [
        drop["self"]["dropInstanceID"]
        for drop in stored["timeBasedDrops"]
        if drop["id"] == "group-instance"
    ]
    assert instance_id
    twitch.accepted_drop_claims = {instance_id: time.time()}
    twitch._Twitch__cache_drop_inventory_progress({})

    # This session: all four are finished, the claimable one included.
    assert twitch._Twitch__finished_drop_ids() >= {
        "group-claimable",
        "group-claimed",
        "group-accepted",
        "group-instance",
    }
    entries, _version = twitch.finished_drops_to_save()
    assert set(entries) == {"group-claimed", "group-accepted", "group-instance"}
    path = tmp_path / "finished_drops.viewer.json"
    assert save_finished_drops(path, entries)

    later = time.time() + 61 * 60
    monkeypatch.setattr(twitch_module.time, "time", lambda: later)
    restarted = bare_twitch()
    restarted.restore_finished_drops(load_finished_drops(path))

    assert restarted._Twitch__finished_drop_ids() == frozenset(
        {"group-claimed", "group-accepted", "group-instance"}
    )


def test_light_pass_never_saves_a_fully_watched_reward_drop():
    # Fully watched, a reward can still wait for a game account link; its
    # stored record decides when it is saved.
    twitch = bare_twitch()
    twitch._Twitch__remember_watch_reward_campaign(
        convert(
            watch_group(progress(minutes=12, window=open_window()), times=1),
        )
    )
    twitch._Twitch__cache_drop_inventory_progress({})
    assert twitch._Twitch__cached_inventory_requirement("group-watch") == 60
    twitch.drop_light_applied_minutes = {}

    twitch._Twitch__light_drop_progress([], [], [("group-watch", 60, 60, None)], 0)

    assert twitch.finished_drops_to_save() is None


def _inventory_drop(drop_id="inventory-drop"):
    """A Drop of an ordinary inventory campaign, all minutes in."""
    drop = Drop(
        {
            "id": drop_id,
            "name": "Inventory reward",
            "benefitEdges": [{"benefit": {"name": "Badge"}}],
            "minutesWatched": 0,
            "requiredMinutesWatched": 60,
            "startAt": "2020-01-01T00:00:00Z",
            "endAt": "2099-01-01T00:00:00Z",
        }
    )
    drop.update(
        {
            "currentMinutesWatched": 60,
            "dropInstanceID": f"instance-{drop_id}",
            "isClaimed": False,
            "hasPreconditionsMet": True,
        }
    )
    return drop


def test_report_row_of_an_unclaimed_reward_is_marked_awaiting_its_claim(
    monkeypatch, tmp_path
):
    # A claimable group can wait for a game account link: its captured row is
    # marked, so a restart does not save it as finished (see
    # restore_captured_drops). A claimed or accepted one, and an inventory
    # drop, are not marked.
    twitch = report_twitch(monkeypatch, tmp_path)
    twitch.accepted_drop_ids = frozenset({"group-accepted"})
    twitch._Twitch__remember_watch_reward_campaign(
        convert(
            _one_time_group("group-claimable", "CLAIMABLE"),
            _one_time_group("group-claimed", "CLAIMED"),
            _one_time_group("group-accepted", "CLAIMABLE"),
        )
    )

    save_synced_rows(twitch)
    twitch._Twitch__save_drop_claim_analytics(
        _inventory_drop(), category_name_override="Example Game"
    )

    for rows in (report_rows(twitch), report_rows(twitch, tmp_path)):
        assert {drop_id: row["status"] for drop_id, row in rows.items()} == {
            "group-claimable": "captured",
            "group-claimed": "captured",
            "group-accepted": "captured",
            "inventory-drop": "captured",
        }
        assert rows["group-claimable"]["awaiting_claim"] is True
        for drop_id in ("group-claimed", "group-accepted", "inventory-drop"):
            assert "awaiting_claim" not in rows[drop_id]
        # The marker changes nothing the report shows a row by.
        assert twitch._Twitch__drop_report_identity_key(
            rows["group-claimable"]
        ) == twitch._Twitch__drop_report_identity_key(
            {
                key: value
                for key, value in rows["group-claimable"].items()
                if key != "awaiting_claim"
            }
        )


def test_reward_row_loses_its_marker_once_the_reward_is_claimed(monkeypatch, tmp_path):
    # Claimed at the same minutes, the row is still captured: written again
    # all the same, so the marker says what the row's latest state is.
    twitch = report_twitch(monkeypatch, tmp_path)
    twitch._Twitch__remember_watch_reward_campaign(
        convert(_one_time_group("group-claimable", "CLAIMABLE"))
    )
    save_synced_rows(twitch)
    assert report_rows(twitch, tmp_path)["group-claimable"]["awaiting_claim"] is True

    twitch._Twitch__remember_watch_reward_campaign(
        convert(_one_time_group("group-claimable", "CLAIMED"))
    )
    save_synced_rows(twitch)

    for rows in (report_rows(twitch), report_rows(twitch, tmp_path)):
        assert rows["group-claimable"]["status"] == "captured"
        assert "awaiting_claim" not in rows["group-claimable"]


def test_captured_snapshot_is_saved_again_when_it_no_longer_awaits_its_claim():
    # Same minutes, still captured: without this the row would keep its
    # marker until the minutes changed, which they no longer do.
    twitch = snapshot_twitch()
    key = "group-claimable|art|Reward|Launch Celebration|Example Game|x|"

    assert twitch._Twitch__save_drop_snapshot_if_new(
        key, 60, "captured", lambda: None, awaiting_claim=True
    )
    assert not twitch._Twitch__save_drop_snapshot_if_new(
        key, 60, "captured", lambda: None, awaiting_claim=True
    )
    assert twitch._Twitch__save_drop_snapshot_if_new(key, 60, "captured", lambda: None)
    assert not twitch._Twitch__save_drop_snapshot_if_new(
        key, 60, "captured", lambda: None
    )


def test_reward_row_loses_its_marker_once_its_claim_is_accepted(monkeypatch, tmp_path):
    # The claim thread writes the row once Twitch accepts the claim.
    twitch = report_twitch(monkeypatch, tmp_path)
    stored = twitch._Twitch__remember_watch_reward_campaign(
        convert(_one_time_group("group-claimable", "CLAIMABLE"))
    )
    save_synced_rows(twitch)
    assert report_rows(twitch)["group-claimable"]["awaiting_claim"] is True

    [drop_dict] = stored["timeBasedDrops"]
    drop = Drop(drop_dict)
    drop.update(drop_dict["self"])
    twitch.accepted_drop_ids = frozenset({"group-claimable"})
    twitch._Twitch__save_drop_claim_analytics(
        drop,
        campaign_name_override=stored["name"],
        category_name_override="Example Game",
    )

    for rows in (report_rows(twitch), report_rows(twitch, tmp_path)):
        assert rows["group-claimable"]["status"] == "captured"
        assert "awaiting_claim" not in rows["group-claimable"]


def test_unclaimed_reward_report_row_is_not_saved_as_finished_on_a_restart(
    monkeypatch, tmp_path
):
    # The daily report counts a drop captured once its minutes are in. Moved
    # to the finished-drops record on a restart, a reward waiting for a game
    # account link would stay out of the watch set for a year, and no channel
    # check would hand it back to the claim once the account is linked. Like
    # every captured row before the record, it is finished for that session.
    from TwitchChannelPointsMiner.FinishedDropsState import (
        load_finished_drops,
        save_finished_drops,
    )

    twitch = report_twitch(monkeypatch, tmp_path)
    twitch._Twitch__remember_watch_reward_campaign(
        convert(_one_time_group("group-claimable", "CLAIMABLE"))
    )
    save_synced_rows(twitch)
    twitch._Twitch__save_drop_claim_analytics(
        _inventory_drop(), category_name_override="Example Game"
    )
    snapshot = twitch.drop_report_snapshot()
    assert {row["drop_id"]: row.get("awaiting_claim") for row in snapshot.values()} == {
        "group-claimable": True,
        "inventory-drop": None,
    }
    report_path = tmp_path / "daily_report.viewer.json"
    assert miner_module._save_daily_report_state(report_path, None, {}, {}, snapshot)
    record_path = tmp_path / "finished_drops.viewer.json"
    assert save_finished_drops(record_path, {})

    # A restart: the miner restores the record and the report's captured rows.
    restarted = bare_twitch()
    restarted.restore_finished_drops(load_finished_drops(record_path))
    report_state = miner_module._load_daily_report_state(report_path)
    for saved in (report_state["drop_progress"], report_state["drop_progress_latest"]):
        restarted.restore_captured_drops(saved)

    assert restarted._Twitch__finished_drop_ids() >= {
        "group-claimable",
        "inventory-drop",
    }
    entries, _version = restarted.finished_drops_to_save()
    assert set(entries) == {"inventory-drop"}
    assert save_finished_drops(record_path, entries)

    # Another restart, the daily-report state gone: only the record is left.
    report_path.unlink()
    again = bare_twitch()
    again.restore_finished_drops(load_finished_drops(record_path))

    assert again._Twitch__finished_drop_ids() == frozenset({"inventory-drop"})


def test_restored_reward_row_keeps_its_marker_through_an_unrelated_listing(
    monkeypatch, tmp_path
):
    # After a restart the report's rows come back before the reward campaigns
    # are listed again. An unrelated campaign's claimed reward marks the
    # earned rows of the whole report: the restored row of a reward still
    # waiting for its claim must keep its marker then, as nothing shows it
    # claimed, or the next restart saves it as finished.
    from TwitchChannelPointsMiner.FinishedDropsState import (
        load_finished_drops,
        save_finished_drops,
    )

    twitch = report_twitch(monkeypatch, tmp_path)
    twitch._Twitch__remember_watch_reward_campaign(
        convert(_one_time_group("group-claimable", "CLAIMABLE"))
    )
    save_synced_rows(twitch)
    snapshot = twitch.drop_report_snapshot()
    assert report_rows(twitch, tmp_path)["group-claimable"]["awaiting_claim"] is True

    # A restart: the report's rows are back, the campaign is not listed yet.
    restarted = report_twitch(monkeypatch, tmp_path)
    restarted.restore_drop_report_state(snapshot)
    other = reward_campaign(_one_time_group("group-other", "CLAIMED"))
    other["id"] = "quest-2"
    restarted._Twitch__remember_watch_reward_campaign(
        campaign_from_reward_groups(other, now=NOW)
    )
    assert ("group-other", True) in restarted.watch_reward_finished_rows

    for rows in (report_rows(restarted), report_rows(restarted, tmp_path)):
        assert rows["group-claimable"]["awaiting_claim"] is True
    entries, _version = restarted.finished_drops_to_save() or ({}, None)
    assert "group-claimable" not in entries
    record_path = tmp_path / "finished_drops.viewer.json"
    assert save_finished_drops(record_path, entries)

    # Another restart, from the report this session would save.
    again = bare_twitch()
    again.restore_finished_drops(load_finished_drops(record_path))
    again.restore_captured_drops(restarted.drop_report_snapshot())
    entries, _version = again.finished_drops_to_save() or ({}, None)
    assert "group-claimable" not in entries

    # Once its own campaign's listing shows it claimed, the marker goes.
    restarted._Twitch__remember_watch_reward_campaign(
        convert(_one_time_group("group-claimable", "CLAIMED"))
    )
    for rows in (report_rows(restarted), report_rows(restarted, tmp_path)):
        assert "awaiting_claim" not in rows["group-claimable"]


def test_finished_repeat_of_a_reward_is_not_kept_across_a_restart():
    # Its "#N" number is this session's and can name another repeat later.
    twitch = bare_twitch()
    twitch._Twitch__remember_watch_reward_campaign(
        convert(
            watch_group(progress(status="CLAIMABLE", minutes=60, window=open_window()))
        )
    )
    twitch._Twitch__cache_drop_inventory_progress({})

    assert twitch.drop_inventory_finished_ids == {"group-watch#0"}
    # Only its repeat number is saved (#353), not the repeat as finished.
    entries, _token = twitch.finished_drops_to_save()
    assert entries == {}


def test_finished_group_is_its_last_repeat_not_one_more():
    # Six repeats are watched as #0 to #5 whichever way Twitch counts.
    [earned] = convert(watch_group(progress(status="CLAIMED", grants=6)))[
        "timeBasedDrops"
    ]
    assert (earned["id"], earned["name"]) == (
        "group-watch#5",
        "Daily Chest (repeat 6 of 6)",
    )

    # The last repeat, counted before its claim and seen claimable first.
    [waiting] = convert(
        watch_group(progress(status="CLAIMABLE", minutes=60, grants=6))
    )["timeBasedDrops"]
    assert waiting["id"] == "group-watch#5"

    # Counted once claimed: the first repeat, earned.
    [first] = convert(watch_group(progress(status="CLAIMED", grants=1)))[
        "timeBasedDrops"
    ]
    assert first["id"] == "group-watch#0"


def test_repeat_twitch_reports_claimed_is_not_the_last_when_it_names_the_next():
    # The repeat is done and Twitch says when the group can be earned again:
    # the next repeat, opening then. Read as the group's last, nothing would
    # bring the miner back for the five still to come.
    opens = NOW + timedelta(hours=3)
    twitch = bare_twitch()

    [drop] = twitch._Twitch__remember_watch_reward_campaign(
        convert(
            watch_group(
                progress(status="CLAIMED", minutes=60, grants=1, next_at=stamp(opens))
            )
        )
    )["timeBasedDrops"]

    assert (drop["id"], drop["startAt"]) == ("group-watch#1", stamp(opens))
    assert drop["self"]["isClaimed"] is False
    assert drop["_reward_group"]["finished"] is False
    assert twitch.watch_reward_pending_starts == {opens}

    # The moment has passed and Twitch has yet to say anything else: the
    # same repeat, open now, and not one more that was claimed.
    just_past = progress(
        status="CLAIMED",
        minutes=60,
        grants=1,
        window={
            "startedAt": stamp(NOW - timedelta(hours=24)),
            "expiresAt": stamp(NOW - timedelta(seconds=20)),
        },
        next_at=stamp(NOW - timedelta(seconds=20)),
    )
    [drop] = twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(just_past))
    )["timeBasedDrops"]
    assert (drop["id"], drop["startAt"]) == ("group-watch#1", START_AT)
    assert drop["self"]["isClaimed"] is False
    assert drop["self"]["currentMinutesWatched"] == 0
    assert drop["_reward_group"]["finished"] is False

    # The last repeat has no next one, whatever moment comes with it.
    [last] = convert(
        watch_group(progress(status="CLAIMED", grants=6, next_at=stamp(opens)))
    )["timeBasedDrops"]
    assert (last["id"], last["_reward_group"]["finished"]) == ("group-watch#5", True)
    # Nor has a group that pays out once, reported claimed.
    all_in = watch_group(progress(status="CLAIMED", grants=2, next_at=stamp(opens)))
    all_in["progressCriteria"]["repeatableConfig"][
        "shouldCompleteAllRepeatsToEarn"
    ] = True
    [paid] = convert(all_in)["timeBasedDrops"]
    assert paid["_reward_group"]["finished"] is True


def test_claimable_repeat_schedules_the_return_for_its_next_window():
    # Claimed during an evaluation, it leaves nothing to watch and so no
    # channel to report the next window: Twitch's word for it is kept.
    opens = NOW + timedelta(hours=1)

    def learned(**changes):
        twitch = bare_twitch()
        claimable = progress(
            status="CLAIMABLE", minutes=60, window=open_window(), next_at=stamp(opens)
        )
        [drop] = twitch._Twitch__remember_watch_reward_campaign(
            convert(watch_group(claimable | changes))
        )["timeBasedDrops"]
        return drop["_reward_group"]["next_start"], twitch.watch_reward_pending_starts

    assert learned() == (stamp(opens), {opens})
    # Without a next eligibility time, the window's end is when to look.
    window_ends = NOW + timedelta(hours=23)
    assert learned(nextEligibleAt=None) == (stamp(window_ends), {window_ends})
    # The last repeat has no next window.
    assert learned(grantCount=6) == (None, set())


def test_claimable_repeat_listed_after_its_next_window_opened_is_looked_at_again(
    monkeypatch,
):
    # The answer crossed the boundary: still the repeat before, waiting to
    # be claimed, and both moments Twitch names are just past. The opening
    # scheduled from an earlier listing has been acted on already.
    just_past = NOW - timedelta(seconds=20)
    claimable = progress(
        status="CLAIMABLE",
        minutes=60,
        grants=1,
        window={
            "startedAt": stamp(NOW - timedelta(hours=24)),
            "expiresAt": stamp(NOW - timedelta(seconds=40)),
        },
        next_at=stamp(just_past),
    )
    twitch, _, listing_calls = evaluation_twitch(
        watch_group(progress(minutes=1, grants=1, window=open_window()))
    )
    twitch.watch_reward_pending_starts = set()

    [drop] = twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(claimable))
    )["timeBasedDrops"]

    assert drop["_reward_group"]["next_start"] == stamp(just_past)
    [retry_at] = twitch.watch_reward_pending_starts
    assert (retry_at - utc_now()).total_seconds() == pytest.approx(
        WATCH_REWARD_PROGRESS_REFRESH_SECONDS, abs=5
    )

    # However recent, the record is read again by the refresh that follows.
    assert set(evaluate(monkeypatch, twitch, [listing()])[0]) == {"example-game"}
    assert listing_calls == ["4242"]


def test_next_window_is_the_one_twitch_names_although_the_old_one_is_still_open():
    # Eligible again since a moment ago, while the window the repeat was
    # earned in has hours left: the later moment is not when to come back.
    eligible = NOW - timedelta(seconds=20)
    claimable = progress(
        status="CLAIMABLE",
        minutes=60,
        grants=1,
        window=open_window(),
        next_at=stamp(eligible),
    )

    [drop] = convert(watch_group(claimable))["timeBasedDrops"]

    assert drop["_reward_group"]["next_start"] == stamp(eligible)


def test_past_window_end_stands_in_for_a_missing_next_eligibility_time():
    ended = NOW - timedelta(seconds=40)
    claimable = progress(
        status="CLAIMABLE",
        minutes=60,
        grants=1,
        window={
            "startedAt": stamp(NOW - timedelta(hours=24)),
            "expiresAt": stamp(ended),
        },
    )

    [drop] = convert(watch_group(claimable))["timeBasedDrops"]
    assert drop["_reward_group"]["next_start"] == stamp(ended)

    # Neither named: nothing to go by.
    [drop] = convert(watch_group(claimable | {"currentWindow": None}))["timeBasedDrops"]
    assert drop["_reward_group"]["next_start"] is None


def test_category_refresh_runs_when_a_reward_window_has_opened():
    # The stand-in has nothing to claim with: the main loop sends no claim
    # for the moment. A refused one is the claim thread's to send again.
    miner = object.__new__(TwitchChannelPointsMiner)
    opened = []
    miner.twitch = SimpleNamespace(
        take_opened_watch_reward_start=lambda: bool(opened) and opened.pop(),
    )
    refresh_at = miner._TwitchChannelPointsMiner__refresh_for_opened_reward_window
    scheduled = time.time() + 6 * 3600

    assert refresh_at(scheduled) == scheduled

    opened.append(True)
    assert refresh_at(scheduled) <= time.time()
    assert refresh_at(scheduled) == scheduled

    # Category refreshes are off (only streamers are configured, whose
    # channels earn a reward campaign too): the moment is not left to end
    # every wait of the loop.
    opened.append(True)
    assert refresh_at(None) is None
    assert opened == []


def test_main_loop_answers_a_reward_campaign_before_its_other_checks():
    # A window can open in its campaign's last minutes; the update check
    # and the channel points refresh can each take that long.
    # The loop runs inside run(), which no test can drive: its order is read
    # from the source.
    loop = inspect.getsource(TwitchChannelPointsMiner.run).split(
        "if self.__wait_for_next_pass():", 1
    )[1]
    answered = loop.index("self.__refresh_for_opened_reward_window(")
    for check in (
        # Written to disk and synced: slow on a stalled volume.
        "self.__save_daily_report_state_safely()",
        "self.__send_daily_report_if_due()",
        "self.__check_for_update()",
        "self.__check_websockets()",
        "self.__refresh_channel_points_context()",
    ):
        assert answered < loop.index(check)


def main_loop_miner(monkeypatch, pending_starts, wait_seconds=30):
    """A miner whose main loop wait runs on a fake clock, and the seconds
    each of its sleeps was asked for."""
    miner = object.__new__(TwitchChannelPointsMiner)
    miner.twitch = bare_twitch()
    miner.twitch.watch_reward_pending_starts = set(pending_starts)
    clock = [1000.0]
    slept = []

    def sleep(seconds):
        slept.append(seconds)
        clock[0] += seconds
        return False

    miner.twitch.restart_requested = SimpleNamespace(wait=sleep)
    # The module's own names only: the real clock is left to everything else.
    monkeypatch.setattr(
        miner_module, "time", SimpleNamespace(monotonic=lambda: clock[0])
    )
    monkeypatch.setattr(
        miner_module,
        "random",
        SimpleNamespace(uniform=lambda low, high: wait_seconds),
    )
    return miner, slept


def test_main_loop_wait_ends_when_a_reward_campaign_calls_for_a_refresh(monkeypatch):
    # A window that opens in less than the loop's wait is learned of from a
    # channel listing, while the loop waits.
    miner, slept = main_loop_miner(monkeypatch, [])
    wait = miner._TwitchChannelPointsMiner__wait_for_next_pass
    sleep = miner.twitch.restart_requested.wait

    def sleep_then_note(seconds):
        if len(slept) == 1:
            miner.twitch.watch_reward_pending_starts.add(utc_now())
        return sleep(seconds)

    miner.twitch.restart_requested = SimpleNamespace(wait=sleep_then_note)

    assert wait() is False

    assert slept == [MAIN_LOOP_REWARD_CHECK_SECONDS] * 2


def test_main_loop_wait_runs_its_time_without_a_refresh_to_make(monkeypatch):
    # Nothing due yet: the wait is the usual one.
    miner, slept = main_loop_miner(monkeypatch, [utc_now() + timedelta(hours=1)])
    wait = miner._TwitchChannelPointsMiner__wait_for_next_pass

    assert wait() is False
    assert sum(slept) == pytest.approx(30)

    # One due is answered on the pass this returns to at once.
    miner.twitch.watch_reward_pending_starts = {utc_now() - timedelta(seconds=1)}
    slept.clear()
    assert wait() is False
    assert slept == []


def test_main_loop_wait_reports_a_requested_restart(monkeypatch):
    miner, _ = main_loop_miner(monkeypatch, [])
    miner.twitch.restart_requested = SimpleNamespace(wait=lambda seconds: True)

    assert miner._TwitchChannelPointsMiner__wait_for_next_pass() is True


def stop_the_clocks_at_now(monkeypatch):
    """Hold both clocks the quest code reads (utc_now and time.time) at NOW,
    for a test whose windows are only minutes away from it: however slowly
    the test runs, none of them opens or closes in real time."""
    for module in (
        twitch_module,
        campaign_module,
        drop_module,
        importlib.import_module(
            "TwitchChannelPointsMiner.classes.entities.RewardCampaign"
        ),
    ):
        monkeypatch.setattr(module, "utc_now", lambda: NOW)
    now_epoch = NOW.replace(tzinfo=timezone.utc).timestamp()
    monkeypatch.setattr(time, "time", lambda: now_epoch)


def test_record_that_predates_an_opened_window_is_read_again(monkeypatch):
    # Listed and claimed minutes before the next window: when the refresh
    # scheduled for that window comes, the record is recent, and still shows
    # the claimed repeat with its minutes in.
    stop_the_clocks_at_now(monkeypatch)
    twitch, _, listing_calls = evaluation_twitch(
        watch_group(progress(minutes=5, grants=1, window=open_window()))
    )
    twitch.twitchdrops_app_upcoming_starts = {}
    twitch._Twitch__remember_watch_reward_campaign(
        convert(
            watch_group(
                progress(
                    status="CLAIMABLE",
                    minutes=60,
                    window=open_window(),
                    next_at=stamp(NOW + timedelta(minutes=5)),
                )
            )
        )
    )
    assert evaluate(monkeypatch, twitch, [listing()])[0] == {}
    assert listing_calls == []

    # The window opens.
    [drop] = twitch.watch_reward_campaigns["quest-1"]["timeBasedDrops"]
    drop["_reward_group"]["next_start"] = stamp(NOW - timedelta(seconds=30))

    assert set(evaluate(monkeypatch, twitch, [listing()])[0]) == {"example-game"}
    assert listing_calls == ["4242"]


def test_first_read_no_channel_answered_is_made_again_when_the_next_is_due(
    monkeypatch,
):
    # Seen for the first time, and the channels asked list nothing. Nothing
    # is watched for the campaign until one reports it, so no listing comes
    # along either, and the ordinary category refresh can be hours off.
    twitch, _, _ = evaluation_twitch(
        watch_group(progress(minutes=5)), silent_channels={"1", "2", "3"}
    )
    twitch.watch_reward_pending_starts = set()

    assert evaluate(monkeypatch, twitch, [listing()], channels=("1", "2", "3"))[0] == {}

    [retry_at] = twitch.watch_reward_pending_starts
    assert (retry_at - utc_now()).total_seconds() == pytest.approx(
        WATCH_REWARD_PROGRESS_REFRESH_SECONDS, abs=5
    )

    # A read that is not due yet adds no second retry.
    evaluate(monkeypatch, twitch, [listing()], channels=("1", "2", "3"))
    assert twitch.watch_reward_pending_starts == {retry_at}


def test_first_read_is_not_made_again_early_for_as_long_as_the_campaign_runs(
    monkeypatch,
):
    # Channels may leave a campaign out for good (one the account already
    # finished looks no different), and each early read costs a category
    # refresh: after a few it is left to the ordinary one.
    twitch, _, listing_calls = evaluation_twitch(
        watch_group(progress(minutes=5)), silent_channels={"1", "2", "3"}
    )
    details = None
    noted = []
    for _ in range(WATCH_REWARD_UNREAD_RETRIES + 2):
        twitch.watch_reward_pending_starts = set()
        evaluate(monkeypatch, twitch, [listing()], channels=("1", "2", "3"))
        noted.append(len(twitch.watch_reward_pending_starts))
        details = twitch.watch_reward_campaigns["quest-1"]["_watch_reward"]
        details["refresh_attempted_at"] -= 3600

    assert noted == [1] * WATCH_REWARD_UNREAD_RETRIES + [0, 0]
    # The ordinary refresh still reads it.
    assert len(listing_calls) > 2 * WATCH_REWARD_UNREAD_RETRIES


def test_first_read_with_no_channel_live_is_left_to_the_ordinary_refresh(
    monkeypatch,
):
    twitch, _, listing_calls = evaluation_twitch(watch_group(progress(minutes=5)))
    twitch.watch_reward_pending_starts = set()

    assert evaluate(monkeypatch, twitch, [listing()], channels=())[0] == {}

    assert listing_calls == []
    assert twitch.watch_reward_pending_starts == set()


def test_read_for_an_opened_window_is_retried_when_no_channel_answers(monkeypatch):
    twitch, _, _ = evaluation_twitch(
        watch_group(progress(minutes=5, grants=1, window=open_window())),
        silent_channels=("9",),
    )
    twitch._Twitch__remember_watch_reward_campaign(
        convert(
            watch_group(progress(status="CLAIMABLE", minutes=60, window=open_window()))
        )
    )
    [drop] = twitch.watch_reward_campaigns["quest-1"]["timeBasedDrops"]
    # The window after the claimed repeat has opened, and its opening was
    # acted on.
    drop["_reward_group"]["next_start"] = stamp(NOW - timedelta(seconds=30))
    twitch.watch_reward_pending_starts = set()

    assert evaluate(monkeypatch, twitch, [listing()], channels=("9",))[0] == {}

    # Looked for again when the next read is due, not at the ordinary
    # refresh hours later.
    [retry_at] = twitch.watch_reward_pending_starts
    assert (retry_at - utc_now()).total_seconds() == pytest.approx(
        WATCH_REWARD_PROGRESS_REFRESH_SECONDS, abs=5
    )

    # A read that is not due yet adds no second retry.
    evaluate(monkeypatch, twitch, [listing()], channels=("9",))
    assert twitch.watch_reward_pending_starts == {retry_at}


def test_repeat_whose_wait_ended_is_looked_for_again_when_nobody_is_live(
    monkeypatch,
):
    # Earned for this window and waiting for the next: the wait is the
    # drop's own start. When it comes, no channel is live in the category.
    stop_the_clocks_at_now(monkeypatch)
    twitch, _, listing_calls = evaluation_twitch(watch_group(progress(grants=1)))
    twitch._Twitch__remember_watch_reward_campaign(
        convert(
            watch_group(progress(grants=1, next_at=stamp(NOW + timedelta(minutes=5))))
        )
    )
    stored = twitch.watch_reward_campaigns["quest-1"]
    [drop] = stored["timeBasedDrops"]
    assert drop["startAt"] == stamp(NOW + timedelta(minutes=5))
    drop["startAt"] = stamp(NOW - timedelta(seconds=30))
    stored["_watch_reward"]["read_at"] -= 600
    twitch.watch_reward_pending_starts = set()

    evaluate(monkeypatch, twitch, [listing()], channels=())

    [retry_at] = twitch.watch_reward_pending_starts
    assert (retry_at - NOW).total_seconds() == pytest.approx(
        WATCH_REWARD_PROGRESS_REFRESH_SECONDS, abs=5
    )
    assert listing_calls == []


def window_ending_in(minutes):
    return {
        "startedAt": stamp(NOW - timedelta(hours=23)),
        "expiresAt": stamp(NOW + timedelta(minutes=minutes)),
    }


def record_whose_window_just_closed(twitch, monkeypatch):
    """Store a repeat one minute short with two minutes of its window left,
    then let the window close: the record is three minutes old.

    The clocks stay at NOW (see stop_the_clocks_at_now), so the window
    cannot close in real time before the record is stored."""
    stop_the_clocks_at_now(monkeypatch)
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=59, window=window_ending_in(2))))
    )
    stored = twitch.watch_reward_campaigns["quest-1"]
    [drop] = stored["timeBasedDrops"]
    assert drop["endAt"] == stamp(NOW + timedelta(minutes=2))
    drop["endAt"] = stamp(NOW - timedelta(minutes=1))
    stored["_watch_reward"]["read_at"] -= 180
    twitch.watch_reward_pending_starts = set()


def test_repeat_whose_window_closed_unfinished_is_read_again(monkeypatch):
    # The record is recent, but all it knows is a window that is over. The
    # repeat starts over in the next one.
    twitch, _, listing_calls = evaluation_twitch(watch_group(progress(minutes=0)))
    record_whose_window_just_closed(twitch, monkeypatch)

    assert set(evaluate(monkeypatch, twitch, [listing()])[0]) == {"example-game"}
    assert listing_calls == ["4242"]


def test_repeat_whose_window_closed_is_looked_for_again_when_nobody_is_live(
    monkeypatch,
):
    twitch, _, _ = evaluation_twitch(watch_group(progress(minutes=0)))
    record_whose_window_just_closed(twitch, monkeypatch)

    assert evaluate(monkeypatch, twitch, [listing()], channels=())[0] == {}

    [retry_at] = twitch.watch_reward_pending_starts
    assert (retry_at - NOW).total_seconds() == pytest.approx(
        WATCH_REWARD_PROGRESS_REFRESH_SECONDS, abs=5
    )


def test_stored_claim_is_sent_with_its_id_although_another_thread_took_it(
    monkeypatch,
):
    # Another claimer's accepted claim takes the claim ID out of the shared
    # record between this one's check and its reading of the drop.
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)
    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )
    stored = twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(status="CLAIMABLE", minutes=60, grants=1)))
    )
    [stored_drop] = stored["timeBasedDrops"]

    def drop_built_as_the_id_is_taken(drop_dict):
        stored_drop["self"]["dropInstanceID"] = None
        return Drop(drop_dict)

    monkeypatch.setattr(twitch_module, "Drop", drop_built_as_the_id_is_taken)

    twitch._Twitch__claim_waiting_watch_rewards_by_deadline()

    assert gql.claims == ["viewer-1#quest-1#group-watch"]


def test_campaign_ending_is_not_a_window_opening():
    twitch = bare_twitch()
    campaign = convert(watch_group(progress(minutes=5)))
    campaign["endAt"] = stamp(NOW - timedelta(minutes=1))
    for drop in campaign["timeBasedDrops"]:
        drop["endAt"] = campaign["endAt"]
    stored = twitch._Twitch__remember_watch_reward_campaign(campaign)
    stored["_watch_reward"]["read_at"] -= 180

    assert twitch._Twitch__watch_reward_windows_opened(stored) == []


def drops_listing_twitch(progress_query):
    """Twitch whose channel progress query is `progress_query` and whose
    drops listing, asked in its place, names one Drop campaign."""
    drop_campaign = {"id": "drop-campaign", "name": "Some Drops"}
    gql = SimpleNamespace(
        get_available_drops=lambda channel_id: SimpleNamespace(
            campaigns=[drop_campaign], campaigns_available=True
        )
    )
    if progress_query is not None:
        gql.get_channel_drop_campaigns_progress = progress_query
    twitch = bare_twitch(gql)
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=5)))
    )
    return twitch


def failing_progress_query(channel_id):
    raise RetryError("DropChannelCampaignsProgress", [])


def null_progress_query(channel_id):
    return SimpleNamespace(campaigns=[], campaigns_available=False)


@pytest.mark.parametrize(
    "progress_query", [failing_progress_query, null_progress_query]
)
def test_drops_listing_asked_instead_still_counts_the_stored_reward_campaign(
    progress_query,
):
    # The listing has the channel's Drop campaigns only. Without the stored
    # campaign the channel would read as not running the quest for as long
    # as the progress query fails.
    twitch = drops_listing_twitch(progress_query)

    campaigns, available, answered = twitch._Twitch__get_campaigns_from_channel_id("1")

    assert [campaign["id"] for campaign in campaigns] == ["drop-campaign", "quest-1"]
    assert campaigns[1] is twitch.watch_reward_campaigns["quest-1"]
    assert (available, answered) == (True, True)


def test_drops_listing_while_the_progress_query_is_retired_counts_it_too():
    twitch = drops_listing_twitch(
        lambda channel_id: pytest.fail("not asked while it is retired")
    )
    twitch.channel_progress_query_retired_until = time.time() + 600

    campaigns, _, _ = twitch._Twitch__get_campaigns_from_channel_id("1")

    assert [campaign["id"] for campaign in campaigns] == ["drop-campaign", "quest-1"]


def test_drops_listing_leaves_out_a_stored_reward_campaign_that_is_over():
    twitch = drops_listing_twitch(failing_progress_query)
    twitch.watch_reward_campaigns["quest-1"]["endAt"] = "2020-02-01T00:00:00Z"

    campaigns, _, _ = twitch._Twitch__get_campaigns_from_channel_id("1")

    assert [campaign["id"] for campaign in campaigns] == ["drop-campaign"]


def test_start_the_record_was_read_after_is_not_an_opening(monkeypatch):
    # The campaign's own start, long past, or a window the last listing
    # already reported open: an empty category is left to the ordinary
    # refresh, as for any campaign.
    twitch, _, _ = evaluation_twitch(watch_group(progress(minutes=5)))
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=5)))
    )
    stored = twitch.watch_reward_campaigns["quest-1"]
    stored["_watch_reward"]["read_at"] -= 2 * WATCH_REWARD_PROGRESS_REFRESH_SECONDS
    twitch.watch_reward_pending_starts = set()

    evaluate(monkeypatch, twitch, [listing()], channels=())

    assert twitch.watch_reward_pending_starts == set()


def other_campaign(group_self):
    """A second reward campaign, converted."""
    group = watch_group(group_self)
    group["id"] = "group-two"
    return campaign_from_reward_groups(
        reward_campaign(group) | {"id": "quest-2"}, now=NOW
    )


def test_claim_thread_also_claims_what_was_listed_while_it_was_busy(monkeypatch):
    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )
    claimable = progress(status="CLAIMABLE", minutes=60, window=open_window())
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)
    accept = gql.claim_drop_rewards

    def claim_while_another_is_listed(instance_id):
        if not gql.claims:
            # Another thread's listing: the claim thread is busy, so no
            # second one is started for it.
            twitch._Twitch__store_listed_watch_rewards([other_campaign(claimable)])
            assert len(InlineThread.started) == 1
        return accept(instance_id)

    gql.claim_drop_rewards = claim_while_another_is_listed

    twitch._Twitch__store_listed_watch_rewards([convert(watch_group(claimable))])

    assert gql.claims == [
        "viewer-1#quest-1#group-watch",
        "viewer-1#quest-2#group-two",
    ]
    # Done: the next claimable listing starts a thread again.
    assert twitch.watch_reward_claim_thread is None


def test_claim_thread_claims_every_stored_campaign(monkeypatch):
    # Two claimable campaigns in one listing: the thread started for the
    # first is still running when the second is stored.
    monkeypatch.setattr(twitch_module, "Thread", HeldThread)
    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )
    claimable = progress(status="CLAIMABLE", minutes=60, window=open_window())
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)

    twitch._Twitch__store_listed_watch_rewards(
        [convert(watch_group(claimable)), other_campaign(claimable)]
    )
    [thread] = InlineThread.started
    thread.target()

    assert gql.claims == [
        "viewer-1#quest-1#group-watch",
        "viewer-1#quest-2#group-two",
    ]


def test_claim_thread_sends_no_further_claim_once_the_miner_is_stopping(
    monkeypatch,
):
    # Shutdown waits for this thread; what is left is claimed next run.
    monkeypatch.setattr(twitch_module, "Thread", HeldThread)
    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )
    claimable = progress(status="CLAIMABLE", minutes=60, window=open_window())
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)
    accept = gql.claim_drop_rewards

    def claim_as_the_miner_stops(instance_id):
        twitch.running = False
        # Another listing asks for claims meanwhile.
        twitch.watch_reward_claim_requested = True
        return accept(instance_id)

    gql.claim_drop_rewards = claim_as_the_miner_stops
    twitch._Twitch__store_listed_watch_rewards(
        [convert(watch_group(claimable)), other_campaign(claimable)]
    )
    [thread] = InlineThread.started
    thread.target()

    assert gql.claims == ["viewer-1#quest-1#group-watch"]
    assert twitch.watch_reward_claim_thread is None


def test_claim_thread_sends_no_further_claim_once_the_claim_workers_are_stopped(
    monkeypatch,
):
    # As above, stopped by stop_drop_claim_workers() alone with `running`
    # still True (#569).
    monkeypatch.setattr(twitch_module, "Thread", HeldThread)
    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )
    claimable = progress(status="CLAIMABLE", minutes=60, window=open_window())
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)
    twitch.running = True
    accept = gql.claim_drop_rewards

    def claim_as_the_workers_stop(instance_id):
        twitch.stop_drop_claim_workers()
        # Another listing asks for claims meanwhile.
        twitch.watch_reward_claim_requested = True
        return accept(instance_id)

    gql.claim_drop_rewards = claim_as_the_workers_stop
    twitch._Twitch__store_listed_watch_rewards(
        [convert(watch_group(claimable)), other_campaign(claimable)]
    )
    [thread] = InlineThread.started
    thread.target()

    assert twitch.running is True
    assert gql.claims == ["viewer-1#quest-1#group-watch"]
    assert twitch.watch_reward_claim_thread is None
    # The pass ends there, as on a stop through `running`: the other
    # campaign's claim is neither tried nor noted to send again.
    assert claim_retries(twitch) == {}


def test_no_further_group_of_a_campaign_is_claimed_once_the_miner_is_stopping(
    monkeypatch,
):
    # Two groups of one campaign wait to be claimed. Shutdown waits for the
    # claim being sent, not for one started after it.
    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)
    accept = gql.claim_drop_rewards

    def claim_as_the_miner_stops(instance_id):
        twitch.running = False
        return accept(instance_id)

    gql.claim_drop_rewards = claim_as_the_miner_stops
    claimable = progress(status="CLAIMABLE", minutes=60)

    twitch._Twitch__store_listed_watch_rewards(
        [convert(*two_category_groups(claimable, claimable))]
    )

    assert gql.claims == ["viewer-1#quest-1#group-watch"]


def test_slow_thread_does_not_publish_its_older_record_to_the_progress_cache(
    monkeypatch,
):
    # Thread A stores its listing and is overtaken, before it updates the
    # cache, by thread B storing and publishing a newer one.
    twitch = bare_twitch()
    twitch._Twitch__cache_drop_inventory_progress({})
    publish = Twitch._Twitch__publish_watch_reward_progress
    overtaken = []

    def publish_after_being_overtaken(self, record):
        if not overtaken:
            overtaken.append(True)
            twitch._Twitch__remember_watch_reward_campaign(
                convert(watch_group(progress(minutes=22, window=open_window())))
            )
        return publish(self, record)

    monkeypatch.setattr(
        Twitch,
        "_Twitch__publish_watch_reward_progress",
        publish_after_being_overtaken,
    )

    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=12, window=open_window())))
    )

    [row] = twitch.drop_inventory_progress["example-game"]
    assert row[4] == 22


def test_sync_claims_a_reward_group_under_the_category_it_is_filed_in(monkeypatch):
    # The local campaign is named for its first category; the group that
    # the sync finds claimable counts only in the second.
    claims = []
    twitch = bare_twitch()
    monkeypatch.setattr(
        Twitch, "_Twitch__get_inventory", lambda self: {"dropCampaignsInProgress": []}
    )
    monkeypatch.setattr(
        Twitch, "_Twitch__save_drop_snapshot_from_dict", lambda self, *a, **k: None
    )
    monkeypatch.setattr(
        Twitch,
        "claim_drop",
        lambda self, drop, **kwargs: claims.append(
            (drop.id, kwargs.get("category_name_override"))
        )
        or True,
    )
    stored = twitch._Twitch__remember_watch_reward_campaign(
        convert(
            *two_category_groups(
                progress(minutes=5, window=open_window()),
                progress(status="CLAIMABLE", minutes=60, window=open_window()),
            )
        )
    )
    campaign = Campaign(copy.deepcopy(stored))
    assert campaign.game["displayName"] == "Example Game"

    twitch._Twitch__sync_campaigns([campaign])

    assert claims == [("group-other#0", "Other Game")]


def test_window_that_starts_over_is_reported_from_its_own_minutes():
    # The window closed at 40 of 60 minutes: no repeat granted, so the next
    # one counts from zero under the same drop ID. Progress is only saved
    # when it rises.
    twitch = bare_twitch()
    twitch.drop_progress_last_saved = {
        "group-watch#0": 40,
        "group-watch#0|art|Daily Chest|Launch Celebration|Example Game|Chest|": 40,
        "group-watch#01|unrelated": 7,
        "other-drop": 30,
    }
    twitch.drop_status_last_saved = {
        "group-watch#0|art|Daily Chest|Launch Celebration|Example Game|Chest|": (
            "in_progress"
        )
    }
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=40, window=open_window())))
    )
    assert len(twitch.drop_progress_last_saved) == 4

    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=5, window=open_window())))
    )

    assert twitch.drop_progress_last_saved == {
        "group-watch#01|unrelated": 7,
        "other-drop": 30,
    }
    assert twitch.drop_status_last_saved == {}


def snapshot_twitch():
    twitch = bare_twitch()
    twitch.drop_progress_last_saved = {}
    twitch.drop_status_last_saved = {}
    return twitch


def test_snapshot_from_before_a_window_started_over_is_not_saved():
    # The sync copied the record at 40 minutes; a listing then reported the
    # window started over. Saved now, the copy's 40 minutes would keep the
    # new window's out of the report until they passed them.
    twitch = snapshot_twitch()
    key = "group-watch#0|art|Daily Chest|Launch Celebration|Example Game|Chest|"
    for minutes in (40, 5):
        twitch._Twitch__remember_watch_reward_campaign(
            convert(watch_group(progress(minutes=minutes, window=open_window())))
        )
    written = []

    def save(minutes):
        return twitch._Twitch__save_drop_snapshot_if_new(
            key, minutes, "in_progress", lambda: written.append(minutes)
        )

    assert save(40) is False
    assert twitch.drop_progress_last_saved == {}
    assert save(5) is True
    assert save(5) is False
    assert twitch.drop_progress_last_saved == {key: 5}
    assert written == [5]

    # The minute watcher's copy likewise.
    def save_watched(minutes):
        drop = SimpleNamespace(id="group-watch#0", current_minutes_watched=minutes)
        return twitch._Twitch__save_watched_drop_progress_if_new(
            drop, lambda: written.append(("watched", minutes))
        )

    assert save_watched(40) is None
    assert save_watched(5) == -1
    assert save_watched(5) is None
    assert written == [5, ("watched", 5)]

    # A drop that is no reward campaign's is saved as ever.
    assert twitch._Twitch__save_drop_snapshot_if_new(
        "other-drop|art", 40, "in_progress", lambda: None
    )


def test_failed_snapshot_of_the_window_before_does_not_replace_the_new_one():
    # The sync copied the record at 5 minutes. Listings since took the
    # window to 40, saw it start over, and have the new one at 6. Looked at
    # now, the copy's deadline has passed: "failed", with fewer minutes than
    # the record, which the check for an older window's minutes lets by.
    twitch = snapshot_twitch()
    for minutes in (5, 40, 6):
        twitch._Twitch__remember_watch_reward_campaign(
            convert(watch_group(progress(minutes=minutes, window=open_window())))
        )

    def save(minutes, status):
        return twitch._Twitch__save_drop_snapshot_if_new(
            "group-watch#0|art", minutes, status, lambda: None
        )

    assert save(6, "in_progress") is True
    assert save(5, "failed") is False
    assert twitch.drop_status_last_saved == {"group-watch#0|art": "in_progress"}

    # The record's own deadline passed with nothing newer listed: failed.
    [drop] = twitch.watch_reward_campaigns["quest-1"]["timeBasedDrops"]
    drop["endAt"] = stamp(utc_now() - timedelta(minutes=1))
    assert save(6, "failed") is True


def test_copy_from_before_a_window_started_over_stays_out_over_later_listings():
    twitch = snapshot_twitch()
    for minutes in (40, 5, 6, 7):
        twitch._Twitch__remember_watch_reward_campaign(
            convert(watch_group(progress(minutes=minutes, window=open_window())))
        )

    def save(minutes):
        return twitch._Twitch__save_drop_snapshot_if_new(
            "group-watch#0|art", minutes, "in_progress", lambda: None
        )

    assert save(40) is False
    assert save(7) is True


def test_minutes_ahead_of_the_stored_record_are_progress_not_an_older_copy():
    # The minute watcher can learn of minutes before the next listing does.
    # Only a window that just started over makes more minutes than the
    # record has a sign of an older copy.
    twitch = snapshot_twitch()
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=30, window=open_window())))
    )
    watched = SimpleNamespace(id="group-watch#0", current_minutes_watched=35)

    assert twitch._Twitch__save_watched_drop_progress_if_new(watched, lambda: None) == (
        -1
    )
    assert twitch._Twitch__save_drop_snapshot_if_new(
        "group-watch#0|art", 36, "in_progress", lambda: None
    )


def test_minutes_ahead_of_the_record_count_again_some_time_after_a_restart():
    twitch = snapshot_twitch()
    for minutes in (40, 5):
        twitch._Twitch__remember_watch_reward_campaign(
            convert(watch_group(progress(minutes=minutes, window=open_window())))
        )
    details = twitch.watch_reward_campaigns["quest-1"]["_watch_reward"]
    details["restarted_at"] = {
        "group-watch#0": time.time() - WATCH_REWARD_STALE_COPY_SECONDS - 1
    }

    assert twitch._Twitch__save_drop_snapshot_if_new(
        "group-watch#0|art", 9, "in_progress", lambda: None
    )
    # And the mark is not carried into the next record.
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=6, window=open_window())))
    )
    details = twitch.watch_reward_campaigns["quest-1"]["_watch_reward"]
    assert details["restarted_at"] == {}


def test_stored_record_is_never_grown_in_place(monkeypatch):
    # Other threads deep-copy the record without a lock. A key or a set
    # member added meanwhile fails the copy ("changed size during
    # iteration"), so later writes only replace values that were there.
    twitch, _, _ = evaluation_twitch(
        watch_group(progress(minutes=12)), silent_channels={"1", "2"}
    )
    stored = twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=12)))
    )
    details = stored["_watch_reward"]
    keys = set(details)
    unanswered = details["refresh_channels_unanswered"]
    assert isinstance(unanswered, frozenset)

    # A read that asks channels, records them as unanswered, moves the
    # category offset on and re-checks the categories.
    details["read_at"] -= 3601
    evaluate(monkeypatch, twitch, [listing()], channels=("1", "2"))

    assert twitch.watch_reward_campaigns["quest-1"] is stored
    assert set(details) == keys
    assert details["refresh_channels_unanswered"] == {"1", "2"}
    assert unanswered == frozenset()
    assert details["categories_checked_at"] and details["refresh_attempted_at"]


def test_record_never_read_is_not_grown_in_place_by_a_read_no_channel_answers(
    monkeypatch,
):
    # The same for the count of the reads made early for it.
    twitch, _, _ = evaluation_twitch(
        watch_group(progress(minutes=5)), silent_channels={"1", "2", "3"}
    )
    evaluate(monkeypatch, twitch, [listing()], channels=())
    details = twitch.watch_reward_campaigns["quest-1"]["_watch_reward"]
    assert details["progress_known"] is False
    keys = set(details)

    details["refresh_attempted_at"] -= 3600
    evaluate(monkeypatch, twitch, [listing()], channels=("1", "2", "3"))

    assert twitch.watch_reward_campaigns["quest-1"]["_watch_reward"] is details
    assert details["unread_retries"] == 1
    assert set(details) == keys


def test_counted_repeat_of_a_pay_once_group_leaves_the_next_its_minutes_to_earn():
    # Twitch names neither a window nor when the group can be earned again,
    # and still shows the minutes of the repeat it counted.
    for status in ("IN_PROGRESS", "CLAIMABLE"):
        [drop] = convert(
            all_repeats_group(progress(status=status, minutes=60, grants=1))
        )["timeBasedDrops"]

        assert drop["id"] == "group-watch#1"
        assert drop["self"]["currentMinutesWatched"] == 0
        assert drop["self"]["isClaimed"] is False
        assert drop["_reward_group"]["claimable"] is False


def test_failed_snapshot_of_a_drop_since_earned_is_not_saved():
    # The reward also needed a subscription. The sync copied it with the
    # minutes in and the subscription unmet, and looks at its copy after
    # the deadline: "failed", with the minutes the earned record has.
    twitch = snapshot_twitch()
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(status="CLAIMED"), times=1))
    )

    assert not twitch._Twitch__save_drop_snapshot_if_new(
        "group-watch|art", 60, "failed", lambda: None
    )
    assert twitch._Twitch__save_drop_snapshot_if_new(
        "group-watch|art", 60, "captured", lambda: None
    )


def test_first_read_is_made_again_when_a_categorys_directory_name_is_not_had(
    monkeypatch,
):
    # The request for the name the directory goes by failed: no channel
    # could be asked, which is not the same as none being live.
    twitch, _, _ = evaluation_twitch(watch_group(progress(minutes=5)))
    evaluate(monkeypatch, twitch, [listing()], channels=())
    stored = twitch.watch_reward_campaigns["quest-1"]
    stored["_watch_reward"]["refresh_attempted_at"] -= 3600
    twitch.watch_reward_pending_starts = set()
    monkeypatch.setattr(
        Twitch, "_Twitch__get_game_directory_slug", lambda self, game_id: None
    )

    twitch._Twitch__refresh_watch_reward_progress(stored, {"example-game"})

    assert len(twitch.watch_reward_pending_starts) == 1


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="needs time.tzset")
def test_claims_keep_their_order_across_a_change_of_the_clocks(monkeypatch):
    # Twitch's moments are UTC. Read as local time, 02:50 falls in the hour
    # the clocks skip in Denver that night and lands after 03:10.
    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )
    claimable = progress(status="CLAIMABLE", minutes=60, window=open_window())
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)
    twitch._Twitch__remember_watch_reward_campaign(convert(watch_group(claimable)))
    twitch._Twitch__remember_watch_reward_campaign(other_campaign(claimable))
    twitch.watch_reward_campaigns["quest-1"]["endAt"] = "2027-03-14T03:10:00Z"
    twitch.watch_reward_campaigns["quest-2"]["endAt"] = "2027-03-14T02:50:00Z"
    monkeypatch.setattr(twitch_module, "utc_now", lambda: datetime(2027, 3, 14, 2, 0))
    try:
        with monkeypatch.context() as local_time:
            local_time.setenv("TZ", "America/Denver")
            time.tzset()
            claim_on_the_claim_thread(twitch)
    finally:
        time.tzset()

    assert gql.claims == [
        "viewer-1#quest-2#group-two",
        "viewer-1#quest-1#group-watch",
    ]


def test_snapshot_of_a_group_that_is_over_is_saved_with_the_minutes_it_got_to():
    # Nothing is watched for it any more, so no newer minutes are held back.
    twitch = snapshot_twitch()
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(status="EXPIRED")))
    )

    assert twitch._Twitch__save_drop_snapshot_if_new(
        "group-watch#0|art", 40, "failed", lambda: None
    )


@pytest.mark.parametrize(
    "group_self",
    [
        progress(status="CLAIMABLE", minutes=60, grants=1),
        progress(status="CLAIMED", grants=6),
    ],
)
def test_snapshot_from_before_a_reward_was_earned_is_not_saved(group_self):
    # The sync copied the record at 59 minutes; the reward was then listed
    # as earned and its claim reported. The copy would put it back to in
    # progress, for good if nothing reports the drop again.
    twitch = snapshot_twitch()
    twitch._Twitch__remember_watch_reward_campaign(convert(watch_group(group_self)))
    [drop] = twitch.watch_reward_campaigns["quest-1"]["timeBasedDrops"]
    key = f"{drop['id']}|art"

    def save(minutes, status):
        return twitch._Twitch__save_drop_snapshot_if_new(
            key, minutes, status, lambda: None
        )

    assert save(59, "in_progress") is False
    # The minute watcher reports in progress until its own copy of the drop
    # is told of the claim, with every minute in or not.
    for minutes in (59, 60):
        watched = SimpleNamespace(id=drop["id"], current_minutes_watched=minutes)
        assert (
            twitch._Twitch__save_watched_drop_progress_if_new(watched, lambda: None)
            is None
        )
    assert save(60, "captured") is True


def test_progress_snapshot_of_a_repeat_before_the_stored_one_is_not_saved():
    # The record has moved on to the next repeat: the one before is over,
    # claimed or lost, and its row is not put back to in progress.
    twitch = snapshot_twitch()
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=5, grants=2)))
    )

    def save(drop_id, status="in_progress"):
        return twitch._Twitch__save_drop_snapshot_if_new(
            f"{drop_id}|art", 59, status, lambda: None
        )

    assert save("group-watch#1") is False
    watched = SimpleNamespace(id="group-watch#0", current_minutes_watched=59)
    assert (
        twitch._Twitch__save_watched_drop_progress_if_new(watched, lambda: None) is None
    )
    # Nor to failed: a copy taken before the repeat was counted reads as
    # that once its window has closed.
    assert save("group-watch#1", "failed") is False
    # Its claim, reported late, still is; so is a drop of another group.
    assert save("group-watch#1", "captured") is True
    assert save("group-watch-two#1") is True
    assert save("group-watch#x") is True


def held_elsewhere(lock) -> bool:
    """Whether a thread other than this one holds `lock`: the report-order
    lock is reentrant, and RLock has no locked() before Python 3.14."""
    taken = []

    def take():
        if lock.acquire(blocking=False):
            lock.release()
            taken.append(True)

    thread = threading.Thread(target=take, daemon=True)
    thread.start()
    thread.join(timeout=5)
    assert not thread.is_alive()
    return not taken


def test_snapshot_is_written_in_order_without_the_lock_records_are_read_under():
    # Approved before a listing reports the window started over and written
    # after it, an older copy's minutes would replace the new window's in
    # the report: the write is made under the report-order lock, which a
    # listing takes too. Not under the lock the records are read under,
    # which a stalled write would keep from the claim thread.
    twitch = snapshot_twitch()
    records = twitch_module._watch_reward_lock(twitch)
    order = twitch_module._drop_report_order_lock(twitch)
    held = []
    drop = SimpleNamespace(id="drop-1", current_minutes_watched=3)

    def save():
        held.append((held_elsewhere(order), held_elsewhere(records)))

    assert twitch._Twitch__save_drop_snapshot_if_new(
        "drop-1|art", 3, "in_progress", save
    )
    assert twitch._Twitch__save_watched_drop_progress_if_new(drop, save) == (-1)
    assert held == [(True, False), (True, False)]
    assert (held_elsewhere(order), held_elsewhere(records)) == (False, False)

    # Nor is either lock left held by a write that fails. The snapshot stays
    # recorded as saved, as it did before the write moved out of the
    # watch-reward lock.
    def fail():
        raise OSError("disk full")

    drop.current_minutes_watched = 4
    with pytest.raises(OSError):
        twitch._Twitch__save_drop_snapshot_if_new("drop-1|art", 4, "in_progress", fail)
    # The minute watcher's progress save logs a failed write instead, so the
    # claim of a drop these minutes finished still goes ahead (#608 review
    # loop round 4).
    assert twitch._Twitch__save_watched_drop_progress_if_new(drop, fail) == 3
    assert (held_elsewhere(order), held_elsewhere(records)) == (False, False)


class StalledWrite:
    """A report row whose write does not return until the test lets it:
    started on a thread of its own with one of the two methods that save
    a row. `writing` is set once the write has begun."""

    def __init__(self, twitch, watcher, drop_id="other-drop", minutes=3):
        self.writing = threading.Event()
        self.finish = threading.Event()
        self.written = []
        if watcher:
            drop = SimpleNamespace(id=drop_id, current_minutes_watched=minutes)
            target = functools.partial(
                twitch._Twitch__save_watched_drop_progress_if_new, drop, self.save
            )
        else:
            target = functools.partial(
                twitch._Twitch__save_drop_snapshot_if_new,
                f"{drop_id}|art",
                minutes,
                "in_progress",
                self.save,
            )
        self.minutes = minutes
        self.thread = threading.Thread(target=target, daemon=True)

    def save(self):
        self.writing.set()
        self.finish.wait(timeout=30)
        self.written.append(self.minutes)

    def start(self):
        self.thread.start()
        assert self.writing.wait(timeout=5)

    def end(self):
        self.finish.set()
        self.thread.join(timeout=5)
        assert not self.thread.is_alive()


def own_locks(twitch):
    # Its own, not the ones every Twitch built without __init__ shares: a
    # thread a failed test leaves waiting would hold up the tests after it.
    twitch.watch_reward_lock = threading.Lock()
    # Reentrant, as Twitch.__init__ makes it: a row is decided and written
    # under it, and the write takes it again.
    twitch.drop_report_order_lock = threading.RLock()
    return twitch


@pytest.mark.parametrize("watcher", [False, True])
def test_stalled_report_write_does_not_keep_a_claim_from_being_sent_again(
    monkeypatch, watcher
):
    # Twitch refused the claim, and it is due again shortly before the
    # campaign ends; the window of a repeat has opened too. A row of the
    # report, of any drop, is being written to a disk that does not answer:
    # the main loop still sees both moments have come and starts the claim
    # thread, and the claim thread still sends the claim.
    twitch, gql = refused_claim_twitch(
        monkeypatch,
        convert(watch_group(progress(status="CLAIMABLE", minutes=60), times=1)),
    )
    own_locks(twitch)
    twitch.drop_progress_last_saved = {}
    twitch.drop_status_last_saved = {}
    assert claim_retries(twitch)
    assert twitch.watch_reward_claim_thread is None
    for campaign_id in twitch.watch_reward_claim_retries:
        twitch.watch_reward_claim_retries[campaign_id] = utc_now() - timedelta(
            seconds=1
        )
    twitch.watch_reward_pending_starts = {utc_now() - timedelta(seconds=1)}
    sent = threading.Event()

    def accept(instance_id):
        answer = gql.accept(instance_id)
        sent.set()
        return answer

    gql.claim_drop_rewards = accept
    started = []

    class RecordedThread(threading.Thread):
        def start(self):
            started.append(self)
            super().start()

    monkeypatch.setattr(twitch_module, "Thread", RecordedThread)
    seen = []
    claim_threads = []

    def main_loop_pass():
        # What the main loop calls while it waits between passes.
        seen.append(twitch.watch_reward_start_due())
        seen.append(twitch.take_opened_watch_reward_start())
        twitch.start_unattended_watch_reward_claims()
        # The claim thread it started; it may have ended already, now that
        # the accepted claim's rows are not written on it (#377).
        claim_threads.extend(
            thread for thread in started if thread.name != REPORT_WRITER
        )

    main_loop = threading.Thread(target=main_loop_pass, daemon=True)
    write = StalledWrite(twitch, watcher)
    write.start()
    try:
        main_loop.start()
        main_loop.join(timeout=5)
        claimed_meanwhile = sent.wait(timeout=5)
        still_writing = write.written == []
    finally:
        write.end()
    for thread in started:
        thread.join(timeout=5)
        assert not thread.is_alive()

    assert not main_loop.is_alive()
    assert seen == [True, True]
    assert len(claim_threads) == 1
    assert claimed_meanwhile and still_writing
    assert gql.claims == ["viewer-1#quest-1#group-watch"]
    assert twitch.watch_reward_claim_thread is None


class OrderLock:
    """The report-order lock, telling when a thread comes to wait for it
    while another holds it."""

    def __init__(self):
        self.lock = threading.Lock()
        self.waited_for = threading.Event()

    def __enter__(self):
        if not self.lock.acquire(blocking=False):
            self.waited_for.set()
            self.lock.acquire()

    def __exit__(self, *error):
        self.lock.release()

    def locked(self):
        return self.lock.locked()


def started_over_listing(twitch):
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=5, window=open_window())))
    )


def earned_listing(twitch):
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=5, grants=1, window=open_window())))
    )


def accepted_claim(twitch):
    twitch._Twitch__mark_drop_accepted(SimpleNamespace(id="group-watch#0"))


@pytest.mark.parametrize("watcher", [False, True])
@pytest.mark.parametrize(
    "change, minutes_after",
    [(started_over_listing, 5), (earned_listing, 5), (accepted_claim, 40)],
)
def test_row_decided_before_a_record_changed_is_written_before_it_does(
    watcher, change, minutes_after
):
    # The sync or the minute watcher has a copy of the record at 40 minutes
    # and is writing its row. A listing that finds the window started over
    # (or the reward earned), and a claim Twitch accepts, wait for the write:
    # they change what the row was decided on, and what follows from them in
    # the report must come after it.
    twitch = own_locks(snapshot_twitch())
    twitch.drop_report_order_lock = OrderLock()
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=40, window=open_window())))
    )
    [drop] = twitch.watch_reward_campaigns["quest-1"]["timeBasedDrops"]
    key = "group-watch#0" if watcher else "group-watch#0|art"
    write = StalledWrite(twitch, watcher, drop_id="group-watch#0", minutes=40)
    changed = threading.Thread(target=change, args=(twitch,), daemon=True)
    write.start()
    try:
        changed.start()
        waited = twitch.drop_report_order_lock.waited_for.wait(timeout=5)
        [unchanged] = twitch.watch_reward_campaigns["quest-1"]["timeBasedDrops"]
        saved_meanwhile = dict(twitch.drop_progress_last_saved)
        # What the claim thread and the main loop read is not held up.
        records_free = not twitch.watch_reward_lock.locked()
    finally:
        write.end()
    changed.join(timeout=5)

    assert not changed.is_alive()
    assert waited and records_free
    assert unchanged is drop and saved_meanwhile == {key: 40}
    assert write.written == [40]
    [stored] = twitch.watch_reward_campaigns["quest-1"]["timeBasedDrops"]
    assert stored["self"]["currentMinutesWatched"] == minutes_after
    if change is started_over_listing:
        # Forgotten after the write, so the new window's minutes are saved.
        assert twitch.drop_progress_last_saved == {}
        assert twitch._Twitch__save_drop_snapshot_if_new(
            "group-watch#0|art", 5, "in_progress", lambda: None
        )


class RecordedThreads:
    """Real threads for Twitch, recorded as they start: `started`."""

    def __init__(self, monkeypatch):
        self.started = []
        recorded = self

        class RecordedThread(threading.Thread):
            def start(self):
                recorded.started.append(self)
                super().start()

        monkeypatch.setattr(twitch_module, "Thread", RecordedThread)

    def names(self):
        return [thread.name for thread in self.started]

    def join(self):
        for thread in self.started:
            thread.join(timeout=5)
            assert not thread.is_alive()


def quest_claim_twitch(twitch, *campaigns):
    """The Twitch, with its own claim pass lock, the campaigns stored and a
    gql stub that accepts every claim (gql.claims)."""
    gql, _ = channel_listing()
    twitch.gql = gql
    twitch.watch_reward_claim_pass_lock = threading.RLock()
    for campaign in campaigns:
        twitch._Twitch__remember_watch_reward_campaign(campaign)
    return gql


def claimable_quest():
    return convert(watch_group(progress(status="CLAIMABLE", minutes=60), times=1))


def test_stalled_report_write_does_not_hold_up_the_next_waiting_claim(monkeypatch):
    # Two rewards wait to be claimed; the second campaign ends soon after
    # the first. A report row is being written to a disk that does not
    # answer. Twitch accepts the first claim: the second is still sent
    # before its end, without waiting for the write (#377).
    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )
    twitch = own_locks(snapshot_twitch())
    first = claimable_quest()
    first["endAt"] = stamp(NOW + timedelta(minutes=10))
    second = other_campaign(progress(status="CLAIMABLE", minutes=60))
    second["endAt"] = stamp(NOW + timedelta(minutes=20))
    gql = quest_claim_twitch(twitch, first, second)
    clock = SimpleNamespace(ahead=timedelta(0))
    monkeypatch.setattr(twitch_module, "utc_now", lambda: utc_now() + clock.ahead)
    threads = RecordedThreads(monkeypatch)
    claim_pass = threading.Thread(
        target=twitch._Twitch__claim_waiting_watch_rewards_by_deadline, daemon=True
    )
    write = StalledWrite(twitch, watcher=False)
    write.start()
    try:
        claim_pass.start()
        claim_pass.join(timeout=5)
        passed_meanwhile = not claim_pass.is_alive()
        still_writing = write.written == []
        # Past the second campaign's end.
        clock.ahead = timedelta(minutes=30)
    finally:
        write.end()
    claim_pass.join(timeout=5)
    assert twitch.join_drop_claim_workers(5) == []
    threads.join()

    assert not claim_pass.is_alive()
    assert gql.claims == [
        "viewer-1#quest-1#group-watch",
        "viewer-1#quest-2#group-two",
    ]
    assert passed_meanwhile and still_writing


def test_row_decided_before_a_quest_claim_was_accepted_is_written_before_its_row(
    monkeypatch, tmp_path
):
    # The sync decided the drop's row, waiting for its claim, and is writing
    # it to a disk that does not answer. The claim pass sends the claim and
    # Twitch accepts it: what the claim needs is done at once and the pass
    # ends, but the claim's own row is written after the sync's.
    twitch = own_locks(report_twitch(monkeypatch, tmp_path))
    gql = quest_claim_twitch(twitch, claimable_quest())
    [drop_dict] = twitch.watch_reward_campaigns["quest-1"]["timeBasedDrops"]
    saving = threading.Event()
    finish = threading.Event()
    written = []
    save_row = Twitch._Twitch__save_drop_claim_analytics

    def stalled_save_row(self, drop, *args, **kwargs):
        if threading.current_thread() is sync:
            saving.set()
            finish.wait(timeout=30)
        save_row(self, drop, *args, **kwargs)
        written.append(
            (
                "sync" if threading.current_thread() is sync else "claim",
                report_rows(self)[drop.id]["status"],
            )
        )

    monkeypatch.setattr(Twitch, "_Twitch__save_drop_claim_analytics", stalled_save_row)
    sync = threading.Thread(
        target=twitch._Twitch__save_drop_snapshot_from_dict,
        args=(copy.deepcopy(drop_dict),),
        kwargs={
            "campaign_name_override": "Launch Celebration",
            "category_name_override": "Example Game",
        },
        daemon=True,
    )
    threads = RecordedThreads(monkeypatch)
    sync.start()
    try:
        assert saving.wait(timeout=5)
        claim_pass = threading.Thread(
            target=twitch._Twitch__claim_waiting_watch_rewards_by_deadline,
            daemon=True,
        )
        claim_pass.start()
        claim_pass.join(timeout=5)
        passed_meanwhile = not claim_pass.is_alive()
        accepted = "group-watch" in twitch.accepted_drop_ids
        claim_id = drop_dict["self"]["dropInstanceID"]
        written_meanwhile = list(written)
    finally:
        finish.set()
    sync.join(timeout=5)
    assert not sync.is_alive()
    assert twitch.join_drop_claim_workers(5) == []
    threads.join()

    assert gql.claims == ["viewer-1#quest-1#group-watch"]
    assert passed_meanwhile and accepted and claim_id is None
    assert written_meanwhile == []
    assert threads.names() == [REPORT_WRITER]
    # The sync's row first, then the claim's, which is the one kept.
    assert written == [("sync", "captured"), ("claim", "captured")]
    for rows in (report_rows(twitch), report_rows(twitch, tmp_path)):
        assert rows["group-watch"]["status"] == "captured"
        assert "awaiting_claim" not in rows["group-watch"]


def blocked_report_writer(twitch, monkeypatch, *works):
    """Queue the works for the claim report writer, a real thread, while
    the report-order lock is held elsewhere, as by a row being written.
    Returns the Event that lets the lock go, and the threads started."""
    held = threading.Event()
    release = threading.Event()

    def hold():
        with twitch.drop_report_order_lock:
            held.set()
            release.wait(timeout=30)

    holder = threading.Thread(target=hold, daemon=True)
    holder.start()
    assert held.wait(timeout=5)
    threads = RecordedThreads(monkeypatch)
    for work in works:
        twitch._Twitch__defer_claim_report(work)
    assert threads.names() == [REPORT_WRITER]
    return release, threads


def test_claim_report_writer_writes_in_order_past_a_failure(monkeypatch):
    twitch = own_locks(snapshot_twitch())
    done = []

    def fail():
        done.append("failed")
        raise OSError("disk full")

    release, threads = blocked_report_writer(
        twitch,
        monkeypatch,
        lambda: done.append(1),
        fail,
        lambda: done.append(2),
    )
    assert done == []
    release.set()
    assert twitch.join_drop_claim_workers(5) == []
    threads.join()

    assert done == [1, "failed", 2]
    assert twitch.drop_claim_report_writing is False
    assert not twitch.drop_claim_reports


def test_claim_report_writer_stopped_by_a_base_exception_logs_what_is_left(
    caplog,
):
    # A BaseException ends the writer with rows still queued. A later
    # deferral would start a writer for them, but none comes once the miner
    # is stopping, so the writer says how many it left.
    twitch = own_locks(snapshot_twitch())
    done = []

    class Stop(BaseException):
        pass

    def stop():
        done.append("stopped")
        raise Stop()

    twitch.drop_claim_reports = deque([stop, lambda: done.append(1)])
    twitch.drop_claim_report_writing = True
    with caplog.at_level(logging.DEBUG, logger=twitch_module.__name__):
        with pytest.raises(Stop):
            twitch._Twitch__write_claim_reports()

    assert done == ["stopped"]
    assert twitch.drop_claim_report_writing is False
    assert len(twitch.drop_claim_reports) == 1
    assert [
        record.getMessage()
        for record in caplog.records
        if "still queued" in record.getMessage()
    ] == [
        "Drop claim report writer stopped with 1 accepted claim(s) still queued;"
        " their rows wait for the next accepted claim"
    ]


def test_shutdown_waits_for_the_claim_report_writer(monkeypatch):
    # A row is being written to a disk that does not answer: shutdown waits
    # for the accepted claims' rows as for the claim threads, and the writer
    # writes them though the miner is stopping.
    twitch = own_locks(snapshot_twitch())
    done = []
    release, threads = blocked_report_writer(
        twitch, monkeypatch, lambda: done.append(1), lambda: done.append(2)
    )

    assert twitch.join_drop_claim_workers(0.05) == [REPORT_WRITER]
    assert done == []
    release.set()
    assert twitch.join_drop_claim_workers(5) == []
    threads.join()
    assert done == [1, 2]

    # Once stopping, with no writer left, they are written at once.
    twitch._Twitch__defer_claim_report(lambda: done.append(3))
    assert done == [1, 2, 3]
    assert threads.names() == [REPORT_WRITER]


def test_quest_claim_accepted_as_the_miner_stops_writes_its_rows_before_returning(
    monkeypatch, tmp_path
):
    # The claim was sent before the miner stopped, and its answer came after:
    # no thread is started for its rows, which are written before the claim
    # pass ends.
    twitch = own_locks(report_twitch(monkeypatch, tmp_path))
    gql = quest_claim_twitch(twitch, claimable_quest())
    accept = gql.claim_drop_rewards

    def stop_then_accept(instance_id):
        twitch.stop_drop_claim_workers()
        return accept(instance_id)

    gql.claim_drop_rewards = stop_then_accept
    threads = RecordedThreads(monkeypatch)

    twitch._Twitch__claim_waiting_watch_rewards_by_deadline()

    assert gql.claims == ["viewer-1#quest-1#group-watch"]
    assert threads.started == []
    assert report_rows(twitch)["group-watch"]["status"] == "captured"
    assert report_rows(twitch, tmp_path)["group-watch"]["status"] == "captured"


def test_ordinary_claim_writes_its_rows_before_returning(monkeypatch, tmp_path):
    # Only the quest claim pass leaves the rows to the writer: a Drop's
    # claim, whose callers read the report next, writes them itself.
    twitch = own_locks(report_twitch(monkeypatch, tmp_path))
    gql = quest_claim_twitch(twitch, claimable_quest())
    [drop_dict] = twitch.watch_reward_campaigns["quest-1"]["timeBasedDrops"]
    drop = Drop(drop_dict)
    drop.update(dict(drop_dict["self"]))
    threads = RecordedThreads(monkeypatch)

    assert twitch.claim_drop(
        drop,
        campaign_name_override="Launch Celebration",
        category_name_override="Example Game",
        reward_group=True,
    )

    assert gql.claims == ["viewer-1#quest-1#group-watch"]
    assert threads.started == []
    assert report_rows(twitch)["group-watch"]["status"] == "captured"
    assert report_rows(twitch, tmp_path)["group-watch"]["status"] == "captured"


def category_retry_twitch(group_self, end_at=END_AT):
    twitch = bare_twitch()
    twitch.watch_reward_pending_starts = set()
    campaign = convert(watch_group(group_self))
    campaign["endAt"] = end_at
    twitch._Twitch__remember_watch_reward_campaign(campaign)
    twitch.watch_reward_pending_starts = set()
    return twitch


def test_failed_channel_lookup_of_a_category_with_a_repeat_to_watch_is_retried():
    twitch = category_retry_twitch(progress(minutes=5, window=open_window()))

    twitch.retry_failed_watch_reward_category({"example-game", None})

    [retry_at] = twitch.watch_reward_pending_starts
    wait = (retry_at - utc_now()).total_seconds()
    assert 0 < wait <= WATCH_REWARD_PROGRESS_REFRESH_SECONDS


@pytest.mark.parametrize(
    "group_self, slugs, end_at",
    [
        # Another category's lookup failed.
        (progress(minutes=5), {"other-game"}, END_AT),
        # Nothing to watch for: waiting to be claimed, earned, not open yet.
        (progress(status="CLAIMABLE", minutes=60, grants=6), {"example-game"}, END_AT),
        (progress(status="CLAIMED", grants=6), {"example-game"}, END_AT),
        (progress(grants=1, next_at="2098-01-01T00:00:00Z"), {"example-game"}, END_AT),
        # The campaign is over.
        (progress(minutes=5), {"example-game"}, "2020-02-01T00:00:00Z"),
    ],
)
def test_failed_channel_lookup_is_left_to_the_ordinary_refresh(
    group_self, slugs, end_at
):
    twitch = category_retry_twitch(group_self, end_at)

    twitch.retry_failed_watch_reward_category(slugs)

    assert twitch.watch_reward_pending_starts == set()


def test_failed_channel_lookup_of_a_quest_named_closed_is_not_retried():
    twitch = category_retry_twitch(progress(minutes=5, window=open_window()))
    name_closed(twitch)

    twitch.retry_failed_watch_reward_category({"example-game"})

    assert twitch.watch_reward_pending_starts == set()


def test_claim_answered_after_the_next_repeat_turned_claimable_is_not_its_claim(
    monkeypatch,
):
    # The answer to a claim is slow. Meanwhile the next repeat is listed in
    # progress and then claimable, with the count of the one claimed.
    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )
    claimable = watch_group(
        progress(status="CLAIMABLE", minutes=60, window=open_window())
    )
    gql, _ = channel_listing(claimable)
    twitch = bare_twitch(gql)
    accept = gql.claim_drop_rewards
    waiting_after_the_first = []

    def slow_claim(instance_id):
        if not gql.claims:
            for group_self in (progress(minutes=5, window=open_window()), None):
                twitch._Twitch__remember_watch_reward_campaign(
                    convert(watch_group(group_self) if group_self else claimable)
                )
        else:
            [drop] = twitch.watch_reward_campaigns["quest-1"]["timeBasedDrops"]
            waiting_after_the_first.append(
                (
                    drop["id"],
                    drop["self"]["dropInstanceID"],
                    set(twitch.accepted_drop_ids),
                )
            )
        return accept(instance_id)

    gql.claim_drop_rewards = slow_claim

    twitch._Twitch__get_campaigns_from_channel_id("1")

    # The repeat that turned claimable meanwhile kept its claim ID, and so
    # is claimed in its turn: the thread looks again after every claim.
    assert waiting_after_the_first == [
        ("group-watch#1", "viewer-1#quest-1#group-watch", {"group-watch#0"})
    ]
    assert gql.claims == ["viewer-1#quest-1#group-watch"] * 2
    assert twitch.accepted_drop_ids == {"group-watch#0", "group-watch#1"}


def test_claim_answered_after_the_same_repeat_was_listed_again_is_accepted(
    monkeypatch,
):
    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )
    claimable = watch_group(
        progress(status="CLAIMABLE", minutes=60, window=open_window())
    )
    gql, _ = channel_listing(claimable)
    twitch = bare_twitch(gql)
    accept = gql.claim_drop_rewards

    def slow_claim(instance_id):
        twitch._Twitch__remember_watch_reward_campaign(convert(claimable))
        return accept(instance_id)

    gql.claim_drop_rewards = slow_claim

    twitch._Twitch__get_campaigns_from_channel_id("1")
    twitch._Twitch__get_campaigns_from_channel_id("1")

    assert gql.claims == ["viewer-1#quest-1#group-watch"]
    assert "group-watch#0" in twitch.accepted_drop_ids


def test_claim_thread_leaves_a_campaign_that_is_over_alone(monkeypatch):
    # Its claim kept failing while it ran; sent again now, it would hold
    # the claim lock ahead of rewards that can still be had.
    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )
    claimable = progress(status="CLAIMABLE", minutes=60, window=open_window())
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)
    twitch._Twitch__remember_watch_reward_campaign(convert(watch_group(claimable)))
    twitch.watch_reward_campaigns["quest-1"]["endAt"] = "2020-06-01T00:00:00Z"

    twitch._Twitch__store_listed_watch_rewards([other_campaign(claimable)])

    assert gql.claims == ["viewer-1#quest-2#group-two"]


def test_claim_thread_sends_the_claim_with_the_least_time_left_first(monkeypatch):
    # The campaign stored first has days left and a claim Twitch keeps
    # refusing, which can take over a minute with its retries; the other
    # ends in under one.
    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )
    claimable = progress(status="CLAIMABLE", minutes=60, window=open_window())
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)
    twitch._Twitch__remember_watch_reward_campaign(convert(watch_group(claimable)))
    twitch._Twitch__remember_watch_reward_campaign(other_campaign(claimable))
    soon = datetime.now(timezone.utc) + timedelta(seconds=40)
    twitch.watch_reward_campaigns["quest-1"]["endAt"] = "2099-01-01T00:00:00Z"
    twitch.watch_reward_campaigns["quest-2"]["endAt"] = soon.strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )

    claim_on_the_claim_thread(twitch)

    assert gql.claims == [
        "viewer-1#quest-2#group-two",
        "viewer-1#quest-1#group-watch",
    ]


def test_listing_is_stored_whole_before_its_first_claim_is_sent(monkeypatch):
    # The thread starts with the first claimable campaign of the listing.
    # Started before the second was stored, it would send the first one's
    # claim ahead of the one that ends in under a minute.
    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )
    claimable = progress(status="CLAIMABLE", minutes=60, window=open_window())
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)
    lasting = convert(watch_group(claimable)) | {"endAt": "2099-01-01T00:00:00Z"}
    ending = other_campaign(claimable) | {
        "endAt": stamp(datetime.now(timezone.utc) + timedelta(seconds=40))
    }

    twitch._Twitch__store_listed_watch_rewards([lasting, ending])

    assert gql.claims == [
        "viewer-1#quest-2#group-two",
        "viewer-1#quest-1#group-watch",
    ]


def test_repeat_about_to_be_followed_is_claimed_before_the_campaigns_other_groups(
    monkeypatch,
):
    # Two groups of one campaign wait for their claim. The next repeat of
    # the second opens in under a minute; the first has until the end.
    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )
    claimable = progress(status="CLAIMABLE", minutes=60, window=open_window())
    second = watch_group(claimable) | {"id": "group-two", "name": "Weekly Chest"}
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(claimable), second)
    )
    stored = twitch.watch_reward_campaigns["quest-1"]
    stored["endAt"] = "2099-01-01T00:00:00Z"
    by_group = {drop["_reward_group"]["id"]: drop for drop in stored["timeBasedDrops"]}
    by_group["group-watch"]["_reward_group"]["next_start"] = None
    by_group["group-two"]["_reward_group"]["next_start"] = stamp(
        datetime.now(timezone.utc) + timedelta(seconds=40)
    )

    claim_on_the_claim_thread(twitch)

    assert gql.claims == [
        "viewer-1#quest-1#group-two",
        "viewer-1#quest-1#group-watch",
    ]


def two_waiting_groups_campaign(twitch, second_opens_again_in=None):
    """Store quest-1 with two groups waiting for their claim, lasting for
    years; the next repeat of the second opens in the seconds given."""
    claimable = progress(status="CLAIMABLE", minutes=60, window=open_window())
    second = watch_group(claimable) | {"id": "group-two", "name": "Weekly Chest"}
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(claimable), second)
    )
    stored = twitch.watch_reward_campaigns["quest-1"]
    stored["endAt"] = "2099-01-01T00:00:00Z"
    for drop in stored["timeBasedDrops"]:
        opens = drop["_reward_group"]["id"] == "group-two" and second_opens_again_in
        drop["_reward_group"]["next_start"] = (
            stamp(datetime.now(timezone.utc) + timedelta(seconds=opens))
            if opens
            else None
        )


def third_campaign(group_self, ends_in):
    group = watch_group(group_self) | {"id": "group-three"}
    return campaign_from_reward_groups(
        reward_campaign(group) | {"id": "quest-3"}, now=NOW
    ) | {"endAt": stamp(datetime.now(timezone.utc) + timedelta(seconds=ends_in))}


def test_claims_are_ordered_by_time_left_across_campaigns(monkeypatch):
    # One campaign has a repeat to claim within seconds and a reward good
    # for years; another campaign ends in half a minute. The long-lived
    # claim can take over a minute: it goes last, not with its campaign.
    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )
    claimable = progress(status="CLAIMABLE", minutes=60, window=open_window())
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)
    two_waiting_groups_campaign(twitch, second_opens_again_in=10)
    twitch._Twitch__remember_watch_reward_campaign(third_campaign(claimable, 30))

    claim_on_the_claim_thread(twitch)

    assert gql.claims == [
        "viewer-1#quest-1#group-two",
        "viewer-1#quest-3#group-three",
        "viewer-1#quest-1#group-watch",
    ]


def test_claim_in_a_campaign_named_as_closed_is_sent_after_the_others(monkeypatch):
    # Twitch may still accept it, or refuse it for over a minute: the
    # campaign that runs is not made to wait for that, with more time left.
    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )
    claimable = progress(status="CLAIMABLE", minutes=60, window=open_window())
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)
    twitch._Twitch__remember_watch_reward_campaign(third_campaign(claimable, 30))
    twitch._Twitch__remember_watch_reward_campaign(other_campaign(claimable))
    name_closed(twitch, "quest-3")

    claim_on_the_claim_thread(twitch)

    assert gql.claims == [
        "viewer-1#quest-2#group-two",
        "viewer-1#quest-3#group-three",
    ]


def test_reward_listed_during_a_claim_is_claimed_next_when_it_has_less_time(
    monkeypatch,
):
    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )
    claimable = progress(status="CLAIMABLE", minutes=60, window=open_window())
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)
    two_waiting_groups_campaign(twitch)
    accept = gql.claim_drop_rewards

    def claim_while_another_is_listed(instance_id):
        if not gql.claims:
            twitch._Twitch__store_listed_watch_rewards([third_campaign(claimable, 40)])
        return accept(instance_id)

    gql.claim_drop_rewards = claim_while_another_is_listed
    claim_on_the_claim_thread(twitch)

    assert gql.claims == [
        "viewer-1#quest-1#group-watch",
        "viewer-1#quest-3#group-three",
        "viewer-1#quest-1#group-two",
    ]


def test_refused_claim_is_sent_once_in_a_pass_of_the_claim_thread(monkeypatch):
    # It stays waiting after the try; the next reward is not held up by it.
    twitch, gql = refused_claim_twitch(
        monkeypatch,
        convert(watch_group(progress(status="CLAIMABLE", minutes=60), times=1)),
    )
    sent = []
    refuse = gql.claim_drop_rewards

    def count(instance_id):
        sent.append(instance_id)
        return refuse(instance_id)

    gql.claim_drop_rewards = count
    claim_on_the_claim_thread(twitch)

    assert len(sent) == 1


def test_campaign_a_listing_names_as_closed_is_not_evaluated_from_the_store(
    monkeypatch,
):
    # Stored while it ran, with an end date still ahead. Twitch then lists
    # it as disabled: that is not a listing that leaves it out.
    twitch, _, _ = evaluation_twitch(
        watch_group(progress(minutes=12, window=open_window()))
    )
    assert set(evaluate(monkeypatch, twitch, [listing()])[0]) == {"example-game"}

    deadlines, _ = evaluate(monkeypatch, twitch, [listing(status="DISABLED")])

    assert deadlines == {}


def test_campaign_named_as_closed_stays_out_when_the_next_listing_omits_it(
    monkeypatch,
):
    # Disabled in one listing and left out of the next: the stored record
    # still says it runs, and a channel may go on listing it.
    twitch, _, _ = evaluation_twitch(
        watch_group(progress(minutes=12, window=open_window()))
    )
    assert set(evaluate(monkeypatch, twitch, [listing()])[0]) == {"example-game"}
    assert evaluate(monkeypatch, twitch, [listing(status="DISABLED")])[0] == {}

    assert evaluate(monkeypatch, twitch, [])[0] == {}
    twitch._Twitch__get_campaigns_from_channel_id("4242")
    assert evaluate(monkeypatch, twitch, [])[0] == {}

    # Named as open again, it is kept through a listing that omits it.
    assert set(evaluate(monkeypatch, twitch, [listing()])[0]) == {"example-game"}
    assert set(evaluate(monkeypatch, twitch, [])[0]) == {"example-game"}


def test_record_is_not_grown_in_place_when_its_campaign_is_named_closed(
    monkeypatch,
):
    # Other threads deep-copy the record without a lock.
    twitch, _, _ = evaluation_twitch(
        watch_group(progress(minutes=12, window=open_window()))
    )
    evaluate(monkeypatch, twitch, [listing()])
    details = twitch.watch_reward_campaigns["quest-1"]["_watch_reward"]
    keys = set(details)

    evaluate(monkeypatch, twitch, [listing(status="DISABLED")])

    assert twitch.watch_reward_campaigns["quest-1"]["_watch_reward"] is details
    assert twitch._Twitch__quest_named_closed("quest-1")
    assert set(details) == keys


def sync_stored_reward_campaigns(monkeypatch, twitch):
    """Run the campaign sync over an entity for every stored campaign, with
    an inventory that lists nothing."""
    monkeypatch.setattr(
        Twitch, "_Twitch__get_inventory", lambda self: {"dropCampaignsInProgress": []}
    )
    monkeypatch.setattr(
        Twitch, "_Twitch__save_drop_snapshot_from_dict", lambda self, *a, **k: None
    )
    twitch._Twitch__sync_campaigns(
        [
            Campaign(copy.deepcopy(stored))
            for stored in twitch.watch_reward_campaigns.values()
        ]
    )


def test_sync_sends_the_claim_with_the_least_time_left_first(monkeypatch):
    # The sync goes through the campaigns as they are stored. Its claims do
    # not: the long-lived one can take over a minute.
    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )
    claimable = progress(status="CLAIMABLE", minutes=60, window=open_window())
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)
    two_waiting_groups_campaign(twitch, second_opens_again_in=10)
    twitch._Twitch__remember_watch_reward_campaign(third_campaign(claimable, 30))

    sync_stored_reward_campaigns(monkeypatch, twitch)

    assert gql.claims == [
        "viewer-1#quest-1#group-two",
        "viewer-1#quest-3#group-three",
        "viewer-1#quest-1#group-watch",
    ]


def test_sync_sends_a_refused_claim_once(monkeypatch):
    twitch, gql = refused_claim_twitch(
        monkeypatch,
        convert(watch_group(progress(status="CLAIMABLE", minutes=60), times=1)),
    )
    sent = []
    refuse = gql.claim_drop_rewards

    def count(instance_id):
        sent.append(instance_id)
        return refuse(instance_id)

    gql.claim_drop_rewards = count

    sync_stored_reward_campaigns(monkeypatch, twitch)

    assert len(sent) == 1


class TurnLock:
    """The claim pass lock, telling when another thread than the test's
    comes to wait for it."""

    def __init__(self, another_waits):
        self.lock = threading.RLock()
        self.another_waits = another_waits

    def __enter__(self):
        if threading.current_thread() is not threading.main_thread():
            self.another_waits.set()
        self.lock.acquire()

    def __exit__(self, *error):
        self.lock.release()


def test_claimer_that_waited_for_anothers_claim_chooses_when_its_turn_comes(
    monkeypatch,
):
    # The sync, say, comes to claim while the claim thread waits for the
    # answer to a slow claim, which Twitch then refuses. A reward ending in
    # half a minute was listed meanwhile: it goes before a second try of the
    # slow one.
    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )
    claimable = progress(status="CLAIMABLE", minutes=60, window=open_window())
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)
    twitch._Twitch__remember_watch_reward_campaign(convert(watch_group(claimable)))
    twitch.watch_reward_campaigns["quest-1"]["endAt"] = "2099-01-01T00:00:00Z"

    another_ready = threading.Event()
    turn = TurnLock(another_ready)
    monkeypatch.setattr(
        twitch_module, "_watch_reward_claim_pass_lock", lambda twitch: turn, False
    )
    choose = Twitch._Twitch__waiting_reward_claims_by_deadline

    def choose_and_tell(self, campaigns, tried=()):
        chosen = choose(self, campaigns, tried)
        if threading.current_thread() is not threading.main_thread():
            another_ready.set()
        return chosen

    monkeypatch.setattr(
        Twitch, "_Twitch__waiting_reward_claims_by_deadline", choose_and_tell
    )
    another = threading.Thread(
        target=twitch._Twitch__claim_waiting_watch_rewards_by_deadline, daemon=True
    )
    # This claimer leaves the reward listed meanwhile to the other.
    left_to_the_other = set()
    sent = []
    accept = gql.claim_drop_rewards

    def refuse_the_first(instance_id):
        sent.append(instance_id)
        if len(sent) > 1:
            return accept(instance_id)
        another.start()
        assert another_ready.wait(timeout=5)
        listed = twitch._Twitch__remember_watch_reward_campaign(
            third_campaign(claimable, 30)
        )
        left_to_the_other.add(
            twitch._Twitch__reward_claim_key(listed, listed["timeBasedDrops"][0])
        )
        return SimpleNamespace(status=None, errors=["service unavailable"])

    gql.claim_drop_rewards = refuse_the_first

    twitch._Twitch__claim_waiting_watch_rewards_by_deadline(left_to_the_other)
    another.join(timeout=5)

    assert not another.is_alive()
    assert sent == [
        "viewer-1#quest-1#group-watch",
        "viewer-1#quest-3#group-three",
        "viewer-1#quest-1#group-watch",
    ]


def test_evaluation_sends_the_claim_with_the_least_time_left_first(monkeypatch):
    # Evaluated in the order they are stored; the one stored last ends in
    # half a minute.
    twitch, _, _ = evaluation_twitch(
        watch_group(progress(minutes=12, window=open_window()))
    )
    evaluate(monkeypatch, twitch, [listing()])
    claimable = progress(status="CLAIMABLE", minutes=60, window=open_window())
    twitch._Twitch__remember_watch_reward_campaign(other_campaign(claimable))
    twitch._Twitch__remember_watch_reward_campaign(third_campaign(claimable, 30))
    twitch.watch_reward_campaigns["quest-2"]["endAt"] = "2099-01-01T00:00:00Z"
    assert twitch.gql.claims == []

    evaluate(monkeypatch, twitch, [listing()])

    assert twitch.gql.claims == [
        "viewer-1#quest-3#group-three",
        "viewer-1#quest-2#group-two",
    ]


def test_claim_thread_counts_the_next_repeat_as_the_end_of_a_waiting_one(
    monkeypatch,
):
    # A repeat may not be there to claim once the next has started, which
    # comes before the end of the campaign stored ahead of it.
    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )
    claimable = progress(status="CLAIMABLE", minutes=60, window=open_window())
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)
    twitch._Twitch__remember_watch_reward_campaign(convert(watch_group(claimable)))
    twitch._Twitch__remember_watch_reward_campaign(other_campaign(claimable))
    now = datetime.now(timezone.utc)
    for campaign_id, seconds in (("quest-1", 3600), ("quest-2", 7200)):
        twitch.watch_reward_campaigns[campaign_id]["endAt"] = (
            now + timedelta(seconds=seconds)
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
    [waiting] = twitch.watch_reward_campaigns["quest-2"]["timeBasedDrops"]
    waiting["_reward_group"]["next_start"] = (now + timedelta(seconds=40)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )

    claim_on_the_claim_thread(twitch)

    assert gql.claims == [
        "viewer-1#quest-2#group-two",
        "viewer-1#quest-1#group-watch",
    ]


def test_known_campaign_is_evaluated_when_a_listing_omits_its_requirements(
    monkeypatch,
):
    # The dashboard names it without watch requirements, and the source
    # that sends them failed this time. Seen as watch-earned before, it is
    # not a purchase-gated reward now.
    twitch, _, _ = evaluation_twitch(
        watch_group(progress(minutes=12, window=open_window()))
    )
    assert set(evaluate(monkeypatch, twitch, [listing()])[0]) == {"example-game"}
    bare = {
        key: value
        for key, value in listing().items()
        if key not in ("unlockRequirements", "isSitewide")
    }

    assert set(evaluate(monkeypatch, twitch, [bare])[0]) == {"example-game"}
    assert "quest-1" not in twitch.reward_campaign_ids


def test_window_opening_met_while_a_failed_read_backs_off_is_retried(monkeypatch):
    # The read failed minutes before the window opened. The refresh made
    # for the opening may not read again yet, and the opening is used up.
    twitch, _, listing_calls = evaluation_twitch(
        watch_group(progress(minutes=5, grants=1, window=open_window()))
    )
    twitch._Twitch__remember_watch_reward_campaign(
        convert(
            watch_group(progress(status="CLAIMABLE", minutes=60, window=open_window()))
        )
    )
    stored = twitch.watch_reward_campaigns["quest-1"]
    stored["timeBasedDrops"][0]["_reward_group"]["next_start"] = stamp(
        NOW - timedelta(seconds=30)
    )
    attempted_at = time.time() - 300
    stored["_watch_reward"]["refresh_attempted_at"] = attempted_at
    twitch.watch_reward_pending_starts = set()

    assert evaluate(monkeypatch, twitch, [listing()])[0] == {}
    assert listing_calls == []

    [retry_at] = twitch.watch_reward_pending_starts
    due_in = (retry_at - utc_now()).total_seconds()
    assert due_in == pytest.approx(WATCH_REWARD_PROGRESS_REFRESH_SECONDS - 300, abs=5)
    # Asked again before then, it is the same retry.
    evaluate(monkeypatch, twitch, [listing()])
    assert twitch.watch_reward_pending_starts == {retry_at}


def test_wildcard_channel_keeps_a_reward_campaign_the_catalog_does_not_list():
    # The external catalog lists another campaign for the game. A wildcard
    # channel is held to the catalog's campaign names, which never include
    # a reward campaign.
    gql, _ = channel_listing(
        watch_group(
            progress(minutes=12, window=open_window()), categories=[OTHER_CATEGORY]
        )
    )
    twitch = bare_twitch(gql)
    twitch.campaign_details_withheld_streak = 0
    twitch.twitchdrops_app_campaigns = {
        "other-game": [{"id": "gist-1", "name": "Catalog Campaign", "channels": []}]
    }
    streamer = category_streamer()
    streamer.from_category = False
    streamer.from_wildcard_category = True

    assert twitch._Twitch__get_campaign_ids_from_streamer(streamer) == ["quest-1"]


def test_group_that_pays_out_once_every_repeat_is_in_claims_only_then():
    # Twitch reports such a group CLAIMABLE after each repeat; its own
    # drops tray offers the claim once all of them are counted.
    def all_repeats_group(group_self):
        group = watch_group(group_self)
        group["progressCriteria"]["repeatableConfig"][
            "shouldCompleteAllRepeatsToEarn"
        ] = True
        return with_claim_instance_ids(convert(group), "viewer-1")["timeBasedDrops"][0]

    part_way = all_repeats_group(
        progress(status="CLAIMABLE", minutes=60, grants=2, window=open_window())
    )
    assert part_way["_reward_group"]["claimable"] is False
    assert part_way["self"]["dropInstanceID"] is None
    # This window's minutes are in; the next repeat starts when it closes.
    assert part_way["startAt"] == open_window()["expiresAt"]

    complete = all_repeats_group(
        progress(status="CLAIMABLE", minutes=60, grants=6, window=open_window())
    )
    assert complete["_reward_group"]["claimable"] is True
    assert complete["self"]["dropInstanceID"] == "viewer-1#quest-1#group-watch"


def test_stream_view_keeps_the_category_each_drop_is_reported_under():
    campaign = Campaign(
        convert(
            watch_group(
                progress(minutes=12, window=open_window()),
                categories=[CATEGORY, OTHER_CATEGORY],
            )
        )
    )

    view = campaign.in_reward_category(OTHER_CATEGORY)

    assert view.game["displayName"] == "Other Game"
    assert view.reward_drop_report_categories == {"group-watch#0": "Example Game"}


def test_category_added_to_a_campaign_nobody_lists_is_found(monkeypatch):
    # Stored with one category, which is not configured, so no channel is
    # ever listed for it. Twitch then adds the configured category.
    structure = reward_campaign(watch_group())
    twitch, lookups, listing_calls = evaluation_twitch(
        watch_group(
            progress(minutes=12, window=open_window()),
            categories=[CATEGORY, OTHER_CATEGORY],
        ),
        structure=structure,
    )
    assert (
        evaluate(monkeypatch, twitch, [listing()], requested=("other-game",))[0] == {}
    )
    assert len(lookups) == 1 and listing_calls == []

    structure["rewardGroups"][0]["progressCriteria"]["categories"].append(
        OTHER_CATEGORY
    )
    # Not asked again right away.
    evaluate(monkeypatch, twitch, [listing()], requested=("other-game",))
    assert len(lookups) == 1

    details = twitch.watch_reward_campaigns["quest-1"]["_watch_reward"]
    details["read_at"] -= 3601
    deadlines = evaluate(monkeypatch, twitch, [listing()], requested=("other-game",))[0]

    assert len(lookups) == 2
    assert listing_calls == ["4242"]
    assert set(deadlines) == {"other-game"}


def test_category_added_while_the_known_one_has_nobody_live_is_found(monkeypatch):
    # The configured category it was stored with has no live channel, so no
    # listing brings the campaign's categories up to date. Twitch adds a
    # second configured category.
    structure = reward_campaign(watch_group())
    twitch, lookups, _ = evaluation_twitch(
        watch_group(progress(minutes=12)), structure=structure
    )
    directory_calls = []

    def read():
        del directory_calls[:]
        evaluate(
            monkeypatch,
            twitch,
            [listing()],
            requested=("example-game", "other-game"),
            channels=(),
            directory_calls=directory_calls,
        )
        return [slug for slug, _ in directory_calls]

    assert read() == ["slug-777"]
    structure["rewardGroups"][0]["progressCriteria"]["categories"].append(
        OTHER_CATEGORY
    )
    details = twitch.watch_reward_campaigns["quest-1"]["_watch_reward"]
    details["read_at"] -= 3601
    details["refresh_attempted_at"] -= 3601

    assert sorted(read()) == ["slug-777", "slug-888"]
    assert len(lookups) == 2
    # Asked once an hour, not on every evaluation.
    read()
    assert len(lookups) == 2


def test_watch_group_that_also_asks_for_subscriptions_keeps_that_requirement():
    group = watch_group(progress(minutes=5))
    group["progressCriteria"]["requirements"]["subs"] = 2

    [drop] = convert(group)["timeBasedDrops"]

    assert drop["requiredSubs"] == 2
    assert drop_sub_requirement_unmet(drop) is True
    [plain] = convert(watch_group(progress(minutes=5)))["timeBasedDrops"]
    assert plain["requiredSubs"] == 0


def test_opened_window_is_acted_on_again_when_its_refresh_evaluated_nothing(
    monkeypatch,
):
    # The inventory did not load in the refresh made for the opening: no
    # campaign was evaluated, and the opening is used up.
    twitch, _, _ = evaluation_twitch(
        watch_group(progress(minutes=5, grants=1, window=open_window()))
    )
    twitch.retry_unevaluated_watch_reward_opening()
    assert not getattr(twitch, "watch_reward_pending_starts", None)

    twitch.watch_reward_pending_starts = {utc_now() - timedelta(seconds=10)}
    assert twitch.take_opened_watch_reward_start() is True
    twitch.retry_unevaluated_watch_reward_opening()

    [retry_at] = twitch.watch_reward_pending_starts
    assert (retry_at - utc_now()).total_seconds() == pytest.approx(
        WATCH_REWARD_PROGRESS_REFRESH_SECONDS, abs=5
    )

    # A refresh that evaluates the campaigns settles it: all that is left to
    # wait for is the close of the window the repeat is being watched in.
    twitch.watch_reward_pending_starts = set()
    evaluate(monkeypatch, twitch, [listing()])
    twitch.retry_unevaluated_watch_reward_opening()
    assert twitch.watch_reward_pending_starts == {NOW + timedelta(hours=23)}


def test_opened_window_is_acted_on_again_when_its_evaluation_fails_part_way(
    monkeypatch,
):
    twitch, _, _ = evaluation_twitch(
        watch_group(progress(minutes=5, grants=1, window=open_window()))
    )
    twitch.watch_reward_pending_starts = {utc_now() - timedelta(seconds=10)}
    assert twitch.take_opened_watch_reward_start() is True

    def broken(self, campaign, preferred_slugs=None):
        raise OSError("disk full")

    monkeypatch.setattr(Twitch, "_Twitch__refresh_watch_reward_progress", broken)
    with pytest.raises(OSError):
        evaluate(monkeypatch, twitch, [listing()])
    twitch.retry_unevaluated_watch_reward_opening()

    assert len(twitch.watch_reward_pending_starts) == 1


def test_opened_window_is_not_retried_for_categories_with_drops_off():
    # Nothing is ever evaluated for them, so there is nothing to wait for.
    twitch = bare_twitch()
    twitch.watch_reward_pending_starts = {utc_now() - timedelta(seconds=10)}
    assert twitch.take_opened_watch_reward_start() is True

    assert twitch.filter_categories_with_active_drops(
        ["Example Game"], drops_enabled=False
    ) == ["Example Game"]
    twitch.retry_unevaluated_watch_reward_opening()

    assert twitch.watch_reward_pending_starts == set()


def remembered_lines(caplog, *group_selves, times=6):
    """The INFO lines logged while a campaign's listings are stored one
    after another, each with the group in the next of `group_selves`."""
    twitch = bare_twitch()
    with caplog.at_level(logging.INFO, logger=twitch_module.__name__):
        for group_self in group_selves:
            twitch._Twitch__remember_watch_reward_campaign(
                convert(watch_group(group_self, times=times))
            )
    return [record for record in caplog.records if record.levelno == logging.INFO]


def test_minutes_passing_a_quarter_are_logged(caplog):
    # A reward group's minutes come from channel listings, so the progress
    # bar of a drop (printed on a quarter reached one minute at a time) says
    # nothing about it.
    records = remembered_lines(
        caplog,
        progress(minutes=12, window=open_window()),
        progress(minutes=16, window=open_window()),
    )

    assert [record.getMessage() for record in records] == [
        "Launch Celebration - Daily Chest (repeat 1 of 6): 16/60 minutes watched"
    ]
    # A line for the console and the log file, not for a notifier.
    assert records[0].skip_telegram is True


def test_first_minutes_are_logged(caplog):
    records = remembered_lines(
        caplog,
        progress(minutes=0, window=open_window()),
        progress(minutes=2, window=open_window()),
    )

    assert [record.getMessage() for record in records] == [
        "Launch Celebration - Daily Chest (repeat 1 of 6): 2/60 minutes watched"
    ]


@pytest.mark.parametrize(
    "before, after",
    [
        # The first listing has nothing to compare with.
        (14, 14),
        # More minutes within one quarter: a listing arrives every couple
        # of minutes, and a drop's progress is not reported that often.
        (16, 28),
    ],
)
def test_listing_within_the_same_quarter_logs_nothing(caplog, before, after):
    records = remembered_lines(
        caplog,
        progress(minutes=before, window=open_window()),
        progress(minutes=after, window=open_window()),
    )

    assert records == []


def test_repeat_twitch_counts_without_a_claim_is_logged_as_earned(caplog):
    # What Twitch reports for a group it counts by itself: the minutes in,
    # the count up, and no CLAIMABLE in between, so no claim line either.
    records = remembered_lines(
        caplog,
        progress(minutes=52, window=open_window()),
        progress(minutes=60, grants=1, window=open_window()),
    )

    assert [record.getMessage() for record in records] == [
        "Reward earned: Launch Celebration - Daily Chest (repeat 1 of 6)"
    ]
    assert records[0].event == Events.DROP_CLAIM
    assert getattr(records[0], "skip_telegram", False) is False


def test_single_reward_twitch_counts_without_a_claim_is_logged_as_earned(caplog):
    records = remembered_lines(
        caplog,
        progress(minutes=9),
        progress(status="CLAIMED", minutes=15, grants=1),
        times=1,
    )

    assert [record.getMessage() for record in records] == [
        "Reward earned: Launch Celebration - Daily Chest"
    ]


def test_claimed_repeat_is_not_logged_as_earned_again(caplog):
    # Its claim has a line of its own.
    records = remembered_lines(
        caplog,
        progress(status="CLAIMABLE", minutes=60, window=open_window()),
        progress(minutes=0, grants=1, window=open_window()),
    )

    assert records == []


def report_twitch(monkeypatch, tmp_path, analytics=True):
    """A Twitch that writes report rows, to tmp_path when analytics are on."""
    twitch = snapshot_twitch()
    twitch.analytics_mutex = twitch_module.RLock()
    twitch.drop_report_state = {}
    twitch.track_drop_item_art = True
    monkeypatch.setattr(twitch_module.Settings, "enable_analytics", analytics)
    monkeypatch.setattr(
        twitch_module.Settings, "analytics_path", str(tmp_path), raising=False
    )
    return twitch


def save_synced_rows(twitch):
    """Write the report rows the inventory sync writes for the stored
    campaign's drops."""
    for entry in twitch._Twitch__watch_reward_progress_entries():
        for drop_dict in entry["timeBasedDrops"]:
            twitch._Twitch__save_drop_snapshot_from_dict(
                drop_dict,
                campaign_name_override=entry["name"],
                category_name_override=entry["game"]["displayName"],
            )


def report_rows(twitch, tmp_path=None):
    """The report rows by drop ID: this session's, or the saved file's."""
    if tmp_path is None:
        rows = twitch.drop_report_state.values()
    else:
        rows = json.loads((tmp_path / "drops_by_category.json").read_text())["drops"]
    return {row["drop_id"]: row for row in rows}


def test_synced_row_of_a_repeat_is_named_for_the_repeat(monkeypatch, tmp_path):
    # Named for its reward ("Chest"), every repeat's row would read the same,
    # and differ from the name the minute watcher writes the same row under.
    twitch = report_twitch(monkeypatch, tmp_path)
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=20, window=open_window())))
    )

    save_synced_rows(twitch)

    row = report_rows(twitch, tmp_path)["group-watch#0"]
    assert row["item_name"] == "Daily Chest (repeat 1 of 6)"
    assert row["benefit"] == "Chest"
    assert (row["current_minutes_watched"], row["status"]) == (20, "in_progress")


def test_watcher_reports_a_window_that_started_over_by_its_own_deadline(
    monkeypatch, tmp_path
):
    # The campaign's entities were built during a window that then closed at
    # 40 of 60 minutes. The next one opened, under the same drop ID, before
    # they were built again: the sync gives them its minutes, and the minute
    # watcher reports from them.
    twitch = report_twitch(monkeypatch, tmp_path)
    monkeypatch.setattr(
        Twitch, "_Twitch__get_inventory", lambda self: {"dropCampaignsInProgress": []}
    )
    stored = twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=40, window=open_window())))
    )
    campaign = Campaign(copy.deepcopy(stored))
    [drop] = campaign.drops
    # The first window's deadline, since passed.
    drop.end_at = utc_now() - timedelta(minutes=5)

    def watch_a_minute():
        twitch._Twitch__sync_campaigns([campaign])
        return twitch._Twitch__save_watched_drop_progress_if_new(
            drop,
            lambda: twitch._Twitch__save_drop_progress_analytics(
                drop, campaign=campaign, streamer_username="streamer"
            ),
        )

    new_window = open_window()
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=3, window=new_window)))
    )
    assert watch_a_minute() is not None

    row = report_rows(twitch, tmp_path)["group-watch#0"]
    assert row["streamer"] == "streamer"
    assert row["current_minutes_watched"] == 3
    assert row["drop_end_at"] == new_window["expiresAt"]
    assert row["failed_to_achieve"] is False


def note_listing(twitch, campaign):
    """Have an account-wide listing, requested now, name the campaign."""
    twitch._Twitch__note_listing_word(
        next(twitch_module._WATCH_REWARD_REQUEST_ORDER), [campaign]
    )


def closed_quest_report(monkeypatch, tmp_path, *groups):
    """A report Twitch with the quest stored (by default, one repeat 20 of
    60 minutes in) and its synced rows written, in progress."""
    twitch = report_twitch(monkeypatch, tmp_path)
    twitch._Twitch__remember_watch_reward_campaign(
        convert(*(groups or [watch_group(progress(minutes=20, window=open_window()))]))
    )
    save_synced_rows(twitch)
    row = report_rows(twitch, tmp_path)["group-watch#0"]
    assert (row["status"], row["drop_end_at"]) == (
        "in_progress",
        open_window()["expiresAt"],
    )
    return twitch


def assert_failed_at_closure(row, earliest, latest):
    assert row["status"] == "failed"
    assert row["failed_to_achieve"] is True
    assert row["current_minutes_watched"] == 20
    assert stamp(earliest) <= row["drop_end_at"] <= stamp(latest)


# The closure time each closed listing gives: the end date it names, or when
# it named the quest as closed (None).
CLOSED_AT = [CLOSED_LISTINGS[0]["endsAt"], None]
START_AT_DT = datetime(2020, 1, 1)


@pytest.mark.parametrize(
    "closed,closed_at", list(zip(CLOSED_LISTINGS, CLOSED_AT)), ids=CLOSED_IDS
)
def test_row_of_a_quest_named_closed_is_reported_failed_at_its_closure(
    monkeypatch, tmp_path, closed, closed_at
):
    # The sync leaves a quest named closed out, so it would no longer end
    # the row it had written: closed early, the row's end date was still to
    # come, and the dashboard showed it as active, in progress, for good.
    twitch = closed_quest_report(monkeypatch, tmp_path)

    before = utc_now() - timedelta(seconds=1)
    note_listing(twitch, closed)
    after = utc_now()

    for row in (
        report_rows(twitch)["group-watch#0"],
        report_rows(twitch, tmp_path)["group-watch#0"],
    ):
        if closed_at is None:
            assert_failed_at_closure(row, before, after)
        else:
            assert_failed_at_closure(row, START_AT_DT, after)
            assert row["drop_end_at"] == closed_at


def test_captured_drop_of_a_quest_named_closed_stays_captured(monkeypatch, tmp_path):
    # One reward of the quest is in and waiting to be claimed, the other 20
    # minutes in when Twitch closes it.
    waiting = watch_group(
        progress(status="CLAIMABLE", minutes=60, window=open_window())
    ) | {"id": "group-two", "name": "Weekly Chest"}
    twitch = closed_quest_report(
        monkeypatch,
        tmp_path,
        watch_group(progress(minutes=20, window=open_window())),
        waiting,
    )
    captured = report_rows(twitch, tmp_path)["group-two#0"]
    assert captured["status"] == "captured"

    note_listing(twitch, listing(status="EXPIRED"))

    assert report_rows(twitch)["group-two#0"] == captured
    assert report_rows(twitch, tmp_path)["group-two#0"] == captured
    assert report_rows(twitch, tmp_path)["group-watch#0"]["status"] == "failed"


def test_copies_from_before_a_quest_was_named_closed_do_not_put_its_row_back(
    monkeypatch, tmp_path
):
    # The sync's entries and the minute watcher's campaign were copied while
    # the quest was open, each with a minute more than the row has.
    twitch = closed_quest_report(monkeypatch, tmp_path)
    entries = twitch._Twitch__watch_reward_progress_entries()
    [entry] = entries
    entry["timeBasedDrops"][0]["self"]["currentMinutesWatched"] = 21
    campaign = Campaign(copy.deepcopy(twitch.watch_reward_campaigns["quest-1"]))
    [drop] = campaign.drops
    drop.current_minutes_watched = 21

    note_listing(twitch, listing(status="EXPIRED"))
    failed = report_rows(twitch, tmp_path)["group-watch#0"]
    assert failed["status"] == "failed"

    # The sync, from its copy and afresh.
    twitch._Twitch__save_drop_snapshot_from_dict(
        entry["timeBasedDrops"][0],
        campaign_name_override=entry["name"],
        category_name_override=entry["game"]["displayName"],
    )
    save_synced_rows(twitch)
    assert report_rows(twitch, tmp_path)["group-watch#0"] == failed
    # The watcher.
    assert (
        twitch._Twitch__save_watched_drop_progress_if_new(
            drop,
            lambda: twitch._Twitch__save_drop_progress_analytics(
                drop, campaign=campaign, streamer_username="streamer"
            ),
        )
        is None
    )

    assert report_rows(twitch)["group-watch#0"] == failed
    assert report_rows(twitch, tmp_path)["group-watch#0"] == failed


@pytest.mark.parametrize("synced", [True, False], ids=["synced", "closed-at-once"])
@pytest.mark.parametrize(
    "watched", [None, 45, 60], ids=["record", "watcher-45", "watcher-60"]
)
def test_row_of_a_quest_named_open_again_is_back_in_progress(
    monkeypatch, tmp_path, watched, synced
):
    # The record is at 20 minutes; the minute watcher may have reported more
    # since (45, or all 60). Naming the quest open again must not lose those
    # minutes: closed again, the row would go back to the record's 20, and
    # a drop the watcher saw earned would be failed.
    twitch = closed_quest_report(monkeypatch, tmp_path)
    if watched is not None:
        watcher_reports(twitch, watched)
    reported = report_rows(twitch, tmp_path)["group-watch#0"]
    minutes = watched or 20
    note_listing(twitch, listing(status="EXPIRED"))
    row = report_rows(twitch, tmp_path)["group-watch#0"]
    assert row["current_minutes_watched"] == minutes
    assert (row["status"] == "failed") is (minutes < 60)

    # A newer listing names it as open: its failed row is written in
    # progress again at once, although its minutes have not moved, and the
    # sync leaves it so. One the closure left alone is still as it was.
    def assert_back_in_progress():
        for row in (
            report_rows(twitch)["group-watch#0"],
            report_rows(twitch, tmp_path)["group-watch#0"],
        ):
            if minutes < 60:
                assert row["current_minutes_watched"] == minutes
                assert row["failed_to_achieve"] is False
                assert row["status"] == "in_progress"
                assert row["drop_end_at"] == open_window()["expiresAt"]
            else:
                assert row == reported

    note_listing(twitch, listing())
    assert_back_in_progress()
    if synced:
        save_synced_rows(twitch)
        assert_back_in_progress()

    # Closed again, it is failed again, at the newest minutes; earned, it is
    # never failed.
    note_listing(twitch, listing(status="EXPIRED"))
    for row in (
        report_rows(twitch)["group-watch#0"],
        report_rows(twitch, tmp_path)["group-watch#0"],
    ):
        assert row["current_minutes_watched"] == minutes
        assert (row["status"] == "failed") is (minutes < 60)
        assert row["failed_to_achieve"] is (minutes < 60)


def test_row_of_a_quest_named_closed_is_written_once(monkeypatch, tmp_path):
    twitch = closed_quest_report(monkeypatch, tmp_path)
    written = []
    save = Twitch._Twitch__save_drop_progress_analytics
    monkeypatch.setattr(
        Twitch,
        "_Twitch__save_drop_progress_analytics",
        lambda self, drop, **kwargs: written.append(kwargs["status_override"])
        or save(self, drop, **kwargs),
    )

    note_listing(twitch, listing(status="EXPIRED"))
    assert written == ["failed"]
    failed = report_rows(twitch, tmp_path)["group-watch#0"]

    # More listings naming it closed, its record stored again, the sync.
    note_listing(twitch, listing(status="EXPIRED"))
    note_listing(twitch, CLOSED_LISTINGS[0])
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=20, window=open_window())))
    )
    save_synced_rows(twitch)

    assert written == ["failed"]
    assert report_rows(twitch, tmp_path)["group-watch#0"] == failed
    assert (
        len(json.loads((tmp_path / "drops_by_category.json").read_text())["drops"]) == 1
    )


def watcher_reports(twitch, minutes):
    """Have the minute watcher, from a copy of the stored record taken while
    the quest is open, report the drop at `minutes`."""
    campaign = Campaign(copy.deepcopy(twitch.watch_reward_campaigns["quest-1"]))
    [drop] = campaign.drops
    drop.current_minutes_watched = minutes
    assert (
        twitch._Twitch__save_watched_drop_progress_if_new(
            drop,
            lambda: twitch._Twitch__save_drop_progress_analytics(
                drop, campaign=campaign, streamer_username="streamer"
            ),
        )
        is not None
    )


def test_row_of_a_quest_named_closed_keeps_the_minutes_the_watcher_reported(
    monkeypatch, tmp_path
):
    # The record is at 20 minutes; the watcher has since reported 45. Failed
    # at the record's 20, the row would lose 25 minutes the account watched.
    twitch = closed_quest_report(monkeypatch, tmp_path)
    watcher_reports(twitch, 45)
    assert (
        report_rows(twitch, tmp_path)["group-watch#0"]["current_minutes_watched"] == 45
    )

    before = utc_now() - timedelta(seconds=1)
    note_listing(twitch, listing(status="EXPIRED"))

    for row in (
        report_rows(twitch)["group-watch#0"],
        report_rows(twitch, tmp_path)["group-watch#0"],
    ):
        assert row["status"] == "failed"
        assert row["failed_to_achieve"] is True
        assert row["current_minutes_watched"] == 45
        assert stamp(before) <= row["drop_end_at"] <= stamp(utc_now())


def test_drop_the_watcher_reported_earned_is_not_failed_when_its_quest_closes(
    monkeypatch, tmp_path
):
    # The watcher has all 60 minutes in; the record, at 20, is behind.
    twitch = closed_quest_report(monkeypatch, tmp_path)
    watcher_reports(twitch, 60)
    reported = report_rows(twitch, tmp_path)["group-watch#0"]

    note_listing(twitch, listing(status="EXPIRED"))

    assert report_rows(twitch)["group-watch#0"] == reported
    assert report_rows(twitch, tmp_path)["group-watch#0"] == reported


def fail_one_replace(monkeypatch):
    """Have the next os.replace fail, and the ones after it go through.
    Returns the calls made, by whether each failed."""
    calls = []
    replace = twitch_module.os.replace

    def flaky_replace(*args, **kwargs):
        calls.append(not calls)
        if calls[-1]:
            raise OSError("disk unavailable")
        return replace(*args, **kwargs)

    monkeypatch.setattr(twitch_module.os, "replace", flaky_replace)
    return calls


@pytest.mark.parametrize("retry", ["sync", "listing"])
def test_failed_row_of_a_closed_quest_that_was_not_written_is_tried_again(
    monkeypatch, tmp_path, retry
):
    # The write of the failed row did not go through; the listings that
    # follow name the quest closed as before, and the sync leaves it out.
    # Nothing would write the row again, and the file would keep it in
    # progress, with an end date to come, for good.
    twitch = closed_quest_report(monkeypatch, tmp_path)
    monkeypatch.setattr(
        Twitch, "_Twitch__get_inventory", lambda self: {"dropCampaignsInProgress": []}
    )
    calls = fail_one_replace(monkeypatch)

    note_listing(twitch, listing(status="EXPIRED"))
    assert calls == [True]
    # Memory is put back as the file is (see
    # test_closure_not_written_leaves_memory_as_the_file_when_reopened).
    assert_row_in_memory_and_file(twitch, tmp_path, "in_progress", 20)

    if retry == "sync":
        twitch._Twitch__sync_campaigns([])
    else:
        note_listing(twitch, listing(status="EXPIRED"))

    assert calls == [True, False]
    for row in (
        report_rows(twitch)["group-watch#0"],
        report_rows(twitch, tmp_path)["group-watch#0"],
    ):
        assert row["status"] == "failed"
        assert row["current_minutes_watched"] == 20


def test_failed_write_of_a_closed_quest_keeps_the_minutes_the_watcher_reported(
    monkeypatch, tmp_path
):
    # What was saved for the drop is put back as it was, the watcher's 45
    # minutes with it: forgotten, the retry would write the record's 20.
    twitch = closed_quest_report(monkeypatch, tmp_path)
    watcher_reports(twitch, 45)
    calls = fail_one_replace(monkeypatch)

    note_listing(twitch, listing(status="EXPIRED"))
    note_listing(twitch, listing(status="EXPIRED"))

    assert calls == [True, False]
    row = report_rows(twitch, tmp_path)["group-watch#0"]
    assert (row["status"], row["current_minutes_watched"]) == ("failed", 45)


def test_closed_quest_costs_no_write_once_its_failed_row_is_written(
    monkeypatch, tmp_path
):
    twitch = closed_quest_report(monkeypatch, tmp_path)
    watcher_reports(twitch, 45)
    monkeypatch.setattr(
        Twitch, "_Twitch__get_inventory", lambda self: {"dropCampaignsInProgress": []}
    )
    note_listing(twitch, listing(status="EXPIRED"))
    failed = report_rows(twitch, tmp_path)["group-watch#0"]
    assert failed["status"] == "failed"

    replaced = []
    monkeypatch.setattr(
        twitch_module.os, "replace", lambda *args, **kwargs: replaced.append(args)
    )
    for _ in range(3):
        twitch._Twitch__sync_campaigns([])
        note_listing(twitch, listing(status="EXPIRED"))
        note_listing(twitch, CLOSED_LISTINGS[0])

    assert replaced == []
    assert report_rows(twitch, tmp_path)["group-watch#0"] == failed


def test_row_an_earlier_session_left_is_failed_when_a_closed_quest_is_stored(
    monkeypatch, tmp_path
):
    # The quest was named closed before this session stored its record
    # (a channel still lists it); the last session left its row in progress.
    closed_quest_report(monkeypatch, tmp_path)
    twitch = report_twitch(monkeypatch, tmp_path)
    before = utc_now() - timedelta(seconds=1)
    note_listing(twitch, listing(status="EXPIRED"))
    assert report_rows(twitch, tmp_path)["group-watch#0"]["status"] == "in_progress"

    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=20, window=open_window())))
    )

    assert_failed_at_closure(
        report_rows(twitch, tmp_path)["group-watch#0"], before, utc_now()
    )


def watcher_copy(twitch, minutes):
    """Have the minute watcher, its campaign built again from the stored
    record, report the drop at `minutes`. Returns what
    __save_watched_drop_progress_if_new returned."""
    campaign = Campaign(copy.deepcopy(twitch.watch_reward_campaigns["quest-1"]))
    [drop] = campaign.drops
    drop.current_minutes_watched = minutes
    return twitch._Twitch__save_watched_drop_progress_if_new(
        drop,
        lambda: twitch._Twitch__save_drop_progress_analytics(
            drop, campaign=campaign, streamer_username="streamer"
        ),
    )


@pytest.mark.parametrize("watched", [45, 60], ids=["watcher-45", "watcher-60"])
def test_watcher_copy_of_a_lagging_record_after_a_reopen_keeps_the_newest_minutes(
    monkeypatch, tmp_path, watched
):
    # The watcher reported more than the record's 20 minutes; the quest is
    # closed, named open again and synced. The watcher's campaign, built
    # again from the record, counts a minute: 21. Saved, it would put the
    # row back to 21 in progress, and a second closure would leave it so
    # (60 minutes in) or fail it at 21.
    twitch = closed_quest_report(monkeypatch, tmp_path)
    watcher_reports(twitch, watched)
    reported = report_rows(twitch, tmp_path)["group-watch#0"]
    note_listing(twitch, listing(status="EXPIRED"))
    note_listing(twitch, listing())
    save_synced_rows(twitch)
    reopened = report_rows(twitch, tmp_path)["group-watch#0"]
    assert reopened["current_minutes_watched"] == watched

    assert watcher_copy(twitch, 21) is None
    assert report_rows(twitch, tmp_path)["group-watch#0"] == reopened

    note_listing(twitch, listing(status="EXPIRED"))
    for row in (
        report_rows(twitch)["group-watch#0"],
        report_rows(twitch, tmp_path)["group-watch#0"],
    ):
        if watched < 60:
            assert (row["status"], row["current_minutes_watched"]) == (
                "failed",
                watched,
            )
            assert row["failed_to_achieve"] is True
        else:
            assert row == reported


def test_minutes_saved_in_a_window_before_are_not_the_next_window_s(
    monkeypatch, tmp_path
):
    # The watcher reported all 60 minutes of a window the record had at 20.
    # That window's deadline passed; the next one, under the same repeat
    # ID, is 30 minutes in. More minutes than before, so the window did not
    # look started over, and its closure and reopening took the 60 minutes
    # of the window before for its own: captured, not failed at 30.
    twitch = closed_quest_report(monkeypatch, tmp_path)
    watcher_reports(twitch, 60)
    stored = twitch.watch_reward_campaigns["quest-1"]
    stored["timeBasedDrops"][0]["endAt"] = stamp(utc_now() - timedelta(minutes=5))
    next_window = {
        "startedAt": stamp(NOW),
        "expiresAt": stamp(NOW + timedelta(hours=24)),
    }
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=30, window=next_window)))
    )
    assert twitch.watch_reward_campaigns["quest-1"]["timeBasedDrops"][0]["id"] == (
        "group-watch#0"
    )
    save_synced_rows(twitch)
    row = report_rows(twitch, tmp_path)["group-watch#0"]
    assert (row["status"], row["current_minutes_watched"]) == ("in_progress", 30)

    note_listing(twitch, listing(status="EXPIRED"))
    for row in (
        report_rows(twitch)["group-watch#0"],
        report_rows(twitch, tmp_path)["group-watch#0"],
    ):
        assert (row["status"], row["current_minutes_watched"]) == ("failed", 30)

    note_listing(twitch, listing())
    save_synced_rows(twitch)
    for row in (
        report_rows(twitch)["group-watch#0"],
        report_rows(twitch, tmp_path)["group-watch#0"],
    ):
        assert (row["status"], row["current_minutes_watched"]) == ("in_progress", 30)
        assert row["drop_end_at"] == next_window["expiresAt"]


def test_row_named_open_again_that_was_not_written_is_tried_again(
    monkeypatch, tmp_path
):
    # The write putting the failed row back in progress did not go
    # through; the sync, which would not write a row whose minutes have not
    # moved, tries it again.
    twitch = closed_quest_report(monkeypatch, tmp_path)
    watcher_reports(twitch, 45)
    monkeypatch.setattr(
        Twitch, "_Twitch__get_inventory", lambda self: {"dropCampaignsInProgress": []}
    )
    note_listing(twitch, listing(status="EXPIRED"))
    calls = fail_one_replace(monkeypatch)

    note_listing(twitch, listing())
    assert calls == [True]
    # Memory is put back as the file is (see
    # test_reopening_not_written_leaves_memory_as_the_file_when_closed_again).
    assert_row_in_memory_and_file(twitch, tmp_path, "failed", 45)

    twitch._Twitch__sync_campaigns([])

    assert calls == [True, False]
    for row in (
        report_rows(twitch)["group-watch#0"],
        report_rows(twitch, tmp_path)["group-watch#0"],
    ):
        assert (row["status"], row["current_minutes_watched"]) == ("in_progress", 45)
        assert row["drop_end_at"] == open_window()["expiresAt"]
        assert row["failed_to_achieve"] is False


def assert_row_in_memory_and_file(twitch, tmp_path, status, minutes):
    """The drop's row in this session's report and in the saved file are
    the same, at `status` and `minutes`."""
    row = report_rows(twitch)["group-watch#0"]
    assert row == report_rows(twitch, tmp_path)["group-watch#0"]
    assert (row["status"], row["current_minutes_watched"]) == (status, minutes)
    assert row["failed_to_achieve"] is (status == "failed")
    return row


def test_closure_not_written_leaves_memory_as_the_file_when_reopened(
    monkeypatch, tmp_path
):
    # The write failing the row did not go through: memory kept failed, the
    # file in progress. Named open again, nothing was saved as failed, so
    # nothing was put back, and memory kept failed for good.
    twitch = closed_quest_report(monkeypatch, tmp_path)
    watcher_reports(twitch, 45)
    monkeypatch.setattr(
        Twitch, "_Twitch__get_inventory", lambda self: {"dropCampaignsInProgress": []}
    )
    calls = fail_one_replace(monkeypatch)

    note_listing(twitch, listing(status="EXPIRED"))
    assert calls == [True]
    assert_row_in_memory_and_file(twitch, tmp_path, "in_progress", 45)

    note_listing(twitch, listing())
    twitch._Twitch__sync_campaigns([])
    assert calls == [True]
    row = assert_row_in_memory_and_file(twitch, tmp_path, "in_progress", 45)
    assert row["drop_end_at"] == open_window()["expiresAt"]

    # Named closed again, the write goes through.
    note_listing(twitch, listing(status="EXPIRED"))
    assert calls == [True, False]
    assert_row_in_memory_and_file(twitch, tmp_path, "failed", 45)


def test_reopening_not_written_leaves_memory_as_the_file_when_closed_again(
    monkeypatch, tmp_path
):
    # The write putting the failed row back in progress did not go through:
    # memory kept in progress, the file failed. Named closed again, the row
    # was still saved as failed, so nothing was written, and memory kept in
    # progress, with an end date to come, for good.
    twitch = closed_quest_report(monkeypatch, tmp_path)
    watcher_reports(twitch, 45)
    monkeypatch.setattr(
        Twitch, "_Twitch__get_inventory", lambda self: {"dropCampaignsInProgress": []}
    )
    note_listing(twitch, listing(status="EXPIRED"))
    failed = assert_row_in_memory_and_file(twitch, tmp_path, "failed", 45)
    calls = fail_one_replace(monkeypatch)

    note_listing(twitch, listing())
    assert calls == [True]
    assert assert_row_in_memory_and_file(twitch, tmp_path, "failed", 45) == failed

    note_listing(twitch, listing(status="EXPIRED"))
    twitch._Twitch__sync_campaigns([])
    assert calls == [True]
    assert assert_row_in_memory_and_file(twitch, tmp_path, "failed", 45) == failed

    # Named open again, the write goes through.
    note_listing(twitch, listing())
    assert calls == [True, False]
    row = assert_row_in_memory_and_file(twitch, tmp_path, "in_progress", 45)
    assert row["drop_end_at"] == open_window()["expiresAt"]


VARIANT_NAMES = ("Chest Variant A", "Chest Variant B")


def report_variants(monkeypatch):
    """Have every drop saved as two variants, each its own row write."""
    monkeypatch.setattr(
        Twitch,
        "_Twitch__drop_variant_entries_from_drop",
        lambda self, drop: [
            {
                "name": name,
                "benefit": f"{name} benefit",
                "item_art_url": f"https://example.invalid/{index}.png",
            }
            for index, name in enumerate(VARIANT_NAMES)
        ],
    )


def fail_second_replace(monkeypatch):
    """Have the next os.replace go through, the one after it fail, and the
    ones after that go through. Returns the calls made, by whether each
    failed."""
    calls = []
    replace = twitch_module.os.replace

    def flaky_replace(*args, **kwargs):
        calls.append(len(calls) == 1)
        if calls[-1]:
            raise OSError("disk unavailable")
        return replace(*args, **kwargs)

    monkeypatch.setattr(twitch_module.os, "replace", flaky_replace)
    return calls


def drop_rows(twitch, tmp_path=None):
    """All rows of group-watch#0, by report key: this session's, or the
    saved file's."""
    if tmp_path is None:
        return {
            key: row
            for key, row in twitch.drop_report_state.items()
            if row["drop_id"] == "group-watch#0"
        }
    return {
        twitch._Twitch__drop_report_identity_key(row): row
        for row in json.loads((tmp_path / "drops_by_category.json").read_text())[
            "drops"
        ]
        if row["drop_id"] == "group-watch#0"
    }


def assert_variant_rows(twitch, tmp_path, row_variant, status, saved):
    """Memory and the file hold the same rows of the drop (its variants
    share one report row: the last written, `row_variant`, at `status`),
    and what was saved for each variant is `saved`."""
    rows = drop_rows(twitch)
    assert rows == drop_rows(twitch, tmp_path)
    [row] = rows.values()
    assert (row["item_name"], row["status"]) == (VARIANT_NAMES[row_variant], status)
    assert row["failed_to_achieve"] is (status == "failed")
    assert {
        name: status
        for key, status in twitch.drop_status_last_saved.items()
        for name in VARIANT_NAMES
        if str(key).startswith("group-watch#0|") and f"|{name}|" in key
    } == dict(zip(VARIANT_NAMES, saved))


@pytest.mark.parametrize("retry", ["sync", "listing"])
def test_closure_of_a_drop_saved_as_variants_rolls_back_only_the_one_not_written(
    monkeypatch, tmp_path, retry
):
    # The first variant's failed row was written, the second's was not. Put
    # back as before the whole drop, memory held the row in progress while
    # the file held it failed.
    report_variants(monkeypatch)
    twitch = closed_quest_report(monkeypatch, tmp_path)
    assert_variant_rows(twitch, tmp_path, 1, "in_progress", ["in_progress"] * 2)
    monkeypatch.setattr(
        Twitch, "_Twitch__get_inventory", lambda self: {"dropCampaignsInProgress": []}
    )
    calls = fail_second_replace(monkeypatch)

    note_listing(twitch, listing(status="EXPIRED"))
    assert calls == [False, True]
    assert_variant_rows(twitch, tmp_path, 0, "failed", ["failed", "in_progress"])

    # The next try writes the second variant alone.
    if retry == "sync":
        twitch._Twitch__sync_campaigns([])
    else:
        note_listing(twitch, listing(status="EXPIRED"))
    assert calls == [False, True, False]
    assert_variant_rows(twitch, tmp_path, 1, "failed", ["failed", "failed"])


@pytest.mark.parametrize("retry", ["sync", "listing"])
def test_reopening_of_a_drop_saved_as_variants_rolls_back_only_the_one_not_written(
    monkeypatch, tmp_path, retry
):
    # Both variants failed; named open again, the first variant's row went
    # back in progress, the second's write did not go through. The drop is
    # still saved as failed by the second, so it is tried again.
    report_variants(monkeypatch)
    twitch = closed_quest_report(monkeypatch, tmp_path)
    monkeypatch.setattr(
        Twitch, "_Twitch__get_inventory", lambda self: {"dropCampaignsInProgress": []}
    )
    note_listing(twitch, listing(status="EXPIRED"))
    assert_variant_rows(twitch, tmp_path, 1, "failed", ["failed", "failed"])
    calls = fail_second_replace(monkeypatch)

    note_listing(twitch, listing())
    assert calls == [False, True]
    assert_variant_rows(twitch, tmp_path, 0, "in_progress", ["in_progress", "failed"])

    if retry == "sync":
        twitch._Twitch__sync_campaigns([])
    else:
        note_listing(twitch, listing())
    assert calls == [False, True, False]
    assert_variant_rows(twitch, tmp_path, 1, "in_progress", ["in_progress"] * 2)
    [row] = drop_rows(twitch).values()
    assert row["drop_end_at"] == open_window()["expiresAt"]


def test_quest_named_open_again_costs_no_write_once_its_row_is_back(
    monkeypatch, tmp_path
):
    twitch = closed_quest_report(monkeypatch, tmp_path)
    watcher_reports(twitch, 45)
    monkeypatch.setattr(
        Twitch, "_Twitch__get_inventory", lambda self: {"dropCampaignsInProgress": []}
    )
    note_listing(twitch, listing(status="EXPIRED"))
    note_listing(twitch, listing())
    back = report_rows(twitch, tmp_path)["group-watch#0"]
    assert (back["status"], back["current_minutes_watched"]) == ("in_progress", 45)

    replaced = []
    monkeypatch.setattr(
        twitch_module.os, "replace", lambda *args, **kwargs: replaced.append(args)
    )
    for _ in range(3):
        twitch._Twitch__sync_campaigns([])
        note_listing(twitch, listing())
        assert watcher_copy(twitch, 21) is None

    assert replaced == []
    assert report_rows(twitch, tmp_path)["group-watch#0"] == back


def other_watch_group():
    """A second group the listings keep reporting progress on, so a record
    that leaves out the first still has progress to store."""
    return watch_group(progress(minutes=5, window=open_window()), times=1) | {
        "id": "group-other",
        "name": "Other Chest",
    }


def watcher_reports_drop(twitch, drop_id, minutes):
    """watcher_reports for one drop of a quest with several."""
    campaign = Campaign(copy.deepcopy(twitch.watch_reward_campaigns["quest-1"]))
    [drop] = [drop for drop in campaign.drops if drop.id == drop_id]
    drop.current_minutes_watched = minutes
    assert (
        twitch._Twitch__save_watched_drop_progress_if_new(
            drop,
            lambda: twitch._Twitch__save_drop_progress_analytics(
                drop, campaign=campaign, streamer_username="streamer"
            ),
        )
        is not None
    )


def leave_out_the_watch_group(twitch):
    """Store a listing that reports no progress on group-watch: its drop is
    kept as last listed, in earlier_drops."""
    stored = twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(None), other_watch_group())
    )
    assert [drop["id"] for drop in stored["timeBasedDrops"]] == ["group-other"]
    return stored["_watch_reward"]["earlier_drops"]["group-watch"]


def file_rows(tmp_path):
    return json.loads((tmp_path / "drops_by_category.json").read_text())["drops"]


@pytest.mark.parametrize("watched", [None, 45], ids=["record", "watcher-45"])
def test_row_of_a_group_left_out_is_failed_when_its_quest_closes(
    monkeypatch, tmp_path, watched
):
    # The group's row is in progress when Twitch stops reporting progress on
    # it: its drop moves to earlier_drops. Reconciling only the listed drops,
    # the quest's closure left that row in progress, its end date to come,
    # for good.
    twitch = closed_quest_report(
        monkeypatch,
        tmp_path,
        watch_group(progress(minutes=20, window=open_window())),
        other_watch_group(),
    )
    if watched is not None:
        watcher_reports_drop(twitch, "group-watch#0", watched)
    minutes = watched or 20
    leave_out_the_watch_group(twitch)
    assert report_rows(twitch, tmp_path)["group-watch#0"]["status"] == "in_progress"

    before = utc_now() - timedelta(seconds=1)
    note_listing(twitch, listing(status="EXPIRED"))
    for row in (
        report_rows(twitch)["group-watch#0"],
        report_rows(twitch, tmp_path)["group-watch#0"],
    ):
        assert (row["status"], row["current_minutes_watched"]) == ("failed", minutes)
        assert row["failed_to_achieve"] is True
        assert stamp(before) <= row["drop_end_at"] <= stamp(utc_now())
        # Named for the group and its repeat, as the sync and the watcher
        # name it, not for the reward ("Chest").
        assert row["item_name"] == "Daily Chest (repeat 1 of 6)"
    # The row the sync wrote is the one failed, not a second one.
    assert len(file_rows(tmp_path)) == 2

    # Named open again, its deadline still to come: back in progress, with
    # its own end date, although its group is still left out.
    note_listing(twitch, listing())
    for row in (
        report_rows(twitch)["group-watch#0"],
        report_rows(twitch, tmp_path)["group-watch#0"],
    ):
        assert (row["status"], row["current_minutes_watched"]) == (
            "in_progress",
            minutes,
        )
        assert row["failed_to_achieve"] is False
        assert row["drop_end_at"] == open_window()["expiresAt"]
    assert len(file_rows(tmp_path)) == 2


def test_group_left_out_back_in_the_same_window_keeps_the_newest_minutes(
    monkeypatch, tmp_path
):
    # The record had 20 minutes, the watcher reported 45, and Twitch then
    # stopped reporting progress on the group. Its closure and reopening
    # wrote its row under the reward's name ("Chest"), a row the sync does
    # not write: back in the same window at 30 minutes, the group's own row
    # was still at the record's 20, and the sync wrote 30 over the 45.
    twitch = closed_quest_report(
        monkeypatch,
        tmp_path,
        watch_group(progress(minutes=20, window=open_window())),
        other_watch_group(),
    )
    watcher_reports_drop(twitch, "group-watch#0", 45)
    leave_out_the_watch_group(twitch)
    note_listing(twitch, listing(status="EXPIRED"))
    note_listing(twitch, listing())

    stored = twitch._Twitch__remember_watch_reward_campaign(
        convert(
            watch_group(progress(minutes=30, window=open_window())),
            other_watch_group(),
        )
    )
    assert [drop["id"] for drop in stored["timeBasedDrops"]] == [
        "group-watch#0",
        "group-other",
    ]
    save_synced_rows(twitch)

    for row in (
        report_rows(twitch)["group-watch#0"],
        report_rows(twitch, tmp_path)["group-watch#0"],
    ):
        assert (row["status"], row["current_minutes_watched"]) == ("in_progress", 45)
        assert row["item_name"] == "Daily Chest (repeat 1 of 6)"
        assert row["drop_end_at"] == open_window()["expiresAt"]
    assert [row["drop_id"] for row in file_rows(tmp_path)].count("group-watch#0") == 1


def test_row_of_a_group_left_out_past_its_deadline_is_left_when_its_quest_closes(
    monkeypatch, tmp_path
):
    # The group's window closed while Twitch said nothing of it: it may have
    # been counted, or started over in a window not seen. Its row is not
    # failed on the word of a closure that came after.
    twitch = closed_quest_report(
        monkeypatch,
        tmp_path,
        watch_group(progress(minutes=20, window=open_window())),
        other_watch_group(),
    )
    retained = leave_out_the_watch_group(twitch)
    retained["endAt"] = stamp(utc_now() - timedelta(minutes=5))
    reported = report_rows(twitch, tmp_path)["group-watch#0"]

    note_listing(twitch, listing(status="EXPIRED"))

    assert report_rows(twitch, tmp_path)["group-watch#0"] == reported
    assert report_rows(twitch, tmp_path)["group-other"]["status"] == "failed"


class GatedOrderLock:
    """The report-order lock (reentrant), which one thread first waits at
    until the test lets it in: `waiting` is set once it has come to it."""

    def __init__(self, gated_thread_name):
        self.lock = threading.RLock()
        self.gated_thread_name = gated_thread_name
        self.waiting = threading.Event()
        self.let_in = threading.Event()

    def __enter__(self):
        if (
            threading.current_thread().name == self.gated_thread_name
            and not self.waiting.is_set()
        ):
            self.waiting.set()
            self.let_in.wait(timeout=5)
        self.lock.acquire()

    def __exit__(self, *error):
        self.lock.release()


def test_reconcile_of_a_closure_reopened_and_closed_again_meanwhile_gives_up(
    monkeypatch, tmp_path
):
    # A reconcile read the quest's first closure, and the left-out group's
    # window still open then, and came to wait for the report-order lock.
    # Meanwhile the quest was named open, and then closed again after that
    # window ended: the newest closure leaves the group's row as it is. Let
    # in, the reconcile still saw the quest named closed and failed the row
    # by the first closure's time, and no later reconcile, leaving the
    # group out, put it back.
    clock = [utc_now()]
    first_closure = clock[0]
    monkeypatch.setattr(twitch_module, "utc_now", lambda: clock[0])
    twitch = closed_quest_report(
        monkeypatch,
        tmp_path,
        watch_group(progress(minutes=20, window=open_window())),
        other_watch_group(),
    )
    own_locks(twitch)
    retained = leave_out_the_watch_group(twitch)
    retained["endAt"] = stamp(first_closure + timedelta(minutes=5))
    reported = report_rows(twitch, tmp_path)["group-watch#0"]
    assert reported["status"] == "in_progress"

    # The first closure's word, its reconcile left to the stale thread.
    with monkeypatch.context() as no_reconcile:
        no_reconcile.setattr(
            Twitch, "_Twitch__reconcile_quest_rows", lambda self, campaign_id: None
        )
        note_listing(twitch, listing(status="EXPIRED"))
    twitch.drop_report_order_lock = GatedOrderLock("stale-reconcile")
    stale = threading.Thread(
        target=twitch._Twitch__reconcile_quest_rows,
        args=("quest-1",),
        name="stale-reconcile",
        daemon=True,
    )
    stale.start()
    try:
        assert twitch.drop_report_order_lock.waiting.wait(timeout=5)
        # Named open before the group's window ends (nothing was failed
        # yet), then closed again after it did.
        clock[0] = first_closure + timedelta(minutes=1)
        note_listing(twitch, listing())
        clock[0] = second_closure = first_closure + timedelta(minutes=10)
        note_listing(twitch, listing(status="EXPIRED"))
    finally:
        twitch.drop_report_order_lock.let_in.set()
    stale.join(timeout=5)
    assert not stale.is_alive()

    for rows in (report_rows(twitch), report_rows(twitch, tmp_path)):
        # Left as it was: its window ended before the newest closure.
        assert rows["group-watch#0"]["status"] == "in_progress"
        assert rows["group-watch#0"]["failed_to_achieve"] is False
        # Failed by the newest closure's time, not the first's.
        assert rows["group-other"]["status"] == "failed"
        assert rows["group-other"]["drop_end_at"] == stamp(second_closure)
    assert report_rows(twitch, tmp_path)["group-watch#0"] == reported


class WatchedOrderLock:
    """The report-order lock (reentrant), which sets `reached` once the
    named thread comes to it, before it waits for it."""

    def __init__(self, watched_thread_name):
        self.lock = threading.RLock()
        self.watched_thread_name = watched_thread_name
        self.reached = threading.Event()

    def __enter__(self):
        if threading.current_thread().name == self.watched_thread_name:
            self.reached.set()
        self.lock.acquire()

    def __exit__(self, *error):
        self.lock.release()


def test_listing_word_waits_for_a_reconcile_past_its_check_to_write_its_row(
    monkeypatch, tmp_path
):
    # A reconcile of the quest's first closure found the listings' word as
    # it had read it, under the report-order lock, and was writing the
    # left-out group's row as failed. Meanwhile a listing named the quest
    # open, and another closed it again after that group's window ended.
    # Stored under the watch-reward lock alone, both words went in while the
    # row was being written: the reconciles they ran found nothing to put
    # right (the first, no row failed yet; the second, the group left out by
    # its deadline), and the row stayed failed by the first closure's time.
    clock = [utc_now()]
    first_closure = clock[0]
    monkeypatch.setattr(twitch_module, "utc_now", lambda: clock[0])
    twitch = closed_quest_report(
        monkeypatch,
        tmp_path,
        watch_group(progress(minutes=20, window=open_window())),
        other_watch_group(),
    )
    own_locks(twitch)
    retained = leave_out_the_watch_group(twitch)
    retained["endAt"] = stamp(first_closure + timedelta(minutes=5))
    # The listed group's claim was accepted: no reconcile writes its row, so
    # the left-out group's is the only one written.
    twitch.accepted_drop_ids = frozenset({"group-other"})

    # The first closure's word, its reconcile left to the stale thread.
    with monkeypatch.context() as no_reconcile:
        no_reconcile.setattr(
            Twitch, "_Twitch__reconcile_quest_rows", lambda self, campaign_id: None
        )
        note_listing(twitch, listing(status="EXPIRED"))
    first_generation = twitch._Twitch__quest_listing_generation("quest-1")
    assert first_generation[0] is True

    # The stale reconcile stops as it starts writing the left-out group's
    # row: past its check of the word, holding the report-order lock.
    at_write = threading.Event()
    let_write = threading.Event()
    save = Twitch._Twitch__save_drop_snapshot_from_dict

    def gated_save(self, drop_dict, *args, **kwargs):
        if (
            threading.current_thread().name == "stale-reconcile"
            and str(drop_dict["id"]) == "group-watch#0"
            and not at_write.is_set()
        ):
            at_write.set()
            let_write.wait(timeout=5)
        return save(self, drop_dict, *args, **kwargs)

    monkeypatch.setattr(Twitch, "_Twitch__save_drop_snapshot_from_dict", gated_save)
    twitch.drop_report_order_lock = WatchedOrderLock("listings")
    stale = threading.Thread(
        target=twitch._Twitch__reconcile_quest_rows,
        args=("quest-1",),
        name="stale-reconcile",
        daemon=True,
    )

    def reopen_and_close_again():
        try:
            # Named open before the group's window ends, then closed again
            # after it did.
            clock[0] = first_closure + timedelta(minutes=1)
            note_listing(twitch, listing())
            clock[0] = first_closure + timedelta(minutes=10)
            note_listing(twitch, listing(status="EXPIRED"))
        finally:
            twitch.drop_report_order_lock.reached.set()

    listings = threading.Thread(
        target=reopen_and_close_again, name="listings", daemon=True
    )
    stale.start()
    try:
        assert at_write.wait(timeout=5)
        listings.start()
        # Waiting for the report-order lock (or, without it, done).
        assert twitch.drop_report_order_lock.reached.wait(timeout=5)
        # No word went in while the row is being written.
        assert twitch._Twitch__quest_listing_generation("quest-1") == (first_generation)
    finally:
        let_write.set()
        stale.join(timeout=5)
        listings.join(timeout=5)
    assert not stale.is_alive()
    assert not listings.is_alive()

    for rows in (report_rows(twitch), report_rows(twitch, tmp_path)):
        # Its window ended before the newest closure: the reopening put back
        # the row the first closure failed, and the newest left it so.
        assert rows["group-watch#0"]["status"] == "in_progress"
        assert rows["group-watch#0"]["failed_to_achieve"] is False
        assert rows["group-watch#0"]["drop_end_at"] == retained["endAt"]


@pytest.mark.parametrize("watched", [45, 60], ids=["watcher-45", "watcher-60"])
def test_group_back_in_a_later_window_is_failed_at_the_new_window_s_minutes(
    monkeypatch, tmp_path, watched
):
    # The watcher reported 45 or all 60 minutes of a window the record had
    # at 20. Twitch then stopped reporting progress on the group, and
    # reports it again in a later window, 30 minutes in, under the same
    # drop ID. Compared only with the listing before (which left it out),
    # the window did not look started over: the closure failed it at 45, or
    # took the 60 minutes of the window before for its own and left it.
    twitch = closed_quest_report(
        monkeypatch,
        tmp_path,
        watch_group(progress(minutes=20, window=open_window())),
        other_watch_group(),
    )
    watcher_reports_drop(twitch, "group-watch#0", watched)
    retained = leave_out_the_watch_group(twitch)
    # Its window's deadline passes while it is left out.
    retained["endAt"] = stamp(utc_now() - timedelta(minutes=5))
    next_window = {
        "startedAt": stamp(NOW),
        "expiresAt": stamp(NOW + timedelta(hours=24)),
    }
    stored = twitch._Twitch__remember_watch_reward_campaign(
        convert(
            watch_group(progress(minutes=30, window=next_window)),
            other_watch_group(),
        )
    )
    assert [drop["id"] for drop in stored["timeBasedDrops"]] == [
        "group-watch#0",
        "group-other",
    ]
    save_synced_rows(twitch)
    row = report_rows(twitch, tmp_path)["group-watch#0"]
    assert (row["status"], row["current_minutes_watched"]) == ("in_progress", 30)

    note_listing(twitch, listing(status="EXPIRED"))
    for row in (
        report_rows(twitch)["group-watch#0"],
        report_rows(twitch, tmp_path)["group-watch#0"],
    ):
        assert (row["status"], row["current_minutes_watched"]) == ("failed", 30)
        assert row["failed_to_achieve"] is True


def test_earlier_repeat_earned_keeps_its_row_when_a_group_left_out_closes(
    monkeypatch, tmp_path
):
    # Repeat 1 is earned and counted; repeat 2 is in progress when Twitch
    # stops reporting the group. The closure fails repeat 2's row only, and
    # the reopening puts it back; repeat 1's captured row is left as it is
    # throughout.
    twitch = closed_quest_report(
        monkeypatch,
        tmp_path,
        watch_group(progress(minutes=59, window=open_window())),
        other_watch_group(),
    )
    for group_self in (
        progress(minutes=60, grants=1, window=open_window()),
        progress(minutes=10, grants=1, window=open_window()),
    ):
        stored = twitch._Twitch__remember_watch_reward_campaign(
            convert(watch_group(group_self), other_watch_group())
        )
    assert [drop["id"] for drop in stored["timeBasedDrops"]] == [
        "group-watch#1",
        "group-other",
    ]
    save_synced_rows(twitch)
    earned = report_rows(twitch, tmp_path)["group-watch#0"]
    assert earned["status"] == "captured"
    assert report_rows(twitch, tmp_path)["group-watch#1"]["status"] == "in_progress"
    assert leave_out_the_watch_group(twitch)["id"] == "group-watch#1"

    note_listing(twitch, listing(status="EXPIRED"))
    assert report_rows(twitch, tmp_path)["group-watch#0"] == earned
    assert report_rows(twitch)["group-watch#0"] == earned
    assert (
        report_rows(twitch, tmp_path)["group-watch#1"]["status"],
        report_rows(twitch, tmp_path)["group-watch#1"]["current_minutes_watched"],
    ) == ("failed", 10)

    note_listing(twitch, listing())
    assert report_rows(twitch, tmp_path)["group-watch#0"] == earned
    assert report_rows(twitch)["group-watch#0"] == earned
    assert report_rows(twitch, tmp_path)["group-watch#1"]["status"] == "in_progress"
    assert len(file_rows(tmp_path)) == 3


@pytest.mark.parametrize("accepted", [False, True], ids=["claimable", "accepted"])
def test_repeat_of_a_group_left_out_that_was_earned_is_not_failed_on_closure(
    monkeypatch, tmp_path, accepted
):
    # The group was last listed with its repeat waiting to be claimed (and
    # its claim since accepted, or not yet): its minutes are in, and its row
    # is not failed when the quest closes.
    twitch = closed_quest_report(
        monkeypatch,
        tmp_path,
        watch_group(progress(minutes=20, window=open_window())),
        other_watch_group(),
    )
    twitch._Twitch__remember_watch_reward_campaign(
        convert(
            watch_group(progress(status="CLAIMABLE", minutes=60, grants=1)),
            other_watch_group(),
        )
    )
    if accepted:
        twitch.accepted_drop_ids = {"group-watch#0"}
    retained = leave_out_the_watch_group(twitch)
    assert retained["_reward_group"]["claimable"] is True
    reported = report_rows(twitch, tmp_path)["group-watch#0"]

    note_listing(twitch, listing(status="EXPIRED"))
    note_listing(twitch, listing())

    assert report_rows(twitch, tmp_path)["group-watch#0"] == reported
    assert report_rows(twitch, tmp_path)["group-other"]["status"] == "in_progress"


def test_repeat_whose_window_has_not_opened_gets_no_row(monkeypatch, tmp_path):
    # The first repeat is in and counted; the second cannot be earned before
    # the window ends. A row for it at 0 minutes reads as a reward the miner
    # is failing to earn.
    twitch = report_twitch(monkeypatch, tmp_path)
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=60, grants=1, window=open_window())))
    )

    save_synced_rows(twitch)

    assert report_rows(twitch) == {}


def test_row_of_a_repeat_twitch_counted_without_a_claim_is_finished(
    monkeypatch, tmp_path
):
    # Nothing claims such a repeat, so nothing else writes its last row: it
    # stayed at the minutes of the listing before, as in progress, for good.
    twitch = report_twitch(monkeypatch, tmp_path)
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=59, window=open_window())))
    )
    save_synced_rows(twitch)
    assert report_rows(twitch, tmp_path)["group-watch#0"]["status"] == "in_progress"

    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=60, grants=1, window=open_window())))
    )

    for rows in (report_rows(twitch), report_rows(twitch, tmp_path)):
        row = rows["group-watch#0"]
        assert row["status"] == "captured"
        assert (row["current_minutes_watched"], row["percentage_progress"]) == (
            60,
            100,
        )
        assert row["failed_to_achieve"] is False


@pytest.mark.parametrize("analytics", [True, False])
def test_repeat_twitch_counted_before_its_row_was_written_gets_one(
    monkeypatch, tmp_path, analytics
):
    # Started a minute short of the repeat: Twitch counted it before the
    # sync or the minute watcher wrote its row. There was none to mark as
    # earned, and none was written later, so the reward never showed.
    twitch = report_twitch(monkeypatch, tmp_path, analytics=analytics)
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=59, window=open_window())))
    )
    assert report_rows(twitch) == {}

    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=60, grants=1, window=open_window())))
    )

    for rows in [report_rows(twitch)] + (
        [report_rows(twitch, tmp_path)] if analytics else []
    ):
        assert list(rows) == ["group-watch#0"]
        row = rows["group-watch#0"]
        assert (row["status"], row["item_name"], row["category"]) == (
            "captured",
            "Daily Chest (repeat 1 of 6)",
            "Example Game",
        )
        assert (row["current_minutes_watched"], row["percentage_progress"]) == (
            60,
            100,
        )
        assert row["campaign"] == "Launch Celebration"
        assert row["failed_to_achieve"] is False
    # The watcher's copy of the repeat is older than the record now.
    assert (
        twitch._Twitch__save_drop_snapshot_if_new(
            "group-watch#0|late", 60, "in_progress", lambda: None
        )
        is False
    )


def test_counted_repeat_gets_its_row_although_the_report_could_not_be_read(
    monkeypatch, tmp_path
):
    # The repeat is only at hand with the record that shows it counted: left
    # for the next record, as the rows to mark are, it would get no row.
    twitch = report_twitch(monkeypatch, tmp_path)
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=59, window=open_window())))
    )

    def unreadable(finish):
        raise OSError("report in use")

    monkeypatch.setattr(
        Twitch, "_Twitch__finish_report_file_rows", staticmethod(unreadable)
    )

    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=60, grants=1, window=open_window())))
    )

    for rows in (report_rows(twitch), report_rows(twitch, tmp_path)):
        row = rows["group-watch#0"]
        assert (row["status"], row["current_minutes_watched"]) == ("captured", 60)


def test_counted_repeat_whose_row_could_not_be_written_gets_it_later(
    monkeypatch, tmp_path
):
    # The repeat is in no later record, so nothing else writes its row.
    twitch = report_twitch(monkeypatch, tmp_path)
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=59, window=open_window())))
    )
    counted = convert(watch_group(progress(minutes=60, grants=1, window=open_window())))
    real_replace = twitch_module.os.replace
    failures = [OSError("disk full")]

    def failing_once(source, target):
        if failures:
            raise failures.pop()
        return real_replace(source, target)

    monkeypatch.setattr(twitch_module.os, "replace", failing_once)

    twitch._Twitch__remember_watch_reward_campaign(copy.deepcopy(counted))
    assert not (tmp_path / "drops_by_category.json").exists()

    twitch._Twitch__remember_watch_reward_campaign(copy.deepcopy(counted))

    row = report_rows(twitch, tmp_path)["group-watch#0"]
    assert (row["status"], row["current_minutes_watched"]) == ("captured", 60)
    assert row["campaign"] == "Launch Celebration"
    # Written, it is not kept to be written again.
    assert twitch.watch_reward_unwritten_rows == {}


def test_stalled_earned_row_write_does_not_hold_up_the_claim_thread(
    monkeypatch, tmp_path
):
    # A listing finds a repeat counted that has no row yet and writes it, to
    # a disk that does not answer. What the claim thread and the main loop
    # take to see what is due stays free meanwhile; the listing records the
    # row as written once the write returns.
    twitch = own_locks(report_twitch(monkeypatch, tmp_path))
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=59, window=open_window())))
    )
    counted = convert(watch_group(progress(minutes=60, grants=1, window=open_window())))
    real_replace = twitch_module.os.replace
    writing = threading.Event()
    finish = threading.Event()

    def stalled_replace(source, target):
        if not writing.is_set():
            writing.set()
            finish.wait(timeout=30)
        return real_replace(source, target)

    monkeypatch.setattr(twitch_module.os, "replace", stalled_replace)
    listing = threading.Thread(
        target=twitch._Twitch__remember_watch_reward_campaign,
        args=(counted,),
        daemon=True,
    )
    seen = []

    def claim_thread_and_main_loop():
        twitch._Twitch__claim_waiting_watch_rewards_by_deadline()
        seen.append(twitch.watch_reward_start_due())
        seen.append(twitch.take_opened_watch_reward_start())

    checks = threading.Thread(target=claim_thread_and_main_loop, daemon=True)
    listing.start()
    try:
        assert writing.wait(timeout=5)
        checks.start()
        checks.join(timeout=5)
        checked_meanwhile = not checks.is_alive()
        still_writing = listing.is_alive()
    finally:
        finish.set()
    listing.join(timeout=5)
    checks.join(timeout=5)

    assert not listing.is_alive() and not checks.is_alive()
    assert checked_meanwhile and still_writing
    assert seen == [False, False]
    row = report_rows(twitch, tmp_path)["group-watch#0"]
    assert (row["status"], row["current_minutes_watched"]) == ("captured", 60)
    assert twitch.watch_reward_unwritten_rows == {}


def all_repeats_group(group_self):
    """A group of three repeats that pays out once, with the last."""
    group = watch_group(group_self, times=3)
    group["progressCriteria"]["repeatableConfig"][
        "shouldCompleteAllRepeatsToEarn"
    ] = True
    return group


def test_repeats_toward_one_reward_are_captured_with_it_and_not_before(
    monkeypatch, tmp_path
):
    # A repeat counted before the last earns nothing yet: "captured" would
    # show a reward the account does not have.
    twitch = report_twitch(monkeypatch, tmp_path)

    def listed(**group_self):
        stored = twitch._Twitch__remember_watch_reward_campaign(
            convert(all_repeats_group(progress(window=open_window(), **group_self)))
        )
        save_synced_rows(twitch)
        return stored["timeBasedDrops"][0]["id"]

    def rows_by_id():
        saved = report_rows(twitch, tmp_path)
        assert saved == report_rows(twitch)
        return {
            drop_id: (row["status"], row["current_minutes_watched"])
            for drop_id, row in saved.items()
        }

    assert listed(minutes=59) == "group-watch#0"
    assert listed(minutes=3, grants=1) == "group-watch#1"
    # Its minutes are in, and it is left in progress.
    assert rows_by_id() == {
        "group-watch#0": ("in_progress", 60),
        "group-watch#1": ("in_progress", 3),
    }

    assert listed(minutes=5, grants=2) == "group-watch#2"
    assert rows_by_id()["group-watch#1"] == ("in_progress", 60)

    assert listed(status="CLAIMED", minutes=60, grants=3) == "group-watch#2"
    assert rows_by_id() == {
        "group-watch#0": ("captured", 60),
        "group-watch#1": ("captured", 60),
        "group-watch#2": ("captured", 60),
    }


def test_repeats_toward_one_reward_are_captured_when_its_claim_is_accepted(
    monkeypatch, tmp_path
):
    # No listing need follow the claim: nothing is left to watch for.
    twitch = report_twitch(monkeypatch, tmp_path)
    gql, _ = channel_listing()
    twitch.gql = gql

    def listed(**group_self):
        twitch._Twitch__store_listed_watch_rewards(
            [convert(all_repeats_group(progress(window=open_window(), **group_self)))]
        )
        save_synced_rows(twitch)

    listed(minutes=59)
    listed(minutes=58, grants=1)
    listed(minutes=57, grants=2)
    assert gql.claims == []

    listed(status="CLAIMABLE", minutes=60, grants=3)

    assert gql.claims == ["viewer-1#quest-1#group-watch"]
    rows = report_rows(twitch, tmp_path)
    assert {drop_id: row["status"] for drop_id, row in rows.items()} == {
        "group-watch#0": "captured",
        "group-watch#1": "captured",
        "group-watch#2": "captured",
    }


def test_repeat_toward_one_reward_counted_before_its_row_gets_none(
    monkeypatch, tmp_path
):
    # A row written for it would be one of an earned reward.
    twitch = report_twitch(monkeypatch, tmp_path)
    for group_self in (
        progress(minutes=59, window=open_window()),
        progress(minutes=3, grants=1, window=open_window()),
    ):
        twitch._Twitch__remember_watch_reward_campaign(
            convert(all_repeats_group(group_self))
        )

    assert report_rows(twitch) == {}


def test_repeat_waiting_to_be_claimed_gets_no_row_as_earned(monkeypatch, tmp_path):
    twitch = report_twitch(monkeypatch, tmp_path)
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=59, window=open_window())))
    )

    twitch._Twitch__remember_watch_reward_campaign(
        convert(
            watch_group(
                progress(status="CLAIMABLE", minutes=60, grants=1, window=open_window())
            )
        )
    )

    assert report_rows(twitch) == {}


def test_row_left_in_progress_by_an_earlier_session_is_finished(monkeypatch, tmp_path):
    # The miner was restarted between the repeat's last listing and the one
    # that showed it counted: the first record of the new session shows the
    # next repeat, and the saved row is all that is left of the earlier one.
    (tmp_path / "drops_by_category.json").write_text(
        json.dumps(
            {
                "drops": [
                    {
                        "drop_id": "group-watch#0",
                        "category": "Example Game",
                        "item_name": "Daily Chest (repeat 1 of 6)",
                        "status": "in_progress",
                        "current_minutes_watched": 59,
                        "minutes_required": 60,
                        "percentage_progress": 98,
                    },
                    {
                        "drop_id": "another-drop",
                        "category": "Example Game",
                        "status": "in_progress",
                        "current_minutes_watched": 5,
                        "minutes_required": 60,
                    },
                ]
            }
        )
    )
    twitch = report_twitch(monkeypatch, tmp_path)

    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=60, grants=1, window=open_window())))
    )

    rows = report_rows(twitch, tmp_path)
    assert rows["group-watch#0"]["status"] == "captured"
    assert rows["group-watch#0"]["current_minutes_watched"] == 60
    assert rows["another-drop"]["status"] == "in_progress"


def test_finishing_earned_rows_reads_the_report_file_once_per_repeat(
    monkeypatch, tmp_path
):
    # A record is stored every couple of minutes while a group is watched.
    twitch = report_twitch(monkeypatch, tmp_path)
    (tmp_path / "drops_by_category.json").write_text(json.dumps({"drops": []}))
    opened = []
    real_open = open

    def counting_open(path, *args, **kwargs):
        opened.append(str(path))
        return real_open(path, *args, **kwargs)

    # The file is read in DropReport; an open of either module counts.
    monkeypatch.setattr(twitch_module, "open", counting_open, raising=False)
    monkeypatch.setattr(drop_report_module, "open", counting_open, raising=False)
    for _ in range(3):
        twitch._Twitch__remember_watch_reward_campaign(
            convert(watch_group(progress(minutes=60, grants=1, window=open_window())))
        )

    assert len(opened) == 1


def failed_row(drop_id="group-watch#0", minutes=59):
    return {
        "drop_id": drop_id,
        "category": "Example Game",
        "status": "failed",
        "failed_to_achieve": True,
        "current_minutes_watched": minutes,
        "minutes_required": 60,
    }


def test_row_written_as_failed_for_a_repeat_seen_earned_is_finished(
    monkeypatch, tmp_path
):
    # The sync copied the record at 59 minutes and wrote the row after the
    # window had closed, as failed; Twitch had counted the repeat meanwhile.
    twitch = report_twitch(monkeypatch, tmp_path)
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=59, window=open_window())))
    )
    (tmp_path / "drops_by_category.json").write_text(
        json.dumps({"drops": [failed_row()]})
    )

    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=60, grants=1, window=open_window())))
    )

    row = report_rows(twitch, tmp_path)["group-watch#0"]
    assert (row["status"], row["failed_to_achieve"]) == ("captured", False)
    assert row["current_minutes_watched"] == 60


def test_stalled_write_of_finished_rows_does_not_hold_up_the_report_readers(
    monkeypatch, tmp_path
):
    # A listing marks the report's row of a counted repeat as earned and
    # saves the file, to a disk that does not answer. The main loop reads
    # the in-memory report every pass (#392): it does not wait for the disk,
    # and already sees the row finished.
    twitch = own_locks(report_twitch(monkeypatch, tmp_path))
    twitch.drops_report_file_lock = threading.RLock()
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=59, window=open_window())))
    )
    save_synced_rows(twitch)
    assert report_rows(twitch, tmp_path)["group-watch#0"]["status"] == "in_progress"
    real_replace = twitch_module.os.replace
    writing = threading.Event()
    finish = threading.Event()

    def stalled_replace(source, target):
        if not writing.is_set():
            writing.set()
            finish.wait(timeout=30)
        return real_replace(source, target)

    monkeypatch.setattr(twitch_module.os, "replace", stalled_replace)
    listing = threading.Thread(
        target=twitch._Twitch__remember_watch_reward_campaign,
        args=(
            convert(watch_group(progress(minutes=60, grants=1, window=open_window()))),
        ),
        daemon=True,
    )
    snapshots = []
    listing.start()
    try:
        assert writing.wait(timeout=5)
        reader = threading.Thread(
            target=lambda: snapshots.append(twitch.drop_report_snapshot()),
            daemon=True,
        )
        reader.start()
        reader.join(timeout=5)
        read_meanwhile = not reader.is_alive()
        still_writing = listing.is_alive()
    finally:
        finish.set()
    listing.join(timeout=5)

    assert not listing.is_alive()
    assert read_meanwhile and still_writing
    assert [row["status"] for row in snapshots[0].values()] == ["captured"]
    assert report_rows(twitch, tmp_path)["group-watch#0"]["status"] == "captured"


def test_row_an_earlier_session_left_as_failed_is_not_finished_by_the_count(
    monkeypatch, tmp_path
):
    # On the first record of a session the count is all there is to go by:
    # one repeat was earned. Should Twitch count a repeat when it is
    # claimed, that can be the second, after a first lost unclaimed.
    (tmp_path / "drops_by_category.json").write_text(
        json.dumps({"drops": [failed_row()]})
    )
    twitch = report_twitch(monkeypatch, tmp_path)

    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=5, grants=1, window=open_window())))
    )

    row = report_rows(twitch, tmp_path)["group-watch#0"]
    assert (row["status"], row["failed_to_achieve"]) == ("failed", True)


def test_failed_snapshot_of_a_lost_repeat_is_saved_and_of_an_earned_one_is_not():
    def save(twitch, status):
        return twitch._Twitch__save_drop_snapshot_if_new(
            "group-watch#0|art", 59, status, lambda: None
        )

    # Lost waiting to be claimed: the count did not move, the next repeat
    # is being watched. Its last snapshot does say failed.
    lost = snapshot_twitch()
    for group_self in (
        progress(minutes=59, window=open_window()),
        progress(status="CLAIMABLE", minutes=60, window=open_window()),
        progress(minutes=3, window=open_window()),
    ):
        stored = lost._Twitch__remember_watch_reward_campaign(
            convert(watch_group(group_self))
        )
    assert stored["timeBasedDrops"][0]["id"] == "group-watch#1"
    assert save(lost, "in_progress") is False
    assert save(lost, "failed") is True

    # Counted by Twitch: a copy from before, looked at after the window
    # closed, says failed of a repeat that was earned.
    earned = snapshot_twitch()
    for group_self in (
        progress(minutes=59, window=open_window()),
        progress(minutes=60, grants=1, window=open_window()),
    ):
        earned._Twitch__remember_watch_reward_campaign(convert(watch_group(group_self)))
    assert save(earned, "failed") is False

    # Counted by Twitch before the miner claimed it: no record shows the
    # count go up after the claim, which alone says the repeat was earned.
    claimed = snapshot_twitch()
    for group_self in (
        progress(minutes=59, window=open_window()),
        progress(status="CLAIMABLE", minutes=60, grants=1, window=open_window()),
    ):
        stored = claimed._Twitch__remember_watch_reward_campaign(
            convert(watch_group(group_self))
        )
    assert stored["timeBasedDrops"][0]["id"] == "group-watch#0"
    claimed._Twitch__mark_drop_accepted(Drop(stored["timeBasedDrops"][0]))
    stored = claimed._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=3, grants=1, window=open_window())))
    )
    assert stored["timeBasedDrops"][0]["id"] == "group-watch#1"
    assert save(claimed, "failed") is False


def test_reward_group_that_still_needs_a_subscription_has_no_progress_row():
    # A row says the group is being earned by watching, which keeps the
    # channel in the Drops slot. Watching alone cannot earn this one.
    twitch = bare_twitch()
    needs_subs = watch_group(progress(minutes=5, window=open_window()))
    needs_subs["progressCriteria"]["requirements"]["subs"] = 2
    stored = twitch._Twitch__remember_watch_reward_campaign(convert(needs_subs))

    rows, _ = twitch._Twitch__watch_reward_progress_rows([stored])

    assert rows == {}
    plain = twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=5, window=open_window())))
    )
    rows, _ = twitch._Twitch__watch_reward_progress_rows([plain])
    assert [row[2] for row in rows["example-game"]] == ["group-watch#0"]


@pytest.mark.parametrize(
    "ends_in, status, failed",
    [
        (timedelta(hours=1), "in_progress", False),
        # Its minutes were in; the subscription it also needs was not.
        (timedelta(hours=-1), "failed", True),
    ],
)
def test_reward_that_needed_a_subscription_too_is_failed_once_its_time_is_up(
    monkeypatch, tmp_path, ends_in, status, failed
):
    twitch = report_twitch(monkeypatch, tmp_path)
    needs_subs = watch_group(progress(minutes=60), times=1)
    needs_subs["progressCriteria"]["requirements"]["subs"] = 2
    [drop] = convert(needs_subs)["timeBasedDrops"]
    drop["endAt"] = stamp(utc_now() + ends_in)

    twitch._Twitch__save_drop_snapshot_from_dict(
        drop,
        campaign_name_override="Launch Celebration",
        category_name_override="Example Game",
    )

    for rows in (report_rows(twitch), report_rows(twitch, tmp_path)):
        row = rows["group-watch"]
        assert (row["status"], row["failed_to_achieve"]) == (status, failed)
        assert row["current_minutes_watched"] == 60


def test_close_of_the_window_a_repeat_is_watched_in_is_waited_for():
    # Unfinished when its window closes, the repeat starts over in the next
    # one. With its channels offline by then, nothing else would look at the
    # category again before the ordinary refresh, hours later.
    twitch = bare_twitch()
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=5, window=open_window())))
    )

    assert twitch.watch_reward_pending_starts == {NOW + timedelta(hours=23)}


def test_group_due_when_the_campaign_ends_has_no_window_to_wait_for():
    twitch = bare_twitch()
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=5), times=1))
    )

    assert not getattr(twitch, "watch_reward_pending_starts", None)


def test_copy_from_before_a_window_started_over_stays_out_until_a_full_sync():
    # Only a full inventory sync renews the minute watcher's copy of a drop.
    # Until one has, its minutes are those of the window before.
    twitch = snapshot_twitch()
    for minutes in (40, 5):
        twitch._Twitch__remember_watch_reward_campaign(
            convert(watch_group(progress(minutes=minutes, window=open_window())))
        )
    details = twitch.watch_reward_campaigns["quest-1"]["_watch_reward"]
    details["restarted_at"] = {
        "group-watch#0": time.time() - DROP_FULL_INVENTORY_SYNC_SECONDS - 60
    }
    watched = SimpleNamespace(id="group-watch#0", current_minutes_watched=40)

    assert (
        twitch._Twitch__save_watched_drop_progress_if_new(watched, lambda: None) is None
    )
    assert WATCH_REWARD_STALE_COPY_SECONDS >= 2 * DROP_FULL_INVENTORY_SYNC_SECONDS


@pytest.mark.parametrize(
    "times, before, earned, drop_id",
    [
        # A single reward, and the last repeat of one: no later repeat
        # follows whose record would show this one earned.
        (
            1,
            lambda: progress(minutes=50),
            lambda: progress("CLAIMED", 60, grants=1),
            "group-watch",
        ),
        (
            6,
            lambda: progress(minutes=50, grants=5, window=open_window()),
            lambda: progress("CLAIMED", 60, grants=6, window=open_window()),
            "group-watch#5",
        ),
    ],
    ids=["single reward", "last repeat"],
)
def test_row_of_the_last_reward_twitch_counted_is_finished_without_a_sync(
    monkeypatch, tmp_path, times, before, earned, drop_id
):
    # The inventory sync writes an earned drop's row too, but not for a
    # campaign that has ended by the time it runs.
    twitch = report_twitch(monkeypatch, tmp_path)
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(before(), times=times))
    )
    save_synced_rows(twitch)
    assert report_rows(twitch, tmp_path)[drop_id]["status"] == "in_progress"

    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(earned(), times=times))
    )

    row = report_rows(twitch, tmp_path)[drop_id]
    assert (row["status"], row["current_minutes_watched"]) == ("captured", 60)


def test_earned_rows_are_finished_by_a_later_record_when_the_report_cannot_be_saved(
    monkeypatch, tmp_path
):
    twitch = report_twitch(monkeypatch, tmp_path)
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=59, window=open_window())))
    )
    save_synced_rows(twitch)
    earned = convert(watch_group(progress(minutes=60, grants=1, window=open_window())))
    real_replace = twitch_module.os.replace
    failures = [OSError("disk full")]

    def failing_once(source, target):
        if failures:
            raise failures.pop()
        return real_replace(source, target)

    monkeypatch.setattr(twitch_module.os, "replace", failing_once)

    # The record is stored all the same: its caller reads an error as a
    # listing that failed.
    stored = twitch._Twitch__remember_watch_reward_campaign(copy.deepcopy(earned))
    assert stored["timeBasedDrops"][0]["id"] == "group-watch#1"
    assert report_rows(twitch, tmp_path)["group-watch#0"]["status"] == "in_progress"

    twitch._Twitch__remember_watch_reward_campaign(copy.deepcopy(earned))

    assert report_rows(twitch, tmp_path)["group-watch#0"]["status"] == "captured"


def test_repeat_is_known_as_earned_as_soon_as_its_record_is_stored(
    monkeypatch, tmp_path
):
    # The sync holds a copy of the repeat from before it was counted, and
    # looks at it after its window closed: "failed". Between the record
    # being stored and the row being marked as earned, that snapshot passed
    # for a lost repeat's, and written after the mark it undid it for good.
    twitch = report_twitch(monkeypatch, tmp_path)
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=59, window=open_window())))
    )
    save_synced_rows(twitch)
    saved = []

    def save_copy_as_failed(self, campaign_id):
        saved.append(
            twitch._Twitch__save_drop_snapshot_if_new(
                "group-watch#0|copy", 59, "failed", lambda: None
            )
        )

    # What runs between the two.
    monkeypatch.setattr(
        Twitch, "_Twitch__publish_watch_reward_progress", save_copy_as_failed
    )
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=60, grants=1, window=open_window())))
    )

    assert saved == [False]
    assert report_rows(twitch, tmp_path)["group-watch#0"]["status"] == "captured"


def test_counted_repeat_gets_its_row_when_another_record_had_the_rows_marked(
    monkeypatch, tmp_path
):
    # Two threads store listings. The other one's record, stored between
    # this one being stored and its rows being marked, marks every row
    # known as earned, and knows nothing of the repeat this one saw counted
    # before it had a row.
    twitch = report_twitch(monkeypatch, tmp_path)
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=59, window=open_window())))
    )

    def other_record_marks_the_rows(self, campaign_id):
        twitch.watch_reward_finished_rows = twitch.watch_reward_earned_rows

    monkeypatch.setattr(
        Twitch, "_Twitch__publish_watch_reward_progress", other_record_marks_the_rows
    )
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=60, grants=1, window=open_window())))
    )

    assert report_rows(twitch, tmp_path)["group-watch#0"]["status"] == "captured"


def test_older_copy_of_a_group_the_listing_leaves_out_is_not_saved(
    monkeypatch, tmp_path
):
    # Twitch stops reporting progress on the group for a while. The sync's
    # copy of its earned repeat, from before it was counted, would be saved
    # as failed over the earned row, which is marked only once.
    twitch = report_twitch(monkeypatch, tmp_path)
    other = watch_group(progress(minutes=5), times=1, categories=[OTHER_CATEGORY])
    other["id"] = "group-other"
    for group_self in (
        progress(minutes=59, window=open_window()),
        progress(minutes=60, grants=1, window=open_window()),
    ):
        twitch._Twitch__remember_watch_reward_campaign(
            convert(watch_group(group_self), other)
        )
    stored = twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(None), other)
    )
    assert [drop["id"] for drop in stored["timeBasedDrops"]] == ["group-other"]
    assert report_rows(twitch, tmp_path)["group-watch#0"]["status"] == "captured"

    def save(status):
        return twitch._Twitch__save_drop_snapshot_if_new(
            "group-watch#0|copy", 59, status, lambda: None
        )

    assert save("failed") is False
    assert save("in_progress") is False


@pytest.mark.parametrize(
    "ends_in, retry_in",
    [
        # The usual wait would end after the campaign: its last minutes.
        (timedelta(minutes=5), timedelta(minutes=3)),
        # Already inside them: once a minute.
        (timedelta(seconds=150), timedelta(seconds=60)),
        # In the last minute a minute's wait would end after it too.
        (timedelta(seconds=40), timedelta(seconds=20)),
        (timedelta(hours=1), timedelta(seconds=WATCH_REWARD_PROGRESS_REFRESH_SECONDS)),
    ],
)
def test_claim_twitch_did_not_accept_is_tried_again_before_the_campaign_ends(
    monkeypatch, ends_in, retry_in
):
    twitch, _, _ = evaluation_twitch(
        watch_group(progress(status="CLAIMABLE", minutes=60), times=1)
    )
    twitch.gql.claim_drop_rewards = lambda instance_id: SimpleNamespace(
        status=None, errors=["service unavailable"]
    )
    evaluate(monkeypatch, twitch, [listing()])
    stored = twitch.watch_reward_campaigns["quest-1"]
    stored["endAt"] = stamp(utc_now() + ends_in)

    twitch._Twitch__retry_unaccepted_reward_claims("quest-1")

    # One moment a campaign: the one counted from its last try.
    [retry_at] = claim_retries(twitch).values()
    assert (retry_at - utc_now()).total_seconds() == pytest.approx(
        retry_in.total_seconds(), abs=3
    )
    assert retry_at < twitch._Twitch__parse_twitch_datetime(stored["endAt"])


def test_claim_twitch_did_not_accept_is_tried_again_without_a_streamer(monkeypatch):
    # Nothing is left to watch, so no campaign sync runs to send the claim
    # again, and the ordinary category refresh can come after the campaign
    # has ended.
    twitch, _, _ = evaluation_twitch(
        watch_group(progress(status="CLAIMABLE", minutes=60), times=1)
    )
    working_claim = twitch.gql.claim_drop_rewards
    twitch.gql.claim_drop_rewards = lambda instance_id: SimpleNamespace(
        status=None, errors=["service unavailable"]
    )

    evaluate(monkeypatch, twitch, [listing()])

    # Noted for the claim thread, once for the campaign, and not as a
    # moment that calls for the main loop.
    [retry_at] = claim_retries(twitch).values()
    assert (retry_at - utc_now()).total_seconds() == pytest.approx(
        WATCH_REWARD_PROGRESS_REFRESH_SECONDS, abs=5
    )
    assert not getattr(twitch, "watch_reward_pending_starts", None)

    # Accepted when the thread sends it again, it leaves nothing to come
    # back for.
    twitch.gql.claim_drop_rewards = working_claim
    claim_again_when_due(twitch)

    assert twitch.gql.claims == ["viewer-1#quest-1#group-watch"]
    assert claim_retries(twitch) == {}


def test_claim_the_evaluation_gets_accepted_leaves_no_retry(monkeypatch):
    twitch, _, _ = evaluation_twitch(
        watch_group(progress(status="CLAIMABLE", minutes=60), times=1)
    )
    working_claim = twitch.gql.claim_drop_rewards
    twitch.gql.claim_drop_rewards = lambda instance_id: SimpleNamespace(
        status=None, errors=["service unavailable"]
    )
    evaluate(monkeypatch, twitch, [listing()])
    assert claim_retries(twitch)

    twitch.gql.claim_drop_rewards = working_claim
    evaluate(monkeypatch, twitch, [listing()])

    assert twitch.gql.claims == ["viewer-1#quest-1#group-watch"]
    assert claim_retries(twitch) == {}


def test_claim_a_listing_sent_that_twitch_did_not_accept_is_tried_again(monkeypatch):
    # Found waiting to be claimed by a watched channel's listing, 40 seconds
    # before the campaign ends. The sync's next pass and the next listing
    # can both come after the end.
    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)
    accept = gql.claim_drop_rewards
    gql.claim_drop_rewards = lambda instance_id: SimpleNamespace(
        status=None, errors=["service unavailable"]
    )
    ends_at = utc_now() + timedelta(seconds=40)
    claimable = campaign_from_reward_groups(
        reward_campaign(watch_group(progress(status="CLAIMABLE", minutes=60), times=1))
        | {"endAt": stamp(ends_at)},
        now=NOW,
    )

    twitch._Twitch__store_listed_watch_rewards([claimable])

    [retry_at] = claim_retries(twitch).values()
    assert utc_now() < retry_at < ends_at

    # Accepted, there is nothing to come back for.
    gql.claim_drop_rewards = accept
    twitch._Twitch__store_listed_watch_rewards([copy.deepcopy(claimable)])

    assert gql.claims == ["viewer-1#quest-1#group-watch"]
    assert claim_retries(twitch) == {}


CLAIM_ID = "viewer-1#quest-1#group-watch"


def unlinked_game_tied_quest(monkeypatch, ends_in=None, group=None):
    """A Twitch whose channel listings hold a game-tied quest (#563) with a
    reward waiting to be claimed, and whose claims Twitch answers as
    needing a linked game account until answer["connected"] is set. Both
    clocks are the test's: clock["utc"] (whole seconds, as listings stamp
    them) and clock["monotonic"]. The quest ends ends_in (a timedelta)
    from now when given, else years from now; group(now) builds its
    reward group when given."""
    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )
    clock = {"utc": utc_now().replace(microsecond=0), "monotonic": 1_000.0}
    monkeypatch.setattr(twitch_module, "utc_now", lambda: clock["utc"])
    monkeypatch.setattr(twitch_module.time, "monotonic", lambda: clock["monotonic"])
    gql, _ = channel_listing()
    answer = {"connected": False}

    def claim(instance_id):
        gql.claims.append(instance_id)
        return SimpleNamespace(
            status="ELIGIBLE_FOR_ALL",
            errors=[],
            is_user_account_connected=answer["connected"],
        )

    gql.claim_drop_rewards = claim
    twitch = bare_twitch(gql)
    twitch.quest_participation = QuestParticipation()
    twitch.quest_participation.note_game_tied("quest-1", CATEGORY)
    quest = reward_campaign(
        group(clock["utc"])
        if group is not None
        else watch_group(progress(status="CLAIMABLE", minutes=60), times=1)
    )
    if ends_in is not None:
        quest["endAt"] = stamp(clock["utc"] + ends_in)
    claimable = campaign_from_reward_groups(quest, now=NOW)
    return twitch, gql, clock, answer, claimable


def link_warnings(caplog):
    return [
        record
        for record in caplog.records
        if getattr(record, "event", None) == Events.DROP_LINK_REQUIRED
    ]


def test_unlinked_game_tied_quest_claim_is_sent_again_by_itself(monkeypatch, caplog):
    # Twitch answers the claim with isUserAccountConnected false. No channel
    # listing comes after it: the claim thread alone sends it again.
    twitch, gql, clock, answer, claimable = unlinked_game_tied_quest(monkeypatch)

    with caplog.at_level(logging.INFO):
        twitch._Twitch__store_listed_watch_rewards([claimable])

    assert twitch._Twitch__game_tied_quest("quest-1") is True
    assert gql.claims == [CLAIM_ID]
    # Not accepted: the record keeps the claim ID to send it with.
    [drop] = twitch.watch_reward_campaigns["quest-1"]["timeBasedDrops"]
    assert drop["self"]["dropInstanceID"] == CLAIM_ID
    assert drop["self"].get("isClaimed") is not True
    assert not getattr(twitch, "accepted_drop_claims", None)
    # Not kept with the Drops' unlinked claims, whose cleanup reads only the
    # Drops inventory.
    assert not getattr(twitch, "unlinked_drop_claims", None)
    [warning] = link_warnings(caplog)
    assert "link your game account" in warning.getMessage()
    retry_at = clock["utc"] + timedelta(seconds=UNLINKED_CLAIM_RETRY_SECONDS)
    assert claim_retries(twitch) == {"quest-1": retry_at}

    # Not before its moment.
    clock["utc"] = retry_at - timedelta(seconds=1)
    clock["monotonic"] += UNLINKED_CLAIM_RETRY_SECONDS - 1
    twitch._Twitch__claim_stored_watch_reward_drops()
    assert gql.claims == [CLAIM_ID]

    # At it, and accepted now the account is linked.
    answer["connected"] = True
    clock["utc"] = retry_at
    clock["monotonic"] += 1
    with caplog.at_level(logging.INFO):
        twitch._Twitch__claim_stored_watch_reward_drops()

    assert gql.claims == [CLAIM_ID, CLAIM_ID]
    assert CLAIM_ID in twitch.accepted_drop_claims
    assert claim_retries(twitch) == {}
    assert len(link_warnings(caplog)) == 1


def test_unlinked_game_tied_quest_claim_is_not_sent_sooner_by_a_listing(
    monkeypatch, caplog
):
    # Drops inventory syncs that never list the quest (the inventory never
    # lists one) come and go first, for longer than a Drop missing from it
    # is kept for, then a channel listing still says the reward waits.
    twitch, gql, clock, _, claimable = unlinked_game_tied_quest(monkeypatch)
    with caplog.at_level(logging.INFO):
        twitch._Twitch__store_listed_watch_rewards([claimable])
    assert gql.claims == [CLAIM_ID]
    retry_at = clock["utc"] + timedelta(seconds=UNLINKED_CLAIM_RETRY_SECONDS)

    twitch._Twitch__reconcile_unlinked_claims([])
    clock["monotonic"] += UNLINKED_CLAIM_MISSING_GRACE_SECONDS + 60
    clock["utc"] += timedelta(seconds=UNLINKED_CLAIM_MISSING_GRACE_SECONDS + 60)
    twitch._Twitch__reconcile_unlinked_claims([])
    clock["monotonic"] += 3600
    clock["utc"] += timedelta(hours=1)
    with caplog.at_level(logging.INFO):
        twitch._Twitch__store_listed_watch_rewards([copy.deepcopy(claimable)])
        twitch._Twitch__claim_waiting_watch_rewards_by_deadline()

    assert gql.claims == [CLAIM_ID]
    assert claim_retries(twitch) == {"quest-1": retry_at}
    assert len(link_warnings(caplog)) == 1


def test_unlinked_game_tied_quest_claim_ending_soon_is_sent_again_before_its_end(
    monkeypatch, caplog
):
    # The quest ends in 30 minutes and its claim needs a linked account; the
    # user links at once. Held for the usual six hours, the claim would be
    # sent again only after the end, when the claim pass leaves the quest
    # out: the reward would never be claimed.
    twitch, gql, clock, answer, claimable = unlinked_game_tied_quest(
        monkeypatch, ends_in=timedelta(minutes=30)
    )
    ends_at = clock["utc"] + timedelta(minutes=30)
    with caplog.at_level(logging.INFO):
        twitch._Twitch__store_listed_watch_rewards([claimable])
    assert gql.claims == [CLAIM_ID]
    retry_at = ends_at - timedelta(minutes=5)
    assert claim_retries(twitch) == {"quest-1": retry_at}

    # Linked; a listing and the claim pass a minute before the moment still
    # leave the held claim be.
    answer["connected"] = True
    clock["utc"] = retry_at - timedelta(minutes=1)
    clock["monotonic"] += 24 * 60
    with caplog.at_level(logging.INFO):
        twitch._Twitch__store_listed_watch_rewards([copy.deepcopy(claimable)])
        twitch._Twitch__claim_stored_watch_reward_drops()
    assert gql.claims == [CLAIM_ID]
    assert claim_retries(twitch) == {"quest-1": retry_at}

    # At the moment, five minutes before the end, the claim thread sends it.
    clock["utc"] = retry_at
    clock["monotonic"] += 60
    with caplog.at_level(logging.INFO):
        twitch._Twitch__claim_stored_watch_reward_drops()

    assert gql.claims == [CLAIM_ID, CLAIM_ID]
    assert CLAIM_ID in twitch.accepted_drop_claims
    assert claim_retries(twitch) == {}


@pytest.mark.parametrize(
    ("ends_in", "held_for"),
    [
        # Days left: the usual six hours.
        (timedelta(days=3), timedelta(seconds=UNLINKED_CLAIM_RETRY_SECONDS)),
        # Five minutes before the end.
        (timedelta(minutes=30), timedelta(minutes=25)),
        # Never sooner than ten minutes, while the end is later than that.
        (timedelta(minutes=12), timedelta(minutes=10)),
        # Ten minutes would be past the end: a minute before it...
        (timedelta(minutes=8), timedelta(minutes=7)),
        # ...but no sooner than a minute from now.
        (timedelta(seconds=90), timedelta(seconds=60)),
    ],
)
def test_unlinked_game_tied_quest_claim_hold_ends_by_the_quest_end(
    monkeypatch, caplog, ends_in, held_for
):
    twitch, gql, clock, _, claimable = unlinked_game_tied_quest(
        monkeypatch, ends_in=ends_in
    )

    with caplog.at_level(logging.INFO):
        twitch._Twitch__store_listed_watch_rewards([claimable])

    assert gql.claims == [CLAIM_ID]
    assert claim_retries(twitch) == {"quest-1": clock["utc"] + held_for}


def test_unlinked_game_tied_quest_claim_is_sent_again_before_the_next_repeat(
    monkeypatch, caplog
):
    # The quest runs for years, but the repeat waiting to be claimed may not
    # be there to claim once the next opens, 40 minutes from now.
    def group(now):
        return watch_group(
            progress(
                status="CLAIMABLE",
                minutes=60,
                grants=1,
                window={
                    "startedAt": stamp(now + timedelta(minutes=40) - timedelta(days=1)),
                    "expiresAt": stamp(now + timedelta(minutes=40)),
                },
            )
        )

    twitch, gql, clock, _, claimable = unlinked_game_tied_quest(
        monkeypatch, group=group
    )

    with caplog.at_level(logging.INFO):
        twitch._Twitch__store_listed_watch_rewards([claimable])

    assert len(gql.claims) == 1
    assert claim_retries(twitch) == {"quest-1": clock["utc"] + timedelta(minutes=35)}


def refused_claim_twitch(monkeypatch, claimable):
    """A Twitch with the claimable campaign stored, whose claim Twitch
    refused, and the gql stub: gql.accept is a claim that goes through."""
    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)
    gql.accept = gql.claim_drop_rewards
    gql.claim_drop_rewards = lambda instance_id: SimpleNamespace(
        status=None, errors=["service unavailable"]
    )
    twitch._Twitch__store_listed_watch_rewards([claimable])
    return twitch, gql


def test_refused_claim_is_tried_again_before_the_next_repeat_opens(monkeypatch):
    # The campaign runs for years; the repeat waiting to be claimed may not
    # be there to claim once the next one has started, 40 seconds from now.
    opens = utc_now().replace(microsecond=0) + timedelta(seconds=40)
    twitch, _ = refused_claim_twitch(
        monkeypatch,
        convert(
            watch_group(
                progress(
                    status="CLAIMABLE",
                    minutes=60,
                    grants=1,
                    window={
                        "startedAt": stamp(opens - timedelta(hours=24)),
                        "expiresAt": stamp(opens),
                    },
                )
            )
        ),
    )

    # The claim again before the opening, on the claim thread. The opening
    # itself is the main loop's, for the category refresh.
    [retry_at] = claim_retries(twitch).values()
    assert utc_now() < retry_at < opens
    assert twitch.watch_reward_pending_starts == {opens}
    monkeypatch.setattr(twitch_module, "utc_now", lambda: opens + timedelta(seconds=1))
    assert twitch.take_opened_watch_reward_start() is True


def test_waiting_claims_are_sent_again_without_a_category_refresh(monkeypatch):
    # Only streamers are configured, or categories the campaign does not
    # count in: no refresh sends the claim again when its moment comes.
    twitch, gql = refused_claim_twitch(
        monkeypatch,
        convert(watch_group(progress(status="CLAIMABLE", minutes=60), times=1)),
    )
    gql.claim_drop_rewards = gql.accept

    claim_again_when_due(twitch)

    assert gql.claims == ["viewer-1#quest-1#group-watch"]
    assert "group-watch" in twitch.accepted_drop_ids

    # Nothing is waiting any more, and no moment is left to wait for.
    assert claim_retries(twitch) == {}
    claim_on_the_claim_thread(twitch)
    assert gql.claims == ["viewer-1#quest-1#group-watch"]


def test_waiting_claim_of_a_campaign_that_is_over_is_not_sent_again(monkeypatch):
    twitch, gql = refused_claim_twitch(
        monkeypatch,
        convert(watch_group(progress(status="CLAIMABLE", minutes=60), times=1)),
    )
    gql.claim_drop_rewards = gql.accept
    twitch.watch_reward_campaigns["quest-1"]["endAt"] = stamp(
        utc_now() - timedelta(minutes=1)
    )

    claim_again_when_due(twitch)

    assert gql.claims == []
    # Nor is its moment kept, to keep a thread waiting for nothing.
    assert claim_retries(twitch) == {}


def test_row_of_a_repeat_lost_waiting_to_be_claimed_is_not_finished(
    monkeypatch, tmp_path
):
    # Should Twitch count a repeat only when it is claimed, one whose claim
    # never went through is followed by the next with the count unchanged.
    # Its number is below the current one, but it was not earned.
    (tmp_path / "drops_by_category.json").write_text(
        json.dumps(
            {
                "drops": [
                    {
                        "drop_id": "group-watch#0",
                        "category": "Example Game",
                        "status": "failed",
                        "failed_to_achieve": True,
                        "current_minutes_watched": 59,
                        "minutes_required": 60,
                    }
                ]
            }
        )
    )
    twitch = report_twitch(monkeypatch, tmp_path)
    for group_self in (
        progress(minutes=59, window=open_window()),
        progress(status="CLAIMABLE", minutes=60, window=open_window()),
        progress(minutes=3, window=open_window()),
    ):
        stored = twitch._Twitch__remember_watch_reward_campaign(
            convert(watch_group(group_self))
        )

    assert stored["timeBasedDrops"][0]["id"] == "group-watch#1"
    row = report_rows(twitch, tmp_path)["group-watch#0"]
    assert (row["status"], row["failed_to_achieve"]) == ("failed", True)


def test_count_going_up_later_does_not_finish_the_row_of_a_lost_repeat(
    monkeypatch, tmp_path
):
    # Counted on the claim, repeat 1 was lost and repeat 2 earned: the count
    # of 1 says one repeat was earned, not that it was the first.
    def row(drop_id, status, minutes):
        return {
            "drop_id": drop_id,
            "category": "Example Game",
            "status": status,
            "failed_to_achieve": status == "failed",
            "current_minutes_watched": minutes,
            "minutes_required": 60,
        }

    (tmp_path / "drops_by_category.json").write_text(
        json.dumps({"drops": [row("group-watch#0", "failed", 59)]})
    )
    twitch = report_twitch(monkeypatch, tmp_path)
    for group_self in (
        progress(minutes=59, window=open_window()),
        progress(status="CLAIMABLE", minutes=60, window=open_window()),
        # The window ended with the claim not made: the next repeat.
        progress(minutes=58, window=open_window()),
    ):
        twitch._Twitch__remember_watch_reward_campaign(convert(watch_group(group_self)))
    save_synced_rows(twitch)
    assert report_rows(twitch, tmp_path)["group-watch#1"]["status"] == "in_progress"

    for group_self in (
        progress(status="CLAIMABLE", minutes=60, window=open_window()),
        progress(minutes=2, grants=1, window=open_window()),
    ):
        stored = twitch._Twitch__remember_watch_reward_campaign(
            convert(watch_group(group_self))
        )

    assert stored["timeBasedDrops"][0]["id"] == "group-watch#2"
    rows = report_rows(twitch, tmp_path)
    assert rows["group-watch#0"]["status"] == "failed"
    assert rows["group-watch#1"]["status"] == "captured"


def test_minutes_alone_do_not_report_a_reward_that_needs_a_subscription_as_earned(
    monkeypatch, tmp_path
):
    twitch = report_twitch(monkeypatch, tmp_path)
    needs_subs = watch_group(progress(minutes=60), times=1)
    needs_subs["progressCriteria"]["requirements"]["subs"] = 2
    twitch._Twitch__remember_watch_reward_campaign(convert(needs_subs))

    save_synced_rows(twitch)

    row = report_rows(twitch, tmp_path)["group-watch"]
    assert (row["status"], row["current_minutes_watched"]) == ("in_progress", 60)


def test_repeat_counted_toward_a_reward_that_comes_with_the_last_is_not_earned(
    caplog,
):
    # Twitch counts each repeat of such a group; the reward is earned, and
    # claimed, once all of them are in.
    def all_repeats(group_self):
        group = watch_group(group_self)
        group["progressCriteria"]["repeatableConfig"][
            "shouldCompleteAllRepeatsToEarn"
        ] = True
        return convert(group)

    twitch = bare_twitch()
    with caplog.at_level(logging.INFO, logger=twitch_module.__name__):
        for group_self in (
            progress(minutes=52, window=open_window()),
            progress(minutes=60, grants=1, window=open_window()),
        ):
            twitch._Twitch__remember_watch_reward_campaign(all_repeats(group_self))

    [record] = [r for r in caplog.records if r.levelno == logging.INFO]
    assert record.getMessage() == (
        "Launch Celebration - Daily Chest (repeat 1 of 6): counted, 1 of 6 "
        "repeats in; the reward comes with the last one"
    )
    assert record.event == Events.DROP_STATUS
    assert record.skip_telegram is True


def test_repeat_counted_and_waiting_to_be_claimed_is_not_logged_as_earned(caplog):
    # Twitch counted it with its minutes, and it has to be claimed: the
    # claim is not sent yet, and may be refused.
    records = remembered_lines(
        caplog,
        progress(minutes=52, window=open_window()),
        progress(status="CLAIMABLE", minutes=60, grants=1, window=open_window()),
    )

    assert [record.getMessage() for record in records] == [
        "Launch Celebration - Daily Chest (repeat 1 of 6): 60/60 minutes watched"
    ]
    assert records[0].event == Events.DROP_STATUS


def test_row_of_a_repeat_waiting_to_be_claimed_is_left_to_its_claim(
    monkeypatch, tmp_path
):
    twitch = report_twitch(monkeypatch, tmp_path)
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=52, window=open_window())))
    )
    save_synced_rows(twitch)

    twitch._Twitch__remember_watch_reward_campaign(
        convert(
            watch_group(
                progress(status="CLAIMABLE", minutes=60, grants=1, window=open_window())
            )
        )
    )

    row = report_rows(twitch, tmp_path)["group-watch#0"]
    assert (row["status"], row["current_minutes_watched"]) == ("in_progress", 52)


def test_claim_thread_that_could_not_be_started_has_the_claim_sent_again(
    monkeypatch,
):
    # No other listing need come before the campaign ends.
    class NoThreadLeft(InlineThread):
        def start(self):
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)
    monkeypatch.setattr(twitch_module, "Thread", NoThreadLeft)

    twitch._Twitch__store_listed_watch_rewards(
        [convert(watch_group(progress(status="CLAIMABLE", minutes=60), times=1))]
    )

    assert gql.claims == []
    [retry_at] = claim_retries(twitch).values()
    assert (retry_at - utc_now()).total_seconds() == pytest.approx(
        WATCH_REWARD_PROGRESS_REFRESH_SECONDS, abs=5
    )

    # No thread waits for that moment, so the main loop looks for it. Not
    # due yet, it starts nothing.
    monkeypatch.setattr(twitch_module, "Thread", InlineThread)
    twitch.start_unattended_watch_reward_claims()
    assert gql.claims == []

    # When it is, the loop has a thread started, which sends the claims.
    twitch.watch_reward_claim_retries["quest-1"] = utc_now() - timedelta(seconds=1)
    twitch.start_unattended_watch_reward_claims()

    assert gql.claims == ["viewer-1#quest-1#group-watch"]
    assert claim_retries(twitch) == {}


def test_claim_due_again_is_put_off_when_no_thread_can_be_started_for_it(
    monkeypatch,
):
    # Left due, it would have the main loop ask for a thread on every look.
    class NoThreadLeft(InlineThread):
        def start(self):
            raise RuntimeError("can't start new thread")

    twitch, gql = refused_claim_twitch(
        monkeypatch,
        convert(watch_group(progress(status="CLAIMABLE", minutes=60), times=1)),
    )
    gql.claim_drop_rewards = gql.accept
    twitch.watch_reward_claim_retries["quest-1"] = utc_now() - timedelta(seconds=1)
    monkeypatch.setattr(twitch_module, "Thread", NoThreadLeft)

    twitch.start_unattended_watch_reward_claims()

    assert gql.claims == []
    assert twitch.watch_reward_claim_thread is None
    [retry_at] = claim_retries(twitch).values()
    assert (retry_at - utc_now()).total_seconds() == pytest.approx(
        WATCH_REWARD_PROGRESS_REFRESH_SECONDS, abs=5
    )


def miner_between_passes(monkeypatch, twitch):
    """A miner around the Twitch given, whose wait for the next pass of
    its main loop is over at once."""
    miner = object.__new__(TwitchChannelPointsMiner)
    miner.twitch = twitch
    twitch.restart_requested = SimpleNamespace(wait=lambda seconds: False)
    monkeypatch.setattr(
        miner_module, "random", SimpleNamespace(uniform=lambda low, high: 0.01)
    )
    return miner


def test_main_loop_has_a_thread_started_for_a_claim_due_with_none_to_send_it(
    monkeypatch,
):
    # No thread could be had when the moment was noted, or the one that
    # waited is gone. The loop is the one thread sure to be there.
    twitch, gql = refused_claim_twitch(
        monkeypatch,
        convert(watch_group(progress(status="CLAIMABLE", minutes=60), times=1)),
    )
    gql.claim_drop_rewards = gql.accept
    twitch.watch_reward_claim_retries["quest-1"] = utc_now() - timedelta(seconds=1)
    assert twitch.watch_reward_claim_thread is None
    miner = miner_between_passes(monkeypatch, twitch)

    assert miner._TwitchChannelPointsMiner__wait_for_next_pass() is False

    assert gql.claims == ["viewer-1#quest-1#group-watch"]


def test_main_loop_wait_survives_an_error_looking_for_a_claim_due_again(
    monkeypatch, caplog
):
    def fail(self):
        raise KeyError("timeBasedDrops")

    monkeypatch.setattr(Twitch, "start_unattended_watch_reward_claims", fail)
    miner = miner_between_passes(monkeypatch, bare_twitch())

    with caplog.at_level(logging.ERROR):
        assert miner._TwitchChannelPointsMiner__wait_for_next_pass() is False

    assert "reward campaign claim to send again" in caplog.text


def test_main_loop_leaves_a_claim_due_again_to_the_thread_that_waits_for_it(
    monkeypatch,
):
    # The claim thread is there, about to send it: the loop neither sends
    # the claim itself nor takes the moment as a call for a category
    # refresh, which would send it once more.
    twitch, gql = refused_claim_twitch(
        monkeypatch,
        convert(watch_group(progress(status="CLAIMABLE", minutes=60), times=1)),
    )
    gql.claim_drop_rewards = gql.accept
    twitch.watch_reward_claim_retries["quest-1"] = utc_now() - timedelta(seconds=1)
    twitch.watch_reward_claim_thread = HeldThread(target=None)
    started = list(InlineThread.started)
    miner = miner_between_passes(monkeypatch, twitch)

    assert miner._TwitchChannelPointsMiner__wait_for_next_pass() is False
    scheduled = time.time() + 3600
    refresh_at = miner._TwitchChannelPointsMiner__refresh_for_opened_reward_window
    assert refresh_at(scheduled) == scheduled

    assert twitch.watch_reward_start_due() is False
    assert gql.claims == []
    assert InlineThread.started == started
    assert list(claim_retries(twitch)) == ["quest-1"]


def test_no_thread_is_started_for_a_claim_to_send_again_once_the_miner_stops(
    monkeypatch,
):
    twitch, _ = refused_claim_twitch(
        monkeypatch,
        convert(watch_group(progress(status="CLAIMABLE", minutes=60), times=1)),
    )
    started = list(InlineThread.started)
    twitch.running = False

    twitch._Twitch__retry_unaccepted_reward_claims("quest-1")
    twitch.watch_reward_claim_retries["quest-1"] = utc_now() - timedelta(seconds=1)
    twitch.start_unattended_watch_reward_claims()

    assert InlineThread.started == started


def eventually(condition, seconds=5.0) -> bool:
    """Whether the condition comes true within the seconds given. For what
    another thread is about to do."""
    until = time.monotonic() + seconds
    while not condition():
        if time.monotonic() >= until:
            return False
        time.sleep(0.002)
    return True


@pytest.fixture
def real_claim_thread(monkeypatch):
    """Claims run on a real thread, which waits for the moments it is to
    send a refused claim again. `ahead` moves the miner's clock on to bring
    such a moment about; `started` holds the threads started; `twitches`
    are stopped when the test is over."""
    clock = SimpleNamespace(ahead=timedelta(0), started=[], twitches=[])

    class CountedThread(threading.Thread):
        def start(self):
            # The report writer ends once the rows are written: not counted
            # (see REPORT_WRITER).
            if self.name != REPORT_WRITER:
                clock.started.append(self)
            super().start()

    monkeypatch.setattr(twitch_module, "Thread", CountedThread)
    monkeypatch.setattr(
        Twitch, "_Twitch__wait_for_reward_claim_retry", REAL_CLAIM_RETRY_WAIT
    )
    # How often the waiting thread reads the clock.
    monkeypatch.setattr(twitch_module, "WATCH_REWARD_CLAIM_STOP_CHECK_SECONDS", 0.005)
    monkeypatch.setattr(twitch_module, "utc_now", lambda: utc_now() + clock.ahead)
    yield clock
    for twitch in clock.twitches:
        twitch.running = False
    for thread in clock.started:
        thread.join(timeout=5)


def refusing_gql():
    """A gql stub that refuses every claim, and the claims it was sent.
    gql.accept is a claim that goes through."""
    gql, _ = channel_listing()
    gql.accept = gql.claim_drop_rewards
    sent = []

    def refuse(instance_id):
        sent.append(instance_id)
        return SimpleNamespace(status=None, errors=["service unavailable"])

    gql.claim_drop_rewards = refuse
    return gql, sent


def waiting_claim_thread(monkeypatch, clock):
    """A Twitch whose claim thread has had the claim of quest-1 refused and
    is to send it again, with the gql stub and the claims sent so far."""
    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )
    gql, sent = refusing_gql()
    twitch = bare_twitch(gql)
    clock.twitches.append(twitch)
    twitch._Twitch__store_listed_watch_rewards(
        [convert(watch_group(progress(status="CLAIMABLE", minutes=60), times=1))]
    )
    assert eventually(lambda: len(sent) == 1 and claim_retries(twitch))
    return twitch, gql, sent


def test_claim_thread_sends_a_refused_claim_again_with_no_main_loop_to_ask(
    monkeypatch, real_claim_thread
):
    # No main loop runs here: it may be busy for longer than the reward
    # has left. The thread that sent the claim waits for the moment itself.
    twitch, _, sent = waiting_claim_thread(monkeypatch, real_claim_thread)
    [thread] = real_claim_thread.started

    real_claim_thread.ahead = timedelta(
        seconds=WATCH_REWARD_PROGRESS_REFRESH_SECONDS - 30
    )
    time.sleep(0.05)
    assert thread.is_alive()
    assert len(sent) == 1

    real_claim_thread.ahead = timedelta(
        seconds=WATCH_REWARD_PROGRESS_REFRESH_SECONDS + 1
    )
    assert eventually(lambda: len(sent) == 2)
    assert sent == ["viewer-1#quest-1#group-watch"] * 2

    # Refused again, it is waited for again, by the same thread. The main
    # loop was never called for.
    assert eventually(lambda: bool(claim_retries(twitch)))
    assert thread.is_alive()
    assert real_claim_thread.started == [thread]
    assert not getattr(twitch, "watch_reward_pending_starts", None)


def test_claim_thread_is_started_to_wait_for_a_claim_another_had_refused(
    monkeypatch, real_claim_thread
):
    # The campaign sync's pass, say, on its own thread. The claim thread it
    # starts waits for the moment: it does not send the claim again at once.
    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )
    gql, sent = refusing_gql()
    twitch = bare_twitch(gql)
    real_claim_thread.twitches.append(twitch)
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(status="CLAIMABLE", minutes=60), times=1))
    )

    twitch._Twitch__claim_waiting_watch_rewards_by_deadline()

    [thread] = real_claim_thread.started
    time.sleep(0.05)
    assert thread.is_alive()
    assert len(sent) == 1

    real_claim_thread.ahead = timedelta(
        seconds=WATCH_REWARD_PROGRESS_REFRESH_SECONDS + 1
    )
    assert eventually(lambda: len(sent) == 2)


def test_stopping_ends_a_claim_thread_that_waits_to_send_a_claim_again(
    monkeypatch, real_claim_thread
):
    # The shutdown joins the thread before it saves the report for the
    # last time: it is not kept waiting for a moment minutes off.
    twitch, _, sent = waiting_claim_thread(monkeypatch, real_claim_thread)
    [thread] = real_claim_thread.started
    assert thread.is_alive()

    twitch.running = False
    thread.join(timeout=5)

    assert not thread.is_alive()
    assert twitch.watch_reward_claim_thread is None
    # Nor is the claim sent when its moment comes.
    real_claim_thread.ahead = timedelta(
        seconds=WATCH_REWARD_PROGRESS_REFRESH_SECONDS + 1
    )
    twitch.start_unattended_watch_reward_claims()
    assert len(sent) == 1
    assert real_claim_thread.started == [thread]


def test_stopping_the_claim_workers_ends_a_claim_thread_that_waits(
    monkeypatch, real_claim_thread
):
    # As above, stopped by stop_drop_claim_workers() alone with `running`
    # still True (#569): the thread ends as every other claim thread does.
    twitch, _, sent = waiting_claim_thread(monkeypatch, real_claim_thread)
    [thread] = real_claim_thread.started
    assert thread.is_alive()
    twitch.running = True

    twitch.stop_drop_claim_workers()
    thread.join(timeout=5)

    assert twitch.running is True
    assert not thread.is_alive()
    assert twitch.watch_reward_claim_thread is None
    # Nor is the claim sent, or a thread started for it, when its moment
    # comes.
    real_claim_thread.ahead = timedelta(
        seconds=WATCH_REWARD_PROGRESS_REFRESH_SECONDS + 1
    )
    twitch.start_unattended_watch_reward_claims()
    assert len(sent) == 1
    assert real_claim_thread.started == [thread]


def test_reward_listed_while_the_claim_thread_waits_is_claimed_at_once(
    monkeypatch, real_claim_thread
):
    # The thread waits ten minutes to send a refused claim again. A reward
    # a channel lists meanwhile is not held up behind that.
    twitch, gql, _ = waiting_claim_thread(monkeypatch, real_claim_thread)
    [thread] = real_claim_thread.started
    gql.claim_drop_rewards = gql.accept
    claimable = progress(status="CLAIMABLE", minutes=60, window=open_window())

    twitch._Twitch__store_listed_watch_rewards([other_campaign(claimable)])

    # The pass it asks for sends every waiting claim.
    assert eventually(lambda: len(gql.claims) == 2)
    assert set(gql.claims) == {
        "viewer-1#quest-2#group-two",
        "viewer-1#quest-1#group-watch",
    }
    assert real_claim_thread.ahead == timedelta(0)
    # With nothing left to claim or to send again, the thread ends.
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert twitch.watch_reward_claim_thread is None
    assert claim_retries(twitch) == {}
    assert real_claim_thread.started == [thread]


def test_claim_thread_ends_when_another_gets_the_claim_it_waited_to_send_again(
    monkeypatch, real_claim_thread
):
    twitch, gql, _ = waiting_claim_thread(monkeypatch, real_claim_thread)
    [thread] = real_claim_thread.started
    gql.claim_drop_rewards = gql.accept

    # The campaign sync's pass, say.
    twitch._Twitch__claim_waiting_watch_rewards_by_deadline()

    assert gql.claims == ["viewer-1#quest-1#group-watch"]
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert twitch.watch_reward_claim_thread is None
    assert real_claim_thread.started == [thread]


def test_sooner_claim_moment_noted_ends_the_wait_of_the_claim_thread(
    monkeypatch, real_claim_thread
):
    # Noted on its own, with nothing asking the thread to start or wake
    # (#382): the thread waiting for a later moment sends it when it is due.
    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )
    gql, sent = refusing_gql()
    twitch = bare_twitch(gql)
    real_claim_thread.twitches.append(twitch)
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(status="CLAIMABLE", minutes=60), times=1))
    )
    waits = []
    waiting = threading.Event()

    def wait_seen(self, retry_at, wake):
        waits.append(retry_at)
        waiting.set()
        return REAL_CLAIM_RETRY_WAIT(self, retry_at, wake)

    monkeypatch.setattr(Twitch, "_Twitch__wait_for_reward_claim_retry", wait_seen)
    later = utc_now() + timedelta(seconds=10 * WATCH_REWARD_PROGRESS_REFRESH_SECONDS)
    with twitch_module._watch_reward_lock(twitch):
        twitch._Twitch__reward_claim_retries()["quest-1"] = later
    twitch._Twitch__start_reward_claim_thread()
    [thread] = real_claim_thread.started
    assert waiting.wait(5)
    assert waits == [later]

    assert twitch._Twitch__note_reward_claim_retry("quest-1") is True
    sooner = claim_retries(twitch)["quest-1"]
    assert sooner < later

    real_claim_thread.ahead = timedelta(
        seconds=WATCH_REWARD_PROGRESS_REFRESH_SECONDS + 1
    )
    assert eventually(lambda: len(sent) == 1)
    assert sent == ["viewer-1#quest-1#group-watch"]
    assert real_claim_thread.started == [thread]


def failing_claim_pass(monkeypatch, before_failing=None):
    """Have the next claim pass fail with a RuntimeError, after it has
    called `before_failing`, if given. Passes after it run as usual."""
    claim_pass = Twitch._Twitch__claim_waiting_watch_rewards_by_deadline
    failed = []

    def fail_once(self, tried=None):
        if failed:
            return claim_pass(self, tried)
        failed.append(True)
        if before_failing is not None:
            before_failing(self)
        raise RuntimeError("claim pass failed")

    monkeypatch.setattr(
        Twitch, "_Twitch__claim_waiting_watch_rewards_by_deadline", fail_once
    )


def claim_thread_fails_on_its_pass(twitch):
    """Run the claim thread, started for a claim due again, through a pass
    that fails (see failing_claim_pass)."""
    twitch.watch_reward_claim_thread = HeldThread(target=None)
    with pytest.raises(RuntimeError, match="claim pass failed"):
        twitch._Twitch__claim_stored_watch_reward_drops()
    assert twitch.watch_reward_claim_thread is None


def test_claim_due_again_is_put_off_when_the_claim_pass_fails(monkeypatch):
    # The thread took the moment off the list for its pass (#383). Lost
    # with it, nothing would send the claim again; put back due, the main
    # loop would start a thread for it at once, and again on each failure.
    twitch, gql = refused_claim_twitch(
        monkeypatch,
        convert(watch_group(progress(status="CLAIMABLE", minutes=60), times=1)),
    )
    gql.claim_drop_rewards = gql.accept
    twitch.watch_reward_claim_retries["quest-1"] = utc_now() - timedelta(seconds=1)
    failing_claim_pass(monkeypatch)

    claim_thread_fails_on_its_pass(twitch)

    assert gql.claims == []
    [retry_at] = claim_retries(twitch).values()
    assert (retry_at - utc_now()).total_seconds() == pytest.approx(
        WATCH_REWARD_PROGRESS_REFRESH_SECONDS, abs=5
    )
    started = list(InlineThread.started)
    twitch.start_unattended_watch_reward_claims()
    assert InlineThread.started == started

    # When it is due, the main loop has a thread started that sends it.
    twitch.watch_reward_claim_retries["quest-1"] = utc_now() - timedelta(seconds=1)
    twitch.start_unattended_watch_reward_claims()

    assert len(InlineThread.started) == len(started) + 1
    assert gql.claims == ["viewer-1#quest-1#group-watch"]
    assert claim_retries(twitch) == {}
    assert twitch.watch_reward_claim_thread is None


def test_claim_refused_during_a_failing_pass_keeps_the_moment_noted_then(
    monkeypatch,
):
    twitch, gql = refused_claim_twitch(
        monkeypatch,
        convert(watch_group(progress(status="CLAIMABLE", minutes=60), times=1)),
    )
    twitch.watch_reward_claim_retries["quest-1"] = utc_now() - timedelta(seconds=1)
    clock = SimpleNamespace(ahead=timedelta(0), noted=[])
    monkeypatch.setattr(twitch_module, "utc_now", lambda: utc_now() + clock.ahead)
    claim_pass = Twitch._Twitch__claim_waiting_watch_rewards_by_deadline

    def refused_then_fail(self):
        claim_pass(self)
        clock.noted.append(claim_retries(self).get("quest-1"))
        # Put off from here, the moment would be a minute later.
        clock.ahead = timedelta(seconds=60)

    failing_claim_pass(monkeypatch, refused_then_fail)

    claim_thread_fails_on_its_pass(twitch)

    [noted] = clock.noted
    assert noted is not None
    assert claim_retries(twitch) == {"quest-1": noted}


def test_claim_taken_for_a_failing_pass_with_nothing_left_to_claim_is_dropped(
    monkeypatch,
):
    twitch, gql = refused_claim_twitch(
        monkeypatch,
        convert(watch_group(progress(status="CLAIMABLE", minutes=60), times=1)),
    )
    gql.claim_drop_rewards = gql.accept
    twitch.watch_reward_claim_retries["quest-1"] = utc_now() - timedelta(seconds=1)
    claim_pass = Twitch._Twitch__claim_waiting_watch_rewards_by_deadline
    failing_claim_pass(monkeypatch, lambda self: claim_pass(self))

    claim_thread_fails_on_its_pass(twitch)

    assert gql.claims == ["viewer-1#quest-1#group-watch"]
    assert claim_retries(twitch) == {}


def test_claim_noted_by_another_while_a_failed_pass_puts_it_back_is_kept(
    monkeypatch,
):
    # Noted by another thread after the failed thread let go of the lock and
    # before it put the moment back: that moment stands, not one put off.
    twitch, gql = refused_claim_twitch(
        monkeypatch,
        convert(watch_group(progress(status="CLAIMABLE", minutes=60), times=1)),
    )
    twitch.watch_reward_claim_retries["quest-1"] = utc_now() - timedelta(seconds=1)
    failing_claim_pass(monkeypatch)
    noted_by_another = utc_now() + timedelta(seconds=5)
    note = Twitch._Twitch__note_reward_claim_retry
    calls = []

    def noted_meanwhile(self, campaign_id, **kwargs):
        if not calls:
            with twitch_module._watch_reward_lock(self):
                self._Twitch__reward_claim_retries()[campaign_id] = noted_by_another
        calls.append(campaign_id)
        return note(self, campaign_id, **kwargs)

    monkeypatch.setattr(Twitch, "_Twitch__note_reward_claim_retry", noted_meanwhile)

    claim_thread_fails_on_its_pass(twitch)

    assert calls == ["quest-1"]
    assert claim_retries(twitch) == {"quest-1": noted_by_another}


def requested_claim_twitch(monkeypatch):
    """A Twitch with a claimable campaign stored and nothing noted to send
    again, whose claim pass is asked for as a listing asks for it, and the
    gql stub, which accepts claims."""
    twitch, gql = refused_claim_twitch(
        monkeypatch,
        convert(watch_group(progress(status="CLAIMABLE", minutes=60), times=1)),
    )
    gql.claim_drop_rewards = gql.accept
    twitch.watch_reward_claim_retries.clear()
    twitch.watch_reward_claim_requested = True
    return twitch, gql


def test_pass_requested_during_a_failing_pass_runs_later_without_a_listing(
    monkeypatch,
):
    # A listing asked for a pass while the thread's pass ran, saw the thread
    # at work and started none (#512). Nothing else is noted to send again.
    twitch, gql = requested_claim_twitch(monkeypatch)
    started = list(InlineThread.started)

    def listing_requests_a_pass(self):
        assert self._Twitch__start_reward_claim_thread(requested=True) is True
        assert InlineThread.started == started

    failing_claim_pass(monkeypatch, listing_requests_a_pass)

    claim_thread_fails_on_its_pass(twitch)

    # Put off as after a refusal, so the main loop does not start a thread
    # for it at once.
    assert twitch.watch_reward_claim_requested is False
    [retry_at] = claim_retries(twitch).values()
    assert (retry_at - utc_now()).total_seconds() == pytest.approx(
        WATCH_REWARD_PROGRESS_REFRESH_SECONDS, abs=5
    )
    twitch.start_unattended_watch_reward_claims()
    assert InlineThread.started == started
    assert gql.claims == []

    # When it is due, the main loop has a thread started that sends it.
    ahead = timedelta(seconds=WATCH_REWARD_PROGRESS_REFRESH_SECONDS + 1)
    monkeypatch.setattr(twitch_module, "utc_now", lambda: utc_now() + ahead)
    twitch.start_unattended_watch_reward_claims()

    assert len(InlineThread.started) == len(started) + 1
    assert gql.claims == ["viewer-1#quest-1#group-watch"]
    assert claim_retries(twitch) == {}
    assert twitch.watch_reward_claim_thread is None
    assert twitch.watch_reward_claim_requested is False


def test_pass_requested_during_a_pass_that_always_fails_is_put_off_each_time(
    monkeypatch,
):
    # Each pass fails, and each time a listing asks for another meanwhile:
    # the main loop runs it about once a refusal's wait, not over and over.
    twitch, gql = requested_claim_twitch(monkeypatch)
    clock = SimpleNamespace(ahead=timedelta(0))
    monkeypatch.setattr(twitch_module, "utc_now", lambda: utc_now() + clock.ahead)
    passes = []

    def requested_then_fail(self, tried=None):
        passes.append(clock.ahead)
        self._Twitch__start_reward_claim_thread(requested=True)
        raise ValueError("claim pass failed")

    monkeypatch.setattr(
        Twitch, "_Twitch__claim_waiting_watch_rewards_by_deadline", requested_then_fail
    )
    twitch.watch_reward_claim_thread = HeldThread(target=None)
    with pytest.raises(ValueError, match="claim pass failed"):
        twitch._Twitch__claim_stored_watch_reward_drops()

    for second in range(1, 3 * WATCH_REWARD_PROGRESS_REFRESH_SECONDS + 1):
        clock.ahead = timedelta(seconds=second)
        try:
            twitch.start_unattended_watch_reward_claims()
        except ValueError:
            pass

    # The first pass, then one a refusal's wait after each failure.
    assert 2 <= len(passes) <= 4
    assert gql.claims == []
    assert twitch.watch_reward_claim_thread is None
    assert claim_retries(twitch)


def test_pass_requested_after_a_failed_thread_let_go_is_kept_for_its_own_thread(
    monkeypatch,
):
    # A listing asks for a pass once the failed thread has cleared itself,
    # while it notes the moment for the pass asked for during its own: the
    # listing starts its own thread, which keeps the listing's request.
    twitch, gql = requested_claim_twitch(monkeypatch)
    failing_claim_pass(
        monkeypatch,
        lambda self: self._Twitch__start_reward_claim_thread(requested=True),
    )
    note = Twitch._Twitch__note_reward_claim_retry
    calls = []

    def listing_meanwhile(self, campaign_id, **kwargs):
        if not calls:
            monkeypatch.setattr(twitch_module, "Thread", HeldThread)
            assert self._Twitch__start_reward_claim_thread(requested=True) is True
        calls.append(campaign_id)
        return note(self, campaign_id, **kwargs)

    monkeypatch.setattr(Twitch, "_Twitch__note_reward_claim_retry", listing_meanwhile)
    started = list(InlineThread.started)
    twitch.watch_reward_claim_thread = HeldThread(target=None)

    with pytest.raises(RuntimeError, match="claim pass failed"):
        twitch._Twitch__claim_stored_watch_reward_drops()

    assert calls == ["quest-1"]
    [listing_thread] = InlineThread.started[len(started) :]
    assert isinstance(listing_thread, HeldThread)
    assert twitch.watch_reward_claim_thread is listing_thread
    assert twitch.watch_reward_claim_requested is True
    assert list(claim_retries(twitch)) == ["quest-1"]


def test_claim_to_send_again_is_not_dropped_for_a_record_replaced_meanwhile(
    monkeypatch,
):
    # The category evaluation, say, finds nothing of the campaign waiting to
    # be claimed and so has nothing to send again. Before it has acted on
    # that, a channel listing stores the reward as claimable, its claim is
    # refused and the moment to send it again is noted. That moment belongs
    # to the record now stored, not to the one the evaluation read.
    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )
    twitch = bare_twitch()
    twitch._Twitch__remember_watch_reward_campaign(
        convert(watch_group(progress(minutes=30, window=open_window()), times=1))
    )
    assert claim_retries(twitch) == {}
    claimable = convert(watch_group(progress(status="CLAIMABLE", minutes=60), times=1))
    # As a listing stores it: with the ID its claim is sent under.
    claimable["timeBasedDrops"][0]["self"]["dropInstanceID"] = "claim-id"
    evaluation = threading.current_thread()
    listed = threading.Event()
    seen = []

    def listing_stores_the_reward_and_its_claim_is_refused():
        with twitch_module._watch_reward_lock(twitch):
            twitch.watch_reward_campaigns["quest-1"] = claimable
        seen.append(twitch._Twitch__note_reward_claim_retry("quest-1"))
        listed.set()

    listing_thread = threading.Thread(
        target=listing_stores_the_reward_and_its_claim_is_refused
    )
    is_open = Twitch._Twitch__is_open_drop_campaign

    def record_is_read(self, campaign):
        if threading.current_thread() is evaluation and not listing_thread.ident:
            # The evaluation has its record. The listing gets its turn here
            # if it can have one: not while the record is being decided on.
            listing_thread.start()
            listed.wait(0.2)
        return is_open(self, campaign)

    monkeypatch.setattr(Twitch, "_Twitch__is_open_drop_campaign", record_is_read)

    assert twitch._Twitch__note_reward_claim_retry("quest-1") is False

    listing_thread.join(timeout=5)
    assert seen == [True]
    assert list(claim_retries(twitch)) == ["quest-1"]


def test_claim_thread_that_could_not_be_started_does_not_block_the_next_one(
    monkeypatch,
):
    class NoThreadLeft(InlineThread):
        def start(self):
            raise RuntimeError("can't start new thread")

    gql, _ = channel_listing(
        watch_group(progress(status="CLAIMABLE", minutes=60, window=open_window()))
    )
    twitch = bare_twitch(gql)
    monkeypatch.setattr(twitch_module, "Thread", NoThreadLeft)

    # The listing itself is not failed by it.
    [campaign], _, _ = twitch._Twitch__get_campaigns_from_channel_id("1")
    assert campaign["timeBasedDrops"][0]["_reward_group"]["claimable"] is True
    assert gql.claims == []

    monkeypatch.setattr(twitch_module, "Thread", InlineThread)
    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )
    twitch._Twitch__get_campaigns_from_channel_id("1")

    assert gql.claims == ["viewer-1#quest-1#group-watch"]


# The campaign sync between two refreshes of its campaigns (#371).

campaign_module = importlib.import_module(
    "TwitchChannelPointsMiner.classes.entities.Campaign"
)
drop_module = importlib.import_module("TwitchChannelPointsMiner.classes.entities.Drop")


def ordinary_campaign(minutes=0):
    """A Drop campaign as the dashboard, its details and the inventory list
    it."""
    return {
        "id": "campaign-1",
        "game": {"id": "777", "displayName": "Example Game"},
        "name": "Example Campaign",
        "status": "ACTIVE",
        "allow": {"channels": None},
        "startAt": START_AT,
        "endAt": END_AT,
        "timeBasedDrops": [
            {
                "id": "drop-1",
                "name": "Reward",
                "benefitEdges": [{"benefit": {"name": "Skin"}}],
                "requiredMinutesWatched": 100,
                "startAt": START_AT,
                "endAt": END_AT,
                "self": {
                    "hasPreconditionsMet": True,
                    "currentMinutesWatched": minutes,
                    "dropInstanceID": None,
                    "isClaimed": False,
                },
            }
        ],
    }


def entity_state(campaign):
    """All a campaign entity and its drops hold."""
    return {
        **{
            slot: getattr(campaign, slot)
            for slot in Campaign.__slots__
            if slot != "drops"
        },
        "drops": [
            {slot: getattr(drop, slot) for slot in Drop.__slots__}
            for drop in campaign.drops
        ],
    }


class CampaignSyncLoop:
    """The real campaign sync loop, a pass a minute, on a clock the test
    moves. Its first pass refreshes the campaigns, and the next refresh is
    15 minutes on. What a pass asks of Twitch is recorded in `asked`."""

    def __init__(self, monkeypatch, twitch, campaigns_ids=("quest-1",)):
        self.twitch = twitch
        self.now = NOW
        self.seconds = 0
        self.passes = 0
        self.asked = []
        self.dashboard = []
        self.details = {}
        self.inventory = []
        self.before_pass = {}
        # By pass: the loop's campaigns, all they held, and the stream's.
        self.campaigns = []
        self.states = []
        self.stream_campaigns = []
        self.streamer = SimpleNamespace(
            username="quest-channel",
            channel_id="4242",
            is_online=True,
            is_watching=False,
            from_category=True,
            settings=SimpleNamespace(claim_drops=True),
            stream=SimpleNamespace(
                campaigns=[],
                campaigns_ids=list(campaigns_ids),
                game=dict(CATEGORY),
                game_name=lambda: CATEGORY["displayName"],
            ),
        )
        twitch.running = True
        twitch.prompt_claim_pass_lock = threading.Lock()
        twitch.campaign_details_withheld_streak = 0
        for name, request in list(vars(twitch.gql).items()):
            if callable(request):
                setattr(twitch.gql, name, self.recorded(name, request))
        twitch.gql.post_gql_request_batch_raw = self.campaign_details
        for module in (twitch_module, campaign_module, drop_module):
            monkeypatch.setattr(module, "utc_now", lambda: self.now)
        monkeypatch.setattr(time, "time", lambda: 1_700_000_000 + self.seconds)
        monkeypatch.setattr(time, "monotonic", lambda: 50_000 + self.seconds)
        sync_drop_progress = Twitch._Twitch__sync_drop_progress

        def synced(twitch, campaigns, *args):
            result = sync_drop_progress(twitch, campaigns, *args)
            self.synced = result[0]
            return result

        for name, stand_in in {
            "claim_all_drops_from_inventory": lambda twitch: None,
            "_Twitch__get_drops_dashboard": lambda twitch: self.drops_dashboard(),
            "_Twitch__get_inventory": lambda twitch: self.get_inventory(),
            "_Twitch__save_drop_snapshot_from_dict": lambda *args, **kwargs: None,
            "_Twitch__drop_variant_entries_from_drop": lambda twitch, drop: [],
            "_Twitch__sync_drop_progress": synced,
            "_Twitch__chuncked_sleep": lambda twitch, seconds, chunk_size=3: (
                self.slept()
            ),
        }.items():
            monkeypatch.setattr(Twitch, name, stand_in)

    def recorded(self, name, request):
        def asked(*args, **kwargs):
            self.asked.append((self.passes, name))
            return request(*args, **kwargs)

        return asked

    def drops_dashboard(self):
        self.asked.append((self.passes, "dashboard"))
        twitch_module._drops_dashboard_state.unavailable = False
        return copy.deepcopy(self.dashboard)

    def campaign_details(self, operation, requests):
        self.asked.append((self.passes, "details"))
        return [
            {
                "data": {
                    "user": {
                        "dropCampaign": copy.deepcopy(
                            self.details.get(request["variables"]["dropID"])
                        )
                    }
                }
            }
            for request in requests
        ]

    def get_inventory(self):
        self.asked.append((self.passes, "inventory"))
        return {"dropCampaignsInProgress": copy.deepcopy(self.inventory)}

    def slept(self):
        self.campaigns.append(list(self.synced))
        self.states.append([entity_state(campaign) for campaign in self.synced])
        self.stream_campaigns.append(list(self.streamer.stream.campaigns))
        self.passes += 1
        self.seconds += 60
        self.now += timedelta(seconds=60)
        if self.passes >= self.limit:
            self.twitch.running = False
        else:
            self.before_pass.get(self.passes, lambda: None)()

    def run(self, passes):
        self.limit = passes
        self.twitch.sync_campaigns([self.streamer])
        return self

    def asked_in(self, number):
        return [what for asked_in, what in self.asked if asked_in == number]

    def move_clock_before_pass(self, number, moment):
        self.before_pass[number] = lambda: setattr(self, "now", moment)


def list_on_a_channel(twitch, campaign_id="quest-1"):
    """File the stored campaign as a channel's check does for a campaign
    the channel lists with something to watch for."""
    twitch.advertised_drop_campaigns[campaign_id] = (
        twitch._Twitch__normalize_advertised_campaign(
            with_reward_category(
                twitch.watch_reward_campaigns[campaign_id], game_id=CATEGORY["id"]
            )
        )
    )


# When the repeat's next window opens, and a minute after: set for each
# test from NOW by window_opens_at, and None outside a test as NOW is.
OPENS_AT = None
OPENED = None


@pytest.fixture(autouse=True)
def window_opens_at(clock_at_test_start, monkeypatch):
    opens_at = NOW + timedelta(hours=1)
    monkeypatch.setitem(globals(), "OPENS_AT", opens_at)
    monkeypatch.setitem(globals(), "OPENED", opens_at + timedelta(minutes=1))


def waiting_repeat_twitch(monkeypatch, listed=True):
    """A Twitch that claimed the first repeat of a group, the next to be
    earned from OPENS_AT. The campaign was listed on a channel while the
    first was watched for."""
    twitch, _, _ = claimed_repeat_twitch(
        monkeypatch, OPENS_AT.replace(tzinfo=timezone.utc)
    )
    if listed:
        list_on_a_channel(twitch)
    return twitch


def waiting_repeat_loop(monkeypatch, listed=True):
    return CampaignSyncLoop(monkeypatch, waiting_repeat_twitch(monkeypatch, listed))


def drop_ids(campaigns):
    return [[drop.id for drop in campaign.drops] for campaign in campaigns]


def state_drop_ids(states):
    return [[drop["id"] for drop in state["drops"]] for state in states]


def test_repeat_whose_window_opens_between_refreshes_is_watched_from_the_next_sync(
    monkeypatch, caplog
):
    # The refresh found nothing to watch for and left the campaign out. The
    # next one is 15 minutes away.
    loop = waiting_repeat_loop(monkeypatch)
    loop.twitch.log_drop_checks = True
    loop.move_clock_before_pass(2, OPENED)

    with caplog.at_level(logging.DEBUG):
        loop.run(5)

    assert loop.stream_campaigns[:2] == [[], []]
    for watched in loop.stream_campaigns[2:]:
        [campaign] = watched
        assert campaign.game["id"] == CATEGORY["id"]
        assert [drop.id for drop in campaign.drops] == ["group-watch#1"]
        assert campaign.has_watchable_drops() is True
    # Without a word to Twitch: only the refresh asked it anything.
    assert [asked_in for asked_in, _ in loop.asked] == [0, 0]
    # Added once: the passes after it find the repeat there.
    [campaign] = loop.campaigns[2]
    assert loop.campaigns[4] == [campaign]
    assert loop.campaigns[4][0].drops[0] is campaign.drops[0]
    assert [
        record.getMessage()
        for record in caplog.records
        if "from this sync on" in record.getMessage()
    ] == [
        "[drops-check] reward campaign quest-1: watching for Daily Chest "
        "(repeat 2 of 6) from this sync on; opened since the campaigns were "
        "refreshed"
    ]


def two_group_listing(first, second):
    return convert(
        watch_group(first),
        watch_group(second) | {"id": "group-two", "name": "Weekly Chest"},
    )


def test_repeat_that_opens_is_added_to_the_campaign_the_sync_holds(monkeypatch):
    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)
    twitch._Twitch__store_listed_watch_rewards(
        [
            two_group_listing(
                progress(
                    status="CLAIMED",
                    minutes=60,
                    grants=1,
                    window=open_window(),
                    next_at=stamp(OPENS_AT),
                ),
                progress(minutes=12, window=open_window()),
            )
        ]
    )
    list_on_a_channel(twitch)
    loop = CampaignSyncLoop(monkeypatch, twitch)
    loop.move_clock_before_pass(1, OPENED)

    loop.run(2)

    assert state_drop_ids(loop.states[0]) == [["group-two#0"]]
    # In the order of the record, which is the order a refresh holds them
    # in, and beside the drop the campaign had: the same object, with the
    # progress the streams' views of it share.
    assert state_drop_ids(loop.states[1]) == [["group-watch#1", "group-two#0"]]
    assert loop.campaigns[1][0] is loop.campaigns[0][0]
    assert loop.campaigns[1][0].drops[1] is loop.stream_campaigns[0][0].drops[0]
    assert drop_ids(loop.stream_campaigns[0]) == [["group-two#0"]]
    assert drop_ids(loop.stream_campaigns[1]) == [["group-watch#1", "group-two#0"]]
    assert loop.asked_in(1) == []


def test_repeat_first_stored_after_the_refresh_reaches_the_stream_of_its_category(
    monkeypatch,
):
    # The refresh knew the first repeat only. The campaign it built says
    # which category each of its drops counts in, and the stream gets the
    # drops that count in its own.
    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)
    twitch._Twitch__store_listed_watch_rewards(
        [convert(watch_group(progress(minutes=12, window=open_window())))]
    )
    list_on_a_channel(twitch)
    loop = CampaignSyncLoop(monkeypatch, twitch)
    # Twitch counted the repeat by itself, and the next window has begun.
    loop.before_pass[1] = lambda: twitch._Twitch__store_listed_watch_rewards(
        [convert(watch_group(progress(minutes=0, grants=1, window=open_window())))]
    )

    loop.run(2)

    assert drop_ids(loop.stream_campaigns[0]) == [["group-watch#0"]]
    [campaign] = loop.stream_campaigns[1]
    watched_for = {drop.id: drop for drop in campaign.drops}["group-watch#1"]
    assert watched_for in campaign.watchable_drops()
    assert loop.asked_in(1) == []


def refreshed_at(monkeypatch, loop):
    """What a refresh made at the loop's last pass holds, from the records
    the loop's Twitch has."""
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)
    twitch.watch_reward_campaigns = copy.deepcopy(loop.twitch.watch_reward_campaigns)
    twitch.advertised_drop_campaigns = copy.deepcopy(
        loop.twitch.advertised_drop_campaigns
    )
    refresh = CampaignSyncLoop(monkeypatch, twitch)
    refresh.now = loop.now - timedelta(seconds=60)
    refresh.run(1)
    return refresh.states[0]


def test_campaign_added_between_refreshes_is_the_one_a_refresh_builds(monkeypatch):
    loop = waiting_repeat_loop(monkeypatch)
    loop.move_clock_before_pass(1, OPENED)
    loop.run(2)

    assert state_drop_ids(loop.states[1]) == [["group-watch#1"]]
    assert loop.states[1] == refreshed_at(monkeypatch, loop)


def test_repeat_added_to_a_held_campaign_leaves_it_as_a_refresh_builds_it(
    monkeypatch,
):
    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)
    twitch._Twitch__store_listed_watch_rewards(
        [
            two_group_listing(
                progress(
                    status="CLAIMED",
                    minutes=60,
                    grants=1,
                    window=open_window(),
                    next_at=stamp(OPENS_AT),
                ),
                progress(minutes=12, window=open_window()),
            )
        ]
    )
    list_on_a_channel(twitch)
    loop = CampaignSyncLoop(monkeypatch, twitch)
    loop.move_clock_before_pass(1, OPENED)
    loop.run(2)

    assert state_drop_ids(loop.states[1]) == [["group-watch#1", "group-two#0"]]
    assert loop.states[1] == refreshed_at(monkeypatch, loop)


def test_repeat_added_takes_the_place_of_the_one_before_it_in_the_campaign(
    monkeypatch,
):
    # The refresh built the campaign while the first repeat was watched
    # for. That one was claimed since, and the record has the next in its
    # place; the campaign still holds the first, at the minutes it had.
    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)
    window = open_window()

    def listed(group_self):
        twitch._Twitch__store_listed_watch_rewards([convert(watch_group(group_self))])

    listed(progress(minutes=50, window=window))
    list_on_a_channel(twitch)
    loop = CampaignSyncLoop(monkeypatch, twitch)
    loop.before_pass[1] = lambda: [
        listed(group_self)
        for group_self in (
            progress(status="CLAIMABLE", minutes=60, grants=1, window=window),
            progress(
                status="CLAIMED",
                minutes=60,
                grants=1,
                window=window,
                next_at=stamp(OPENS_AT),
            ),
        )
    ]
    loop.move_clock_before_pass(2, OPENED)

    loop.run(3)

    assert state_drop_ids(loop.states[1]) == [["group-watch#0"]]
    assert state_drop_ids(loop.states[2]) == [["group-watch#1"]]
    assert drop_ids(loop.stream_campaigns[2]) == [["group-watch#1"]]
    assert loop.asked_in(2) == []
    assert loop.states[2] == refreshed_at(monkeypatch, loop)


def test_campaign_the_dashboard_named_comes_back_without_a_channel_listing_it(
    monkeypatch,
):
    # The refresh took it on the dashboard's word, and would again.
    loop = waiting_repeat_loop(monkeypatch, listed=False)
    loop.dashboard = [listing()]
    loop.move_clock_before_pass(1, OPENED)

    loop.run(2)

    assert [drop_ids(watched) for watched in loop.stream_campaigns] == [
        [],
        [["group-watch#1"]],
    ]
    assert loop.asked_in(1) == []


def test_record_takes_the_place_of_the_campaign_as_twitch_details_it(monkeypatch):
    # Before any channel listed it, the refresh had the campaign from the
    # dashboard, with the details Twitch gives of it as a Drop campaign:
    # filed under a category of its own that no stream is in.
    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)
    loop = CampaignSyncLoop(monkeypatch, twitch)
    loop.dashboard = [listing()]
    loop.details["quest-1"] = ordinary_campaign() | {
        "id": "quest-1",
        "game": {"id": "509663", "displayName": "Special Events"},
    }

    def channel_lists_it():
        twitch._Twitch__store_listed_watch_rewards(
            [convert(watch_group(progress(minutes=12, window=open_window())))]
        )
        list_on_a_channel(twitch)

    loop.before_pass[1] = channel_lists_it

    loop.run(2)

    assert [campaign.reward_categories for campaign in loop.campaigns[0]] == [[]]
    assert loop.stream_campaigns[0] == []
    [campaign] = loop.campaigns[1]
    assert campaign.reward_categories != []
    assert drop_ids(loop.stream_campaigns[1]) == [["group-watch#0"]]
    assert loop.stream_campaigns[1][0].drops[0].current_minutes_watched == 12
    assert loop.asked_in(1) == []


@pytest.mark.parametrize("why", ["named as closed", "over", "not taken by a refresh"])
def test_campaign_a_refresh_would_not_take_is_not_added_between_refreshes(
    monkeypatch, why
):
    loop = waiting_repeat_loop(monkeypatch, listed=why != "not taken by a refresh")
    opened = OPENED
    if why == "named as closed":
        # By Twitch's account-wide listing, ahead of its end date.
        name_closed(loop.twitch)
    elif why == "over":
        loop.twitch.watch_reward_campaigns["quest-1"]["endAt"] = stamp(
            OPENS_AT + timedelta(seconds=30)
        )
    loop.move_clock_before_pass(1, opened)

    loop.run(3)

    assert loop.campaigns == [[], [], []]
    assert loop.stream_campaigns == [[], [], []]


@pytest.mark.parametrize(
    "by", ["the refresh's dashboard", "another listing", "a listing undone in the pass"]
)
def test_sync_stops_watching_for_a_quest_named_closed(monkeypatch, caplog, by):
    # Watched for from the record (the channel listed it), until an
    # account-wide listing names it as closed: the refresh's own dashboard,
    # or an evaluation's listing between refreshes.
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)
    twitch._Twitch__store_listed_watch_rewards(
        [convert(watch_group(progress(minutes=12, window=open_window())))]
    )
    list_on_a_channel(twitch)
    loop = CampaignSyncLoop(monkeypatch, twitch)
    if by == "the refresh's dashboard":
        loop.dashboard = [CLOSED_LISTINGS[0]]
    else:
        loop.before_pass[1] = lambda: name_closed(twitch)
    if by == "a listing undone in the pass":
        # A newer listing names it as open again while this pass reads the
        # progress: the pass still left it out as closed.
        sync_drop_progress = Twitch._Twitch__sync_drop_progress

        def reopened(self, campaigns, *args):
            if loop.passes == 1:
                self._Twitch__note_listing_word(
                    next(twitch_module._WATCH_REWARD_REQUEST_ORDER), [listing()]
                )
            return sync_drop_progress(self, campaigns, *args)

        monkeypatch.setattr(Twitch, "_Twitch__sync_drop_progress", reopened)

    with caplog.at_level(logging.INFO):
        loop.run(2)

    watched_first = [] if by == "the refresh's dashboard" else [["group-watch#0"]]
    assert drop_ids(loop.campaigns[0]) == watched_first
    assert drop_ids(loop.stream_campaigns[0]) == watched_first
    assert loop.campaigns[1] == [] and loop.stream_campaigns[1] == []
    stopped = [
        record.getMessage()
        for record in caplog.records
        if "Stopped watching" in record.getMessage()
    ]
    if by != "the refresh's dashboard":
        # Not "all drops were captured": 12 of its 60 minutes are in.
        [line] = stopped
        assert re.search(r"because .*' ended", line)
        assert "captured" not in line


def test_channel_offline_when_its_quest_closed_says_it_ended(monkeypatch, caplog):
    # The channel goes offline, the quest is named closed, and the channel
    # comes back still holding it from before.
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)
    twitch._Twitch__store_listed_watch_rewards(
        [convert(watch_group(progress(minutes=12, window=open_window())))]
    )
    list_on_a_channel(twitch)
    loop = CampaignSyncLoop(monkeypatch, twitch)

    def offline_and_closed():
        loop.streamer.is_online = False
        name_closed(twitch)

    loop.before_pass[1] = offline_and_closed
    loop.before_pass[2] = lambda: setattr(loop.streamer, "is_online", True)

    with caplog.at_level(logging.INFO):
        loop.run(3)

    assert drop_ids(loop.stream_campaigns[1]) == [["group-watch#0"]]
    assert loop.stream_campaigns[2] == []
    [line] = [
        record.getMessage()
        for record in caplog.records
        if "Stopped watching" in record.getMessage()
    ]
    assert re.search(r"because .*' ended", line)
    assert "captured" not in line


def test_channel_check_that_leaves_a_closed_quest_out_says_it_ended(
    monkeypatch, caplog
):
    # The channel's check, after the closure, leaves the stream no IDs: the
    # sync still takes the quest off the stream, with the reason.
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)
    twitch._Twitch__store_listed_watch_rewards(
        [convert(watch_group(progress(minutes=12, window=open_window())))]
    )
    list_on_a_channel(twitch)
    loop = CampaignSyncLoop(monkeypatch, twitch)

    def checked_after_the_closure():
        name_closed(twitch)
        loop.streamer.stream.campaigns_ids = []

    loop.before_pass[1] = checked_after_the_closure

    with caplog.at_level(logging.INFO):
        loop.run(2)

    assert drop_ids(loop.stream_campaigns[0]) == [["group-watch#0"]]
    assert loop.stream_campaigns[1] == []
    [line] = [
        record.getMessage()
        for record in caplog.records
        if "Stopped watching" in record.getMessage()
    ]
    assert re.search(r"because .*' ended", line)


def test_sync_does_not_say_it_stopped_a_channel_it_checks_again(monkeypatch, caplog):
    # The channel's check counted a Drop campaign the sync holds no record
    # of (its details were withheld) with the quest: whether anything is
    # left there is for the channel's next check to say.
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)
    twitch._Twitch__store_listed_watch_rewards(
        [convert(watch_group(progress(minutes=12, window=open_window())))]
    )
    list_on_a_channel(twitch)
    twitch.category_campaign_eligibility = {("example-game", "quest-channel"): (1, 2)}
    loop = CampaignSyncLoop(monkeypatch, twitch, ("quest-1", "drop-campaign"))
    refreshes = []
    loop.streamer.stream.request_refresh = lambda: refreshes.append(True)
    loop.before_pass[1] = lambda: name_closed(twitch)

    with caplog.at_level(logging.INFO):
        loop.run(2)

    assert loop.stream_campaigns[1] == []
    assert refreshes
    messages = [record.getMessage() for record in caplog.records]
    assert not [line for line in messages if "Stopped watching" in line]
    [line] = [line for line in messages if "checking the channel again" in line]
    assert "' ended on category channel quest-channel" in line
    assert "eligible" not in line


def test_sync_asks_for_the_check_it_says_it_makes(monkeypatch, caplog):
    # The channel's check after the closure left the quest out and kept a
    # Drop campaign the sync holds no record of.
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)
    twitch._Twitch__store_listed_watch_rewards(
        [convert(watch_group(progress(minutes=12, window=open_window())))]
    )
    list_on_a_channel(twitch)
    twitch.category_campaign_eligibility = {("example-game", "quest-channel"): (1, 1)}
    loop = CampaignSyncLoop(monkeypatch, twitch, ("quest-1", "drop-campaign"))
    refreshes = []
    loop.streamer.stream.request_refresh = lambda: refreshes.append(True)

    def checked_after_the_closure():
        name_closed(twitch)
        loop.streamer.stream.campaigns_ids = ["drop-campaign"]

    loop.before_pass[1] = checked_after_the_closure

    with caplog.at_level(logging.INFO):
        loop.run(2)

    assert loop.stream_campaigns[1] == []
    [line] = [
        record.getMessage()
        for record in caplog.records
        if "checking the channel again" in record.getMessage()
    ]
    assert refreshes


def test_refresh_that_no_longer_lists_a_quest_named_closed_says_it_ended(
    monkeypatch, caplog
):
    # Watched for until the next refresh, which finds neither the dashboard
    # nor a channel listing it: a listing named it as closed meanwhile.
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)
    twitch._Twitch__store_listed_watch_rewards(
        [convert(watch_group(progress(minutes=12, window=open_window())))]
    )
    list_on_a_channel(twitch)
    loop = CampaignSyncLoop(monkeypatch, twitch)

    def closed_before_the_refresh():
        twitch.advertised_drop_campaigns.clear()
        name_closed(twitch)

    loop.before_pass[15] = closed_before_the_refresh

    with caplog.at_level(logging.INFO):
        loop.run(16)

    assert [asked_in for asked_in, what in loop.asked if what == "dashboard"] == [
        0,
        15,
    ]
    assert drop_ids(loop.stream_campaigns[14]) == [["group-watch#0"]]
    assert loop.stream_campaigns[15] == []
    [line] = [
        record.getMessage()
        for record in caplog.records
        if "Stopped watching" in record.getMessage()
    ]
    assert re.search(r"because .*' ended", line)


def test_reward_the_account_has_the_badge_of_is_not_added_every_sync(
    monkeypatch, caplog
):
    # The sync takes such a drop out again: added back, it would come and go
    # with every pass.
    loop = waiting_repeat_loop(monkeypatch)
    loop.twitch.log_drop_checks = True
    monkeypatch.setattr(
        Twitch,
        "_Twitch__drop_badge_skip_reason",
        lambda self, campaign, drop: "badge already owned",
    )
    loop.move_clock_before_pass(1, OPENED)

    with caplog.at_level(logging.DEBUG):
        loop.run(3)

    assert loop.campaigns == [[], [], []]
    assert not [record for record in caplog.records if "quest-1" in record.getMessage()]


def drop_campaign_loop(monkeypatch, twitch):
    """A sync loop over a Drop campaign the dashboard names, on a watched
    channel that lists it and the reward campaign. Twitch reports a minute
    more of its drop with every pass."""
    loop = CampaignSyncLoop(monkeypatch, twitch, ("campaign-1", "quest-1"))
    loop.dashboard = [ordinary_campaign()]
    loop.details["campaign-1"] = ordinary_campaign()
    loop.inventory = [ordinary_campaign(minutes=3)]
    loop.streamer.is_watching = True
    twitch.gql.get_drop_current_session = loop.recorded(
        "session",
        lambda channel_id: SimpleNamespace(
            has_session=True,
            drop_id="drop-1",
            current_minutes_watched=3 + loop.passes,
            required_minutes_watched=100,
            errors=[],
        ),
    )
    return loop


@pytest.mark.parametrize("left", ["captured and closed", "closed", "captured"])
def test_sync_says_why_each_campaign_left_a_category_channel(monkeypatch, caplog, left):
    # The channel held a Drop campaign, a quest, or both. Before the next
    # pass the Drop campaign's drops are all captured, the quest is named
    # closed, or both: each is named with its own reason, and the quest is
    # never said to be captured nor the Drop campaign to have ended.
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)
    twitch._Twitch__store_listed_watch_rewards(
        [convert(watch_group(progress(minutes=12, window=open_window())))]
    )
    list_on_a_channel(twitch)
    loop = drop_campaign_loop(monkeypatch, twitch)
    held = {
        "captured and closed": ["campaign-1", "quest-1"],
        "closed": ["quest-1"],
        "captured": ["campaign-1"],
    }[left]
    loop.streamer.stream.campaigns_ids = list(held)

    def drops_captured_or_quest_closed():
        if "closed" in left:
            name_closed(twitch)
        if "captured" in left:
            for campaign in loop.synced:
                if campaign.id == "campaign-1":
                    for drop in campaign.drops:
                        drop.is_claimed = True

    loop.before_pass[1] = drops_captured_or_quest_closed

    with caplog.at_level(logging.INFO):
        loop.run(2)

    assert sorted(campaign.id for campaign in loop.stream_campaigns[0]) == held
    assert loop.stream_campaigns[1] == []
    messages = [record.getMessage() for record in caplog.records]
    assert not [line for line in messages if "checking the channel again" in line]
    [line] = [line for line in messages if "Stopped watching" in line]
    reason = line.split(" because ", 1)[1]
    captured = (
        "all drops were captured for Example Game drop campaign 'Example Campaign'"
    )
    ended = "drop campaign 'Launch Celebration' ended"
    if left == "captured and closed":
        assert reason.startswith(f"{captured} and ")
        assert re.search(rf"and .*{ended}", reason)
        assert "Launch Celebration" not in reason.split(" and ", 1)[0]
    elif left == "closed":
        assert re.search(rf"^.*{ended}", reason)
        assert "captured" not in reason
    else:
        assert reason.startswith(captured)
        assert "ended" not in reason and "Launch Celebration" not in reason


def second_campaign(minutes=0, **fields):
    """Another Drop campaign of the same game."""
    campaign = ordinary_campaign(minutes) | {
        "id": "campaign-2",
        "name": "Second Campaign",
        **fields,
    }
    campaign["timeBasedDrops"][0]["id"] = "drop-2"
    return campaign


def stopped_lines(caplog):
    return [
        record.getMessage()
        for record in caplog.records
        if "Stopped watching" in record.getMessage()
    ]


def stopped_line(caplog):
    [line] = stopped_lines(caplog)
    return line


@pytest.mark.parametrize(
    "game, campaigns_ids, line",
    [
        (
            OTHER_CATEGORY,
            ["other-campaign"],
            "quest-channel because it switched to Other Game and no longer offers "
            "Example Game drop campaign 'Example Campaign'",
        ),
        # The channel's game is applied before its campaigns are looked up:
        # the IDs can still be those of the game it left.
        (
            OTHER_CATEGORY,
            ["campaign-1"],
            "quest-channel because it switched to Other Game and no longer offers "
            "Example Game drop campaign 'Example Campaign'",
        ),
        (
            None,
            ["campaign-1"],
            "quest-channel for Unknown because it left the game and no longer offers "
            "Example Game drop campaign 'Example Campaign'",
        ),
        (
            CATEGORY,
            ["other-campaign"],
            "quest-channel for Example Game because its last check no longer lists "
            "Example Game drop campaign 'Example Campaign'",
        ),
    ],
    ids=["other game", "other game, IDs not looked up yet", "no game", "same game"],
)
def test_sync_does_not_call_a_campaign_the_channel_left_captured(
    monkeypatch, caplog, game, campaigns_ids, line
):
    # A few of the drop's 100 minutes are in: it goes on on other channels.
    gql, _ = channel_listing()
    loop = drop_campaign_loop(monkeypatch, bare_twitch(gql))
    loop.streamer.stream.campaigns_ids = ["campaign-1"]

    def channel_left_the_campaign():
        loop.streamer.stream.game = game
        loop.streamer.stream.campaigns_ids = list(campaigns_ids)

    loop.before_pass[1] = channel_left_the_campaign

    with caplog.at_level(logging.INFO):
        loop.run(2)

    assert [campaign.id for campaign in loop.stream_campaigns[0]] == ["campaign-1"]
    assert loop.stream_campaigns[1] == []
    # Still the sync's, for the channels that offer it.
    assert [campaign.id for campaign in loop.campaigns[1]] == ["campaign-1"]
    assert f"Stopped watching category channel {line}" in stopped_line(caplog)


def test_sync_names_captured_left_and_closed_campaigns_each_with_its_reason(
    monkeypatch, caplog
):
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)
    twitch._Twitch__store_listed_watch_rewards(
        [convert(watch_group(progress(minutes=12, window=open_window())))]
    )
    list_on_a_channel(twitch)
    loop = drop_campaign_loop(monkeypatch, twitch)
    loop.dashboard.append(second_campaign())
    loop.details["campaign-2"] = second_campaign()
    loop.inventory.append(second_campaign(minutes=5))
    loop.streamer.stream.campaigns_ids = ["campaign-1", "campaign-2", "quest-1"]

    def captured_left_and_closed():
        for campaign in loop.synced:
            if campaign.id == "campaign-1":
                for drop in campaign.drops:
                    drop.is_claimed = True
        name_closed(twitch)
        loop.streamer.stream.game = OTHER_CATEGORY
        loop.streamer.stream.campaigns_ids = ["other-campaign"]

    loop.before_pass[1] = captured_left_and_closed

    with caplog.at_level(logging.INFO):
        loop.run(2)

    assert sorted(campaign.id for campaign in loop.stream_campaigns[0]) == [
        "campaign-1",
        "campaign-2",
        "quest-1",
    ]
    assert loop.stream_campaigns[1] == []
    assert (
        "quest-channel because all drops were captured for Example Game drop "
        "campaign 'Example Campaign' and it switched to Other Game and no longer "
        "offers Example Game drop campaign 'Second Campaign' and "
        "Example Game drop campaign 'Launch Celebration' ended"
    ) in stopped_line(caplog)


@pytest.mark.parametrize("game", [CATEGORY, OTHER_CATEGORY], ids=["same", "other"])
@pytest.mark.parametrize(
    "why",
    [
        "claimed",
        "completed",
        "watched in full",
        "accepted_drop_ids",
        "restored_finished_drop_ids",
        "drop_inventory_finished_ids",
    ],
)
def test_sync_still_calls_a_finished_campaign_the_channel_left_captured(
    monkeypatch, caplog, why, game
):
    # The channel's check leaves a finished campaign out as well: that the
    # channel no longer lists it is not why it is no longer watched.
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)
    loop = drop_campaign_loop(monkeypatch, twitch)
    loop.streamer.stream.campaigns_ids = ["campaign-1"]

    def finished():
        if why == "completed":
            twitch.completed_drop_campaigns.add("campaign-1")
        elif why == "watched in full":
            twitch.gql.get_drop_current_session = lambda channel_id: SimpleNamespace(
                has_session=True,
                drop_id="drop-1",
                current_minutes_watched=100,
                required_minutes_watched=100,
                errors=[],
            )
            loop.inventory = [ordinary_campaign(minutes=100)]
        elif why == "claimed":
            loop.synced[0].drops[0].is_claimed = True
        else:
            # Known to be finished, while the sync's drop still has minutes
            # to go: the inventory has not shown the claim yet.
            setattr(twitch, why, frozenset({"drop-1"}))
        loop.streamer.stream.game = game
        loop.streamer.stream.campaigns_ids = ["other-campaign"]

    loop.before_pass[1] = finished

    with caplog.at_level(logging.INFO):
        loop.run(2)

    assert loop.stream_campaigns[1] == []
    assert (
        f"for {game['displayName']} because all drops were captured for "
        "Example Game drop campaign 'Example Campaign'"
    ) in stopped_line(caplog)


LINK_WAIT = "no drops are left to watch (some wait for a game account link)"
CAPTURED = "all drops were captured"


def listed_as_waiting_for_a_link(
    twitch, drop_id="drop-1", status="CLAIMABLE", campaign_id="campaign-1"
):
    """What a channel's listing of a finished drop leaves behind: claimable,
    with a game account to link."""
    twitch._Twitch__remember_finished_reward_groups(
        [
            {
                "id": campaign_id,
                "name": "Example Campaign",
                "endAt": END_AT,
                "timeBasedDrops": [
                    {
                        "id": drop_id,
                        "endAt": END_AT,
                        twitch_module.FINISHED_GROUP_KEY: {
                            "status": status,
                            "account_link_url": (
                                "https://example.test/link"
                                if status == "CLAIMABLE"
                                else None
                            ),
                        },
                    }
                ],
            }
        ]
    )


def claim_answered(
    twitch,
    connected,
    status="ELIGIBLE_FOR_ALL",
    instance="one",
    campaign_id="campaign-1",
):
    """The miner's claim of drop-1, answered so."""
    twitch.gql.claim_drop_rewards = lambda instance_id: SimpleNamespace(
        status=status, errors=[], is_user_account_connected=connected
    )
    twitch.accepted_drop_claims = getattr(twitch, "accepted_drop_claims", None) or {}
    twitch.claim_drop(
        SimpleNamespace(
            id="drop-1",
            name="Reward",
            drop_instance_id=instance,
            end_at=None,
            has_code_reward=lambda: False,
        ),
        campaign_link={"campaign_id": campaign_id, "connected": connected},
    )


def inventory_lists(twitch, *claimed, by_sync=True, **campaign):
    """An inventory read that lists an instance of drop-1 for each: claimed,
    not claimed, or claimed with "no ID". A sync that made it reconciles the
    refused claims with it; category discovery, say, doesn't."""
    [drop] = ordinary_campaign(minutes=100)["timeBasedDrops"]
    listed = (
        ordinary_campaign()
        | campaign
        | {
            "timeBasedDrops": [
                drop
                | {
                    "self": drop["self"]
                    | {
                        "isClaimed": is_claimed is not False,
                        "dropInstanceID": (
                            None if is_claimed == "no ID" else f"i{number}"
                        ),
                    }
                }
                for number, is_claimed in enumerate(claimed)
            ]
        }
    )
    twitch._Twitch__cache_drop_inventory_progress({"dropCampaignsInProgress": [listed]})
    if by_sync:
        twitch._Twitch__reconcile_unlinked_claims([listed])


@pytest.mark.parametrize("game", [CATEGORY, OTHER_CATEGORY], ids=["same", "other"])
@pytest.mark.parametrize(
    "happened, reason",
    [
        # Nothing but the listing.
        ([listed_as_waiting_for_a_link], LINK_WAIT),
        # The claim was accepted, and nothing delivered.
        ([listed_as_waiting_for_a_link, (claim_answered, False)], LINK_WAIT),
        ([(claim_answered, False)], LINK_WAIT),
        # Delivered, with no listing of the drop since.
        ([listed_as_waiting_for_a_link, (claim_answered, True)], CAPTURED),
        (
            [
                listed_as_waiting_for_a_link,
                (claim_answered, None, "DROP_INSTANCE_ALREADY_CLAIMED"),
            ],
            CAPTURED,
        ),
        (
            [
                listed_as_waiting_for_a_link,
                (claim_answered, False, "ELIGIBLE_FOR_ALL", "i0"),
                (inventory_lists, True),
            ],
            CAPTURED,
        ),
        (
            [
                (claim_answered, False, "ELIGIBLE_FOR_ALL", "i0"),
                (functools.partial(inventory_lists, by_sync=False), True),
            ],
            CAPTURED,
        ),
        ([listed_as_waiting_for_a_link, (inventory_lists, "no ID")], CAPTURED),
        ([(claim_answered, False), (inventory_lists, "no ID")], CAPTURED),
        (
            [
                (claim_answered, False, "ELIGIBLE_FOR_ALL", "i1"),
                (inventory_lists, "no ID", False),
            ],
            LINK_WAIT,
        ),
        (
            [
                (inventory_lists, "no ID"),
                (claim_answered, False, "ELIGIBLE_FOR_ALL", "i1"),
                (inventory_lists, "no ID", False),
            ],
            LINK_WAIT,
        ),
        # Twitch can leave the campaign's game out.
        (
            [
                listed_as_waiting_for_a_link,
                (functools.partial(inventory_lists, game=None), True),
            ],
            CAPTURED,
        ),
        # A claim sent without its campaign's ID is known by its drop.
        ([(claim_answered, False, "ELIGIBLE_FOR_ALL", "one", None)], LINK_WAIT),
        # Listed, not claimed.
        ([listed_as_waiting_for_a_link, (inventory_lists, False)], LINK_WAIT),
        # A repeatable drop: the earlier instance is not the one that waits,
        # whenever the inventory names it.
        (
            [
                (claim_answered, False, "ELIGIBLE_FOR_ALL", "i1"),
                (inventory_lists, True, False),
            ],
            LINK_WAIT,
        ),
        (
            [
                (claim_answered, False, "ELIGIBLE_FOR_ALL", "i1"),
                (inventory_lists, True),
            ],
            LINK_WAIT,
        ),
        (
            [
                (claim_answered, True),
                (claim_answered, False, "ELIGIBLE_FOR_ALL", "two"),
            ],
            LINK_WAIT,
        ),
        # The inventory has yet to show the claim that delivered it.
        (
            [
                listed_as_waiting_for_a_link,
                (claim_answered, True, "ELIGIBLE_FOR_ALL", "i0"),
                # However long it takes: the accepted claim is forgotten.
                lambda twitch: twitch.accepted_drop_claims.clear(),
                (inventory_lists, False),
            ],
            CAPTURED,
        ),
        (
            [
                (claim_answered, False),
                (listed_as_waiting_for_a_link, "drop-1", "CLAIMED"),
            ],
            CAPTURED,
        ),
        # No word of a link.
        ([(claim_answered, True)], CAPTURED),
    ],
    ids=[
        "listed",
        "listed, claim refused",
        "claim refused",
        "listed, delivered",
        "listed, claimed before",
        "refused, then claimed on Twitch",
        "refused, then claimed on Twitch, read by discovery",
        "listed, then claimed with no instance ID",
        "refused, then claimed with no instance ID",
        "refused, earlier instance with no ID",
        "delivered with no ID, next one refused",
        "listed, then claimed with no game",
        "refused, campaign not known",
        "listed, in the inventory",
        "refused, earlier instance claimed",
        "refused, only the earlier instance listed",
        "delivered, next one refused",
        "delivered, inventory lags",
        "refused, then listed as claimed",
        "delivered",
    ],
)
def test_sync_tells_a_drop_waiting_for_a_link_from_a_captured_one(
    monkeypatch, caplog, happened, reason, game
):
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)
    monkeypatch.setattr(
        Twitch, "_Twitch__save_drop_claim_analytics", lambda *args, **kwargs: None
    )
    loop = drop_campaign_loop(monkeypatch, twitch)
    loop.streamer.stream.campaigns_ids = ["campaign-1"]

    def finished():
        for step in happened:
            step, *args = step if isinstance(step, tuple) else (step,)
            step(twitch, *args)
        # The minutes are in, and the sync's copy of the drop lags.
        loop.inventory = [ordinary_campaign(minutes=100)]
        twitch.drop_inventory_finished_ids = frozenset({"drop-1"})
        loop.streamer.stream.game = game
        loop.streamer.stream.campaigns_ids = ["other-campaign"]

    loop.before_pass[1] = finished

    with caplog.at_level(logging.INFO):
        loop.run(2)

    assert loop.stream_campaigns[1] == []
    assert (
        f"for {game['displayName']} because {reason} for Example Game drop "
        "campaign 'Example Campaign'"
    ) in stopped_line(caplog)


@pytest.mark.parametrize(
    "delivered, reason", [(False, LINK_WAIT), (True, CAPTURED)], ids=["not", "is"]
)
def test_sync_knows_a_delivered_drop_on_a_channel_that_still_lists_its_campaign(
    monkeypatch, caplog, delivered, reason
):
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)
    loop = drop_campaign_loop(monkeypatch, twitch)
    loop.streamer.stream.campaigns_ids = ["campaign-1"]

    def finished():
        listed_as_waiting_for_a_link(twitch)
        if delivered:
            inventory_lists(twitch, True)

    loop.before_pass[1] = finished

    with caplog.at_level(logging.INFO):
        loop.run(2)

    assert loop.stream_campaigns[1] == []
    assert f"because {reason} for Example Game drop campaign" in stopped_line(caplog)


@pytest.mark.parametrize("game", [CATEGORY, OTHER_CATEGORY], ids=["same", "other"])
@pytest.mark.parametrize(
    "waits_in, reason", [("campaign-1", LINK_WAIT), ("campaign-2", CAPTURED)]
)
def test_sync_names_the_link_only_for_the_campaign_whose_drop_waits(
    monkeypatch, caplog, game, waits_in, reason
):
    # One drop waits for a link while the channel is watched for campaign-1's
    # other one, so the campaign the channel holds has lost it. campaign-2 is
    # not one the channel was watched for.
    waiting = {"id": "drop-waiting", "name": "Waiting"}

    def with_waiting_drop(campaign):
        if campaign["id"] == waits_in:
            campaign["timeBasedDrops"].append(
                copy.deepcopy(campaign["timeBasedDrops"][0]) | waiting
            )
        return campaign

    gql, _ = channel_listing()
    twitch = bare_twitch(gql)
    loop = drop_campaign_loop(monkeypatch, twitch)
    listed_as_waiting_for_a_link(twitch, "drop-waiting", campaign_id=waits_in)
    second = with_waiting_drop(second_campaign())
    second["timeBasedDrops"] = second["timeBasedDrops"][-1:]
    loop.dashboard = [with_waiting_drop(ordinary_campaign()), second]
    loop.details = {campaign["id"]: campaign for campaign in loop.dashboard}
    if waits_in == "campaign-1":
        twitch.drop_inventory_finished_ids = frozenset({"drop-2"})
        loop.streamer.stream.campaigns_ids = ["campaign-1"]
    else:
        loop.streamer.stream.campaigns_ids = ["campaign-1", "campaign-2"]

    def captured():
        [drop] = [
            drop
            for campaign in loop.synced
            for drop in campaign.drops
            if drop.id == "drop-1"
        ]
        drop.is_claimed = True
        loop.streamer.stream.game = game
        if game is OTHER_CATEGORY:
            loop.streamer.stream.campaigns_ids = ["other-campaign"]

    loop.before_pass[1] = captured

    with caplog.at_level(logging.INFO):
        loop.run(2)

    assert watched_ids(loop) == [["campaign-1"], []]
    if waits_in == "campaign-1":
        assert drop_ids(loop.stream_campaigns[0]) == [["drop-1"]]
    assert (
        f"because {reason} for Example Game drop campaign 'Example Campaign'"
        in stopped_line(caplog)
    )


def test_drop_delivered_while_the_reason_is_worked_out_is_not_said_to_wait(
    monkeypatch, caplog
):
    # A claim on another thread is accepted once the sync has begun to read
    # what waits.
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)
    loop = drop_campaign_loop(monkeypatch, twitch)
    loop.streamer.stream.campaigns_ids = ["campaign-1"]
    monkeypatch.setattr(
        Twitch, "_Twitch__save_drop_claim_analytics", lambda *args, **kwargs: None
    )
    refused_claims = Twitch._Twitch__unlinked_drop_claims_alive
    accepted = []

    def accepted_meanwhile(self, now):
        claims = refused_claims(self, now)
        if not accepted:
            accepted.append(True)
            claim_answered(twitch, True)
        return claims

    def finished():
        listed_as_waiting_for_a_link(twitch)
        monkeypatch.setattr(
            Twitch, "_Twitch__unlinked_drop_claims_alive", accepted_meanwhile
        )

    loop.before_pass[1] = finished

    with caplog.at_level(logging.INFO):
        loop.run(2)

    assert accepted
    assert f"because {CAPTURED} for Example Game drop campaign" in stopped_line(caplog)


def test_sync_knows_a_waiting_drop_whose_own_dates_are_over(monkeypatch, caplog):
    # A refresh takes it out of the sync's campaign as well, while the
    # channel is watched for the other drop.
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)
    loop = drop_campaign_loop(monkeypatch, twitch)
    listed_as_waiting_for_a_link(twitch, "drop-waiting")
    campaign = ordinary_campaign()
    campaign["timeBasedDrops"].append(
        copy.deepcopy(campaign["timeBasedDrops"][0])
        | {"id": "drop-waiting", "endAt": stamp(NOW + timedelta(minutes=10))}
    )
    loop.dashboard = [campaign]
    loop.details = {"campaign-1": campaign}
    loop.streamer.stream.campaigns_ids = ["campaign-1"]

    def captured():
        assert drop_ids(loop.synced) == [["drop-1"]]
        loop.synced[0].drops[0].is_claimed = True
        loop.streamer.stream.game = OTHER_CATEGORY
        loop.streamer.stream.campaigns_ids = ["other-campaign"]

    loop.before_pass[16] = captured

    with caplog.at_level(logging.INFO):
        loop.run(17)

    assert drop_ids(loop.campaigns[0]) == [["drop-1", "drop-waiting"]]
    assert f"because {LINK_WAIT} for Example Game drop campaign" in stopped_line(caplog)


@pytest.mark.parametrize(
    "then, reason",
    [
        (None, LINK_WAIT),
        ("accepted", CAPTURED),
        ("accepted meanwhile", CAPTURED),
        ("claimed on Twitch", CAPTURED),
        ("expired", CAPTURED),
        ("left out of the listing", LINK_WAIT),
    ],
)
def test_sync_does_not_call_a_quest_reward_held_for_a_link_captured(
    monkeypatch, caplog, then, reason
):
    # A game-tied quest's claim was answered as needing a linked account.
    twitch, _, clock, answer, claimable = unlinked_game_tied_quest(monkeypatch)
    twitch._Twitch__store_listed_watch_rewards(
        [convert(watch_group(progress(minutes=12), times=1))]
    )
    list_on_a_channel(twitch)
    loop = CampaignSyncLoop(monkeypatch, twitch)

    def accept():
        answer["connected"] = True
        loop.now += timedelta(days=1)
        twitch._Twitch__store_listed_watch_rewards([copy.deepcopy(claimable)])
        assert not twitch.watch_reward_unlinked_warned

    waiting_rewards = getattr(Twitch, "_Twitch__link_waiting_rewards", None)
    claimable_now = getattr(Twitch, "_Twitch__quest_reward_claimable", None)
    accepted = []

    def accepted_while_read(self, campaign_id, drop_id):
        # As the claim thread can, once the sync has looked the reward up.
        found = claimable_now(self, campaign_id, drop_id)
        if not accepted:
            accepted.append(drop_id)
            accept()
        return found

    def read_what_waits(self):
        with monkeypatch.context() as patched:
            patched.setattr(
                Twitch, "_Twitch__quest_reward_claimable", accepted_while_read
            )
            return waiting_rewards(self)

    def finished():
        twitch._Twitch__store_listed_watch_rewards([copy.deepcopy(claimable)])
        assert twitch.watch_reward_unlinked_holds

    def left():
        if then == "accepted":
            accept()
        elif then == "accepted meanwhile":
            monkeypatch.setattr(
                Twitch, "_Twitch__link_waiting_rewards", read_what_waits
            )
        elif then == "claimed on Twitch":
            twitch._Twitch__store_listed_watch_rewards(
                [convert(watch_group(progress("CLAIMED", 60, 1), times=1))]
            )
        elif then == "expired":
            twitch._Twitch__store_listed_watch_rewards(
                [convert(watch_group(progress("EXPIRED", 60), times=1))]
            )
        elif then == "left out of the listing":
            other = watch_group(progress("CLAIMED", 60, 1), times=1)
            twitch._Twitch__store_listed_watch_rewards(
                [convert(other | {"id": "group-other"})]
            )
            [stored] = twitch.watch_reward_campaigns.values()
            assert drop_ids([Campaign(stored)]) == [["group-other"]]
        loop.streamer.stream.game = OTHER_CATEGORY
        loop.streamer.stream.campaigns_ids = ["other-campaign"]

    loop.before_pass[1] = finished
    loop.before_pass[2] = left

    with caplog.at_level(logging.INFO):
        loop.run(3)

    assert bool(accepted) == (then == "accepted meanwhile")
    assert drop_ids(loop.stream_campaigns[1]) == [["group-watch"]]
    assert loop.stream_campaigns[2] == []
    assert f"because {reason} for " in stopped_line(caplog)


@pytest.mark.parametrize(
    "minutes_left, preconditions_met, reason",
    [
        (97, True, "its last check no longer lists"),
        (97, None, "its last check no longer lists"),
        (96, True, "there is not enough time left to finish"),
        (97, False, "an earlier drop has to be earned first in"),
    ],
)
def test_sync_says_why_a_drop_still_to_earn_cannot_be(
    monkeypatch, caplog, minutes_left, preconditions_met, reason
):
    # A channel's check also leaves out a campaign the channel lists, once
    # its drop can't be finished in time or needs another first: that says
    # nothing of what the channel offers. The drop has 97 minutes to go.
    gql, _ = channel_listing()
    loop = drop_campaign_loop(monkeypatch, bare_twitch(gql))
    loop.streamer.stream.campaigns_ids = ["campaign-1"]

    def left_out_by_the_check():
        [campaign] = loop.synced
        campaign.drops[0].end_at = loop.now + timedelta(minutes=minutes_left)
        # As the inventory answers from now on, for a pass that reads it.
        inventory = ordinary_campaign(minutes=3)
        inventory["timeBasedDrops"][0]["self"][
            "hasPreconditionsMet"
        ] = preconditions_met
        loop.inventory = [inventory]
        campaign.drops[0].has_preconditions_met = preconditions_met
        loop.streamer.stream.campaigns_ids = ["other-campaign"]

    loop.before_pass[1] = left_out_by_the_check

    with caplog.at_level(logging.INFO):
        loop.run(2)

    assert loop.synced[0].drops[0].current_minutes_watched == 3
    line = stopped_line(caplog)
    assert (
        f"quest-channel for Example Game because {reason} Example Game drop "
        "campaign 'Example Campaign'"
    ) in line


@pytest.mark.parametrize(
    "why, reason",
    [
        ("withheld", "the last campaign refresh left out"),
        ("ended", "there is not enough time left to finish"),
        ("captured", "all drops were captured for"),
    ],
)
def test_sync_says_why_a_campaign_a_refresh_left_out_is_not_watched(
    monkeypatch, caplog, why, reason
):
    # The channel lists it still; the refresh 15 minutes on has nothing of it.
    gql, _ = channel_listing()
    loop = drop_campaign_loop(monkeypatch, bare_twitch(gql))
    loop.streamer.stream.campaigns_ids = ["campaign-1"]

    def left_out_by_the_refresh():
        [drop] = loop.synced[0].drops
        assert drop.current_minutes_watched < 100
        if why == "ended":
            drop.end_at = loop.now
        elif why == "captured":
            drop.is_claimed = True
        loop.dashboard = []
        loop.inventory = []

    loop.before_pass[15] = left_out_by_the_refresh

    with caplog.at_level(logging.INFO):
        loop.run(16)

    assert "dashboard" in loop.asked_in(15)
    assert loop.campaigns[15] == [] and loop.stream_campaigns[15] == []
    assert (
        f"quest-channel for Example Game because {reason} Example Game drop "
        "campaign 'Example Campaign'"
    ) in stopped_line(caplog)


@pytest.mark.parametrize("window_left", [-1, 40], ids=["ended", "too short"])
@pytest.mark.parametrize("campaigns_ids", [["quest-1"], ["other-campaign"]])
@pytest.mark.parametrize(
    "finished, reason",
    [
        (False, "there is not enough time left to finish"),
        (True, "all drops were captured for"),
    ],
)
def test_sync_does_not_call_a_quest_drop_whose_window_ended_captured(
    monkeypatch, caplog, finished, reason, campaigns_ids, window_left
):
    # 12 of the 60 minutes are in when the window of the quest's only drop
    # ends, or a listing finds 40 minutes left of it and dates the drop from
    # the next window. The sync takes it out.
    window = {
        "startedAt": stamp(NOW - timedelta(hours=1)),
        "expiresAt": stamp(NOW + timedelta(hours=2)),
    }
    group = watch_group(progress(minutes=12, window=window))
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)
    twitch._Twitch__store_listed_watch_rewards([convert(group)])
    list_on_a_channel(twitch)
    loop = CampaignSyncLoop(monkeypatch, twitch)

    def window_ended():
        loop.now = NOW + timedelta(hours=2, minutes=-window_left)
        if window_left > 0:
            twitch._Twitch__store_listed_watch_rewards(
                [campaign_from_reward_groups(reward_campaign(group), now=loop.now)]
            )
            [drop] = twitch.watch_reward_campaigns["quest-1"]["timeBasedDrops"]
            assert drop["startAt"] == window["expiresAt"]
        # A full read of the inventory syncs the quest from its record.
        twitch.drop_full_inventory_loaded = False
        loop.streamer.stream.campaigns_ids = list(campaigns_ids)
        if finished:
            twitch.accepted_drop_ids = frozenset({"group-watch#0"})

    loop.before_pass[1] = window_ended

    with caplog.at_level(logging.INFO):
        loop.run(2)

    assert drop_ids(loop.stream_campaigns[0]) == [["group-watch#0"]]
    assert loop.stream_campaigns[1] == []
    assert (
        f"because {reason} Example Game drop campaign 'Launch Celebration'"
    ) in stopped_line(caplog)


def test_sync_gives_the_reason_of_the_check_it_left_the_campaign_on(
    monkeypatch, caplog
):
    # Another thread's check lists the campaign again once the sync has left
    # it out, before the line is logged. The next pass picks it up again.
    gql, _ = channel_listing()
    loop = drop_campaign_loop(monkeypatch, bare_twitch(gql))
    stream = loop.streamer.stream
    stream.campaigns_ids = ["campaign-1"]
    loop.before_pass[1] = lambda: setattr(stream, "campaigns_ids", ["other-campaign"])
    signature = Twitch._Twitch__campaign_signature

    def checked_meanwhile(self, campaigns):
        if loop.passes == 1:
            stream.campaigns_ids = ["campaign-1"]
        return signature(self, campaigns)

    monkeypatch.setattr(Twitch, "_Twitch__campaign_signature", checked_meanwhile)

    with caplog.at_level(logging.INFO):
        loop.run(3)

    assert [
        [campaign.id for campaign in watched] for watched in loop.stream_campaigns
    ] == [["campaign-1"], [], ["campaign-1"]]
    assert "because its last check no longer lists " in stopped_line(caplog)


def test_sync_says_a_channel_switched_away_from_a_quests_categories(
    monkeypatch, caplog
):
    # The quest is judged by the part the channel was watched for: it has
    # nothing of its own in the category the channel is in now.
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)
    twitch._Twitch__store_listed_watch_rewards(
        [convert(watch_group(progress(minutes=12, window=open_window())))]
    )
    list_on_a_channel(twitch)
    loop = CampaignSyncLoop(monkeypatch, twitch)

    def switched():
        loop.streamer.stream.game = OTHER_CATEGORY
        loop.streamer.stream.campaigns_ids = ["other-campaign"]

    loop.before_pass[1] = switched

    with caplog.at_level(logging.INFO):
        loop.run(2)

    assert drop_ids(loop.stream_campaigns[0]) == [["group-watch#0"]]
    assert loop.stream_campaigns[1] == []
    assert (
        "quest-channel because it switched to Other Game and no longer offers "
        "Example Game drop campaign 'Launch Celebration'"
    ) in stopped_line(caplog)


@pytest.mark.parametrize("campaigns_ids", [["quest-1"], ["other-campaign"]])
def test_sync_says_a_channel_switched_between_two_categories_of_a_quest(
    monkeypatch, caplog, campaigns_ids
):
    # The quest counts in both games by a drop each. The one the channel was
    # watched for still has minutes to go, and the other game's was claimed
    # and waits for its next window to open. The IDs are the old game's until
    # the channel's check has answered.
    claimed = progress("CLAIMED", 60, 1, open_window(), next_at=stamp(OPENS_AT))
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)
    twitch._Twitch__store_listed_watch_rewards(
        [
            convert(
                watch_group(progress(minutes=12, window=open_window())),
                watch_group(claimed, categories=[OTHER_CATEGORY])
                | {"id": "group-other"},
            )
        ]
    )
    list_on_a_channel(twitch)
    loop = CampaignSyncLoop(monkeypatch, twitch)

    def switched():
        loop.streamer.stream.game = OTHER_CATEGORY
        loop.streamer.stream.campaigns_ids = list(campaigns_ids)

    loop.before_pass[1] = switched

    with caplog.at_level(logging.INFO):
        loop.run(2)

    [quest] = loop.campaigns[1]
    assert drop_ids([quest]) == [["group-watch#0"]]
    # A quest of both games all the same.
    assert [category["id"] for category in quest.reward_categories] == ["777", "888"]
    assert drop_ids(loop.stream_campaigns[0]) == [["group-watch#0"]]
    assert loop.stream_campaigns[1] == []
    assert (
        "quest-channel because it switched to Other Game and no longer offers "
        "Example Game drop campaign 'Launch Celebration'"
    ) in stopped_line(caplog)


def checked_channel_loop(monkeypatch, answers):
    """A sync loop over a Drop campaign, on a channel with a real Stream.
    Before each pass of `answers`, the channel is in the game given and its
    real check runs; the channel's queries answer with the campaigns given,
    with no list for None, or fail."""
    current = [None]

    def channel_query(channel_id):
        if current[0] == "failed":
            raise RetryError("DropChannelCampaignsProgress", [])
        return SimpleNamespace(
            campaigns=copy.deepcopy(current[0] or []),
            campaigns_available=current[0] is not None,
        )

    twitch = bare_twitch(
        SimpleNamespace(
            get_channel_drop_campaigns_progress=channel_query,
            get_available_drops=channel_query,
        )
    )
    twitch.discovered_open_drop_campaigns = []
    loop = drop_campaign_loop(monkeypatch, twitch)
    stream = Stream()
    stream.game = dict(CATEGORY, name=CATEGORY["displayName"])
    stream.campaigns_ids = ["campaign-1"]
    loop.streamer.stream = stream

    def check(game, answer):
        stream.game = {} if game is None else dict(game, name=game["displayName"])
        current[0] = answer
        twitch._update_stream_campaigns(loop.streamer)

    for number, (game, answer) in answers.items():
        loop.before_pass[number] = functools.partial(check, game, answer)
    return loop


def watched_ids(loop):
    return [[campaign.id for campaign in held] for held in loop.stream_campaigns]


@pytest.mark.parametrize(
    "game, answer, line",
    [
        (
            OTHER_CATEGORY,
            [],
            "quest-channel because it switched to Other Game and no longer offers",
        ),
        (
            CATEGORY,
            [],
            "quest-channel for Example Game because its last check no longer lists",
        ),
        # Answered, with no list.
        (
            CATEGORY,
            None,
            "quest-channel for Example Game because its last check no longer lists",
        ),
        # The stream info says it: with no game nothing is asked, and a
        # failed query doesn't bring back a campaign of the game it left.
        (
            None,
            "failed",
            "quest-channel for Unknown because it left the game and no longer offers",
        ),
        (
            OTHER_CATEGORY,
            "failed",
            "quest-channel because it switched to Other Game and no longer offers",
        ),
    ],
    ids=["other game", "same game", "no list", "no game", "other game, failed"],
)
def test_sync_says_why_a_channel_left_with_no_campaigns_is_not_watched(
    monkeypatch, caplog, game, answer, line
):
    loop = checked_channel_loop(monkeypatch, {1: (game, answer)})

    with caplog.at_level(logging.INFO):
        loop.run(3)

    assert loop.streamer.stream.campaigns_ids == []
    # On the pass after the check, and once.
    assert watched_ids(loop) == [["campaign-1"], [], []]
    assert (
        f"Stopped watching category channel {line} Example Game drop campaign "
        "'Example Campaign'"
    ) in stopped_line(caplog)


def test_failed_channel_check_does_not_say_the_channel_stopped_being_watched(
    monkeypatch, caplog
):
    # Its requests failed twice, then the channel lists the campaign still:
    # nothing happened. The answer that lists nothing after that counts, also
    # when another failed check comes right after it.
    loop = checked_channel_loop(
        monkeypatch,
        {
            1: (CATEGORY, "failed"),
            2: (CATEGORY, "failed"),
            3: (CATEGORY, [ordinary_campaign()]),
            4: (CATEGORY, "failed"),
            5: (CATEGORY, []),
            6: (CATEGORY, "failed"),
        },
    )
    ids = []
    for number, check in list(loop.before_pass.items()):
        loop.before_pass[number] = lambda check=check: (
            check(),
            ids.append(loop.streamer.stream.campaigns_ids),
        )

    with caplog.at_level(logging.INFO):
        loop.run(7)

    assert ids == [[], [], ["campaign-1"], [], [], []]
    assert watched_ids(loop) == [["campaign-1"]] * 5 + [[], []]
    assert "because its last check no longer lists " in stopped_line(caplog)
    # Said once, when the first pass picked the campaign up.
    assert [
        "Watching category channel" in record.getMessage() for record in caplog.records
    ].count(True) == 1


@pytest.mark.parametrize(
    "checks, left",
    [
        ([(CATEGORY, []), (CATEGORY, "failed")], True),
        ([(CATEGORY, []), (CATEGORY, "failed"), (CATEGORY, "failed")], True),
        ([(CATEGORY, "failed"), (CATEGORY, "failed")], False),
        # Listed again since the answer that had nothing.
        (
            [(CATEGORY, []), (CATEGORY, [ordinary_campaign]), (CATEGORY, "failed")],
            False,
        ),
        # The answer was for the game the channel played in between.
        ([(OTHER_CATEGORY, []), (CATEGORY, "failed")], False),
    ],
    ids=["one failed", "two failed", "no answer", "listed since", "another game"],
)
def test_failed_check_leaves_the_empty_answer_before_it_standing(
    monkeypatch, caplog, checks, left
):
    # All of them between two passes of the sync.
    loop = checked_channel_loop(
        monkeypatch,
        {
            number: (
                game,
                (
                    [campaign() for campaign in answer]
                    if isinstance(answer, list)
                    else answer
                ),
            )
            for number, (game, answer) in enumerate(checks, 101)
        },
    )
    run = [loop.before_pass.pop(number) for number in sorted(loop.before_pass)]
    loop.before_pass[1] = lambda: [check() for check in run]

    with caplog.at_level(logging.INFO):
        loop.run(3)

    assert loop.streamer.stream.campaigns_ids == []
    assert watched_ids(loop) == [["campaign-1"]] + [[] if left else ["campaign-1"]] * 2
    assert len(stopped_lines(caplog)) == left


@pytest.mark.parametrize("between_passes", [True, False])
def test_failed_check_does_not_bring_back_what_the_answer_before_it_left_out(
    monkeypatch, caplog, between_passes
):
    # The failed check falls back to the campaigns known for the game. The
    # channel's verdict is the answer's all the same: it is not watched, and
    # the sync neither misses that nor says it is watched again.
    checks = {1: (CATEGORY, []), 2: (CATEGORY, "failed"), 3: (CATEGORY, "failed")}
    loop = checked_channel_loop(monkeypatch, checks)
    loop.twitch.discovered_open_drop_campaigns = [ordinary_campaign()]
    if between_passes:
        run = [loop.before_pass.pop(number) for number in checks]
        loop.before_pass[1] = lambda: [check() for check in run]

    with caplog.at_level(logging.INFO):
        loop.run(5)

    assert loop.twitch.category_campaign_eligibility == {
        ("example-game", "quest-channel"): (0, 0)
    }
    assert watched_ids(loop) == [["campaign-1"], [], [], [], []]
    assert [
        record.getMessage().split(" category channel ")[0].split("m")[-1]
        for record in caplog.records
        if "atching category channel" in record.getMessage()
    ] == ["Watching", "Stopped watching"]


def test_failed_check_falls_back_again_once_the_channel_counts_again(monkeypatch):
    # The verdict lapsed and discovery counted the channel anew. A configured
    # channel, which no verdict rules out, falls back as before too.
    loop = checked_channel_loop(
        monkeypatch, {1: (CATEGORY, []), 2: (CATEGORY, "failed")}
    )
    loop.twitch.discovered_open_drop_campaigns = [ordinary_campaign()]
    failed = loop.before_pass[2]

    def counted_and_failed():
        loop.twitch.category_campaign_eligibility = {
            ("example-game", "quest-channel"): (1, 1)
        }
        failed()

    loop.before_pass[2] = counted_and_failed
    loop.run(3)

    assert loop.streamer.stream.campaigns_ids == ["campaign-1"]
    assert watched_ids(loop) == [["campaign-1"], [], ["campaign-1"]]

    configured = checked_channel_loop(
        monkeypatch, {1: (CATEGORY, []), 2: (CATEGORY, "failed")}
    )
    configured.twitch.discovered_open_drop_campaigns = [ordinary_campaign()]
    configured.streamer.from_category = False
    configured.run(3)
    assert configured.streamer.stream.campaigns_ids == ["campaign-1"]


@pytest.mark.parametrize("earnable", [True, False])
def test_failed_check_in_another_category_of_a_quest(monkeypatch, caplog, earnable):
    # The quest counts in both games, by a drop each. The channel switches,
    # and its check there fails with nothing to fall back to: it is left
    # only when the quest has nothing to earn in the new game.
    other = (
        progress(minutes=5, window=open_window())
        if earnable
        else progress("CLAIMED", 60, 1, open_window(), next_at=stamp(OPENS_AT))
    )
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)
    twitch._Twitch__store_listed_watch_rewards(
        [
            convert(
                watch_group(progress(minutes=12, window=open_window())),
                watch_group(other, categories=[OTHER_CATEGORY]) | {"id": "group-other"},
            )
        ]
    )
    list_on_a_channel(twitch)
    loop = CampaignSyncLoop(monkeypatch, twitch)

    def switched_and_failed():
        loop.streamer.stream.game = OTHER_CATEGORY
        loop.streamer.stream.game_name = lambda: OTHER_CATEGORY["displayName"]
        loop.streamer.stream.campaigns_ids = []
        loop.streamer.stream.answered_campaigns_ids = None

    loop.before_pass[1] = switched_and_failed

    with caplog.at_level(logging.INFO):
        loop.run(2)

    assert drop_ids(loop.stream_campaigns[0]) == [["group-watch#0"]]
    if earnable:
        assert drop_ids(loop.stream_campaigns[1]) == [["group-watch#0"]]
        assert stopped_lines(caplog) == []
    else:
        assert loop.stream_campaigns[1] == []
        assert "because it switched to Other Game and no longer offers " in (
            stopped_line(caplog)
        )


def test_sync_does_not_take_a_failed_checks_ids_for_the_next_checks_answer(
    monkeypatch, caplog
):
    # The next check has its answer and has not stored its IDs yet: the empty
    # list the sync reads is still the failed check's.
    loop = checked_channel_loop(monkeypatch, {1: (CATEGORY, "failed")})
    failed = loop.before_pass[1]

    def next_check_half_way():
        failed()
        loop.streamer.stream.answered_campaigns_ids = []

    loop.before_pass[1] = next_check_half_way

    with caplog.at_level(logging.INFO):
        loop.run(2)

    assert watched_ids(loop) == [["campaign-1"]] * 2
    assert stopped_lines(caplog) == []


def test_check_that_fails_while_the_sync_reads_the_stream_is_no_reason(
    monkeypatch, caplog
):
    # The IDs the pass decides on are those it judges the campaigns by, not
    # the ones a check that failed meanwhile left.
    loop = checked_channel_loop(monkeypatch, {})
    reads = []

    class CheckedMeanwhile(Stream):
        @property
        def campaigns_ids(self):
            if loop.passes != 1:
                return ["campaign-1"]
            reads.append(True)
            return ["campaign-1"] if len(reads) == 1 else []

        @campaigns_ids.setter
        def campaigns_ids(self, value):
            pass

    stream = CheckedMeanwhile()
    stream.game = loop.streamer.stream.game
    loop.streamer.stream = stream

    with caplog.at_level(logging.INFO):
        loop.run(2)

    assert reads
    assert watched_ids(loop) == [["campaign-1"]] * 2
    assert stopped_lines(caplog) == []


def test_sync_does_not_say_it_stopped_a_badge_channel_still_watched(
    monkeypatch, caplog
):
    # An answer with no list is no verdict on a badge channel: its last count
    # stands, and the channel goes on being watched for Drops.
    loop = checked_channel_loop(monkeypatch, {1: (CATEGORY, None)})
    loop.streamer.from_category = False
    loop.streamer.from_badge_campaign = True
    twitch = loop.twitch
    twitch.category_campaign_eligibility = {("special-events", "quest-channel"): (1, 1)}

    with caplog.at_level(logging.INFO):
        loop.run(2)

    assert loop.streamer.stream.campaigns_ids == []
    assert twitch._Twitch__category_drops_condition(loop.streamer) is True
    assert watched_ids(loop) == [["campaign-1"]] * 2
    assert stopped_lines(caplog) == []


@pytest.mark.parametrize("game", [CATEGORY, OTHER_CATEGORY], ids=["same", "other"])
def test_current_drops_pick_is_said_to_be_left_once_it_is(monkeypatch, caplog, game):
    # The inventory has the drop in progress, so the minute watcher keeps its
    # current pick although the channel's check lists nothing. The channel is
    # left when another one is picked, or at once when it switches game.
    loop = checked_channel_loop(monkeypatch, {1: (game, [])})
    twitch = loop.twitch
    twitch.last_drop_pick_streamer = "quest-channel"
    read_inventory = loop.get_inventory

    def get_inventory():
        # As the real read does.
        inventory = read_inventory()
        twitch._Twitch__cache_drop_inventory_progress(inventory)
        return inventory

    loop.get_inventory = get_inventory
    still_farming = []
    sleep = loop.slept

    def slept():
        still_farming.append(twitch._Twitch__previous_pick_still_farming(loop.streamer))
        sleep()

    loop.slept = slept
    loop.before_pass[3] = lambda: setattr(
        twitch, "last_drop_pick_streamer", "another-channel"
    )

    with caplog.at_level(logging.INFO):
        loop.run(4)

    held = game is CATEGORY
    assert still_farming == [True, held, held, False]
    assert twitch._Twitch__category_drops_condition(loop.streamer) is False
    assert watched_ids(loop) == [["campaign-1"]] * (3 if held else 1) + [[]] * (
        1 if held else 3
    )
    assert "Example Game drop campaign 'Example Campaign'" in stopped_line(caplog)


def test_configured_channel_found_by_discovery_too_is_said_to_be_left(
    monkeypatch, caplog
):
    # Its slot hangs on the category's verdict, as any discovered channel's.
    loop = checked_channel_loop(monkeypatch, {1: (CATEGORY, [])})
    loop.streamer.explicitly_configured = True

    with caplog.at_level(logging.INFO):
        loop.run(2)

    assert loop.twitch._Twitch__drops_condition(loop.streamer) is False
    assert watched_ids(loop) == [["campaign-1"], []]
    assert "because its last check no longer lists " in stopped_line(caplog)


@pytest.mark.parametrize("answer", [[], "failed"], ids=["answered", "failed"])
def test_configured_channel_left_with_no_campaigns_keeps_saving_progress(
    monkeypatch, caplog, answer
):
    # Watched for points whatever its check says: the minute watcher saves
    # the progress of the campaigns its stream holds.
    loop = checked_channel_loop(monkeypatch, {1: (CATEGORY, answer)})
    loop.streamer.from_category = False

    with caplog.at_level(logging.INFO):
        loop.run(3)

    assert loop.streamer.stream.campaigns_ids == []
    assert watched_ids(loop) == [["campaign-1"]] * 3
    # Still the sync's own drop, with the minutes of its last pass.
    [drop] = loop.stream_campaigns[2][0].drops
    assert drop is loop.synced[0].drops[0]
    assert drop.current_minutes_watched == 5
    assert stopped_lines(caplog) == []


def test_drop_campaigns_are_synced_the_same_beside_a_reward_campaign(monkeypatch):
    gql, _ = channel_listing()
    alone = drop_campaign_loop(monkeypatch, bare_twitch(gql)).run(6)

    beside = drop_campaign_loop(monkeypatch, waiting_repeat_twitch(monkeypatch))
    beside.move_clock_before_pass(3, OPENED)
    beside.run(6)

    # The reward campaign came in between two refreshes.
    assert [[campaign.id for campaign in held] for held in beside.campaigns] == (
        [["campaign-1"]] * 3 + [["campaign-1", "quest-1"]] * 3
    )
    # The Drop campaign is the object the refresh built, asked about and
    # updated as it is without a reward campaign.
    assert all(held[0] is beside.campaigns[0][0] for held in beside.campaigns)
    assert [state[0] for state in beside.states] == [state[0] for state in alone.states]
    assert beside.states[5][0]["drops"][0]["current_minutes_watched"] == 8
    assert beside.asked == alone.asked
    assert beside.asked_in(0) == ["dashboard", "details", "inventory"]
    assert all("session" in beside.asked_in(number) for number in range(1, 6))
    assert [
        [campaign.id for campaign in watched] for watched in beside.stream_campaigns
    ] == [["campaign-1"]] * 3 + [["campaign-1", "quest-1"]] * 3


def test_sync_goes_on_when_an_opened_repeat_cannot_be_added(monkeypatch, caplog):
    beside = drop_campaign_loop(monkeypatch, waiting_repeat_twitch(monkeypatch))
    beside.twitch.log_drop_checks = True
    beside.move_clock_before_pass(1, OPENED)

    def fails(self, campaigns, refreshed_ids):
        raise KeyError("timeBasedDrops")

    monkeypatch.setattr(Twitch, "_Twitch__with_opened_watch_reward_drops", fails)

    with caplog.at_level(logging.DEBUG):
        beside.run(3)

    assert [[campaign.id for campaign in held] for held in beside.campaigns] == (
        [["campaign-1"]] * 3
    )
    assert [drop_ids(watched) for watched in beside.stream_campaigns] == (
        [[["drop-1"]]] * 3
    )
    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]
    assert (
        "[drops-check] unable to add the reward campaign repeats that opened: "
        "'timeBasedDrops'"
    ) in [record.getMessage() for record in caplog.records]


def test_wildcard_quests_finds_a_quest_outside_the_configured_categories(
    monkeypatch,
):
    # MINE_CONFIG["wildcard_quests"]: the real evaluation finds a quest whose
    # only category is not configured and an ordinary Drop campaign in
    # another unconfigured game. The quest-only wildcard pass returns the
    # quest's category alone; the full pass returns both.
    twitch, _, _ = evaluation_twitch(
        watch_group(
            progress(minutes=12, window=open_window()), categories=[OTHER_CATEGORY]
        ),
        structure=reward_campaign(watch_group(categories=[OTHER_CATEGORY])),
    )
    drop_campaign = ordinary_campaign() | {
        "game": {"id": "999", "displayName": "Drop Game"}
    }
    twitch.gql.post_gql_request_batch_raw = lambda operation_name, payload: [
        {"data": {"user": {"dropCampaign": copy.deepcopy(drop_campaign)}}}
        for _ in payload
    ]
    monkeypatch.setattr(
        Twitch,
        "_Twitch__twitchdrops_app_fallback",
        lambda self, categories, known_slugs, inventory=None: {},
    )
    dashboard = [listing(), copy.deepcopy(drop_campaign)]
    inventory = {"dropCampaignsInProgress": []}
    evaluate(monkeypatch, twitch, dashboard, inventory, requested=None)

    quests = twitch.get_wildcard_categories_with_active_drops(
        exclude_category_slugs={"example-game"},
        inventory=inventory,
        quests_only=True,
    )
    everything = twitch.get_wildcard_categories_with_active_drops(
        exclude_category_slugs={"example-game"}, inventory=inventory
    )

    assert quests == ["other-game"]
    assert sorted(everything) == ["drop-game", "other-game"]


# --- DROPS_EXHAUSTED follows what the miner watches for ---------------------


def drops_exhausted(caplog):
    return [
        record
        for record in caplog.records
        if getattr(record, "event", None) is twitch_module.Events.DROPS_EXHAUSTED
    ]


def test_drops_exhausted_counts_an_open_quest_the_dashboard_leaves_out(
    monkeypatch, caplog
):
    # The dashboard doesn't list the quest, but its stored record is open
    # and unfinished: the miner still watches for it in its category.
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)
    twitch._Twitch__store_listed_watch_rewards(
        [convert(watch_group(progress(minutes=5)))]
    )
    loop = CampaignSyncLoop(monkeypatch, twitch)

    with caplog.at_level(logging.INFO):
        loop.run(2)

    assert loop.campaigns == [[], []]
    assert drops_exhausted(caplog) == []
    assert twitch.drops_exhausted is False


def test_drops_exhausted_leaves_out_a_stored_quest_named_closed(monkeypatch, caplog):
    gql, _ = channel_listing()
    twitch = bare_twitch(gql)
    twitch._Twitch__store_listed_watch_rewards(
        [convert(watch_group(progress(minutes=5)))]
    )
    name_closed(twitch)
    loop = CampaignSyncLoop(monkeypatch, twitch)

    with caplog.at_level(logging.INFO):
        loop.run(1)

    assert len(drops_exhausted(caplog)) == 1


def test_drops_exhausted_leaves_out_a_completed_campaign_still_listed(
    monkeypatch, caplog
):
    # The account completed the campaign; Twitch still lists it, with drops
    # an empty in-progress inventory never updates. The miner no longer
    # watches for it, so nothing is left.
    twitch = bare_twitch(channel_listing()[0])
    loop = drop_campaign_loop(monkeypatch, twitch)
    loop.inventory = []
    twitch.log_drop_checks = False
    twitch._Twitch__merge_completed_drop_campaigns(
        {"completedRewardCampaigns": [{"id": "campaign-1"}]}
    )

    with caplog.at_level(logging.INFO):
        loop.run(1)

    assert "campaign-1" in twitch.completed_drop_campaigns
    assert len(drops_exhausted(caplog)) == 1


@pytest.mark.parametrize(
    "owned, watch_eligible, exhausted",
    [
        # A badge the account owns: the sync takes it out.
        (True, True, True),
        # A badge not earned by watching: taken out as well.
        (False, False, True),
        # An unowned badge earned by watching is still watched for.
        (False, True, False),
    ],
)
def test_drops_exhausted_follows_the_badge_catalog_for_a_stored_quest(
    monkeypatch, caplog, owned, watch_eligible, exhausted
):
    # The dashboard leaves the quest out; its stored record's only
    # unfinished reward is a badge. The miner watches for it only when the
    # catalog keeps it, and "nothing left" says the same.
    twitch = bare_twitch(channel_listing()[0])
    twitch._Twitch__store_listed_watch_rewards(
        [convert(watch_group(progress(minutes=5), times=1))]
    )
    twitch.drop_badge_rewards = [
        {
            "game_slug": "example-game",
            "game": "Example Game",
            "campaign": "",
            "reward_name": "Chest",
            "badge_names": ["Chest"],
            "watch_eligible": watch_eligible,
        }
    ]
    twitch.available_badge_names = {"Chest"} if owned else set()
    stored = twitch.watch_reward_campaigns["quest-1"]
    assert twitch._Twitch__quest_watchable_in(stored, "example-game") is not exhausted
    loop = CampaignSyncLoop(monkeypatch, twitch)

    with caplog.at_level(logging.INFO):
        loop.run(16)  # two complete refreshes

    assert twitch.drop_full_inventory_loaded is True
    assert twitch.drops_exhausted is exhausted
    assert len(drops_exhausted(caplog)) == (1 if exhausted else 0)
    # Only the built entities were filtered: the stored record keeps its drop.
    assert len(twitch.watch_reward_campaigns["quest-1"]["timeBasedDrops"]) == 1


@pytest.mark.parametrize("earlier_read_loaded", [False, True])
def test_drops_exhausted_is_not_sent_when_the_real_inventory_read_fails(
    monkeypatch, caplog, earlier_read_loaded
):
    # The completed campaign of the test above, but the refresh's own
    # inventory read gets nothing: what is left is unknown. With
    # earlier_read_loaded, a first refresh reads it while the drop is still
    # earnable, and only the next refresh's read fails.
    twitch = bare_twitch(channel_listing()[0])
    loop = drop_campaign_loop(monkeypatch, twitch)
    twitch.log_drop_checks = False
    reads = []

    def get_inventory():
        reads.append(loop.passes)
        if earlier_read_loaded and len(reads) == 1:
            return {"dropCampaignsInProgress": copy.deepcopy(loop.inventory)}
        return None

    loop.get_inventory = get_inventory

    def complete():
        twitch._Twitch__merge_completed_drop_campaigns(
            {"completedRewardCampaigns": [{"id": "campaign-1"}]}
        )

    if earlier_read_loaded:
        loop.before_pass[1] = complete
    else:
        complete()

    with caplog.at_level(logging.INFO):
        loop.run(16)  # two complete refreshes

    assert len(reads) >= 2
    assert twitch.drop_full_inventory_loaded is False
    assert getattr(twitch, "drops_exhausted", False) is False
    assert drops_exhausted(caplog) == []
