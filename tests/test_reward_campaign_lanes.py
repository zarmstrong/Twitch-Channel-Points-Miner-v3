"""Reward campaign (quest) lanes and repeats (#358).

A reward group can sit on a lane of a track; the account picks one lane per
track, and only that lane earns. A track with a single lane is no choice, so
its group is mined. The miner also logs when a quest waits for a lane to be
picked, and when a repeating group's open repeats can't all be earned before
the campaign ends.
"""

import copy
import logging
from datetime import datetime, timedelta

import pytest

from tests import test_watch_reward_campaigns as reward_tests

# Its clock and inline claim threads, which its builders rely on.
from tests.test_watch_reward_campaigns import (  # noqa: F401 (fixtures)
    CATEGORY,
    LANE_CHOICE_NAMES,
    claims_run_inline,
    clock_at_test_start,
    lane_choice,
    lane_group,
    listing,
    progress,
    reward_campaign,
    sub_group,
    watch_group,
)
from TwitchChannelPointsMiner.classes import Twitch as twitch_module
from TwitchChannelPointsMiner.classes.entities import (
    RewardCampaign as reward_campaign_module,
)
from TwitchChannelPointsMiner.classes.entities.RewardCampaign import (
    campaign_from_reward_groups,
    lane_choice_tracks,
    open_repeats_reachable,
    reward_group_errors_matter,
    unwatchable_reward_groups,
    waits_for_lane_selection,
)
from TwitchChannelPointsMiner.classes.Twitch import Twitch

LOGGER = reward_campaign_module.__name__
NOW = datetime(2026, 1, 1, 12, 0, 0)
FAILED_GROUPS = Twitch._Twitch__failed_reward_groups


@pytest.fixture(autouse=True)
def fresh_log_records(monkeypatch):
    """Each test starts with nothing logged yet."""
    monkeypatch.setattr(reward_campaign_module, "_logged_lane_waits", set())
    monkeypatch.setattr(reward_campaign_module, "_logged_unreachable_repeats", {})


def stamp(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def convert(*groups, now=NOW, **campaign):
    return campaign_from_reward_groups(reward_campaign(*groups) | campaign, now=now)


def drop_ids(result):
    return [drop["id"] for drop in result["timeBasedDrops"]]


def lane_logs(caplog):
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == LOGGER and "waiting for a lane" in record.getMessage()
    ]


def repeat_logs(caplog):
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == LOGGER and "still open" in record.getMessage()
    ]


# --- Single-lane tracks --------------------------------------------------


@pytest.mark.parametrize(
    "track,lane",
    [
        ("track-1", "lane-1"),
        # As DropChannelCampaignsProgress can send them.
        ({"id": "track-1"}, {"id": "lane-1"}),
    ],
)
def test_group_on_a_single_lane_track_is_watched(track, lane):
    group = lane_group() | {"track": track, "lane": lane}
    campaign = reward_campaign(group, sub_group())

    result = campaign_from_reward_groups(campaign, now=NOW)

    assert drop_ids(result) == ["group-Pick a Pokemon#0"]
    assert [c["id"] for c in result["_watch_reward"]["categories"]] == [CATEGORY["id"]]
    assert result["game"]["id"] == CATEGORY["id"]
    assert unwatchable_reward_groups(campaign) == {}


def test_two_groups_on_the_same_single_lane_are_both_watched():
    first = lane_group("First")
    second = lane_group("Second")

    assert drop_ids(convert(first, second)) == [
        "group-First#0",
        "group-Second#0",
    ]


def test_a_lane_left_out_of_the_listing_makes_its_track_look_single_lane():
    # Lanes are counted from the groups listed: with the second lane of
    # lane_choice() left out, the track looks single-lane and is mined.
    both = reward_campaign(*lane_choice())
    assert lane_choice_tracks(both["rewardGroups"]) == frozenset(["track-1"])
    assert campaign_from_reward_groups(both, now=NOW) is None

    listed, _left_out = lane_choice()
    campaign = reward_campaign(listed)

    assert lane_choice_tracks(campaign["rewardGroups"]) == frozenset()
    assert drop_ids(campaign_from_reward_groups(campaign, now=NOW)) == [
        "group-Pick a Pokemon#0"
    ]


