"""Pool rewards of reward campaigns (quests) (#358).

A pool reward ("POOL" distributionType) grants one of several things: a
themed Poke Ball that holds one Pokemon badge, a chest of badges or of
emotes. The campaign details lookup asks for a pool's contents, which tell a
badge pool from an item pool and name the reward in reports. The channel
listing is a persisted query whose pool fields are not known, so contents
seen once are remembered by reward ID.
"""

import copy
import json
from datetime import datetime

import pytest

from TwitchChannelPointsMiner.classes.entities import (
    RewardCampaign as reward_campaign_module,
)
from TwitchChannelPointsMiner.classes.entities.Drop import Drop
from TwitchChannelPointsMiner.classes.Settings import Settings
from TwitchChannelPointsMiner.classes.entities.RewardCampaign import (
    REWARD_GROUP_KEY,
    campaign_from_reward_groups,
    clear_remembered_pool_contents,
)
from TwitchChannelPointsMiner.constants import GQLOperations

NOW = datetime(2026, 11, 20, 12, 0, 0)
START_AT = "2026-11-01T00:00:00Z"
END_AT = "2026-12-31T00:00:00Z"

POOL_SELECTION = "pool { rewards { id name thumbnailURL dropDetail { badge { id } } } }"

# A trimmed live RewardCampaignDetails answer from 2026-12-09, keyed by
# campaign ID: two expired quests (public catalog data). The Night Out Poke
# Ball holds one badge; the GTA chests hold six badges, three emotes and
# three badges; Golden Iguana is no pool.
LIVE_ANSWERS = {
    "26547ffd-3b53-474c-b9ba-766fe4dfca83": {
        "data": {
            "dropsCampaign": {
                "id": "26547ffd-3b53-474c-b9ba-766fe4dfca83",
                "name": "Pokémon Night Out Campaign",
                "status": "EXPIRED",
                "startAt": "2026-10-16T17:00:00Z",
                "endAt": "2026-11-23T22:59:59.999Z",
                "game": None,
                "rewardGroups": [
                    {
                        "id": "a19378c9-b78e-11f1-b8d5-0a58a9feac02",
                        "name": "Gastly",
                        "track": "balls#9ff135eb-d0c5-404f-8e37-bffbdcf15436",
                        "lane": None,
                        "progressCriteria": {
                            "requirementType": "WATCH",
                            "requirements": {"minutesWatched": 20, "subs": None},
                            "isRepeatable": True,
                            "repeatableConfig": {
                                "repeatableTimes": 3,
                                "resetIntervalSeconds": 86400,
                                "shouldCompleteAllRepeatsToEarn": True,
                            },
                            "channels": None,
                            "categories": [
                                {
                                    "id": "13332",
                                    "displayName": "Pokémon FireRed/LeafGreen",
                                },
                                {"id": "1329153872", "displayName": "Pokémon Pokopia"},
                            ],
                        },
                        "rewards": [
                            {
                                "id": "59fcee3b-b7b0-11f1-9c20-0a58a9feac02",
                                "name": "Pokémon Night Out Themed Poke Ball",
                                "distributionType": "POOL",
                                "thumbnailURL": "https://static-cdn.jtvnw.net/twitch-quests-assets/REWARD/6fdf13c9-f98f-46cf-ad77-8d6b69557581.png",
                                "pool": {
                                    "rewards": [
                                        {
                                            "id": "5130dfac-b7a5-11f1-93ac-0a58a9feac02",
                                            "name": "Gastly",
                                            "thumbnailURL": "https://static-cdn.jtvnw.net/twitch-quests-assets/REWARD/a2e16350-0781-437f-a3b6-11c1b3db7486.png",
                                            "dropDetail": {
                                                "badge": {"id": "Z2FzdGx5OzE7"}
                                            },
                                        }
                                    ]
                                },
                            }
                        ],
                    }
                ],
            }
        }
    },
    "b7669f9e-c69c-4a9b-a3b2-36266c1bdfc0": {
        "data": {
            "dropsCampaign": {
                "id": "b7669f9e-c69c-4a9b-a3b2-36266c1bdfc0",
                "name": "GTAVI Launch Celebration",
                "status": "EXPIRED",
                "startAt": "2026-11-18T11:00:00Z",
                "endAt": "2026-12-01T07:59:59.999Z",
                "game": None,
                "rewardGroups": [
                    {
                        "id": "2283245e-d15c-11f1-8cdd-0a58a9feac02",
                        "name": "GTA DVD Drops",
                        "track": None,
                        "lane": None,
                        "progressCriteria": {
                            "requirementType": "WATCH",
                            "requirements": {"minutesWatched": 60, "subs": None},
                            "isRepeatable": True,
                            "repeatableConfig": {
                                "repeatableTimes": 6,
                                "resetIntervalSeconds": 86400,
                                "shouldCompleteAllRepeatsToEarn": False,
                            },
                            "channels": None,
                            "categories": [
                                {
                                    "id": "1867279146",
                                    "displayName": "Grand Theft Auto VI",
                                }
                            ],
                        },
                        "rewards": [
                            {
                                "id": "30ccdb02-d162-11f1-a983-0a58a9feac02",
                                "name": "GTA DVD Chest",
                                "distributionType": "POOL",
                                "thumbnailURL": "https://static-cdn.jtvnw.net/twitch-quests-assets/REWARD/default.png",
                                "pool": {
                                    "rewards": [
                                        {
                                            "id": "82ad1427-d161-11f1-a3e2-0a58a9feac02",
                                            "name": "Purple Chain",
                                            "thumbnailURL": "https://static-cdn.jtvnw.net/badges/v1/07fdf1d1-f160-4415-821e-391a90852db6/3",
                                            "dropDetail": {
                                                "badge": {"id": "cHVycGxlLWNoYWluOzE7"}
                                            },
                                        },
                                        {
                                            "id": "5b7790ed-d162-11f1-bc4e-0a58a9feac02",
                                            "name": "Bronze Chain",
                                            "thumbnailURL": "https://static-cdn.jtvnw.net/badges/v1/2e7cf17d-12ba-41cd-8f9d-4d96c5f69d45/3",
                                            "dropDetail": {
                                                "badge": {"id": "YnJvbnplLWNoYWluOzE7"}
                                            },
                                        },
                                        {
                                            "id": "66f9bd8a-d162-11f1-bd0f-0a58a9feac02",
                                            "name": "Silver Chain",
                                            "thumbnailURL": "https://static-cdn.jtvnw.net/badges/v1/b8b5b601-d707-41c9-9fb6-9610280285e6/3",
                                            "dropDetail": {
                                                "badge": {"id": "c2lsdmVyLWNoYWluOzE7"}
                                            },
                                        },
                                        {
                                            "id": "0e103059-134c-11f1-9a02-0a58a9feac02",
                                            "name": "Gold Chain",
                                            "thumbnailURL": "https://static-cdn.jtvnw.net/badges/v1/b7974da7-9af4-4ff6-8029-a9ca95b8b037/3",
                                            "dropDetail": {
                                                "badge": {"id": "Z29sZC1jaGFpbjsxOw=="}
                                            },
                                        },
                                        {
                                            "id": "7a9f91f8-7a78-11f1-bb58-0a58a9feac02",
                                            "name": "Diamond Chain",
                                            "thumbnailURL": "https://static-cdn.jtvnw.net/badges/v1/7498db8a-8085-4262-ac9c-b2d13591b75f/3",
                                            "dropDetail": {
                                                "badge": {
                                                    "id": "ZGlhbW9uZC1jaGFpbjsxOw=="
                                                }
                                            },
                                        },
                                        {
                                            "id": "c1b96ff4-b1f1-11f1-85fb-0a58a9feac02",
                                            "name": "Miami Chain",
                                            "thumbnailURL": "https://static-cdn.jtvnw.net/badges/v1/015f3db0-1a3f-4e4a-970d-bea3adb3a331/3",
                                            "dropDetail": {
                                                "badge": {"id": "bWlhbWktY2hhaW47MTs="}
                                            },
                                        },
                                    ]
                                },
                            }
                        ],
                    },
                    {
                        "id": "676f46f8-d701-11f1-adef-0a58a9feac02",
                        "name": "GTA Sub 1 Emote",
                        "track": None,
                        "lane": None,
                        "progressCriteria": {
                            "requirementType": "SUB",
                            "requirements": {"minutesWatched": None, "subs": 1},
                            "isRepeatable": False,
                            "repeatableConfig": None,
                            "channels": None,
                            "categories": [
                                {
                                    "id": "1867279146",
                                    "displayName": "Grand Theft Auto VI",
                                }
                            ],
                        },
                        "rewards": [
                            {
                                "id": "ade45588-f46b-4f96-8ae6-04f55d691ed0",
                                "name": "GTA Sub Emote Chest",
                                "distributionType": "POOL",
                                "thumbnailURL": "https://static-cdn.jtvnw.net/twitch-quests-assets/REWARD/184e50b2-be7a-43a0-be76-fced343ec286.png",
                                "pool": {
                                    "rewards": [
                                        {
                                            "id": "9ccb8dd4-bc49-11f1-8088-fe672861178e",
                                            "name": "BustedPlz",
                                            "thumbnailURL": "https://static-cdn.jtvnw.net/emoticons/v2/emotesv2_fba1756b9e5f443c9725542b78f93b11/default/dark/3.0",
                                            "dropDetail": None,
                                        },
                                        {
                                            "id": "425b56a4-b929-11f1-b74d-fe672861178e",
                                            "name": "DinoBusted",
                                            "thumbnailURL": "https://static-cdn.jtvnw.net/emoticons/v2/emotesv2_a021fa5191714969829fee79badc0756/default/dark/3.0",
                                            "dropDetail": None,
                                        },
                                        {
                                            "id": "9cbf1b12-bc49-11f1-8088-fe672861178e",
                                            "name": "SabaBusted",
                                            "thumbnailURL": "https://static-cdn.jtvnw.net/emoticons/v2/emotesv2_bcdb69418a044bf982e1fed15c34ce63/default/dark/3.0",
                                            "dropDetail": None,
                                        },
                                    ]
                                },
                            }
                        ],
                    },
                    {
                        "id": "6d363aba-d311-11f1-9179-0a58a9feac02",
                        "name": "GTA Sub 1 Badge",
                        "track": None,
                        "lane": None,
                        "progressCriteria": {
                            "requirementType": "SUB",
                            "requirements": {"minutesWatched": None, "subs": 1},
                            "isRepeatable": False,
                            "repeatableConfig": None,
                            "channels": None,
                            "categories": [
                                {
                                    "id": "1867279146",
                                    "displayName": "Grand Theft Auto VI",
                                }
                            ],
                        },
                        "rewards": [
                            {
                                "id": "17032f56-d321-11f1-89aa-b566a4ef8937",
                                "name": "GTA Sub Badge Chest",
                                "distributionType": "POOL",
                                "thumbnailURL": "https://static-cdn.jtvnw.net/twitch-quests-assets/REWARD/184e50b2-be7a-43a0-be76-fced343ec286.png",
                                "pool": {
                                    "rewards": [
                                        {
                                            "id": "c0373331-d311-11f1-935e-0a58a9feac02",
                                            "name": "Welcome 2 Miami",
                                            "thumbnailURL": "https://static-cdn.jtvnw.net/badges/v1/1c51d343-754e-4fee-a717-ec95cafb5482/3",
                                            "dropDetail": {
                                                "badge": {
                                                    "id": "d2VsY29tZS0yLW1pYW1pOzE7"
                                                }
                                            },
                                        },
                                        {
                                            "id": "b6e5d65b-d311-11f1-810e-0a58a9feac02",
                                            "name": "Scored Big",
                                            "thumbnailURL": "https://static-cdn.jtvnw.net/badges/v1/2acfc5b8-7907-4b05-9b30-e211a93ffc63/3",
                                            "dropDetail": {
                                                "badge": {"id": "c2NvcmVkLWJpZzsxOw=="}
                                            },
                                        },
                                        {
                                            "id": "d02e15ec-d311-11f1-ba7a-0a58a9feac02",
                                            "name": "Bleed Miami",
                                            "thumbnailURL": "https://static-cdn.jtvnw.net/badges/v1/c7b8fc7d-7ebd-46e1-8f57-cc58ce51a9d1/3",
                                            "dropDetail": {
                                                "badge": {"id": "YmxlZWQtbWlhbWk7MTs="}
                                            },
                                        },
                                    ]
                                },
                            }
                        ],
                    },
                    {
                        "id": "c7e4cd08-d18f-11f1-a716-0a58a9feac02",
                        "name": "Ultimate Reward",
                        "track": None,
                        "lane": None,
                        "progressCriteria": {
                            "requirementType": "WATCH",
                            "requirements": {"minutesWatched": 60, "subs": None},
                            "isRepeatable": False,
                            "repeatableConfig": None,
                            "channels": None,
                            "categories": [
                                {
                                    "id": "1867279146",
                                    "displayName": "Grand Theft Auto VI",
                                }
                            ],
                        },
                        "rewards": [
                            {
                                "id": "8aada31e-d18c-11f1-a5bd-0a58a9feac02",
                                "name": "Golden Iguana",
                                "distributionType": "BADGE",
                                "thumbnailURL": "https://static-cdn.jtvnw.net/badges/v1/62c3816a-87d6-4ca0-bce0-fca6bcfa719f/3",
                                "pool": None,
                            }
                        ],
                    },
                ],
            }
        }
    },
}

