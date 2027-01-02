"""Drop badge channels and the categories a watch reward counts in (#709).

Badge discovery finds channels by the badge catalog's game slug, which can be
a parent category (Pokémon) of the categories the reward's watch groups count
in (Pokémon GO, Pokémon UNITE). When the channel's listing leaves the reward
out, its check resolves the catalog's campaign instead, which carries no
categories. The catalog's campaign IDs are its own ("twitchdrops-app-..."),
so the stored reward record is linked by the campaign's name.

The stall rotation reads progress rows by the live game, and a reward's rows
are filed under each category it counts in: a badge channel's rows are found
by the campaigns its check resolved instead.
"""

import copy
import logging
from types import SimpleNamespace

import pytest

from TwitchChannelPointsMiner.classes.Settings import Priority, StreamerSource
import requests

from TwitchChannelPointsMiner.classes.entities.Campaign import Campaign
from TwitchChannelPointsMiner.classes.entities.ChannelBanStatus import ChannelBanStatus
from TwitchChannelPointsMiner.classes.entities.RewardCampaign import (
    TRACK_SELECTION_REFRESH_SECONDS,
    TrackSelections,
    campaign_from_reward_groups,
)
from TwitchChannelPointsMiner.classes.Twitch import Twitch
from TwitchChannelPointsMiner.classes.TwitchDropsApp import TwitchDropsAppScraper
from tests.test_twitch_drop_claim import bare_twitch

GENERIC = {"id": "100", "displayName": "Pokémon", "__typename": "Game"}
GO = {"id": "200", "displayName": "Pokémon GO", "__typename": "Game"}
UNITE = {"id": "300", "displayName": "Pokémon UNITE", "__typename": "Game"}
REWARD_ID = "reward-evolutions"
REWARD_NAME = "Pokémon Evolutions"
# What TwitchDropsApp.parse_campaign makes of a catalog campaign: an ID of
# its own, never Twitch's.
GIST_ID = "twitchdrops-app-0123456789abcdef"


def slug(category):
    return Twitch.__new__(Twitch)._Twitch__slugify(category["displayName"])


def watch_group(group_id, categories, subs=None, status="IN_PROGRESS", grants=0):
    return {
        "id": group_id,
        "name": f"{group_id} name",
        "track": None,
        "lane": None,
        "progressCriteria": {
            "requirementType": "WATCH",
            "requirements": {"minutesWatched": 20, "subs": subs},
            "isRepeatable": False,
            "repeatableConfig": None,
            "channels": None,
            "categories": categories,
        },
        "rewards": [{"id": f"{group_id}-reward", "name": f"{group_id} reward"}],
        "self": {
            "status": status,
            "currentMinutesWatched": 0,
            "currentSubs": 0,
            "grantCount": grants,
            "nextEligibleAt": None,
            "currentWindow": None,
        },
    }


def reward_record(*groups, campaign_id=REWARD_ID, name=REWARD_NAME):
    """A stored watch-reward record, converted as the sync stores one."""
    converted = campaign_from_reward_groups(
        {
            "id": campaign_id,
            "name": name,
            "startAt": "2020-01-01T00:00:00Z",
            "endAt": "2099-01-01T00:00:00Z",
            "game": None,
            "rewardGroups": list(groups),
        }
    )
    assert converted is not None
    return converted


def go_and_unite_record():
    record = reward_record(watch_group("pikachu", [GO, UNITE]))
    # The categories have slugs of their own, and none is the live
    # category's: a test can't pass by matching the wrong one.
    assert {slug(GENERIC), slug(GO), slug(UNITE)} == {
        "pokemon",
        "pokemon-go",
        "pokemon-unite",
    }
    # The entity names the first category as its game, not the live one.
    assert Campaign(record).game["id"] == GO["id"]
    assert [c["id"] for c in Campaign(record).reward_categories] == ["200", "300"]
    return record


def badge_streamer(game=GENERIC, username="badge-channel", badge=True, category=False):
    return SimpleNamespace(
        username=username,
        channel_id="12345",
        from_category=True,
        from_badge_campaign=badge,
        from_wildcard_category=False,
        from_followers=False,
        explicitly_configured=False,
        is_online=True,
        is_watching=False,
        online_at=0,
        settings=SimpleNamespace(claim_drops=True),
        stream=SimpleNamespace(
            game=dict(game),
            game_name=lambda: game["displayName"],
            campaigns_ids=[],
            broadcast_id=None,
        ),
    )


def gate_twitch(monkeypatch, records, catalog_slug="pokemon", gist_name=REWARD_NAME):
    """A Twitch whose badge catalog lists the reward under catalog_slug as an
    open campaign, with the stored records, and whose channel listing
    answers with nothing."""
    twitch = bare_twitch(monkeypatch)
    twitch.gql = SimpleNamespace(
        get_available_drops=lambda channel_id: SimpleNamespace(
            campaigns=[], campaigns_available=True
        )
    )
    twitch.discovered_open_drop_campaigns = []
    twitch.active_drop_campaigns = {}
    twitch.twitchdrops_app_campaigns = {
        catalog_slug: [
            {
                "id": GIST_ID,
                "name": gist_name,
                "all_channels": True,
                "channels": [],
                "starts_at": "2020-01-01T00:00:00Z",
                "ends_at": "2099-01-01T00:00:00Z",
            }
        ]
    }
    twitch.watch_reward_campaigns = {record["id"]: record for record in records}
    return twitch


def checked_condition(twitch, streamer):
    """The channel's check through the real resolver, then its Drops
    condition, as the minute watcher reads it."""
    ids = twitch._Twitch__get_campaign_ids_from_streamer(streamer)
    # The listing left the reward out: the catalog's campaign stands in.
    assert ids == [GIST_ID]
    streamer.stream.campaigns_ids = ids
    live_slug = twitch._Twitch__slugify(streamer.stream.game_name())
    assert twitch.category_campaign_eligibility[(live_slug, streamer.username)] == (
        1,
        1,
    )
    return twitch._Twitch__category_drops_condition(streamer)


@pytest.mark.parametrize(
    "gist_name",
    [REWARD_NAME, "Pokemon Evolutions", "  pokémon   EVOLUTIONS "],
    ids=["same-name", "unaccented", "spacing-and-case"],
)
def test_badge_pick_outside_the_rewards_categories_is_not_eligible(
    monkeypatch, gist_name
):
    twitch = gate_twitch(monkeypatch, [go_and_unite_record()], gist_name=gist_name)

    assert checked_condition(twitch, badge_streamer(GENERIC)) is False


def test_badge_pick_live_in_a_rewards_category_stays_eligible(monkeypatch):
    twitch = gate_twitch(
        monkeypatch, [go_and_unite_record()], catalog_slug="pokemon-go"
    )

    assert checked_condition(twitch, badge_streamer(GO)) is True


def test_category_is_matched_by_game_id_before_its_name(monkeypatch):
    # Twitch renamed the stream's game; its ID is still the reward's.
    renamed = {"id": GO["id"], "displayName": "Pokémon GO Fest"}
    twitch = gate_twitch(
        monkeypatch, [go_and_unite_record()], catalog_slug="pokemon-go-fest"
    )

    assert checked_condition(twitch, badge_streamer(renamed)) is True


def test_category_is_matched_by_slug_without_a_game_id(monkeypatch):
    twitch = gate_twitch(
        monkeypatch, [go_and_unite_record()], catalog_slug="pokemon-go"
    )
    streamer = badge_streamer({"displayName": "Pokémon GO"})

    assert checked_condition(twitch, streamer) is True


def test_another_game_id_with_a_matching_name_still_counts(monkeypatch):
    # The rule of Campaign.reward_category_for: the slug is the fallback
    # when no category has the stream's game ID.
    twitch = gate_twitch(
        monkeypatch, [go_and_unite_record()], catalog_slug="pokemon-go"
    )
    streamer = badge_streamer({"id": "999", "displayName": "Pokémon GO"})

    assert checked_condition(twitch, streamer) is True


@pytest.mark.parametrize(
    "records",
    [
        [],
        [reward_record(watch_group("pikachu", [GO, UNITE]), name="Another Reward")],
    ],
    ids=["no-record", "record-of-another-name"],
)
def test_catalog_campaign_with_no_linked_record_keeps_the_fallback(
    monkeypatch, records
):
    # Twitch's listing can leave out a campaign that runs on the channel:
    # with nothing saying where it counts, the catalog's campaign stands.
    twitch = gate_twitch(monkeypatch, records)

    assert checked_condition(twitch, badge_streamer(GENERIC)) is True


