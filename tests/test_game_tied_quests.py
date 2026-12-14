"""Quests tied to one game (#563).

rewardCampaignsAvailableToUser lists some quests with isSitewide false and a
game. Such a quest counts only on the channels taking part in it: those
whose own Drops tray (DropChannelCampaignsProgress) lists it.

The payloads follow what Twitch sent the production miner for Fallout 76's
"World Pets" quest (#563): its listing entry, a subscription-only listing of
the same game, and channel tooniversal's tray, which lists the quest as a
DropsCampaign with a game, one WATCH group (60 minutes, channels null, the
game as its one category) and a CODE reward that names a game account link
and says isAccountConnected false. The tray's group and reward IDs, the
names and the dates are placeholders: only the shapes and the IDs below were
taken from the capture.
"""

import copy
import logging
import re
import time
from datetime import timedelta
from types import SimpleNamespace

import pytest
import requests

from tests import test_drop_session_progress as sync_tests
from tests import test_watch_reward_campaigns as reward_tests

# Its clock and inline claim threads, which its builders rely on.
from tests.test_watch_reward_campaigns import (  # noqa: F401 (fixtures)
    claims_run_inline,
    clock_at_test_start,
)
from tests.test_streams_watched import _watch_streamer
from TwitchChannelPointsMiner.classes import Twitch as twitch_module
from TwitchChannelPointsMiner.classes.entities.Campaign import (
    FINISHED_GROUP_KEY,
    campaign_from_channel_progress,
)
from TwitchChannelPointsMiner.classes.entities.RewardCampaign import (
    QUEST_TRAY_ABSENT_FRESH_SECONDS,
    QUEST_TRAY_KEEP_SECONDS,
    QUEST_TRAY_LISTED_FRESH_SECONDS,
    QUEST_SCAN_CONTINUE_SECONDS,
    QUEST_TRAY_READS_PER_REFRESH,
    QUEST_WORD_GRACE_SECONDS,
    REWARD_GROUP_KEY,
    TRACK_SELECTION_REFRESH_SECONDS,
    TRAY_ABSENT,
    TRAY_LISTED,
    TRAY_LISTED_STALE,
    QuestParticipation,
    TrackSelections,
    campaign_from_reward_groups,
    game_tied_listing_game,
    is_game_tied_campaign,
    is_watch_reward_campaign,
    is_watch_reward_listing,
    unwatchable_reward_groups,
)
from TwitchChannelPointsMiner.classes.ClientSession import ClientSession
from TwitchChannelPointsMiner.classes.gql.data.Parser import Parser
from TwitchChannelPointsMiner.classes.gql.Errors import RetryError
from TwitchChannelPointsMiner.classes.gql.Integration import GQL
from TwitchChannelPointsMiner.utils import AttemptStrategy
from TwitchChannelPointsMiner.classes.Settings import Priority
from TwitchChannelPointsMiner.classes.Twitch import Twitch
from TwitchChannelPointsMiner.TwitchChannelPointsMiner import TwitchChannelPointsMiner

START_AT = "2020-01-01T00:00:00Z"
END_AT = "2099-01-01T00:00:00Z"

WORLD_PETS_ID = "f7c29de9-627f-40d6-99a6-dc08f9011f8b"
# The subscription-only listing's ID was captured truncated.
SUB_ONLY_ID = "cb3735f2-sub-only"
# As the listing query names it (game { id slug displayName name }).
FALLOUT_76 = {
    "id": "506246",
    "slug": "fallout-76",
    "displayName": "Fallout 76",
    "name": "Fallout 76",
}
FALLOUT_76_CATEGORY = {
    "id": "506246",
    "displayName": "Fallout 76",
    "name": "Fallout 76",
}
TOONIVERSAL_ID = "198957240"
TOONIVERSAL = "tooniversal"


class Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


def world_pets_listing(**overrides):
    """The rewardCampaignsAvailableToUser entry of the World Pets quest."""
    return {
        "id": WORLD_PETS_ID,
        "name": "World Pets",
        "status": "UNKNOWN",
        "startsAt": START_AT,
        "endsAt": END_AT,
        "isSitewide": False,
        "unlockRequirements": {"subsGoal": 0, "minuteWatchedGoal": 60},
        "game": dict(FALLOUT_76),
        "_is_reward_campaign": True,
        **overrides,
    }


def sub_only_listing():
    return world_pets_listing(
        id=SUB_ONLY_ID,
        name="Dog Badge",
        unlockRequirements={"subsGoal": 1, "minuteWatchedGoal": 0},
    )


def world_pets_group(status="CLAIMED", minutes=60, categories="unset"):
    """The tray's one WATCH group of World Pets (self included)."""
    return {
        "id": "world-pets-group",
        "name": "World Pets",
        "track": None,
        "lane": None,
        "progressCriteria": {
            "requirementType": "WATCH",
            "requirements": {"minutesWatched": 60, "subs": None},
            "isRepeatable": False,
            "repeatableConfig": None,
            "channels": None,
            "categories": (
                [{"id": "506246", "displayName": "Fallout 76"}]
                if categories == "unset"
                else categories
            ),
        },
        "rewards": [
            {
                "id": "world-pets-reward",
                "name": "World Pets",
                "distributionType": "CODE",
                "accountLinkURL": "https://bethesda.net/",
                "isAccountConnected": False,
            }
        ],
        "self": {
            "status": status,
            "currentMinutesWatched": minutes,
            "currentSubs": 0,
            "grantCount": 1 if status in ("CLAIMED", "CLAIMABLE") else 0,
            "nextEligibleAt": None,
            "currentWindow": None,
        },
    }


def world_pets_tray(status="CLAIMED", minutes=60, categories="unset"):
    """The World Pets entry of a channelDropCampaignsProgress answer: a
    DropsCampaign with a game (id and name) and no isSitewide."""
    return {
        "id": WORLD_PETS_ID,
        "name": "World Pets",
        "game": {"id": "506246", "name": "Fallout 76"},
        "startAt": START_AT,
        "endAt": END_AT,
        "rewardGroups": [world_pets_group(status, minutes, categories)],
    }


def dog_badge_tray():
    """The tray's subscription-only campaign of the same game."""
    return {
        "id": SUB_ONLY_ID,
        "name": "Dog Badge",
        "game": {"id": "506246", "name": "Fallout 76"},
        "startAt": START_AT,
        "endAt": END_AT,
        "rewardGroups": [
            {
                "id": "dog-badge-group",
                "name": "Dog Badge",
                "track": None,
                "lane": None,
                "progressCriteria": {
                    "requirementType": "SUB",
                    "requirements": {"minutesWatched": None, "subs": 1},
                    "isRepeatable": False,
                    "repeatableConfig": None,
                    "channels": None,
                    "categories": [{"id": "506246", "displayName": "Fallout 76"}],
                },
                "rewards": [
                    {
                        "id": "dog-badge",
                        "name": "Dog Badge",
                        "distributionType": "BADGE",
                    }
                ],
                "self": {"status": "IN_PROGRESS", "currentSubs": 0},
            }
        ],
    }


def tray_answer(*campaigns):
    return {"data": {"channelDropCampaignsProgress": list(campaigns)}}


# A tray (in tray_gql's trays) that answers, without errors,
# channelDropCampaignsProgress: null.
NULL_TRAY = None


def registry(clock=None):
    """A QuestParticipation that knows World Pets as game-tied."""
    participation = QuestParticipation(clock=clock or Clock())
    participation.note_game_tied(WORLD_PETS_ID, FALLOUT_76)
    return participation


def tray_gql(participation, trays, calls=None):
    """A gql whose channel listings go through the real parser: trays maps
    a channel ID to its tray's campaigns, to NULL_TRAY (a null list), or to
    an exception (any BaseException) to raise."""
    parser = Parser()
    parser.game_tied_quests = participation

    def progress_query(channel_id):
        if calls is not None:
            calls.append(channel_id)
        tray = trays.get(channel_id, [])
        if isinstance(tray, BaseException):
            raise tray
        if tray is NULL_TRAY:
            return parser.parse_drop_channel_campaigns_progress(
                {"data": {"channelDropCampaignsProgress": None}}
            )
        return parser.parse_drop_channel_campaigns_progress(
            tray_answer(*copy.deepcopy(tray))
        )

    def failing(channel_id):
        raise RetryError("DropsHighlightService_AvailableDrops", [])

    gql = SimpleNamespace(
        get_channel_drop_campaigns_progress=progress_query,
        get_available_drops=failing,
        parser=parser,
    )
    gql.claims = []
    gql.claim_drop_rewards = lambda instance_id: gql.claims.append(
        instance_id
    ) or SimpleNamespace(status="ELIGIBLE_FOR_ALL", errors=[])
    return gql


def game_tied_twitch(trays=None, clock=None, calls=None):
    clock = clock or Clock()
    participation = registry(clock)
    twitch = reward_tests.bare_twitch(tray_gql(participation, trays or {}, calls))
    twitch.quest_participation = participation
    twitch.discovered_open_drop_campaigns = []
    return twitch, clock


def forget_every_quest(twitch):
    """Give twitch an empty quest registry, shared with its tray parser:
    nothing known of World Pets (or any quest) until a listing or a stored
    record says so."""
    participation = QuestParticipation(clock=twitch.quest_participation._clock)
    twitch.quest_participation = participation
    twitch.gql.parser.game_tied_quests = participation
    return participation


def store_world_pets(twitch, status="IN_PROGRESS", minutes=20):
    return twitch._Twitch__remember_watch_reward_campaign(
        campaign_from_reward_groups(
            world_pets_tray(status, minutes), game_tied=FALLOUT_76
        )
    )


def fallout_channel(username="quest-channel", channel_id="4242", campaign_ids=()):
    return SimpleNamespace(
        username=username,
        channel_id=channel_id,
        from_category=True,
        from_badge_campaign=False,
        is_online=True,
        settings=SimpleNamespace(claim_drops=True),
        stream=SimpleNamespace(
            game_name=lambda: "Fallout 76",
            game={"id": "506246", "displayName": "Fallout 76"},
            campaigns_ids=list(campaign_ids),
            campaigns_ids_game_slug="fallout-76",
        ),
    )


# --- The listing, the conversion and the category fallback ---


def test_listing_predicate_keeps_the_game_tied_watch_listing():
    assert is_watch_reward_listing(world_pets_listing()) is True
    assert is_watch_reward_listing(sub_only_listing()) is False
    assert is_watch_reward_listing(world_pets_listing(unlockRequirements=None)) is False
    assert game_tied_listing_game(world_pets_listing()) == FALLOUT_76_CATEGORY
    # A game-tied listing without a game is game-tied all the same.
    assert game_tied_listing_game(world_pets_listing(game=None)) == {}
    assert game_tied_listing_game(world_pets_listing(isSitewide=True)) is None
    assert game_tied_listing_game(world_pets_listing(isSitewide=None)) is None


def test_conversion_marks_a_game_tied_quest():
    quest = campaign_from_reward_groups(
        world_pets_tray("IN_PROGRESS", 20), game_tied=FALLOUT_76
    )

    assert is_game_tied_campaign(quest)
    assert quest["_watch_reward"]["game"] == FALLOUT_76_CATEGORY
    assert quest["_watch_reward"]["categories"] == [
        {"id": "506246", "displayName": "Fallout 76", "name": "Fallout 76"}
    ]
    [drop] = quest["timeBasedDrops"]
    assert drop["self"]["currentMinutesWatched"] == 20
    # A sitewide quest's record is as before: no mark at all.
    sitewide = campaign_from_reward_groups(world_pets_tray("IN_PROGRESS", 20))
    assert not is_game_tied_campaign(sitewide)
    assert "game_tied" not in sitewide["_watch_reward"]
    assert "game" not in sitewide["_watch_reward"]


@pytest.mark.parametrize("categories", [[], None])
def test_game_tied_group_without_categories_counts_in_the_listing_game(categories):
    tray = world_pets_tray("IN_PROGRESS", 20, categories=categories)

    quest = campaign_from_reward_groups(tray, game_tied=FALLOUT_76)

    assert [category["id"] for category in quest["_watch_reward"]["categories"]] == [
        "506246"
    ]
    assert quest["game"]["id"] == "506246"
    assert unwatchable_reward_groups(tray, game_tied=FALLOUT_76) == {}
    # A sitewide group with no category stays out, as before.
    assert campaign_from_reward_groups(tray) is None
    assert unwatchable_reward_groups(tray) == {"no_category": ["World Pets"]}
    # And so does a game-tied one whose listing named no game.
    assert campaign_from_reward_groups(tray, game_tied={}) is None


def test_tray_converts_a_known_game_tied_quest_as_a_quest():
    tray = world_pets_tray("CLAIMABLE", 60)

    # Unknown, it reads as a Drop campaign of its game, held for a game
    # account link (#502), as before #563.
    as_drop = campaign_from_channel_progress(copy.deepcopy(tray))
    assert not is_watch_reward_campaign(as_drop)
    assert as_drop["timeBasedDrops"][0][FINISHED_GROUP_KEY] == {
        "status": "CLAIMABLE",
        "account_link_url": "https://bethesda.net/",
    }

    quest = campaign_from_channel_progress(tray, game_tied_quests=registry())

    assert is_game_tied_campaign(quest)
    [drop] = quest["timeBasedDrops"]
    assert FINISHED_GROUP_KEY not in drop
    assert drop[REWARD_GROUP_KEY]["claimable"] is True
    # The subscription-only campaign is no quest the listing named.
    assert not is_watch_reward_campaign(
        campaign_from_channel_progress(dog_badge_tray(), game_tied_quests=registry())
    )


# --- The participation store ---


def test_a_listing_is_fresh_for_five_minutes_and_kept_for_the_current_watch():
    clock = Clock()
    store = registry(clock)
    assert store.record_tray("1", "one", [WORLD_PETS_ID], order=1) == [
        (WORLD_PETS_ID, True)
    ]

    clock.now += QUEST_TRAY_LISTED_FRESH_SECONDS - 1
    assert store.state("1", WORLD_PETS_ID) == TRAY_LISTED
    assert store.eligible("1", WORLD_PETS_ID) is True

    clock.now += 1
    assert store.state("1", WORLD_PETS_ID) == TRAY_LISTED_STALE
    assert store.eligible("1", WORLD_PETS_ID) is False
    assert store.eligible("1", WORLD_PETS_ID, current=True) is True

    clock.now = 1000.0 + QUEST_TRAY_KEEP_SECONDS
    assert store.state("1", WORLD_PETS_ID) is None
    assert store.eligible("1", WORLD_PETS_ID, current=True) is False


def test_an_absence_is_fresh_for_an_hour():
    clock = Clock()
    store = registry(clock)
    assert store.record_tray("1", "one", ["other-campaign"], order=1) == [
        (WORLD_PETS_ID, False)
    ]

    clock.now += QUEST_TRAY_ABSENT_FRESH_SECONDS - 1
    assert store.state("1", WORLD_PETS_ID) == TRAY_ABSENT
    assert store.eligible("1", WORLD_PETS_ID, current=True) is False

    clock.now += 1
    assert store.state("1", WORLD_PETS_ID) is None


