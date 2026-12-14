"""The Drop badge catalog's filter on quests that count in several
categories (#557).

A quest's entity names one category as its game, the first. A badge reward's
catalog entry names the category it was listed under, which can be another
category the drop counts in: the filter looks the drop up under each of
them, on the sync's entity and on a view of any one category alike.
"""

from TwitchChannelPointsMiner.classes.entities.Campaign import Campaign
from TwitchChannelPointsMiner.classes.entities.RewardCampaign import (
    campaign_from_reward_groups,
    in_reward_category,
)
from TwitchChannelPointsMiner.classes.Twitch import Twitch

FIRST = {"id": "777", "displayName": "Example Game", "__typename": "Game"}
SECOND = {"id": "888", "displayName": "Other Game", "__typename": "Game"}
BADGE = "Quest Badge"


def badge_group(group_id, categories):
    """A one-time watch group whose reward is the badge BADGE."""
    return {
        "id": group_id,
        "name": f"{group_id} name",
        "track": None,
        "lane": None,
        "progressCriteria": {
            "requirementType": "WATCH",
            "requirements": {"minutesWatched": 60, "subs": None},
            "isRepeatable": False,
            "repeatableConfig": None,
            "channels": None,
            "categories": categories,
        },
        "rewards": [{"id": f"{group_id}-reward", "name": BADGE}],
        "self": {
            "status": "IN_PROGRESS",
            "currentMinutesWatched": 5,
            "currentSubs": 0,
            "grantCount": 0,
            "nextEligibleAt": None,
            "currentWindow": None,
        },
    }


def quest(*groups):
    return campaign_from_reward_groups(
        {
            "id": "quest-1",
            "name": "Launch Celebration",
            "startAt": "2020-01-01T00:00:00Z",
            "endAt": "2099-01-01T00:00:00Z",
            "game": None,
            "rewardGroups": list(groups),
        }
    )


def catalog_entry(category, badge=BADGE, watch_eligible=True):
    """A badge reward as DropBadgeCatalog.confirmed_badge_rewards gives it,
    listed under category, with no campaign name to match by."""
    return {
        "game_slug": Twitch.__new__(Twitch)._Twitch__slugify(category["displayName"]),
        "game": category["displayName"],
        "campaign": "",
        "reward_name": badge,
        "badge_names": [badge],
        "watch_eligible": watch_eligible,
    }


def filtering_twitch(catalog, owned):
    twitch = Twitch.__new__(Twitch)
    twitch.drop_badge_rewards = catalog
    twitch.available_badge_names = set(owned)
    twitch.log_drop_checks = False
    # Each category has its own slug, or the tests would pass whichever
    # category the filter matched under.
    assert [catalog_entry(c)["game_slug"] for c in (FIRST, SECOND)] == [
        "example-game",
        "other-game",
    ]
    return twitch


def synced(converted, catalog, owned):
    """The quest's entity, as the campaign sync keeps it, after the badge
    catalog's filter: the ids of the drops it kept."""
    twitch = filtering_twitch(catalog, owned)
    campaign = Campaign(converted)
    # The entity names the first category as its game, not the one the
    # catalog lists the badge under.
    assert campaign.game["id"] == FIRST["id"]
    assert campaign.drops, "the quest has no drop to filter"
    twitch._Twitch__remove_ineligible_badge_drops([campaign])
    return [drop.id for drop in campaign.drops]


def test_sync_drops_an_owned_badge_of_a_drop_in_both_categories():
    converted = quest(badge_group("both", [FIRST, SECOND]))

    assert synced(converted, [catalog_entry(SECOND)], {BADGE}) == []


def test_sync_drops_an_owned_badge_of_a_drop_only_in_the_second_category():
    converted = quest(
        badge_group("first", [FIRST]),
        badge_group("second", [SECOND]),
    )
    # A badge of the first game the account does not own keeps "first";
    # the second's badge is owned.
    catalog = [catalog_entry(FIRST, badge="Some Other Badge"), catalog_entry(SECOND)]

    assert synced(converted, catalog, {BADGE}) == ["first"]


def test_sync_drops_a_non_watch_badge_listed_under_the_second_category():
    converted = quest(badge_group("both", [FIRST, SECOND]))

    assert synced(converted, [catalog_entry(SECOND, watch_eligible=False)], set()) == []


def test_sync_keeps_a_drop_that_does_not_count_in_the_catalog_category():
    # The badge is listed under the second category, and only the other
    # group counts there: a same-named reward of the first is no badge of it.
    converted = quest(
        badge_group("first", [FIRST]),
        badge_group("second", [SECOND]),
    )

    assert synced(converted, [catalog_entry(SECOND)], {BADGE}) == ["first"]


def test_sync_keeps_a_drop_of_the_second_category_from_a_first_category_badge():
    # The entity's game is the first category, which the second group
    # doesn't count in: a badge listed there is no badge of it. The first
    # group's same-named reward is.
    converted = quest(
        badge_group("first", [FIRST]),
        badge_group("second", [SECOND]),
    )

    assert synced(converted, [catalog_entry(FIRST)], {BADGE}) == ["second"]


def test_sync_keeps_an_unowned_badge_of_the_second_category():
    converted = quest(badge_group("both", [FIRST, SECOND]))

    assert synced(converted, [catalog_entry(SECOND)], {"Another Badge"}) == ["both"]


def test_owned_badge_names_are_compared_under_the_category_that_matched():
    # Badge titles can carry the game's name before the reward's (see
    # __reward_name_is_owned): the second category's name, here.
    converted = quest(badge_group("both", [FIRST, SECOND]))

    assert synced(converted, [catalog_entry(SECOND)], {"Other Game Quest Badge"}) == []
    assert synced(converted, [catalog_entry(SECOND)], {"Example Game Quest Badge"}) == [
        "both"
    ]


def test_every_view_judges_a_drop_by_all_its_categories():
    # The per-view paths (the quests-only wildcard pass, the lane-wait
    # check) take out what the sync does: a view of the first category too.
    converted = quest(badge_group("both", [FIRST, SECOND]))
    twitch = filtering_twitch([catalog_entry(SECOND)], {BADGE})

    for category in (FIRST, SECOND):
        view = in_reward_category(converted, category)
        assert [drop["id"] for drop in view["timeBasedDrops"]] == ["both"]
        kept = twitch._Twitch__without_badge_skipped_drops(view)
        assert kept["timeBasedDrops"] == []

        entity_view = Campaign(converted).in_reward_category(category)
        assert [
            twitch._Twitch__drop_badge_skip_reason(entity_view, drop)
            for drop in entity_view.drops
        ] == ["owned badge"]


def test_a_drop_campaign_is_judged_by_its_game_alone():
    # A Drop campaign has no reward categories: its game decides, as before.
    twitch = filtering_twitch([catalog_entry(SECOND)], {BADGE})
    converted = quest(badge_group("both", [FIRST, SECOND]))
    campaign = Campaign(converted)
    campaign.reward_categories = []
    campaign.reward_drop_category_ids = {}

    assert [
        twitch._Twitch__drop_badge_skip_reason(campaign, drop)
        for drop in campaign.drops
    ] == [None]
    campaign.game = SECOND
    assert [
        twitch._Twitch__drop_badge_skip_reason(campaign, drop)
        for drop in campaign.drops
    ] == ["owned badge"]