def test_group_without_a_lane_on_a_track_is_watched_beside_a_lane_choice():
    open_group = watch_group(progress(minutes=5)) | {"track": "track-1"}

    result = convert(open_group, *lane_choice())

    assert drop_ids(result) == ["group-watch#0"]


def test_groups_on_a_track_with_two_lanes_are_left_out():
    campaign = reward_campaign(*lane_choice())

    assert campaign_from_reward_groups(campaign, now=NOW) is None
    assert unwatchable_reward_groups(campaign) == {
        "lane": ["Pick a Pokemon", "Pick a Digimon"]
    }
    assert waits_for_lane_selection(unwatchable_reward_groups(campaign))


def test_only_the_track_with_two_lanes_is_a_choice():
    single = lane_group("Gastly") | {"track": "track-2", "lane": "lane-9"}

    result = convert(single, *lane_choice())

    assert drop_ids(result) == ["group-Gastly#0"]
    groups = reward_campaign(single, *lane_choice())["rewardGroups"]
    assert lane_choice_tracks(groups) == frozenset(["track-1"])


def test_track_named_as_an_object_and_as_its_id_is_one_choice_track(caplog):
    # DropChannelCampaignsProgress can send a track as {"id": ...}: named that
    # way on one group and as its ID on the other, it is still one track with
    # two lanes, and neither lane is mined without a known selection.
    first, second = lane_choice()
    first = first | {"track": {"id": "track-1"}, "lane": {"id": "lane-1"}}
    campaign = reward_campaign(first, second)

    assert lane_choice_tracks(campaign["rewardGroups"]) == frozenset(["track-1"])
    with caplog.at_level(logging.INFO, logger=LOGGER):
        assert campaign_from_reward_groups(campaign, now=NOW) is None
    assert unwatchable_reward_groups(campaign) == {"lane": LANE_CHOICE_NAMES}
    assert lane_logs(caplog) == [
        'Reward campaign "Launch Celebration" (quest-1): 2 reward groups on '
        "track track-1, which has 2 lanes; waiting for a lane to be picked - "
        "the lane selected on the account is not known here, so it leaves "
        "them out"
    ]


def test_lane_named_as_an_object_and_as_its_id_is_one_lane():
    first = lane_group("First") | {"track": {"id": "track-1"}, "lane": {"id": "lane-1"}}
    second = lane_group("Second")

    assert lane_choice_tracks([first, second]) == frozenset()
    assert drop_ids(convert(first, second)) == ["group-First#0", "group-Second#0"]


def test_track_or_lane_object_without_an_id_is_never_mined_as_single_lane():
    # A track without an ID can't be read, so its lanes are choices; a lane
    # without an ID counts as another lane of its track.
    no_track_id = lane_group() | {"track": {}}
    assert lane_choice_tracks([no_track_id]) == frozenset()
    assert campaign_from_reward_groups(reward_campaign(no_track_id), now=NOW) is None

    no_lane_id = lane_group("Second") | {"lane": {}}
    assert lane_choice_tracks([lane_group(), no_lane_id]) == frozenset(["track-1"])
    assert convert(lane_group(), no_lane_id) is None


def test_lane_without_a_track_is_left_out():
    no_track = lane_group() | {"track": None}
    single = lane_group("Gastly") | {"track": "track-2"}
    campaign = reward_campaign(no_track, single)

    assert drop_ids(campaign_from_reward_groups(campaign, now=NOW)) == [
        "group-Gastly#0"
    ]
    assert unwatchable_reward_groups(reward_campaign(no_track)) == {
        "lane": ["Pick a Pokemon"]
    }


def test_single_lane_is_left_out_while_another_group_is_missing():
    # A group that failed to load may be the track's other lane.
    campaign = reward_campaign(lane_group(), None)

    assert campaign_from_reward_groups(campaign, now=NOW) is None
    assert unwatchable_reward_groups(campaign) == {
        "lane": ["Pick a Pokemon"],
        "malformed_group": [""],
    }
    assert lane_choice_tracks(campaign["rewardGroups"]) is None

    result = convert(lane_group(), watch_group(progress(minutes=5)), None)
    assert drop_ids(result) == ["group-watch#0"]


def test_other_rules_still_apply_on_a_single_lane_track():
    channel_limited = watch_group(progress(), channels=[{"id": "1"}]) | {
        "track": "track-1",
        "lane": "lane-1",
    }
    campaign = reward_campaign(channel_limited)

    assert campaign_from_reward_groups(campaign, now=NOW) is None
    assert unwatchable_reward_groups(campaign) == {"channel_limited": ["Daily Chest"]}