@pytest.mark.parametrize("newer_listed", [False, True])
def test_an_older_answer_landing_later_does_not_win(newer_listed):
    clock = Clock()
    store = registry(clock)
    newer = [WORLD_PETS_ID] if newer_listed else []
    older = [] if newer_listed else [WORLD_PETS_ID]
    expected = TRAY_LISTED if newer_listed else TRAY_ABSENT

    store.record_tray("1", "one", newer, order=7)
    clock.now += 10
    assert store.record_tray("1", "one", older, order=5) == []

    assert store.state("1", WORLD_PETS_ID) == expected
    # A first sighting keeps its order too: an older answer for a channel
    # seen once only can't replace it either.
    store.record_tray("2", "two", older, order=9)
    assert store.record_tray("2", "two", newer, order=8) == []


def test_a_quest_word_is_kept_until_a_day_after_the_quest_ended():
    # Not forgotten for being left out of a listing: only once the quest's
    # listing end plus QUEST_WORD_GRACE_SECONDS has passed, with what its
    # channels' trays said. A quest whose end is not known is kept.
    clock = Clock()
    store = registry(clock)
    other = {"id": "1", "displayName": "Other"}
    store.note_game_tied("ended", other, 1, 5000.0)
    store.note_sitewide("ended-sitewide", 2, 5000.0)
    store.note_game_tied("running", other, 3, 9e9)
    store.record_tray("1", "one", [WORLD_PETS_ID, "ended", "running"], order=4)

    store.forget_ended(5000.0 + QUEST_WORD_GRACE_SECONDS)
    assert store.game_tied_ids() == frozenset({WORLD_PETS_ID, "ended", "running"})
    assert store.sitewide("ended-sitewide") is True

    store.forget_ended(5000.0 + QUEST_WORD_GRACE_SECONDS + 1)
    assert store.game_tied_ids() == frozenset({WORLD_PETS_ID, "running"})
    assert store.sitewide("ended-sitewide") is False
    assert store.state("1", "ended") is None
    assert store.state("1", "running") == TRAY_LISTED
    assert store.state("1", WORLD_PETS_ID) == TRAY_LISTED


def test_a_failed_tray_read_records_nothing():
    twitch, clock = game_tied_twitch(
        {
            "1": [world_pets_tray("IN_PROGRESS", 20)],
            "2": RetryError("DropChannelCampaignsProgress", []),
        }
    )
    twitch._Twitch__get_campaigns_from_channel_id("1", login="one")
    clock.now += QUEST_TRAY_LISTED_FRESH_SECONDS + 1

    assert twitch._Twitch__get_campaigns_from_channel_id(
        "2", login="two", fallback=False
    ) == ([], False, False)
    assert twitch.quest_participation.state("2", WORLD_PETS_ID) is None

    # Nor does a failed read of a channel known to list the quest move its
    # listing's time: it stays a stale listing.
    twitch.gql.get_channel_drop_campaigns_progress = lambda channel_id: (
        _ for _ in ()
    ).throw(RetryError("DropChannelCampaignsProgress", []))
    twitch._Twitch__get_campaigns_from_channel_id("1", login="one")
    assert twitch.quest_participation.state("1", WORLD_PETS_ID) == TRAY_LISTED_STALE


# --- The channel listing path, end to end ---


def test_live_tray_stores_the_quest_game_tied_and_its_channel_takes_part():
    twitch, _ = game_tied_twitch(
        {TOONIVERSAL_ID: [world_pets_tray(), dog_badge_tray()]}
    )

    campaigns, available, answered = twitch._Twitch__get_campaigns_from_channel_id(
        TOONIVERSAL_ID, login=TOONIVERSAL
    )

    assert (available, answered) == (True, True)
    stored = twitch.watch_reward_campaigns[WORLD_PETS_ID]
    assert is_game_tied_campaign(stored)
    assert stored["_watch_reward"]["game"] == FALLOUT_76_CATEGORY
    assert [campaign["id"] for campaign in campaigns] == [WORLD_PETS_ID, SUB_ONLY_ID]
    assert campaigns[0] is stored
    # The subscription-only campaign is still a Drop campaign of the game.
    assert SUB_ONLY_ID not in twitch.watch_reward_campaigns
    participation = twitch.quest_participation
    assert participation.eligible(TOONIVERSAL_ID, WORLD_PETS_ID) is True
    assert participation.listing_channels(WORLD_PETS_ID) == [
        (TOONIVERSAL_ID, TOONIVERSAL, True)
    ]
    # Another channel's tray, without it, is an absence.
    twitch.gql.get_channel_drop_campaigns_progress = lambda channel_id: (
        Parser().parse_drop_channel_campaigns_progress(tray_answer(dog_badge_tray()))
    )
    twitch._Twitch__get_campaigns_from_channel_id("777", login="top-channel")
    assert participation.state("777", WORLD_PETS_ID) == TRAY_ABSENT


def test_a_record_stored_without_the_mark_is_marked_from_the_listing():
    # The reward-group lookup converted it before the listing was read: the
    # record stored is still game-tied once a listing said so, and a later
    # record keeps the mark.
    twitch, _ = game_tied_twitch()
    stored = twitch._Twitch__remember_watch_reward_campaign(
        campaign_from_reward_groups(world_pets_tray("IN_PROGRESS", 20))
    )
    assert is_game_tied_campaign(stored)
    assert stored["_watch_reward"]["game"] == FALLOUT_76_CATEGORY

    forget_every_quest(twitch)
    newer = twitch._Twitch__remember_watch_reward_campaign(
        campaign_from_reward_groups(world_pets_tray("IN_PROGRESS", 30))
    )
    assert newer is not stored and is_game_tied_campaign(newer)
    # Stored, it is known as game-tied again.
    assert twitch.quest_participation.game_tied(WORLD_PETS_ID) == FALLOUT_76_CATEGORY


# --- The claim ---


def test_a_claimable_game_tied_code_reward_is_claimed_without_a_link_warning(caplog):
    twitch, _ = game_tied_twitch({TOONIVERSAL_ID: [world_pets_tray("CLAIMABLE", 60)]})

    with caplog.at_level(logging.DEBUG):
        twitch._Twitch__get_campaigns_from_channel_id(TOONIVERSAL_ID, login=TOONIVERSAL)

    assert twitch.gql.claims == [f"viewer-1#{WORLD_PETS_ID}#world-pets-group"]
    assert not any("link your game account" in r.getMessage() for r in caplog.records)
    assert not getattr(twitch, "reward_group_link_warned", None)
    assert not getattr(twitch, "reward_group_finished_ids", None)


# --- Selection ---


@pytest.mark.parametrize("checked", ["by the channel's check", "not yet"])
def test_game_tied_quest_counts_only_on_a_channel_whose_tray_lists_it(checked):
    twitch, _ = game_tied_twitch()
    store_world_pets(twitch)
    if checked == "not yet":
        twitch.active_drop_campaigns = {
            "fallout-76": [
                {
                    "id": WORLD_PETS_ID,
                    "name": "World Pets",
                    "all_channels": False,
                    "channels": ["quest-channel"],
                }
            ]
        }
    else:
        twitch.category_campaign_eligibility = {("fallout-76", "quest-channel"): (1, 1)}
    streamer = fallout_channel(
        campaign_ids=() if checked == "not yet" else (WORLD_PETS_ID,)
    )
    participation = twitch.quest_participation

    participation.record_tray("4242", "quest-channel", [], order=1)
    assert twitch._Twitch__category_drops_condition(streamer) is False

    participation.record_tray("4242", "quest-channel", [WORLD_PETS_ID], order=2)
    assert twitch._Twitch__category_drops_condition(streamer) is True


def test_sitewide_quest_still_counts_on_any_channel_of_its_category():
    twitch, _ = game_tied_twitch()
    twitch.quest_participation = QuestParticipation()
    twitch._Twitch__remember_watch_reward_campaign(
        campaign_from_reward_groups(world_pets_tray("IN_PROGRESS", 20))
    )
    twitch.category_campaign_eligibility = {("fallout-76", "quest-channel"): (1, 1)}
    streamer = fallout_channel(campaign_ids=(WORLD_PETS_ID,))

    assert twitch._Twitch__category_drops_condition(streamer) is True
    # Even with a tray that left it out: a sitewide quest isn't judged so.
    twitch.quest_participation.record_tray("4242", "quest-channel", [], order=1)
    assert twitch._Twitch__category_drops_condition(streamer) is True


def test_the_current_watch_survives_a_failed_read_but_not_a_fresh_absence():
    twitch, clock = game_tied_twitch(
        {"4242": RetryError("DropChannelCampaignsProgress", [])}
    )
    store_world_pets(twitch)
    twitch.category_campaign_eligibility = {("fallout-76", "quest-channel"): (1, 1)}
    streamer = fallout_channel(campaign_ids=(WORLD_PETS_ID,))
    twitch.quest_participation.record_tray("4242", "quest-channel", [WORLD_PETS_ID], 1)
    clock.now += QUEST_TRAY_LISTED_FRESH_SECONDS + 1

    # The re-read failed: nothing recorded.
    twitch._Twitch__get_campaigns_from_channel_id("4242", login="quest-channel")
    assert twitch.quest_participation.state("4242", WORLD_PETS_ID) == TRAY_LISTED_STALE
    # A channel picked anew needs a fresh listing; the current watch keeps it.
    assert twitch._Twitch__category_drops_condition(streamer) is False
    twitch.last_drop_pick_streamer = "quest-channel"
    assert twitch._Twitch__category_drops_condition(streamer) is True

    twitch.quest_participation.record_tray("4242", "quest-channel", [], order=2)
    assert twitch._Twitch__category_drops_condition(streamer) is False


@pytest.mark.parametrize(
    "seen,pick,kept",
    [
        ("stale listing", True, True),
        ("stale listing", False, False),
        ("fresh absence", True, False),
    ],
)
def test_channel_check_counts_a_game_tied_quest_only_where_it_takes_part(
    seen, pick, kept
):
    # The tray read fails; the evaluation's allow-list still names the
    # channel, but it may be older than what its tray said since.
    twitch, clock = game_tied_twitch(
        {"4242": RetryError("DropChannelCampaignsProgress", [])}
    )
    store_world_pets(twitch)
    twitch.active_drop_campaigns = {
        "fallout-76": [
            {
                "id": WORLD_PETS_ID,
                "name": "World Pets",
                "all_channels": False,
                "channels": ["quest-channel"],
            }
        ]
    }
    twitch.quest_participation.record_tray(
        "4242", "quest-channel", [WORLD_PETS_ID] if seen == "stale listing" else [], 1
    )
    if seen == "stale listing":
        clock.now += QUEST_TRAY_LISTED_FRESH_SECONDS + 1
    if pick:
        twitch.last_drop_pick_streamer = "quest-channel"

    ids = twitch._Twitch__get_campaign_ids_from_streamer(fallout_channel())

    assert (WORLD_PETS_ID in ids) is kept


# --- Finding channels: the probe budget ---


def test_plan_reads_shares_the_budget_round_robin():
    store = QuestParticipation(clock=Clock())
    candidates = {
        quest: [(f"{quest}-{index}", f"login-{quest}-{index}") for index in range(30)]
        for quest in ("a", "b", "c")
    }
    for quest in candidates:
        store.note_game_tied(quest, {})

    first = store.plan_reads(candidates)
    second = store.plan_reads(candidates)

    assert len(first) == len(second) == QUEST_TRAY_READS_PER_REFRESH == 4
    assert [channel for channel, _ in first] == ["a-0", "b-0", "c-0", "a-1"]
    # The next plan starts a quest later, so the extra read moves on.
    assert [channel for channel, _ in second] == ["b-0", "c-0", "a-0", "b-1"]


def test_plan_reads_skips_fresh_answers_and_shares_a_channel():
    store = QuestParticipation(clock=Clock())
    store.note_game_tied("a", {})
    store.note_game_tied("b", {})
    store.record_tray("absent", None, [], order=1)

    planned = store.plan_reads(
        {
            "a": [("absent", None), ("shared", "s"), ("a-1", None)],
            "b": [("shared", "s")],
        },
        budget=4,
    )

    # "shared" answers for both quests: one read.
    assert planned == [("shared", "s"), ("a-1", None)]


def probe_twitch(monkeypatch, quests, directory, trays, calls):
    twitch, clock = game_tied_twitch(trays, calls=calls)
    for quest_id in quests:
        twitch.quest_participation.note_game_tied(quest_id, FALLOUT_76)

    def drops_directory(self, game_slug, game_id=None, channels=None):
        assert (game_slug, game_id) == ("fallout-76", "506246")
        if channels is not None:
            channels.extend(directory)
        return {login for _, login in directory}, False

    monkeypatch.setattr(Twitch, "_Twitch__get_drops_enabled_directory", drops_directory)
    records = [
        {
            **campaign_from_reward_groups(
                {**world_pets_tray("IN_PROGRESS", 20), "id": quest_id},
                game_tied=FALLOUT_76,
            ),
        }
        for quest_id in quests
    ]
    return twitch, clock, records


def test_probe_reads_at_most_four_trays_known_listing_channels_first(
    monkeypatch, caplog
):
    quests = ["quest-a", "quest-b", WORLD_PETS_ID]
    directory = [(str(5000 + index), f"channel-{index}") for index in range(40)]
    calls = []
    twitch, clock, records = probe_twitch(
        monkeypatch, quests, directory, {"5007": [world_pets_tray()]}, calls
    )
    # channel-7's tray listed World Pets 10 minutes ago: it is read first.
    twitch.quest_participation.record_tray("5007", "channel-7", [WORLD_PETS_ID], 1)
    clock.now += 600

    with caplog.at_level(logging.INFO, logger=twitch_module.__name__):
        found = twitch._Twitch__find_game_tied_quest_channels(records)

    assert len(calls) == QUEST_TRAY_READS_PER_REFRESH
    assert "5007" in calls
    # Every quest had a read of its own; channel-7 was World Pets'.
    order = sorted(quests)
    first_round = calls[: len(quests)]
    assert first_round[order.index(WORLD_PETS_ID)] == "5007"
    assert found == {"quest-a": [], "quest-b": [], WORLD_PETS_ID: ["channel-7"]}
    no_channel = [
        record.getMessage()
        for record in caplog.records
        if "no live channel found takes part" in record.getMessage()
    ]
    assert len(no_channel) == 2

    # Logged once per change: the next pass with none found says nothing.
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=twitch_module.__name__):
        twitch._Twitch__find_game_tied_quest_channels(records)
    assert not any(
        "no live channel found takes part" in record.getMessage()
        for record in caplog.records
    )


def test_probe_reads_nothing_for_a_quest_a_fresh_tray_lists(monkeypatch):
    calls = []
    twitch, _, records = probe_twitch(
        monkeypatch, [WORLD_PETS_ID], [("5000", "channel-0")], {}, calls
    )
    twitch.quest_participation.record_tray("5000", "channel-0", [WORLD_PETS_ID], 1)

    found = twitch._Twitch__find_game_tied_quest_channels(records)

    assert calls == []
    assert found == {WORLD_PETS_ID: ["channel-0"]}


# --- The evaluation ---