NIGHT_OUT_ID = "26547ffd-3b53-474c-b9ba-766fe4dfca83"
GTA_ID = "b7669f9e-c69c-4a9b-a3b2-36266c1bdfc0"
POKE_BALL_ID = "59fcee3b-b7b0-11f1-9c20-0a58a9feac02"
DVD_CHEST_ID = "30ccdb02-d162-11f1-a983-0a58a9feac02"
EMOTE_CHEST_ID = "ade45588-f46b-4f96-8ae6-04f55d691ed0"
BADGE_CHEST_ID = "17032f56-d321-11f1-89aa-b566a4ef8937"


@pytest.fixture(autouse=True)
def no_remembered_pools():
    """Each test starts, and leaves, with no pool contents remembered."""
    clear_remembered_pool_contents()
    yield
    clear_remembered_pool_contents()


def answer(campaign_id) -> dict:
    """A copy of a live answer's campaign, running at NOW."""
    campaign = copy.deepcopy(LIVE_ANSWERS[campaign_id]["data"]["dropsCampaign"])
    campaign["startAt"] = START_AT
    campaign["endAt"] = END_AT
    return campaign


def gta_group(name) -> dict:
    """A GTA group by name, earned by an hour of watching (the sub groups
    of the answer ask for a subscription, which the miner does not mine)."""
    group = next(
        group for group in answer(GTA_ID)["rewardGroups"] if group["name"] == name
    )
    group["progressCriteria"]["requirementType"] = "WATCH"
    group["progressCriteria"]["requirements"] = {"minutesWatched": 60, "subs": None}
    return group