# --- Failed track and lane fields -----------------------------------------


def details_answer(*groups):
    return reward_campaign(*groups)


def group_error(index, *path):
    return {
        "message": "service error",
        "path": ["dropsCampaign", "rewardGroups", index, *path],
    }


@pytest.mark.parametrize(
    "field,failed",
    [
        (["track"], {1}),
        (["track", "id"], {1}),
        (["lane"], {1}),
        (["lane", "id"], {1}),
        # Only a log reads it.
        (["progressCriteria", "repeatableConfig", "resetIntervalSeconds"], set()),
        # The subscription requirement leaves the group out anyway.
        (["progressCriteria", "channels"], set()),
    ],
)
def test_failed_track_or_lane_fails_its_group_whatever_leaves_it_out(field, failed):
    details = details_answer(
        lane_group() | {"track": {"id": "track-1"}, "lane": {"id": "lane-1"}},
        sub_group() | {"track": {"id": "track-1"}, "lane": {"id": "lane-2"}},
    )

    assert FAILED_GROUPS([group_error(1, *field)], details) == failed


def test_failed_reset_interval_does_not_fail_a_watch_group():
    details = details_answer(watch_group())
    error = group_error(
        0, "progressCriteria", "repeatableConfig", "resetIntervalSeconds"
    )

    assert FAILED_GROUPS([error], details) == set()
    assert (
        reward_group_errors_matter(
            watch_group(),
            [["progressCriteria", "repeatableConfig", "resetIntervalSeconds"]],
        )
        is False
    )


@pytest.mark.parametrize(
    "groups,failed",
    [
        # A single lane is mined, so what it reads matters.
        ([lane_group()], {0}),
        # Two lanes leave it out whatever its channels are.
        (lane_choice(), set()),
    ],
)
def test_errors_on_a_lane_group_matter_as_its_track_decides(groups, failed):
    details = details_answer(*groups)
    error = group_error(0, "progressCriteria", "channels")

    assert FAILED_GROUPS([error], details) == failed
    # Without the campaign's tracks any lane is taken for a choice.
    assert (
        reward_group_errors_matter(groups[0], [["progressCriteria", "channels"]])
        is False
    )
    assert reward_group_errors_matter(
        groups[0],
        [["progressCriteria", "channels"]],
        choice_tracks=lane_choice_tracks(details["rewardGroups"]),
    ) is bool(failed)


def test_failed_lane_of_another_group_keeps_a_single_lane_unwatched():
    # The sub group's lane failed: it may be the track's second lane.
    twitch = reward_tests.bare_twitch()
    answer = {
        "data": {
            "dropsCampaign": details_answer(
                lane_group(), sub_group() | {"track": "track-1", "lane": None}
            )
        },
        "errors": [group_error(1, "lane")],
    }
    twitch.gql.post_gql_request_raw = lambda operation_name, payload: copy.deepcopy(
        answer
    )

    assert twitch._Twitch__request_watch_reward_groups("quest-1") == (
        None,
        None,
        True,
    )

    del answer["errors"]
    campaign, unwatchable, incomplete = twitch._Twitch__request_watch_reward_groups(
        "quest-1"
    )
    assert drop_ids(campaign) == ["group-Pick a Pokemon#0"]
    assert (unwatchable, incomplete) == ({}, False)


# --- Waiting for a lane to be picked ---------------------------------------


def test_lane_wait_is_logged_once_per_campaign_and_track(caplog):
    with caplog.at_level(logging.INFO, logger=LOGGER):
        for _ in range(3):
            assert convert(*lane_choice()) is None

    # Converted without the account's selections (outside Twitch).
    assert lane_logs(caplog) == [
        'Reward campaign "Launch Celebration" (quest-1): 2 reward groups on '
        "track track-1, which has 2 lanes; waiting for a lane to be picked - "
        "the lane selected on the account is not known here, so it leaves "
        "them out"
    ]
    record = next(r for r in caplog.records if "waiting for a lane" in r.getMessage())
    assert record.levelno == logging.INFO
    assert record.emoji == ":mag:"