def test_game_tied_listing_is_looked_up_and_stored_game_tied(monkeypatch):
    lookups = []
    details = {
        "id": WORLD_PETS_ID,
        "name": "World Pets",
        "status": "ACTIVE",
        "startAt": START_AT,
        "endAt": END_AT,
        "game": {"id": "506246", "name": "Fallout 76"},
        "rewardGroups": [
            {**world_pets_group(), "self": None},
        ],
    }
    calls = []
    twitch, _ = game_tied_twitch(
        {TOONIVERSAL_ID: [world_pets_tray("IN_PROGRESS", 20)]}, calls=calls
    )
    forget_every_quest(twitch)

    def post_gql_request_raw(operation_name, payload):
        lookups.append((operation_name, payload["variables"]))
        return {"data": {"dropsCampaign": copy.deepcopy(details)}}

    twitch.gql.post_gql_request_raw = post_gql_request_raw
    # The game's Drops-enabled directory: its top channel first.
    directory = [("1", "top-channel"), (TOONIVERSAL_ID, TOONIVERSAL)]

    def drops_directory(self, game_slug, game_id=None, channels=None):
        if channels is not None:
            channels.extend(directory)
        return {login for _, login in directory}, True

    monkeypatch.setattr(Twitch, "_Twitch__get_drops_enabled_directory", drops_directory)

    (deadlines, _), entries = reward_tests.evaluation_entries(
        monkeypatch,
        twitch,
        [world_pets_listing()],
        requested=("fallout-76",),
        # The category directory (all channels, IDs only) is not where a
        # game-tied quest's progress is read from.
        channels=("2",),
    )

    assert lookups == [("RewardCampaignDetails", {"id": WORLD_PETS_ID})]
    stored = twitch.watch_reward_campaigns[WORLD_PETS_ID]
    assert is_game_tied_campaign(stored)
    # Only the channel whose tray lists it is the quest's allow-list.
    assert twitch.active_drop_campaigns["fallout-76"] == [
        {
            "id": WORLD_PETS_ID,
            "name": "World Pets",
            "all_channels": False,
            "channels": [TOONIVERSAL],
        }
    ]
    assert set(deadlines) == {"fallout-76"}
    assert [entry.get("skip_reason") for entry in entries] == [None]
    # The progress read went down the Drops-enabled directory, as the search
    # for channels taking part does, and stopped at the first tray listing
    # it: no other tray is read, and the search reads none.
    assert calls == ["1", TOONIVERSAL_ID]
    assert twitch.quest_participation.state("1", WORLD_PETS_ID) == TRAY_ABSENT


def test_evaluation_leaves_out_a_game_tied_quest_no_channel_takes_part_in(
    monkeypatch, caplog
):
    calls = []
    twitch, _ = game_tied_twitch({"1": [dog_badge_tray()]}, calls=calls)
    store_world_pets(twitch)
    directory = [("1", "top-channel")]

    def drops_directory(self, game_slug, game_id=None, channels=None):
        if channels is not None:
            channels.extend(directory)
        return {login for _, login in directory}, True

    monkeypatch.setattr(Twitch, "_Twitch__get_drops_enabled_directory", drops_directory)

    with caplog.at_level(logging.INFO, logger=twitch_module.__name__):
        (deadlines, _), entries = reward_tests.evaluation_entries(
            monkeypatch,
            twitch,
            [world_pets_listing()],
            requested=("fallout-76",),
            channels=(),
        )

    # The top Drops-enabled channel's tray was read, and left it out.
    assert calls == ["1"]
    assert twitch.quest_participation.state("1", WORLD_PETS_ID) == TRAY_ABSENT
    assert deadlines == {}
    assert "fallout-76" not in twitch.active_drop_campaigns
    assert [entry.get("skip_reason") for entry in entries] == [
        "no_participating_channel"
    ]
    assert any(
        "no live channel found takes part" in record.getMessage()
        for record in caplog.records
    )


# --- Review follow-ups ---


def selector_channel():
    """A category channel streaming Fallout 76, as the minute watcher's
    selection reads it."""
    streamer = _watch_streamer("quest-channel", from_category=True, drops_eligible=True)
    streamer.channel_id = "4242"
    streamer.stream.game_name = lambda: "Fallout 76"
    streamer.stream.game = {"id": "506246", "displayName": "Fallout 76"}
    streamer.stream.campaigns_ids = [WORLD_PETS_ID]
    streamer.stream.campaigns_ids_game_slug = "fallout-76"
    return streamer


@pytest.mark.parametrize("last_tray", ["stale listing", "fresh absence"])
def test_selector_rescues_the_pick_only_while_its_tray_still_lists_the_quest(
    last_tray,
):
    # The pick's own check fails for a reason the rescue is for (its
    # category's last evaluation counted nothing for it), and its
    # in-progress quest rows would hold it. They hold it only while the
    # channel takes part: a fresh tray read that left the quest out ends it.
    twitch, clock = game_tied_twitch()
    store_world_pets(twitch)
    twitch._Twitch__cache_drop_inventory_progress({})
    assert twitch.drop_inventory_progress["fallout-76"][0][0] == WORLD_PETS_ID
    twitch.evaluated_category_campaigns = {"fallout-76"}
    twitch.last_drop_pick_streamer = "quest-channel"
    twitch.category_campaign_deadlines = {}
    twitch.drop_watch_health = {}
    twitch.drop_slot_covering_streamer = None
    participation = twitch.quest_participation
    participation.record_tray("4242", "quest-channel", [WORLD_PETS_ID], 1)
    clock.now += QUEST_TRAY_LISTED_FRESH_SECONDS + 1
    if last_tray == "fresh absence":
        participation.record_tray("4242", "quest-channel", [], 2)
    streamer = selector_channel()

    selection = twitch._select_minute_watched_streamers(
        [streamer],
        [Priority.DROPS],
        Twitch._MinuteWatchedLoopState(),
        streams_watched=2,
        drop_progress_stall_minutes=0,
        drop_pick_stickiness_minutes=0,
        watch_streak_max_minutes=30,
    )

    assert twitch._Twitch__drops_condition(streamer) is False
    assert list(selection.streamers_watching) == (
        [0] if last_tray == "stale listing" else []
    )


def fallout_directory(monkeypatch, directory):
    """Fallout 76's Drops-enabled directory lists directory, complete."""

    def drops_directory(self, game_slug, game_id=None, channels=None):
        if channels is not None:
            channels.extend(directory)
        return {login for _, login in directory}, True

    monkeypatch.setattr(Twitch, "_Twitch__get_drops_enabled_directory", drops_directory)


def test_one_evaluation_reads_at_most_four_trays_and_never_a_fresh_absence_again(
    monkeypatch,
):
    # Two game-tied quests whose progress reads are due: those reads and
    # the search for channels taking part share one budget, and both pass
    # over a channel whose tray just left the quest out, so a later
    # evaluation reads other channels.
    directory = [(str(5000 + index), f"channel-{index}") for index in range(10)]
    calls = []
    twitch, clock = game_tied_twitch(
        {channel_id: [] for channel_id, _ in directory}, calls=calls
    )
    twitch.quest_participation.note_game_tied("quest-b", FALLOUT_76)
    for campaign_id in (WORLD_PETS_ID, "quest-b"):
        stored = twitch._Twitch__remember_watch_reward_campaign(
            campaign_from_reward_groups(
                {**world_pets_tray("IN_PROGRESS", 20), "id": campaign_id},
                game_tied=FALLOUT_76,
            )
        )
        # Its categories were looked up just now; its progress was read an
        # hour ago.
        stored["_watch_reward"]["categories_checked_at"] = stored["_watch_reward"][
            "read_at"
        ]
        stored["_watch_reward"]["read_at"] -= 3600
    fallout_directory(monkeypatch, directory)

    def run():
        return reward_tests.evaluation_entries(
            monkeypatch,
            twitch,
            [world_pets_listing(), world_pets_listing(id="quest-b", name="B")],
            requested=("fallout-76",),
            # The category's own directory, which a game-tied quest's
            # progress is not read from.
            channels=("9001", "9002"),
        )

    run()
    first = list(calls)
    assert len(first) == QUEST_TRAY_READS_PER_REFRESH
    assert set(first) <= {channel_id for channel_id, _ in directory}
    assert all(
        twitch.quest_participation.state(channel_id, quest) == TRAY_ABSENT
        for channel_id in first
        for quest in (WORLD_PETS_ID, "quest-b")
    )

    # Ten minutes on: the progress reads are due again, the absences are
    # still fresh.
    clock.now += 600
    for record in twitch.watch_reward_campaigns.values():
        record["_watch_reward"]["refresh_attempted_at"] = 0
    calls.clear()
    run()

    assert len(calls) == QUEST_TRAY_READS_PER_REFRESH
    assert not set(calls) & set(first)


def test_a_known_participant_past_the_directory_candidates_is_read_first(
    monkeypatch,
):
    # Rank 36 of the Drops-enabled directory: past its first
    # QUEST_TRAY_DIRECTORY_CANDIDATES channels, and live.
    directory = [(str(5000 + index), f"channel-{index}") for index in range(40)]
    calls = []
    twitch, clock, records = probe_twitch(
        monkeypatch, [WORLD_PETS_ID], directory, {"5035": [world_pets_tray()]}, calls
    )
    twitch.quest_participation.record_tray("5035", "channel-35", [WORLD_PETS_ID], 1)
    clock.now += QUEST_TRAY_LISTED_FRESH_SECONDS + 1

    found = twitch._Twitch__find_game_tied_quest_channels(records)

    assert calls[0] == "5035"
    assert found == {WORLD_PETS_ID: ["channel-35"]}


@pytest.mark.parametrize(
    "requested,searched",
    [
        # Only another game configured: the quest is nothing to watch for.
        (("other-game",), False),
        # The wildcard pass evaluates every category, the quest's included.
        (None, True),
    ],
)
def test_only_a_quest_of_a_category_evaluated_is_searched_for(
    monkeypatch, requested, searched
):
    calls = []
    twitch, _ = game_tied_twitch(calls=calls)
    store_world_pets(twitch)
    fallout_directory(
        monkeypatch, [(str(5000 + index), f"channel-{index}") for index in range(10)]
    )

    (deadlines, _), entries = reward_tests.evaluation_entries(
        monkeypatch, twitch, [world_pets_listing()], requested=requested, channels=()
    )

    assert deadlines == {}
    if searched:
        assert len(calls) == QUEST_TRAY_READS_PER_REFRESH
        assert [entry.get("skip_reason") for entry in entries] == [
            "no_participating_channel"
        ]
    else:
        assert calls == []
        assert [entry.get("skip_reason") for entry in entries] == [
            "category_not_configured"
        ]


def test_channel_listings_forget_expired_observations_without_an_evaluation():
    twitch, clock = game_tied_twitch(
        {"1": [world_pets_tray("IN_PROGRESS", 20)], "2": [dog_badge_tray()]}
    )
    participation = twitch.quest_participation
    twitch._Twitch__get_campaigns_from_channel_id("1", login="one")
    assert ("1", WORLD_PETS_ID) in participation._seen

    clock.now += QUEST_TRAY_KEEP_SECONDS
    twitch._Twitch__get_campaigns_from_channel_id("2", login="two")

    assert set(participation._seen) == {("2", WORLD_PETS_ID)}


# --- Round 2 review follow-ups ---

OTHER_GAME = {"id": "999", "slug": "other-game", "name": "Other Game"}


class WallClock:
    """Moves Twitch's wall clock (time.time and utc_now) and the store's
    clock together, from the moment the test starts."""

    def __init__(self, monkeypatch, clock):
        self.clock = clock
        self.base = time.time()
        self.base_utc = twitch_module.utc_now()
        self.offset = 0.0
        monkeypatch.setattr(twitch_module.time, "time", lambda: self.base + self.offset)
        monkeypatch.setattr(
            twitch_module,
            "utc_now",
            lambda: self.base_utc + timedelta(seconds=self.offset),
        )

    def advance(self, seconds):
        self.offset += seconds
        self.clock.now += seconds


def games_directory(monkeypatch, directories):
    """Each game's Drops-enabled directory, by game ID, complete."""

    def drops_directory(self, game_slug, game_id=None, channels=None):
        directory = directories.get(str(game_id), [])
        if channels is not None:
            channels.extend(directory)
        return {login for _, login in directory}, True

    monkeypatch.setattr(Twitch, "_Twitch__get_drops_enabled_directory", drops_directory)


def test_every_due_game_tied_quest_gets_a_read_in_each_evaluation(monkeypatch):
    # Quest A (Fallout 76): 30 Drops-enabled candidates, none taking part.
    # Quest B (another game): one participant. Both progress reads are due.
    # Planned together, B's participant is read in the first evaluation,
    # though A comes first and alone could use every read.
    fallout = [(str(5000 + index), f"fallout-{index}") for index in range(30)]
    other_game_category = [{"id": "999", "displayName": "Other Game"}]
    trays = {channel_id: [] for channel_id, _ in fallout}
    trays["7000"] = [
        {
            **world_pets_tray("IN_PROGRESS", 20, categories=other_game_category),
            "id": "quest-b",
            "name": "B",
            "game": {"id": "999", "name": "Other Game"},
        }
    ]
    calls = []
    twitch, clock = game_tied_twitch(trays, calls=calls)
    wall = WallClock(monkeypatch, clock)
    participation = forget_every_quest(twitch)
    participation.note_game_tied("quest-a", FALLOUT_76)
    participation.note_game_tied("quest-b", OTHER_GAME)
    for campaign_id, game, category in (
        ("quest-a", FALLOUT_76, "unset"),
        ("quest-b", OTHER_GAME, other_game_category),
    ):
        stored = twitch._Twitch__remember_watch_reward_campaign(
            campaign_from_reward_groups(
                {
                    **world_pets_tray("IN_PROGRESS", 20, categories=category),
                    "id": campaign_id,
                },
                game_tied=game,
            )
        )
        # Its categories were looked up just now; its progress was read an
        # hour ago.
        details = stored["_watch_reward"]
        details["categories_checked_at"] = details["read_at"]
        details["read_at"] -= 3600
    games_directory(monkeypatch, {"506246": fallout, "999": [("7000", "participant")]})

    def lookup(operation_name, payload):
        # The categories' recheck of a quest no channel reported for a while.
        campaign_id = payload["variables"]["id"]
        game = (
            {"id": "999", "name": "Other Game"}
            if campaign_id == "quest-b"
            else {"id": "506246", "name": "Fallout 76"}
        )
        categories = other_game_category if campaign_id == "quest-b" else "unset"
        details = {
            **world_pets_tray(categories=categories),
            "id": campaign_id,
            "status": "ACTIVE",
            "game": game,
        }
        details["rewardGroups"][0]["self"] = None
        return {"data": {"dropsCampaign": details}}

    twitch.gql.post_gql_request_raw = lookup
    listings = [
        world_pets_listing(id="quest-a", name="A"),
        world_pets_listing(id="quest-b", name="B", game=dict(OTHER_GAME)),
    ]

    # Evaluations at minutes 0, 30, 60 and 90.
    for minute in (0, 30, 60, 90):
        if minute:
            wall.advance(30 * 60)
        calls.clear()
        (_, _), entries = reward_tests.evaluation_entries(
            monkeypatch,
            twitch,
            copy.deepcopy(listings),
            requested=("fallout-76", "other-game"),
            channels=(),
        )

        assert len(calls) <= QUEST_TRAY_READS_PER_REFRESH, minute
        assert "7000" in calls, minute
        assert twitch.active_drop_campaigns["other-game"] == [
            {
                "id": "quest-b",
                "name": "B",
                "all_channels": False,
                "channels": ["participant"],
            }
        ], minute
        skip = {entry["campaign_id"]: entry.get("skip_reason") for entry in entries}
        assert skip == {"quest-a": "no_participating_channel", "quest-b": None}
        # A still had reads of its own.
        assert set(calls) - {"7000"}, minute