def as_campaign(*groups, campaign_id=GTA_ID) -> dict:
    campaign = answer(campaign_id)
    campaign["rewardGroups"] = list(groups)
    return campaign


def listing_shaped(group, pool=None) -> dict:
    """A group as a channel listing sends it: with the account's progress,
    and its rewards' pool as given (null by default)."""
    group = copy.deepcopy(group)
    group["self"] = {
        "status": "IN_PROGRESS",
        "grantCount": 0,
        "currentMinutesWatched": 5,
    }
    for reward in group["rewards"]:
        reward["pool"] = copy.deepcopy(pool)
    return group


def drops_of(campaign) -> list:
    converted = campaign_from_reward_groups(campaign, now=NOW)
    assert converted is not None
    return converted["timeBasedDrops"]


def benefit_of(drop) -> dict:
    assert len(drop["benefitEdges"]) == 1
    return drop["benefitEdges"][0]["benefit"]


def test_details_query_asks_for_pool_contents():
    query = GQLOperations.RewardCampaignDetails["query"]
    assert (
        "rewards { id name distributionType thumbnailURL "
        f"{POOL_SELECTION} }}" in query
    )
    assert query.count("pool {") == 1


def test_single_entry_pool_is_named_after_its_entry():
    """The Night Out Poke Ball holds one badge: the drop's reward is named
    after that badge. Its ID, image and distributionType stay Twitch's, and
    so does the drop's (the group's) name: a quest's report row is keyed
    and reconciled with the inventory's awards by those."""
    campaign = answer(NIGHT_OUT_ID)
    reward = campaign["rewardGroups"][0]["rewards"][0]
    (drop,) = drops_of(campaign)
    benefit = benefit_of(drop)
    assert benefit["name"] == "Gastly"
    assert benefit["imageAssetURL"] == reward["thumbnailURL"]
    assert benefit["imageAssetURL"] != reward["pool"]["rewards"][0]["thumbnailURL"]
    # Twitch's word on how the reward is granted stays as it is.
    assert benefit["distributionType"] == "POOL"
    assert benefit["id"] == POKE_BALL_ID
    assert benefit["pool"] == {
        "kind": "BADGE",
        "rewards": [
            {
                "id": "5130dfac-b7a5-11f1-93ac-0a58a9feac02",
                "name": "Gastly",
                "thumbnailURL": (
                    "https://static-cdn.jtvnw.net/twitch-quests-assets/REWARD/"
                    "a2e16350-0781-437f-a3b6-11c1b3db7486.png"
                ),
                "badgeID": "Z2FzdGx5OzE7",
            }
        ],
    }
    json.dumps(benefit)
    # The group's own name, and its repeat naming, are kept.
    assert drop["name"] == "Gastly (repeat 1 of 3)"
    assert drop[REWARD_GROUP_KEY]["name"] == "Gastly"


