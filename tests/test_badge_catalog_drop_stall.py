"""Drop badge channels resolved to a catalog campaign of an ordinary Drop
campaign, and the Drops stall rotation (#715).

When a channel's listing leaves a campaign out, badge discovery's check
resolves the Twitch Drops gist catalog's campaign instead, whose ID is the
catalog's own ("twitchdrops-app-..."). The stall check looks a badge
channel's progress rows up by the campaigns it resolved (see
__badge_pick_progress_campaigns), and an ordinary Drop campaign's inventory
rows carry Twitch's ID. The catalog campaign is linked to the Drop campaign
the last evaluation kept (active_drop_campaigns) or the dashboard listed
(discovered_open_drop_campaigns) by name and end time, as a watch reward's
record is (see __linked_reward_records).
"""

import logging
from datetime import datetime

import pytest

from TwitchChannelPointsMiner.classes.Twitch import Twitch
from tests.test_badge_reward_category_gate import (
    GENERIC,
    GIST_ID,
    GO,
    badge_streamer,
    go_and_unite_record,
    progress_row,
    slug,
    stall_calls,
    stall_twitch,
)

DROP_ID = "drop-campaign-go"
DROP_NAME = "Pokémon GO Community Day"
# The catalog's spelling, and its end time in TwitchDropsApp.parse_campaign's
# isoformat; Twitch's is "2099-01-01T00:00:00Z".
CATALOG_NAME = "Pokemon GO Community Day"
CATALOG_ENDS_AT = "2099-01-01T00:00:00+00:00"
DROP_END = datetime(2099, 1, 1)


def inventory_campaign(end=DROP_END):
    """The Drop campaign as the Inventory answer lists it in progress."""
    return {
        "id": DROP_ID,
        "name": DROP_NAME,
        "status": "ACTIVE",
        "startAt": "2020-01-01T00:00:00Z",
        "endAt": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "game": dict(GO),
        "timeBasedDrops": [
            {
                "id": "drop-1",
                "name": "drop-1 name",
                "requiredMinutesWatched": 20,
                "benefitEdges": [],
                "self": {
                    "currentMinutesWatched": 0,
                    "isClaimed": False,
                    "hasPreconditionsMet": True,
                    "dropInstanceID": None,
                },
            }
        ],
    }


def drop_case(end=DROP_END, source="active", records=None):
    """A badge channel live in Pokémon (the catalog's game) whose check
    resolved only the catalog campaign of an ordinary Drop campaign of
    Pokémon GO, whose inventory row (Twitch's ID) is filed under
    pokemon-go. The Drop campaign is known from the last evaluation
    (source "active"), the dashboard ("discovered"), or only from the
    inventory read that gave its row ("inventory": the evaluation kept no
    campaign of an unconfigured Pokémon GO, and a category refresh cleared
    the dashboard's list); records are the stored watch-reward records
    (none by default)."""
    pick = badge_streamer(GENERIC)
    pick.is_watching = True
    pick.stream.campaigns_ids = [GIST_ID]
    alternative = badge_streamer(GO, username="alternative", badge=False)
    alternative.stream.campaigns_ids = [DROP_ID]
    twitch = stall_twitch(
        {"pokemon-go": (progress_row(DROP_ID, name=DROP_NAME),)},
        {
            (slug(GENERIC), "badge-channel"): (1, 1),
            (slug(GO), "alternative"): (1, 1),
        },
    )
    twitch.twitchdrops_app_campaigns = {
        slug(GENERIC): [
            {
                "id": GIST_ID,
                "name": CATALOG_NAME,
                "all_channels": True,
                "channels": [],
                "ends_at": CATALOG_ENDS_AT,
            }
        ]
    }
    twitch.watch_reward_campaigns = dict(records or {})
    twitch.active_drop_campaigns = {}
    twitch.active_drop_campaign_deadlines = {}
    twitch.discovered_open_drop_campaigns = []
    if source == "active":
        # As __active_drop_category_slugs_from_campaigns stores it: no end
        # time on the entry, the campaign's own end parsed in
        # active_drop_campaign_deadlines.
        twitch.active_drop_campaigns = {
            slug(GO): [
                {
                    "id": DROP_ID,
                    "name": DROP_NAME,
                    "all_channels": True,
                    "channels": [],
                }
            ]
        }
        twitch.active_drop_campaign_deadlines = {DROP_ID: end}
    elif source == "discovered":
        twitch.discovered_open_drop_campaigns = [
            {
                "id": DROP_ID,
                "name": DROP_NAME,
                "status": "ACTIVE",
                "startAt": "2020-01-01T00:00:00Z",
                "endAt": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "game": dict(GO),
            }
        ]
    else:
        assert source == "inventory"
        # What the category refresh leaves (TwitchChannelPointsMiner
        # clears it before discovery runs again).
        twitch.discovered_open_drop_campaigns = None
        twitch.drop_inventory_progress = {}
        # The real cache build, from the answer that gives the row.
        twitch._Twitch__cache_drop_inventory_progress(
            {"dropCampaignsInProgress": [inventory_campaign(end)]}
        )
        # A stored reward record's rows come with it (unrelated-reward-record).
        assert progress_row(DROP_ID, name=DROP_NAME) in (
            twitch.drop_inventory_progress["pokemon-go"]
        )
    # The live game has no rows: only the link finds them.
    assert slug(GENERIC) not in twitch.drop_inventory_progress
    return twitch, pick, alternative