def test_a_fresh_listing_puts_a_due_read_off_until_it_is_stale_not_for_the_backoff(
    monkeypatch,
):
    # A repeat claim Twitch accepted, whose next window opened two minutes
    # after the tray listed it: the record says nothing of that window, and
    # the listing is fresh for five minutes. No read is made then, nor
    # counted as tried: the refresh is asked for as the listing goes stale,
    # and its read is made.
    calls = []
    wall = WallClock(monkeypatch, Clock())
    opens = (wall.base_utc + timedelta(seconds=120)).strftime("%Y-%m-%dT%H:%M:%SZ")
    group = world_pets_group("CLAIMABLE", 60)
    group["progressCriteria"]["isRepeatable"] = True
    group["progressCriteria"]["repeatableConfig"] = {"repeatableTimes": 3}
    group["self"]["nextEligibleAt"] = opens
    tray = {**world_pets_tray(), "rewardGroups": [group]}
    twitch, _ = game_tied_twitch({TOONIVERSAL_ID: [tray]}, wall.clock, calls)
    twitch._Twitch__get_campaigns_from_channel_id(TOONIVERSAL_ID, login=TOONIVERSAL)
    assert twitch.gql.claims == [f"viewer-1#{WORLD_PETS_ID}#world-pets-group"]
    stored = twitch.watch_reward_campaigns[WORLD_PETS_ID]
    stored["_watch_reward"]["categories_checked_at"] = wall.base
    fallout_directory(monkeypatch, [(TOONIVERSAL_ID, TOONIVERSAL)])

    def run():
        calls.clear()
        return reward_tests.evaluation_entries(
            monkeypatch,
            twitch,
            [world_pets_listing()],
            requested=("fallout-76",),
            channels=(),
        )

    # Two and a half minutes on: the window is open, the listing still
    # fresh. The opening is what has the categories refreshed.
    wall.advance(150)
    assert twitch.take_opened_watch_reward_start() is True
    run()

    assert calls == []
    record = twitch.watch_reward_campaigns[WORLD_PETS_ID]
    assert not record["_watch_reward"].get("refresh_attempted_at")
    # The next refresh comes as the listing goes stale, not 600 s on.
    stale_at = wall.base_utc + timedelta(seconds=QUEST_TRAY_LISTED_FRESH_SECONDS)
    pending = sorted(twitch.watch_reward_pending_starts)
    assert pending and stale_at < pending[0] <= stale_at + timedelta(seconds=2)

    wall.advance(QUEST_TRAY_LISTED_FRESH_SECONDS - 150 + 2)
    assert twitch.take_opened_watch_reward_start() is True
    run()

    assert calls == [TOONIVERSAL_ID]


# --- Round 3 review follow-ups ---

THIRD_GAME = {"id": "998", "slug": "third-game", "name": "Third Game"}


def three_due_quests(monkeypatch, trays, calls):
    """Quests A (Fallout 76), B (Other Game) and C (Third Game), each read
    an hour ago and due a progress read, each with one live channel in its
    game's directory: chan-a (6001), chan-b (6002) and chan-c (6003). One
    evaluation plans a read of each, in that order."""
    twitch, clock = game_tied_twitch(trays, calls=calls)
    wall = WallClock(monkeypatch, clock)
    participation = forget_every_quest(twitch)
    quests = {
        "quest-a": (FALLOUT_76, {"id": "506246", "name": "Fallout 76"}),
        "quest-b": (OTHER_GAME, {"id": "999", "name": "Other Game"}),
        "quest-c": (THIRD_GAME, {"id": "998", "name": "Third Game"}),
    }

    def categories(campaign_id):
        game, tray_game = quests[campaign_id]
        return [{"id": tray_game["id"], "displayName": game["name"]}]

    for campaign_id, (game, tray_game) in quests.items():
        participation.note_game_tied(campaign_id, game)
        stored = twitch._Twitch__remember_watch_reward_campaign(
            campaign_from_reward_groups(
                {
                    **world_pets_tray(
                        "IN_PROGRESS", 20, categories=categories(campaign_id)
                    ),
                    "id": campaign_id,
                    "game": tray_game,
                },
                game_tied=game,
            )
        )
        # Its categories were looked up just now; its progress was read an
        # hour ago.
        details = stored["_watch_reward"]
        details["categories_checked_at"] = details["read_at"]
        details["read_at"] -= 3600
    games_directory(
        monkeypatch,
        {
            "506246": [("6001", "chan-a")],
            "999": [("6002", "chan-b")],
            "998": [("6003", "chan-c")],
        },
    )

    def lookup(operation_name, payload):
        # The categories' recheck of a quest no channel reported for a while.
        campaign_id = payload["variables"]["id"]
        details = {
            **world_pets_tray(categories=categories(campaign_id)),
            "id": campaign_id,
            "status": "ACTIVE",
            "game": quests[campaign_id][1],
        }
        details["rewardGroups"][0]["self"] = None
        return {"data": {"dropsCampaign": details}}

    twitch.gql.post_gql_request_raw = lookup
    listings = [
        world_pets_listing(id=campaign_id, name=campaign_id, game=dict(game))
        for campaign_id, (game, _) in quests.items()
    ]

    def run():
        calls.clear()
        return reward_tests.evaluation_entries(
            monkeypatch,
            twitch,
            copy.deepcopy(listings),
            requested=("fallout-76", "other-game", "third-game"),
            channels=(),
        )

    return twitch, wall, run


def claimable_quest_a_tray():
    return [
        {
            **world_pets_tray("CLAIMABLE", 60),
            "id": "quest-a",
            "game": {"id": "506246", "name": "Fallout 76"},
        }
    ]


def refuse_the_first_claim(twitch):
    """The claim the listing of chan-a sends is refused; any later one is
    accepted. Only the evaluation's pass over the waiting claims (see
    __claim_waiting_watch_rewards_by_deadline) sends it again."""
    claims = twitch.gql.claims

    def claim(instance_id):
        claims.append(instance_id)
        if len(claims) == 1:
            return SimpleNamespace(status="UNKNOWN", errors=["service error"])
        return SimpleNamespace(status="ELIGIBLE_FOR_ALL", errors=[])

    twitch.gql.claim_drop_rewards = claim
    return claims


A_CLAIM = "viewer-1#quest-a#world-pets-group"


def test_a_tray_read_that_raises_leaves_the_other_quests_read_and_finished(
    monkeypatch, caplog
):
    # A's read finds its reward claimable (the listing's claim is refused,
    # so it waits), B's read raises, C's is still made, and A's waiting claim
    # is still sent in that evaluation.
    calls = []
    trays = {
        "6001": claimable_quest_a_tray(),
        "6002": RuntimeError("tray answer could not be parsed"),
        "6003": [],
    }
    twitch, _, run = three_due_quests(monkeypatch, trays, calls)
    claims = refuse_the_first_claim(twitch)

    with caplog.at_level(logging.WARNING):
        run()

    assert calls == ["6001", "6002", "6003"]
    assert claims == [A_CLAIM, A_CLAIM]
    assert "Reading the Drops tray of 'chan-b' for game-tied quests failed" in (
        caplog.text
    )
    # The failed read recorded nothing for B.
    assert twitch.quest_participation.listing_channels("quest-b") == []


def test_a_stop_during_the_tray_reads_still_finishes_the_quests_already_read(
    monkeypatch,
):
    # B's read is stopped (Ctrl+C): the stop ends the evaluation, but A,
    # read before it, is finished first and its waiting claim sent.
    calls = []
    trays = {
        "6001": claimable_quest_a_tray(),
        "6002": KeyboardInterrupt(),
        "6003": [],
    }
    twitch, _, run = three_due_quests(monkeypatch, trays, calls)
    claims = refuse_the_first_claim(twitch)

    with pytest.raises(KeyboardInterrupt):
        run()

    assert calls == ["6001", "6002"]
    assert claims == [A_CLAIM, A_CLAIM]


def test_a_quest_whose_tray_read_was_never_made_is_not_stamped_as_tried(
    monkeypatch,
):
    # B's read raises past the evaluation before C's read is made. C was not
    # read, so it is not stamped as tried: the next evaluation reads it
    # rather than waiting out the retry backoff. B's read, stopped before it
    # answered, backs off like a failed one. A's tray answered without A:
    # that is no failure, so A does not back off either.
    calls = []
    trays = {"6001": [], "6002": KeyboardInterrupt(), "6003": []}
    twitch, wall, run = three_due_quests(monkeypatch, trays, calls)

    with pytest.raises(KeyboardInterrupt):
        run()

    assert calls == ["6001", "6002"]
    records = twitch.watch_reward_campaigns
    assert not records["quest-a"]["_watch_reward"].get("refresh_attempted_at")
    assert records["quest-b"]["_watch_reward"].get("refresh_attempted_at")
    assert not records["quest-c"]["_watch_reward"].get("refresh_attempted_at")

    trays["6002"] = []
    wall.advance(60)
    run()

    assert "6003" in calls


# --- Round 4 review follow-ups ---


def tray_failures(caplog, login):
    return caplog.text.count(
        f"Reading the Drops tray of '{login}' for game-tied quests failed"
    )


def test_a_failed_progress_read_is_not_made_again_by_the_search_within_the_backoff(
    monkeypatch, caplog
):
    # B's progress read fails. A minute later its progress read is backing
    # off, and the search for channels taking part in B must back off too:
    # chan-b is not read again, nor B stamped anew, until the backoff is
    # over.
    calls = []
    trays = {
        "6001": [],
        "6002": RuntimeError("tray answer could not be parsed"),
        "6003": [],
    }
    twitch, wall, run = three_due_quests(monkeypatch, trays, calls)
    records = twitch.watch_reward_campaigns

    with caplog.at_level(logging.WARNING):
        run()
    assert "6002" in calls
    assert tray_failures(caplog, "chan-b") == 1
    attempted_at = records["quest-b"]["_watch_reward"]["refresh_attempted_at"]
    assert attempted_at

    wall.advance(60)
    with caplog.at_level(logging.WARNING):
        run()
    assert "6002" not in calls
    assert tray_failures(caplog, "chan-b") == 1
    assert records["quest-b"]["_watch_reward"]["refresh_attempted_at"] == attempted_at

    # Past the backoff its reads resume.
    wall.advance(twitch_module.WATCH_REWARD_PROGRESS_REFRESH_SECONDS)
    with caplog.at_level(logging.WARNING):
        run()
    assert "6002" in calls
    assert tray_failures(caplog, "chan-b") == 2


def test_a_failed_search_read_backs_off_like_a_progress_read(monkeypatch, caplog):
    # World Pets' progress was read just now, so no progress read is due,
    # but no tray lists it freshly: the search for channels taking part
    # reads chan-b, which fails. That failure is stamped as a try, so the
    # next evaluation a minute later reads nothing, and once the backoff is
    # over chan-b is read again.
    calls = []
    wall = WallClock(monkeypatch, Clock())
    twitch, _ = game_tied_twitch(
        {"6002": RuntimeError("tray answer could not be parsed")}, wall.clock, calls
    )
    stored = store_world_pets(twitch)
    details = stored["_watch_reward"]
    details["categories_checked_at"] = details["read_at"]
    assert details["progress_known"] is True
    assert not details["refresh_attempted_at"]
    fallout_directory(monkeypatch, [("6002", "chan-b")])

    def run():
        calls.clear()
        with caplog.at_level(logging.WARNING):
            return reward_tests.evaluation_entries(
                monkeypatch,
                twitch,
                [world_pets_listing()],
                requested=("fallout-76",),
                channels=(),
            )

    run()
    assert calls == ["6002"]
    assert tray_failures(caplog, "chan-b") == 1
    record = twitch.watch_reward_campaigns[WORLD_PETS_ID]
    attempted_at = record["_watch_reward"]["refresh_attempted_at"]
    assert attempted_at

    wall.advance(60)
    run()
    assert calls == []
    assert tray_failures(caplog, "chan-b") == 1
    assert record["_watch_reward"]["refresh_attempted_at"] == attempted_at

    wall.advance(twitch_module.WATCH_REWARD_PROGRESS_REFRESH_SECONDS)
    run()
    assert calls == ["6002"]
    assert tray_failures(caplog, "chan-b") == 2


# --- Only a failed read backs off ---


def test_a_tray_answering_without_the_quest_does_not_hold_the_next_reads_back(
    monkeypatch, caplog
):
    # World Pets' progress read is due. chan-b's tray answers without it: an
    # absence, not a failed read, so a minute later the next evaluation reads
    # chan-d, which went live meanwhile, without waiting 10 minutes. With
    # every live channel a fresh absence it has no channel left to try: that
    # backs off, so chan-e, live a minute later, is read only after the
    # backoff.
    calls = []
    wall = WallClock(monkeypatch, Clock())
    trays = {"6002": [], "6004": [], "6005": [world_pets_tray("IN_PROGRESS", 30)]}
    twitch, _ = game_tied_twitch(trays, wall.clock, calls)
    stored = store_world_pets(twitch)
    details = stored["_watch_reward"]
    details["categories_checked_at"] = details["read_at"]
    details["read_at"] -= 3600
    directory = [("6002", "chan-b")]
    fallout_directory(monkeypatch, directory)

    def run():
        calls.clear()
        with caplog.at_level(logging.WARNING):
            return reward_tests.evaluation_entries(
                monkeypatch,
                twitch,
                [world_pets_listing()],
                requested=("fallout-76",),
                channels=(),
            )

    def attempted_at():
        record = twitch.watch_reward_campaigns[WORLD_PETS_ID]
        return record["_watch_reward"].get("refresh_attempted_at")

    run()
    assert calls == ["6002"]
    assert twitch.quest_participation.state("6002", WORLD_PETS_ID) == TRAY_ABSENT
    assert not attempted_at()

    wall.advance(60)
    directory.append(("6004", "chan-d"))
    run()
    assert calls == ["6004"]
    assert not attempted_at()

    # No channel left to try: nothing read, and that backs off.
    wall.advance(60)
    run()
    assert calls == []
    assert attempted_at()

    wall.advance(60)
    directory.append(("6005", "chan-e"))
    run()
    assert calls == []

    wall.advance(twitch_module.WATCH_REWARD_PROGRESS_REFRESH_SECONDS)
    run()
    assert calls == ["6005"]
    assert twitch.active_drop_campaigns["fallout-76"][0]["channels"] == ["chan-e"]
    assert "for game-tied quests failed" not in caplog.text


def failing_finish_of_quest_a(monkeypatch):
    """Finishing quest A's progress raises OSError; the others finish as
    usual. Returns the IDs whose progress was finished (or tried), and those
    evaluated after it, in order."""
    finish = Twitch._Twitch__finish_game_tied_progress
    retry = Twitch._Twitch__retry_unaccepted_reward_claims
    finished, evaluated = [], []

    def finish_progress(self, campaign, lane_read, outcome):
        finished.append(campaign["id"])
        if campaign["id"] == "quest-a":
            raise OSError("disk full")
        return finish(self, campaign, lane_read, outcome)

    def retry_claims(self, campaign_id, *args, **kwargs):
        evaluated.append(campaign_id)
        return retry(self, campaign_id, *args, **kwargs)

    monkeypatch.setattr(Twitch, "_Twitch__finish_game_tied_progress", finish_progress)
    monkeypatch.setattr(Twitch, "_Twitch__retry_unaccepted_reward_claims", retry_claims)
    return finished, evaluated


