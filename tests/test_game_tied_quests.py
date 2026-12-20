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

import ast
import copy
import inspect
import logging
import re
import textwrap
import threading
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
    QUEST_PUBLISH_LISTING_SECONDS,
    QUEST_REFRESH_ASK_SECONDS,
    QUEST_TRAY_ABSENT_FRESH_SECONDS,
    QUEST_TRAY_KEEP_SECONDS,
    QUEST_TRAY_LISTED_FRESH_SECONDS,
    QUEST_TRAY_READS_PER_REFRESH,
    QUEST_TRAY_RETRY_SECONDS,
    QUEST_WORD_GRACE_SECONDS,
    REWARD_GROUP_KEY,
    TRACK_SELECTION_REFRESH_SECONDS,
    TRAY_ABSENT,
    TRAY_LISTED,
    TRAY_LISTED_STALE,
    QuestParticipation,
    QuestSearch,
    TrackSelections,
    campaign_from_reward_groups,
    game_tied_listing_game,
    is_game_tied_campaign,
    is_watch_reward_campaign,
    is_watch_reward_listing,
    unwatchable_reward_groups,
)
from TwitchChannelPointsMiner.classes.Chat import ChatPresence
from TwitchChannelPointsMiner.classes.ClientSession import ClientSession
from TwitchChannelPointsMiner.classes.gql.data.Parser import Parser
from TwitchChannelPointsMiner.classes.gql.Errors import RetryError
from TwitchChannelPointsMiner.classes.gql.Integration import GQL
from TwitchChannelPointsMiner.utils import AttemptStrategy
from TwitchChannelPointsMiner.classes.Settings import Priority, Settings, StreamerSource
from TwitchChannelPointsMiner.classes.entities.Streamer import StreamerSettings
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
# The game the channels in these tests stream when their trays are read:
# a tray that leaves a quest out is an absence only for that game's quests.
FALLOUT_76_ID = FALLOUT_76["id"]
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
    assert store.record_tray(
        "1", "one", ["other-campaign"], order=1, absent_game_id=FALLOUT_76_ID
    ) == [(WORLD_PETS_ID, False)]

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

    game = FALLOUT_76_ID
    store.record_tray("1", "one", newer, order=7, absent_game_id=game)
    clock.now += 10
    assert store.record_tray("1", "one", older, order=5, absent_game_id=game) == []

    assert store.state("1", WORLD_PETS_ID) == expected
    # A first sighting keeps its order too: an older answer for a channel
    # seen once only can't replace it either.
    store.record_tray("2", "two", older, order=9, absent_game_id=game)
    assert store.record_tray("2", "two", newer, order=8, absent_game_id=game) == []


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
    # Another channel's tray, without it, is an absence when the channel
    # streams the quest's game; with its game not known, nothing is recorded.
    twitch.gql.get_channel_drop_campaigns_progress = lambda channel_id: (
        Parser().parse_drop_channel_campaigns_progress(tray_answer(dog_badge_tray()))
    )
    twitch._Twitch__get_campaigns_from_channel_id("777", login="top-channel")
    assert participation.state("777", WORLD_PETS_ID) is None
    twitch._Twitch__get_campaigns_from_channel_id(
        "777", login="top-channel", absent_game_id=FALLOUT_76_ID
    )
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

    participation.record_tray(
        "4242", "quest-channel", [], order=1, absent_game_id=FALLOUT_76_ID
    )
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

    twitch.quest_participation.record_tray(
        "4242", "quest-channel", [], order=2, absent_game_id=FALLOUT_76_ID
    )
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
        "4242",
        "quest-channel",
        [WORLD_PETS_ID] if seen == "stale listing" else [],
        1,
        absent_game_id=FALLOUT_76_ID,
    )
    if seen == "stale listing":
        clock.now += QUEST_TRAY_LISTED_FRESH_SECONDS + 1
    if pick:
        twitch.last_drop_pick_streamer = "quest-channel"

    ids = twitch._Twitch__get_campaign_ids_from_streamer(fallout_channel())

    assert (WORLD_PETS_ID in ids) is kept


def quest_channel_check(tray):
    """Twitch whose World Pets is stored and listed by quest-channel's tray
    a while ago, quest-channel the Drops pick, and its tray now tray; with
    the channel check's own allow-list naming quest-channel."""
    twitch, clock = game_tied_twitch({"4242": tray})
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
    twitch.quest_participation.record_tray("4242", "quest-channel", [WORLD_PETS_ID], 1)
    clock.now += QUEST_TRAY_LISTED_FRESH_SECONDS + 1
    twitch.last_drop_pick_streamer = "quest-channel"
    return twitch


def test_a_null_tray_keeps_the_channel_watched_for_a_game_tied_quest():
    # Twitch withholds the channel's list (channelDropCampaignsProgress:
    # null). That says nothing of the quests it takes part in: its listing
    # stays as it was, and the Drops pick keeps the quest.
    twitch = quest_channel_check(NULL_TRAY)

    ids = twitch._Twitch__get_campaign_ids_from_streamer(fallout_channel())

    participation = twitch.quest_participation
    assert participation.state("4242", WORLD_PETS_ID) == TRAY_LISTED_STALE
    assert participation.eligible("4242", WORLD_PETS_ID, current=True) is True
    assert WORLD_PETS_ID in ids


def test_the_channel_check_records_absences_only_for_the_game_it_streams():
    # quest-channel streams Fallout 76; its tray answers without World Pets
    # or Other Game's quest-b. World Pets is absent there; quest-b is not:
    # what the tray says of another game's quest wouldn't outlast the
    # channel switching to that game.
    twitch = quest_channel_check([])
    twitch.quest_participation.note_game_tied("quest-b", OTHER_GAME)

    twitch._Twitch__get_campaign_ids_from_streamer(fallout_channel())

    participation = twitch.quest_participation
    assert participation.state("4242", WORLD_PETS_ID) == TRAY_ABSENT
    assert participation.state("4242", "quest-b") is None


# --- The search: planning tray reads ---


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
    store.note_game_tied("a", FALLOUT_76)
    store.note_game_tied("b", FALLOUT_76)
    store.record_tray("absent", None, [], order=1, absent_game_id=FALLOUT_76_ID)

    planned = store.plan_reads(
        {
            "a": [("absent", None), ("shared", "s"), ("a-1", None)],
            "b": [("shared", "s")],
        },
        budget=4,
    )

    # "shared" answers for both quests: one read.
    assert planned == [("shared", "s"), ("a-1", None)]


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
        participation.record_tray(
            "4242", "quest-channel", [], 2, absent_game_id=FALLOUT_76_ID
        )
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


def test_channel_listings_forget_expired_observations_without_an_evaluation():
    twitch, clock = game_tied_twitch(
        {"1": [world_pets_tray("IN_PROGRESS", 20)], "2": [dog_badge_tray()]}
    )
    participation = twitch.quest_participation
    twitch._Twitch__get_campaigns_from_channel_id("1", login="one")
    assert ("1", WORLD_PETS_ID) in participation._seen

    clock.now += QUEST_TRAY_KEEP_SECONDS
    twitch._Twitch__get_campaigns_from_channel_id(
        "2", login="two", absent_game_id=FALLOUT_76_ID
    )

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


THIRD_GAME = {"id": "998", "slug": "third-game", "name": "Third Game"}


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


# --- Third cold review follow-ups ---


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

    participation.record_tray(
        "4242", "quest-channel", [], 2, absent_game_id=FALLOUT_76_ID
    )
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
    # due). The next evaluation treats the stored quest as game-tied: with
    # no channel known to take part it publishes no campaign open to every
    # channel of the game, and reads no tray itself. The search does
    # (tooniversal's, which leaves it out now).
    calls = []
    trays = {TOONIVERSAL_ID: [{**world_pets_tray("IN_PROGRESS", 20), "game": None}]}
    twitch, clock = game_tied_twitch(trays, calls=calls)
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

    assert calls == []
    assert [entry.get("skip_reason") for entry in entries] == [
        "no_participating_channel"
    ]
    assert deadlines == {}
    assert "fallout-76" not in twitch.active_drop_campaigns
    record = twitch.watch_reward_campaigns[WORLD_PETS_ID]
    assert is_game_tied_campaign(record)
    assert record["_watch_reward"]["game"] == FALLOUT_76_CATEGORY
    # Searched for: the game's Drops-enabled channel's tray was read.
    search = Search(
        monkeypatch, twitch, clock, calls, {"506246": [(TOONIVERSAL_ID, TOONIVERSAL)]}
    )
    assert search.run() == [TOONIVERSAL_ID]
    assert participation.state(TOONIVERSAL_ID, WORLD_PETS_ID) == TRAY_ABSENT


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
    # of it) publishes no campaign open to every channel of the game, with
    # no channel known to take part, and the search looks for one.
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

    # Participation required: with no channel taking part, not published.
    assert calls == []
    assert [entry.get("skip_reason") for entry in entries] == [
        "no_participating_channel"
    ]
    assert deadlines == {}
    assert "fallout-76" not in twitch.active_drop_campaigns
    streamer = fallout_channel(campaign_ids=[WORLD_PETS_ID])
    assert twitch._Twitch__quest_participates(WORLD_PETS_ID, streamer) is False
    # Searched for: the game's Drops-enabled channel's tray was read.
    search = Search(
        monkeypatch, twitch, clock, calls, {"506246": [(TOONIVERSAL_ID, TOONIVERSAL)]}
    )
    assert search.run() == [TOONIVERSAL_ID]
    assert participation.state(TOONIVERSAL_ID, WORLD_PETS_ID) == TRAY_ABSENT


# --- Sixth cold review follow-ups ---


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
    twitch._Twitch__get_campaigns_from_channel_id(
        TOONIVERSAL_ID, login=TOONIVERSAL, absent_game_id=FALLOUT_76_ID
    )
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


@pytest.mark.parametrize("where", ["currentUser", "root"])
def test_campaign_sync_reads_the_quest_listing_when_the_dashboard_nulls_it(
    monkeypatch, where
):
    # The dashboard's persisted query is accepted and answers with usable
    # dashboard data, but Twitch withholds the quest listing: its
    # rewardCampaignsAvailableToUser is null. A null listing is no listing,
    # as a missing one: campaign sync reads the listing query, and learns
    # World Pets is tied to Fallout 76.
    real_dashboard = Twitch._Twitch__get_drops_dashboard
    loop = sync_tests.SyncLoop(monkeypatch)
    monkeypatch.setattr(Twitch, "_Twitch__get_drops_dashboard", real_dashboard)
    twitch = loop.twitch
    participation = QuestParticipation(clock=Clock())
    twitch.quest_participation = participation
    listing = world_pets_listing()
    del listing["_is_reward_campaign"]
    dashboard = {"currentUser": {"dropCampaigns": []}}
    if where == "currentUser":
        dashboard["currentUser"]["rewardCampaignsAvailableToUser"] = None
    else:
        dashboard["rewardCampaignsAvailableToUser"] = None
    sends = []

    def post(url, json, headers):
        operation = json.get("operationName")
        sends.append(operation)
        if operation == "ViewerDropsDashboard":
            return HttpReply({"data": copy.deepcopy(dashboard)})
        assert operation == "MinerRewardCampaignsRaw"
        return HttpReply(
            {"data": {"rewardCampaignsAvailableToUser": [copy.deepcopy(listing)]}}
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
    for name in ("get_inventory", "get_drop_current_session", "claim_drop_rewards"):
        setattr(gql, name, getattr(twitch.gql, name))
    twitch.gql = gql

    loop.run(1)

    assert sends[0] == "ViewerDropsDashboard"
    assert "MinerRewardCampaignsRaw" in sends
    assert participation.sitewide(WORLD_PETS_ID) is False
    assert participation.game_tied(WORLD_PETS_ID) == FALLOUT_76_CATEGORY


def test_a_tray_stored_after_a_newer_listing_keeps_the_listing_game_and_end():
    # tooniversal's tray is read (request order 1) and converted with World
    # Pets tied to Fallout 76, ending in an hour. Before it is stored,
    # another thread's listing, requested after it (order 2), says World
    # Pets is tied to Other Game and ends in three days. Storing the tray's
    # record afterwards leaves the listing's word alone: the registry keeps
    # Other Game, which the search then uses, and the listing's end, so the
    # word outlives the tray's end.
    def iso(seconds):
        return (twitch_module.utc_now() + timedelta(seconds=seconds)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )

    tray_ends, listing_ends = 3600, 3 * 24 * 3600
    trays = {
        TOONIVERSAL_ID: [
            {**world_pets_tray("IN_PROGRESS", 20), "endAt": iso(tray_ends)}
        ]
    }
    twitch, _ = game_tied_twitch(trays)
    participation = twitch.quest_participation
    assert participation.game_tied(WORLD_PETS_ID) == FALLOUT_76_CATEGORY
    converted = twitch.gql.get_channel_drop_campaigns_progress

    converted_games = []

    def read_then_newer_listing(channel_id):
        response = converted(channel_id)
        converted_games.extend(
            campaign["_watch_reward"]["game"] for campaign in response.campaigns
        )
        twitch._Twitch__note_listings(
            [
                (
                    next(twitch_module._WATCH_REWARD_REQUEST_ORDER),
                    [
                        world_pets_listing(
                            game=dict(OTHER_GAME), endsAt=iso(listing_ends)
                        )
                    ],
                )
            ]
        )
        return response

    twitch.gql.get_channel_drop_campaigns_progress = read_then_newer_listing

    twitch._Twitch__get_campaigns_from_channel_id(TOONIVERSAL_ID, login=TOONIVERSAL)

    assert converted_games == [FALLOUT_76_CATEGORY]
    other_game = participation.game_tied(WORLD_PETS_ID)
    assert other_game["id"] == OTHER_GAME["id"]
    stored = twitch.watch_reward_campaigns[WORLD_PETS_ID]
    assert twitch._Twitch__quest_game(stored) == other_game
    # A day past the tray's end: the listing's end still holds the word.
    participation.forget_ended(time.time() + tray_ends + QUEST_WORD_GRACE_SECONDS + 60)
    assert participation.game_tied(WORLD_PETS_ID) == other_game


# --- The search for channels taking part (run_game_tied_quest_search) ---


def channels(count, prefix="chan", first_id=6000):
    """A Drops-enabled directory: [(channel ID, login)], in order."""
    return [(str(first_id + index), f"{prefix}-{index}") for index in range(count)]


class Search:
    """Twitch's game-tied quest search on clock, the store's: directories
    maps a game ID to its Drops-enabled directory ([(channel ID, login)])
    or to the exception its load raises. Each load's game ID is appended to
    loads; calls gets each tray read (see tray_gql). The Helix live lookup
    of channels a directory leaves out answers from live ({login: the game
    ID it streams}; a login not in it is offline); each lookup's logins are
    appended to lookups."""

    def __init__(
        self, monkeypatch, twitch, clock, calls, directories, configured=("fallout-76",)
    ):
        self.twitch = twitch
        self.clock = clock
        self.calls = calls
        self.loads = []
        self.live: dict = {}
        self.lookups: list = []
        twitch.quest_search = QuestSearch(clock=clock)
        twitch.configured_category_slugs = set(configured)
        twitch.user_agent = "test-agent"
        twitch.twitch_login.get_auth_token = lambda: "token"
        loads = self.loads

        def helix_get(url, params=None, headers=None, timeout=None):
            assert url == "https://api.twitch.tv/helix/streams"
            self.lookups.append(list(params["user_login"]))
            body = {
                "data": [
                    {"user_login": login, "game_id": self.live[login]}
                    for login in params["user_login"]
                    if login in self.live
                ]
            }
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: body)

        monkeypatch.setattr(twitch_module.HttpSession, "get", helix_get)

        def drops_directory(_, game_slug, game_id=None, channels=None):
            loads.append(str(game_id))
            directory = directories.get(str(game_id), [])
            if isinstance(directory, BaseException):
                raise directory
            if channels is not None:
                channels.extend(directory)
            return {login for _, login in directory}, True

        monkeypatch.setattr(
            Twitch, "_Twitch__get_drops_enabled_directory", drops_directory
        )

    def run(self, **kwargs):
        """One run of the search: the trays it read."""
        self.calls.clear()
        self.loads.clear()
        self.twitch.run_game_tied_quest_search(**kwargs)
        return list(self.calls)

    def advance(self, seconds):
        self.clock.now += seconds

    def refresh_asked(self):
        """Whether a category refresh was asked for since the last call."""
        return self.twitch.take_opened_watch_reward_start()