def test_reward_group_without_categories_counts_anywhere(monkeypatch):
    record = go_and_unite_record()
    unrestricted = copy.deepcopy(record)
    for drop in unrestricted["timeBasedDrops"]:
        drop["_reward_group"]["categories"] = []
    twitch = gate_twitch(monkeypatch, [unrestricted])

    assert checked_condition(twitch, badge_streamer(GENERIC)) is True


def test_any_linked_record_counting_here_keeps_the_campaign(monkeypatch):
    # Two stored records carry the catalog campaign's name: the link is
    # ambiguous, and one of them counts in the live category.
    elsewhere = go_and_unite_record()
    here = reward_record(watch_group("eevee", [GENERIC]), campaign_id="reward-other")
    twitch = gate_twitch(monkeypatch, [elsewhere, here])

    assert checked_condition(twitch, badge_streamer(GENERIC)) is True


def test_subscription_only_group_in_the_live_category_does_not_count(monkeypatch):
    # Watching alone can't earn the group that counts in the live category.
    record = reward_record(
        watch_group("sub-only", [GENERIC], subs=1),
        watch_group("pikachu", [GO, UNITE]),
    )
    assert any(
        drop["_reward_group"]["categories"][0]["id"] == GENERIC["id"]
        for drop in record["timeBasedDrops"]
    ), "the subscription group must be stored for the test to mean anything"
    twitch = gate_twitch(monkeypatch, [record])

    assert checked_condition(twitch, badge_streamer(GENERIC)) is False


def test_finished_group_in_the_live_category_does_not_count(monkeypatch):
    record = reward_record(
        watch_group("piplup", [GENERIC], status="CLAIMED", grants=1),
        watch_group("pikachu", [GO, UNITE]),
    )
    assert [drop["_reward_group"]["finished"] for drop in record["timeBasedDrops"]] == [
        True,
        False,
    ]
    twitch = gate_twitch(monkeypatch, [record])

    assert checked_condition(twitch, badge_streamer(GENERIC)) is False


def test_group_marked_finished_does_not_count(monkeypatch):
    # The record's own word that the group is over (claimed or expired),
    # whatever its minutes say.
    record = reward_record(
        watch_group("piplup", [GENERIC]), watch_group("pikachu", [GO, UNITE])
    )
    record["timeBasedDrops"][0]["_reward_group"]["finished"] = True
    twitch = gate_twitch(monkeypatch, [record])

    assert checked_condition(twitch, badge_streamer(GENERIC)) is False
    record["timeBasedDrops"][0]["_reward_group"]["finished"] = False
    assert twitch._Twitch__category_drops_condition(badge_streamer_with_gist()) is True


def badge_streamer_with_gist():
    streamer = badge_streamer(GENERIC)
    streamer.stream.campaigns_ids = [GIST_ID]
    return streamer


def generic_and_go_record():
    """A record whose first group counts in the live (generic) category and
    whose second only in Pokémon GO and UNITE."""
    return reward_record(
        watch_group("eevee", [GENERIC]), watch_group("pikachu", [GO, UNITE])
    )


@pytest.mark.parametrize(
    "change",
    [
        lambda drop, twitch: drop["_reward_group"].__setitem__(
            "lane", {"track": "track-1", "lane": "lane-a", "choice": True}
        ),
        lambda drop, twitch: drop.__setitem__("startAt", "2098-01-01T00:00:00Z"),
        lambda drop, twitch: drop.__setitem__("endAt", "2021-01-01T00:00:00Z"),
        lambda drop, twitch: setattr(twitch, "accepted_drop_ids", {drop["id"]}),
        lambda drop, twitch: drop["self"].__setitem__("currentMinutesWatched", 20),
        lambda drop, twitch: drop["_reward_group"].__setitem__("claimable", True),
    ],
    ids=[
        "lane-not-selected",
        "window-not-open-yet",
        "window-ended",
        "claim-accepted",
        "minutes-in",
        "claimable",
    ],
)
def test_live_category_group_that_cant_be_watched_for_does_not_count(
    monkeypatch, change
):
    record = generic_and_go_record()
    twitch = gate_twitch(monkeypatch, [record])
    # The live category's group counts as it is stored.
    assert checked_condition(twitch, badge_streamer(GENERIC)) is True

    generic_drop = record["timeBasedDrops"][0]
    assert generic_drop["_reward_group"]["categories"][0]["id"] == GENERIC["id"]
    change(generic_drop, twitch)

    assert twitch._Twitch__category_drops_condition(badge_streamer_with_gist()) is False


def test_lane_selected_on_the_account_decides_as_it_changes(monkeypatch):
    # The account's saved lane selection, read through TrackSelections:
    # the live category's group counts while its lane is the one selected.
    clock = [1000.0]
    selections = TrackSelections(clock=lambda: clock[0])
    selections.note_tracks({"track-1"})

    def select(lane):
        clock[0] += TRACK_SELECTION_REFRESH_SECONDS
        tracks = selections.begin_read()
        assert tracks == ["track-1"]
        selections.finish_read(tracks, {"track-1": lane})

    record = generic_and_go_record()
    record["timeBasedDrops"][0]["_reward_group"]["lane"] = {
        "track": "track-1",
        "lane": "lane-a",
        "choice": True,
    }
    twitch = gate_twitch(monkeypatch, [record])
    twitch.reward_track_selections = selections
    twitch.category_campaign_eligibility[("pokemon", "badge-channel")] = (1, 1)
    verdicts = []
    for lane in ["lane-a", "lane-b", "lane-a"]:
        select(lane)
        verdicts.append(
            twitch._Twitch__category_drops_condition(badge_streamer_with_gist())
        )

    # The record's other group counts in Pokémon GO and UNITE only.
    assert verdicts == [True, False, True]


def unknown_progress_record():
    """A record stored when only the reward-group lookup answered: no
    progress known, so no drops kept, only the categories (see
    __remember_watch_reward_campaign)."""
    group = watch_group("pikachu", [GO, UNITE])
    del group["self"]
    record = reward_record(group)
    assert record["_watch_reward"]["progress_known"] is False
    record["timeBasedDrops"] = []
    return record


def test_unknown_progress_record_counts_in_its_categories(monkeypatch):
    twitch = gate_twitch(
        monkeypatch, [unknown_progress_record()], catalog_slug="pokemon-go"
    )

    assert checked_condition(twitch, badge_streamer(GO)) is True


def test_unknown_progress_record_outside_its_categories_does_not_count(monkeypatch):
    twitch = gate_twitch(monkeypatch, [unknown_progress_record()])

    assert checked_condition(twitch, badge_streamer(GENERIC)) is False


def test_unknown_progress_record_without_categories_counts_anywhere(monkeypatch):
    record = unknown_progress_record()
    record["_watch_reward"]["categories"] = []
    twitch = gate_twitch(monkeypatch, [record])

    assert checked_condition(twitch, badge_streamer(GENERIC)) is True


@pytest.mark.parametrize(
    "start, end",
    [
        ("2020-01-01T00:00:00Z", "2020-02-01T00:00:00Z"),
        ("2099-06-01T00:00:00Z", "2099-07-01T00:00:00Z"),
        ("2020-01-01T00:00:00Z", "2098-12-31T23:59:00Z"),
    ],
    ids=["earlier-edition", "later-edition", "overlapping-other-campaign"],
)
def test_record_of_the_same_name_ending_at_another_time_is_no_link(
    monkeypatch, start, end
):
    # Another edition of the reward, or another game's campaign that shares
    # the name and runs at the same time: it ends at another time than the
    # catalog's campaign (2099-01-01T00:00:00Z).
    other = go_and_unite_record()
    other["startAt"] = start
    other["endAt"] = end
    twitch = gate_twitch(monkeypatch, [other])

    assert checked_condition(twitch, badge_streamer(GENERIC)) is True


def test_end_times_a_second_apart_still_link(monkeypatch):
    record = go_and_unite_record()
    record["endAt"] = "2099-01-01T00:00:01Z"
    twitch = gate_twitch(monkeypatch, [record])

    assert checked_condition(twitch, badge_streamer(GENERIC)) is False