def test_single_entry_without_thumbnail():
    campaign = answer(NIGHT_OUT_ID)
    reward = campaign["rewardGroups"][0]["rewards"][0]
    del reward["pool"]["rewards"][0]["thumbnailURL"]
    benefit = benefit_of(drops_of(campaign)[0])
    assert benefit["name"] == "Gastly"
    assert benefit["imageAssetURL"] == reward["thumbnailURL"]
    assert benefit["pool"]["rewards"][0]["thumbnailURL"] is None


def test_badge_pool_names_three_entries_and_how_many_more():
    (drop,) = drops_of(as_campaign(gta_group("GTA DVD Drops")))
    benefit = benefit_of(drop)
    assert benefit["name"] == (
        "GTA DVD Chest (one of 6 badges: Purple Chain, Bronze Chain, "
        "Silver Chain and 3 more)"
    )
    assert benefit["pool"]["kind"] == "BADGE"
    assert len(benefit["pool"]["rewards"]) == 6
    # A pool of several keeps the chest's own image.
    assert benefit["imageAssetURL"] == (
        "https://static-cdn.jtvnw.net/twitch-quests-assets/REWARD/default.png"
    )


def test_badge_pool_of_three_names_them_all():
    benefit = benefit_of(drops_of(as_campaign(gta_group("GTA Sub 1 Badge")))[0])
    assert benefit["name"] == (
        "GTA Sub Badge Chest (one of 3 badges: Welcome 2 Miami, Scored Big, "
        "Bleed Miami)"
    )
    assert benefit["pool"]["kind"] == "BADGE"