def listed(twitch, channel_id):
    return twitch.quest_participation.state(channel_id, WORLD_PETS_ID) == TRAY_LISTED


def search_miner(twitch, **flags):
    """A miner whose main loop steps drive twitch's search."""
    miner = object.__new__(TwitchChannelPointsMiner)
    miner.twitch = twitch
    miner.running = True
    # The streamers it tracks: none unless flags say.
    miner.streamers = []
    for name, value in flags.items():
        setattr(miner, name, value)
    return miner


def test_fallout_76_world_pets_is_found_by_the_search_and_then_published(
    monkeypatch,
):
    # As production saw it (#563): the listing ties World Pets to Fallout
    # 76, the top Drops-enabled channel's tray lists only the Dog Badge and
    # tooniversal's lists World Pets. The evaluation reads no tray: it
    # publishes nothing until the search reads the trays down the directory,
    # finds tooniversal and asks for one category refresh. The evaluation
    # then publishes tooniversal alone, and nothing more is read while its
    # listing is fresh and it is in the directory. Read again once stale, it
    # asks for no second refresh: the miner tracks it now.
    calls = []
    directory = [("1", "top-channel"), (TOONIVERSAL_ID, TOONIVERSAL)] + channels(5)
    trays = {
        "1": [dog_badge_tray()],
        TOONIVERSAL_ID: [world_pets_tray("IN_PROGRESS", 20)],
    }
    twitch, clock = game_tied_twitch(trays, calls=calls)
    forget_every_quest(twitch)
    twitch.gql.post_gql_request_raw = world_pets_details_lookup
    search = Search(monkeypatch, twitch, clock, calls, {"506246": directory})

    def evaluate():
        calls.clear()
        evaluated = reward_tests.evaluation_entries(
            monkeypatch,
            twitch,
            [world_pets_listing()],
            requested=("fallout-76",),
            # The category's own directory, which a game-tied quest's
            # channels are not taken from.
            channels=("2",),
        )
        return evaluated

    (deadlines, _), entries = evaluate()
    assert calls == []
    assert twitch.quest_participation.game_tied(WORLD_PETS_ID) == FALLOUT_76_CATEGORY
    stored = twitch.watch_reward_campaigns[WORLD_PETS_ID]
    # Stored from its reward-group lookup, its progress not read yet.
    assert is_game_tied_campaign(stored)
    assert stored["_watch_reward"]["progress_known"] is not True
    assert deadlines == {}
    assert "fallout-76" not in twitch.active_drop_campaigns

    # The directory's order, stopping at the tray that lists it.
    assert search.run() == ["1", TOONIVERSAL_ID]
    assert search.loads == ["506246"]
    assert search.refresh_asked() is True
    (deadlines, _), entries = evaluate()
    assert calls == []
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

    # The refresh added tooniversal.
    tracked = ["someone", TOONIVERSAL.upper()]
    for _ in range(4):
        search.advance(60)
        assert search.run(tracked_logins=tracked) == [] and search.loads == []
    assert search.refresh_asked() is False
    search.advance(60)
    assert search.run(tracked_logins=tracked) == [TOONIVERSAL_ID]
    assert search.refresh_asked() is False
    search.advance(QUEST_REFRESH_ASK_SECONDS)
    search.run(tracked_logins=tracked)
    assert search.refresh_asked() is False


def test_the_main_loop_step_scans_on_once_a_minute_until_the_participant(
    monkeypatch,
):
    # Only the 20th of Fallout 76's 30 Drops-enabled channels takes part in
    # World Pets, and no category is configured: wildcard_quests covers it.
    # The main loop's step, at each pass (30 seconds apart here), runs the
    # search, which serves World Pets once a minute and reads four new trays
    # each time, so the participant is read in the fifth run, four minutes
    # in. Only then is a category refresh asked for, which the main loop's
    # due-refresh step makes at once, and nothing more is read.
    calls = []
    directory = channels(30)
    participant = directory[19]
    trays = {channel_id: [] for channel_id, _ in directory}
    trays[participant[0]] = [world_pets_tray("IN_PROGRESS", 20)]
    twitch, clock = game_tied_twitch(trays, calls=calls)
    store_world_pets(twitch)
    search = Search(monkeypatch, twitch, clock, calls, {"506246": directory}, ())
    miner = search_miner(twitch, wildcard_quests=True, wildcard_categories=False)
    step = miner._TwitchChannelPointsMiner__search_game_tied_quests
    due_refresh = (
        TwitchChannelPointsMiner._TwitchChannelPointsMiner__refresh_for_opened_reward_window
    )
    later = time.time() + 6 * 60 * 60
    read = []
    refreshed = []
    for _ in range(18):
        calls.clear()
        step(True, [])
        if calls:
            read.append(list(calls))
        refreshed.append(due_refresh(miner, later) <= time.time())
        search.advance(30)

    assert twitch.quest_participation.listing_channels(WORLD_PETS_ID) == [
        (participant[0], participant[1], False)
    ]
    assert [len(batch) for batch in read] == [4] * 5
    # Down the directory, none read twice.
    assert sum(read, []) == [channel_id for channel_id, _ in directory[:20]]
    assert refreshed.index(True) == 8 and refreshed.count(True) == 1


def two_quests(monkeypatch, trays, directories, calls):
    """World Pets (Fallout 76) and quest-b (Other Game), stored with their
    progress just read, under a search covering both games."""
    twitch, clock = game_tied_twitch(trays, calls=calls)
    twitch.quest_participation.note_game_tied("quest-b", OTHER_GAME)
    store_world_pets(twitch)
    other_game = [{"id": "999", "displayName": "Other Game"}]
    twitch._Twitch__remember_watch_reward_campaign(
        campaign_from_reward_groups(
            {
                **world_pets_tray("IN_PROGRESS", 20, categories=other_game),
                "id": "quest-b",
                "name": "B",
                "game": {"id": "999", "name": "Other Game"},
            },
            game_tied=OTHER_GAME,
        )
    )
    search = Search(
        monkeypatch, twitch, clock, calls, directories, ("fallout-76", "other-game")
    )
    return twitch, search


def test_a_failed_tray_read_holds_back_only_its_quest_for_ten_minutes(
    monkeypatch, caplog
):
    # chan-0's tray read raises: the run's other reads are still made, and
    # World Pets is not served again for ten minutes, while quest-b goes on
    # every minute and finds its channel. Ten minutes on, with no evaluation
    # in between, the timer serves World Pets again: it reads on past
    # chan-0, whose read failed, and finds chan-4.
    fallout = channels(8)
    other = channels(8, "other", 7000)
    trays = {channel_id: [] for channel_id, _ in fallout + other}
    trays[fallout[0][0]] = RuntimeError("tray answer could not be parsed")
    trays[fallout[4][0]] = [world_pets_tray("IN_PROGRESS", 20)]
    trays[other[3][0]] = [
        {**world_pets_tray("IN_PROGRESS", 20), "id": "quest-b", "name": "B"}
    ]
    calls = []
    twitch, search = two_quests(
        monkeypatch, trays, {"506246": fallout, "999": other}, calls
    )
    fallout_ids = {channel_id for channel_id, _ in fallout}

    with caplog.at_level(logging.WARNING):
        first = search.run()

    # Round-robin, World Pets first by ID: its failed read stops nothing.
    assert first == [fallout[0][0], other[0][0], fallout[1][0], other[1][0]]
    assert "Reading the Drops tray of 'chan-0' for game-tied quests failed" in (
        caplog.text
    )
    trays[fallout[0][0]] = []
    for minute in range(1, 10):
        search.advance(60)
        read = search.run()
        assert not set(read) & fallout_ids, minute
        if minute == 1:
            assert read == [other[2][0], other[3][0]]
    assert twitch.quest_participation.state(other[3][0], "quest-b") == TRAY_LISTED

    search.advance(60)
    assert search.run() == [channel_id for channel_id, _ in fallout[2:5]]
    assert listed(twitch, fallout[4][0])