def catalog_refreshing_twitch(monkeypatch, records):
    """A gate Twitch whose catalog comes from the real
    __twitchdrops_app_fallback, over a scraper whose front page and game
    page (state["front"], state["campaigns"]) a test changes between
    refreshes."""
    twitch = gate_twitch(monkeypatch, records)
    twitch.twitchdrops_app_campaigns = {}
    twitch.gql.post_gql_request_raw = lambda operation, request: {
        "data": {"currentUser": {"availableBadges": []}}
    }
    twitch.available_badge_names = None
    twitch.completed_badge_campaign_signature_cache = None
    twitch.twitchdrops_app_upcoming_starts = {}
    twitch.awarded_game_event_drops = {}
    state = {
        "front": lambda self: [
            {
                "slug": "pokemon",
                "game": "Pokémon",
                "url": "https://twitchdrops.app/game/pokemon",
            }
        ],
        "campaigns": [catalog_campaign(GIST_ID, "Pokemon Evolutions")],
    }
    monkeypatch.setattr(
        TwitchDropsAppScraper, "scrape_front_page", lambda self: state["front"](self)
    )
    monkeypatch.setattr(
        TwitchDropsAppScraper,
        "scrape",
        lambda self, category: {
            "game": "Pokémon",
            "campaigns": copy.deepcopy(state["campaigns"]),
        },
    )
    return twitch, state


def catalog_campaign(campaign_id, name, ends_at="2099-01-01T00:00:00+00:00"):
    return {
        "id": campaign_id,
        "name": name,
        "ends_at": ends_at,
        "all_channels": True,
        "channels": [],
        "drops": [{"name": f"{name} reward"}],
    }


def refresh_catalog(twitch, inventory=None):
    twitch._Twitch__twitchdrops_app_fallback(
        ["pokemon"], set(), inventory or {"completedRewardCampaigns": []}
    )


def test_catalog_refresh_in_progress_keeps_the_link(monkeypatch):
    # A refresh clears the catalog before it reads it again, and a failed
    # read leaves it empty: the channel's last check still names the
    # catalog's campaign, whose reward record still counts elsewhere.
    twitch, state = catalog_refreshing_twitch(monkeypatch, [go_and_unite_record()])
    refresh_catalog(twitch)
    assert [c["id"] for c in twitch.twitchdrops_app_campaigns["pokemon"]] == [GIST_ID]
    assert checked_condition(twitch, badge_streamer(GENERIC)) is False

    def fail(self):
        raise requests.RequestException("catalog down")

    state["front"] = fail
    refresh_catalog(twitch)

    assert twitch.twitchdrops_app_campaigns == {}
    assert twitch._Twitch__category_drops_condition(badge_streamer_with_gist()) is False


def test_known_catalog_campaigns_are_merged_pruned_and_kept_on_stand_down(
    monkeypatch,
):
    twitch, state = catalog_refreshing_twitch(monkeypatch, [go_and_unite_record()])
    twitch.twitchdrops_app_known_campaigns = {
        "ended": ("Ended Campaign", "2020-01-01T00:00:00+00:00")
    }
    refresh_catalog(twitch)
    # Another campaign in the next read: both are known, the ended one isn't.
    state["campaigns"] = [catalog_campaign("twitchdrops-app-other", "Other")]
    refresh_catalog(twitch)

    known = {
        GIST_ID: ("Pokemon Evolutions", "2099-01-01T00:00:00+00:00"),
        "twitchdrops-app-other": ("Other", "2099-01-01T00:00:00+00:00"),
    }
    assert twitch.twitchdrops_app_known_campaigns == known

    # Without completion evidence the catalog stands down and is emptied;
    # what is known of its campaigns stays.
    refresh_catalog(
        twitch, {"dropCampaignsInProgress": [], "completedRewardCampaigns": None}
    )
    assert twitch.twitchdrops_app_campaigns == {}
    assert twitch.twitchdrops_app_known_campaigns == known
    twitch.category_campaign_eligibility[("pokemon", "badge-channel")] = (1, 1)
    assert twitch._Twitch__category_drops_condition(badge_streamer_with_gist()) is False


def test_catalog_end_time_in_iso_offset_form_still_links(monkeypatch):
    # TwitchDropsApp.parse_campaign writes ends_at as isoformat (+00:00).
    twitch = gate_twitch(monkeypatch, [go_and_unite_record()])
    twitch.twitchdrops_app_campaigns["pokemon"][0][
        "ends_at"
    ] = "2099-01-01T00:00:00+00:00"

    assert checked_condition(twitch, badge_streamer(GENERIC)) is False


def test_reward_id_resolved_directly_is_judged_by_its_record(monkeypatch):
    # A check that resolved Twitch's own reward ID links to the record by
    # that ID, with no name to compare.
    twitch = gate_twitch(monkeypatch, [go_and_unite_record()])
    streamer = badge_streamer(GENERIC)
    streamer.stream.campaigns_ids = [REWARD_ID]
    twitch.category_campaign_eligibility[("pokemon", streamer.username)] = (1, 1)

    assert twitch._Twitch__category_drops_condition(streamer) is False

    streamer = badge_streamer(UNITE)
    streamer.stream.campaigns_ids = [REWARD_ID]
    twitch.category_campaign_eligibility[("pokemon-unite", streamer.username)] = (1, 1)

    assert twitch._Twitch__category_drops_condition(streamer) is True


def test_category_channel_is_judged_as_before(monkeypatch):
    # Only badge channels are gated: a category channel's campaigns are
    # those of its own category.
    twitch = gate_twitch(monkeypatch, [go_and_unite_record()])
    streamer = badge_streamer(GENERIC, badge=False)

    assert checked_condition(twitch, streamer) is True


# -- The stall rotation ---------------------------------------------------


def progress_row(campaign_id, current=0, name="Campaign", drop_id="drop-1"):
    return (campaign_id, name, drop_id, f"{drop_id} name", current, 20, None)


def stall_twitch(progress, eligibility):
    twitch = Twitch.__new__(Twitch)
    twitch.completed_drop_campaigns = set()
    twitch.category_campaign_eligibility = dict(eligibility)
    twitch.evaluated_category_campaigns = set()
    twitch.twitchdrops_app_campaigns = {}
    twitch.active_drop_campaigns = {}
    twitch.drop_inventory_progress = progress
    twitch.drop_watch_health = {}
    return twitch


def listed_at(twitch, now):
    """Every stored reward record as a channel listing sent at now stored
    it: a reward's rows are judged only up to its last read (#712)."""
    for record in (getattr(twitch, "watch_reward_campaigns", None) or {}).values():
        assert record["_watch_reward"]["progress_known"] is True
        record["_watch_reward"]["read_at"] = now


def stall_calls(
    twitch,
    streamers,
    times=(1000, 1700),
    priority=None,
    source_priority=None,
    listed=True,
):
    """The stall check's passes at times, with the inventory fresh and,
    when listed, every reward record read again at each (see listed_at)."""
    results = []
    extra = {} if priority is None else {"priority": priority}
    if source_priority is not None:
        extra["source_priority"] = source_priority
    for now in times:
        twitch.drop_inventory_progress_updated_at = now
        if listed:
            listed_at(twitch, now)
        results.append(
            twitch._Twitch__drop_progress_streamer_cooldowns(
                streamers, now=now, stall_seconds=600, **extra
            )
        )
    return results


def special_events_case():
    """A badge channel live in Example Game whose check resolved a Special
    Events campaign: its rows are filed under special-events."""
    pick = badge_streamer({"id": "1", "displayName": "Example Game"})
    pick.is_watching = True
    pick.stream.campaigns_ids = ["campaign-1"]
    alternative = badge_streamer(
        {"id": "2", "displayName": "Special Events"},
        username="alternative",
        badge=False,
    )
    alternative.stream.campaigns_ids = ["campaign-1"]
    twitch = stall_twitch(
        {"special-events": (progress_row("campaign-1"),)},
        {
            ("example-game", "badge-channel"): (1, 1),
            ("special-events", "alternative"): (1, 1),
        },
    )
    return twitch, pick, alternative, "example-game"