def test_emote_pool_is_an_item_pool():
    """Emotes come with dropDetail null: the pool holds items, not badges."""
    benefit = benefit_of(drops_of(as_campaign(gta_group("GTA Sub 1 Emote")))[0])
    assert benefit["name"] == (
        "GTA Sub Emote Chest (one of 3 items: BustedPlz, DinoBusted, SabaBusted)"
    )
    assert benefit["pool"]["kind"] == "ITEM"
    assert [entry["badgeID"] for entry in benefit["pool"]["rewards"]] == [None] * 3


def test_a_null_badge_makes_an_item_pool():
    group = gta_group("GTA Sub 1 Badge")
    group["rewards"][0]["pool"]["rewards"][1]["dropDetail"] = {"badge": None}
    benefit = benefit_of(drops_of(as_campaign(group))[0])
    assert benefit["pool"]["kind"] == "ITEM"
    assert "(one of 3 items: " in benefit["name"]


def test_pool_without_drop_details_is_of_unknown_kind():
    """An answer that leaves dropDetail out doesn't say what the pool holds,
    unless another entry says it is no badge."""
    group = gta_group("GTA Sub 1 Badge")
    del group["rewards"][0]["pool"]["rewards"][2]["dropDetail"]
    benefit = benefit_of(drops_of(as_campaign(group))[0])
    assert benefit["pool"]["kind"] is None
    assert benefit["name"] == (
        "GTA Sub Badge Chest (one of 3: Welcome 2 Miami, Scored Big, Bleed Miami)"
    )

    group["rewards"][0]["pool"]["rewards"][0]["dropDetail"] = None
    benefit = benefit_of(drops_of(as_campaign(group))[0])
    assert benefit["pool"]["kind"] == "ITEM"


@pytest.mark.parametrize(
    "detail",
    [
        {},  # dropDetail asked for without its badge
        {"badge": "Z2FzdGx5OzE7"},  # something other than an object
        "detail",
        [],
    ],
)
def test_entry_that_does_not_say_whether_it_is_a_badge(detail):
    """Only an explicit null dropDetail or badge makes an entry no badge: one
    whose badge is left out, or isn't an object, makes the kind unknown, in
    the answer and as remembered."""
    group = gta_group("GTA Sub 1 Badge")
    group["rewards"][0]["pool"]["rewards"][1]["dropDetail"] = detail
    benefit = benefit_of(drops_of(as_campaign(group))[0])
    assert benefit["pool"]["kind"] is None
    assert "(one of 3: " in benefit["name"]
    assert benefit["pool"]["rewards"][1]["badgeID"] is None

    listing = listing_shaped(group)
    benefit = benefit_of(drops_of(as_campaign(listing))[0])
    assert benefit["pool"]["kind"] is None


def test_long_entry_names_are_cut():
    """An entry name longer than _POOL_ENTRY_NAME_LIMIT is cut to that many
    characters, ending in "...", in the reward's name and its contents, as
    are the remembered contents a listing gets. One at the limit is kept."""
    limit = reward_campaign_module._POOL_ENTRY_NAME_LIMIT
    group = gta_group("GTA Sub 1 Badge")
    entries = group["rewards"][0]["pool"]["rewards"]
    entries[0]["name"] = "W" * (limit * 50)
    entries[1]["name"] = "S" * limit
    cut = "W" * (limit - 3) + "..."
    benefit = benefit_of(drops_of(as_campaign(group))[0])
    assert [entry["name"] for entry in benefit["pool"]["rewards"]] == [
        cut,
        "S" * limit,
        "Bleed Miami",
    ]
    assert benefit["name"] == (
        f"GTA Sub Badge Chest (one of 3 badges: {cut}, {'S' * limit}, " "Bleed Miami)"
    )

    listing = listing_shaped(group)
    remembered = benefit_of(drops_of(as_campaign(listing))[0])
    assert remembered["name"] == benefit["name"]

    # A pool of one is named after its entry, cut the same way.
    (only,) = drops_of(
        as_campaign(listing_shaped(group, pool={"rewards": [entries[0]]}))
    )
    assert benefit_of(only)["name"] == cut


def test_entry_names_are_deduplicated():
    group = gta_group("GTA Sub 1 Badge")
    entries = group["rewards"][0]["pool"]["rewards"]
    entries.append(copy.deepcopy(entries[0]))
    benefit = benefit_of(drops_of(as_campaign(group))[0])
    assert benefit["name"] == (
        "GTA Sub Badge Chest (one of 3 badges: Welcome 2 Miami, Scored Big, "
        "Bleed Miami)"
    )