def test_trays_that_keep_failing_do_not_take_the_reads_of_the_next_serving(
    monkeypatch,
):
    # The first four candidates' reads fail, and keep failing. World Pets
    # waits ten minutes; its next serving passes those four over and reads
    # chan-4, which takes part, instead of failing on the same four again.
    calls = []
    directory = channels(6)
    trays = {
        channel_id: RuntimeError("tray answer could not be parsed")
        for channel_id, _ in directory[:4]
    }
    trays[directory[4][0]] = [world_pets_tray("IN_PROGRESS", 20)]
    twitch, clock = game_tied_twitch(trays, calls=calls)
    store_world_pets(twitch)
    search = Search(monkeypatch, twitch, clock, calls, {"506246": directory})

    assert search.run() == [channel_id for channel_id, _ in directory[:4]]
    for _ in range(QUEST_TRAY_RETRY_SECONDS // 60 - 1):
        search.advance(60)
        assert search.run() == []
    # However late the next serving comes.
    search.advance(90)
    assert search.run() == [directory[4][0]]
    assert listed(twitch, directory[4][0])


def test_a_failed_directory_holds_its_quest_back_ten_minutes_then_resumes(
    monkeypatch,
):
    # Five channels' trays listed World Pets ten minutes ago, and Fallout
    # 76's directory fails to load. The search reads four of those channels
    # (they answer without it), and the failed load holds World Pets back
    # ten minutes though one is left unread: no request at all meanwhile.
    # Then the timer serves it again: the directory loads and leads to
    # chan-2.
    calls = []
    directory = channels(8)
    participant = directory[2]
    known = channels(5, "known", 7100)
    trays = {channel_id: [] for channel_id, _ in directory + known}
    trays[participant[0]] = [world_pets_tray("IN_PROGRESS", 20)]
    twitch, clock = game_tied_twitch(trays, calls=calls)
    store_world_pets(twitch)
    for order, (channel_id, login) in enumerate(known, start=1):
        twitch.quest_participation.record_tray(
            channel_id, login, [WORLD_PETS_ID], order
        )
    clock.now += 600
    directories = {
        "506246": twitch_module.CategoryLookupFailedException("directory failed")
    }
    search = Search(monkeypatch, twitch, clock, calls, directories)

    # Newest listing first.
    assert search.run() == [channel_id for channel_id, _ in reversed(known[1:])]
    assert search.loads == ["506246"]
    directories["506246"] = directory
    for _ in range(9):
        search.advance(60)
        assert search.run() == [] and search.loads == []
    search.advance(60)
    assert search.run() == [known[0][0]] + [
        channel_id for channel_id, _ in directory[:3]
    ]
    assert search.loads == ["506246"]
    assert listed(twitch, participant[0])


def test_a_directory_whose_game_slug_cannot_be_resolved_is_a_failed_load(
    monkeypatch,
):
    # The slug built from Fallout 76's name finds no game, and the GameSlug
    # lookup that would resolve its own slug fails too: the real loader can
    # say nothing of who is live, so the search takes it as a failed load,
    # not as a game with no channel. tooniversal, whose tray listed World
    # Pets a minute ago, is taken at its word: it stays the quest's channel,
    # a category refresh is asked to publish it, and the directory is not
    # asked for again for ten minutes.
    calls = []
    twitch, clock = game_tied_twitch(
        {TOONIVERSAL_ID: [world_pets_tray("IN_PROGRESS", 20)]}, calls=calls
    )
    store_world_pets(twitch)
    twitch.quest_search = QuestSearch(clock=clock)
    twitch.configured_category_slugs = {"fallout-76"}
    twitch._Twitch__get_campaigns_from_channel_id(TOONIVERSAL_ID, login=TOONIVERSAL)
    requested = []

    def request_directory(self, request_slug, game_slug, cursor=None, drops_tag=True):
        requested.append(request_slug)
        return {"data": {"game": None}}

    monkeypatch.setattr(Twitch, "_Twitch__request_drops_directory", request_directory)
    monkeypatch.setattr(
        Twitch, "_Twitch__get_game_directory_slug", lambda self, game_id: None
    )
    calls.clear()
    clock.now += 60

    twitch.run_game_tied_quest_search()

    assert requested == ["fallout-76"]
    assert calls == []
    assert twitch.quest_search.directory("506246")[1] is None
    assert twitch._Twitch__quest_participant_logins(
        WORLD_PETS_ID, FALLOUT_76_CATEGORY
    ) == [TOONIVERSAL]
    assert twitch.take_opened_watch_reward_start() is True
    for _ in range(9):
        clock.now += 60
        twitch.run_game_tied_quest_search()
    assert requested == ["fallout-76"]
    clock.now += 60
    twitch.run_game_tied_quest_search()
    assert requested == ["fallout-76", "fallout-76"]


def test_a_participant_gone_offline_is_searched_past_whatever_the_drops_slot_says(
    monkeypatch,
):
    # channel-a's tray listed World Pets as the Drops checks read it, and
    # channel-a holds the Drops slot. The first run loads the directory,
    # where channel-a is live: nothing is read. channel-a then goes offline,
    # and still holds the slot as the minute watcher left it. Once its
    # listing is no longer fresh, the search loads the directory again,
    # which no longer has it, and reads on to chan-1, which takes part.
    calls = []
    directory = channels(6)
    channel_a = ("7001", "channel-a")
    participant = directory[1]
    trays = {channel_id: [] for channel_id, _ in directory}
    trays[channel_a[0]] = [world_pets_tray("IN_PROGRESS", 20)]
    trays[participant[0]] = [world_pets_tray("IN_PROGRESS", 25)]
    twitch, clock = game_tied_twitch(trays, calls=calls)
    store_world_pets(twitch)
    directories = {"506246": [channel_a] + directory}
    search = Search(monkeypatch, twitch, clock, calls, directories)
    twitch._Twitch__get_campaigns_from_channel_id(*channel_a)
    twitch.drops_slot_streamers = frozenset({"channel-a"})

    assert search.run() == [] and search.loads == ["506246"]
    assert twitch._Twitch__quest_participant_logins(
        WORLD_PETS_ID, FALLOUT_76_CATEGORY
    ) == ["channel-a"]
    directories["506246"] = directory
    found_at = None
    for minute in range(1, 8):
        search.advance(60)
        read = search.run()
        if listed(twitch, participant[0]):
            found_at = minute
            break
        assert read == [], minute

    assert found_at == QUEST_TRAY_LISTED_FRESH_SECONDS // 60
    assert read == [channel_a[0], directory[0][0], participant[0]]
    logins = twitch._Twitch__quest_participant_logins(
        WORLD_PETS_ID, FALLOUT_76_CATEGORY
    )
    assert logins[0] == participant[1]


def test_three_due_quests_share_the_reads_and_take_turns_first(monkeypatch):
    # Three quests, each tied to its own game, none with a channel taking
    # part yet: each run's four reads go round them, and the quest that
    # gets the extra read moves on each run, so none starves.
    calls = []
    games = {"quest-a": FALLOUT_76, "quest-b": OTHER_GAME, "quest-c": THIRD_GAME}
    first_ids = {"quest-a": 6000, "quest-b": 7000, "quest-c": 8000}
    twitch, clock = game_tied_twitch(calls=calls)
    participation = forget_every_quest(twitch)
    for campaign_id, game in games.items():
        participation.note_game_tied(campaign_id, game)
        twitch._Twitch__remember_watch_reward_campaign(
            campaign_from_reward_groups(
                {
                    **world_pets_tray(
                        "IN_PROGRESS",
                        20,
                        categories=[{"id": game["id"], "displayName": game["name"]}],
                    ),
                    "id": campaign_id,
                    "name": campaign_id,
                    "game": {"id": game["id"], "name": game["name"]},
                },
                game_tied=game,
            )
        )
    directories = {
        game["id"]: channels(30, campaign_id, first_ids[campaign_id])
        for campaign_id, game in games.items()
    }
    search = Search(
        monkeypatch,
        twitch,
        clock,
        calls,
        directories,
        ("fallout-76", "other-game", "third-game"),
    )

    def quest_of(channel_id):
        return next(
            campaign_id
            for campaign_id, first in first_ids.items()
            if first <= int(channel_id) < first + 1000
        )

    firsts = []
    reads = {campaign_id: 0 for campaign_id in games}
    for _ in range(3):
        read = [quest_of(channel_id) for channel_id in search.run()]
        assert len(read) == QUEST_TRAY_READS_PER_REFRESH
        assert set(read) == set(games)
        firsts.append(read[0])
        for campaign_id in read:
            reads[campaign_id] += 1
        search.advance(60)

    assert firsts == ["quest-a", "quest-b", "quest-c"]
    assert reads == {"quest-a": 4, "quest-b": 4, "quest-c": 4}


@pytest.mark.parametrize("wildcard", [False, True])
def test_a_quest_in_a_category_not_covered_is_never_read(monkeypatch, wildcard):
    # Only another game is configured: World Pets is searched for only
    # while the wildcard pass covers every category (or quests).
    calls = []
    twitch, clock = game_tied_twitch(calls=calls)
    store_world_pets(twitch)
    search = Search(
        monkeypatch, twitch, clock, calls, {"506246": channels(8)}, ("other-game",)
    )

    for _ in range(3):
        read = search.run(any_category=wildcard)
        if wildcard:
            assert len(read) == QUEST_TRAY_READS_PER_REFRESH
            return
        assert read == [] and search.loads == []
        search.advance(60)


def test_a_run_with_no_quest_due_makes_no_request(monkeypatch):
    # tooniversal's tray listed World Pets just now and the search's
    # directory has it live: no run asks Twitch anything while that holds.
    calls = []
    twitch, clock = game_tied_twitch(
        {TOONIVERSAL_ID: [world_pets_tray("IN_PROGRESS", 20)]}, calls=calls
    )
    store_world_pets(twitch)
    search = Search(
        monkeypatch, twitch, clock, calls, {"506246": [(TOONIVERSAL_ID, TOONIVERSAL)]}
    )
    twitch._Twitch__get_campaigns_from_channel_id(TOONIVERSAL_ID, login=TOONIVERSAL)
    twitch.quest_search.note_directory(
        "506246", clock.now, [(TOONIVERSAL_ID, TOONIVERSAL)]
    )

    for _ in range(4):
        assert search.run() == [] and search.loads == []
        search.advance(60)


def test_with_every_candidate_read_the_search_waits_ten_minutes(monkeypatch, caplog):
    # Fallout 76's four Drops-enabled channels answer without World Pets,
    # two with a null list. A null list records nothing and is no failed
    # read: World Pets is served again a minute on, which passes those two
    # over. With no channel left to read, it is then left alone for ten
    # minutes, and its next serving reads the two null ones again; no tray
    # is read again while the absences are fresh.
    calls = []
    directory = channels(4)
    trays = {channel_id: [] for channel_id, _ in directory}
    nulls = [directory[1][0], directory[3][0]]
    for channel_id in nulls:
        trays[channel_id] = NULL_TRAY
    twitch, clock = game_tied_twitch(trays, calls=calls)
    twitch.log_drop_checks = True
    store_world_pets(twitch)
    search = Search(monkeypatch, twitch, clock, calls, {"506246": directory})
    participation = twitch.quest_participation

    with caplog.at_level(logging.DEBUG):
        assert search.run() == [channel_id for channel_id, _ in directory]
    assert [
        participation.state(channel_id, WORLD_PETS_ID) for channel_id, _ in directory
    ] == [TRAY_ABSENT, None, TRAY_ABSENT, None]
    assert "did not answer" not in caplog.text
    assert "answered with no list; nothing recorded" in caplog.text
    search.advance(60)
    assert search.run() == []
    for _ in range(9):
        search.advance(60)
        assert search.run() == [] and search.loads == []
    search.advance(60)
    assert search.run() == nulls and search.loads == ["506246"]


def test_a_null_tray_keeps_a_participant_and_the_search_reads_on(monkeypatch):
    # tooniversal listed World Pets a while ago; read again by the search,
    # its tray answers with a null list. Nothing is recorded: it keeps its
    # listing (still the channel to stay on, were it watched). The search
    # reads the directory's channels after it in the same run, and World
    # Pets does not back off for it: the next run, a minute on, reads on,
    # passing tooniversal over.
    calls = []
    directory = channels(6)
    trays = {channel_id: [] for channel_id, _ in directory}
    trays[TOONIVERSAL_ID] = NULL_TRAY
    twitch, clock = game_tied_twitch(trays, calls=calls)
    store_world_pets(twitch)
    participation = twitch.quest_participation
    participation.record_tray(TOONIVERSAL_ID, TOONIVERSAL, [WORLD_PETS_ID], 1)
    clock.now += QUEST_TRAY_LISTED_FRESH_SECONDS + 1
    search = Search(monkeypatch, twitch, clock, calls, {"506246": directory})

    assert search.run() == [TOONIVERSAL_ID] + [
        channel_id for channel_id, _ in directory[:3]
    ]
    assert participation.state(TOONIVERSAL_ID, WORLD_PETS_ID) == TRAY_LISTED_STALE
    assert participation.eligible(TOONIVERSAL_ID, WORLD_PETS_ID, current=True)
    search.advance(60)
    assert search.run() == [channel_id for channel_id, _ in directory[3:]]


def test_a_tray_requested_before_a_quest_opened_does_not_hide_it(monkeypatch):
    # The search's tray request for chan-0 is sent; campaign sync then
    # learns of a newly opened quest of the same game; the tray's answer
    # arrives without it. Requested before the quest was known, it says
    # nothing of it: no absence that would keep the search off chan-0 for
    # an hour. A tray requested after the listing is one.
    calls = []
    directory = channels(1)
    channel_id = directory[0][0]
    twitch, clock = game_tied_twitch({channel_id: []}, calls=calls)
    store_world_pets(twitch)
    search = Search(monkeypatch, twitch, clock, calls, {"506246": directory})
    read_tray = twitch.gql.get_channel_drop_campaigns_progress

    def sync_learns_a_quest_meanwhile(read_channel_id):
        twitch._Twitch__note_listings(
            [
                (
                    next(twitch_module._WATCH_REWARD_REQUEST_ORDER),
                    [world_pets_listing(id="quest-new", name="New")],
                )
            ]
        )
        return read_tray(read_channel_id)

    twitch.gql.get_channel_drop_campaigns_progress = sync_learns_a_quest_meanwhile

    assert search.run() == [channel_id]
    participation = twitch.quest_participation
    assert participation.game_tied("quest-new") == FALLOUT_76_CATEGORY
    assert participation.state(channel_id, WORLD_PETS_ID) == TRAY_ABSENT
    assert participation.state(channel_id, "quest-new") is None

    twitch.gql.get_channel_drop_campaigns_progress = read_tray
    twitch._Twitch__get_campaigns_from_channel_id(
        channel_id, absent_game_id=FALLOUT_76_ID
    )
    assert participation.state(channel_id, "quest-new") == TRAY_ABSENT


def test_an_absence_read_in_one_game_does_not_hold_back_another_games_quest(
    monkeypatch,
):
    # The search reads chan-0's tray for World Pets while chan-0 streams
    # Fallout 76: it lists neither quest. Only World Pets is absent there.
    # chan-0 then switches to Other Game, whose quest-b its tray lists: the
    # next serving of quest-b reads it and finds it taking part.
    fallout = channels(4)
    switcher = fallout[0][0]
    directories = {"506246": fallout, "999": []}
    trays = {channel_id: [] for channel_id, _ in fallout}
    calls = []
    twitch, search = two_quests(monkeypatch, trays, directories, calls)
    participation = twitch.quest_participation

    assert search.run() == [channel_id for channel_id, _ in fallout]
    assert participation.state(switcher, WORLD_PETS_ID) == TRAY_ABSENT
    assert participation.state(switcher, "quest-b") is None

    directories["506246"] = fallout[1:]
    directories["999"] = fallout[:1]
    trays[switcher] = [
        {
            **world_pets_tray(
                "IN_PROGRESS",
                20,
                categories=[{"id": "999", "displayName": "Other Game"}],
            ),
            "id": "quest-b",
            "name": "B",
            "game": {"id": "999", "name": "Other Game"},
        }
    ]
    search.advance(QUEST_TRAY_RETRY_SECONDS)

    assert search.run() == [switcher]
    assert participation.state(switcher, "quest-b") == TRAY_LISTED


def test_a_participant_that_left_the_game_is_read_again_once_back(monkeypatch):
    # chan-0's tray lists World Pets while it streams Fallout 76. It then
    # switches to Other Game: the Fallout 76 directory, loaded whole, no
    # longer names it, and no live lookup is made. Known to take part, it is
    # still read, and its tray now leaves World Pets out; streaming another
    # game, that is no absence. Back in Fallout 76, it is read again at the
    # quest's next serving and found taking part.
    calls = []
    switcher = channels(1)
    others = channels(3, "other", 7000)
    directory = {"506246": switcher + others}
    switcher_id = switcher[0][0]
    trays = {channel_id: [] for channel_id, _ in switcher + others}
    trays[switcher_id] = [world_pets_tray("IN_PROGRESS", 20)]
    twitch, clock = game_tied_twitch(trays, calls=calls)
    store_world_pets(twitch)
    search = Search(monkeypatch, twitch, clock, calls, directory)
    participation = twitch.quest_participation

    assert search.run() == [switcher_id]
    assert listed(twitch, switcher_id)

    directory["506246"] = others
    trays[switcher_id] = []
    search.advance(QUEST_TRAY_LISTED_FRESH_SECONDS + 1)
    assert search.run() == [switcher_id] + [channel_id for channel_id, _ in others]
    assert participation.state(switcher_id, WORLD_PETS_ID) == TRAY_LISTED_STALE
    assert [
        participation.state(channel_id, WORLD_PETS_ID) for channel_id, _ in others
    ] == [TRAY_ABSENT] * 3

    directory["506246"] = switcher + others
    trays[switcher_id] = [world_pets_tray("IN_PROGRESS", 20)]
    search.advance(QUEST_TRAY_RETRY_SECONDS)
    assert search.run() == [switcher_id]
    assert listed(twitch, switcher_id)


def test_participants_that_left_the_game_do_not_take_every_read(monkeypatch):
    # Five channels listed World Pets ten minutes ago and have since left
    # Fallout 76: its directory, loaded whole, names none of them. Read
    # first, their trays leave World Pets out, which records no absence;
    # still, each is passed over once read, so the next run reads the last
    # of them and then the directory, down to chan-2, which takes part.
    calls = []
    directory = channels(8)
    participant = directory[2]
    known = channels(5, "known", 7100)
    trays = {channel_id: [] for channel_id, _ in directory + known}
    trays[participant[0]] = [world_pets_tray("IN_PROGRESS", 20)]
    twitch, clock = game_tied_twitch(trays, calls=calls)
    store_world_pets(twitch)
    for order, (channel_id, login) in enumerate(known, start=1):
        twitch.quest_participation.record_tray(
            channel_id, login, [WORLD_PETS_ID], order
        )
    clock.now += 600
    search = Search(monkeypatch, twitch, clock, calls, {"506246": directory})

    assert search.run() == [channel_id for channel_id, _ in reversed(known[1:])]
    search.advance(60)
    assert search.run() == [known[0][0]] + [
        channel_id for channel_id, _ in directory[:3]
    ]
    assert listed(twitch, participant[0])
    assert [
        twitch.quest_participation.state(channel_id, WORLD_PETS_ID)
        for channel_id, _ in known
    ] == [TRAY_LISTED_STALE] * 5


def test_a_blacklisted_participant_does_not_end_the_search(monkeypatch):
    # banned-chan, the top Drops-enabled channel, takes part in World Pets
    # (the Drops checks read its tray), but it is blacklisted: discovery
    # never tracks it, so it is no channel found. The search reads on past
    # it to chan-2, which is World Pets' channel.
    calls = []
    banned = ("7000", "banned-chan")
    directory = [banned] + channels(4)
    trays = {channel_id: [] for channel_id, _ in directory}
    trays[banned[0]] = [world_pets_tray("IN_PROGRESS", 20)]
    trays[directory[3][0]] = [world_pets_tray("IN_PROGRESS", 20)]
    twitch, clock = game_tied_twitch(trays, calls=calls)
    store_world_pets(twitch)
    search = Search(monkeypatch, twitch, clock, calls, {"506246": directory})
    twitch._Twitch__get_campaigns_from_channel_id(*banned)

    read = search.run(excluded_logins=["Banned-Chan"])

    assert read == [channel_id for channel_id, _ in directory[1:4]]
    assert twitch._Twitch__quest_participant_logins(
        WORLD_PETS_ID, FALLOUT_76_CATEGORY
    ) == ["chan-2"]
    assert search.refresh_asked() is True


def test_a_lane_switch_has_the_participant_read_again_though_its_listing_is_fresh(
    monkeypatch,
):
    # tooniversal's tray was converted with lane A selected, a minute ago,
    # and it is live: nothing is due. The account then selects lane B: the
    # fresh listing holds only A's group, so the next run reads the tray
    # again and stores B's.
    calls = []
    twitch, clock = game_tied_twitch(
        {TOONIVERSAL_ID: [world_pets_lane_tray()]}, calls=calls
    )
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
    search = Search(
        monkeypatch, twitch, clock, calls, {"506246": [(TOONIVERSAL_ID, TOONIVERSAL)]}
    )
    assert search.run() == []
    assert search.loads == ["506246"]

    search.advance(60)
    lanes_clock.now += TRACK_SELECTION_REFRESH_SECONDS
    selected["track-1"] = "lane-2"
    twitch._Twitch__refresh_track_selections()
    assert twitch._Twitch__lane_read(WORLD_PETS_ID) is not None
    assert listed(twitch, TOONIVERSAL_ID)

    assert search.run() == [TOONIVERSAL_ID]
    assert stored_group_ids(twitch) == ["world-pets-lane-2"]
    # The listing requested after the pick answered the lane's read.
    assert twitch._Twitch__lane_read(WORLD_PETS_ID) is None
    search.advance(60)
    assert search.run() == []


def test_a_participant_dropped_from_the_allow_list_is_asked_for_again(monkeypatch):
    # tooniversal is found while the miner does not track it: a refresh is
    # asked, the evaluation publishes it and the miner tracks it. It goes
    # offline: the directory no longer has it, the next evaluation publishes
    # no channel and the miner drops it. Found live again and untracked, it
    # asks for another refresh (the first was asked more than
    # QUEST_REFRESH_ASK_SECONDS before); found once more within that time,
    # it asks for none.
    calls = []
    directory = [(TOONIVERSAL_ID, TOONIVERSAL)] + channels(3)
    twitch, clock = game_tied_twitch(
        {TOONIVERSAL_ID: [world_pets_tray("IN_PROGRESS", 20)]}, calls=calls
    )
    forget_every_quest(twitch)
    twitch.gql.post_gql_request_raw = world_pets_details_lookup
    directories = {"506246": directory}
    search = Search(monkeypatch, twitch, clock, calls, directories)

    def published():
        reward_tests.evaluation_entries(
            monkeypatch,
            twitch,
            [world_pets_listing()],
            requested=("fallout-76",),
            channels=("2",),
        )
        return [
            login
            for campaign in twitch.active_drop_campaigns.get("fallout-76", [])
            for login in campaign["channels"]
        ]

    assert published() == []
    assert search.run() == [TOONIVERSAL_ID]
    assert search.refresh_asked() is True
    assert published() == [TOONIVERSAL]

    # Offline: read again once its listing is stale, and not live (left out
    # of the directory, and the live lookup finds no stream).
    directories["506246"] = channels(3)
    search.advance(QUEST_TRAY_LISTED_FRESH_SECONDS)
    assert search.run(tracked_logins=[TOONIVERSAL]) == [TOONIVERSAL_ID] + [
        channel_id for channel_id, _ in channels(3)
    ]
    assert search.refresh_asked() is False
    assert search.lookups == [[TOONIVERSAL]]
    assert published() == []

    # Live again, and no longer tracked.
    directories["506246"] = directory
    search.advance(QUEST_TRAY_RETRY_SECONDS)
    assert search.run() == [TOONIVERSAL_ID]
    assert search.refresh_asked() is True

    # The same channel found again, still untracked, within the ask's wait.
    search.advance(QUEST_TRAY_LISTED_FRESH_SECONDS)
    assert search.run() == [TOONIVERSAL_ID]
    assert search.refresh_asked() is False
    assert published() == [TOONIVERSAL]


def test_a_read_for_one_quest_asks_a_refresh_for_another_that_waits(monkeypatch):
    # Fallout 76's directory fails to load, so World Pets waits ten minutes.
    # A minute on, the search serves quest-b alone, and chan-4's tray, read
    # for quest-b, lists World Pets: its listing is fresh and its directory
    # says nothing of who is live, so it has a live participant nobody
    # published. That run asks for the category refresh, although World Pets
    # was not served; the run after asks for none.
    other = channels(8, "other", 7000)
    trays = {channel_id: [] for channel_id, _ in other}
    trays[other[4][0]] = [world_pets_tray("IN_PROGRESS", 20)]
    calls = []
    twitch, search = two_quests(
        monkeypatch,
        trays,
        {"506246": requests.ConnectionError("directory down"), "999": other},
        calls,
    )

    assert search.run() == [channel_id for channel_id, _ in other[:4]]
    assert search.refresh_asked() is False

    search.advance(60)
    assert twitch.quest_search.waiting(WORLD_PETS_ID, search.clock.now)
    assert other[4][0] in search.run()
    assert listed(twitch, other[4][0])
    assert search.refresh_asked() is True

    search.advance(60)
    search.run()
    assert search.refresh_asked() is False


MAIN_LOOP_STEPS = (
    "__refresh_for_opened_reward_window",
    "__search_game_tied_quests",
    "__refresh_categories_when_due",
)


def main_loop_steps():
    """MAIN_LOOP_STEPS as run()'s main loop calls them, in its order:
    [(step, the try block it is called in (its position in the loop's body),
    or None outside one)]. The loop runs inside run(), which no test can
    drive (see test_watch_reward_campaigns), so its order and its try blocks
    are read from the source: one failed step skips the rest of its block
    only."""
    tree = ast.parse(textwrap.dedent(inspect.getsource(TwitchChannelPointsMiner.run)))
    loop = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.While)
        and any(
            isinstance(call, ast.Attribute) and call.attr == "__wait_for_next_pass"
            for call in ast.walk(node)
        )
    )
    steps = []
    for position, statement in enumerate(loop.body):
        for node in ast.walk(statement):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in MAIN_LOOP_STEPS
            ):
                block = position if isinstance(statement, ast.Try) else None
                steps.append((node.lineno, node.func.attr, block))
    assert sorted(name for _, name, _ in steps) == sorted(MAIN_LOOP_STEPS)
    return [(name, block) for _, name, block in sorted(steps)]