def linked_reward_case(alternative_game=GO):
    """A badge channel live in a renamed Pokémon GO (its game ID is the
    reward's) whose check resolved the catalog campaign: the reward's rows
    are filed under pokemon-go and pokemon-unite, for its stored drop."""
    renamed = {"id": GO["id"], "displayName": "Pokémon GO Fest"}
    pick = badge_streamer(renamed)
    pick.is_watching = True
    pick.stream.campaigns_ids = [GIST_ID]
    alternative = badge_streamer(alternative_game, username="alternative", badge=False)
    alternative.stream.campaigns_ids = [REWARD_ID]
    record = go_and_unite_record()
    (drop,) = record["timeBasedDrops"]
    row = progress_row(REWARD_ID, name=REWARD_NAME, drop_id=str(drop["id"]))
    twitch = stall_twitch(
        {"pokemon-go": (row,), "pokemon-unite": (row,)},
        {
            ("pokemon-go-fest", "badge-channel"): (1, 1),
            (slug(alternative_game), "alternative"): (1, 1),
        },
    )
    twitch.twitchdrops_app_campaigns = {
        "pokemon-go-fest": [
            {
                "id": GIST_ID,
                "name": "Pokemon Evolutions",
                "all_channels": True,
                "ends_at": "2099-01-01T00:00:00+00:00",
            }
        ]
    }
    twitch.watch_reward_campaigns = {REWARD_ID: record}
    return twitch, pick, alternative, "pokemon-go-fest"


def test_replacement_in_a_renamed_reward_category_is_matched_by_game_id(
    monkeypatch, caplog
):
    # Live in Pokémon GO under another name (its game ID is GO's): the
    # stalled drop counts there.
    twitch, pick, alternative, live_slug = linked_reward_case(
        {"id": GO["id"], "displayName": "Pokémon GO Tour"}
    )

    assert stall_calls(twitch, [pick, alternative]) == [
        set(),
        {(live_slug, "badge-channel")},
    ]
    assert "for these campaigns (alternative)" in caplog.text


CASES = [special_events_case, linked_reward_case]


@pytest.mark.parametrize("case", CASES, ids=["special-events", "linked-reward"])
def test_badge_pick_with_frozen_progress_rotates(monkeypatch, caplog, case):
    twitch, pick, alternative, live_slug = case()
    # The live game has no rows: only the campaigns find them.
    assert live_slug not in twitch.drop_inventory_progress

    first, second = stall_calls(twitch, [pick, alternative])

    assert first == set()
    assert second == {(live_slug, "badge-channel")}
    assert (
        twitch.drop_watch_health[(live_slug, "badge-channel")]["rotation_from"]
        == "badge-channel"
    )
    assert (
        "rotating to another eligible channel for these campaigns (alternative)"
        in caplog.text
    )


@pytest.mark.parametrize("read_again_at", [None, 1300, 1650])
def test_badge_pick_is_judged_only_up_to_its_rewards_last_read(
    monkeypatch, caplog, read_again_at
):
    # #712: the reward's row is only as new as the listing its record came
    # from. Frozen since a read at 1000 (or 1300), the inventory marked
    # fresh at 1700 says nothing of it; read again with the same minutes at
    # 1650, it has stalled for the window.
    twitch, pick, alternative, live_slug = linked_reward_case()
    assert stall_calls(twitch, [pick, alternative], times=(1000,)) == [set()]
    if read_again_at is not None:
        listed_at(twitch, read_again_at)

    results = stall_calls(twitch, [pick, alternative], times=(1700,), listed=False)

    if read_again_at == 1650:
        assert results == [{(live_slug, "badge-channel")}]
        assert "for these campaigns (alternative)" in caplog.text
    else:
        assert results == [set()]
        assert "rotating" not in caplog.text
        # Its state and clock wait for the read that confirms the row.
        state = twitch.drop_watch_health[(live_slug, "badge-channel")]
        assert (state["username"], state["last_progress_at"]) == ("badge-channel", 1000)


@pytest.mark.parametrize("case", CASES, ids=["special-events", "linked-reward"])
def test_badge_pick_without_alternative_keeps_watching(monkeypatch, caplog, case):
    caplog.set_level(logging.WARNING)
    twitch, pick, _alternative, live_slug = case()

    results = stall_calls(twitch, [pick], times=(1000, 1700, 1800))

    assert results == [set(), set(), set()]
    assert twitch.drop_watch_health[(live_slug, "badge-channel")][
        "waiting_for_alternative"
    ] == ("badge-channel")
    # Warned once, not on every pass.
    assert (
        caplog.text.count(
            "no other eligible live channel for these campaigns is available"
        )
        == 1
    )


def test_badge_pick_progress_moving_resets_the_timer(monkeypatch):
    twitch, pick, alternative, live_slug = special_events_case()
    stall_calls(twitch, [pick, alternative], times=(1000,))
    twitch.drop_inventory_progress = {
        "special-events": (progress_row("campaign-1", current=1),)
    }

    second = stall_calls(twitch, [pick, alternative], times=(1700,))

    assert second == [set()]
    assert (
        twitch.drop_watch_health[(live_slug, "badge-channel")]["last_progress_at"]
        == 1700
    )


def test_badge_pick_state_is_dropped_once_its_rows_are_gone(monkeypatch):
    twitch, pick, alternative, live_slug = special_events_case()
    stall_calls(twitch, [pick, alternative])
    assert (live_slug, "badge-channel") in twitch.drop_watch_health

    twitch.drop_inventory_progress = {}
    assert stall_calls(twitch, [pick, alternative], times=(1800,)) == [set()]
    assert twitch.drop_watch_health == {}


def test_badge_pick_state_goes_with_its_rows_whatever_its_live_game_has(monkeypatch):
    twitch, pick, alternative, live_slug = special_events_case()
    stall_calls(twitch, [pick, alternative])
    assert twitch.drop_watch_health[(live_slug, "badge-channel")]["blocked_until"] == {
        "badge-channel": 2300
    }

    # Only the badge campaign's rows go; the live game keeps others' rows.
    twitch.drop_inventory_progress = {"example-game": (progress_row("other"),)}

    assert stall_calls(twitch, [pick, alternative], times=(1800,)) == [set()]
    assert (live_slug, "badge-channel") not in twitch.drop_watch_health


def test_unrelated_channel_is_no_alternative_for_a_badge_pick(monkeypatch, caplog):
    twitch, pick, alternative, live_slug = special_events_case()
    # Live in another game with campaigns of its own.
    alternative.stream.game = {"id": "3", "displayName": "Other Game"}
    alternative.stream.game_name = lambda: "Other Game"
    alternative.stream.campaigns_ids = ["campaign-2"]
    twitch.category_campaign_eligibility[("other-game", "alternative")] = (1, 1)

    assert stall_calls(twitch, [pick, alternative]) == [set(), set()]
    assert "no other eligible live channel for these campaigns" in caplog.text


def test_channel_live_where_the_rows_are_filed_is_an_alternative(monkeypatch, caplog):
    # A Pokémon GO channel whose own check resolved nothing it shares: the
    # reward's rows are filed under its live game, so watching it counts.
    twitch, pick, alternative, live_slug = linked_reward_case()
    alternative.stream.campaigns_ids = []

    assert stall_calls(twitch, [pick, alternative]) == [
        set(),
        {(live_slug, "badge-channel")},
    ]
    assert "for these campaigns (alternative)" in caplog.text


def test_live_games_unrelated_rows_dont_hide_a_badge_stall(monkeypatch, caplog):
    # The live game has rows, of another campaign, and they move: the badge
    # channel is still judged by its own campaign's frozen row.
    twitch, pick, alternative, live_slug = special_events_case()
    twitch.drop_inventory_progress["example-game"] = (progress_row("other", 1),)
    twitch.drop_inventory_progress_updated_at = 1000
    first = twitch._Twitch__drop_progress_streamer_cooldowns(
        [pick, alternative], now=1000, stall_seconds=600
    )
    twitch.drop_inventory_progress["example-game"] = (progress_row("other", 2),)
    twitch.drop_inventory_progress_updated_at = 1700
    second = twitch._Twitch__drop_progress_streamer_cooldowns(
        [pick, alternative], now=1700, stall_seconds=600
    )

    assert (first, second) == (set(), {(live_slug, "badge-channel")})
    assert twitch.drop_watch_health[(live_slug, "badge-channel")]["progress"] == (
        progress_row("campaign-1"),
    )


def test_badge_channel_in_the_same_game_is_an_alternative(monkeypatch, caplog):
    twitch, pick, _alternative, live_slug = special_events_case()
    other = badge_streamer(
        {"id": "1", "displayName": "Example Game"}, username="other-badge"
    )
    # Its own check resolved the same campaign.
    other.stream.campaigns_ids = ["campaign-1"]
    twitch.category_campaign_eligibility[("example-game", "other-badge")] = (1, 1)
    # Rows of the live game, other campaigns': a category channel's stall
    # would be judged by them, a badge channel's isn't.
    twitch.drop_inventory_progress["example-game"] = (progress_row("campaign-9"),)

    assert stall_calls(twitch, [pick, other]) == [
        set(),
        {(live_slug, "badge-channel")},
    ]
    assert "for these campaigns (other-badge)" in caplog.text