def test_pool_reward_without_a_name():
    group = gta_group("GTA Sub 1 Badge")
    group["rewards"][0]["name"] = None
    benefit = benefit_of(drops_of(as_campaign(group))[0])
    assert benefit["name"] == (
        "one of 3 badges: Welcome 2 Miami, Scored Big, Bleed Miami"
    )


def today_benefit(reward) -> dict:
    """The benefit a reward got before pool contents were read."""
    return {
        "id": reward.get("id"),
        "name": reward.get("name") or "",
        "distributionType": reward.get("distributionType"),
        "imageAssetURL": reward.get("thumbnailURL"),
    }


def test_rewards_without_a_pool_are_unchanged():
    group = gta_group("Ultimate Reward")
    (drop,) = drops_of(as_campaign(group))
    reward = group["rewards"][0]
    assert reward["pool"] is None
    assert drop["benefitEdges"] == [{"benefit": today_benefit(reward)}]
    assert benefit_of(drop)["name"] == "Golden Iguana"

    # Nor is a reward that sends no pool at all.
    del reward["pool"]
    (drop,) = drops_of(as_campaign(group))
    assert drop["benefitEdges"] == [{"benefit": today_benefit(reward)}]


@pytest.mark.parametrize(
    "pool",
    [
        None,
        "chest",
        [],
        {},
        {"rewards": None},
        {"rewards": "Gastly"},
        {"rewards": []},
        {"rewards": ["Gastly"]},
        {"rewards": [{"id": "x", "name": ""}]},
        {"rewards": [{"id": "x", "name": None}]},
        {"rewards": [{"id": "x", "name": 7}]},
        {"rewards": [{"name": "Gastly"}, {"id": "y"}]},
    ],
)
def test_malformed_pools_are_read_as_no_contents(pool):
    campaign = answer(NIGHT_OUT_ID)
    reward = campaign["rewardGroups"][0]["rewards"][0]
    reward["pool"] = pool
    (drop,) = drops_of(campaign)
    assert drop["benefitEdges"] == [{"benefit": today_benefit(reward)}]
    assert benefit_of(drop)["name"] == "Pokémon Night Out Themed Poke Ball"


def test_group_without_a_name_keeps_the_campaign_name():
    """The drop's name is the group's, else the campaign's, as before: a
    quest's report row is reconciled with the inventory's awards by it, and
    an award of a pool's entry under that name may be another campaign's."""
    campaign = answer(NIGHT_OUT_ID)
    campaign["rewardGroups"][0]["name"] = None
    (drop,) = drops_of(campaign)
    assert drop[REWARD_GROUP_KEY]["name"] == "Pokémon Night Out Campaign"
    assert drop["name"] == "Pokémon Night Out Campaign (repeat 1 of 3)"
    # Its reward is named after the pool's contents all the same.
    assert benefit_of(drop)["name"] == "Gastly"


def test_group_without_a_name_or_a_reward_name_takes_the_campaign_name():
    campaign = answer(NIGHT_OUT_ID)
    group = campaign["rewardGroups"][0]
    group["name"] = ""
    group["rewards"][0]["name"] = None
    group["rewards"][0]["pool"] = None
    (drop,) = drops_of(campaign)
    assert drop[REWARD_GROUP_KEY]["name"] == "Pokémon Night Out Campaign"

    # Nor does a group of two rewards take either's name.
    group["rewards"] = [
        copy.deepcopy(gta_group("Ultimate Reward")["rewards"][0]),
        copy.deepcopy(gta_group("GTA Sub 1 Badge")["rewards"][0]),
    ]
    (drop,) = drops_of(campaign)
    assert drop[REWARD_GROUP_KEY]["name"] == "Pokémon Night Out Campaign"
    assert len(drop["benefitEdges"]) == 2


def test_listing_without_pool_contents_uses_those_of_the_details_answer():
    """The details answer is converted first; a channel listing whose pool
    reward comes without contents then gets the remembered ones."""
    details = answer(NIGHT_OUT_ID)
    drops_of(details)

    group = listing_shaped(details["rewardGroups"][0])
    (drop,) = drops_of(as_campaign(group, campaign_id=NIGHT_OUT_ID))
    benefit = benefit_of(drop)
    assert benefit["name"] == "Gastly"
    assert benefit["pool"]["kind"] == "BADGE"
    assert drop["self"]["currentMinutesWatched"] == 5

    # Not for another reward ID.
    other = copy.deepcopy(group)
    other["rewards"][0]["id"] = "another-reward"
    (drop,) = drops_of(as_campaign(other, campaign_id=NIGHT_OUT_ID))
    assert benefit_of(drop)["name"] == "Pokémon Night Out Themed Poke Ball"
    assert "pool" not in benefit_of(drop)

    # Nor for the same ID on a reward that isn't a pool.
    not_pool = copy.deepcopy(group)
    not_pool["rewards"][0]["distributionType"] = "BADGE"
    (drop,) = drops_of(as_campaign(not_pool, campaign_id=NIGHT_OUT_ID))
    assert benefit_of(drop) == today_benefit(not_pool["rewards"][0])


