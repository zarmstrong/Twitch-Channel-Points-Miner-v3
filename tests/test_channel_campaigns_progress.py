import logging
import threading
from datetime import datetime
from types import SimpleNamespace

from TwitchChannelPointsMiner.classes.entities.Campaign import (
    FINISHED_GROUP_KEY,
    CampaignChannelScope,
    campaign_channel_scope,
    campaign_from_channel_progress,
    campaign_includes_watch_requirement,
)
from TwitchChannelPointsMiner.classes.gql.Errors import (
    GQLResponseErrors,
    RetryError,
    is_persisted_query_not_found,
)
from TwitchChannelPointsMiner.classes.gql.data.response.Error import Error
from TwitchChannelPointsMiner.classes.gql.data.Parser import Parser
from TwitchChannelPointsMiner.classes import Twitch as twitch_module
from TwitchChannelPointsMiner.classes.entities.Campaign import Campaign
from TwitchChannelPointsMiner.classes.entities.Streamer import (
    Streamer,
    StreamerSettings,
)
from TwitchChannelPointsMiner.classes.Twitch import Twitch
from TwitchChannelPointsMiner.utils.AttemptStrategy import ExceptionContext

START_AT = "2026-10-22T16:00:00Z"
END_AT = "2026-11-12T16:59:59.999Z"


def _watch_group(group_id, minutes, reward_id):
    return {
        "id": group_id,
        "name": f"Tier {minutes}",
        "track": None,
        "lane": None,
        "progressCriteria": {
            "requirementType": "WATCH",
            "requirements": {
                "minutesWatched": minutes,
                "subs": None,
                "turboSubs": None,
            },
            "isRepeatable": False,
            "channels": None,
            "categories": [{"id": "game-1", "displayName": "Example Game"}],
        },
        "rewards": [
            {
                "id": reward_id,
                "name": f"Reward {minutes}",
                "distributionType": "DIRECT_ENTITLEMENT",
                "isAccountConnected": True,
            }
        ],
        "self": {
            "status": "IN_PROGRESS",
            "currentMinutesWatched": None,
            "currentSubs": 0,
        },
    }


def _game_wide_campaign():
    return {
        "id": "campaign-game-wide",
        "name": "Synthetic Game Campaign",
        "startAt": START_AT,
        "endAt": END_AT,
        "game": {"id": "game-1", "name": "Example Game", "__typename": "Game"},
        "rewardGroups": [
            _watch_group("group-60", 60, "reward-60"),
            _watch_group("group-120", 120, "reward-120"),
            _watch_group("group-240", 240, "reward-240"),
        ],
    }


def _sub_badge_campaign():
    return {
        "id": "campaign-sub",
        "name": "Synthetic Sub Badge",
        "startAt": START_AT,
        "endAt": END_AT,
        "game": None,
        "rewardGroups": [
            {
                "id": "group-sub",
                "name": "",
                "track": None,
                "lane": None,
                "progressCriteria": {
                    "requirementType": "SUB",
                    "requirements": {"minutesWatched": None, "subs": 1},
                    "isRepeatable": False,
                    "channels": [{"id": "100000001", "__typename": "User"}],
                    "categories": [],
                },
                "rewards": [
                    {
                        "id": "reward-sub",
                        "name": "Synthetic Badge",
                        "distributionType": "DIRECT_ENTITLEMENT",
                        "isAccountConnected": True,
                    }
                ],
                "self": {
                    "status": "IN_PROGRESS",
                    "currentMinutesWatched": None,
                    "currentSubs": 0,
                },
            }
        ],
    }


def _track_group(group_id="group-track"):
    group = _watch_group(group_id, 30, "reward-track")
    group["track"] = {"id": "track-1"}
    return group


def _lane_group(group_id="group-lane"):
    group = _watch_group(group_id, 30, "reward-lane")
    group["lane"] = {"id": "lane-1"}
    return group


def _repeatable_group(group_id="group-repeat"):
    group = _watch_group(group_id, 30, "reward-repeat")
    group["progressCriteria"]["isRepeatable"] = True
    return group


def _track_only_campaign():
    campaign = _game_wide_campaign()
    campaign["id"] = "campaign-track-only"
    campaign["rewardGroups"] = [_track_group()]
    return campaign


def test_game_wide_watch_campaign_converts_every_tier():
    result = campaign_from_channel_progress(_game_wide_campaign())

    assert result["id"] == "campaign-game-wide"
    assert result["name"] == "Synthetic Game Campaign"
    assert result["status"] == "ACTIVE"
    assert result["game"] == {
        "id": "game-1",
        "name": "Example Game",
        "__typename": "Game",
    }
    assert result["startAt"] == START_AT
    assert result["endAt"] == END_AT
    assert "allow" not in result
    assert result["summary"] == {
        "includesMWRequirement": True,
        "includesSubRequirement": False,
    }
    drops = result["timeBasedDrops"]
    assert [drop["requiredMinutesWatched"] for drop in drops] == [60, 120, 240]
    assert [drop["requiredSubs"] for drop in drops] == [0, 0, 0]
    assert [drop["id"] for drop in drops] == ["group-60", "group-120", "group-240"]
    assert drops[0]["name"] == "Tier 60"
    assert drops[0]["startAt"] == START_AT
    assert drops[0]["endAt"] == END_AT
    assert drops[0]["benefitEdges"] == [
        {
            "benefit": {
                "id": "reward-60",
                "name": "Reward 60",
                "distributionType": "DIRECT_ENTITLEMENT",
            }
        }
    ]
    for drop in drops:
        assert "self" not in drop