def test_lane_wait_is_logged_when_other_groups_are_watched(caplog):
    other_track = [
        lane_group("Bulbasaur") | {"track": "track-2", "lane": "lane-a"},
        lane_group("Charmander") | {"track": "track-2", "lane": "lane-b"},
        lane_group("Squirtle") | {"track": "track-2", "lane": "lane-c"},
    ]
    with caplog.at_level(logging.INFO, logger=LOGGER):
        for _ in range(2):
            result = convert(
                watch_group(progress(minutes=5)), *lane_choice(), *other_track
            )
            assert drop_ids(result) == ["group-watch#0"]
        # Another campaign on a track of the same name logs its own.
        convert(*lane_choice(), id="quest-2")

    logs = lane_logs(caplog)
    assert len(logs) == 3
    assert "2 reward groups on track track-1, which has 2 lanes" in logs[0]
    assert "3 reward groups on track track-2, which has 3 lanes" in logs[1]
    assert "(quest-2)" in logs[2]


def test_no_lane_wait_is_logged_for_a_single_lane_or_unknown_lanes(caplog):
    with caplog.at_level(logging.INFO, logger=LOGGER):
        convert(lane_group())
        # One group failed: whether the track has another lane is unknown.
        convert(lane_group(), None)
        convert(lane_group() | {"track": None})

    assert lane_logs(caplog) == []


def test_evaluation_watches_a_single_lane_group(monkeypatch):
    # The reward-group lookup carries no progress.
    looked_up = lane_group()
    del looked_up["self"]
    twitch, _, _ = reward_tests.evaluation_twitch(
        lane_group() | {"self": progress(minutes=5)},
        structure=reward_campaign(looked_up),
    )

    (deadlines, _), entries = reward_tests.evaluation_entries(
        monkeypatch, twitch, [listing()]
    )

    assert set(deadlines) == {"example-game"}
    assert [entry.get("skip_reason") for entry in entries] == [None]


@pytest.mark.parametrize(
    "groups,skip_reason,debug_text",
    [
        (
            lane_choice(),
            "waiting_for_lane_selection",
            "on a lane of a track where the account picks one (lane (2)); "
            "waiting for a lane to be picked",
        ),
        (
            [*lane_choice(), sub_group()],
            "reward_campaign_not_watchable",
            "no reward group that watching a category can earn "
            "(lane (2), no_watch_requirement (1)); skipping it",
        ),
    ],
)
def test_evaluation_says_when_a_quest_waits_for_a_lane(
    monkeypatch, caplog, groups, skip_reason, debug_text
):
    twitch, _, _ = reward_tests.evaluation_twitch(structure=reward_campaign(*groups))
    twitch.log_drop_checks = True

    with caplog.at_level(logging.DEBUG, logger=twitch_module.__name__):
        _, entries = reward_tests.evaluation_entries(monkeypatch, twitch, [listing()])

    assert [entry["skip_reason"] for entry in entries] == [skip_reason]
    assert entries[0]["excluded_reward_groups"]["lane"] == [
        "Pick a Pokemon",
        "Pick a Digimon",
    ]
    assert any(debug_text in record.getMessage() for record in caplog.records)


def test_waits_for_lane_selection_needs_every_reason_to_be_a_lane():
    assert waits_for_lane_selection({"lane": ["A"]})
    assert not waits_for_lane_selection({"lane": ["A"], "channel_limited": ["B"]})
    assert not waits_for_lane_selection({"no_reward_groups": []})
    assert not waits_for_lane_selection({})
    assert not waits_for_lane_selection(None)


# --- Repeats that can't all be earned before the campaign ends -------------


def repeating(times=6, grants=0, minutes=0, status="IN_PROGRESS", **self_fields):
    """A daily group of `times` repeats of 60 minutes each."""
    return watch_group(
        progress(status=status, minutes=minutes, grants=grants) | self_fields,
        times=times,
    )


def window(started, expires):
    return {"startedAt": stamp(started), "expiresAt": stamp(expires)}