def linked_ids(twitch, streamer):
    return twitch._Twitch__badge_pick_progress_campaigns(streamer)


def assert_rotates(twitch, pick, alternative, caplog):
    first, second = stall_calls(twitch, [pick, alternative])

    assert first == set()
    assert second == {(slug(GENERIC), "badge-channel")}
    state = twitch.drop_watch_health[(slug(GENERIC), "badge-channel")]
    assert state["rotation_from"] == "badge-channel"
    assert state["campaign_ids"] == frozenset({GIST_ID, DROP_ID})
    assert (
        "rotating to another eligible channel for these campaigns (alternative)"
        in caplog.text
    )


def assert_no_stall_clock(twitch, pick, alternative, caplog):
    caplog.set_level(logging.WARNING)
    assert linked_ids(twitch, pick) == frozenset({GIST_ID})

    assert stall_calls(twitch, [pick, alternative]) == [set(), set()]
    assert (slug(GENERIC), "badge-channel") not in twitch.drop_watch_health
    assert "rotating" not in caplog.text


SOURCES = ["active", "discovered", "inventory"]


@pytest.mark.parametrize(
    "records",
    [{}, {"reward-evolutions": go_and_unite_record()}],
    ids=["no-reward-records", "unrelated-reward-record"],
)
@pytest.mark.parametrize("source", SOURCES)
def test_badge_pick_on_a_catalog_drop_campaign_gets_a_stall_clock(
    monkeypatch, caplog, records, source
):
    # With no watch-reward record stored at all, and with one that doesn't
    # link: the reward link returns early or finds nothing either way.
    twitch, pick, alternative = drop_case(records=records, source=source)

    assert linked_ids(twitch, pick) == frozenset({GIST_ID, DROP_ID})
    assert_rotates(twitch, pick, alternative, caplog)


def test_badge_pick_on_a_catalog_drop_campaign_keeps_watching_alone(
    monkeypatch, caplog
):
    # No other channel earns it: the stall is found and warned about once.
    caplog.set_level(logging.WARNING)
    twitch, pick, _alternative = drop_case()

    assert stall_calls(twitch, [pick], times=(1000, 1700, 1800)) == [
        set(),
        set(),
        set(),
    ]
    assert twitch.drop_watch_health[(slug(GENERIC), "badge-channel")][
        "waiting_for_alternative"
    ] == ("badge-channel")
    assert (
        caplog.text.count(
            "no other eligible live channel for these campaigns is available"
        )
        == 1
    )


def test_drop_campaign_progress_moving_resets_the_clock(monkeypatch):
    twitch, pick, alternative = drop_case()
    stall_calls(twitch, [pick, alternative], times=(1000,))
    twitch.drop_inventory_progress = {
        "pokemon-go": (progress_row(DROP_ID, current=1, name=DROP_NAME),)
    }

    assert stall_calls(twitch, [pick, alternative], times=(1700,)) == [set()]
    assert (
        twitch.drop_watch_health[(slug(GENERIC), "badge-channel")]["last_progress_at"]
        == 1700
    )


@pytest.mark.parametrize(
    "end",
    [
        datetime(2099, 1, 1, 0, 0, 2),
        datetime(2098, 12, 31, 23, 59, 58),
        datetime(2099, 2, 1),
    ],
    ids=["two-seconds-later", "two-seconds-earlier", "another-edition"],
)
@pytest.mark.parametrize("source", SOURCES)
def test_same_name_ending_at_another_time_is_no_link(monkeypatch, caplog, end, source):
    twitch, pick, alternative = drop_case(end=end, source=source)

    assert_no_stall_clock(twitch, pick, alternative, caplog)


@pytest.mark.parametrize("source", SOURCES)
def test_end_times_a_second_apart_still_link(monkeypatch, caplog, source):
    twitch, pick, alternative = drop_case(
        end=datetime(2099, 1, 1, 0, 0, 1), source=source
    )

    assert_rotates(twitch, pick, alternative, caplog)


def test_discovered_open_drop_campaign_links(monkeypatch, caplog):
    twitch, pick, alternative = drop_case(source="discovered")
    assert twitch.active_drop_campaigns == {}

    assert linked_ids(twitch, pick) == frozenset({GIST_ID, DROP_ID})
    assert_rotates(twitch, pick, alternative, caplog)


def test_catalog_campaign_known_after_a_refresh_cleared_it_still_links(
    monkeypatch, caplog
):
    # A refresh clears the catalog before it reads it again (see
    # twitchdrops_app_known_campaigns); the channel's last check still names
    # the catalog campaign.
    twitch, pick, alternative = drop_case()
    twitch.twitchdrops_app_campaigns = {}
    twitch.twitchdrops_app_known_campaigns = {GIST_ID: (CATALOG_NAME, CATALOG_ENDS_AT)}

    assert linked_ids(twitch, pick) == frozenset({GIST_ID, DROP_ID})
    assert_rotates(twitch, pick, alternative, caplog)