def _finished_group(status, connected=True, link_url="https://example.test/link"):
    group = _watch_group("group-60", 60, "reward-60")
    group["self"] = {
        "status": status,
        "currentMinutesWatched": 60,
        "currentSubs": 0,
        "grantCount": 0,
    }
    group["rewards"][0].update(
        {
            "distributionType": "CODE",
            "accountLinkURL": link_url,
            "isAccountConnected": connected,
        }
    )
    return group


def test_claimable_group_waiting_for_account_link_is_marked_finished():
    # Fallout 76 "World Pets Watch Drops" (#472): fully watched, but the code
    # reward waits for a game account link, so Twitch never claims it and the
    # inventory never lists the campaign.
    campaign = _game_wide_campaign()
    campaign["rewardGroups"] = [_finished_group("CLAIMABLE", connected=False)]

    [drop] = campaign_from_channel_progress(campaign)["timeBasedDrops"]

    assert drop[FINISHED_GROUP_KEY] == {
        "status": "CLAIMABLE",
        "account_link_url": "https://example.test/link",
    }
    assert "self" not in drop


def test_claimed_groups_are_marked_finished_without_a_link():
    campaign = _game_wide_campaign()
    campaign["rewardGroups"] = [
        _finished_group("CLAIMED"),
        _finished_group("FULFILLED"),
    ]
    campaign["rewardGroups"][1]["id"] = "group-60-b"

    drops = campaign_from_channel_progress(campaign)["timeBasedDrops"]

    assert [drop[FINISHED_GROUP_KEY] for drop in drops] == [
        {"status": "CLAIMED", "account_link_url": None},
        {"status": "FULFILLED", "account_link_url": None},
    ]


def test_claimed_unlinked_reward_has_no_link_to_ask_for():
    # Seen live: a delivered sub badge reports isAccountConnected false with
    # a link URL. Nothing is waiting for that link.
    campaign = _game_wide_campaign()
    campaign["rewardGroups"] = [_finished_group("CLAIMED", connected=False)]

    [drop] = campaign_from_channel_progress(campaign)["timeBasedDrops"]

    assert drop[FINISHED_GROUP_KEY] == {"status": "CLAIMED", "account_link_url": None}


def test_unlinked_reward_without_a_link_url_is_marked_without_one():
    campaign = _game_wide_campaign()
    campaign["rewardGroups"] = [
        _finished_group("CLAIMABLE", connected=False, link_url="")
    ]

    [drop] = campaign_from_channel_progress(campaign)["timeBasedDrops"]

    assert drop[FINISHED_GROUP_KEY] == {
        "status": "CLAIMABLE",
        "account_link_url": None,
    }


def test_unlinked_reward_of_a_type_not_held_for_a_link_has_no_link():
    # Only a CODE reward waits for a game account link. A claimable reward
    # of any other type (or none) is a claim in progress, left to the
    # inventory, whatever it says about the account.
    campaign = _game_wide_campaign()
    direct = _finished_group("CLAIMABLE", connected=False)
    direct["rewards"][0]["distributionType"] = "DIRECT_ENTITLEMENT"
    unknown = _finished_group("CLAIMABLE", connected=False)
    unknown["id"] = "group-unknown"
    unknown["rewards"][0]["distributionType"] = "SOMETHING_NEW"
    missing = _finished_group("CLAIMABLE", connected=False)
    missing["id"] = "group-missing"
    del missing["rewards"][0]["distributionType"]
    campaign["rewardGroups"] = [direct, unknown, missing]

    drops = campaign_from_channel_progress(campaign)["timeBasedDrops"]

    assert [drop[FINISHED_GROUP_KEY] for drop in drops] == [
        {"status": "CLAIMABLE", "account_link_url": None}
    ] * 3


def test_in_progress_and_unknown_statuses_are_not_marked_finished():
    # IN_PROGRESS says nothing reliable (unstarted campaigns report it with
    # null minutes), even with the minutes in.
    in_progress = _finished_group("IN_PROGRESS")
    expired = _finished_group("EXPIRED")
    expired["id"] = "group-expired"
    no_self = _watch_group("group-no-self", 30, "reward-no-self")
    no_self["self"] = None
    campaign = _game_wide_campaign()
    campaign["rewardGroups"] = [in_progress, expired, no_self]

    drops = campaign_from_channel_progress(campaign)["timeBasedDrops"]

    assert len(drops) == 3
    for drop in drops:
        assert FINISHED_GROUP_KEY not in drop


def test_sub_badge_campaign_is_restricted_to_its_channel():
    result = campaign_from_channel_progress(_sub_badge_campaign())

    assert result["game"] == {}
    assert result["allow"] == {"channels": [{"id": "100000001"}]}
    assert result["summary"] == {
        "includesMWRequirement": False,
        "includesSubRequirement": True,
    }
    [drop] = result["timeBasedDrops"]
    assert drop["name"] == "Synthetic Sub Badge"
    assert drop["requiredSubs"] == 1
    assert drop["requiredMinutesWatched"] == 0
    assert "self" not in drop


def test_track_lane_and_repeatable_groups_are_skipped():
    campaign = _game_wide_campaign()
    campaign["rewardGroups"] = [
        _track_group(),
        _lane_group(),
        _repeatable_group(),
        _watch_group("group-kept", 90, "reward-kept"),
    ]

    result = campaign_from_channel_progress(campaign)

    assert [drop["id"] for drop in result["timeBasedDrops"]] == ["group-kept"]