def test_contents_in_the_answer_win_over_remembered_ones():
    drops_of(answer(NIGHT_OUT_ID))
    group = listing_shaped(
        answer(NIGHT_OUT_ID)["rewardGroups"][0],
        pool={"rewards": [{"id": "h", "name": "Haunter", "dropDetail": None}]},
    )
    (drop,) = drops_of(as_campaign(group, campaign_id=NIGHT_OUT_ID))
    assert benefit_of(drop)["name"] == "Haunter"
    assert benefit_of(drop)["pool"]["kind"] == "ITEM"

    # And are remembered in their place.
    group = listing_shaped(answer(NIGHT_OUT_ID)["rewardGroups"][0])
    (drop,) = drops_of(as_campaign(group, campaign_id=NIGHT_OUT_ID))
    assert benefit_of(drop)["name"] == "Haunter"


def test_remembered_contents_are_copies():
    drops_of(answer(NIGHT_OUT_ID))
    group = listing_shaped(answer(NIGHT_OUT_ID)["rewardGroups"][0])
    (drop,) = drops_of(as_campaign(group, campaign_id=NIGHT_OUT_ID))
    benefit_of(drop)["pool"]["rewards"][0]["name"] = "changed"
    (drop,) = drops_of(as_campaign(group, campaign_id=NIGHT_OUT_ID))
    assert benefit_of(drop)["name"] == "Gastly"


def test_remembered_contents_are_bounded(monkeypatch):
    monkeypatch.setattr(reward_campaign_module, "_POOL_CONTENTS_LIMIT", 2)
    group = gta_group("GTA Sub 1 Badge")
    for reward_id in ["first", "second", "third"]:
        group["rewards"][0]["id"] = reward_id
        drops_of(as_campaign(group))
    remembered = reward_campaign_module._remembered_pool_contents
    assert list(remembered) == ["second", "third"]

    listing = listing_shaped(group)
    listing["rewards"][0]["id"] = "first"
    (drop,) = drops_of(as_campaign(listing))
    assert benefit_of(drop)["name"] == "GTA Sub Badge Chest"

    # Reading one keeps it longest.
    listing["rewards"][0]["id"] = "second"
    drops_of(as_campaign(listing))
    group["rewards"][0]["id"] = "fourth"
    drops_of(as_campaign(group))
    assert list(remembered) == ["second", "fourth"]


def test_reward_id_reused_by_several_groups():
    """The same emote chest is the reward of several sub groups."""
    first = gta_group("GTA Sub 1 Emote")
    second = copy.deepcopy(first)
    second["id"] = "second-emote-group"
    second["name"] = "GTA Sub 2 Emote"
    drops_of(as_campaign(first))
    (drop,) = drops_of(as_campaign(listing_shaped(second)))
    assert benefit_of(drop)["id"] == EMOTE_CHEST_ID
    assert benefit_of(drop)["pool"]["kind"] == "ITEM"
    assert drop["name"] == "GTA Sub 2 Emote"


def test_drop_shows_the_pool_reward_name(monkeypatch):
    # The short log format, which prints the benefit after the drop name.
    monkeypatch.setattr(Settings.logger, "less", True)
    (night_out,) = drops_of(answer(NIGHT_OUT_ID))
    drop = Drop(night_out)
    assert drop.benefit == "Gastly"
    # The image is the Poke Ball's, Twitch's own for the reward.
    assert drop.item_art_url == (
        answer(NIGHT_OUT_ID)["rewardGroups"][0]["rewards"][0]["thumbnailURL"]
    )
    assert str(drop).startswith("Gastly (repeat 1 of 3) (Gastly) ")

    (chest,) = drops_of(as_campaign(gta_group("GTA Sub 1 Emote")))
    assert Drop(chest).benefit == (
        "GTA Sub Emote Chest (one of 3 items: BustedPlz, DinoBusted, SabaBusted)"
    )


def test_report_row_of_a_pool_quest_keeps_its_name_and_image():
    """The report row of a quest drop (Twitch.__drop_variant_entries_from_drop)
    is named after the drop and drawn with the benefit's image, which the
    inventory reconcile matches awards by: both stay as before. Only the
    row's benefit text names the pool's contents."""
    from TwitchChannelPointsMiner.classes.Twitch import Twitch

    campaign = answer(NIGHT_OUT_ID)
    ball = campaign["rewardGroups"][0]["rewards"][0]
    converted = campaign_from_reward_groups(campaign, now=NOW)
    twitch = Twitch.__new__(Twitch)
    twitch.watch_reward_campaigns = {NIGHT_OUT_ID: converted}
    drop = Drop(converted["timeBasedDrops"][0])

    assert twitch._Twitch__drop_variant_entries_from_drop(drop) == [
        {
            "name": "Gastly (repeat 1 of 3)",
            "benefit": "Gastly",
            "item_art_url": ball["thumbnailURL"],
        }
    ]