def test_catalog_campaign_unknown_everywhere_is_no_link(monkeypatch, caplog):
    twitch, pick, alternative = drop_case()
    twitch.twitchdrops_app_campaigns = {}
    twitch.twitchdrops_app_known_campaigns = {}

    assert_no_stall_clock(twitch, pick, alternative, caplog)


@pytest.mark.parametrize("source", ["active", "inventory"])
def test_two_drop_campaigns_of_the_same_name_and_end_are_no_link(
    monkeypatch, caplog, source
):
    # Another game's campaign of the same name ends at the same second: the
    # catalog campaign can't be told to be either, so neither's rows judge
    # the channel.
    twitch, pick, alternative = drop_case(source=source)
    twitch.active_drop_campaigns["other-game"] = [
        {"id": "drop-campaign-other", "name": DROP_NAME, "channels": []}
    ]
    twitch.active_drop_campaign_deadlines["drop-campaign-other"] = DROP_END
    twitch.drop_inventory_progress["other-game"] = (
        progress_row("drop-campaign-other", name=DROP_NAME),
    )

    assert_no_stall_clock(twitch, pick, alternative, caplog)


def test_same_campaign_in_every_source_is_one_link(monkeypatch, caplog):
    twitch, pick, alternative = drop_case(source="inventory")
    active, _, _ = drop_case(source="active")
    discovered, _, _ = drop_case(source="discovered")
    twitch.active_drop_campaigns = active.active_drop_campaigns
    twitch.active_drop_campaign_deadlines = active.active_drop_campaign_deadlines
    twitch.discovered_open_drop_campaigns = discovered.discovered_open_drop_campaigns

    assert linked_ids(twitch, pick) == frozenset({GIST_ID, DROP_ID})
    assert_rotates(twitch, pick, alternative, caplog)


def test_next_inventory_read_replaces_the_campaigns_it_links_by(monkeypatch):
    # A full read that no longer lists the campaign in progress (finished,
    # or left the inventory) leaves nothing of it to link to.
    twitch, pick, _alternative = drop_case(source="inventory")
    assert linked_ids(twitch, pick) == frozenset({GIST_ID, DROP_ID})

    twitch._Twitch__cache_drop_inventory_progress({"dropCampaignsInProgress": []})

    assert twitch.drop_inventory_campaign_ends == {}
    assert linked_ids(twitch, pick) == frozenset({GIST_ID})


def test_twitch_campaign_id_resolved_directly_links_nothing_more(monkeypatch):
    # A check that resolved Twitch's own ID needs no link, even if a catalog
    # entry carried that ID with the name and end of another campaign.
    twitch, pick, _alternative = drop_case()
    twitch.twitchdrops_app_campaigns[slug(GENERIC)][0]["id"] = DROP_ID
    twitch.active_drop_campaigns[slug(GO)][0]["name"] = "Another campaign"
    twitch.active_drop_campaigns["other-game"] = [
        {"id": "drop-campaign-other", "name": DROP_NAME, "channels": []}
    ]
    twitch.active_drop_campaign_deadlines["drop-campaign-other"] = DROP_END
    pick.stream.campaigns_ids = [DROP_ID]

    assert linked_ids(twitch, pick) == frozenset({DROP_ID})


def test_category_replacement_on_the_catalog_campaign_is_an_alternative(
    monkeypatch, caplog
):
    # A Pokémon GO category channel whose own check also fell back to the
    # catalog campaign stands for the stalled Drop campaign too.
    twitch, pick, alternative = drop_case()
    alternative.stream.campaigns_ids = [GIST_ID]
    twitch.twitchdrops_app_known_campaigns = {GIST_ID: (CATALOG_NAME, CATALOG_ENDS_AT)}

    assert_rotates(twitch, pick, alternative, caplog)


def test_reward_record_link_is_unchanged(monkeypatch):
    # The watch-reward link still finds the record by the catalog
    # campaign's name and end time, and no Drop campaign links then.
    record = go_and_unite_record()
    twitch, pick, _alternative = drop_case(records={record["id"]: record})
    twitch.twitchdrops_app_campaigns[slug(GENERIC)][0]["name"] = "Pokemon Evolutions"

    assert linked_ids(twitch, pick) == frozenset({GIST_ID, record["id"]})


def test_twitch_is_built_without_the_drop_campaign_state(monkeypatch):
    # Twitch objects built with __new__ (as stall tests do) lack the
    # evaluation's state: no link, no error.
    twitch, pick, _alternative = drop_case()
    for name in (
        "active_drop_campaigns",
        "active_drop_campaign_deadlines",
        "discovered_open_drop_campaigns",
        "drop_inventory_campaign_ends",
    ):
        if hasattr(twitch, name):
            delattr(twitch, name)
    assert isinstance(twitch, Twitch)

    assert linked_ids(twitch, pick) == frozenset({GIST_ID})