def test_groups_with_other_requirement_types_are_skipped():
    other = _watch_group("group-other", None, "reward-other")
    other["progressCriteria"]["requirementType"] = "CHEER"
    missing = _watch_group("group-missing", None, "reward-missing")
    del missing["progressCriteria"]["requirementType"]
    campaign = _game_wide_campaign()
    campaign["rewardGroups"] = [
        other,
        missing,
        _watch_group("group-kept", 30, "reward-kept"),
    ]

    result = campaign_from_channel_progress(campaign)

    # A kept CHEER group would read as a zero-minute badge.
    assert [drop["id"] for drop in result["timeBasedDrops"]] == ["group-kept"]

    campaign["rewardGroups"] = [other, missing]
    assert campaign_from_channel_progress(campaign) is None


def test_campaign_with_only_skipped_groups_returns_none():
    campaign = _game_wide_campaign()
    campaign["rewardGroups"] = [
        _track_group(),
        _lane_group(),
        _repeatable_group(),
    ]

    assert campaign_from_channel_progress(campaign) is None


def test_bad_date_or_missing_id_returns_none():
    bad_date = _game_wide_campaign()
    bad_date["startAt"] = "not-a-date"
    assert campaign_from_channel_progress(bad_date) is None

    bad_end = _game_wide_campaign()
    bad_end["endAt"] = "2026-13-45T00:00:00Z"
    assert campaign_from_channel_progress(bad_end) is None

    missing_id = _game_wide_campaign()
    del missing_id["id"]
    assert campaign_from_channel_progress(missing_id) is None

    empty_end = _game_wide_campaign()
    empty_end["endAt"] = ""
    assert campaign_from_channel_progress(empty_end) is None

    assert campaign_from_channel_progress(None) is None


def test_converted_campaign_without_channel_list_has_unknown_scope():
    # Twitch sends channels: null for channel-restricted campaigns as well as
    # game-wide ones, so a null list must not read as open to every channel.
    result = campaign_from_channel_progress(_game_wide_campaign())

    assert campaign_channel_scope(result) == (CampaignChannelScope.UNKNOWN, [])


def test_converted_campaign_with_empty_channel_list_has_unknown_scope():
    campaign = _game_wide_campaign()
    for group in campaign["rewardGroups"]:
        group["progressCriteria"]["channels"] = []

    result = campaign_from_channel_progress(campaign)

    assert "allow" not in result
    assert campaign_channel_scope(result) == (CampaignChannelScope.UNKNOWN, [])


def test_converted_campaign_keeps_a_remembered_allow_list():
    twitch = object.__new__(Twitch)
    twitch.known_campaign_scopes = {
        "campaign-game-wide": (CampaignChannelScope.RESTRICTED, ("allowedchannel",))
    }
    result = campaign_from_channel_progress(_game_wide_campaign())

    assert twitch._Twitch__known_campaign_scope("campaign-game-wide", result) == (
        CampaignChannelScope.RESTRICTED,
        ["allowedchannel"],
    )


def test_converted_sub_badge_scope_is_unknown_without_logins():
    result = campaign_from_channel_progress(_sub_badge_campaign())

    assert campaign_channel_scope(result) == (CampaignChannelScope.UNKNOWN, [])


def test_sub_badge_has_no_watch_requirement_summary():
    result = campaign_from_channel_progress(_sub_badge_campaign())

    assert campaign_includes_watch_requirement(result) is False


def test_parser_converts_channel_progress_and_drops_skipped_items():
    response = Parser().parse_drop_channel_campaigns_progress(
        {
            "data": {
                "channelDropCampaignsProgress": [
                    _game_wide_campaign(),
                    _track_only_campaign(),
                ]
            },
            "extensions": {"operationName": "DropChannelCampaignsProgress"},
        }
    )

    assert response.ids == ["campaign-game-wide"]
    assert len(response.campaigns) == 1
    assert response.campaigns[0]["id"] == "campaign-game-wide"
    assert response.campaigns_available is True


def test_parser_distinguishes_null_channel_progress():
    response = Parser().parse_drop_channel_campaigns_progress(
        {
            "data": {"channelDropCampaignsProgress": None},
            "extensions": {"operationName": "DropChannelCampaignsProgress"},
        }
    )

    assert response.ids == []
    assert response.campaigns == []
    assert response.campaigns_available is False


def _twitch_with_gql(gql):
    twitch = Twitch.__new__(Twitch)
    twitch.campaign_lookup_unavailable = False
    twitch.unevaluated_category_slugs = set()
    twitch.gql = gql
    twitch.log_drop_checks = False
    return twitch


def _listing_response(campaign_id):
    return SimpleNamespace(
        campaigns=[{"id": campaign_id, "listing": True}], campaigns_available=True
    )


def test_channel_campaigns_prefer_channel_progress_over_listing():
    progress_campaigns = [{"id": "progress-campaign"}]
    listing_calls = []

    def listing(channel_id):
        listing_calls.append(channel_id)
        return _listing_response("listing-campaign")

    twitch = _twitch_with_gql(
        SimpleNamespace(
            get_channel_drop_campaigns_progress=lambda channel_id: SimpleNamespace(
                campaigns=progress_campaigns, campaigns_available=True
            ),
            get_available_drops=listing,
        )
    )

    result = twitch._Twitch__get_campaigns_from_channel_id("1")

    assert result == (progress_campaigns, True, True)
    assert listing_calls == []


def test_channel_campaigns_fall_back_to_listing_on_retry_error():
    twitch = _twitch_with_gql(
        SimpleNamespace(
            get_channel_drop_campaigns_progress=lambda channel_id: (
                _raise(RetryError("DropChannelCampaignsProgress", []))
            ),
            get_available_drops=lambda channel_id: _listing_response(
                "listing-campaign"
            ),
        )
    )

    campaigns, available, answered = twitch._Twitch__get_campaigns_from_channel_id("1")

    assert campaigns == [{"id": "listing-campaign", "listing": True}]
    assert available is True
    assert answered is True