class QuestDiscovery:
    """The main loop's steps (see TwitchChannelPointsMiner.run) over twitch,
    for Fallout 76 alone: the opened window's refresh, the due category
    refresh and the game-tied quest search, in run()'s order (see
    main_loop_steps), run for real down to the channel
    add and GetIDFromLogin. The evaluation is the real one over World Pets'
    listing (see reward_tests.evaluate); the category's live channels are
    those it publishes for game-tied quests. GetIDFromLogin answers from
    ids, and raises as a failed request does while id_failures > 0; each
    login it is asked for is appended to id_lookups.

    configured are the configured categories. A category of preferred
    ({category: [login]}) has a Drop campaign running while it names live
    channels, which are its live channels. The wildcard pass's campaign
    lookup finds Fallout 76 when World Pets publishes a channel. refreshes
    counts the category refreshes made (their campaign lookups)."""

    def __init__(self, monkeypatch, twitch, ids, real_lookup=False):
        self.ids = ids
        self.id_failures = 0
        self.id_lookups = []
        self.helix_requests = []
        # While > 0, each Helix request raises a connection error.
        self.helix_failures = 0
        twitch.gql.get_id_from_login = self.get_id_from_login
        twitch.twitchdrops_app_upcoming_starts = {}
        defaults = StreamerSettings(chat=ChatPresence.NEVER)
        defaults.default()
        defaults.bet.default()
        monkeypatch.setattr(Settings, "streamer_settings", defaults, raising=False)
        miner = object.__new__(TwitchChannelPointsMiner)
        miner.twitch = twitch
        miner.running = True
        miner.username = "viewer"
        miner.streamers = []
        miner.original_streamers = []
        miner.ws_pool = SimpleNamespace(
            submit=lambda topic: None, remove_streamer_topics=lambda streamer: None
        )
        miner.config_reload_lock = threading.RLock()
        miner.sync_campaigns_thread = object()
        miner.category_lookup_failure_streaks = {}
        miner.wildcard_categories = False
        miner.wildcard_quests = False
        miner.wildcard_category_limit = 10
        miner.wildcard_category_streamer_limit = 1
        miner.wildcard_category_pin_active = True
        self.miner = miner
        self.configured = ["fallout-76"]
        self.preferred: dict = {}
        self.refreshes = 0
        harness = self

        def world_pets_evaluated(twitch):
            deadlines, _ = reward_tests.evaluate(
                monkeypatch,
                twitch,
                [world_pets_listing()],
                requested=("fallout-76",),
                channels=("2",),
            )
            return deadlines

        def evaluated(self, categories, order="ORDER", drops_enabled=True, **kwargs):
            if "inventory" in kwargs:
                # The refresh's lookup (startup's passes no inventory).
                harness.refreshes += 1
            found = [
                category for category in categories if harness.preferred.get(category)
            ]
            if "fallout-76" in categories and "fallout-76" in world_pets_evaluated(
                self
            ):
                found.append("fallout-76")
            return found

        def wildcard_evaluated(self, exclude_category_slugs=(), **_):
            if "fallout-76" in exclude_category_slugs:
                return []
            return [
                category
                for category in world_pets_evaluated(self)
                if category == "fallout-76"
            ]

        def live_channels(self, category, **_):
            if category in harness.preferred:
                return list(harness.preferred[category])
            return [
                login
                for campaign in self.active_drop_campaigns.get(category) or []
                if campaign["all_channels"] is False
                for login in campaign["channels"]
            ]

        def online(self, streamer):
            streamer.is_online = True

        monkeypatch.setattr(Twitch, "filter_categories_with_active_drops", evaluated)
        monkeypatch.setattr(
            Twitch, "get_wildcard_categories_with_active_drops", wildcard_evaluated
        )
        monkeypatch.setattr(Twitch, "get_drops_inventory", lambda self: {"x": 1})
        monkeypatch.setattr(
            Twitch, "get_category_slugs", lambda self, categories: set(categories)
        )
        if real_lookup:
            # The real lookup, down to its Helix requests (see helix_get).
            twitch.user_agent = "test-agent"
            twitch.twitch_login.get_auth_token = lambda: "token"
            twitch.twitchdrops_app_game_names = {}
            monkeypatch.setattr(twitch_module.HttpSession, "get", self.helix_get)
        else:
            monkeypatch.setattr(
                Twitch, "get_live_streamers_for_category", live_channels
            )
        monkeypatch.setattr(
            Twitch, "load_channel_points_context", lambda self, streamer: None
        )
        monkeypatch.setattr(Twitch, "check_streamer_online", online)

    def helix_get(self, url, params=None, headers=None, timeout=None):
        """Helix as the real live-channel lookup sees it: Fallout 76 found
        by its name, and the channels asked for by login live in it (those
        in ids); no other channel live. Raises while helix_failures > 0."""
        endpoint = url.rsplit("/helix/", 1)[1]
        self.helix_requests.append(endpoint)
        if self.helix_failures > 0:
            self.helix_failures -= 1
            raise requests.exceptions.ConnectionError("helix down")
        if endpoint == "search/categories":
            body = {"data": [{"id": "506246", "name": "Fallout 76"}]}
        elif endpoint == "streams" and "user_login" in (params or {}):
            body = {
                "data": [
                    {
                        "user_login": login,
                        "user_id": self.ids[login],
                        "game_id": "506246",
                        "viewer_count": 10,
                    }
                    for login in params["user_login"]
                    if login in self.ids
                ]
            }
        else:
            body = {"data": []}
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: body)

    def get_id_from_login(self, login):
        self.id_lookups.append(login)
        if self.id_failures > 0:
            self.id_failures -= 1
            raise RetryError("GetIDFromLogin", [])
        return SimpleNamespace(id=self.ids.get(login, ""))

    def startup(self):
        """Startup's evaluation: the configured categories with a campaign
        to watch for."""
        return self.miner.twitch.filter_categories_with_active_drops(["fallout-76"])

    def main_loop_pass(self, next_category_refresh_at, interval_seconds):
        """One pass of the main loop, in its order and with its try blocks
        (see main_loop_steps); returns when the next category refresh is
        due."""
        miner = self.miner
        failed_block = None
        for step, block in main_loop_steps():
            if block is not None and block == failed_block:
                continue
            try:
                if step == "__search_game_tied_quests":
                    miner._TwitchChannelPointsMiner__search_game_tied_quests(True, [])
                elif step == "__refresh_for_opened_reward_window":
                    next_category_refresh_at = miner._TwitchChannelPointsMiner__refresh_for_opened_reward_window(
                        next_category_refresh_at
                    )
                else:
                    next_category_refresh_at = (
                        miner._TwitchChannelPointsMiner__refresh_categories_when_due(
                            next_category_refresh_at,
                            interval_seconds,
                            list(self.configured),
                            blacklist=[],
                            drops_enabled=True,
                            limit=30,
                            sort_by="VIEWERS_DESC",
                            campaign_order="ORDER",
                            category_chat=ChatPresence.NEVER,
                            category_log_level=logging.INFO,
                        )
                    )
            except Exception:
                # As run() logs it: the rest of the block is skipped.
                if block is None:
                    raise
                failed_block = block
        return next_category_refresh_at

    def tracked(self):
        return [streamer.username for streamer in self.miner.streamers]

    def passes(self, search, count, next_category_refresh_at, interval_seconds):
        """count main loop passes, 30 seconds apart (the first 30 seconds
        on); returns when the next category refresh is due."""
        for _ in range(count):
            search.advance(30)
            next_category_refresh_at = self.main_loop_pass(
                next_category_refresh_at, interval_seconds
            )
        return next_category_refresh_at