def test_a_finish_failing_during_a_stop_leaves_the_others_finished_and_the_stop_raised(
    monkeypatch, caplog
):
    # C's read is stopped (Ctrl+C) after A's and B's. Finishing A raises
    # OSError: B and C are finished all the same, and the stop, not the OSError,
    # ends the evaluation.
    calls = []
    trays = {"6001": [], "6002": [], "6003": KeyboardInterrupt()}
    twitch, _, run = three_due_quests(monkeypatch, trays, calls)
    finished, evaluated = failing_finish_of_quest_a(monkeypatch)

    with caplog.at_level(logging.WARNING), pytest.raises(KeyboardInterrupt):
        run()

    assert calls == ["6001", "6002", "6003"]
    # C's read was made when the stop came, so C is finished too.
    assert finished == ["quest-a", "quest-b", "quest-c"]
    assert evaluated == ["quest-b", "quest-c"]
    assert (
        caplog.text.count(
            "Finishing reward campaign 'World Pets' while stopping failed (OSError)"
        )
        == 1
    )


def test_a_finish_failing_without_a_stop_still_raises(monkeypatch):
    calls = []
    trays = {"6001": [], "6002": [], "6003": []}
    twitch, _, run = three_due_quests(monkeypatch, trays, calls)
    finished, _ = failing_finish_of_quest_a(monkeypatch)

    with pytest.raises(OSError):
        run()

    assert calls == ["6001", "6002", "6003"]
    assert finished == ["quest-a"]


# --- Cold review follow-ups ---


def world_pets_lane_group(name, lane, status="IN_PROGRESS", minutes=10):
    """A World Pets WATCH group on one of the two lanes of track-1."""
    group = world_pets_group(status, minutes)
    group.update(id=f"world-pets-{lane}", name=name, track="track-1", lane=lane)
    group["rewards"] = [
        {**group["rewards"][0], "id": f"world-pets-{lane}-reward", "name": name}
    ]
    return group


def world_pets_lane_tray(status="IN_PROGRESS", minutes=10):
    """World Pets as a tray lists it with one group on each lane of track-1:
    the account picks one of them."""
    return {
        **world_pets_tray(),
        "rewardGroups": [
            world_pets_lane_group("Lane A", "lane-1", status, minutes),
            world_pets_lane_group("Lane B", "lane-2", status, minutes),
        ],
    }


def test_a_tray_listing_a_quest_awaiting_a_lane_records_the_channel_as_listing_it():
    # The tray lists World Pets, but no lane of its track is selected: the
    # conversion leaves the quest out. The channel still takes part in it,
    # and is not passed over as an absence for an hour.
    twitch, clock = game_tied_twitch({TOONIVERSAL_ID: [world_pets_lane_tray()]})

    campaigns, available, answered = twitch._Twitch__get_campaigns_from_channel_id(
        TOONIVERSAL_ID, login=TOONIVERSAL
    )

    assert (available, answered) == (True, True)
    assert campaigns == []
    participation = twitch.quest_participation
    assert participation.state(TOONIVERSAL_ID, WORLD_PETS_ID) == TRAY_LISTED
    # Once the listing is no longer fresh, the channel is the one read again
    # (after a lane is selected, say), not an hour-long absence.
    clock.now += QUEST_TRAY_LISTED_FRESH_SECONDS + 1
    assert participation.plan_reads(
        {WORLD_PETS_ID: [(TOONIVERSAL_ID, TOONIVERSAL)]}
    ) == [(TOONIVERSAL_ID, TOONIVERSAL)]


def stored_group_ids(twitch):
    return [
        drop[REWARD_GROUP_KEY]["id"]
        for drop in twitch.watch_reward_campaigns[WORLD_PETS_ID]["timeBasedDrops"]
    ]


def test_a_lane_switch_reads_the_tray_a_fresh_listing_of_the_old_lane_came_from(
    monkeypatch,
):
    # The tray was converted with lane A selected, a minute ago. The account
    # then selects lane B: the fresh listing holds only A's group, so the
    # next evaluation reads the tray again and stores B's.
    calls = []
    wall = WallClock(monkeypatch, Clock())
    twitch, _ = game_tied_twitch(
        {TOONIVERSAL_ID: [world_pets_lane_tray()]}, wall.clock, calls
    )
    # Its own clock, so its next read can be due while the listing is fresh.
    lanes_clock = Clock()
    selections = TrackSelections(clock=lanes_clock)
    twitch.reward_track_selections = selections
    twitch.gql.parser.track_selections = selections
    selected = {"track-1": "lane-1"}
    twitch.gql.get_reward_track_selections = lambda tracks: dict(selected)

    def lookup(operation_name, payload):
        details = {**world_pets_lane_tray(), "status": "ACTIVE"}
        for group in details["rewardGroups"]:
            group["self"] = None
        return {"data": {"dropsCampaign": details}}

    twitch.gql.post_gql_request_raw = lookup
    # The first listing names the track, whose lane is read after it; the
    # second is converted with lane A.
    for _ in range(2):
        twitch._Twitch__get_campaigns_from_channel_id(TOONIVERSAL_ID, login=TOONIVERSAL)
    assert stored_group_ids(twitch) == ["world-pets-lane-1"]
    twitch.watch_reward_campaigns[WORLD_PETS_ID]["_watch_reward"][
        "categories_checked_at"
    ] = wall.base
    fallout_directory(monkeypatch, [(TOONIVERSAL_ID, TOONIVERSAL)])

    wall.advance(60)
    lanes_clock.now += TRACK_SELECTION_REFRESH_SECONDS
    selected["track-1"] = "lane-2"
    twitch._Twitch__refresh_track_selections()
    assert twitch._Twitch__lane_read(WORLD_PETS_ID) is not None
    assert twitch.quest_participation.state(TOONIVERSAL_ID, WORLD_PETS_ID) == (
        TRAY_LISTED
    )

    calls.clear()
    reward_tests.evaluation_entries(
        monkeypatch,
        twitch,
        [world_pets_listing()],
        requested=("fallout-76",),
        channels=(),
    )

    assert calls == [TOONIVERSAL_ID]
    assert stored_group_ids(twitch) == ["world-pets-lane-2"]
    # The listing requested after the pick answered the lane's read.
    assert twitch._Twitch__lane_read(WORLD_PETS_ID) is None


def test_the_newest_listing_word_on_a_quest_wins():
    store = QuestParticipation(clock=Clock())
    store.note_game_tied(WORLD_PETS_ID, FALLOUT_76, order=5)

    # An older listing that lands later changes nothing.
    assert store.note_sitewide(WORLD_PETS_ID, order=4) is False
    assert store.game_tied(WORLD_PETS_ID) == FALLOUT_76_CATEGORY
    assert store.note_sitewide(WORLD_PETS_ID, order=6) is True
    store.note_game_tied(WORLD_PETS_ID, FALLOUT_76, order=5)
    # Nor does a stored record's mark, which has no listing order.
    store.note_game_tied(WORLD_PETS_ID, FALLOUT_76)
    assert store.game_tied(WORLD_PETS_ID) is None
    assert store.sitewide(WORLD_PETS_ID) is True
    store.note_game_tied(WORLD_PETS_ID, FALLOUT_76, order=7)
    assert store.game_tied(WORLD_PETS_ID) == FALLOUT_76_CATEGORY


def test_a_quest_the_listing_turns_sitewide_loses_its_game_tied_mark(monkeypatch):
    # The listing first ties World Pets to Fallout 76; tooniversal's tray
    # lists it and quest-channel's doesn't. Then Twitch lists it as
    # sitewide: the stored record is no longer game-tied, a later tray
    # record doesn't bring the mark back, and quest-channel counts again.
    trays = {TOONIVERSAL_ID: [world_pets_tray("IN_PROGRESS", 20)], "4242": []}
    twitch, _ = game_tied_twitch(trays)
    forget_every_quest(twitch)
    fallout_directory(monkeypatch, [(TOONIVERSAL_ID, TOONIVERSAL)])
    twitch.category_campaign_eligibility = {("fallout-76", "quest-channel"): (1, 1)}
    streamer = fallout_channel(campaign_ids=(WORLD_PETS_ID,))

    def lookup(operation_name, payload):
        details = {**world_pets_tray(), "status": "ACTIVE"}
        details["rewardGroups"][0]["self"] = None
        return {"data": {"dropsCampaign": details}}

    twitch.gql.post_gql_request_raw = lookup

    def run(listing):
        reward_tests.evaluation_entries(
            monkeypatch,
            twitch,
            [listing],
            requested=("fallout-76",),
            channels=(),
        )

    run(world_pets_listing())
    for channel_id, login in ((TOONIVERSAL_ID, TOONIVERSAL), ("4242", "quest-channel")):
        twitch._Twitch__get_campaigns_from_channel_id(channel_id, login=login)
    stored = twitch.watch_reward_campaigns[WORLD_PETS_ID]
    stored["_watch_reward"]["categories_checked_at"] = stored["_watch_reward"][
        "read_at"
    ]
    assert is_game_tied_campaign(stored)
    assert twitch._Twitch__category_drops_condition(streamer) is False

    run(world_pets_listing(isSitewide=True, game=None))

    assert not is_game_tied_campaign(twitch.watch_reward_campaigns[WORLD_PETS_ID])
    assert twitch.quest_participation.game_tied(WORLD_PETS_ID) is None
    # A tray record, which carries no isSitewide, stays sitewide. Its tray
    # lists it as a sitewide quest: with no game.
    trays[TOONIVERSAL_ID] = [{**world_pets_tray("IN_PROGRESS", 30), "game": None}]
    twitch._Twitch__get_campaigns_from_channel_id(TOONIVERSAL_ID, login=TOONIVERSAL)
    newer = twitch.watch_reward_campaigns[WORLD_PETS_ID]
    assert newer is not stored and not is_game_tied_campaign(newer)
    assert twitch.quest_participation.game_tied(WORLD_PETS_ID) is None
    twitch._Twitch__get_campaigns_from_channel_id("4242", login="quest-channel")
    assert twitch._Twitch__category_drops_condition(streamer) is True
    # Nor does a record converted while the quest was still known as
    # game-tied, stored after the listing said it is sitewide.
    late = twitch._Twitch__remember_watch_reward_campaign(
        campaign_from_reward_groups(
            world_pets_tray("IN_PROGRESS", 40), game_tied=FALLOUT_76
        )
    )
    assert not is_game_tied_campaign(late)
    assert twitch.quest_participation.game_tied(WORLD_PETS_ID) is None
    assert twitch._Twitch__category_drops_condition(streamer) is True


# --- Second cold review follow-ups ---


def world_pets_details_lookup(operation_name, payload):
    """RewardCampaignDetails for World Pets, as the evaluation looks it up."""
    details = {**world_pets_tray(), "status": "ACTIVE"}
    details["rewardGroups"][0]["self"] = None
    return {"data": {"dropsCampaign": details}}


@pytest.mark.parametrize("source", ["dashboard", "listing query"])
def test_a_listing_read_outside_the_evaluation_has_a_tray_convert_the_quest(
    source, caplog
):
    # Categories and discovery off: no evaluation runs. A configured
    # channel's tray lists World Pets CLAIMABLE after the startup print read
    # the listings: the quest is converted and claimed as a quest, not held
    # for a game account link as a Drop campaign of Fallout 76. The Twitch is
    # fresh: nothing registered World Pets before the listing read.
    participation = QuestParticipation(clock=Clock())
    gql = tray_gql(participation, {TOONIVERSAL_ID: [world_pets_tray("CLAIMABLE", 60)]})
    twitch = reward_tests.bare_twitch(gql)
    twitch.quest_participation = participation
    listing = world_pets_listing()
    del listing["_is_reward_campaign"]
    on_dashboard = [listing] if source == "dashboard" else []
    on_listing_query = [listing] if source == "listing query" else []
    gql.get_viewer_drops_dashboard = lambda: SimpleNamespace(
        raw_response={
            "data": {
                "currentUser": {
                    "dropCampaigns": [],
                    "rewardCampaignsAvailableToUser": copy.deepcopy(on_dashboard),
                }
            }
        }
    )
    gql.post_gql_request_raw = lambda operation_name, payload: {
        "data": {"rewardCampaignsAvailableToUser": copy.deepcopy(on_listing_query)}
    }
    assert participation.game_tied(WORLD_PETS_ID) is None

    twitch.log_open_drop_campaigns()

    with caplog.at_level(logging.DEBUG):
        campaigns, _, answered = twitch._Twitch__get_campaigns_from_channel_id(
            TOONIVERSAL_ID, login=TOONIVERSAL
        )

    assert answered is True
    assert [campaign["id"] for campaign in campaigns] == [WORLD_PETS_ID]
    assert FINISHED_GROUP_KEY not in campaigns[0]["timeBasedDrops"][0]
    assert is_game_tied_campaign(campaigns[0])
    assert twitch.gql.claims == [f"viewer-1#{WORLD_PETS_ID}#world-pets-group"]
    assert not any("link your game account" in r.getMessage() for r in caplog.records)
    assert not getattr(twitch, "reward_group_finished_ids", None)
    assert participation.game_tied(WORLD_PETS_ID) == FALLOUT_76_CATEGORY


@pytest.mark.parametrize("newer_sitewide", [True, False])
def test_the_newer_listing_word_on_sitewide_wins_the_merge(monkeypatch, newer_sitewide):
    # The dashboard, requested first, and the listing query, requested after
    # it, disagree on whether World Pets is sitewide: Twitch changed it
    # between the two, or the dashboard is stale. The listing query's word
    # stands.
    twitch, _ = game_tied_twitch()
    participation = forget_every_quest(twitch)
    twitch.gql.post_gql_request_raw = world_pets_details_lookup
    fallout_directory(monkeypatch, [])
    older = world_pets_listing(isSitewide=not newer_sitewide)
    newer = world_pets_listing(isSitewide=newer_sitewide)
    monkeypatch.setattr(
        Twitch,
        "_Twitch__get_reward_campaigns_raw_query",
        lambda self: ([copy.deepcopy(newer)], {}),
    )

    reward_tests.evaluation_entries(
        monkeypatch,
        twitch,
        [older],
        requested=("fallout-76",),
        channels=(),
        raw_query_patched=True,
    )

    assert participation.sitewide(WORLD_PETS_ID) is newer_sitewide
    if newer_sitewide:
        assert participation.game_tied(WORLD_PETS_ID) is None
    else:
        assert participation.game_tied(WORLD_PETS_ID) == FALLOUT_76_CATEGORY


def test_null_tray_answers_are_absences_that_do_not_back_off(monkeypatch, caplog):
    # World Pets' progress read is due. The four trays read answer, without
    # errors, channelDropCampaignsProgress: null. That is an answer (World
    # Pets absent there), not a failed read: nothing backs off, and a minute
    # later the next evaluation reads the two directory candidates left.
    calls = []
    wall = WallClock(monkeypatch, Clock())
    directory = [(str(6000 + index), f"chan-{index}") for index in range(6)]
    trays = {channel_id: NULL_TRAY for channel_id, _ in directory}
    twitch, _ = game_tied_twitch(trays, wall.clock, calls)
    twitch.log_drop_checks = True
    stored = store_world_pets(twitch)
    details = stored["_watch_reward"]
    details["categories_checked_at"] = details["read_at"]
    details["read_at"] -= 3600
    fallout_directory(monkeypatch, directory)

    def run():
        calls.clear()
        with caplog.at_level(logging.DEBUG):
            reward_tests.evaluation_entries(
                monkeypatch,
                twitch,
                [world_pets_listing()],
                requested=("fallout-76",),
                channels=(),
            )

    def attempted_at():
        record = twitch.watch_reward_campaigns[WORLD_PETS_ID]
        return record["_watch_reward"].get("refresh_attempted_at")

    run()
    first = list(calls)
    assert len(first) == QUEST_TRAY_READS_PER_REFRESH
    assert all(
        twitch.quest_participation.state(channel_id, WORLD_PETS_ID) == TRAY_ABSENT
        for channel_id in first
    )
    assert not attempted_at()
    assert "did not answer" not in caplog.text

    wall.advance(60)
    run()
    assert sorted(calls) == sorted(
        {channel_id for channel_id, _ in directory} - set(first)
    )