def test_channel_campaigns_fall_back_to_listing_when_progress_has_no_list():
    twitch = _twitch_with_gql(
        SimpleNamespace(
            get_channel_drop_campaigns_progress=lambda channel_id: SimpleNamespace(
                campaigns=[], campaigns_available=False
            ),
            get_available_drops=lambda channel_id: _listing_response(
                "listing-campaign"
            ),
        )
    )

    campaigns, available, answered = twitch._Twitch__get_campaigns_from_channel_id("1")

    assert campaigns == [{"id": "listing-campaign", "listing": True}]
    assert available is True
    assert answered is True


def test_channel_campaigns_use_listing_when_gql_lacks_progress_method():
    twitch = _twitch_with_gql(
        SimpleNamespace(
            get_available_drops=lambda channel_id: _listing_response(
                "listing-campaign"
            ),
        )
    )

    campaigns, available, answered = twitch._Twitch__get_campaigns_from_channel_id("1")

    assert campaigns == [{"id": "listing-campaign", "listing": True}]
    assert available is True
    assert answered is True


def test_channel_campaigns_log_progress_failure_at_debug(caplog):
    twitch = _twitch_with_gql(
        SimpleNamespace(
            get_channel_drop_campaigns_progress=lambda channel_id: (
                _raise(RetryError("DropChannelCampaignsProgress", []))
            ),
            get_available_drops=lambda channel_id: _listing_response(
                "listing-campaign"
            ),
        )
    )
    twitch.log_drop_checks = True

    with caplog.at_level(logging.DEBUG):
        twitch._Twitch__get_campaigns_from_channel_id("1")

    assert "unable to load channel campaign progress for 1" in caplog.text


def _raise(error):
    raise error


def _persisted_query_not_found(message="PersistedQueryNotFound"):
    return RetryError(
        "DropChannelCampaignsProgress",
        [
            ExceptionContext(
                GQLResponseErrors(
                    "DropChannelCampaignsProgress",
                    [Error(False, message)],
                ),
                None,
            )
        ],
    )


def test_persisted_query_not_found_is_detected_inside_a_retry_error():
    assert is_persisted_query_not_found(_persisted_query_not_found())
    assert is_persisted_query_not_found(
        _persisted_query_not_found("persistedQueryNotFound: unknown hash")
    )
    assert not is_persisted_query_not_found(
        _persisted_query_not_found("service timeout")
    )
    assert not is_persisted_query_not_found(_persisted_query_not_found(None))
    assert not is_persisted_query_not_found(RetryError("x", []))
    assert not is_persisted_query_not_found(ValueError("PersistedQueryNotFound"))


def _twitch_with_unknown_progress_hash(progress_calls):
    def progress(channel_id):
        progress_calls.append(channel_id)
        raise _persisted_query_not_found()

    return _twitch_with_gql(
        SimpleNamespace(
            get_channel_drop_campaigns_progress=progress,
            get_available_drops=lambda channel_id: _listing_response(
                "listing-campaign"
            ),
        )
    )


def test_channel_progress_query_stops_after_persisted_query_not_found(caplog):
    progress_calls = []
    # Built without __init__, so this also covers the attribute never being set.
    twitch = _twitch_with_unknown_progress_hash(progress_calls)

    with caplog.at_level(logging.WARNING):
        first = twitch._Twitch__get_campaigns_from_channel_id("1")
        second = twitch._Twitch__get_campaigns_from_channel_id("2")

    listing = [{"id": "listing-campaign", "listing": True}]
    assert first == (listing, True, True)
    assert second == (listing, True, True)
    assert progress_calls == ["1"]
    assert twitch.channel_progress_query_retired_until is not None
    assert caplog.text.count("no longer recognizes") == 1


def test_channel_progress_query_is_tried_again_after_the_retry_window(
    monkeypatch, caplog
):
    now = [1000.0]
    monkeypatch.setattr(twitch_module.time, "time", lambda: now[0])
    progress_calls = []
    twitch = _twitch_with_unknown_progress_hash(progress_calls)

    with caplog.at_level(logging.WARNING):
        twitch._Twitch__get_campaigns_from_channel_id("1")
        now[0] += twitch_module.CHANNEL_PROGRESS_QUERY_RETRY_SECONDS - 1
        twitch._Twitch__get_campaigns_from_channel_id("2")
        now[0] += 1
        twitch._Twitch__get_campaigns_from_channel_id("3")

    assert progress_calls == ["1", "3"]
    assert caplog.text.count("no longer recognizes") == 2
    assert twitch.channel_progress_query_retired_until == (
        now[0] + twitch_module.CHANNEL_PROGRESS_QUERY_RETRY_SECONDS
    )