def world_pets_discovery(monkeypatch, real_lookup=False):
    """World Pets, unknown until startup's evaluation, with tooniversal
    first in Fallout 76's directory and its tray listing the quest, under a
    QuestDiscovery (real_lookup: see QuestDiscovery)."""
    calls = []
    twitch, clock = game_tied_twitch(
        {TOONIVERSAL_ID: [world_pets_tray("IN_PROGRESS", 20)]}, calls=calls
    )
    forget_every_quest(twitch)
    twitch.gql.post_gql_request_raw = world_pets_details_lookup
    search = Search(
        monkeypatch,
        twitch,
        clock,
        calls,
        {"506246": [(TOONIVERSAL_ID, TOONIVERSAL)] + channels(3)},
    )
    return search, QuestDiscovery(
        monkeypatch, twitch, {TOONIVERSAL: TOONIVERSAL_ID}, real_lookup
    )


def test_with_category_refreshes_off_the_search_still_gets_its_channel_watched(
    monkeypatch,
):
    # category_refresh_interval_hours=0: the main loop has no refresh due.
    # Startup's evaluation publishes no channel for World Pets (it reads no
    # tray); the first pass's search finds tooniversal and asks for a
    # refresh, which the next pass makes once, adding tooniversal. None is
    # due after it, and later passes make none.
    search, discovery = world_pets_discovery(monkeypatch)
    assert discovery.startup() == []

    next_refresh_at = discovery.main_loop_pass(None, 0)
    assert next_refresh_at is None
    assert discovery.tracked() == [] and discovery.id_lookups == []

    search.advance(30)
    next_refresh_at = discovery.main_loop_pass(next_refresh_at, 0)
    assert discovery.tracked() == [TOONIVERSAL]
    assert discovery.miner.streamers[0].channel_id == TOONIVERSAL_ID
    assert next_refresh_at is None

    for _ in range(4):
        search.advance(30)
        next_refresh_at = discovery.main_loop_pass(next_refresh_at, 0)
    assert next_refresh_at is None
    assert discovery.id_lookups == [TOONIVERSAL]


@pytest.mark.parametrize(
    ("slow_for", "added"),
    [
        # Longer than a listing makes a channel a new pick, within what
        # publication accepts.
        (7 * 60, True),
        # Longer than that, with no read of the tray since.
        (31 * 60, False),
    ],
)
def test_a_participant_the_search_found_is_added_by_a_slow_refresh(
    monkeypatch, slow_for, added
):
    # The search finds tooniversal at t=0 and asks for a refresh. The
    # refresh's inventory work before its evaluation takes slow_for seconds,
    # past the five minutes a listing makes a channel a new pick for: the
    # evaluation still publishes tooniversal, and the refresh adds it, while
    # its listing is within QUEST_PUBLISH_LISTING_SECONDS. The refresh reads
    # no tray (the search, after it in that pass, reads the stale one again).
    assert 7 * 60 > QUEST_TRAY_LISTED_FRESH_SECONDS
    assert 7 * 60 < QUEST_PUBLISH_LISTING_SECONDS < 31 * 60
    search, discovery = world_pets_discovery(monkeypatch)
    assert discovery.startup() == []

    found_at = search.clock.now
    next_refresh_at = discovery.main_loop_pass(None, 0)
    assert listed(discovery.miner.twitch, TOONIVERSAL_ID)
    assert discovery.tracked() == [] and discovery.refreshes == 0
    reads = []
    search.calls.clear()

    def slow_inventory(self):
        reads.append(search.clock.now)
        search.advance(slow_for)
        return {"x": 1}

    # What the refresh left: the trays read and the listing, as the search
    # that follows it in the pass starts.
    after_refresh = []
    real_search = Twitch.run_game_tied_quest_search

    def search_after_refresh(self, **kwargs):
        after_refresh.append((list(search.calls), listed(self, TOONIVERSAL_ID)))
        return real_search(self, **kwargs)

    monkeypatch.setattr(Twitch, "get_drops_inventory", slow_inventory)
    monkeypatch.setattr(Twitch, "run_game_tied_quest_search", search_after_refresh)
    search.advance(30)
    discovery.main_loop_pass(next_refresh_at, 0)

    assert discovery.refreshes == 1 and len(reads) == 1
    assert after_refresh == [([], False)]
    assert search.clock.now - found_at == 30 + slow_for
    if added:
        assert discovery.tracked() == [TOONIVERSAL]
        assert discovery.miner.streamers[0].channel_id == TOONIVERSAL_ID
        assert discovery.id_lookups == [TOONIVERSAL]
    else:
        assert discovery.tracked() == [] and discovery.id_lookups == []


def test_with_category_refreshes_off_an_opened_window_alone_makes_no_refresh():
    # A sitewide quest's repeat window opened: as before #563's search,
    # with category refreshes off the moment is taken and no refresh made.
    twitch = reward_tests.bare_twitch()
    twitch.watch_reward_pending_starts = {twitch_module.utc_now()}
    miner = search_miner(twitch)

    assert miner._TwitchChannelPointsMiner__refresh_for_opened_reward_window(None) is (
        None
    )
    assert twitch.watch_reward_pending_starts == set()


def test_a_refresh_cut_short_by_get_id_from_login_is_asked_for_again(
    monkeypatch, caplog
):
    # The refresh the search asked for evaluates World Pets with tooniversal
    # published, but GetIDFromLogin fails for it, so the refresh stops with
    # no channel added. tooniversal is still not tracked: the search asks
    # again QUEST_REFRESH_ASK_SECONDS after its first ask (not at the passes
    # before), and the refresh that follows adds it. The ordinary refresh is
    # six hours off throughout.
    search, discovery = world_pets_discovery(monkeypatch)
    interval = 6 * 60 * 60
    next_refresh_at = time.time() + interval
    discovery.startup()
    discovery.id_failures = 1

    asked_at = search.clock.now
    next_refresh_at = discovery.main_loop_pass(next_refresh_at, interval)
    with caplog.at_level(logging.ERROR):
        next_refresh_at = discovery.passes(search, 1, next_refresh_at, interval)
    assert discovery.id_lookups == [TOONIVERSAL]
    assert discovery.tracked() == []
    assert "Error in the main loop, retrying on the next pass" in caplog.text
    assert next_refresh_at > time.time() + interval - 60

    # Up to the pass that asks again: no refresh.
    passes = QUEST_REFRESH_ASK_SECONDS // 30 - 1
    next_refresh_at = discovery.passes(search, passes, next_refresh_at, interval)
    assert search.clock.now - asked_at == QUEST_REFRESH_ASK_SECONDS
    assert discovery.id_lookups == [TOONIVERSAL]
    next_refresh_at = discovery.passes(search, 1, next_refresh_at, interval)
    assert discovery.id_lookups == [TOONIVERSAL, TOONIVERSAL]
    assert discovery.tracked() == [TOONIVERSAL]

    discovery.passes(
        search, 4 * QUEST_REFRESH_ASK_SECONDS // 30, next_refresh_at, interval
    )
    assert discovery.id_lookups == [TOONIVERSAL, TOONIVERSAL]