def catalog_badge(game_slug, game, badge) -> dict:
    """A badge reward as DropBadgeCatalog.confirmed_badge_rewards gives it."""
    return {
        "game_slug": game_slug,
        "game": game,
        "campaign": "",
        "reward_name": badge,
        "badge_names": [badge],
        "watch_eligible": True,
    }


NIGHT_OUT_GASTLY = catalog_badge(
    "pokemon-firered-leafgreen", "Pokémon FireRed/LeafGreen", "Gastly"
)


def badge_filtered(converted, catalog, owned):
    """Run a converted quest, as the campaign entity the miner keeps, through
    the Drop badge catalog's filter. Returns each drop's skip reason before
    the filter ran, and the drops it kept."""
    from TwitchChannelPointsMiner.classes.entities.Campaign import Campaign
    from TwitchChannelPointsMiner.classes.Twitch import Twitch

    twitch = Twitch.__new__(Twitch)
    twitch.drop_badge_rewards = catalog
    twitch.available_badge_names = set(owned)
    campaign = Campaign(converted)
    assert campaign.drops, "the quest has no drop to filter"
    # The catalog entries are scoped to the quest's game (its first category).
    game_slug = twitch._Twitch__slugify(campaign.game["displayName"])
    assert {entry["game_slug"] for entry in catalog} == {game_slug}
    reasons = [
        twitch._Twitch__drop_badge_skip_reason(campaign, drop)
        for drop in campaign.drops
    ]
    twitch._Twitch__remove_ineligible_badge_drops([campaign])
    return reasons, campaign.drops


def test_single_badge_pool_is_checked_as_that_badge():
    """A Poke Ball that holds only the Gastly badge is named "Gastly", so the
    badge catalog recognises it: owned, it is not mined; not owned, it is.
    The drop's own name (with its repeat) matches no badge by itself."""
    converted = campaign_from_reward_groups(answer(NIGHT_OUT_ID), now=NOW)
    (drop,) = converted["timeBasedDrops"]
    assert drop["name"] == "Gastly (repeat 1 of 3)"

    reasons, kept = badge_filtered(
        copy.deepcopy(converted), [NIGHT_OUT_GASTLY], owned={"Gastly"}
    )
    # Recognised by the reward's name, which is the badge's.
    assert reasons == ["owned badge"]
    assert kept == []
    assert benefit_of(drop)["name"] == "Gastly"

    reasons, kept = badge_filtered(
        copy.deepcopy(converted), [NIGHT_OUT_GASTLY], owned={"Haunter"}
    )
    assert reasons == [None]
    assert [kept_drop.id for kept_drop in kept] == [drop["id"]]


def test_several_badge_pool_is_not_checked_as_one_of_its_badges():
    """A chest that can give one of three badges is kept when the account
    owns one of them: its name lists them all and matches none."""
    converted = campaign_from_reward_groups(
        as_campaign(gta_group("GTA Sub 1 Badge")), now=NOW
    )
    (drop,) = converted["timeBasedDrops"]
    assert benefit_of(drop)["pool"]["kind"] == "BADGE"
    assert "Scored Big" in benefit_of(drop)["name"]

    catalog = [
        catalog_badge("grand-theft-auto-vi", "Grand Theft Auto VI", "Scored Big")
    ]
    reasons, kept = badge_filtered(converted, catalog, owned={"Scored Big"})
    assert reasons == [None]
    assert [kept_drop.id for kept_drop in kept] == [drop["id"]]


def test_remembered_contents_feed_the_badge_filter():
    """A listing without pool contents is named from those of the details
    answer, and the badge filter goes by that name: an owned badge is
    skipped though the listing itself only names the Poke Ball. Stale
    remembered contents would decide this too (see _POOL_CONTENTS_LIMIT)."""
    details = answer(NIGHT_OUT_ID)
    drops_of(details)

    group = listing_shaped(details["rewardGroups"][0], pool=None)
    assert group["rewards"][0]["pool"] is None
    assert group["rewards"][0]["name"] == "Pokémon Night Out Themed Poke Ball"
    converted = campaign_from_reward_groups(
        as_campaign(group, campaign_id=NIGHT_OUT_ID), now=NOW
    )
    (drop,) = converted["timeBasedDrops"]
    assert benefit_of(drop)["name"] == "Gastly"

    reasons, kept = badge_filtered(converted, [NIGHT_OUT_GASTLY], owned={"Gastly"})
    assert reasons == ["owned badge"]
    assert kept == []