# --- Third cold review follow-ups ---


def test_the_search_goes_on_through_every_candidate_at_runtime(monkeypatch):
    # World Pets is newly listed, tied to Fallout 76, and only the 20th of
    # the game's 30 Drops-enabled channels takes part. The category refresh
    # is six-hourly and wildcard discovery is off. The main loop's own
    # due-refresh step (the one that runs a refresh queued for a moment)
    # drives the evaluations: each reads four trays, and each asks for the
    # next refresh a minute later while candidates are left to read, so the
    # participant is found in the fifth refresh, inside the hour the
    # absences are kept. That refresh queues no further one for the search.
    calls = []
    wall = WallClock(monkeypatch, Clock())
    directory = [(str(6000 + index), f"chan-{index}") for index in range(30)]
    participant = directory[19]
    trays = {channel_id: [] for channel_id, _ in directory}
    trays[participant[0]] = [world_pets_tray("IN_PROGRESS", 20)]
    twitch, _ = game_tied_twitch(trays, wall.clock, calls)
    forget_every_quest(twitch)
    twitch.gql.post_gql_request_raw = world_pets_details_lookup
    fallout_directory(monkeypatch, directory)
    miner = SimpleNamespace(twitch=twitch)
    due_refresh = (
        TwitchChannelPointsMiner._TwitchChannelPointsMiner__refresh_for_opened_reward_window
    )
    interval = 6 * 60 * 60

    def refresh():
        reward_tests.evaluation_entries(
            monkeypatch,
            twitch,
            [world_pets_listing()],
            requested=("fallout-76",),
            channels=(),
        )
        # As the main loop does after every refresh.
        twitch.retry_unevaluated_watch_reward_opening()
        return time.time() + interval

    def found():
        return twitch.quest_participation.state(participant[0], WORLD_PETS_ID) == (
            TRAY_LISTED
        )

    next_refresh_at = refresh()
    refreshes = 1
    read = [list(calls)]
    # The main loop's passes, at most a minute apart, for 50 minutes.
    for _ in range(50):
        if found():
            break
        wall.advance(60)
        next_refresh_at = due_refresh(miner, next_refresh_at)
        if time.time() >= next_refresh_at:
            calls.clear()
            next_refresh_at = refresh()
            refreshes += 1
            read.append(list(calls))

    assert found()
    assert refreshes == 5
    # Down the directory, four new trays a refresh, none read twice.
    assert [len(batch) for batch in read] == [4] * 5
    assert sum(read, []) == [channel_id for channel_id, _ in directory[:20]]
    # Found: no refresh queued for the search any more.
    assert twitch.quest_scan_queued == {}


def test_a_scan_with_no_candidate_left_queues_no_refresh(monkeypatch):
    # Every candidate's tray freshly answered without the quest: nothing is
    # left to read, so the evaluation asks for no early refresh.
    calls = []
    wall = WallClock(monkeypatch, Clock())
    directory = [(str(6000 + index), f"chan-{index}") for index in range(4)]
    twitch, _ = game_tied_twitch(
        {channel_id: [] for channel_id, _ in directory}, wall.clock, calls
    )
    forget_every_quest(twitch)
    twitch.gql.post_gql_request_raw = world_pets_details_lookup
    fallout_directory(monkeypatch, directory)

    reward_tests.evaluation_entries(
        monkeypatch,
        twitch,
        [world_pets_listing()],
        requested=("fallout-76",),
        channels=(),
    )

    assert len(calls) == 4
    assert twitch.quest_scan_queued == {}
    wall.advance(QUEST_SCAN_CONTINUE_SECONDS)
    assert twitch.take_opened_watch_reward_start() is False


def test_a_known_participant_left_out_of_a_directory_sample_is_still_read(
    monkeypatch,
):
    # The directory loader returned an incomplete sample (pagination cut
    # short) that leaves out channel-35, whose tray listed World Pets ten
    # minutes ago and is not the Drops pick: it is still read, first.
    directory = [(str(5000 + index), f"channel-{index}") for index in range(10)]
    calls = []
    twitch, clock, records = probe_twitch(
        monkeypatch, [WORLD_PETS_ID], directory, {"5035": [world_pets_tray()]}, calls
    )
    twitch.quest_participation.record_tray("5035", "channel-35", [WORLD_PETS_ID], 1)
    clock.now += 600

    found = twitch._Twitch__find_game_tied_quest_channels(records)

    assert calls[0] == "5035"
    assert found == {WORLD_PETS_ID: ["channel-35"]}


def configured_quest_channel():
    """A configured streamer (STREAMERS source) streaming Fallout 76 whose
    stream advertises World Pets, as the minute watcher's selection reads
    it."""
    streamer = _watch_streamer(
        "quest-channel", drops_eligible=True, explicitly_configured=True
    )
    streamer.channel_id = "4242"
    streamer.stream.game_name = lambda: "Fallout 76"
    streamer.stream.game = {"id": "506246", "displayName": "Fallout 76"}
    streamer.stream.campaigns_ids = [WORLD_PETS_ID]
    streamer.stream.campaigns = [
        SimpleNamespace(
            id=WORLD_PETS_ID,
            name="World Pets",
            channels=[],
            drops=[],
            reward_categories=None,
            has_watchable_drops=lambda: True,
            watchable_drops=lambda: [],
        )
    ]
    return streamer


def test_a_configured_channel_watched_for_a_quest_keeps_it_when_its_reread_fails():
    # quest-channel, configured, holds the Drops slot for World Pets: its
    # tray listed it. Its re-read fails past the five minutes a listing is
    # fresh for. It is still the channel watched for Drops (the selector
    # put it there, not last_drop_pick_streamer, which is for discovered
    # picks), so it keeps the quest: the selector keeps it as the Drops
    # stream, and the failed read's fallback still names the quest there.
    # A fresh absence still ends it.
    twitch, clock = game_tied_twitch(
        {"4242": RetryError("DropChannelCampaignsProgress", [])}
    )
    store_world_pets(twitch)
    twitch.category_campaign_deadlines = {}
    twitch.drop_watch_health = {}
    twitch.drop_slot_covering_streamer = None
    twitch.gql.get_available_drops = lambda channel_id: SimpleNamespace(
        campaigns=[], campaigns_available=True
    )
    participation = twitch.quest_participation
    participation.record_tray("4242", "quest-channel", [WORLD_PETS_ID], 1)
    streamer = configured_quest_channel()
    state = Twitch._MinuteWatchedLoopState()

    def select():
        return twitch._select_minute_watched_streamers(
            [streamer],
            [Priority.DROPS],
            state,
            streams_watched=2,
            drop_progress_stall_minutes=0,
            drop_pick_stickiness_minutes=0,
            watch_streak_max_minutes=30,
        )

    first = select()
    assert list(first.streamers_watching) == [0] and first.is_drop_stream(0)
    assert twitch.last_drop_pick_streamer is None

    clock.now += QUEST_TRAY_LISTED_FRESH_SECONDS + 1
    campaigns, _, answered = twitch._Twitch__get_campaigns_from_channel_id(
        "4242", login="quest-channel"
    )
    assert participation.state("4242", WORLD_PETS_ID) == TRAY_LISTED_STALE
    assert answered is True
    assert [campaign["id"] for campaign in campaigns] == [WORLD_PETS_ID]
    second = select()
    assert list(second.streamers_watching) == [0] and second.is_drop_stream(0)
    assert twitch._Twitch__drops_condition(streamer) is True

    participation.record_tray("4242", "quest-channel", [], 2)
    third = select()
    assert not third.is_drop_stream(0)
    assert twitch._Twitch__drops_condition(streamer) is False