def test_a_failed_live_channel_lookup_has_the_participant_asked_for_again(
    monkeypatch, caplog
):
    # Category refreshes off (interval 0). The search finds tooniversal and
    # asks for a refresh; in it, the live-channel lookup for Fallout 76 (the
    # real one, down to Helix) fails once: the refresh goes on with no
    # channel added. tooniversal is still not tracked, so the search asks
    # again QUEST_REFRESH_ASK_SECONDS after its first ask, and that refresh
    # adds it.
    search, discovery = world_pets_discovery(monkeypatch, real_lookup=True)
    discovery.startup()

    asked_at = search.clock.now
    next_refresh_at = discovery.main_loop_pass(None, 0)
    assert discovery.refreshes == 0
    discovery.helix_failures = 1
    with caplog.at_level(logging.WARNING):
        next_refresh_at = discovery.passes(search, 1, next_refresh_at, 0)
    assert discovery.refreshes == 1
    assert discovery.helix_requests == ["search/categories"]
    assert "Unable to look up live channels for category 'fallout-76'" in caplog.text
    assert discovery.tracked() == [] and discovery.id_lookups == []
    assert next_refresh_at is None

    passes = QUEST_REFRESH_ASK_SECONDS // 30 - 1
    next_refresh_at = discovery.passes(search, passes, next_refresh_at, 0)
    assert search.clock.now - asked_at == QUEST_REFRESH_ASK_SECONDS
    assert discovery.refreshes == 1
    next_refresh_at = discovery.passes(search, 1, next_refresh_at, 0)
    assert discovery.refreshes == 2
    assert discovery.tracked() == [TOONIVERSAL]
    assert discovery.miner.streamers[0].channel_id == TOONIVERSAL_ID
    assert next_refresh_at is None

    discovery.passes(search, 2 * QUEST_REFRESH_ASK_SECONDS // 30, None, 0)
    assert discovery.refreshes == 2


def test_a_participant_the_wildcard_pass_stood_down_for_is_asked_for_again(
    monkeypatch,
):
    # World Pets' game is not configured: wildcard_quests reaches it. The
    # configured category other-game has a Drop campaign and a live channel,
    # so the refresh the search asks for adds that one and the wildcard pass
    # stands down: tooniversal is not added. Other Game's campaign then
    # ends. tooniversal is still not tracked, so the search asks again
    # QUEST_REFRESH_ASK_SECONDS after its first ask; in that refresh the
    # preferred pass finds nothing, and the wildcard pass runs and adds it.
    # The ordinary refresh is six hours off throughout.
    search, discovery = world_pets_discovery(monkeypatch)
    search.twitch.configured_category_slugs = set()
    discovery.ids["pref-chan"] = "8100"
    discovery.configured = ["other-game"]
    discovery.preferred = {"other-game": ["pref-chan"]}
    discovery.miner.wildcard_quests = True
    interval = 6 * 60 * 60
    next_refresh_at = time.time() + interval
    discovery.startup()

    asked_at = search.clock.now
    next_refresh_at = discovery.main_loop_pass(next_refresh_at, interval)
    next_refresh_at = discovery.passes(search, 1, next_refresh_at, interval)
    assert discovery.refreshes == 1
    assert discovery.tracked() == ["pref-chan"]

    discovery.preferred = {}
    passes = QUEST_REFRESH_ASK_SECONDS // 30 - 1
    next_refresh_at = discovery.passes(search, passes, next_refresh_at, interval)
    assert search.clock.now - asked_at == QUEST_REFRESH_ASK_SECONDS
    assert discovery.refreshes == 1
    next_refresh_at = discovery.passes(search, 1, next_refresh_at, interval)
    assert discovery.refreshes == 2
    assert discovery.tracked() == [TOONIVERSAL]
    assert discovery.miner.streamers[0].from_wildcard_category is True


def test_a_tracked_participant_asks_for_no_refresh(monkeypatch):
    # tooniversal, the channel taking part in World Pets, is tracked already
    # (configured, say). Over an hour of passes, the search reads its tray
    # again whenever its listing goes stale, and never asks for a refresh.
    search, discovery = world_pets_discovery(monkeypatch)
    discovery.miner.streamers = [SimpleNamespace(username="Tooniversal")]
    interval = 6 * 60 * 60
    next_refresh_at = time.time() + interval
    discovery.startup()

    reads = []
    for _ in range(120):
        search.calls.clear()
        next_refresh_at = discovery.passes(search, 1, next_refresh_at, interval)
        reads += search.calls
    assert reads.count(TOONIVERSAL_ID) > 1
    assert discovery.refreshes == 0
    assert discovery.id_lookups == []


def test_an_untracked_participant_asks_at_most_every_ten_minutes(monkeypatch):
    # Category refreshes off. GetIDFromLogin fails for tooniversal every
    # time, so no refresh adds it: over 40 minutes of passes 30 seconds
    # apart, the search asks once every QUEST_REFRESH_ASK_SECONDS, each ask
    # making one refresh.
    search, discovery = world_pets_discovery(monkeypatch)
    discovery.id_failures = 10**6
    discovery.startup()

    refreshed_at = []
    next_refresh_at = None
    for _ in range(4 * QUEST_REFRESH_ASK_SECONDS // 30):
        refreshes = discovery.refreshes
        next_refresh_at = discovery.passes(search, 1, next_refresh_at, 0)
        if discovery.refreshes > refreshes:
            refreshed_at.append(search.clock.now)
    assert discovery.tracked() == []
    assert len(refreshed_at) == 4
    assert all(
        later - earlier == QUEST_REFRESH_ASK_SECONDS
        for earlier, later in zip(refreshed_at, refreshed_at[1:])
    )


class DirectoryAndHelix:
    """Twitch's game-tied quest search over the real Drops directory loader
    and the real Helix live lookup: pages are the directory's pages for
    Fallout 76 ([(channel ID, login)], or an exception the request raises),
    each but the last saying a next page follows (all of them with
    has_more); streams answers a Helix live lookup's params with its
    streams, or raises. tooniversal's tray listed World Pets just now."""

    def __init__(self, monkeypatch, pages, streams, has_more=False):
        self.calls = []
        self.directory_requests = []
        self.lookups = []
        twitch, clock = game_tied_twitch(
            {TOONIVERSAL_ID: [world_pets_tray("IN_PROGRESS", 20)]}, calls=self.calls
        )
        self.twitch, self.clock = twitch, clock
        store_world_pets(twitch)
        twitch.quest_search = QuestSearch(clock=clock)
        twitch.configured_category_slugs = {"fallout-76"}
        twitch.user_agent = "test-agent"
        twitch.twitch_login.get_auth_token = lambda: "token"
        twitch._Twitch__get_campaigns_from_channel_id(TOONIVERSAL_ID, login=TOONIVERSAL)
        assert listed(twitch, TOONIVERSAL_ID)

        def post(operation_name, payload):
            assert operation_name == "DirectoryPage_Game"
            cursor = payload["variables"].get("cursor")
            index = 0 if cursor is None else int(cursor.split("-")[0][1:]) + 1
            self.directory_requests.append(index)
            page = pages[index]
            if isinstance(page, BaseException):
                raise page
            has_next = has_more or index < len(pages) - 1
            return {
                "data": {
                    "game": {
                        "id": "506246",
                        "streams": {
                            "edges": [
                                {
                                    "cursor": f"p{index}-{position}",
                                    "node": {
                                        "broadcaster": {
                                            "id": channel_id,
                                            "login": login,
                                        }
                                    },
                                }
                                for position, (channel_id, login) in enumerate(page)
                            ],
                            "pageInfo": {"hasNextPage": has_next},
                        },
                    }
                }
            }

        twitch.gql.post_gql_request_raw = post

        class Reply:
            def __init__(self, body):
                self.body = body

            def raise_for_status(self):
                pass

            def json(self):
                return self.body

        def helix_get(url, params=None, headers=None, timeout=None):
            assert url == "https://api.twitch.tv/helix/streams"
            self.lookups.append(params)
            return Reply({"data": streams(params)})

        monkeypatch.setattr(twitch_module.HttpSession, "get", helix_get)
        clock.now += 60
        self.calls.clear()

    def participants(self):
        return self.twitch._Twitch__quest_participant_logins(
            WORLD_PETS_ID, FALLOUT_76_CATEGORY
        )


def tooniversal_streams(game_id):
    def streams(params):
        assert params["user_login"] == [TOONIVERSAL]
        if game_id is None:
            return []
        return [{"user_login": TOONIVERSAL, "game_id": game_id}]

    return streams


PAGE_TWO_FAILS = [
    channels(3),
    RetryError("DirectoryPage_Game", []),
]


@pytest.mark.parametrize(
    "game_id, live", [("506246", True), ("999", False), (None, False)]
)
def test_a_participant_a_partial_directory_left_out_is_looked_up_live(
    monkeypatch, game_id, live
):
    # The directory's second page fails: the loader returns the first
    # page's channels, which do not include tooniversal. Its fresh listing
    # is not taken as offline: one Helix lookup says whether it is live in
    # Fallout 76 (else offline, or in another game), before any tray read.
    world = DirectoryAndHelix(monkeypatch, PAGE_TWO_FAILS, tooniversal_streams(game_id))

    world.twitch.run_game_tied_quest_search()

    assert world.directory_requests == [0, 1]
    assert len(world.lookups) == 1
    assert listed(world.twitch, TOONIVERSAL_ID)
    assert world.participants() == ([TOONIVERSAL] if live else [])
    assert world.twitch.take_opened_watch_reward_start() is live
    if live:
        assert world.calls == []
        # Not looked up again for the same directory.
        world.clock.now += 30
        world.twitch.run_game_tied_quest_search()
        assert len(world.lookups) == 1
        assert world.participants() == [TOONIVERSAL]


@pytest.mark.parametrize("game_id, absent", [("506246", True), ("999", False)])
def test_a_left_out_participant_is_recorded_absent_only_in_the_game_it_streams(
    monkeypatch, game_id, absent
):
    # tooniversal's listing of World Pets has gone stale, and the partial
    # directory leaves it out: the run's live lookup finds it streaming
    # game_id, and its tray, read next, leaves World Pets out. That is an
    # absence only when the lookup found it in Fallout 76, World Pets' game.
    world = DirectoryAndHelix(monkeypatch, PAGE_TWO_FAILS, tooniversal_streams(game_id))
    participation = world.twitch.quest_participation
    world.twitch.gql.get_channel_drop_campaigns_progress = tray_gql(
        participation, {TOONIVERSAL_ID: []}, world.calls
    ).get_channel_drop_campaigns_progress
    world.clock.now += QUEST_TRAY_LISTED_FRESH_SECONDS

    world.twitch.run_game_tied_quest_search()

    assert len(world.lookups) == 1
    assert world.calls[0] == TOONIVERSAL_ID
    assert participation.state(TOONIVERSAL_ID, WORLD_PETS_ID) == (
        TRAY_ABSENT if absent else TRAY_LISTED_STALE
    )


def test_a_participant_past_the_directory_paging_cap_is_looked_up_live(monkeypatch):
    # Every page says another follows: the loader stops at its page cap,
    # tooniversal not among the channels it got.
    pages = [
        channels(3, f"page{index}", 6000 + 100 * index)
        for index in range(twitch_module.DROPS_DIRECTORY_MAX_PAGES)
    ]
    world = DirectoryAndHelix(
        monkeypatch, pages, tooniversal_streams("506246"), has_more=True
    )

    world.twitch.run_game_tied_quest_search()

    assert world.directory_requests == list(range(len(pages)))
    assert len(world.lookups) == 1
    assert world.participants() == [TOONIVERSAL]
    assert world.calls == []


@pytest.mark.parametrize(
    "pages", [PAGE_TWO_FAILS, [channels(3)]], ids=["partial", "whole"]
)
def test_a_failed_live_lookup_leaves_a_left_out_participant_live(monkeypatch, pages):
    # The directory leaves tooniversal out (its second page fails, or it is
    # whole), and the Helix lookup fails: nothing says tooniversal is
    # offline, so its fresh listing is taken at its word, and the quest is
    # served again in ten minutes, when it is looked up again.
    def streams(params):
        raise requests.exceptions.ConnectionError("helix down")

    world = DirectoryAndHelix(monkeypatch, pages, streams)

    world.twitch.run_game_tied_quest_search()

    assert len(world.lookups) == 1
    assert world.participants() == [TOONIVERSAL]
    search = world.twitch.quest_search
    assert search.waiting(WORLD_PETS_ID, world.clock.now + QUEST_TRAY_RETRY_SECONDS - 1)
    assert not search.waiting(WORLD_PETS_ID, world.clock.now + QUEST_TRAY_RETRY_SECONDS)


@pytest.mark.parametrize(
    "game_id, live", [("506246", True), ("999", False), (None, False)]
)
def test_a_participant_a_whole_directory_left_out_is_looked_up_live(
    monkeypatch, game_id, live
):
    # This test used to be test_a_participant_a_whole_directory_left_out_
    # is_offline, which pinned the old rule: absent from a directory the
    # loader got whole, a participant was offline, with no live lookup.
    # That rule was wrong: the directory lists only Drops-tagged channels,
    # and a quest needs no tag, so tooniversal can be live in Fallout 76
    # with its tray listing World Pets and no tag on its broadcast.
    #
    # One page, the last, without tooniversal: one Helix lookup says
    # whether it is live in Fallout 76 (else offline, or in another game).
    world = DirectoryAndHelix(monkeypatch, [channels(3)], tooniversal_streams(game_id))

    world.twitch.run_game_tied_quest_search()

    assert world.directory_requests == [0]
    assert len(world.lookups) == 1
    assert world.participants() == ([TOONIVERSAL] if live else [])
    assert world.twitch.take_opened_watch_reward_start() is live
    if live:
        # Live without the tag: no tray read needed, and not looked up
        # again for the same directory.
        assert world.calls == []
        world.clock.now += 30
        world.twitch.run_game_tied_quest_search()
        assert len(world.lookups) == 1
        assert world.participants() == [TOONIVERSAL]


def test_a_participant_the_directory_names_is_not_looked_up_live(monkeypatch):
    # Only presence in the directory skips the lookup.
    world = DirectoryAndHelix(
        monkeypatch,
        [[(TOONIVERSAL_ID, TOONIVERSAL)] + channels(2)],
        tooniversal_streams(None),
    )

    world.twitch.run_game_tied_quest_search()

    assert world.lookups == []
    assert world.participants() == [TOONIVERSAL]


def test_the_search_does_nothing_once_the_miner_stops(monkeypatch):
    calls = []
    twitch, clock = game_tied_twitch(calls=calls)
    store_world_pets(twitch)
    search = Search(monkeypatch, twitch, clock, calls, {"506246": channels(8)})
    miner = search_miner(twitch)
    step = miner._TwitchChannelPointsMiner__search_game_tied_quests

    twitch.running = False
    assert search.run() == [] and search.loads == []
    twitch.running = True
    miner.running = False
    step(True, [])
    assert calls == [] and search.loads == []
    # Nor with category Drops off: no campaign is evaluated then.
    miner.running = True
    step(False, [])
    assert calls == [] and search.loads == []
    step(True, [])
    assert len(calls) == QUEST_TRAY_READS_PER_REFRESH


def test_the_evaluation_reads_no_tray_and_logs_a_quest_with_no_channel_once(
    monkeypatch, caplog
):
    # World Pets' progress was read an hour ago: a sitewide quest's would
    # be read again from its category's channels (channel 1). A game-tied
    # quest's is read only by the search, from the channels taking part.
    calls = []
    twitch, _ = game_tied_twitch({"1": [dog_badge_tray()]}, calls=calls)
    details = store_world_pets(twitch)["_watch_reward"]
    details["categories_checked_at"] = details["read_at"]
    details["read_at"] -= 3600
    fallout_directory(monkeypatch, [("1", "top-channel")])

    def evaluate():
        with caplog.at_level(logging.INFO, logger=twitch_module.__name__):
            return reward_tests.evaluation_entries(
                monkeypatch,
                twitch,
                [world_pets_listing()],
                requested=("fallout-76",),
                channels=("1",),
            )

    for _ in range(2):
        (deadlines, _), entries = evaluate()
        assert calls == []
        assert deadlines == {}
        assert "fallout-76" not in twitch.active_drop_campaigns
        assert [entry.get("skip_reason") for entry in entries] == [
            "no_participating_channel"
        ]
    # Logged once per change.
    assert caplog.text.count("no live channel found takes part") == 1


@pytest.mark.parametrize(
    "listing, blacklist, reason",
    [
        ((), (), "(no Drops tray read lists it)"),
        (
            ("other-listing",),
            (),
            "(the channels whose Drops tray lists it are offline or not "
            "streaming Fallout 76)",
        ),
        (
            (TOONIVERSAL,),
            (TOONIVERSAL,),
            "(the channels whose Drops tray lists it are blacklisted)",
        ),
        (
            (TOONIVERSAL, "other-listing"),
            (TOONIVERSAL,),
            "(the channels whose Drops tray lists it are blacklisted, offline "
            "or not streaming Fallout 76)",
        ),
    ],
    ids=["no listing", "offline", "blacklisted", "both"],
)
def test_the_no_channel_log_says_why(monkeypatch, caplog, listing, blacklist, reason):
    # The channels whose tray freshly lists World Pets (listing) are all
    # left out of what the evaluation publishes: tooniversal is live in
    # Fallout 76 (its directory names it) but blacklisted when it is in
    # blacklist; other-listing went offline (the live lookup found no
    # stream). The log names the reason, and never says no tray lists the
    # quest when one does.
    twitch, clock = game_tied_twitch()
    store_world_pets(twitch)
    fallout_directory(monkeypatch, [("1", "top-channel")])
    ids = {TOONIVERSAL: TOONIVERSAL_ID, "other-listing": "7001"}
    for login in listing:
        twitch.quest_participation.record_tray(
            ids[login], login, [WORLD_PETS_ID], 1, absent_game_id=FALLOUT_76_ID
        )
    search = twitch.quest_search = QuestSearch(clock=clock)
    search.note_directory(
        FALLOUT_76_ID, clock.now, [(TOONIVERSAL_ID, TOONIVERSAL)], complete=True
    )
    search.note_live_checks(FALLOUT_76_ID, clock.now, {"other-listing": False})
    twitch.quest_search_excluded_logins = frozenset(blacklist)

    with caplog.at_level(logging.INFO, logger=twitch_module.__name__):
        (deadlines, _), entries = reward_tests.evaluation_entries(
            monkeypatch,
            twitch,
            [world_pets_listing()],
            requested=("fallout-76",),
            channels=("1",),
        )

    assert deadlines == {}
    assert [entry.get("skip_reason") for entry in entries] == [
        "no_participating_channel"
    ]
    messages = [
        record.getMessage()
        for record in caplog.records
        if "no live channel found takes part" in record.getMessage()
    ]
    assert len(messages) == 1
    assert messages[0].endswith(f"{reason}; not watching for it until one does")


def test_a_known_participant_past_the_directory_candidates_is_read_first(
    monkeypatch,
):
    # channel-35, the 36th of the directory's channels (past the first
    # QUEST_TRAY_DIRECTORY_CANDIDATES), listed World Pets ten minutes ago:
    # it is read first, and still takes part.
    calls = []
    directory = channels(40)
    trays = {directory[35][0]: [world_pets_tray("IN_PROGRESS", 20)]}
    twitch, clock = game_tied_twitch(trays, calls=calls)
    store_world_pets(twitch)
    twitch.quest_participation.record_tray(
        directory[35][0], directory[35][1], [WORLD_PETS_ID], 1
    )
    clock.now += 600
    search = Search(monkeypatch, twitch, clock, calls, {"506246": directory})

    assert search.run() == [directory[35][0]]
    assert listed(twitch, directory[35][0])


def test_a_quest_turned_sitewide_is_still_a_quest_in_a_tray_naming_its_game():
    # World Pets was tied to Fallout 76; the newest listing says it is
    # sitewide, while tooniversal's tray still names the game. The tray
    # still converts it as a quest, its progress kept, not as a Drop
    # campaign of Fallout 76.
    twitch, _ = game_tied_twitch({TOONIVERSAL_ID: [world_pets_tray("IN_PROGRESS", 30)]})
    participation = twitch.quest_participation
    twitch._Twitch__note_listings(
        [
            (
                next(twitch_module._WATCH_REWARD_REQUEST_ORDER),
                [world_pets_listing(isSitewide=True, game=None)],
            )
        ]
    )
    assert participation.sitewide(WORLD_PETS_ID) is True

    quest = campaign_from_channel_progress(
        world_pets_tray("IN_PROGRESS", 30), game_tied_quests=participation
    )
    assert is_watch_reward_campaign(quest) and not is_game_tied_campaign(quest)
    campaigns, _, answered = twitch._Twitch__get_campaigns_from_channel_id(
        TOONIVERSAL_ID, login=TOONIVERSAL
    )
    assert answered is True
    assert [campaign["id"] for campaign in campaigns] == [WORLD_PETS_ID]
    stored = twitch.watch_reward_campaigns[WORLD_PETS_ID]
    assert not is_game_tied_campaign(stored)
    assert stored["timeBasedDrops"][0]["self"]["currentMinutesWatched"] == 30


def test_a_failing_search_run_does_not_end_the_main_loop_pass(monkeypatch, caplog):
    # The step shares the pass with the scheduled category refresh: a run
    # that raises is logged and left to the next pass.
    twitch, _ = game_tied_twitch()

    def broken(self, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(Twitch, "run_game_tied_quest_search", broken)
    miner = search_miner(twitch)

    with caplog.at_level(logging.ERROR):
        miner._TwitchChannelPointsMiner__search_game_tied_quests(True, [])

    assert "Error in the search for channels taking part" in caplog.text


# --- Fourth cold review follow-ups ---


def selector_campaign(campaign_id):
    """A campaign of a Stream as the selector reads it, open to every
    channel, earned whole."""
    return SimpleNamespace(
        id=campaign_id,
        name=campaign_id,
        channels=[],
        drops=[],
        reward_categories=None,
        has_watchable_drops=lambda: True,
        watchable_drops=lambda: [],
    )


def test_a_nonparticipant_does_not_replace_the_participant_for_a_game_tied_quest():
    # configured-a, a configured channel, offered World Pets and the Drop
    # campaign other-drop; its stream objects still hold both. Its tray read
    # since left World Pets out. tooniversal, discovered for Fallout 76,
    # still lists it and holds the one watch slot (Categories ranked
    # first). configured-a earns other-drop, so it is a Drops stream, but it
    # does not earn World Pets: it must not replace tooniversal as earning
    # the same rewards, and is evicted from the Drops slot.
    twitch, _ = game_tied_twitch()
    store_world_pets(twitch)
    twitch._Twitch__cache_drop_inventory_progress({})
    assert "fallout-76" in twitch.drop_inventory_progress
    twitch.category_campaign_deadlines = {}
    twitch.drop_watch_health = {}
    twitch.drop_slot_covering_streamer = None
    participation = twitch.quest_participation
    participation.record_tray("4242", "configured-a", [WORLD_PETS_ID], 1)
    participation.record_tray(
        TOONIVERSAL_ID, TOONIVERSAL, [WORLD_PETS_ID], 1, absent_game_id=FALLOUT_76_ID
    )
    participation.record_tray(
        "4242", "configured-a", [], 2, absent_game_id=FALLOUT_76_ID
    )
    twitch.category_campaign_eligibility = {("fallout-76", TOONIVERSAL): (1, 1)}

    configured = _watch_streamer(
        "configured-a", drops_eligible=True, explicitly_configured=True
    )
    discovered = _watch_streamer(TOONIVERSAL, from_category=True, drops_eligible=True)
    for streamer, channel_id, campaign_ids in (
        (configured, "4242", [WORLD_PETS_ID, "other-drop"]),
        (discovered, TOONIVERSAL_ID, [WORLD_PETS_ID]),
    ):
        streamer.channel_id = channel_id
        streamer.stream.game_name = lambda: "Fallout 76"
        streamer.stream.game = {"id": FALLOUT_76_ID, "displayName": "Fallout 76"}
        streamer.stream.campaigns = [selector_campaign(c) for c in campaign_ids]
        streamer.stream.campaigns_ids = list(campaign_ids)
        streamer.stream.campaigns_ids_game_slug = "fallout-76"
        streamer.stream.channel_campaign_ids = list(campaign_ids)
        streamer.stream.broadcast_id = f"broadcast-{channel_id}"
    assert twitch._Twitch__drops_condition(configured) is True
    assert twitch._Twitch__drops_condition(discovered) is True

    selection = twitch._select_minute_watched_streamers(
        [discovered, configured],
        [Priority.DROPS],
        Twitch._MinuteWatchedLoopState(
            [StreamerSource.CATEGORIES, StreamerSource.STREAMERS]
        ),
        streams_watched=1,
        drop_progress_stall_minutes=10,
        drop_pick_stickiness_minutes=0,
        watch_streak_max_minutes=30,
    )

    assert list(selection.streamers_watching) == [0]
    assert twitch.drop_slot_covering_streamer is None
    assert twitch.drops_slot_streamers == {TOONIVERSAL}


FALLOUT_DROP = {
    "id": "fallout-drop",
    "name": "Fallout Drop",
    "all_channels": True,
    "channels": [],
    "endAt": END_AT,
}


def test_an_untagged_participant_is_found_tracked_and_watched(monkeypatch):
    # Fallout 76 runs the Drop campaign fallout-drop, open to every channel,
    # beside World Pets. tooniversal's tray lists World Pets, and it is live
    # in Fallout 76 without the Drops tag: the Drops-enabled directory,
    # loaded whole, leaves it out. The search's live lookup finds it live,
    # and the refresh it asks for (the real live-channel lookup, down to
    # Helix) adds it although the directory does not list it: a quest needs
    # no tag. The minute watcher then watches it for Drops.
    search, discovery = world_pets_discovery(monkeypatch, real_lookup=True)
    directories_without_tooniversal = channels(3)
    # The directory's channels are live in Fallout 76 too, with the tag, and
    # Helix lists them (only them: the lookup by login finds tooniversal).
    discovery.ids.update(
        {login: channel_id for channel_id, login in directories_without_tooniversal}
    )
    by_login = discovery.helix_get

    def helix_get(url, params=None, headers=None, timeout=None):
        if url.endswith("/helix/streams") and "game_id" in (params or {}):
            discovery.helix_requests.append("streams?game_id")
            body = {
                "data": [
                    {
                        "user_login": login,
                        "user_id": channel_id,
                        "game_id": FALLOUT_76_ID,
                        "viewer_count": 100,
                    }
                    for channel_id, login in directories_without_tooniversal
                ]
            }
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: body)
        return by_login(url, params, headers, timeout)

    monkeypatch.setattr(twitch_module.HttpSession, "get", helix_get)

    def drops_directory(_, game_slug, game_id=None, channels=None):
        if channels is not None:
            channels.extend(directories_without_tooniversal)
        return {login for _, login in directories_without_tooniversal}, True

    monkeypatch.setattr(Twitch, "_Twitch__get_drops_enabled_directory", drops_directory)
    evaluated = Twitch.filter_categories_with_active_drops

    def with_fallout_drop(self, categories, *args, **kwargs):
        found = evaluated(self, categories, *args, **kwargs)
        if "fallout-76" in categories:
            self.active_drop_campaigns.setdefault("fallout-76", []).append(
                dict(FALLOUT_DROP)
            )
            if "fallout-76" not in found:
                found.append("fallout-76")
        return found

    monkeypatch.setattr(
        Twitch, "filter_categories_with_active_drops", with_fallout_drop
    )
    twitch = discovery.miner.twitch
    discovery.startup()
    # tooniversal's tray, read before (when it was tracked, say).
    twitch._Twitch__get_campaigns_from_channel_id(TOONIVERSAL_ID, login=TOONIVERSAL)
    assert listed(twitch, TOONIVERSAL_ID)

    next_refresh_at = discovery.main_loop_pass(None, 0)
    assert twitch._Twitch__quest_participant_logins(
        WORLD_PETS_ID, FALLOUT_76_CATEGORY
    ) == [TOONIVERSAL]
    discovery.passes(search, 1, next_refresh_at, 0)

    assert discovery.refreshes == 1
    # Allow-listed first, then the tagged channels found for fallout-drop.
    assert discovery.tracked() == [TOONIVERSAL] + [
        login for _, login in directories_without_tooniversal
    ]
    streamer = discovery.miner.streamers[0]
    # What the channel check of a channel live in Fallout 76 sets.
    streamer.stream.game = {
        "id": FALLOUT_76_ID,
        "name": "Fallout 76",
        "displayName": "Fallout 76",
    }
    twitch.category_campaign_deadlines = {}
    twitch.drop_watch_health = {}
    twitch.drop_slot_covering_streamer = None
    selection = twitch._select_minute_watched_streamers(
        [streamer],
        [Priority.DROPS],
        Twitch._MinuteWatchedLoopState(),
        streams_watched=1,
        drop_progress_stall_minutes=0,
        drop_pick_stickiness_minutes=0,
        watch_streak_max_minutes=30,
    )
    assert list(selection.streamers_watching) == [0] and selection.is_drop_stream(0)
    assert twitch.drops_slot_streamers == {TOONIVERSAL}


# --- A quest only campaign sync's listing named (review 6431911153) ---


def campaign_sync_lists(twitch, *listings):
    """Campaign sync's account-wide listing (the dashboard's, or the quest
    listing), requested now (see __note_listings)."""
    order = next(twitch_module._WATCH_REWARD_REQUEST_ORDER)
    twitch._Twitch__note_listings([(order, list(listings))])


def test_a_quest_only_campaign_sync_listed_asks_one_refresh_with_refreshes_off(
    monkeypatch,
):
    # category_refresh_interval_hours=0, and World Pets opens while the
    # miner runs: campaign sync's listing ties it to Fallout 76, and no
    # category evaluation has stored it. The pass's search reads nothing for
    # it (no record to serve) and asks for the one-time refresh, which the
    # next pass makes: its evaluation stores World Pets, and the search after
    # it in that pass serves the quest, loading the directory and finding
    # tooniversal. That ask was the quest's ask: tooniversal is asked for
    # only QUEST_REFRESH_ASK_SECONDS after it, and then added.
    search, discovery = world_pets_discovery(monkeypatch)
    twitch = discovery.miner.twitch
    campaign_sync_lists(twitch, world_pets_listing())
    assert twitch.quest_participation.game_tied(WORLD_PETS_ID) == FALLOUT_76_CATEGORY
    assert WORLD_PETS_ID not in twitch.watch_reward_campaigns

    assert discovery.main_loop_pass(None, 0) is None
    assert search.calls == [] and search.loads == []
    assert discovery.refreshes == 0
    due = discovery.miner._TwitchChannelPointsMiner__refresh_for_opened_reward_window(
        None
    )
    assert due is not None and due <= time.time()
    assert twitch.take_quest_search_refresh() is False

    search.advance(30)
    assert discovery.main_loop_pass(due, 0) is None
    assert discovery.refreshes == 1
    assert is_game_tied_campaign(twitch.watch_reward_campaigns[WORLD_PETS_ID])
    assert search.loads == ["506246"] and search.calls == [TOONIVERSAL_ID]
    assert discovery.tracked() == []

    # 30 seconds after the ask now; the last of these passes is 30 seconds
    # short of QUEST_REFRESH_ASK_SECONDS after it.
    passes = QUEST_REFRESH_ASK_SECONDS // 30 - 2
    next_refresh_at = discovery.passes(search, passes, None, 0)
    assert discovery.refreshes == 1 and discovery.tracked() == []
    discovery.passes(search, 2, next_refresh_at, 0)
    assert discovery.refreshes == 2 and discovery.tracked() == [TOONIVERSAL]


def unstored_world_pets(monkeypatch, configured=("fallout-76",), listing=None):
    """World Pets, named game-tied only by campaign sync's listing (listing,
    or World Pets'), under a search covering configured; tooniversal, the
    one channel of Fallout 76's directory, lists it."""
    calls = []
    twitch, clock = game_tied_twitch(
        {TOONIVERSAL_ID: [world_pets_tray("IN_PROGRESS", 20)]}, calls=calls
    )
    forget_every_quest(twitch)
    search = Search(
        monkeypatch,
        twitch,
        clock,
        calls,
        {"506246": [(TOONIVERSAL_ID, TOONIVERSAL)]},
        configured,
    )
    campaign_sync_lists(twitch, listing or world_pets_listing())
    return twitch, search


def test_a_quest_not_stored_yet_asks_at_most_every_ten_minutes(monkeypatch, caplog):
    # Each run reads anew whether World Pets is stored: until an evaluation
    # stores it, the search asks for a refresh once every
    # QUEST_REFRESH_ASK_SECONDS (an evaluation that still leaves it out
    # doesn't make it ask sooner), and reads no directory or tray for it.
    twitch, search = unstored_world_pets(monkeypatch)
    twitch.log_drop_checks = True

    with caplog.at_level(logging.DEBUG):
        assert search.run() == []
    assert search.refresh_asked() is True
    assert twitch.take_quest_search_refresh() is True
    assert f"quest {WORLD_PETS_ID} is listed but no category" in caplog.text

    for _ in range(QUEST_REFRESH_ASK_SECONDS // 60 - 1):
        search.advance(60)
        assert search.run() == [] and search.loads == []
        assert search.refresh_asked() is False
        assert twitch.take_quest_search_refresh() is False

    search.advance(60)
    assert search.run() == [] and search.loads == []
    assert search.refresh_asked() is True
    assert twitch.take_quest_search_refresh() is True


def test_a_quest_stored_after_its_ask_keeps_that_ask(monkeypatch):
    # World Pets asks while not stored. Stored a minute later, it is served:
    # its directory is loaded and tooniversal's tray read, which lists it,
    # live and untracked. That asks for no refresh until
    # QUEST_REFRESH_ASK_SECONDS after the first ask.
    twitch, search = unstored_world_pets(monkeypatch)
    assert search.run() == []
    assert search.refresh_asked() is True

    search.advance(60)
    store_world_pets(twitch)
    assert search.run() == [TOONIVERSAL_ID] and search.loads == ["506246"]
    assert listed(twitch, TOONIVERSAL_ID)
    assert search.refresh_asked() is False

    search.advance(QUEST_REFRESH_ASK_SECONDS - 61)
    search.run()
    assert search.refresh_asked() is False
    search.advance(1)
    search.run()
    assert search.refresh_asked() is True


@pytest.mark.parametrize(
    ("configured", "wildcard", "asked"),
    [
        # Not a configured category, and no wildcard pass.
        ((), False, False),
        (("other-game",), False, False),
        # The wildcard pass covers every category.
        ((), True, True),
    ],
)
def test_a_quest_not_stored_yet_asks_only_in_a_category_covered(
    monkeypatch, configured, wildcard, asked
):
    twitch, search = unstored_world_pets(monkeypatch, configured)

    assert search.run(any_category=wildcard) == [] and search.loads == []
    assert search.refresh_asked() is asked
    assert twitch.take_quest_search_refresh() is asked


def test_a_subscription_only_listing_asks_for_no_refresh(monkeypatch):
    # The Dog Badge asks for subscriptions alone (minuteWatchedGoal 0), so
    # its listing ties nothing to the game.
    twitch, search = unstored_world_pets(monkeypatch, listing=sub_only_listing())

    assert twitch.quest_participation.game_tied(SUB_ONLY_ID) is None
    assert search.run() == [] and search.loads == []
    assert search.refresh_asked() is False
    assert twitch.take_quest_search_refresh() is False


def test_a_newer_subscription_only_word_stops_bootstrap_refreshes(monkeypatch):
    twitch, search = unstored_world_pets(monkeypatch)
    no_watch = world_pets_listing(
        unlockRequirements={"subsGoal": 1, "minuteWatchedGoal": 0}
    )
    campaign_sync_lists(twitch, no_watch)

    assert search.run() == [] and search.loads == []
    assert search.refresh_asked() is False
    assert twitch.take_quest_search_refresh() is False
    search.advance(QUEST_REFRESH_ASK_SECONDS)
    search.run()
    assert search.refresh_asked() is False

    # Restoring watch time makes the registry-only quest ask again.
    campaign_sync_lists(twitch, world_pets_listing())
    search.run()
    assert search.refresh_asked() is True


@pytest.mark.parametrize("batched", [False, True])
@pytest.mark.parametrize("watching", [False, True])
def test_bootstrap_requirements_follow_send_order(monkeypatch, batched, watching):
    twitch, search = unstored_world_pets(monkeypatch)
    no_watch = world_pets_listing(
        unlockRequirements={"subsGoal": 1, "minuteWatchedGoal": 0}
    )
    older = no_watch if watching else world_pets_listing()
    newer = world_pets_listing() if watching else no_watch
    order = next(twitch_module._WATCH_REWARD_REQUEST_ORDER)
    newer_order = next(twitch_module._WATCH_REWARD_REQUEST_ORDER)
    if batched:
        twitch._Twitch__note_listings([(order, [older]), (newer_order, [newer])])
    else:
        twitch._Twitch__note_listings([(newer_order, [newer])])
        twitch._Twitch__note_listings([(order, [older])])

    # A newer listing with no explicit watch goal doesn't undo the answer.
    for missing in (None, {}, {"subsGoal": 1}):
        campaign_sync_lists(twitch, world_pets_listing(unlockRequirements=missing))
    assert search.run() == [] and search.loads == []
    assert search.refresh_asked() is watching
    assert twitch.take_quest_search_refresh() is watching


def test_bootstrap_requirements_work_without_a_sitewide_word(monkeypatch):
    twitch, search = unstored_world_pets(monkeypatch)
    campaign_sync_lists(
        twitch,
        world_pets_listing(
            isSitewide=None,
            unlockRequirements={"subsGoal": 1, "minuteWatchedGoal": 0},
        ),
    )
    search.run()
    assert search.refresh_asked() is False
    campaign_sync_lists(twitch, world_pets_listing(isSitewide=None))
    search.run()
    assert search.refresh_asked() is True


def test_bootstrap_requirements_are_pruned_with_the_quest_word():
    participation = registry()
    participation.note_game_tied(WORLD_PETS_ID, FALLOUT_76, order=1, ends_at=100)
    participation.note_watch_time(WORLD_PETS_ID, False, 2, ends_at=100)
    assert WORLD_PETS_ID not in participation.listed_game_tied()
    participation.forget_ended(100 + QUEST_WORD_GRACE_SECONDS + 1)
    # The old negative must not survive when this ID is learned anew.
    participation.note_game_tied(WORLD_PETS_ID, FALLOUT_76, order=3, ends_at=200000)
    assert WORLD_PETS_ID in participation.listed_game_tied()


def test_an_ended_or_closed_quest_not_stored_yet_asks_for_no_refresh(monkeypatch):
    # The listing gave World Pets an end a minute off; two minutes on, it
    # asks nothing. Listed open again with a later end, it asks; a newer
    # listing then names it closed, and it asks nothing more.
    ends = twitch_module.utc_now() + timedelta(minutes=1)
    twitch, search = unstored_world_pets(
        monkeypatch,
        listing=world_pets_listing(endsAt=ends.strftime("%Y-%m-%dT%H:%M:%SZ")),
    )
    later = ends + timedelta(minutes=1)
    monkeypatch.setattr(twitch_module, "utc_now", lambda: later)
    assert search.run() == []
    assert search.refresh_asked() is False

    campaign_sync_lists(twitch, world_pets_listing())
    search.run()
    assert search.refresh_asked() is True

    search.advance(QUEST_REFRESH_ASK_SECONDS)
    campaign_sync_lists(twitch, world_pets_listing(endsAt=START_AT))
    assert twitch._Twitch__quest_named_closed(WORLD_PETS_ID)
    search.run()
    assert search.refresh_asked() is False


# --- Tray reads that know the channel's login (review 6431911153) ---


def fallout_lookup(monkeypatch, trays, live, directory, complete=True, campaigns=()):
    """game_tied_twitch over trays, whose category lookups see Fallout 76:
    Helix finds it by name, and live maps each live login to its channel ID,
    every one streaming Fallout 76 (found by login, or in the category's
    stream list). Every DirectoryPage_Game page (Drops-tagged or not) lists
    directory ([(channel ID, login as Twitch spells it)]), whole when
    complete. campaigns are Fallout 76's open campaigns."""
    twitch, clock = game_tied_twitch(trays)
    twitch.active_drop_campaigns = {"fallout-76": [dict(c) for c in campaigns]}
    twitch.twitchdrops_app_campaigns = {}
    twitch.twitchdrops_app_game_names = {}
    twitch.category_campaign_eligibility = {}
    twitch.game_directory_slugs = {FALLOUT_76_ID: "fallout-76"}

    def stream(login):
        return {
            "user_login": login,
            "user_id": live[login],
            "game_id": FALLOUT_76_ID,
            "viewer_count": 10,
        }

    def helix_get(self, endpoint, params):
        if endpoint == "search/categories":
            return {"data": [{"id": FALLOUT_76_ID, "name": "Fallout 76"}]}
        if "user_login" in params:
            logins = params["user_login"]
            logins = [logins] if isinstance(logins, str) else logins
            return {"data": [stream(login) for login in logins if login in live]}
        if "after" in params:
            return {"data": []}
        return {"data": [stream(login) for login in live]}

    def directory_page(operation, request):
        assert operation == "DirectoryPage_Game"
        edges = [
            {"node": {"broadcaster": {"id": channel_id, "login": login}}}
            for channel_id, login in directory
        ]
        streams = {"edges": edges, "pageInfo": {"hasNextPage": not complete}}
        return {"data": {"game": {"id": FALLOUT_76_ID, "streams": streams}}}

    twitch.gql.post_gql_request_raw = directory_page
    monkeypatch.setattr(Twitch, "_Twitch__helix_get", helix_get)
    monkeypatch.setattr(Twitch, "_Twitch__log_category", lambda *args, **kw: None)
    return twitch, clock


def untagged_participant(twitch, clock, channel_id, login):
    """Whether the search counts the channel as a live participant in World
    Pets, with the login its tray read recorded: Fallout 76's Drops-enabled
    directory, as the search loaded it, leaves the untagged channel out, and
    no live lookup said it is offline."""
    twitch.quest_search = QuestSearch(clock=clock)
    twitch.quest_search.note_directory(FALLOUT_76_ID, clock.now, [], True)
    assert twitch.quest_participation.listing_channels(WORLD_PETS_ID) == [
        (channel_id, login, True)
    ]
    return twitch._Twitch__live_participants(WORLD_PETS_ID, FALLOUT_76_CATEGORY) == [
        (channel_id, login)
    ]


def test_a_progress_read_records_a_participant_under_its_directory_login(
    monkeypatch,
):
    # A sitewide quest's progress read goes down its category's directory,
    # any channel with the Drops tag or without, and reads their trays.
    # Quest-Channel's tray lists World Pets: it is recorded under the login
    # the directory names (as logins are kept, lowercased), so the search
    # counts that untagged channel as taking part.
    twitch, clock = fallout_lookup(
        monkeypatch,
        {"4242": [world_pets_tray("IN_PROGRESS", 20)]},
        live={},
        directory=[("4242", " Quest-Channel ")],
    )
    sitewide = twitch._Twitch__remember_watch_reward_campaign(
        campaign_from_reward_groups(
            {**world_pets_tray("IN_PROGRESS", 20), "id": "sitewide", "name": "S"}
        )
    )
    sitewide["_watch_reward"]["progress_known"] = False
    assert not is_game_tied_campaign(sitewide)

    twitch._Twitch__refresh_watch_reward_progress(sitewide)

    assert untagged_participant(twitch, clock, "4242", "quest-channel")


def test_a_forced_category_streamer_is_recorded_under_its_login(monkeypatch):
    # "Fallout 76|quest-channel": the partial Drops-enabled directory leaves
    # quest-channel out, so its own campaigns are read. Its tray lists World
    # Pets: recorded under the forced streamer's login.
    twitch, clock = fallout_lookup(
        monkeypatch,
        {"4242": [world_pets_tray("IN_PROGRESS", 20)]},
        live={"quest-channel": "4242"},
        directory=[("1", "tagged")],
        complete=False,
        campaigns=[{"id": "drop-1", "name": "Drop", "channels": []}],
    )

    twitch.get_live_streamers_for_category(
        "Fallout 76|quest-channel", drops_enabled=True
    )

    assert untagged_participant(twitch, clock, "4242", "quest-channel")


def test_an_unvetted_drops_pick_is_recorded_under_its_login(monkeypatch):
    # The Drops pick is allow-listed for madfinger but the whole
    # Drops-enabled directory leaves it out, so its own campaigns are read.
    # Its tray lists World Pets: recorded under the pick's login.
    twitch, clock = fallout_lookup(
        monkeypatch,
        {"4242": [world_pets_tray("IN_PROGRESS", 20)]},
        live={"a1": "5001", "a2": "5002", "pick": "4242", "big": "5003"},
        directory=[("5001", "a1"), ("5002", "a2"), ("5003", "big")],
        campaigns=[
            {"id": "stage-1", "channels": []},
            {"id": "madfinger", "channels": ["a1", "a2", "pick"]},
        ],
    )
    twitch.last_drop_pick_streamer = "pick"

    twitch.get_live_streamers_for_category("Fallout 76", drops_enabled=True, limit=2)

    assert untagged_participant(twitch, clock, "4242", "pick")


# --- The search after the pass's category refresh (review 6431911153) ---


def known_participant_discovery(monkeypatch):
    """World Pets stored by startup's evaluation, a search run that loaded
    Fallout 76's directory while tooniversal's tray listed nothing, and then
    a tray read outside the search (a channel check, say) in which
    tooniversal lists World Pets: a live participant the miner doesn't
    track, which no search has asked for yet."""
    calls = []
    trays = {TOONIVERSAL_ID: []}
    twitch, clock = game_tied_twitch(trays, calls=calls)
    forget_every_quest(twitch)
    twitch.gql.post_gql_request_raw = world_pets_details_lookup
    search = Search(
        monkeypatch,
        twitch,
        clock,
        calls,
        {"506246": [(TOONIVERSAL_ID, TOONIVERSAL)] + channels(3)},
    )
    discovery = QuestDiscovery(monkeypatch, twitch, {TOONIVERSAL: TOONIVERSAL_ID})
    assert discovery.startup() == []
    search.run()
    assert search.loads == ["506246"] and search.refresh_asked() is False
    search.advance(QUEST_TRAY_RETRY_SECONDS // 2)
    trays[TOONIVERSAL_ID] = [world_pets_tray("IN_PROGRESS", 20)]
    twitch._Twitch__get_campaigns_from_channel_id(
        TOONIVERSAL_ID, login=TOONIVERSAL, absent_game_id=FALLOUT_76_ID
    )
    assert listed(twitch, TOONIVERSAL_ID)
    return search, discovery


def test_a_due_refresh_runs_before_the_search_so_it_asks_for_no_second(
    monkeypatch,
):
    # The pass's scheduled refresh is due. It runs first and adds
    # tooniversal; the search after it sees it tracked and asks for none, so
    # the next pass makes no second refresh.
    search, discovery = known_participant_discovery(monkeypatch)
    interval = 6 * 60 * 60

    next_refresh_at = discovery.main_loop_pass(time.time() - 1, interval)
    assert discovery.refreshes == 1 and discovery.tracked() == [TOONIVERSAL]
    next_refresh_at = discovery.passes(search, 1, next_refresh_at, interval)
    assert next_refresh_at > time.time() + 60
    assert discovery.refreshes == 1


def test_a_pass_whose_category_refresh_raises_still_runs_the_search(monkeypatch):
    # The due refresh adds tooniversal, then raises (after its evaluation):
    # the rest of its try block is skipped, but the search runs in that
    # pass, after it, seeing tooniversal tracked.
    search, discovery = known_participant_discovery(monkeypatch)
    runs = []
    real_search = Twitch.run_game_tied_quest_search

    def recorded_search(self, **kwargs):
        runs.append(sorted(kwargs["tracked_logins"]))
        return real_search(self, **kwargs)

    def fails(self):
        raise RuntimeError("after the evaluation")

    monkeypatch.setattr(Twitch, "run_game_tied_quest_search", recorded_search)
    monkeypatch.setattr(Twitch, "retry_unevaluated_watch_reward_opening", fails)

    discovery.main_loop_pass(time.time() - 1, 6 * 60 * 60)

    assert discovery.refreshes == 1
    assert runs == [[TOONIVERSAL]]
    assert search.refresh_asked() is False


def test_the_search_is_the_main_loop_pass_last_step_outside_its_try_blocks():
    # What the two tests above drive, read from run() itself (see
    # main_loop_steps): the search follows the due category refresh, and no
    # try block holds it with the steps before it.
    steps = main_loop_steps()
    names = [name for name, _ in steps]
    assert names.index("__refresh_categories_when_due") < names.index(
        "__search_game_tied_quests"
    )
    assert dict(steps)["__search_game_tied_quests"] is None
    assert names[-1] == "__search_game_tied_quests"