@pytest.mark.parametrize("badge", [True, False], ids=["badge", "category"])
def test_same_game_channel_earning_other_campaigns_is_no_alternative(
    monkeypatch, caplog, badge
):
    # Live in the badge channel's game, Drops-eligible for a campaign of its
    # own: watching it can't earn the stalled one.
    caplog.set_level(logging.WARNING)
    twitch, pick, _alternative, live_slug = special_events_case()
    other = badge_streamer(
        {"id": "1", "displayName": "Example Game"}, username="other", badge=badge
    )
    other.stream.campaigns_ids = ["campaign-9"]
    twitch.category_campaign_eligibility[("example-game", "other")] = (1, 1)
    twitch.drop_inventory_progress["example-game"] = (progress_row("campaign-9"),)

    assert stall_calls(twitch, [pick, other]) == [set(), set()]
    assert "no other eligible live channel for these campaigns" in caplog.text


@pytest.mark.parametrize("shared", [True, False], ids=["shared", "live-where-filed"])
@pytest.mark.parametrize(
    "allowed, rotates",
    [(("badge-channel",), False), (("alternative", "badge-channel"), True)],
    ids=["left-out", "listed"],
)
def test_alternative_must_be_on_the_campaigns_allow_list(
    monkeypatch, caplog, shared, allowed, rotates
):
    caplog.set_level(logging.WARNING)
    twitch, pick, alternative, live_slug = special_events_case()
    # The campaign is allow-listed: its row names the channels earning it.
    row = (*progress_row("campaign-1")[:6], allowed)
    twitch.drop_inventory_progress = {"special-events": (row,)}
    if shared:
        # Live elsewhere; its own check resolved the campaign.
        alternative.stream.game = {"id": "3", "displayName": "Other Game"}
        alternative.stream.game_name = lambda: "Other Game"
        twitch.category_campaign_eligibility[("other-game", "alternative")] = (1, 1)
    else:
        # Live where the row is filed; its own check resolved nothing.
        alternative.stream.campaigns_ids = []

    assert stall_calls(twitch, [pick, alternative]) == [
        set(),
        {(live_slug, "badge-channel")} if rotates else set(),
    ]
    assert (
        "no other eligible live channel for these campaigns" in caplog.text
    ) is not rotates


def test_alternative_benched_in_its_own_game_is_none(monkeypatch, caplog):
    caplog.set_level(logging.WARNING)
    twitch, pick, alternative, live_slug = special_events_case()
    # Benched under its own live game by an earlier stall of its own.
    twitch.drop_watch_health["special-events"] = {
        "username": None,
        "progress": (progress_row("campaign-1"),),
        "last_progress_at": 0,
        "blocked_until": {"alternative": 2000},
        "rotation_from": "alternative",
        "waiting_for_alternative": None,
    }

    first, second = stall_calls(twitch, [pick, alternative])

    assert first == {("special-events", "alternative")}
    # The badge channel isn't benched as well: there is nobody to take over.
    assert second == {("special-events", "alternative")}
    assert "no other eligible live channel for these campaigns" in caplog.text


def test_alternative_the_stalled_quest_doesnt_count_on_is_none(monkeypatch, caplog):
    # A quest tied to one game: its row names no channels, and the
    # candidate's tray leaves it out. The candidate is Drops-eligible for a
    # campaign of its own and live where the quest's row is filed.
    caplog.set_level(logging.WARNING)
    twitch, pick, alternative, live_slug = special_events_case()
    alternative.stream.campaigns_ids = ["campaign-1", "campaign-r"]
    real = Twitch._Twitch__quest_participates

    def participates(self, campaign_id, streamer):
        if (campaign_id, streamer.username) == ("campaign-1", "alternative"):
            return False
        return real(self, campaign_id, streamer)

    monkeypatch.setattr(Twitch, "_Twitch__quest_participates", participates)

    assert stall_calls(twitch, [pick, alternative]) == [set(), set()]
    assert "no other eligible live channel for these campaigns" in caplog.text


def test_two_watched_channels_in_one_game_dont_reset_each_others_clock(
    monkeypatch, caplog
):
    # Two channels watched at once in one game (a badge channel the
    # Followers list also loaded takes the second slot) share its state:
    # the one it follows is judged, the other doesn't restart the clock.
    twitch, pick, _alternative, live_slug = special_events_case()
    second = badge_streamer(
        {"id": "1", "displayName": "Example Game"}, username="second-badge"
    )
    second.is_watching = True
    second.stream.campaigns_ids = ["campaign-1"]
    twitch.category_campaign_eligibility[("example-game", "second-badge")] = (1, 1)

    results = stall_calls(twitch, [pick, second])

    assert results == [set(), {(live_slug, "badge-channel")}]
    assert "for these campaigns (second-badge)" in caplog.text


def test_badge_channel_doesnt_hide_a_category_picks_stall_in_its_game(
    monkeypatch, caplog
):
    # A badge channel watched in the second slot (listed first) and the
    # category Drops pick, live in one game: the badge channel's campaign
    # moves, the pick's stays frozen. Each is judged by its own rows.
    game = {"id": "5", "displayName": "Game"}
    badge = badge_streamer(game, "badge-first")
    badge.is_watching = True
    badge.stream.campaigns_ids = ["campaign-a"]
    pick = badge_streamer(game, "category-pick", badge=False)
    pick.is_watching = True
    alternative = badge_streamer(game, "alternative", badge=False)
    twitch = stall_twitch(
        {
            "game": (progress_row("campaign-b"),),
            "other-game": (progress_row("campaign-a"),),
        },
        {
            ("game", "badge-first"): (1, 1),
            ("game", "category-pick"): (1, 1),
            ("game", "alternative"): (1, 1),
        },
    )
    results = []
    for now, minutes in [(1000, 0), (1700, 1), (2400, 2)]:
        twitch.drop_inventory_progress["other-game"] = (
            progress_row("campaign-a", current=minutes),
        )
        results.extend(stall_calls(twitch, [badge, pick, alternative], times=(now,)))

    assert results[1] == {("game", "category-pick")}
    assert "rotating to another eligible Game channel (alternative)" in caplog.text


def test_two_badge_channels_in_one_game_are_judged_apart(monkeypatch, caplog):
    # The first listed earns campaign A, which moves; the second's campaign
    # B stays frozen and has a channel that earns it to rotate to.
    game = {"id": "5", "displayName": "Game"}
    moving = badge_streamer(game, "moving-badge")
    frozen = badge_streamer(game, "frozen-badge")
    for streamer, campaign_id in ((moving, "campaign-a"), (frozen, "campaign-b")):
        streamer.is_watching = True
        streamer.stream.campaigns_ids = [campaign_id]
    alternative = badge_streamer(
        {"id": "6", "displayName": "Other Game"}, "alternative", badge=False
    )
    alternative.stream.campaigns_ids = ["campaign-b"]
    twitch = stall_twitch(
        {"other-game": (progress_row("campaign-b"),)},
        {
            ("game", "moving-badge"): (1, 1),
            ("game", "frozen-badge"): (1, 1),
            ("other-game", "alternative"): (1, 1),
        },
    )
    results = []
    for now, minutes in [(1000, 0), (1700, 1)]:
        twitch.drop_inventory_progress["special-events"] = (
            progress_row("campaign-a", current=minutes),
        )
        results.extend(stall_calls(twitch, [moving, frozen, alternative], times=(now,)))

    assert results == [set(), {("game", "frozen-badge")}]
    assert "for these campaigns (alternative)" in caplog.text
    # The moving channel's own clock followed its campaign.
    moving_state = twitch.drop_watch_health[("game", "moving-badge")]
    assert moving_state["last_progress_at"] == 1700
    assert moving_state["waiting_for_alternative"] is None
    assert not any("on moving-badge" in r.getMessage() for r in caplog.records)