@pytest.mark.parametrize(
    "group,campaign_end,expected",
    [
        # Plenty of time for every repeat.
        (repeating(), NOW + timedelta(days=30), (6, 6)),
        # Four left, three days' windows from now, the third too short.
        (repeating(grants=2), NOW + timedelta(days=2, minutes=30), (4, 2)),
        (repeating(grants=2), NOW + timedelta(days=2, minutes=60), (4, 3)),
        (repeating(grants=2), NOW + timedelta(minutes=59), (4, 0)),
        # A window open now with 30 of its 60 minutes in: its repeat is
        # earned, and the next window opens when it expires.
        (
            repeating(
                minutes=30,
                currentWindow=window(
                    NOW - timedelta(hours=23), NOW + timedelta(hours=1)
                ),
            ),
            NOW + timedelta(days=1, hours=1, minutes=30),
            (6, 2),
        ),
        # The window closes before its minutes can be in.
        (
            repeating(
                currentWindow=window(
                    NOW - timedelta(hours=23, minutes=30),
                    NOW + timedelta(minutes=30),
                )
            ),
            NOW + timedelta(days=1, hours=1),
            (6, 1),
        ),
        # The campaign ends before the open window's minutes can be in.
        (
            repeating(
                minutes=30,
                currentWindow=window(
                    NOW - timedelta(hours=23), NOW + timedelta(hours=1)
                ),
            ),
            NOW + timedelta(minutes=20),
            (6, 0),
        ),
        # This window's repeat is claimable; the next opens at nextEligibleAt.
        (
            repeating(
                grants=1,
                minutes=60,
                status="CLAIMABLE",
                currentWindow=window(
                    NOW - timedelta(hours=2), NOW + timedelta(hours=22)
                ),
                nextEligibleAt=stamp(NOW + timedelta(hours=22)),
            ),
            NOW + timedelta(days=1, hours=23, minutes=30),
            (5, 2),
        ),
        # Earned for this window: nothing counts until nextEligibleAt.
        (
            repeating(
                times=3,
                grants=1,
                status="CLAIMED",
                nextEligibleAt=stamp(NOW + timedelta(hours=10)),
            ),
            NOW + timedelta(hours=11),
            (2, 1),
        ),
        # A nextEligibleAt that has passed: watching counts now.
        (
            repeating(
                times=3, grants=1, nextEligibleAt=stamp(NOW - timedelta(hours=1))
            ),
            NOW + timedelta(days=1, hours=1),
            (2, 2),
        ),
    ],
)
def test_open_repeats_reachable(group, campaign_end, expected):
    assert open_repeats_reachable(group, campaign_end, NOW) == expected


def without_reset_interval():
    group = repeating()
    del group["progressCriteria"]["repeatableConfig"]["resetIntervalSeconds"]
    return group


def with_reset_interval(value):
    group = repeating()
    group["progressCriteria"]["repeatableConfig"]["resetIntervalSeconds"] = value
    return group


@pytest.mark.parametrize(
    "group,campaign_end",
    [
        (without_reset_interval(), NOW + timedelta(hours=1)),
        (with_reset_interval(None), NOW + timedelta(hours=1)),
        (with_reset_interval(0), NOW + timedelta(hours=1)),
        (with_reset_interval(True), NOW + timedelta(hours=1)),
        (with_reset_interval("86400"), NOW + timedelta(hours=1)),
        # The campaign's end could not be read, or has passed.
        (repeating(), None),
        (repeating(), NOW),
        # No progress, or no minutes to watch.
        (watch_group(times=6), NOW + timedelta(hours=1)),
        (
            watch_group(
                progress(), times=6, requirements={"minutesWatched": None, "subs": 0}
            ),
            NOW + timedelta(hours=1),
        ),
        # Earned once, all earned, finished, or in a status not known.
        (repeating(times=1), NOW + timedelta(hours=1)),
        (repeating(grants=6), NOW + timedelta(hours=1)),
        (repeating(grants=2, status="CLAIMED"), NOW + timedelta(hours=1)),
        (repeating(status="EXPIRED"), NOW + timedelta(hours=1)),
        (repeating(status="SOMETHING_NEW"), NOW + timedelta(hours=1)),
    ],
)
def test_open_repeats_reachable_is_none_when_it_cannot_tell(group, campaign_end):
    assert open_repeats_reachable(group, campaign_end, NOW) is None


def without_self_field(field, value="missing", **fields):
    group = repeating(**fields)
    if value == "missing":
        del group["self"][field]
    else:
        group["self"][field] = value
    return group


OPEN_HOUR = window(NOW - timedelta(hours=23), NOW + timedelta(hours=1))