def test_concurrent_persisted_query_not_found_warns_once(caplog):
    # Both checks are past the retired check before either fails.
    both_sent = threading.Barrier(2, timeout=5)

    def progress(channel_id):
        both_sent.wait()
        raise _persisted_query_not_found()

    twitch = _twitch_with_gql(
        SimpleNamespace(
            get_channel_drop_campaigns_progress=progress,
            get_available_drops=lambda channel_id: _listing_response(
                "listing-campaign"
            ),
        )
    )
    results = []

    def check(channel_id):
        results.append(twitch._Twitch__get_campaigns_from_channel_id(channel_id))

    with caplog.at_level(logging.WARNING):
        threads = [threading.Thread(target=check, args=(str(i),)) for i in (1, 2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

    assert len(results) == 2
    assert caplog.text.count("no longer recognizes") == 1


def test_channel_progress_query_keeps_running_after_other_errors():
    progress_calls = []

    def progress(channel_id):
        progress_calls.append(channel_id)
        raise RetryError("DropChannelCampaignsProgress", [])

    twitch = _twitch_with_gql(
        SimpleNamespace(
            get_channel_drop_campaigns_progress=progress,
            get_available_drops=lambda channel_id: _listing_response(
                "listing-campaign"
            ),
        )
    )

    twitch._Twitch__get_campaigns_from_channel_id("1")
    twitch._Twitch__get_campaigns_from_channel_id("2")

    assert progress_calls == ["1", "2"]
    assert getattr(twitch, "channel_progress_query_retired_until", None) is None


LISTING_END_AT = "2099-01-01T00:00:00Z"


def _claimed_listing_campaign(campaign_id, statuses):
    campaign = _game_wide_campaign()
    campaign["id"] = campaign_id
    # A running campaign: a listing of one that ended is not recorded.
    campaign["endAt"] = LISTING_END_AT
    campaign["rewardGroups"] = []
    for index, status in enumerate(statuses):
        group = _finished_group(status, connected=False)
        group["id"] = f"group-claimed-{index}"
        group["rewards"][0]["id"] = f"reward-claimed-{index}"
        campaign["rewardGroups"].append(group)
    return campaign_from_channel_progress(campaign)


def _listing_twitch(campaigns, completed=()):
    twitch = _twitch_with_gql(
        SimpleNamespace(
            get_channel_drop_campaigns_progress=lambda channel_id: SimpleNamespace(
                campaigns=campaigns, campaigns_available=True
            ),
        )
    )
    twitch.completed_drop_campaigns = set(completed)
    return twitch


def test_listing_with_every_group_claimed_counts_the_campaign_completed():
    twitch = _listing_twitch([_claimed_listing_campaign("campaign-a", ["CLAIMED"])])

    twitch._Twitch__get_campaigns_from_channel_id("1")

    assert "campaign-a" in twitch.completed_drop_campaigns


def test_listing_with_claimed_and_fulfilled_groups_counts_the_campaign_completed():
    twitch = _listing_twitch(
        [_claimed_listing_campaign("campaign-b", ["CLAIMED", "FULFILLED"])]
    )

    twitch._Twitch__get_campaigns_from_channel_id("1")

    assert "campaign-b" in twitch.completed_drop_campaigns


def test_listing_with_one_claimable_group_does_not_count_the_campaign_completed():
    # A CLAIMABLE drop waits for a game account link, which can lapse.
    twitch = _listing_twitch(
        [_claimed_listing_campaign("campaign-c", ["CLAIMED", "CLAIMABLE"])]
    )

    twitch._Twitch__get_campaigns_from_channel_id("1")

    assert "campaign-c" not in twitch.completed_drop_campaigns


def test_listing_with_an_in_progress_group_does_not_count_the_campaign_completed():
    twitch = _listing_twitch(
        [_claimed_listing_campaign("campaign-d", ["CLAIMED", "IN_PROGRESS"])]
    )

    twitch._Twitch__get_campaigns_from_channel_id("1")

    assert "campaign-d" not in twitch.completed_drop_campaigns


def _listing_with_extra_group(extra_group):
    campaign = _game_wide_campaign()
    campaign["id"] = "campaign-mixed"
    campaign["endAt"] = LISTING_END_AT
    campaign["rewardGroups"] = [_finished_group("CLAIMED", connected=False)]
    campaign["rewardGroups"].append(extra_group)
    return campaign_from_channel_progress(campaign)


def _claimed_self(group, status):
    group["self"] = {
        "status": status,
        "currentMinutesWatched": 0,
        "currentSubs": 0,
        "grantCount": 0,
    }
    return group


def test_listing_with_an_unfinished_track_group_does_not_count_the_campaign_completed():
    # The track group is left out of timeBasedDrops, so every drop that is
    # left reads as claimed. The campaign is still not finished.
    track_group = _claimed_self(
        _watch_group("group-track", 120, "reward-track"), "IN_PROGRESS"
    )
    track_group["track"] = {"id": "track-1"}
    listing = _listing_with_extra_group(track_group)
    assert [drop["id"] for drop in listing["timeBasedDrops"]] == ["group-60"]
    twitch = _listing_twitch([listing])

    twitch._Twitch__get_campaigns_from_channel_id("1")

    assert "campaign-mixed" not in twitch.completed_drop_campaigns


def test_listing_with_an_unfinished_other_requirement_group_does_not_count_the_campaign_completed():
    other_group = _claimed_self(
        _watch_group("group-other", 0, "reward-other"), "IN_PROGRESS"
    )
    other_group["progressCriteria"]["requirementType"] = "CHEER"
    twitch = _listing_twitch([_listing_with_extra_group(other_group)])

    twitch._Twitch__get_campaigns_from_channel_id("1")

    assert "campaign-mixed" not in twitch.completed_drop_campaigns


def test_listing_with_a_claimed_repeatable_group_does_not_count_the_campaign_completed():
    # A repeatable group can be earned again after it is claimed.
    repeatable_group = _claimed_self(
        _watch_group("group-repeat", 30, "reward-repeat"), "CLAIMED"
    )
    repeatable_group["progressCriteria"]["isRepeatable"] = True
    twitch = _listing_twitch([_listing_with_extra_group(repeatable_group)])

    twitch._Twitch__get_campaigns_from_channel_id("1")

    assert "campaign-mixed" not in twitch.completed_drop_campaigns


def test_listing_with_a_claimed_track_group_counts_the_campaign_completed():
    track_group = _claimed_self(
        _watch_group("group-track", 120, "reward-track"), "CLAIMED"
    )
    track_group["track"] = {"id": "track-1"}
    twitch = _listing_twitch([_listing_with_extra_group(track_group)])

    twitch._Twitch__get_campaigns_from_channel_id("1")

    assert "campaign-mixed" in twitch.completed_drop_campaigns


def test_claimed_listing_keeps_previously_completed_campaigns():
    twitch = _listing_twitch(
        [_claimed_listing_campaign("campaign-e", ["CLAIMED"])],
        completed=["campaign-old"],
    )

    twitch._Twitch__get_campaigns_from_channel_id("1")

    assert twitch.completed_drop_campaigns == {"campaign-old", "campaign-e"}


def _remember_listing(twitch, statuses, order):
    twitch._Twitch__remember_claimed_listed_campaigns(
        [_claimed_listing_campaign("campaign-reopen", statuses)], (0.0, order)
    )


def test_newer_listing_with_an_unfinished_drop_withdraws_the_completion():
    # Twitch extended the campaign with a new drop. No inventory evidence:
    # only the newer listing says the campaign is open again.
    # The channel's campaign sync still holds a watchable drop of it.
    streamer = _drops_streamer("reopen_channel", "Example Game", "campaign-reopen")
    twitch = _listing_twitch([])
    _remember_listing(twitch, ["CLAIMED"], 1)
    assert "campaign-reopen" in twitch.completed_drop_campaigns
    assert (
        streamer.drops_condition(completed_campaign_ids=twitch.completed_drop_campaigns)
        is False
    )

    _remember_listing(twitch, ["CLAIMED", "IN_PROGRESS"], 2)

    assert "campaign-reopen" not in twitch.completed_drop_campaigns
    assert (
        streamer.drops_condition(completed_campaign_ids=twitch.completed_drop_campaigns)
        is True
    )


def test_listing_completion_comes_back_after_the_new_drop_is_claimed():
    twitch = _listing_twitch([])
    _remember_listing(twitch, ["CLAIMED"], 1)
    _remember_listing(twitch, ["CLAIMED", "IN_PROGRESS"], 2)

    _remember_listing(twitch, ["CLAIMED", "CLAIMED"], 3)

    assert "campaign-reopen" in twitch.completed_drop_campaigns


def test_older_unfinished_listing_does_not_withdraw_a_newer_completion():
    twitch = _listing_twitch([])
    _remember_listing(twitch, ["CLAIMED", "CLAIMED"], 2)

    _remember_listing(twitch, ["CLAIMED", "IN_PROGRESS"], 1)

    assert "campaign-reopen" in twitch.completed_drop_campaigns


def test_older_claimed_listing_does_not_undo_a_newer_withdrawal():
    twitch = _listing_twitch([])
    _remember_listing(twitch, ["CLAIMED"], 1)
    _remember_listing(twitch, ["CLAIMED", "IN_PROGRESS"], 3)

    _remember_listing(twitch, ["CLAIMED"], 2)

    assert "campaign-reopen" not in twitch.completed_drop_campaigns


def test_listing_does_not_withdraw_a_completion_the_inventory_made():
    # The inventory said so first: only the inventory takes it back.
    twitch = _listing_twitch([], completed=["campaign-reopen"])
    _remember_listing(twitch, ["CLAIMED"], 1)

    _remember_listing(twitch, ["CLAIMED", "IN_PROGRESS"], 2)

    assert "campaign-reopen" in twitch.completed_drop_campaigns


def _inventory_completes(twitch, campaign_id):
    twitch.log_drop_checks = False
    twitch._Twitch__merge_completed_drop_campaigns(
        {
            "dropCampaignsInProgress": [
                {
                    "id": campaign_id,
                    "timeBasedDrops": [
                        {
                            "id": f"{campaign_id}-drop",
                            "requiredMinutesWatched": 10,
                            "self": {
                                "dropInstanceID": "instance-1",
                                "isClaimed": True,
                                "currentMinutesWatched": 10,
                            },
                        }
                    ],
                }
            ]
        }
    )


def test_listing_does_not_withdraw_a_listing_completion_the_inventory_later_backs():
    # A listing completed the campaign first, then the inventory reported it
    # completed too: a newer unfinished listing must leave it completed.
    twitch = _listing_twitch([])
    _remember_listing(twitch, ["CLAIMED"], 1)
    _inventory_completes(twitch, "campaign-reopen")

    _remember_listing(twitch, ["CLAIMED", "IN_PROGRESS"], 2)

    assert "campaign-reopen" in twitch.completed_drop_campaigns


def _inventory_reopens(twitch, campaign_id):
    twitch._Twitch__merge_completed_drop_campaigns(
        {
            "completedRewardCampaigns": [],
            "dropCampaignsInProgress": [
                {
                    "id": campaign_id,
                    "timeBasedDrops": [
                        {
                            "id": f"{campaign_id}-new-drop",
                            "requiredMinutesWatched": 10,
                            "self": {
                                "dropInstanceID": None,
                                "isClaimed": False,
                                "currentMinutesWatched": 3,
                            },
                        }
                    ],
                }
            ],
        }
    )


def test_listing_owns_a_completion_it_re_adds_after_an_inventory_reopen():
    # The inventory completed the campaign, then reopened it. A claimed
    # listing puts the id back, so a newer unfinished listing can take it out.
    twitch = _listing_twitch([])
    _inventory_completes(twitch, "campaign-reopen")
    _remember_listing(twitch, ["CLAIMED"], 1)
    _inventory_reopens(twitch, "campaign-reopen")
    assert "campaign-reopen" not in twitch.completed_drop_campaigns
    _remember_listing(twitch, ["CLAIMED", "CLAIMED"], 2)
    assert "campaign-reopen" in twitch.completed_drop_campaigns

    _remember_listing(twitch, ["CLAIMED", "CLAIMED", "IN_PROGRESS"], 3)

    assert "campaign-reopen" not in twitch.completed_drop_campaigns


def _ended_listing_campaign(campaign_id):
    listing = _claimed_listing_campaign(campaign_id, ["CLAIMED"])
    listing["endAt"] = END_AT
    return listing


def test_listing_records_of_ended_campaigns_are_pruned(monkeypatch):
    twitch = _listing_twitch([])
    _remember_listing(twitch, ["CLAIMED"], 1)
    assert "campaign-reopen" in twitch.listing_campaign_claims
    # Long after the campaign ended, the next listing prunes its record, and
    # the completion the listing owned goes with it: nothing watches the
    # campaign any more, and no record is left to take it back.
    monkeypatch.setattr(twitch_module, "utc_now", lambda: datetime(2099, 2, 1, 0, 0, 0))

    twitch._Twitch__remember_claimed_listed_campaigns(
        [_claimed_listing_campaign("campaign-other", ["IN_PROGRESS"])], (0.0, 2)
    )

    assert "campaign-reopen" not in twitch.listing_campaign_claims
    assert "campaign-reopen" not in twitch.completed_drop_campaigns


def test_pruning_keeps_a_completion_the_inventory_backs(monkeypatch):
    twitch = _listing_twitch([], completed=["campaign-reopen"])
    _remember_listing(twitch, ["CLAIMED"], 1)
    monkeypatch.setattr(twitch_module, "utc_now", lambda: datetime(2099, 2, 1, 0, 0, 0))

    twitch._Twitch__remember_claimed_listed_campaigns(
        [_claimed_listing_campaign("campaign-other", ["IN_PROGRESS"])], (0.0, 2)
    )

    assert "campaign-reopen" not in twitch.listing_campaign_claims
    assert "campaign-reopen" in twitch.completed_drop_campaigns


def _listing_ending(statuses, end_at):
    listing = _claimed_listing_campaign("campaign-reopen", statuses)
    listing["endAt"] = end_at
    return listing


def test_campaign_extended_after_its_end_and_grace_gets_the_drops_slot_back(
    monkeypatch,
):
    streamer = _drops_streamer("reopen_channel", "Example Game", "campaign-reopen")
    twitch = _listing_twitch([])
    monkeypatch.setattr(twitch_module, "utc_now", lambda: datetime(2098, 12, 31))
    twitch._Twitch__remember_claimed_listed_campaigns(
        [_listing_ending(["CLAIMED"], "2099-01-01T00:00:00Z")], (0.0, 1)
    )
    assert (
        streamer.drops_condition(completed_campaign_ids=twitch.completed_drop_campaigns)
        is False
    )
    # Past its old end plus the grace, Twitch extends the campaign with a new
    # unfinished drop.
    monkeypatch.setattr(twitch_module, "utc_now", lambda: datetime(2099, 1, 1, 1, 0, 1))

    twitch._Twitch__remember_claimed_listed_campaigns(
        [_listing_ending(["CLAIMED", "IN_PROGRESS"], "2099-02-01T00:00:00Z")],
        (0.0, 2),
    )

    assert "campaign-reopen" not in twitch.completed_drop_campaigns
    assert (
        streamer.drops_condition(completed_campaign_ids=twitch.completed_drop_campaigns)
        is True
    )


def test_campaign_extended_after_another_listing_pruned_it_gets_the_slot_back(
    monkeypatch,
):
    streamer = _drops_streamer("reopen_channel", "Example Game", "campaign-reopen")
    twitch = _listing_twitch([])
    monkeypatch.setattr(twitch_module, "utc_now", lambda: datetime(2098, 12, 31))
    twitch._Twitch__remember_claimed_listed_campaigns(
        [_listing_ending(["CLAIMED"], "2099-01-01T00:00:00Z")], (0.0, 1)
    )
    monkeypatch.setattr(twitch_module, "utc_now", lambda: datetime(2099, 1, 1, 1, 0, 1))
    # A listing of another campaign prunes the record first.
    twitch._Twitch__remember_claimed_listed_campaigns(
        [_claimed_listing_campaign("campaign-other", ["IN_PROGRESS"])], (0.0, 2)
    )

    twitch._Twitch__remember_claimed_listed_campaigns(
        [_listing_ending(["CLAIMED", "IN_PROGRESS"], "2099-02-01T00:00:00Z")],
        (0.0, 3),
    )

    assert "campaign-reopen" not in twitch.completed_drop_campaigns
    assert (
        streamer.drops_condition(completed_campaign_ids=twitch.completed_drop_campaigns)
        is True
    )


def test_listing_of_a_campaign_ended_past_the_grace_is_not_recorded():
    twitch = _listing_twitch([])

    twitch._Twitch__remember_claimed_listed_campaigns(
        [_ended_listing_campaign("campaign-ended")], (0.0, 1)
    )

    assert "campaign-ended" not in twitch.completed_drop_campaigns
    assert "campaign-ended" not in (twitch.listing_campaign_claims or {})


def test_listing_owns_a_re_add_after_the_inventory_backed_then_reopened_it():
    # Sequence (b): the listing completes the campaign first, the inventory
    # backs that completion, then reopens the campaign. The listing that puts
    # the id back owns it, so a newer unfinished listing can take it out.
    twitch = _listing_twitch([])
    _remember_listing(twitch, ["CLAIMED"], 1)
    _inventory_completes(twitch, "campaign-reopen")
    _inventory_reopens(twitch, "campaign-reopen")
    assert "campaign-reopen" not in twitch.completed_drop_campaigns
    _remember_listing(twitch, ["CLAIMED", "CLAIMED"], 2)
    assert "campaign-reopen" in twitch.completed_drop_campaigns

    _remember_listing(twitch, ["CLAIMED", "CLAIMED", "IN_PROGRESS"], 3)

    assert "campaign-reopen" not in twitch.completed_drop_campaigns


def _prune_after_an_unfinished_listing(twitch, monkeypatch):
    # Request 3 lands first: unfinished, old end. Past that end plus the
    # grace, request 4 (another campaign's listing) prunes the record.
    monkeypatch.setattr(twitch_module, "utc_now", lambda: datetime(2098, 12, 31))
    twitch._Twitch__remember_claimed_listed_campaigns(
        [_listing_ending(["CLAIMED", "IN_PROGRESS"], "2099-01-01T00:00:00Z")],
        (0.0, 3),
    )
    monkeypatch.setattr(twitch_module, "utc_now", lambda: datetime(2099, 1, 1, 1, 0, 1))
    twitch._Twitch__remember_claimed_listed_campaigns(
        [_claimed_listing_campaign("campaign-other", ["IN_PROGRESS"])], (0.0, 4)
    )
    assert "campaign-reopen" not in twitch.listing_campaign_claims


def test_older_claimed_listing_landing_after_a_prune_does_not_complete(monkeypatch):
    streamer = _drops_streamer("reopen_channel", "Example Game", "campaign-reopen")
    twitch = _listing_twitch([])
    _prune_after_an_unfinished_listing(twitch, monkeypatch)

    # Request 2, sent before request 3, lands late: all claimed, extended end.
    twitch._Twitch__remember_claimed_listed_campaigns(
        [_listing_ending(["CLAIMED"], "2099-02-01T00:00:00Z")], (0.0, 2)
    )

    assert "campaign-reopen" not in twitch.completed_drop_campaigns
    assert (
        streamer.drops_condition(completed_campaign_ids=twitch.completed_drop_campaigns)
        is True
    )


def test_listing_newer_than_a_prune_still_completes_an_unrecorded_campaign(
    monkeypatch,
):
    twitch = _listing_twitch([])
    _prune_after_an_unfinished_listing(twitch, monkeypatch)

    twitch._Twitch__remember_claimed_listed_campaigns(
        [_listing_ending(["CLAIMED"], "2099-02-01T00:00:00Z")], (0.0, 5)
    )

    assert "campaign-reopen" in twitch.completed_drop_campaigns


def test_older_claimed_listing_after_a_first_unfinished_one_does_not_complete():
    # No listing completed the campaign before. The newer unfinished listing
    # lands first, and the older all-claimed one must not override it.
    twitch = _listing_twitch([])
    _remember_listing(twitch, ["CLAIMED", "IN_PROGRESS"], 2)

    _remember_listing(twitch, ["CLAIMED"], 1)

    assert "campaign-reopen" not in twitch.completed_drop_campaigns


def test_unfinished_listing_of_an_unknown_campaign_completes_nothing():
    twitch = _listing_twitch([])

    _remember_listing(twitch, ["IN_PROGRESS"], 1)

    assert twitch.completed_drop_campaigns == set()


def _drops_campaign_data(campaign_id, game_name):
    return {
        "id": campaign_id,
        "game": {"id": f"{campaign_id}-game", "displayName": game_name},
        "name": f"{game_name} Campaign",
        "status": "ACTIVE",
        "allow": {"channels": []},
        "startAt": "2020-01-01T00:00:00Z",
        "endAt": "2099-01-01T00:00:00Z",
        "timeBasedDrops": [
            {
                "id": f"{campaign_id}-drop",
                "name": "Reward",
                "benefitEdges": [{"benefit": {"name": "Reward"}}],
                "requiredMinutesWatched": 60,
                "startAt": "2020-01-01T00:00:00Z",
                "endAt": "2099-01-01T00:00:00Z",
            }
        ],
    }


def _drops_streamer(username, game_name, campaign_id):
    streamer = Streamer(
        username,
        settings=StreamerSettings(claim_drops=True, make_predictions=False),
    )
    streamer.is_online = True
    streamer.stream.game = {"id": f"{campaign_id}-game", "name": game_name}
    streamer.stream.campaigns_ids = [campaign_id]
    streamer.stream.campaigns = [Campaign(_drops_campaign_data(campaign_id, game_name))]
    return streamer


def test_live_stale_category_verdict_is_cleared_by_the_channel_listing():
    # Startup: the category verdict for Battlefield REDSEC (a positive one)
    # was made before any channel listing arrived. Once redsec_channel lists
    # every drop of its campaign claimed, that campaign no longer holds the
    # Drops slot, while the Call of Duty channel with drops left keeps it.
    redsec = _drops_streamer("redsec_channel", "Battlefield REDSEC", "campaign-redsec")
    cod = _drops_streamer(
        "cod_channel", "Call of Duty: Modern Warfare 4", "campaign-cod"
    )
    twitch = _twitch_with_gql(
        SimpleNamespace(
            get_channel_drop_campaigns_progress=lambda channel_id: SimpleNamespace(
                campaigns=[_claimed_listing_campaign("campaign-redsec", ["CLAIMED"])],
                campaigns_available=True,
            ),
        )
    )
    twitch.completed_drop_campaigns = set()
    twitch.category_campaign_eligibility = {
        (twitch._Twitch__slugify("Battlefield REDSEC"), "redsec_channel"): (1, 1)
    }
    twitch.twitchdrops_app_campaigns = {}
    twitch.active_drop_campaigns = {}

    assert twitch._Twitch__drops_condition(redsec) is True

    twitch._Twitch__get_campaigns_from_channel_id("redsec-id")

    assert twitch._Twitch__drops_condition(redsec) is False
    assert twitch._Twitch__drops_condition(cod) is True