def test_stale_inventory_keeps_a_badge_channels_cooldown(monkeypatch):
    # With the cache stale the check judges nothing, but what it benched
    # stays benched, under the (live game, login) the selector filters by.
    twitch, pick, alternative, live_slug = special_events_case()
    stall_calls(twitch, [pick, alternative])

    twitch.drop_inventory_progress_updated_at = 1000
    assert twitch._Twitch__drop_progress_streamer_cooldowns(
        [pick, alternative], now=1800, stall_seconds=600
    ) == {(live_slug, "badge-channel")}


def test_two_watched_category_channels_in_one_game_dont_reset_each_other(
    monkeypatch, caplog
):
    # They share the game's state and rows: the first judged keeps it, the
    # other doesn't restart its clock on every pass.
    game = {"id": "5", "displayName": "Game"}
    first = badge_streamer(game, "first", badge=False)
    second = badge_streamer(game, "second", badge=False)
    for streamer in (first, second):
        streamer.is_watching = True
    twitch = stall_twitch(
        {"game": (progress_row("campaign-b"),)},
        {("game", "first"): (1, 1), ("game", "second"): (1, 1)},
    )

    assert stall_calls(twitch, [first, second]) == [set(), {("game", "first")}]
    assert "rotating to another eligible Game channel (second)" in caplog.text


def test_rows_filed_under_several_categories_count_once(monkeypatch):
    twitch, pick, alternative, live_slug = linked_reward_case()
    stall_calls(twitch, [pick, alternative], times=(1000,))
    (drop,) = twitch.watch_reward_campaigns[REWARD_ID]["timeBasedDrops"]

    assert twitch.drop_watch_health[(live_slug, "badge-channel")]["progress"] == (
        progress_row(REWARD_ID, name=REWARD_NAME, drop_id=str(drop["id"])),
    )


# -- Alternatives the selector won't pick (#711) ----------------------------


def category_stall_case():
    """master's category-tier stall: a category channel in Game with frozen
    rows under game, and another category channel in Game."""
    pick = badge_streamer({"id": "5", "displayName": "Game"}, "stalled", badge=False)
    pick.is_watching = True
    alternative = badge_streamer(
        {"id": "5", "displayName": "Game"}, "alternative", badge=False
    )
    twitch = stall_twitch(
        {"game": (progress_row("campaign-1"),)},
        {("game", "stalled"): (1, 1), ("game", "alternative"): (1, 1)},
    )
    return twitch, pick, alternative, "game", "stalled"


def badge_stall_case():
    twitch, pick, alternative, live_slug = special_events_case()
    return twitch, pick, alternative, live_slug, "badge-channel"


def banned(twitch, streamer):
    streamer.channel_id = "banned-channel"
    twitch.channel_bans = {
        "banned-channel": (ChannelBanStatus(True, permanent=True), 10**9)
    }


def at_points_limit(twitch, streamer):
    streamer.channel_points = 500
    streamer.settings.points_limit = 100


def streak_only(twitch, streamer):
    streamer.settings.streak_only = True


@pytest.mark.parametrize(
    "case", [category_stall_case, badge_stall_case], ids=["category", "badge"]
)
@pytest.mark.parametrize(
    "unpickable",
    [banned, at_points_limit, streak_only],
    ids=["banned", "points-limit", "streak-only"],
)
def test_alternative_the_selector_wont_pick_is_none(
    monkeypatch, caplog, case, unpickable
):
    caplog.set_level(logging.WARNING)
    twitch, pick, alternative, live_slug, username = case()
    unpickable(twitch, alternative)

    assert stall_calls(twitch, [pick, alternative]) == [set(), set()]
    assert "rotating" not in caplog.text
    key = (live_slug, username) if case is badge_stall_case else live_slug
    assert twitch.drop_watch_health[key]["waiting_for_alternative"] == username


@pytest.mark.parametrize(
    "case", [category_stall_case, badge_stall_case], ids=["category", "badge"]
)
def test_alternative_at_its_points_limit_with_a_streak_due_is_picked(monkeypatch, case):
    # The selector watches a channel past its points limit for a pending
    # watch streak.
    twitch, pick, alternative, live_slug, username = case()
    at_points_limit(twitch, alternative)
    alternative.settings.watch_streak = True
    alternative.stream.watch_streak_missing = True

    assert stall_calls(twitch, [pick, alternative]) == [
        set(),
        {(live_slug, username)},
    ]


# Zach review round 3: incompletely answered reward groups, replacements
# outside the reward's categories, priorities that won't take the
# replacement, and time a channel wasn't watched.


@pytest.mark.parametrize(
    "unknown", [False, True], ids=["progress-known", "progress-unknown"]
)
def test_record_with_groups_answered_incompletely_counts_anywhere(monkeypatch, unknown):
    # A group whose categories weren't answered can count in the live game:
    # the categories stored say nothing against it.
    record = unknown_progress_record() if unknown else go_and_unite_record()
    record["_watch_reward"]["groups_incomplete"] = True
    twitch = gate_twitch(monkeypatch, [record])

    assert checked_condition(twitch, badge_streamer(GENERIC)) is True


def test_incomplete_record_whose_known_drops_are_finished_keeps_the_fallback(
    monkeypatch,
):
    # The groups answered are all finished, but the answer left some out:
    # one of those may count here and still have something to watch for.
    record = go_and_unite_record()
    record["_watch_reward"]["groups_incomplete"] = True
    for drop in record["timeBasedDrops"]:
        drop["_reward_group"] = dict(drop["_reward_group"], finished=True)
    twitch = gate_twitch(monkeypatch, [record])

    assert checked_condition(twitch, badge_streamer(GENERIC)) is True


def test_complete_record_whose_drops_are_finished_does_not_count(monkeypatch):
    record = go_and_unite_record()
    for drop in record["timeBasedDrops"]:
        drop["_reward_group"] = dict(drop["_reward_group"], finished=True)
    twitch = gate_twitch(monkeypatch, [record])

    assert checked_condition(twitch, badge_streamer(GENERIC)) is False


def test_same_game_channel_resolving_other_campaigns_is_no_alternative(
    monkeypatch, caplog
):
    # Live in Pokémon GO, where the reward's row is filed, but its own check
    # resolved another campaign only: it isn't watched for this one.
    caplog.set_level(logging.WARNING)
    twitch, pick, alternative, live_slug = linked_reward_case()
    alternative.stream.campaigns_ids = ["other-campaign"]
    real = Twitch._Twitch__drops_condition
    monkeypatch.setattr(
        Twitch,
        "_Twitch__drops_condition",
        lambda self, streamer: (
            True if streamer.username == "alternative" else real(self, streamer)
        ),
    )

    assert stall_calls(twitch, [pick, alternative]) == [set(), set()]
    assert "rotating" not in caplog.text


def test_category_replacement_resolving_the_catalog_campaign_is_an_alternative(
    monkeypatch, caplog
):
    # A Pokémon GO category channel whose own check fell back to the
    # catalog campaign: it stands for the stalled reward.
    twitch, pick, alternative, live_slug = linked_reward_case()
    alternative.stream.campaigns_ids = [GIST_ID]
    twitch.twitchdrops_app_known_campaigns = {
        GIST_ID: ("Pokemon Evolutions", "2099-01-01T00:00:00+00:00")
    }

    assert stall_calls(twitch, [pick, alternative]) == [
        set(),
        {(live_slug, "badge-channel")},
    ]
    assert "for these campaigns (alternative)" in caplog.text


@pytest.mark.parametrize("badge", [True, False], ids=["badge", "category"])
def test_replacement_live_outside_the_rewards_categories_is_none(
    monkeypatch, caplog, badge
):
    # It resolved the stalled reward and is Drops-eligible for something
    # else, but the reward counts only in Pokémon GO and UNITE.
    caplog.set_level(logging.WARNING)
    twitch, pick, _alternative, live_slug = linked_reward_case()
    outside = badge_streamer(GENERIC, username="outside", badge=badge)
    outside.stream.campaigns_ids = [REWARD_ID]
    real = Twitch._Twitch__drops_condition
    monkeypatch.setattr(
        Twitch,
        "_Twitch__drops_condition",
        lambda self, streamer: (
            True if streamer.username == "outside" else real(self, streamer)
        ),
    )

    assert stall_calls(twitch, [pick, outside]) == [set(), set()]
    assert "rotating" not in caplog.text
    assert (
        twitch.drop_watch_health[(live_slug, "badge-channel")][
            "waiting_for_alternative"
        ]
        == "badge-channel"
    )