@pytest.mark.parametrize(
    "group",
    [
        # How many repeats are open is unknown.
        without_self_field("grantCount", grants=2),
        without_self_field("grantCount", None, grants=2),
        without_self_field("grantCount", True, grants=2),
        without_self_field("grantCount", -1, grants=2),
        # The minutes left in the window open now are unknown.
        without_self_field("currentMinutesWatched", currentWindow=OPEN_HOUR),
        without_self_field("currentMinutesWatched", None, currentWindow=OPEN_HOUR),
        without_self_field("currentMinutesWatched", "30", currentWindow=OPEN_HOUR),
    ],
)
def test_open_repeats_reachable_is_none_without_progress_counts(group):
    assert open_repeats_reachable(group, NOW + timedelta(hours=1), NOW) is None


def test_open_repeats_reachable_needs_no_minutes_without_an_open_window():
    # A fresh window starts at zero minutes, whatever the field says.
    group = without_self_field("currentMinutesWatched", None, grants=2)
    assert open_repeats_reachable(group, NOW + timedelta(days=30), NOW) == (4, 4)


@pytest.mark.parametrize(
    "interval,minutes,window_open,expected",
    [
        # A 30-minute window can't hold 60 minutes: no fresh repeat counts.
        (1800, 0, False, (4, 0)),
        # A window exactly as long as the minutes asked for can.
        (3600, 0, False, (4, 3)),
        # The repeat of the window open now still counts.
        (1800, 30, True, (4, 1)),
    ],
)
def test_open_repeats_reachable_with_short_windows(
    interval, minutes, window_open, expected
):
    group = with_reset_interval(interval)
    group["self"].update(
        {"grantCount": 2, "currentMinutesWatched": minutes}
        | (
            {
                "currentWindow": window(
                    NOW - timedelta(minutes=10), NOW + timedelta(hours=1)
                )
            }
            if window_open
            else {}
        )
    )
    end = NOW + timedelta(hours=3)
    assert open_repeats_reachable(group, end, NOW) == expected


def test_unreachable_repeats_are_logged_once_per_change(caplog):
    end_at = stamp(NOW + timedelta(days=2, minutes=30))

    with caplog.at_level(logging.INFO, logger=LOGGER):
        for _ in range(3):
            convert(repeating(grants=2), sub_group(), endAt=end_at)
        assert repeat_logs(caplog) == [
            'Reward campaign "Launch Celebration" (quest-1) - "Daily Chest": 4 '
            "repeats still open, but only 2 can be earned before the campaign "
            f"ends on {end_at} (each needs its own 24h window)"
        ]
        record = next(r for r in caplog.records if "still open" in r.getMessage())
        assert record.levelno == logging.INFO

        # One more repeat earned: the counts changed.
        convert(repeating(grants=3), sub_group(), endAt=end_at)
        convert(repeating(grants=3), sub_group(), endAt=end_at)
        assert len(repeat_logs(caplog)) == 2
        assert "3 repeats still open, but only 2 can" in repeat_logs(caplog)[1]

        # A day later only one can be.
        convert(
            repeating(grants=3),
            sub_group(),
            endAt=end_at,
            now=NOW + timedelta(days=1),
        )
        assert "3 repeats still open, but only 1 can" in repeat_logs(caplog)[2]


def test_unreachable_repeats_are_not_logged_without_need_or_progress(caplog):
    with caplog.at_level(logging.INFO, logger=LOGGER):
        # Plenty of time.
        convert(repeating(grants=2), sub_group())
        # No progress (the reward-group lookup sends none).
        convert(
            watch_group(times=6),
            sub_group() | {"self": None},
            endAt=stamp(NOW + timedelta(hours=2)),
        )
        # A group left out for its lanes.
        convert(
            *[group | {"self": progress(grants=2)} for group in lane_choice()],
            sub_group(),
            endAt=stamp(NOW + timedelta(hours=2)),
        )

    assert repeat_logs(caplog) == []


def test_no_repeat_can_be_earned_any_more(caplog):
    end_at = stamp(NOW + timedelta(minutes=30))

    with caplog.at_level(logging.INFO, logger=LOGGER):
        convert(repeating(times=2, grants=1), sub_group(), endAt=end_at)

    assert repeat_logs(caplog) == [
        'Reward campaign "Launch Celebration" (quest-1) - "Daily Chest": 1 '
        "repeat still open, but none can be earned before the campaign ends on "
        f"{end_at} (each needs its own 24h window)"
    ]