def test_an_older_evaluation_keeps_the_word_campaign_sync_just_took(monkeypatch):
    # The evaluation takes its listings' request orders, then waits on the
    # dashboard. Meanwhile campaign sync reads a newer dashboard that lists
    # World Pets, tied to Fallout 76, and notes it. The evaluation's
    # listings, requested before, leave it out: that says nothing of it, so
    # the word stays and a tray read converts the quest as one. Only once
    # the quest's end plus a day has passed is the word dropped.
    wall = WallClock(monkeypatch, Clock())
    ends = (twitch_module.utc_now() + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    trays = {TOONIVERSAL_ID: [{**world_pets_tray("IN_PROGRESS", 20), "endAt": ends}]}
    twitch, _ = game_tied_twitch(trays, wall.clock)
    participation = forget_every_quest(twitch)
    synced = world_pets_listing(endsAt=ends)

    def dashboard(self):
        # Campaign sync, on its own thread, between the evaluation's order
        # and its listing's answer (see __sync_campaigns_loop).
        self._Twitch__note_listings(
            [(next(twitch_module._WATCH_REWARD_REQUEST_ORDER), [synced])]
        )
        return []

    reward_tests.evaluation_entries(
        monkeypatch, twitch, dashboard, requested=("fallout-76",), channels=()
    )

    assert participation.game_tied(WORLD_PETS_ID) == FALLOUT_76_CATEGORY
    campaigns, _, _ = twitch._Twitch__get_campaigns_from_channel_id(
        TOONIVERSAL_ID, login=TOONIVERSAL
    )
    assert [campaign["id"] for campaign in campaigns] == [WORLD_PETS_ID]
    assert is_game_tied_campaign(campaigns[0])
    assert participation.eligible(TOONIVERSAL_ID, WORLD_PETS_ID) is True

    # Past its end plus the grace: the next evaluation forgets the word.
    twitch.watch_reward_campaigns.clear()
    wall.advance(3600 + QUEST_WORD_GRACE_SECONDS + 1)
    reward_tests.evaluation_entries(
        monkeypatch, twitch, [], requested=("fallout-76",), channels=()
    )
    assert participation.game_tied(WORLD_PETS_ID) is None


# --- Fourth cold review follow-ups ---


def test_a_stored_sitewide_quest_a_listing_ties_to_a_game_is_evaluated_as_one(
    monkeypatch,
):
    # World Pets is listed as sitewide, and tooniversal's tray brings its
    # progress: the stored record is sitewide. Then a listing ties it to
    # Fallout 76, while that record's progress is still recent (no read is
    # due). The next evaluation treats the stored quest as game-tied: it
    # searches for a channel taking part (tooniversal's tray, which leaves
    # it out now), and with none found publishes no campaign open to every
    # channel of the game.
    calls = []
    trays = {TOONIVERSAL_ID: [{**world_pets_tray("IN_PROGRESS", 20), "game": None}]}
    twitch, _ = game_tied_twitch(trays, calls=calls)
    participation = forget_every_quest(twitch)
    twitch.gql.post_gql_request_raw = world_pets_details_lookup
    fallout_directory(monkeypatch, [(TOONIVERSAL_ID, TOONIVERSAL)])

    def run(listing):
        calls.clear()
        return reward_tests.evaluation_entries(
            monkeypatch,
            twitch,
            [listing],
            requested=("fallout-76",),
            channels=(TOONIVERSAL_ID,),
        )

    run(world_pets_listing(isSitewide=True, game=None))
    twitch._Twitch__get_campaigns_from_channel_id(TOONIVERSAL_ID, login=TOONIVERSAL)
    stored = twitch.watch_reward_campaigns[WORLD_PETS_ID]
    assert stored["_watch_reward"]["progress_known"] is True
    assert not is_game_tied_campaign(stored)
    assert participation.sitewide(WORLD_PETS_ID) is True
    details = stored["_watch_reward"]
    details["categories_checked_at"] = details["read_at"]
    trays[TOONIVERSAL_ID] = []

    (deadlines, _), entries = run(world_pets_listing())

    # Searched for: the game's Drops-enabled channel's tray was read.
    assert calls == [TOONIVERSAL_ID]
    assert participation.state(TOONIVERSAL_ID, WORLD_PETS_ID) == TRAY_ABSENT
    assert [entry.get("skip_reason") for entry in entries] == [
        "no_participating_channel"
    ]
    assert deadlines == {}
    assert "fallout-76" not in twitch.active_drop_campaigns
    record = twitch.watch_reward_campaigns[WORLD_PETS_ID]
    assert is_game_tied_campaign(record)
    assert record["_watch_reward"]["game"] == FALLOUT_76_CATEGORY


def test_a_fresh_listing_whose_channel_went_offline_does_not_end_the_search(
    monkeypatch,
):
    # A's tray listed World Pets a minute ago, and A has gone offline since:
    # Fallout 76's Drops-enabled directory no longer has it, and it isn't
    # the channel watched for Drops. B, the directory's sixth channel, is
    # live and takes part. World Pets' progress is recent, so no progress
    # read is due. The evaluation searches past A's fresh listing, and the
    # refresh it queues a minute later reads B: B becomes World Pets'
    # channel, without waiting for the six-hourly category refresh.
    calls = []
    wall = WallClock(monkeypatch, Clock())
    directory = [(str(6000 + index), f"chan-{index}") for index in range(8)]
    channel_b = directory[5]
    trays = {channel_id: [] for channel_id, _ in directory}
    trays[channel_b[0]] = [world_pets_tray("IN_PROGRESS", 20)]
    twitch, _ = game_tied_twitch(trays, wall.clock, calls)
    twitch.gql.post_gql_request_raw = world_pets_details_lookup
    fallout_directory(monkeypatch, directory)
    stored = store_world_pets(twitch)
    details = stored["_watch_reward"]
    details["categories_checked_at"] = details["read_at"]
    participation = twitch.quest_participation
    participation.record_tray(
        "7001",
        "channel-a",
        [WORLD_PETS_ID],
        next(twitch_module._WATCH_REWARD_REQUEST_ORDER),
    )
    wall.advance(60)
    assert participation.state("7001", WORLD_PETS_ID) == TRAY_LISTED
    miner = SimpleNamespace(twitch=twitch)
    due_refresh = (
        TwitchChannelPointsMiner._TwitchChannelPointsMiner__refresh_for_opened_reward_window
    )
    interval = 6 * 60 * 60

    def refresh():
        reward_tests.evaluation_entries(
            monkeypatch,
            twitch,
            [world_pets_listing()],
            requested=("fallout-76",),
            channels=(),
        )
        twitch.retry_unevaluated_watch_reward_opening()
        return time.time() + interval

    def found():
        return participation.state(channel_b[0], WORLD_PETS_ID) == TRAY_LISTED

    next_refresh_at = refresh()
    read = [list(calls)]
    # The main loop's passes, a minute apart, for up to ten minutes.
    for _ in range(10):
        if found():
            break
        wall.advance(60)
        next_refresh_at = due_refresh(miner, next_refresh_at)
        if time.time() >= next_refresh_at:
            calls.clear()
            next_refresh_at = refresh()
            read.append(list(calls))

    # A, listed fresh but offline, was passed over; the directory was read
    # down to B in the follow-up refresh.
    assert read[0] == [channel_id for channel_id, _ in directory[:4]]
    assert found()
    assert read[1][:2] == [directory[4][0], channel_b[0]]
    logins = twitch._Twitch__game_tied_quest_logins(
        [twitch.watch_reward_campaigns[WORLD_PETS_ID]]
    )
    assert logins[WORLD_PETS_ID][0] == channel_b[1]
    # Found, and live in the game: the search asks for no more refreshes.
    assert twitch.quest_scan_queued == {}
    assert len(read) == 2


class HttpReply:
    """What the HTTP layer returns to the real GQL post."""

    def __init__(self, payload, status_code=200):
        self.payload = payload
        self.status_code = status_code
        self.text = str(payload)

    def raise_for_status(self):
        if self.status_code >= 400:
            error = requests.HTTPError(str(self.status_code))
            error.response = self
            raise error

    def json(self):
        return self.payload


def retrying_listing_gql(failing_operation, answer, meanwhile):
    """A real GQL (its retrying post, its parser) over a fake HTTP layer.
    The first send of failing_operation fails with a 503, and meanwhile()
    runs then: another thread's listing, requested after that send, lands
    before the retry. The retry, and every other send, is answered: the
    listings by answer(operation name)."""
    sends = []

    def post(url, json, headers):
        operation = json.get("operationName")
        sends.append(operation)
        if operation == failing_operation and sends.count(operation) == 1:
            meanwhile()
            return HttpReply({}, status_code=503)
        return HttpReply(answer(operation))

    login = SimpleNamespace(get_auth_token=lambda: "token", get_user_id=lambda: "1")
    gql = GQL(
        ClientSession(
            login=login,
            user_agent="test-agent",
            version="test-version",
            device_id="test-device",
            session_id="test-session",
        ),
        attempt_strategy=AttemptStrategy(attempts=3, attempt_interval_seconds=0),
        post_request=post,
    )
    return gql, sends


def listing_answers(listing, source):
    """Answers for the two account-wide listings, with listing on source
    ("dashboard" or "listing query") only."""

    def answer(operation):
        if operation == "ViewerDropsDashboard":
            return {
                "data": {
                    "currentUser": {
                        "dropCampaigns": [],
                        "rewardCampaignsAvailableToUser": (
                            [copy.deepcopy(listing)] if source == "dashboard" else []
                        ),
                    }
                }
            }
        assert operation == "MinerRewardCampaignsRaw"
        return {
            "data": {
                "rewardCampaignsAvailableToUser": (
                    [copy.deepcopy(listing)] if source == "listing query" else []
                )
            }
        }

    return answer


def note_newer_sitewide_listing(twitch):
    """Another thread's listing (an evaluation's, say), requested now, says
    World Pets is sitewide."""
    twitch._Twitch__note_listings(
        [
            (
                next(twitch_module._WATCH_REWARD_REQUEST_ORDER),
                [world_pets_listing(isSitewide=True, game=None)],
            )
        ]
    )


@pytest.mark.parametrize("source", ["dashboard", "listing query"])
def test_a_retried_listing_is_ordered_by_the_send_that_answered(source):
    # The startup print reads the dashboard and the listing query. The first
    # send of the one that lists World Pets fails (503); meanwhile another
    # listing, requested after that send, says World Pets is sitewide. The
    # retry is sent after it and says World Pets is tied to Fallout 76: that
    # answer is the newer, and its word stands.
    participation = QuestParticipation(clock=Clock())
    twitch = reward_tests.bare_twitch(None)
    twitch.quest_participation = participation
    listing = world_pets_listing()
    del listing["_is_reward_campaign"]
    failing = (
        "ViewerDropsDashboard" if source == "dashboard" else "MinerRewardCampaignsRaw"
    )
    twitch.gql, sends = retrying_listing_gql(
        failing,
        listing_answers(listing, source),
        lambda: note_newer_sitewide_listing(twitch),
    )

    twitch.log_open_drop_campaigns()

    # Retried through the real post: the failed send, then its retry.
    assert sends.count(failing) == 2
    assert participation.sitewide(WORLD_PETS_ID) is False
    assert participation.game_tied(WORLD_PETS_ID) == FALLOUT_76_CATEGORY


@pytest.mark.parametrize("source", ["dashboard", "listing query"])
def test_an_evaluation_orders_a_retried_listing_by_the_send_that_answered(
    monkeypatch, source
):
    # The same through category evaluation's own listings, read by the real
    # dashboard and listing-query helpers over the real GQL post.
    twitch, _ = game_tied_twitch()
    participation = forget_every_quest(twitch)
    fallout_directory(monkeypatch, [])
    listing = world_pets_listing()
    del listing["_is_reward_campaign"]
    listings = listing_answers(listing, source)

    def answer(operation):
        if operation in ("ViewerDropsDashboard", "MinerRewardCampaignsRaw"):
            return listings(operation)
        # The evaluation's reward-group lookup.
        return world_pets_details_lookup(operation, None)

    failing = (
        "ViewerDropsDashboard" if source == "dashboard" else "MinerRewardCampaignsRaw"
    )
    gql, sends = retrying_listing_gql(
        failing, answer, lambda: note_newer_sitewide_listing(twitch)
    )
    gql.parser.game_tied_quests = participation
    twitch.gql = gql
    # As reward_tests.evaluate sets the evaluation up, but with the real
    # listing helpers.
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

    twitch._Twitch__active_drop_category_slugs_from_campaigns({}, {"fallout-76"})

    assert sends.count(failing) == 2
    assert participation.sitewide(WORLD_PETS_ID) is False
    assert participation.game_tied(WORLD_PETS_ID) == FALLOUT_76_CATEGORY


def test_campaign_sync_orders_a_retried_dashboard_by_the_send_that_answered(
    monkeypatch,
):
    # The same through campaign sync's own dashboard read: its first send
    # fails, a listing requested after it says World Pets is sitewide, and
    # the retry, which says it is tied to Fallout 76, is the newer word.
    real_dashboard = Twitch._Twitch__get_drops_dashboard
    loop = sync_tests.SyncLoop(monkeypatch)
    # The real dashboard read, over the real GQL post below.
    monkeypatch.setattr(Twitch, "_Twitch__get_drops_dashboard", real_dashboard)
    twitch = loop.twitch
    participation = QuestParticipation(clock=Clock())
    twitch.quest_participation = participation
    listing = world_pets_listing()
    del listing["_is_reward_campaign"]
    gql, sends = retrying_listing_gql(
        "ViewerDropsDashboard",
        listing_answers(listing, "dashboard"),
        lambda: note_newer_sitewide_listing(twitch),
    )
    # The sync's other requests stay the harness's.
    for name in ("get_inventory", "get_drop_current_session", "claim_drop_rewards"):
        setattr(gql, name, getattr(twitch.gql, name))
    twitch.gql = gql

    loop.run(1)

    assert sends.count("ViewerDropsDashboard") == 2
    # Its answer carried the quest listing: no listing query on top.
    assert "MinerRewardCampaignsRaw" not in sends
    assert participation.sitewide(WORLD_PETS_ID) is False
    assert participation.game_tied(WORLD_PETS_ID) == FALLOUT_76_CATEGORY


# --- Fifth cold review follow-ups ---


def test_a_failed_search_read_asks_for_a_refresh_when_its_backoff_ends(monkeypatch):
    # World Pets' progress was read just now, so no progress read is due,
    # and no channel takes part in it yet. The search's first tray read
    # (chan-0) fails while candidates are left to read, and the category
    # refresh is six-hourly. The failed read backs off for ten minutes; the
    # main loop's own due-refresh step then runs a refresh as that backoff
    # ends, with nothing else asking for one, and it reads the candidates
    # left and finds chan-5.
    calls = []
    wall = WallClock(monkeypatch, Clock())
    directory = [(str(6000 + index), f"chan-{index}") for index in range(8)]
    participant = directory[5]
    trays = {channel_id: [] for channel_id, _ in directory}
    trays[directory[0][0]] = RuntimeError("tray answer could not be parsed")
    trays[participant[0]] = [world_pets_tray("IN_PROGRESS", 20)]
    twitch, _ = game_tied_twitch(trays, wall.clock, calls)
    stored = store_world_pets(twitch)
    details = stored["_watch_reward"]
    details["categories_checked_at"] = details["read_at"]
    fallout_directory(monkeypatch, directory)
    miner = SimpleNamespace(twitch=twitch)
    due_refresh = (
        TwitchChannelPointsMiner._TwitchChannelPointsMiner__refresh_for_opened_reward_window
    )
    interval = 6 * 60 * 60
    started = time.time()

    def refresh():
        reward_tests.evaluation_entries(
            monkeypatch,
            twitch,
            [world_pets_listing()],
            requested=("fallout-76",),
            channels=(),
        )
        twitch.retry_unevaluated_watch_reward_opening()
        return time.time() + interval

    def found():
        return twitch.quest_participation.state(participant[0], WORLD_PETS_ID) == (
            TRAY_LISTED
        )

    next_refresh_at = refresh()
    assert calls == [channel_id for channel_id, _ in directory[:4]]
    assert not found()
    # The failed read backs off; chan-0's tray answers again after it.
    record = twitch.watch_reward_campaigns[WORLD_PETS_ID]
    assert record["_watch_reward"]["refresh_attempted_at"]
    trays[directory[0][0]] = []
    read = []
    refreshed_at = []
    # The main loop's passes, a minute apart, for 15 minutes.
    for _ in range(15):
        wall.advance(60)
        next_refresh_at = due_refresh(miner, next_refresh_at)
        if time.time() >= next_refresh_at:
            calls.clear()
            next_refresh_at = refresh()
            read.append(list(calls))
            refreshed_at.append(time.time() - started)
        if found():
            break

    assert found()
    # One refresh, at the first pass past the backoff's end: not within the
    # backoff, and not hours later at the ordinary refresh.
    backoff = twitch_module.WATCH_REWARD_PROGRESS_REFRESH_SECONDS
    assert refreshed_at == [backoff - backoff % 60 + 60]
    # The failed read's channel and the unread candidates, down to chan-5.
    assert read == [[directory[0][0], directory[4][0], participant[0]]]


def test_a_stale_drops_slot_does_not_make_an_offline_listing_live(monkeypatch):
    # channel-a's tray listed World Pets a minute ago, and channel-a has
    # gone offline since: Fallout 76's Drops-enabled directory no longer has
    # it. The category evaluation runs before the minute watcher's next
    # cycle replaces drops_slot_streamers, which still names channel-a.
    # World Pets' progress is recent, so no progress read is due. The
    # search still reads the directory and goes on past channel-a's
    # listing: chan-1, live, takes part and is published as World Pets'
    # channel too.
    calls = []
    wall = WallClock(monkeypatch, Clock())
    directory = [(str(6000 + index), f"chan-{index}") for index in range(8)]
    trays = {channel_id: [] for channel_id, _ in directory}
    trays[directory[1][0]] = [world_pets_tray("IN_PROGRESS", 20)]
    twitch, _ = game_tied_twitch(trays, wall.clock, calls)
    twitch.gql.post_gql_request_raw = world_pets_details_lookup
    fallout_directory(monkeypatch, directory)
    stored = store_world_pets(twitch)
    details = stored["_watch_reward"]
    details["categories_checked_at"] = details["read_at"]
    participation = twitch.quest_participation
    participation.record_tray(
        "7001",
        "channel-a",
        [WORLD_PETS_ID],
        next(twitch_module._WATCH_REWARD_REQUEST_ORDER),
    )
    # The minute watcher's last cycle gave channel-a the Drops slot.
    twitch.drops_slot_streamers = frozenset({"channel-a"})
    wall.advance(60)
    assert participation.state("7001", WORLD_PETS_ID) == TRAY_LISTED

    reward_tests.evaluation_entries(
        monkeypatch,
        twitch,
        [world_pets_listing()],
        requested=("fallout-76",),
        channels=(),
    )

    # Searched past channel-a: the directory's channels were read down to
    # chan-1, which takes part.
    assert calls == [directory[0][0], directory[1][0]]
    assert participation.state(directory[1][0], WORLD_PETS_ID) == TRAY_LISTED
    assert "chan-1" in twitch.active_drop_campaigns["fallout-76"][0]["channels"]
    # Found, and live in the game: no further refresh asked for the search.
    assert twitch.quest_scan_queued == {}


class RacingRegistry(QuestParticipation):
    """A QuestParticipation whose next game_tied call, once armed, runs
    meanwhile right after it has answered: what another thread does
    between that read and the caller's next step."""

    __slots__ = ("meanwhile",)

    def __init__(self, clock):
        super().__init__(clock=clock)
        self.meanwhile = None

    def game_tied(self, campaign_id):
        game = super().game_tied(campaign_id)
        meanwhile, self.meanwhile = self.meanwhile, None
        if meanwhile is not None:
            meanwhile()
        return game


def test_a_record_stored_unmarked_after_the_word_is_still_game_tied(monkeypatch):
    # A tray read of World Pets converts it before any listing has said what
    # it is, and its record is stored. Between the store's read of the
    # registry (no word) and the store itself, campaign sync's listing says
    # World Pets is tied to Fallout 76, while no record exists to mark. The
    # record is stored unmarked. The registry's word still holds: the next
    # evaluation (whose listings leave World Pets out, so they say nothing
    # of it) searches for a channel taking part, and with none publishes no
    # campaign open to every channel of the game.
    calls = []
    trays = {TOONIVERSAL_ID: []}
    twitch, clock = game_tied_twitch(trays, calls=calls)
    participation = RacingRegistry(clock)
    twitch.quest_participation = participation
    twitch.gql.parser.game_tied_quests = participation
    twitch.gql.post_gql_request_raw = world_pets_details_lookup
    fallout_directory(monkeypatch, [(TOONIVERSAL_ID, TOONIVERSAL)])

    def campaign_sync_lists_world_pets():
        assert twitch.watch_reward_campaigns.get(WORLD_PETS_ID) is None
        order = next(twitch_module._WATCH_REWARD_REQUEST_ORDER)
        twitch._Twitch__note_listings([(order, [world_pets_listing()])])

    participation.meanwhile = campaign_sync_lists_world_pets
    stored = twitch._Twitch__remember_watch_reward_campaign(
        campaign_from_reward_groups(world_pets_tray("IN_PROGRESS", 20))
    )

    # The interleaving: the word was taken, and the record stored without it.
    assert participation.meanwhile is None
    assert participation.game_tied(WORLD_PETS_ID) == FALLOUT_76_CATEGORY
    assert twitch.watch_reward_campaigns[WORLD_PETS_ID] is stored
    assert not is_game_tied_campaign(stored)
    details = stored["_watch_reward"]
    details["categories_checked_at"] = details["read_at"]

    (deadlines, _), entries = reward_tests.evaluation_entries(
        monkeypatch,
        twitch,
        [],
        requested=("fallout-76",),
        channels=(TOONIVERSAL_ID,),
    )

    # Searched for: the game's Drops-enabled channel's tray was read.
    assert calls == [TOONIVERSAL_ID]
    assert participation.state(TOONIVERSAL_ID, WORLD_PETS_ID) == TRAY_ABSENT
    # Participation required: with no channel taking part, not published.
    assert [entry.get("skip_reason") for entry in entries] == [
        "no_participating_channel"
    ]
    assert deadlines == {}
    assert "fallout-76" not in twitch.active_drop_campaigns
    streamer = fallout_channel(campaign_ids=[WORLD_PETS_ID])
    assert twitch._Twitch__quest_participates(WORLD_PETS_ID, streamer) is False


# --- Sixth cold review follow-ups ---


def test_a_failed_directory_asks_for_a_refresh_when_its_backoff_ends(monkeypatch):
    # World Pets' progress was read just now, so no progress read is due,
    # and no channel's tray has listed it yet. Fallout 76's Drops-enabled
    # directory fails to load, so the search has no candidate at all. That
    # backs World Pets off for ten minutes; the main loop's own due-refresh
    # step then runs a refresh as the backoff ends, with the six-hourly
    # refresh hours off, and its directory, loaded then, leads to chan-2.
    calls = []
    wall = WallClock(monkeypatch, Clock())
    directory = [(str(6000 + index), f"chan-{index}") for index in range(8)]
    participant = directory[2]
    trays = {channel_id: [] for channel_id, _ in directory}
    trays[participant[0]] = [world_pets_tray("IN_PROGRESS", 20)]
    twitch, _ = game_tied_twitch(trays, wall.clock, calls)
    stored = store_world_pets(twitch)
    details = stored["_watch_reward"]
    details["categories_checked_at"] = details["read_at"]
    directory_loads = []

    def drops_directory(self, game_slug, game_id=None, channels=None):
        directory_loads.append(time.time())
        if len(directory_loads) == 1:
            raise twitch_module.CategoryLookupFailedException("directory failed")
        if channels is not None:
            channels.extend(directory)
        return {login for _, login in directory}, True

    monkeypatch.setattr(Twitch, "_Twitch__get_drops_enabled_directory", drops_directory)
    miner = SimpleNamespace(twitch=twitch)
    due_refresh = (
        TwitchChannelPointsMiner._TwitchChannelPointsMiner__refresh_for_opened_reward_window
    )
    interval = 6 * 60 * 60
    started = time.time()

    def refresh():
        reward_tests.evaluation_entries(
            monkeypatch,
            twitch,
            [world_pets_listing()],
            requested=("fallout-76",),
            channels=(),
        )
        twitch.retry_unevaluated_watch_reward_opening()
        return time.time() + interval

    def found():
        return twitch.quest_participation.state(participant[0], WORLD_PETS_ID) == (
            TRAY_LISTED
        )

    next_refresh_at = refresh()
    # The directory failed: no tray to read, and World Pets backs off.
    assert len(directory_loads) == 1
    assert calls == []
    record = twitch.watch_reward_campaigns[WORLD_PETS_ID]
    assert record["_watch_reward"]["refresh_attempted_at"]
    refreshed_at = []
    # The main loop's passes, a minute apart, for 15 minutes.
    for _ in range(15):
        wall.advance(60)
        next_refresh_at = due_refresh(miner, next_refresh_at)
        if time.time() >= next_refresh_at:
            calls.clear()
            next_refresh_at = refresh()
            refreshed_at.append(time.time() - started)
        if found():
            break

    assert found()
    # One refresh, at the first pass past the backoff's end: not within it,
    # and not hours later at the ordinary refresh.
    backoff = twitch_module.WATCH_REWARD_PROGRESS_REFRESH_SECONDS
    assert refreshed_at == [backoff - backoff % 60 + 60]
    assert calls == [channel_id for channel_id, _ in directory[:3]]


def test_a_read_failing_after_the_search_queued_its_next_step_moves_it_past_the_backoff(
    monkeypatch,
):
    # The search for World Pets reads chan-0 to chan-3, which answer without
    # it, and queues its next step a minute later. Half a minute in, another
    # refresh reads on: chan-4's tray fails, which backs World Pets off for
    # ten minutes. The step queued earlier would find it backing off and
    # pass it over, so the refresh it asks for is moved to the backoff's
    # end: the main loop's due-refresh step runs it then, and the search
    # reads on to chan-10, not hours later at the ordinary refresh.
    calls = []
    wall = WallClock(monkeypatch, Clock())
    directory = [(str(6000 + index), f"chan-{index}") for index in range(12)]
    participant = directory[10]
    trays = {channel_id: [] for channel_id, _ in directory}
    trays[directory[4][0]] = RuntimeError("tray answer could not be parsed")
    trays[participant[0]] = [world_pets_tray("IN_PROGRESS", 20)]
    twitch, _ = game_tied_twitch(trays, wall.clock, calls)
    stored = store_world_pets(twitch)
    details = stored["_watch_reward"]
    details["categories_checked_at"] = details["read_at"]
    fallout_directory(monkeypatch, directory)
    miner = SimpleNamespace(twitch=twitch)
    due_refresh = (
        TwitchChannelPointsMiner._TwitchChannelPointsMiner__refresh_for_opened_reward_window
    )
    interval = 6 * 60 * 60
    started = time.time()

    def refresh():
        reward_tests.evaluation_entries(
            monkeypatch,
            twitch,
            [world_pets_listing()],
            requested=("fallout-76",),
            channels=(),
        )
        twitch.retry_unevaluated_watch_reward_opening()
        return time.time() + interval

    def found():
        return twitch.quest_participation.state(participant[0], WORLD_PETS_ID) == (
            TRAY_LISTED
        )

    next_refresh_at = refresh()
    assert calls == [channel_id for channel_id, _ in directory[:4]]
    first_step = twitch.quest_scan_queued[WORLD_PETS_ID]
    wall.advance(QUEST_SCAN_CONTINUE_SECONDS / 2)
    calls.clear()
    refresh()
    assert calls == [channel_id for channel_id, _ in directory[4:8]]
    assert twitch.quest_scan_queued[WORLD_PETS_ID] > first_step
    trays[directory[4][0]] = []
    refreshed_at = []
    # The main loop's passes, a minute apart, for 15 minutes.
    for _ in range(15):
        wall.advance(60)
        next_refresh_at = due_refresh(miner, next_refresh_at)
        if time.time() >= next_refresh_at:
            calls.clear()
            next_refresh_at = refresh()
            refreshed_at.append(time.time() - started)
        if found():
            break

    assert found()
    # The step queued first still ran (World Pets backing off, nothing read
    # for it), then the one at the backoff's end read on to chan-10.
    backoff = twitch_module.WATCH_REWARD_PROGRESS_REFRESH_SECONDS
    assert refreshed_at[-1] <= QUEST_SCAN_CONTINUE_SECONDS / 2 + backoff + 60
    assert calls == [directory[4][0]] + [
        channel_id for channel_id, _ in directory[8:11]
    ]


PET_FOOD_ID = "pet-food-quest"


def pet_food_tray():
    """A second quest tied to Fallout 76, on no lane, as a tray lists it."""
    tray = world_pets_tray("IN_PROGRESS", 20)
    group = tray["rewardGroups"][0]
    group.update(id="pet-food-group", name="Pet Food")
    group["rewards"] = [
        {**group["rewards"][0], "id": "pet-food-reward", "name": "Pet Food"}
    ]
    return {**tray, "id": PET_FOOD_ID, "name": "Pet Food"}


def test_a_channel_whose_quests_each_fail_another_way_is_not_eligible():
    # tooniversal's last check counted two quests tied to Fallout 76: World
    # Pets, on lane A of its track, and Pet Food, on no lane. Its tray then
    # leaves Pet Food out (still listing World Pets), and the account picks
    # lane B. Pet Food is no longer earnable there (no participation), and
    # World Pets has nothing to watch for (its lane is no longer selected):
    # nothing the count rests on is earnable on the channel, so it is no
    # reason to watch it, though each quest fails a different check.
    trays = {TOONIVERSAL_ID: [world_pets_lane_tray(), pet_food_tray()]}
    twitch, clock = game_tied_twitch(trays)
    twitch.quest_participation.note_game_tied(PET_FOOD_ID, FALLOUT_76)
    lanes_clock = Clock()
    selections = TrackSelections(clock=lanes_clock)
    twitch.reward_track_selections = selections
    twitch.gql.parser.track_selections = selections
    selected = {"track-1": "lane-1"}
    twitch.gql.get_reward_track_selections = lambda tracks: dict(selected)

    def lookup(operation_name, payload):
        details = {**world_pets_lane_tray(), "status": "ACTIVE"}
        for group in details["rewardGroups"]:
            group["self"] = None
        return {"data": {"dropsCampaign": details}}

    twitch.gql.post_gql_request_raw = lookup
    # The first listing names the track, whose lane is read after it; the
    # second is converted with lane A.
    for _ in range(2):
        twitch._Twitch__get_campaigns_from_channel_id(TOONIVERSAL_ID, login=TOONIVERSAL)
    assert stored_group_ids(twitch) == ["world-pets-lane-1"]
    twitch.category_campaign_eligibility = {("fallout-76", TOONIVERSAL): (2, 2)}
    streamer = fallout_channel(
        username=TOONIVERSAL,
        channel_id=TOONIVERSAL_ID,
        campaign_ids=(WORLD_PETS_ID, PET_FOOD_ID),
    )
    drops_condition = twitch._Twitch__category_drops_condition
    assert drops_condition(streamer) is True

    # A fresh read of the tray leaves Pet Food out: World Pets, on the lane
    # selected, still keeps the channel.
    trays[TOONIVERSAL_ID] = [world_pets_lane_tray()]
    twitch._Twitch__get_campaigns_from_channel_id(TOONIVERSAL_ID, login=TOONIVERSAL)
    participation = twitch.quest_participation
    assert participation.state(TOONIVERSAL_ID, PET_FOOD_ID) == TRAY_ABSENT
    assert participation.state(TOONIVERSAL_ID, WORLD_PETS_ID) == TRAY_LISTED
    assert stored_group_ids(twitch) == ["world-pets-lane-1"]
    assert drops_condition(streamer) is True

    # The account picks lane B: World Pets has nothing to watch for here.
    lanes_clock.now += TRACK_SELECTION_REFRESH_SECONDS
    selected["track-1"] = "lane-2"
    twitch._Twitch__refresh_track_selections()

    assert drops_condition(streamer) is False


@pytest.mark.parametrize(
    "field,sitewide_reason",
    [
        # Its channel restriction failed: it may be limited to channels.
        ("channels", "no_category"),
        # Its requirements failed: it may well ask for watch time.
        ("requirements", "no_watch_requirement"),
    ],
)
def test_an_error_on_a_game_tied_group_without_categories_marks_it_incomplete(
    field, sitewide_reason
):
    # World Pets' one group names no category: as a quest tied to Fallout 76
    # it counts in Fallout 76 (the category fallback). Its lookup answers
    # with an error on what else the group reads, which came back null. The
    # "no_category" rule, which the fallback makes moot, can't dismiss that
    # error: the answer is incomplete, not an unrestricted group (channels)
    # nor one that asks for no watch time (requirements).
    twitch, _ = game_tied_twitch()

    def lookup(operation_name, payload):
        details = {
            **world_pets_tray("IN_PROGRESS", 20, categories=None),
            "status": "ACTIVE",
        }
        group = details["rewardGroups"][0]
        group["self"] = None
        group["progressCriteria"][field] = None
        return {
            "data": {"dropsCampaign": details},
            "errors": [
                {
                    "message": "service timeout",
                    "path": [
                        "dropsCampaign",
                        "rewardGroups",
                        0,
                        "progressCriteria",
                        field,
                    ],
                }
            ],
        }

    twitch.gql.post_gql_request_raw = lookup

    assert twitch._Twitch__request_watch_reward_groups(WORLD_PETS_ID) == (
        None,
        None,
        True,
    )

    # A sitewide quest's group naming no category is still left out (the
    # "no_category" rule alone does), whatever else failed: a definitive
    # answer, as before, naming the first rule that leaves it out.
    forget_every_quest(twitch).note_sitewide(WORLD_PETS_ID)
    assert twitch._Twitch__request_watch_reward_groups(WORLD_PETS_ID) == (
        None,
        {sitewide_reason: ["World Pets"]},
        False,
    )


def query_selection(query):
    """The fields a GraphQL query text selects, as {field: its selection,
    or None for a leaf}, arguments left out. Enough for the queries the
    miner sends as text (no aliases, fragments or directives)."""
    tokens = re.findall(r"[A-Za-z_][A-Za-z0-9_]*|[{}()]", query)
    position = tokens.index("{") + 1

    def selection():
        nonlocal position
        fields: dict = {}
        last = None
        while tokens[position] != "}":
            token = tokens[position]
            position += 1
            if token == "(":
                depth = 1
                while depth:
                    depth += {"(": 1, ")": -1}.get(tokens[position], 0)
                    position += 1
            elif token == "{":
                fields[last] = selection()
            else:
                fields[token] = None
                last = token
        position += 1
        return fields

    return selection()


def selected(value, fields):
    """value as an answer to a query selecting fields: only what it asks
    for, as Twitch answers."""
    if fields is None:
        return value
    if isinstance(value, list):
        return [selected(item, fields) for item in value]
    if not isinstance(value, dict):
        return value
    return {key: selected(value[key], fields[key]) for key in fields if key in value}


def test_campaign_sync_learns_game_tied_quests_when_the_dashboard_falls_back(
    monkeypatch,
):
    # Twitch rejects the dashboard's persisted query, so the real GQL resends
    # it as its raw query text, which asks for dropCampaigns only: the answer
    # carries no quest listing. Every answer here holds only what its query
    # selects. Campaign sync, with no category discovery running, still
    # learns World Pets is tied to Fallout 76, from the listing query, so a
    # tray converts it as a game-tied quest rather than as a Drop campaign.
    real_dashboard = Twitch._Twitch__get_drops_dashboard
    loop = sync_tests.SyncLoop(monkeypatch)
    monkeypatch.setattr(Twitch, "_Twitch__get_drops_dashboard", real_dashboard)
    twitch = loop.twitch
    participation = QuestParticipation(clock=Clock())
    twitch.quest_participation = participation
    listing = world_pets_listing()
    del listing["_is_reward_campaign"]
    # Everything Twitch could say, before the query picks its part.
    everything = {
        "currentUser": {
            "dropCampaigns": [],
            "rewardCampaignsAvailableToUser": [copy.deepcopy(listing)],
        },
        "rewardCampaignsAvailableToUser": [copy.deepcopy(listing)],
    }
    sends = []

    def post(url, json, headers):
        operation = json.get("operationName")
        query = json.get("query")
        sends.append((operation, "raw" if query else "persisted"))
        if query is None:
            # Every persisted hash is rejected.
            return HttpReply({"errors": [{"message": "PersistedQueryNotFound"}]})
        return HttpReply(
            {"data": selected(copy.deepcopy(everything), query_selection(query))}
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
        attempt_strategy=AttemptStrategy(attempts=1, attempt_interval_seconds=0),
        post_request=post,
    )
    # The sync's other requests stay the harness's.
    for name in ("get_inventory", "get_drop_current_session", "claim_drop_rewards"):
        setattr(gql, name, getattr(twitch.gql, name))
    twitch.gql = gql

    loop.run(1)

    # The dashboard fell back to its raw query, whose answer lists no quest.
    assert sends[:2] == [
        ("ViewerDropsDashboard", "persisted"),
        ("ViewerDropsDashboard", "raw"),
    ]
    assert (
        "rewardCampaignsAvailableToUser"
        not in query_selection(
            twitch_module.GQLOperations.raw_queries["ViewerDropsDashboard"]
        )["currentUser"]
    )
    assert ("MinerRewardCampaignsRaw", "raw") in sends
    assert participation.sitewide(WORLD_PETS_ID) is False
    assert participation.game_tied(WORLD_PETS_ID) == FALLOUT_76_CATEGORY

    # A tray listing it now converts it as the quest tied to Fallout 76,
    # not through the ordinary Drop-campaign path.
    quest = campaign_from_channel_progress(
        world_pets_tray("IN_PROGRESS", 20), game_tied_quests=participation
    )
    assert is_game_tied_campaign(quest)