def with_traits(streamer, subscribed=False, favorite=False, streak=False):
    streamer.viewer_has_points_multiplier = lambda: subscribed
    streamer.settings.favorite = favorite
    streamer.settings.watch_streak = streak
    streamer.stream.watch_streak_missing = streak


@pytest.mark.parametrize(
    "case", [category_stall_case, badge_stall_case], ids=["category", "badge"]
)
@pytest.mark.parametrize(
    "priority,traits,pickable",
    [
        ([Priority.SUBSCRIBED], {}, False),
        ([Priority.SUBSCRIBED], {"subscribed": True}, True),
        ([Priority.FAVORITE], {}, False),
        ([Priority.FAVORITE], {"favorite": True}, True),
        ([Priority.STREAK], {}, False),
        ([Priority.STREAK], {"streak": True}, True),
        ([Priority.SUBSCRIBED, Priority.DROPS], {}, True),
        ([Priority.ORDER], {}, True),
        ([Priority.POINTS_ASCENDING], {}, True),
        ([Priority.POINTS_DESCENDING], {}, True),
    ],
    ids=[
        "subscribed-not",
        "subscribed",
        "favorite-not",
        "favorite",
        "streak-not",
        "streak",
        "then-drops",
        "order",
        "points-ascending",
        "points-descending",
    ],
)
def test_alternative_needs_a_configured_priority_that_takes_it(
    monkeypatch, case, priority, traits, pickable
):
    # Discovered channels get no backfill: a replacement no priority takes
    # leaves the slot empty, so the stalled channel keeps it.
    twitch, pick, alternative, live_slug, username = case()
    with_traits(pick)
    with_traits(alternative, **traits)

    expected = {(live_slug, username)} if pickable else set()
    assert stall_calls(twitch, [pick, alternative], priority=priority) == [
        set(),
        expected,
    ]


@pytest.mark.parametrize(
    "case", [category_stall_case, badge_stall_case], ids=["category", "badge"]
)
def test_time_the_channel_wasnt_watched_isnt_a_stall(monkeypatch, case):
    # Watched at 1000, another source has the slot at 1300, back at 1700:
    # its clock starts again then, and only 600 s watched since is a stall.
    twitch, pick, alternative, live_slug, username = case()
    assert stall_calls(twitch, [pick, alternative], times=(1000,)) == [set()]
    pick.is_watching = False
    assert stall_calls(twitch, [pick, alternative], times=(1300,)) == [set()]
    pick.is_watching = True

    assert stall_calls(twitch, [pick, alternative], times=(1700, 2200, 2400)) == [
        set(),
        set(),
        {(live_slug, username)},
    ]


FOLLOWERS_FIRST = [
    StreamerSource.STREAMERS,
    StreamerSource.FOLLOWERS,
    StreamerSource.CATEGORIES,
    StreamerSource.BADGES,
    StreamerSource.WILDCARD_CATEGORIES,
]
DISCOVERY_FIRST = [
    StreamerSource.CATEGORIES,
    StreamerSource.BADGES,
    StreamerSource.WILDCARD_CATEGORIES,
    StreamerSource.FOLLOWERS,
    StreamerSource.STREAMERS,
]


@pytest.mark.parametrize(
    "case", [category_stall_case, badge_stall_case], ids=["category", "badge"]
)
@pytest.mark.parametrize(
    "source_priority,pickable",
    [(FOLLOWERS_FIRST, True), (DISCOVERY_FIRST, False)],
    ids=["ranked-as-followed", "ranked-as-discovered"],
)
def test_followed_alternative_is_backfilled_whatever_the_priorities(
    monkeypatch, case, source_priority, pickable
):
    # Category discovery found a channel the user follows too: ranked under
    # Followers it is backfilled into the freed slot though no priority
    # takes it; ranked as discovered, it gets no backfill.
    twitch, pick, alternative, live_slug, username = case()
    with_traits(pick)
    with_traits(alternative)
    alternative.from_followers = True

    expected = {(live_slug, username)} if pickable else set()
    assert stall_calls(
        twitch,
        [pick, alternative],
        priority=[Priority.SUBSCRIBED],
        source_priority=source_priority,
    ) == [set(), expected]


@pytest.mark.parametrize(
    "case", [category_stall_case, badge_stall_case], ids=["category", "badge"]
)
def test_watched_channel_briefly_not_drops_eligible_keeps_its_clock(monkeypatch, case):
    # Still watched (the selector keeps a pick still farming) while its
    # Drops condition misses a pass: no gap, so its frozen progress since
    # 1000 is a stall at 1700.
    twitch, pick, alternative, live_slug, username = case()
    real = Twitch._Twitch__drops_condition
    missing = set()
    monkeypatch.setattr(
        Twitch,
        "_Twitch__drops_condition",
        lambda self, streamer: (
            None if streamer.username in missing else real(self, streamer)
        ),
    )
    assert stall_calls(twitch, [pick, alternative], times=(1000,)) == [set()]
    missing.add(username)
    assert stall_calls(twitch, [pick, alternative], times=(1300,)) == [set()]
    missing.clear()

    assert stall_calls(twitch, [pick, alternative], times=(1400, 1700)) == [
        set(),
        {(live_slug, username)},
    ]


def live_in(streamer, name, game_id="9"):
    streamer.stream.game = {"id": game_id, "displayName": name}
    streamer.stream.game_name = lambda: name


@pytest.mark.parametrize(
    "case", [category_stall_case, badge_stall_case], ids=["category", "badge"]
)
def test_gap_while_the_inventory_is_stale_still_restarts_the_clock(monkeypatch, case):
    # The inventory stops updating while another source has the slot: the
    # gap still counts as one, and only 600 s watched since 1700 is a stall.
    twitch, pick, alternative, live_slug, username = case()
    assert stall_calls(twitch, [pick, alternative], times=(1000,)) == [set()]
    pick.is_watching = False
    twitch.drop_inventory_progress_updated_at = 1000
    assert (
        twitch._Twitch__drop_progress_streamer_cooldowns(
            [pick, alternative], now=1400, stall_seconds=600
        )
        == set()
    )
    pick.is_watching = True

    assert stall_calls(twitch, [pick, alternative], times=(1700, 2200, 2400)) == [
        set(),
        set(),
        {(live_slug, username)},
    ]


@pytest.mark.parametrize(
    "case", [category_stall_case, badge_stall_case], ids=["category", "badge"]
)
def test_time_watched_in_another_game_isnt_a_stall_here(monkeypatch, case):
    # Watched throughout, but live in another game at 1300: back in its game
    # at 1700, its clock there starts again.
    twitch, pick, alternative, live_slug, username = case()
    home = (dict(pick.stream.game), pick.stream.game_name)
    assert stall_calls(twitch, [pick, alternative], times=(1000,)) == [set()]
    live_in(pick, "Elsewhere")
    assert stall_calls(twitch, [pick, alternative], times=(1300,)) == [set()]
    pick.stream.game, pick.stream.game_name = home

    assert stall_calls(twitch, [pick, alternative], times=(1700, 2200, 2400)) == [
        set(),
        set(),
        {(live_slug, username)},
    ]


def go_or_unite_case():
    """A badge channel live in Pokémon GO whose campaign has a GO-only and a
    UNITE-only group: each drop's row is filed under its own category."""
    record = reward_record(watch_group("go", [GO]), watch_group("unite", [UNITE]))
    drop_of = {
        drop["_reward_group"]["categories"][0]["id"]: str(drop["id"])
        for drop in record["timeBasedDrops"]
    }
    assert set(drop_of) == {GO["id"], UNITE["id"]}
    pick = badge_streamer(GO)
    pick.is_watching = True
    pick.stream.campaigns_ids = [REWARD_ID]
    twitch = stall_twitch(
        {},
        {
            ("pokemon-go", "badge-channel"): (1, 1),
            ("pokemon-go", "go-channel"): (1, 1),
            ("pokemon-unite", "unite-channel"): (1, 1),
        },
    )
    twitch.watch_reward_campaigns = {REWARD_ID: record}

    def rows(go_minutes, unite_minutes):
        twitch.drop_inventory_progress = {
            "pokemon-go": (
                progress_row(REWARD_ID, go_minutes, REWARD_NAME, drop_of[GO["id"]]),
            ),
            "pokemon-unite": (
                progress_row(
                    REWARD_ID, unite_minutes, REWARD_NAME, drop_of[UNITE["id"]]
                ),
            ),
        }

    return twitch, pick, rows


def test_another_categorys_group_moving_doesnt_hide_a_stall(monkeypatch, caplog):
    # The UNITE drop advances (watched elsewhere); the GO drop this channel
    # earns stays at 0: a stall, and a GO channel can take over.
    twitch, pick, rows = go_or_unite_case()
    go_channel = badge_streamer(GO, username="go-channel", badge=False)
    go_channel.stream.campaigns_ids = [REWARD_ID]
    results = []
    for now, unite_minutes in [(1000, 1), (1700, 5)]:
        rows(0, unite_minutes)
        results.extend(stall_calls(twitch, [pick, go_channel], times=(now,)))

    assert results == [set(), {("pokemon-go", "badge-channel")}]
    assert "for these campaigns (go-channel)" in caplog.text


def test_channel_earning_only_another_categorys_group_is_no_alternative(
    monkeypatch, caplog
):
    caplog.set_level(logging.WARNING)
    twitch, pick, rows = go_or_unite_case()
    unite_channel = badge_streamer(UNITE, username="unite-channel", badge=False)
    unite_channel.stream.campaigns_ids = [REWARD_ID]
    rows(0, 0)

    assert stall_calls(twitch, [pick, unite_channel]) == [set(), set()]
    assert "rotating" not in caplog.text
    assert "no other eligible live channel for these campaigns" in caplog.text


def test_incompletely_answered_groups_keep_every_drops_row(monkeypatch):
    # Which category the UNITE group counts in may be unknown: its moving
    # row still counts for the GO channel, so no stall is called.
    twitch, pick, rows = go_or_unite_case()
    twitch.watch_reward_campaigns[REWARD_ID]["_watch_reward"][
        "groups_incomplete"
    ] = True
    go_channel = badge_streamer(GO, username="go-channel", badge=False)
    go_channel.stream.campaigns_ids = [REWARD_ID]
    results = []
    for now, unite_minutes in [(1000, 1), (1700, 5)]:
        rows(0, unite_minutes)
        results.extend(stall_calls(twitch, [pick, go_channel], times=(now,)))

    assert results == [set(), set()]


def test_row_of_a_group_naming_no_category_counts_anywhere(monkeypatch):
    # A row (filed wherever) for a drop whose group names no category is
    # this channel's too: frozen, it is a stall.
    record = reward_record(watch_group("anywhere", [GO]))
    (drop,) = record["timeBasedDrops"]
    drop["_reward_group"] = dict(drop["_reward_group"], categories=[])
    pick = badge_streamer(GO)
    pick.is_watching = True
    pick.stream.campaigns_ids = [REWARD_ID]
    go_channel = badge_streamer(GO, username="go-channel", badge=False)
    go_channel.stream.campaigns_ids = [REWARD_ID]
    row = progress_row(REWARD_ID, 0, REWARD_NAME, str(drop["id"]))
    twitch = stall_twitch(
        {"special-events": (row,)},
        {
            ("pokemon-go", "badge-channel"): (1, 1),
            ("pokemon-go", "go-channel"): (1, 1),
        },
    )
    twitch.watch_reward_campaigns = {REWARD_ID: record}

    assert stall_calls(twitch, [pick, go_channel]) == [
        set(),
        {("pokemon-go", "badge-channel")},
    ]


@pytest.mark.parametrize("channels", [[{"id": "777"}], None], ids=["limited", "none"])
def test_channel_limited_group_left_out_at_conversion_keeps_the_fallback(
    monkeypatch, channels
):
    # The real converter leaves out a watch group limited to channels (an
    # official channel streaming Pokémon, say): the GO group kept doesn't
    # say the campaign can't be earned on the badge channel.
    limited = watch_group("official", [GENERIC])
    limited["progressCriteria"]["channels"] = channels
    record = reward_record(watch_group("pikachu", [GO]), limited)
    if channels:
        assert [
            d["_reward_group"]["categories"][0]["id"] for d in record["timeBasedDrops"]
        ] == [GO["id"]]
    assert record["_watch_reward"]["channel_limited_groups"] is bool(channels)
    twitch = gate_twitch(monkeypatch, [record], catalog_slug="pokemon-unite")

    assert checked_condition(twitch, badge_streamer(UNITE)) is bool(channels)


@pytest.mark.parametrize(
    "requirement",
    [
        {"requirementType": "SUB"},
        {
            "requirementType": "WATCH",
            "requirements": {"minutesWatched": 0, "subs": None},
        },
        {
            "requirementType": "WATCH",
            "requirements": {"minutesWatched": None, "subs": None},
        },
    ],
    ids=["sub", "watch-0-minutes", "watch-no-minutes"],
)
def test_channel_limited_group_that_earns_no_watch_progress_isnt_counted(
    monkeypatch, requirement
):
    # A subscription group, or one with no minutes to watch, limited to
    # channels earns nothing by watching: leaving it out loses nothing, so
    # the gate still applies.
    limited = watch_group("sub-only", [GENERIC])
    limited["progressCriteria"] = dict(
        limited["progressCriteria"], channels=[{"id": "777"}], **requirement
    )
    record = reward_record(watch_group("pikachu", [GO]), limited)
    assert record["_watch_reward"]["channel_limited_groups"] is False
    twitch = gate_twitch(monkeypatch, [record], catalog_slug="pokemon-unite")

    assert checked_condition(twitch, badge_streamer(UNITE)) is False


@pytest.mark.parametrize("criteria", ["broken", ["broken"]], ids=["text", "list"])
def test_malformed_group_criteria_are_left_out_not_raised(criteria):
    bad = watch_group("bad", [GENERIC])
    bad["progressCriteria"] = criteria
    record = reward_record(watch_group("pikachu", [GO]), bad)

    assert record["_watch_reward"]["channel_limited_groups"] is False
    assert [
        d["_reward_group"]["categories"][0]["id"] for d in record["timeBasedDrops"]
    ] == [GO["id"]]


def recheck_twitch(monkeypatch, stored, answer):
    """A gate Twitch with the stored record due a recheck, whose reward-group
    lookup answers with the converted record answer (every group read)."""
    stored["_watch_reward"].update(
        read_at=0, categories_checked_at=0, request_order=0, groups_order=0
    )
    twitch = gate_twitch(monkeypatch, [stored])
    monkeypatch.setattr(
        Twitch,
        "_Twitch__request_watch_reward_groups",
        lambda self, campaign_id: (copy.deepcopy(answer), None, False),
    )
    return twitch


def with_channel_limited_group(*groups):
    limited = watch_group("official", [GENERIC])
    limited["progressCriteria"]["channels"] = [{"id": "777"}]
    return reward_record(*groups, limited)


@pytest.mark.parametrize(
    "stored_flag,answer_limited,groups_order,expected",
    [(False, True, 0, True), (True, False, 0, False), (False, True, 10**12, False)],
    ids=["found", "gone", "older-answer"],
)
def test_recheck_replaces_the_channel_limited_flag(
    monkeypatch, stored_flag, answer_limited, groups_order, expected
):
    # Through the real recheck (__recheck_watch_reward_categories); only
    # the GraphQL lookup is faked. A newer answer replaces the flag both
    # ways; one requested before the record's newest word doesn't.
    stored = reward_record(watch_group("pikachu", [GO]))
    stored["_watch_reward"]["channel_limited_groups"] = stored_flag
    answer = (
        with_channel_limited_group(watch_group("pikachu", [GO]))
        if answer_limited
        else reward_record(watch_group("pikachu", [GO]))
    )
    assert answer["_watch_reward"]["channel_limited_groups"] is answer_limited
    twitch = recheck_twitch(monkeypatch, stored, answer)
    twitch.watch_reward_campaigns[REWARD_ID]["_watch_reward"][
        "groups_order"
    ] = groups_order

    current = twitch._Twitch__recheck_watch_reward_categories(stored)

    assert current["_watch_reward"]["channel_limited_groups"] is expected


@pytest.mark.parametrize("flag", [True, False])
def test_groups_word_carries_the_channel_limited_flag(flag):
    # A listing's record replacing the stored one (or the other way round)
    # takes the other's word on the groups (__take_groups_word): the flag
    # goes with it.
    source = reward_record(watch_group("pikachu", [GO]))
    source["_watch_reward"]["channel_limited_groups"] = flag
    target = reward_record(watch_group("pikachu", [GO]))
    target["_watch_reward"]["channel_limited_groups"] = not flag

    Twitch._Twitch__take_groups_word(source, target)

    assert target["_watch_reward"]["channel_limited_groups"] is flag
