"""Following the lane the account selected on each quest track (#332).

The miner reads the selections with Twitch's trackSelections query and mines
only the reward groups on the selected lane of a track. It never selects a
lane itself.
"""

import copy
import logging
import threading
import time
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
import requests

from tests import test_watch_reward_campaigns as reward_tests

# Its clock and inline claim threads, which its builders rely on.
from tests.test_watch_reward_campaigns import (  # noqa: F401 (fixtures)
    claims_run_inline,
    clock_at_test_start,
    lane_choice,
    lane_group,
    progress,
    reward_campaign,
    stamp,
    watch_group,
)
from TwitchChannelPointsMiner.classes import Twitch as twitch_module
from TwitchChannelPointsMiner.classes.ClientSession import ClientSession
from TwitchChannelPointsMiner.classes.entities import (
    RewardCampaign as reward_campaign_module,
)
from TwitchChannelPointsMiner.classes.entities.Campaign import (
    Campaign,
    campaign_from_channel_progress,
)
from TwitchChannelPointsMiner.classes.entities.RewardCampaign import (
    TRACK_SELECTION_FORGET_SECONDS,
    TRACK_SELECTION_REFRESH_SECONDS,
    TrackSelections,
    campaign_from_reward_groups,
    lane_drop_selected,
    reward_group_errors_matter,
    unwatchable_reward_groups,
    waits_for_lane_selection,
)
from TwitchChannelPointsMiner.classes.entities.Streamer import Streamer
from TwitchChannelPointsMiner.classes.gql.data.Parser import Parser
from TwitchChannelPointsMiner.classes.gql.Errors import (
    InvalidJsonShapeException,
    RetryError,
)
from TwitchChannelPointsMiner.classes.gql.Integration import GQL, GQLFactory
from TwitchChannelPointsMiner.classes.Twitch import Twitch
from TwitchChannelPointsMiner.constants import GQLOperations
from TwitchChannelPointsMiner.utils import AttemptStrategy

LOGGER = reward_campaign_module.__name__
NOW = datetime(2026, 1, 1, 12, 0, 0)
FAILED_GROUPS = Twitch._Twitch__failed_reward_groups

POKEMON = "group-Pick a Pokemon#0"
DIGIMON = "group-Pick a Digimon#0"

# What Twitch answered for a real track with a selection and an unknown one.
LIVE_TRACK = "pokemon#aebee668-75ca-4626-99f5-168d369d217b"
LIVE_LANE = "5130dfac-b7a5-11f1-93ac-0a58a9feac02"
UNKNOWN_TRACK = "pokemon#00000000-0000-0000-0000-000000000000"
LIVE_ANSWER = {
    "data": {
        "trackSelections": [{"id": LIVE_TRACK, "track": LIVE_TRACK, "lane": LIVE_LANE}]
    },
    "extensions": {"durationMilliseconds": 12, "requestID": "request-1"},
}
QUERY = (
    "query RewardTrackSelections($tracks: [ID!]!) { "
    "trackSelections(tracks: $tracks) { id track lane } }"
)


@pytest.fixture(autouse=True)
def fresh_log_records(monkeypatch):
    """Each test starts with nothing logged yet."""
    monkeypatch.setattr(reward_campaign_module, "_logged_lane_waits", set())
    monkeypatch.setattr(reward_campaign_module, "_logged_unreachable_repeats", {})


class Clock:
    """A monotonic clock the test moves."""

    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


def known(lanes=None, no_pick=(), clock=None):
    """A store that read lanes ({track: lane}) and no lane on no_pick."""
    store = TrackSelections(clock=clock or Clock())
    tracks = sorted([*(lanes or {}), *no_pick])
    store.note_groups([{"track": track, "lane": "any"} for track in tracks])
    assert store.begin_read() == tracks
    store.finish_read(tracks, dict(lanes or {}))
    return store


def convert(*groups, track_selections=None, **campaign):
    return campaign_from_reward_groups(
        reward_campaign(*groups) | campaign,
        now=NOW,
        track_selections=track_selections,
    )


def drop_ids(result):
    return [drop["id"] for drop in result["timeBasedDrops"]]


def lane_logs(caplog, level=logging.INFO):
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == LOGGER
        and record.levelno == level
        and "reward group" in record.getMessage()
        and "on track" in record.getMessage()
    ]


# --- The GQL request ---------------------------------------------------------


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload
        self.status_code = 200
        self.text = str(payload)

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


def gql_answering(*payloads):
    """A GQL whose requests are answered with payloads in order (an
    exception is raised instead), and the requests it sent."""
    calls = []
    queue = list(payloads)

    def post(url, json, headers):
        calls.append(copy.deepcopy(json))
        payload = queue.pop(0)
        if isinstance(payload, Exception):
            raise payload
        return FakeResponse(payload)

    login = SimpleNamespace(get_auth_token=lambda: "token", get_user_id=lambda: "1")
    session = ClientSession(
        login=login,
        user_agent="test-agent",
        version="test-version",
        device_id="test-device",
        session_id="test-session",
    )
    return GQL(session, AttemptStrategy(attempts=1), post_request=post), calls


def test_request_is_the_read_only_raw_query():
    gql, calls = gql_answering(LIVE_ANSWER)

    lanes = gql.get_reward_track_selections([LIVE_TRACK, UNKNOWN_TRACK])

    assert calls == [
        {
            "operationName": "RewardTrackSelections",
            "query": QUERY,
            "variables": {"tracks": [LIVE_TRACK, UNKNOWN_TRACK]},
        }
    ]
    assert GQLOperations.RewardTrackSelections["query"] == QUERY
    assert "extensions" not in GQLOperations.RewardTrackSelections
    assert "mutation" not in QUERY.lower()
    # The track without a selection is left out of the answer.
    assert lanes == {LIVE_TRACK: LIVE_LANE}


def test_entries_for_tracks_not_asked_for_are_ignored():
    answer = {
        "data": {
            "trackSelections": [
                {"id": "track-1", "track": "track-1", "lane": "lane-1"},
                {"id": "track-9", "track": "track-9", "lane": "lane-9"},
                # The same lane twice is no conflict.
                {"id": "track-1", "track": "track-1", "lane": "lane-1"},
            ]
        }
    }
    gql, _ = gql_answering(answer)

    assert gql.get_reward_track_selections(["track-1", "track-2"]) == {
        "track-1": "lane-1"
    }


def entry(**fields):
    return {"id": "track-1", "track": "track-1", "lane": "lane-1"} | fields


def without(field):
    value = entry()
    del value[field]
    return value


@pytest.mark.parametrize(
    "answer",
    [
        {
            "data": {"trackSelections": [entry()]},
            "errors": [{"message": "service error", "path": ["trackSelections"]}],
        },
        {"data": None},
        {"data": {}},
        {"data": {"trackSelections": None}},
        {"data": {"trackSelections": {"track-1": "lane-1"}}},
        {},
        {"data": {"trackSelections": ["track-1"]}},
        {"data": {"trackSelections": [None]}},
        {"data": {"trackSelections": [without("track")]}},
        {"data": {"trackSelections": [entry(track="")]}},
        {"data": {"trackSelections": [entry(track=None)]}},
        {"data": {"trackSelections": [entry(track=7)]}},
        {"data": {"trackSelections": [without("lane")]}},
        {"data": {"trackSelections": [entry(lane="")]}},
        {"data": {"trackSelections": [entry(lane=None)]}},
        {"data": {"trackSelections": [entry(lane={"id": "lane-1"})]}},
        {"data": {"trackSelections": [entry(), entry(lane="lane-2")]}},
    ],
)
def test_malformed_answer_is_a_failed_read(answer):
    gql, _ = gql_answering(answer)

    with pytest.raises(InvalidJsonShapeException):
        gql.get_reward_track_selections(["track-1"])


def test_failed_request_raises_retry_error():
    gql, _ = gql_answering(requests.ConnectionError("offline"))

    with pytest.raises(RetryError):
        gql.get_reward_track_selections(["track-1"])


# --- The lane rule -----------------------------------------------------------


def test_only_the_selected_lane_of_a_track_is_mined():
    for lane, mined in (("lane-1", POKEMON), ("lane-2", DIGIMON)):
        store = known({"track-1": lane})

        assert drop_ids(convert(*lane_choice(), track_selections=store)) == [mined]
        assert unwatchable_reward_groups(reward_campaign(*lane_choice()), store) == {}


@pytest.mark.parametrize(
    "store",
    [
        None,
        TrackSelections(),
        known(no_pick=["track-1"]),
        # A selection on another track says nothing of this one.
        known({"track-2": "lane-1"}),
        # A lane the groups don't name.
        known({"track-1": "lane-3"}),
    ],
    ids=["no store", "unknown", "no pick", "other track", "unlisted lane"],
)
def test_lane_choice_is_left_out_without_its_lane_selected(store):
    campaign = reward_campaign(*lane_choice())

    assert convert(*lane_choice(), track_selections=store) is None
    unwatchable = unwatchable_reward_groups(campaign, store)
    assert unwatchable == {"lane": ["Pick a Pokemon", "Pick a Digimon"]}
    assert waits_for_lane_selection(unwatchable)


@pytest.mark.parametrize(
    "store,mined",
    [
        (None, True),
        (TrackSelections(), True),
        (known(no_pick=["track-1"]), True),
        (known({"track-1": "lane-1"}), True),
        # Never a lane the account did not pick.
        (known({"track-1": "lane-2"}), False),
    ],
    ids=["no store", "unknown", "no pick", "same lane", "other lane"],
)
def test_single_lane_track_is_mined_unless_another_lane_is_selected(store, mined):
    campaign = reward_campaign(lane_group())

    result = convert(lane_group(), track_selections=store)

    if mined:
        assert drop_ids(result) == [POKEMON]
        assert unwatchable_reward_groups(campaign, store) == {}
    else:
        assert result is None
        assert unwatchable_reward_groups(campaign, store) == {
            "lane": ["Pick a Pokemon"]
        }


def test_lane_without_a_track_is_left_out_whatever_is_selected():
    store = known({"track-1": "lane-1"})

    assert convert(lane_group() | {"track": None}, track_selections=store) is None


@pytest.mark.parametrize(
    "store",
    [known(no_pick=["track-1"]), known({"track-1": "lane-2"})],
    ids=["no pick", "other lane"],
)
def test_lane_without_an_id_is_never_the_selected_one(store):
    groups = [lane_group() | {"lane": {}}, lane_group("Pick a Digimon", "lane-2")]

    result = convert(*groups, track_selections=store)

    assert result is None or POKEMON not in drop_ids(result)


def test_selection_decides_when_the_lanes_are_unknown():
    # A group that failed to load (None) may be another lane of the track,
    # so every lane is a choice: the selected one is still mined.
    store = known({"track-1": "lane-1"})

    assert drop_ids(convert(lane_group(), None, track_selections=store)) == [POKEMON]
    assert drop_ids(convert(*lane_choice(), None, track_selections=store)) == [POKEMON]


def test_track_and_lane_objects_are_read_by_their_ids():
    groups = [
        group | {"track": {"id": "track-1"}, "lane": {"id": group["lane"]}}
        for group in lane_choice()
    ]
    store = known({"track-1": "lane-2"})

    assert drop_ids(convert(*groups, track_selections=store)) == [DIGIMON]


def test_selected_lane_keeps_the_other_rules():
    limited = lane_group() | {
        "progressCriteria": watch_group(channels=[{"id": "1"}])["progressCriteria"]
    }
    store = known({"track-1": "lane-1"})

    assert convert(limited, track_selections=store) is None
    assert unwatchable_reward_groups(reward_campaign(limited), store) == {
        "channel_limited": ["Pick a Pokemon"]
    }


def group_error(index, *path):
    return {
        "message": "service error",
        "path": ["dropsCampaign", "rewardGroups", index, *path],
    }


def test_error_check_agrees_with_the_conversion_for_the_same_selection():
    details = reward_campaign(*lane_choice())
    errors = [group_error(0, "progressCriteria", "channels")]
    paths = [["progressCriteria", "channels"]]
    selected = known({"track-1": "lane-1"}).snapshot()

    # Without a selection both lanes are left out whatever their channels.
    assert FAILED_GROUPS(errors, details) == set()
    assert reward_group_errors_matter(lane_choice()[0], paths) is False
    # The selected lane is mined, so its channels matter; the other lane's
    # don't.
    assert FAILED_GROUPS(errors, details, selected) == {0}
    assert reward_group_errors_matter(
        lane_choice()[0], paths, track_selections=selected
    )
    assert FAILED_GROUPS([group_error(1, *paths[0])], details, selected) == set()


class CountingSelections(TrackSelections):
    __slots__ = ("snapshots",)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.snapshots = 0

    def snapshot(self):
        self.snapshots += 1
        return super().snapshot()


def lookup_answer(details):
    """A RewardCampaignDetails answer of the campaign details: like the real
    query's, its groups carry no progress ("self")."""
    details = copy.deepcopy(details)
    for group in details.get("rewardGroups") or []:
        if isinstance(group, dict):
            group.pop("self", None)
    return {"data": {"dropsCampaign": details}}


def channel_progress(twitch, *groups):
    """Have twitch's channel progress query (DropChannelCampaignsProgress)
    list the quest with groups, converted with the Twitch's own selections
    as the real Parser does. Returns the channels it is asked for."""
    calls = []

    def progress_query(channel_id, before_send=None):
        if before_send is not None:
            before_send()
        calls.append(channel_id)
        converted = campaign_from_channel_progress(
            reward_campaign(*copy.deepcopy(groups)),
            track_selections=twitch.reward_track_selections,
        )
        return SimpleNamespace(
            campaigns=[] if converted is None else [converted],
            campaigns_available=True,
        )

    twitch.gql.get_channel_drop_campaigns_progress = progress_query
    return calls


def converted_with_lane_one(record):
    """Whether the record was converted with lane-1 read on track-1."""
    return record["_watch_reward"]["converted_lanes"] == {"track-1": [True, "lane-1"]}


def lookup_twitch(details, store):
    twitch = reward_tests.bare_twitch()
    twitch.reward_track_selections = store
    twitch.gql.post_gql_request_raw = lambda operation_name, payload: lookup_answer(
        details
    )
    twitch.gql.get_reward_track_selections = lambda tracks: pytest.fail(
        "no read is due"
    )
    return twitch


def test_reward_group_lookup_follows_one_read_of_the_selection():
    store = CountingSelections(clock=Clock())
    store.note_groups(lane_choice())
    store.finish_read(store.begin_read(), {"track-1": "lane-2"})
    twitch = lookup_twitch(reward_campaign(*lane_choice()), store)

    campaign, unwatchable, incomplete = twitch._Twitch__request_watch_reward_groups(
        "quest-1"
    )

    assert drop_ids(campaign) == [DIGIMON]
    assert (unwatchable, incomplete) == ({}, False)
    # One for the error check and the conversion, and one to see whether a
    # read after them changed the selection (it didn't: no second
    # conversion).
    assert store.snapshots == 2


def test_reward_group_lookup_says_it_waits_for_a_lane_without_one():
    store = known(no_pick=["track-1"])
    twitch = lookup_twitch(reward_campaign(*lane_choice()), store)

    campaign, unwatchable, _ = twitch._Twitch__request_watch_reward_groups("quest-1")

    assert campaign is None
    assert waits_for_lane_selection(unwatchable)


# --- The store -----------------------------------------------------------------


def test_tracks_are_noted_even_when_the_quest_converts_to_nothing():
    store = TrackSelections(clock=Clock())

    assert convert(*lane_choice(), track_selections=store) is None

    assert store.begin_read() == ["track-1"]


def test_every_laned_track_is_noted_and_nothing_else():
    store = TrackSelections(clock=Clock())
    groups = [
        lane_group() | {"track": "track-b"},
        lane_group("Gastly") | {"track": {"id": "track-a"}},
        # No lane: nothing to select.
        watch_group(progress()) | {"track": "track-c"},
        lane_group("Nowhere") | {"track": None},
        None,
    ]

    convert(*groups, track_selections=store)

    assert store.begin_read() == ["track-a", "track-b"]


def test_channel_listing_conversion_notes_its_tracks():
    store = TrackSelections(clock=Clock())
    parser = Parser()
    parser.track_selections = store

    response = parser.parse_drop_channel_campaigns_progress(
        {"data": {"channelDropCampaignsProgress": [reward_campaign(*lane_choice())]}}
    )

    assert response.campaigns == []
    assert store.begin_read() == ["track-1"]
    store.finish_read(["track-1"], {"track-1": "lane-1"})
    assert [
        campaign["id"]
        for campaign in parser.parse_drop_channel_campaigns_progress(
            {
                "data": {
                    "channelDropCampaignsProgress": [reward_campaign(*lane_choice())]
                }
            }
        ).campaigns
    ] == ["quest-1"]
    # Passed through by the Campaign conversion too.
    assert drop_ids(
        campaign_from_channel_progress(
            reward_campaign(*lane_choice()), track_selections=store
        )
    ) == [POKEMON]


def test_stale_tracks_are_forgotten_with_their_lanes():
    clock = Clock()
    store = known({"track-1": "lane-1", "track-2": "lane-2"}, clock=clock)
    clock.now += TRACK_SELECTION_FORGET_SECONDS - 1
    store.note_groups([lane_group() | {"track": "track-2"}])
    clock.now += 1

    # track-1 is forgotten, and no longer asked for; track-2 was seen a
    # second ago.
    assert store.begin_read() == ["track-2"]
    assert store.snapshot().lanes() == {"track-2": "lane-2"}
    store.fail_read()

    clock.now += TRACK_SELECTION_FORGET_SECONDS
    assert store.begin_read() is None
    assert store.snapshot().lanes() == {}


def test_snapshot_is_a_copy():
    clock = Clock()
    store = known({"track-1": "lane-1"}, clock=clock)
    snapshot = store.snapshot()
    lanes = snapshot.lanes()
    lanes["track-1"] = "lane-9"

    clock.now += TRACK_SELECTION_REFRESH_SECONDS
    store.finish_read(store.begin_read(), {"track-1": "lane-2"})

    assert snapshot.lane_of("track-1") == (True, "lane-1")
    assert store.snapshot().lane_of("track-1") == (True, "lane-2")
    assert snapshot.lane_of("track-2") == (False, None)


def test_a_new_track_makes_a_read_due():
    clock = Clock()
    store = known({"track-1": "lane-1"}, clock=clock)
    assert store.begin_read() is None

    store.note_groups([lane_group() | {"track": "track-2"}])

    assert store.begin_read() == ["track-1", "track-2"]


# --- Reading the selections from Twitch ----------------------------------------


class Reads:
    """Answers the selection reads in order (an exception is raised), and
    records the tracks each asked for."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []
        self.during = None

    def __call__(self, tracks):
        self.calls.append(list(tracks))
        if self.during is not None:
            self.during()
        answer = self.answers.pop(0) if self.answers else {}
        if isinstance(answer, BaseException):
            raise answer
        return dict(answer)


# A lookup answer (see listing_twitch) in which the first group, lane-1's
# in lane_choice, lost its criteria.
PARTIAL = "partial"


def partial_answer(structure):
    """A RewardCampaignDetails answer of the campaign structure whose first
    reward group lost its criteria."""
    structure["rewardGroups"][0]["progressCriteria"] = None
    return {
        "data": {"dropsCampaign": structure},
        "errors": [group_error(0, "progressCriteria")],
    }


def listing_twitch(groups, reads, clock, **campaign):
    """A Twitch whose channel listing holds a quest with groups (read at
    each listing, so a test can change them) and campaign's other fields,
    converted by the real Parser with the Twitch's own selections."""
    store = TrackSelections(clock=clock)
    parser = Parser()
    parser.track_selections = store

    def progress_query(channel_id, before_send=None):
        if before_send is not None:
            before_send()
        gql.listings.append(channel_id)
        silent = gql.silent_listings > 0
        gql.silent_listings -= silent
        return parser.parse_drop_channel_campaigns_progress(
            {
                "data": {
                    "channelDropCampaignsProgress": (
                        [] if silent else [reward_campaign(*groups) | campaign]
                    )
                }
            }
        )

    def lookup(operation_name, payload):
        # The reward-group lookup: the same groups, without progress.
        gql.lookups.append(payload["variables"]["id"])
        answer = gql.lookup_answers.pop(0) if gql.lookup_answers else None
        if isinstance(answer, Exception):
            raise answer
        structure = reward_campaign(*copy.deepcopy(groups)) | campaign
        for group in structure["rewardGroups"]:
            group.pop("self", None)
        if answer == PARTIAL:
            return partial_answer(structure)
        return {"data": {"dropsCampaign": structure}}

    gql = SimpleNamespace(
        parser=parser,
        get_channel_drop_campaigns_progress=progress_query,
        get_reward_track_selections=reads,
        post_gql_request_raw=lookup,
        # The channels listed, the lookups sent, the answers of the next
        # lookups (an exception is raised), and how many of the next
        # listings leave the quest out.
        listings=[],
        lookups=[],
        lookup_answers=[],
        silent_listings=0,
    )
    twitch = reward_tests.bare_twitch(gql)
    twitch.reward_track_selections = store
    return twitch


def listed(twitch):
    campaigns, available, answered = twitch._Twitch__get_campaigns_from_channel_id("1")
    assert (available, answered) == (True, True)
    return [drop["id"] for campaign in campaigns for drop in campaign["timeBasedDrops"]]


def selection_logs(caplog, level=logging.INFO):
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == twitch_module.__name__
        and record.levelno == level
        and record.getMessage().startswith(("Reward track", "Unable to read"))
    ]


def test_each_twitch_shares_its_own_selections_with_its_parser(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    factory = GQLFactory(post_request=lambda *args, **kwargs: pytest.fail("sent"))

    first = Twitch("someone", "agent", gql_factory=factory)
    second = Twitch("someone_else", "agent", gql_factory=factory)

    assert isinstance(first.reward_track_selections, TrackSelections)
    assert first.gql.parser.track_selections is first.reward_track_selections
    assert second.gql.parser.track_selections is second.reward_track_selections
    assert first.reward_track_selections is not second.reward_track_selections


def test_next_listing_mines_the_lane_read_after_the_first(caplog):
    clock = Clock()
    reads = Reads({"track-1": "lane-2"})
    twitch = listing_twitch(lane_choice(), reads, clock)

    with caplog.at_level(logging.INFO, logger=twitch_module.__name__):
        assert listed(twitch) == []
        assert reads.calls == [["track-1"]]
        assert listed(twitch) == [DIGIMON]
        # Not due again yet.
        assert reads.calls == [["track-1"]]

    assert selection_logs(caplog) == [
        "Reward track track-1: following the lane selected on the account (lane-2)"
    ]


def test_selection_is_read_again_after_the_refresh_interval():
    clock = Clock()
    reads = Reads({"track-1": "lane-1"}, {"track-1": "lane-2"})
    twitch = listing_twitch(lane_choice(), reads, clock)
    listed(twitch)

    clock.now += TRACK_SELECTION_REFRESH_SECONDS - 1
    assert listed(twitch) == [POKEMON]
    assert len(reads.calls) == 1

    clock.now += 1
    # Read after this listing was converted: the next one follows it.
    assert listed(twitch) == [POKEMON]
    assert len(reads.calls) == 2
    assert listed(twitch) == [DIGIMON]


def test_failed_read_keeps_the_lane_last_known(caplog):
    clock = Clock()
    failure = RetryError("RewardTrackSelections", [requests.ConnectionError("x")])
    reads = Reads({"track-1": "lane-1"}, failure, failure)
    twitch = listing_twitch(lane_choice(), reads, clock)
    listed(twitch)

    with caplog.at_level(logging.DEBUG, logger=twitch_module.__name__):
        clock.now += TRACK_SELECTION_REFRESH_SECONDS
        assert listed(twitch) == [POKEMON]
        assert listed(twitch) == [POKEMON]
        clock.now += 30
        assert listed(twitch) == [POKEMON]

    assert len(reads.calls) == 3
    # Logged at DEBUG each time, and once (per run of failures) above it.
    warnings = selection_logs(caplog, logging.WARNING)
    assert len(warnings) == 1
    assert warnings[0].startswith(
        "Unable to read the lanes selected on 1 reward track: "
    )
    assert warnings[0].endswith("; trying again in 30s")
    assert len(selection_logs(caplog, logging.DEBUG)) == 2


def test_failed_read_with_nothing_known_leaves_the_lanes_out():
    clock = Clock()
    reads = Reads(ValueError("malformed"))
    twitch = listing_twitch(lane_choice(), reads, clock)

    assert listed(twitch) == []
    assert listed(twitch) == []
    assert len(reads.calls) == 1
    # The single-lane track of another quest is still mined meanwhile.
    assert drop_ids(
        convert(lane_group(), track_selections=twitch.reward_track_selections)
    ) == [POKEMON]


def test_failed_reads_back_off_and_a_good_read_resets_it(caplog):
    clock = Clock()
    failure = RetryError("RewardTrackSelections", [])
    reads = Reads(*([failure] * 7), {"track-1": "lane-1"}, failure)
    twitch = listing_twitch(lane_choice(), reads, clock)
    refresh = twitch._Twitch__refresh_track_selections

    with caplog.at_level(logging.DEBUG, logger=twitch_module.__name__):
        listed(twitch)
        assert len(reads.calls) == 1
        for delay in (30, 60, 120, 240, 300, 300):
            clock.now += delay - 1
            refresh()
            calls = len(reads.calls)
            clock.now += 1
            refresh()
            assert len(reads.calls) == calls + 1, delay
        # The seventh failure waits 300 s too; then a good read.
        clock.now += 300
        refresh()
        assert len(reads.calls) == 8
        assert twitch.reward_track_selections.snapshot().lanes() == {
            "track-1": "lane-1"
        }
        # Next due after the refresh interval, and a failure then waits 30 s
        # again.
        clock.now += TRACK_SELECTION_REFRESH_SECONDS
        refresh()
        assert len(reads.calls) == 9
        clock.now += 29
        refresh()
        assert len(reads.calls) == 9
        clock.now += 1
        refresh()
        assert len(reads.calls) == 10

    # One warning per run of failures.
    assert len(selection_logs(caplog, logging.WARNING)) == 2


def test_only_one_read_is_out_at_a_time():
    clock = Clock()
    reads = Reads({"track-1": "lane-1"})
    twitch = listing_twitch(lane_choice(), reads, clock)
    # Another listing (thread) asks while the read is out.
    reads.during = twitch._Twitch__refresh_track_selections

    listed(twitch)

    assert len(reads.calls) == 1
    assert listed(twitch) == [POKEMON]


@pytest.mark.parametrize(
    "failure",
    [
        KeyError("data"),
        TypeError("not a dict"),
        RuntimeError("anything"),
        InvalidJsonShapeException([], "list expected"),
    ],
)
def test_failed_read_never_breaks_the_listing(failure):
    clock = Clock()
    twitch = listing_twitch(
        [watch_group(progress()), *lane_choice()], Reads(failure), clock
    )

    assert listed(twitch) == ["group-watch#0"]


def test_gql_without_the_read_breaks_nothing():
    clock = Clock()
    twitch = listing_twitch(lane_choice(), Reads(), clock)
    del twitch.gql.get_reward_track_selections

    assert listed(twitch) == []


def test_twitch_without_selections_reads_nothing():
    twitch = reward_tests.bare_twitch(
        SimpleNamespace(get_reward_track_selections=lambda tracks: pytest.fail())
    )

    twitch._Twitch__refresh_track_selections()


def test_each_change_of_selection_is_logged_once(caplog):
    clock = Clock()
    reads = Reads(
        {"track-1": "lane-1"},
        {"track-1": "lane-1"},
        {"track-1": "lane-2"},
        {},
        {},
    )
    twitch = listing_twitch(lane_choice(), reads, clock)

    with caplog.at_level(logging.INFO, logger=twitch_module.__name__):
        listed(twitch)
        for _ in range(4):
            clock.now += TRACK_SELECTION_REFRESH_SECONDS
            listed(twitch)

    assert len(reads.calls) == 5
    assert selection_logs(caplog) == [
        "Reward track track-1: following the lane selected on the account (lane-1)",
        "Reward track track-1: following the lane selected on the account (lane-2)",
        "Reward track track-1: no lane is selected on the account any more",
    ]


def test_no_selection_on_a_new_track_is_not_logged_as_a_change(caplog):
    clock = Clock()
    twitch = listing_twitch([lane_group()], Reads({}), clock)

    with caplog.at_level(logging.INFO, logger=twitch_module.__name__):
        assert listed(twitch) == [POKEMON]
        assert listed(twitch) == [POKEMON]

    assert selection_logs(caplog) == []


class Interrupted(BaseException):
    """Something that is no Exception ending a read, as KeyboardInterrupt
    or SystemExit do."""


@pytest.mark.parametrize(
    "interruption",
    [KeyboardInterrupt(), SystemExit(1), Interrupted()],
    ids=["KeyboardInterrupt", "SystemExit", "other"],
)
def test_interrupted_read_is_released_and_propagates(interruption, caplog):
    clock = Clock()
    reads = Reads(interruption, {"track-1": "lane-2"})
    twitch = listing_twitch(lane_choice(), reads, clock)

    with caplog.at_level(logging.DEBUG, logger=twitch_module.__name__):
        with pytest.raises(type(interruption)):
            listed(twitch)
        # Released, with no backoff: the next listing reads right away.
        assert listed(twitch) == []

    assert reads.calls == [["track-1"], ["track-1"]]
    assert listed(twitch) == [DIGIMON]
    # No failed read was taken: nothing logged as one.
    assert selection_logs(caplog, logging.WARNING) == []


class FinishFailing(TrackSelections):
    """A store whose next finish_read raises failure first."""

    __slots__ = ("failure",)

    def __init__(self, failure, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.failure = failure

    def finish_read(self, tracks, lanes):
        if self.failure is not None:
            failure, self.failure = self.failure, None
            raise failure
        return super().finish_read(tracks, lanes)


def test_read_interrupted_while_taken_is_released():
    clock = Clock()
    reads = Reads({"track-1": "lane-1"}, {"track-1": "lane-2"})
    twitch = listing_twitch(lane_choice(), reads, clock)
    store = FinishFailing(Interrupted(), clock=clock)
    twitch.reward_track_selections = store
    twitch.gql.parser.track_selections = store

    with pytest.raises(Interrupted):
        listed(twitch)
    assert store.snapshot().lanes() == {}

    assert listed(twitch) == []
    assert len(reads.calls) == 2
    assert listed(twitch) == [DIGIMON]


def test_answer_that_cannot_be_taken_is_a_failed_read(caplog):
    clock = Clock()
    answers = [["lane-1"], {"track-1": "lane-1"}]
    calls = []

    def reads(tracks):
        calls.append(list(tracks))
        return answers.pop(0)

    twitch = listing_twitch(lane_choice(), reads, clock)

    with caplog.at_level(logging.DEBUG, logger=twitch_module.__name__):
        assert listed(twitch) == []
        # Backing off, not stuck: read again once the retry time comes.
        clock.now += 29
        assert listed(twitch) == []
        assert len(calls) == 1
        clock.now += 1
        listed(twitch)

    assert len(calls) == 2
    assert listed(twitch) == [POKEMON]
    [warning] = selection_logs(caplog, logging.WARNING)
    assert warning.endswith("; trying again in 30s")


def test_releasing_a_read_never_releases_a_newer_one():
    clock = Clock()
    store = TrackSelections(clock=clock)
    store.note_groups(lane_choice())
    first = store.begin_read()
    store.fail_read()
    # Released already: nothing more.
    store.end_read(first)
    clock.now += 30
    second = store.begin_read()
    assert second == first and second is not first

    store.end_read(first)
    assert store.begin_read() is None

    store.end_read(second)
    assert store.begin_read() == ["track-1"]


def test_failed_take_of_an_answer_changes_nothing():
    clock = Clock()
    store = known({"track-1": "lane-1"}, clock=clock)
    clock.now += TRACK_SELECTION_REFRESH_SECONDS
    tracks = store.begin_read()

    with pytest.raises(AttributeError):
        store.finish_read(tracks, ["lane-2"])

    # Still out, and as it was.
    assert store.begin_read() is None
    assert store.snapshot().lanes() == {"track-1": "lane-1"}
    store.end_read(tracks)
    assert store.begin_read() == ["track-1"]


def null_answering(twitch, answers):
    """Have twitch's progress query answer from answers in order: a list of
    reward groups (a quest with them), None (a null list), or an exception
    to raise. The channel's drops listing (the fallback) lists nothing."""
    parser = twitch.gql.parser

    def progress_query(channel_id):
        answer = answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        campaigns = None if answer is None else [reward_campaign(*answer)]
        return parser.parse_drop_channel_campaigns_progress(
            {"data": {"channelDropCampaignsProgress": campaigns}}
        )

    twitch.gql.get_channel_drop_campaigns_progress = progress_query
    twitch.gql.get_available_drops = lambda channel_id: SimpleNamespace(
        campaigns=[], campaigns_available=True
    )


def test_null_progress_answer_still_reads_the_selections_when_due():
    clock = Clock()
    reads = Reads({"track-1": "lane-1"}, {"track-1": "lane-2"})
    twitch = listing_twitch(lane_choice(), reads, clock)
    listed(twitch)
    assert len(reads.calls) == 1
    failure = RetryError("DropChannelCampaignsProgress", [])
    null_answering(twitch, [failure, None, lane_choice()])
    clock.now += TRACK_SELECTION_REFRESH_SECONDS

    # A request that failed is no answer: nothing read.
    twitch._Twitch__get_campaigns_from_channel_id("1")
    assert len(reads.calls) == 1
    # A null list is one.
    campaigns, available, answered = twitch._Twitch__get_campaigns_from_channel_id("1")
    assert (available, answered) == (True, True)
    assert len(reads.calls) == 2
    assert drop_ids(twitch._Twitch__get_campaigns_from_channel_id("1")[0][0]) == [
        DIGIMON
    ]


# --- A stored quest follows the lane selected ----------------------------------


def stored_drop_ids(twitch):
    return [
        drop["id"]
        for drop in twitch.watch_reward_campaigns["quest-1"]["timeBasedDrops"]
    ]


def view_drop_ids(campaigns):
    """The drops of a stream's campaigns, as the sync gave them to it."""
    return [drop.id for campaign in campaigns for drop in campaign.drops]


def lane_sync(monkeypatch, twitch):
    """The real campaign sync loop over twitch, whose stored quest a channel
    listed. Its channel is one the user configured: its Drops eligibility
    is read from the campaigns the sync gives its stream
    (Streamer.drops_condition)."""
    reward_tests.list_on_a_channel(twitch)
    loop = reward_tests.CampaignSyncLoop(monkeypatch, twitch)
    streamer = loop.streamer
    streamer.from_category = False
    streamer.drops_condition = lambda completed_campaign_ids=(): (
        Streamer.drops_condition(streamer, completed_campaign_ids)
    )
    return loop


def fallback_deadlines(twitch):
    """What a channel check makes of the stored quests it adds when the
    progress query fails (see __with_stored_watch_rewards): the deadline of
    each, which decides whether it counts toward the channel's
    eligibility."""
    return [
        twitch._Twitch__active_incomplete_drop_deadline(
            campaign, set(), set(), set(), log_status=False
        )
        for campaign in twitch._Twitch__with_stored_watch_rewards([])
    ]


def stored_with_lane_one(reads, clock, groups=None, **campaign):
    """A Twitch that read lane-1 selected and stored the quest with it."""
    twitch = listing_twitch(groups or lane_choice(), reads, clock, **campaign)
    # Converted before the first read, then with it.
    assert listed(twitch) == []
    assert listed(twitch) == [POKEMON]
    return twitch


@pytest.mark.parametrize(
    "later,watched",
    [
        ({}, []),
        ({"track-1": "lane-3"}, []),
        ({"track-1": "lane-2"}, [DIGIMON]),
    ],
    ids=["un-picked", "switched to a lane not listed", "switched to the other lane"],
)
def test_sync_stops_watching_a_lane_no_longer_selected(later, watched, monkeypatch):
    clock = Clock()
    reads = Reads({"track-1": "lane-1"}, later)
    twitch = stored_with_lane_one(reads, clock)
    loop = lane_sync(monkeypatch, twitch)

    def lane_changes():
        clock.now += TRACK_SELECTION_REFRESH_SECONDS
        # Converted before the read: the next listing follows it.
        assert listed(twitch) == [POKEMON]
        assert listed(twitch) == watched

    loop.before_pass[1] = lane_changes
    loop.run(4)

    assert len(reads.calls) == 2
    # One refresh, on the first pass: the passes after the change keep the
    # campaigns they hold, and nothing new opens in them.
    assert [what for _, what in loop.asked if what == "dashboard"] == ["dashboard"]
    assert [view_drop_ids(views) for views in loop.stream_campaigns] == [
        [POKEMON],
        *[watched] * 3,
    ]
    # The record keeps a lane no longer listed, for a pick made again.
    assert stored_drop_ids(twitch) == (watched or [POKEMON])
    # The configured channel is no Drops channel for it any more.
    assert twitch._Twitch__drops_condition(loop.streamer) is bool(watched)
    # Nor does a channel check count it from the stored record.
    [deadline] = fallback_deadlines(twitch)
    assert (deadline is not None) is bool(watched)
    # The account-wide evaluation, from the stored record, watches for
    # nothing in it unless a lane listed is selected, and says why.
    (deadlines, _), entries = reward_tests.evaluation_entries(
        monkeypatch, twitch, [reward_tests.listing()]
    )
    assert bool(deadlines) is bool(watched)
    [entry] = entries
    assert entry["active_incomplete"] is bool(watched)
    assert entry.get("skip_reason") == (
        None if watched else "waiting_for_lane_selection"
    )


@pytest.mark.parametrize(
    "ends_in",
    [None, timedelta(minutes=50)],
    ids=["campaign runs on", "campaign about to end"],
)
def test_lane_picked_again_is_watched_from_the_next_pass(ends_in, monkeypatch):
    clock = Clock()
    reads = Reads({"track-1": "lane-1"}, {}, {"track-1": "lane-1"})
    groups = lane_choice()
    # 30 of its 60 minutes are in: what is left fits before an end that is
    # near.
    groups[0]["self"]["currentMinutesWatched"] = 30
    end = {} if ends_in is None else {"endAt": stamp(reward_tests.NOW + ends_in)}
    twitch = stored_with_lane_one(reads, clock, groups, **end)
    loop = lane_sync(monkeypatch, twitch)

    def un_pick():
        clock.now += TRACK_SELECTION_REFRESH_SECONDS
        listed(twitch)
        assert listed(twitch) == []
        # The categories are refreshed at once, which leaves the quest out.
        assert twitch.take_opened_watch_reward_start() is True

    def pick_again():
        # No channel is checked: the miner left the category. The sync
        # reads the lanes when the read is due.
        clock.now += TRACK_SELECTION_REFRESH_SECONDS
        assert twitch.take_opened_watch_reward_start() is False

    loop.before_pass[1] = un_pick
    loop.before_pass[3] = pick_again
    loop.run(5)

    assert len(reads.calls) == 3
    assert [view_drop_ids(views) for views in loop.stream_campaigns] == [
        [POKEMON],
        [],
        [],
        [POKEMON],
        [POKEMON],
    ]
    assert twitch._Twitch__drops_condition(loop.streamer) is True
    # And the categories are refreshed now, not at the ordinary refresh
    # hours off: the evaluation watches for it again.
    assert twitch.take_opened_watch_reward_start() is True
    deadlines, _ = reward_tests.evaluate(monkeypatch, twitch, [reward_tests.listing()])
    assert list(deadlines) == ["example-game"]


def test_sync_reads_no_lanes_without_a_stored_quest_on_a_lane(monkeypatch):
    clock = Clock()
    reads = Reads()
    twitch = listing_twitch([watch_group(progress())], reads, clock)
    listed(twitch)
    clock.now += TRACK_SELECTION_REFRESH_SECONDS

    lane_sync(monkeypatch, twitch).run(2)

    assert reads.calls == []


def test_sync_keeps_the_tracks_of_stored_quests_read(monkeypatch):
    # No listing names the quest for longer than tracks are kept: the
    # stored record's track is still read.
    clock = Clock()
    reads = Reads(*[{"track-1": "lane-1"}] * 3)
    twitch = stored_with_lane_one(reads, clock)
    loop = lane_sync(monkeypatch, twitch)

    def much_later():
        clock.now += TRACK_SELECTION_FORGET_SECONDS - 60

    def forget_time():
        clock.now += TRACK_SELECTION_REFRESH_SECONDS

    loop.before_pass[1] = much_later
    loop.before_pass[2] = forget_time
    loop.run(3)

    assert reads.calls == [["track-1"]] * 3
    assert [view_drop_ids(views) for views in loop.stream_campaigns] == [[POKEMON]] * 3


def test_reward_to_claim_on_a_lane_left_is_still_claimed_and_never_watched(
    monkeypatch,
):
    clock = Clock()
    reads = Reads({"track-1": "lane-1"}, {"track-1": "lane-2"})
    groups = lane_choice()
    twitch = stored_with_lane_one(reads, clock, groups)
    claims = []
    twitch.gql.claim_drop_rewards = lambda instance_id: claims.append(
        instance_id
    ) or SimpleNamespace(status=None, errors=["service unavailable"])
    claim_id = "viewer-1#quest-1#group-Pick a Pokemon"
    # Its minutes are in, and the claim fails.
    groups[0]["self"] = progress(status="CLAIMABLE", minutes=60, grants=1)
    listed(twitch)
    assert claims == [claim_id]

    # The account switches to lane 2.
    clock.now += TRACK_SELECTION_REFRESH_SECONDS
    listed(twitch)
    assert len(reads.calls) == 2
    claimed_before = len(claims)
    assert listed(twitch) == [POKEMON, DIGIMON]

    stored = twitch.watch_reward_campaigns["quest-1"]
    assert stored_drop_ids(twitch) == [POKEMON, DIGIMON]
    pokemon = stored["timeBasedDrops"][0]
    assert pokemon["_reward_group"]["claimable"] is True
    assert pokemon["self"]["dropInstanceID"] == claim_id
    # Claimed from the listing again, or queued to be.
    assert claims[claimed_before:] == [claim_id] or reward_tests.claim_retries(twitch)
    reward_tests.claim_again_when_due(twitch)
    assert claims[-1] == claim_id

    # Lane 1 is not watched for: the sync's views, the configured channel
    # and a channel check see lane 2 only.
    loop = lane_sync(monkeypatch, twitch)
    loop.run(2)
    assert [view_drop_ids(views) for views in loop.stream_campaigns] == [[DIGIMON]] * 2
    deadline = twitch._Twitch__active_incomplete_drop_deadline(
        {**stored, "timeBasedDrops": [pokemon]}, set(), set(), set(), log_status=False
    )
    assert deadline is None


def test_reward_to_claim_on_a_lane_un_picked_keeps_the_quest_waiting(monkeypatch):
    clock = Clock()
    reads = Reads({"track-1": "lane-1"}, {})
    groups = lane_choice()
    twitch = stored_with_lane_one(reads, clock, groups)
    twitch.gql.claim_drop_rewards = lambda instance_id: SimpleNamespace(
        status=None, errors=["service unavailable"]
    )
    groups[0]["self"] = progress(status="CLAIMABLE", minutes=60, grants=1)
    clock.now += TRACK_SELECTION_REFRESH_SECONDS
    listed(twitch)

    # Only the reward to claim is listed, and the evaluation finds nothing
    # to watch for: the quest waits for a lane to be picked.
    assert listed(twitch) == [POKEMON]
    stored = twitch.watch_reward_campaigns["quest-1"]
    assert stored["timeBasedDrops"][0]["_reward_group"]["claimable"] is True
    assert stored["_watch_reward"]["locked_groups"] is False
    deadlines, _ = reward_tests.evaluate(monkeypatch, twitch, [reward_tests.listing()])
    assert deadlines == {}
    loop = lane_sync(monkeypatch, twitch)
    loop.run(1)
    assert loop.stream_campaigns == [[]]


@pytest.mark.parametrize("still_listed", [True, False])
def test_category_channel_left_for_a_lane_says_so(monkeypatch, caplog, still_listed):
    clock = Clock()
    reads = Reads({"track-1": "lane-1"}, {})
    twitch = stored_with_lane_one(reads, clock)
    reward_tests.list_on_a_channel(twitch)
    # A channel category discovery picked for the quest.
    loop = reward_tests.CampaignSyncLoop(monkeypatch, twitch)

    def un_pick():
        clock.now += TRACK_SELECTION_REFRESH_SECONDS
        listed(twitch)
        if not still_listed:
            # The channel's check leaves the quest out for the same reason.
            loop.streamer.stream.campaigns_ids = ["other-campaign"]

    loop.before_pass[1] = un_pick
    with caplog.at_level(logging.INFO):
        loop.run(2)

    assert loop.stream_campaigns[1] == []
    [line] = [
        record.getMessage()
        for record in caplog.records
        if "Stopped watching" in record.getMessage()
    ]
    assert "the lane it was watched for is no longer the one selected" in line
    assert "captured" not in line


def test_quest_left_with_a_drop_on_no_lane_is_not_put_down_to_the_lane(
    monkeypatch, caplog
):
    # The lane is un-picked, and the quest still has a drop on no lane to
    # watch for: the channel is left because its check no longer lists the quest.
    clock = Clock()
    reads = Reads({"track-1": "lane-1"}, {})
    twitch = listing_twitch(
        [*lane_choice(), reward_tests.watch_group(progress())], reads, clock
    )
    listed(twitch)
    assert listed(twitch) == [POKEMON, "group-watch#0"]
    reward_tests.list_on_a_channel(twitch)
    loop = reward_tests.CampaignSyncLoop(monkeypatch, twitch)

    def un_picked():
        clock.now += TRACK_SELECTION_REFRESH_SECONDS
        listed(twitch)

    def no_longer_listed():
        loop.streamer.stream.campaigns_ids = ["other-campaign"]

    loop.before_pass[1] = un_picked
    loop.before_pass[2] = no_longer_listed
    with caplog.at_level(logging.INFO):
        loop.run(3)

    # The lane alone did not take the channel off the quest.
    assert [view_drop_ids(views) for views in loop.stream_campaigns] == [
        [POKEMON, "group-watch#0"],
        ["group-watch#0"],
        [],
    ]
    line = reward_tests.stopped_line(caplog)
    assert "because its last check no longer lists " in line
    assert "lane" not in line


def test_failed_channel_lookup_is_not_retried_for_a_lane_not_selected():
    clock = Clock()
    reads = Reads({"track-1": "lane-1"}, {})
    twitch = stored_with_lane_one(reads, clock)
    twitch.watch_reward_pending_starts = set()
    twitch.retry_failed_watch_reward_category({"example-game"})
    # Its lane selected: retried.
    assert twitch.watch_reward_pending_starts

    clock.now += TRACK_SELECTION_REFRESH_SECONDS
    listed(twitch)
    twitch.watch_reward_pending_starts = set()
    twitch.retry_failed_watch_reward_category({"example-game"})

    assert twitch.watch_reward_pending_starts == set()


def test_quest_never_stored_stays_unstored_while_waiting_for_a_lane():
    # #526: evaluated as waiting for a lane to be picked, from the
    # reward-group lookup, as long as no record is stored.
    clock = Clock()
    twitch = listing_twitch(lane_choice(), Reads({}), clock)

    assert listed(twitch) == []
    assert listed(twitch) == []

    assert "quest-1" not in (getattr(twitch, "watch_reward_campaigns", None) or {})


LANE_STORES = {
    "not read": None,
    "never read": TrackSelections(),
    "no lane picked": known(no_pick=["track-1"]),
    "lane-1 picked": known({"track-1": "lane-1"}),
    "lane-2 picked": known({"track-1": "lane-2"}),
}


@pytest.mark.parametrize("store", list(LANE_STORES), ids=list(LANE_STORES))
@pytest.mark.parametrize(
    "groups,converted_under",
    [
        (lane_choice(), "lane-1 picked"),
        ([lane_group()], "lane-1 picked"),
        # Never the selected lane once one is read (see
        # test_lane_without_an_id_is_never_the_selected_one): converted
        # only with none read.
        ([lane_group() | {"lane": {"name": "no ID"}}], "not read"),
    ],
    ids=["choice lane", "only lane", "lane without an ID"],
)
def test_stored_drop_is_judged_by_the_rule_it_was_converted_under(
    groups, converted_under, store
):
    # Converted under a selection that keeps it, then judged later against
    # each selection.
    stored = convert(
        *copy.deepcopy(groups), track_selections=LANE_STORES[converted_under]
    )
    [first] = [
        drop
        for drop in stored["timeBasedDrops"]
        if drop["_reward_group"]["id"] == "group-Pick a Pokemon"
    ]
    assert first["_reward_group"]["lane"] is not None
    now = convert(*copy.deepcopy(groups), track_selections=LANE_STORES[store])
    converted_now = POKEMON in (drop_ids(now) if now is not None else [])

    assert lane_drop_selected(first, LANE_STORES[store]) is converted_now


@pytest.mark.parametrize("store", list(LANE_STORES), ids=list(LANE_STORES))
def test_lane_on_no_track_is_never_converted(store):
    # No drop of it is ever stored, so there is nothing to judge later.
    assert (
        convert(lane_group() | {"track": None}, track_selections=LANE_STORES[store])
        is None
    )


def test_drop_on_no_lane_or_stored_without_one_is_always_watchable():
    no_pick = known(no_pick=["track-1"])
    [drop] = convert(watch_group(progress()))["timeBasedDrops"]
    assert drop["_reward_group"]["lane"] is None
    assert lane_drop_selected(drop, no_pick) is True
    # Stored before drops kept their lane: master's rule kept no choice
    # lane, so nothing in it is bound to one.
    del drop["_reward_group"]["lane"]
    assert lane_drop_selected(drop, no_pick) is True


def test_reward_to_claim_left_out_only_by_its_lane_is_converted_for_its_claim():
    store = known({"track-1": "lane-2"})
    groups = lane_choice()
    groups[0]["self"] = progress(status="CLAIMABLE", minutes=60, grants=1)
    groups[0]["progressCriteria"]["categories"] = [reward_tests.OTHER_CATEGORY]

    result = convert(*groups, track_selections=store)

    assert drop_ids(result) == [POKEMON, DIGIMON]
    pokemon, digimon = result["timeBasedDrops"]
    assert pokemon["_reward_group"]["claimable"] is True
    assert pokemon["_reward_group"]["lane"] == {
        "track": "track-1",
        "lane": "lane-1",
        "choice": True,
    }
    assert lane_drop_selected(pokemon, store) is False
    assert lane_drop_selected(digimon, store) is True
    # It is watched for nowhere: its category is not the campaign's.
    assert result["game"]["id"] == "777"
    assert [category["id"] for category in result["_watch_reward"]["categories"]] == [
        "777"
    ]


def test_quest_with_only_a_reward_to_claim_on_a_lane_still_waits_for_one():
    store = known(no_pick=["track-1"])
    groups = lane_choice()
    groups[0]["self"] = progress(status="CLAIMABLE", minutes=60, grants=1)

    result = convert(*groups, track_selections=store)

    assert drop_ids(result) == [POKEMON]
    assert result["_watch_reward"]["locked_groups"] is False
    assert lane_drop_selected(result["timeBasedDrops"][0], store) is False
    assert waits_for_lane_selection(
        unwatchable_reward_groups(reward_campaign(*groups), store)
    )


@pytest.mark.parametrize(
    "status,criteria",
    [
        ("IN_PROGRESS", {}),
        ("CLAIMED", {}),
        # Left out for another reason too.
        ("CLAIMABLE", {"channels": [{"id": "1"}]}),
    ],
    ids=["nothing to claim", "claimed", "not by its lane alone"],
)
def test_group_left_out_by_its_lane_is_otherwise_not_converted(status, criteria):
    groups = lane_choice()
    groups[0]["self"] = progress(status=status, minutes=60, grants=1)
    groups[0]["progressCriteria"].update(criteria)

    result = convert(*groups, track_selections=known(no_pick=["track-1"]))

    assert result is None


# --- Waiting for a lane to be picked -------------------------------------------


def test_lane_wait_is_logged_once_no_lane_is_known_to_be_selected(caplog):
    store = known(no_pick=["track-1"])

    with caplog.at_level(logging.INFO, logger=LOGGER):
        for _ in range(3):
            assert convert(*lane_choice(), track_selections=store) is None
        convert(*lane_choice(), track_selections=store, id="quest-2")

    assert lane_logs(caplog) == [
        'Reward campaign "Launch Celebration" (quest-1): 2 reward groups on '
        "track track-1, which has 2 lanes; waiting for a lane to be picked on "
        "Twitch - the miner never picks one itself, so it leaves them out",
        'Reward campaign "Launch Celebration" (quest-2): 2 reward groups on '
        "track track-1, which has 2 lanes; waiting for a lane to be picked on "
        "Twitch - the miner never picks one itself, so it leaves them out",
    ]
    record = next(r for r in caplog.records if "waiting for a lane" in r.getMessage())
    assert record.emoji == ":mag:"


def test_lane_wait_is_not_logged_while_the_selection_is_unknown(caplog):
    clock = Clock()
    store = TrackSelections(clock=clock)

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        convert(*lane_choice(), track_selections=store)
        convert(*lane_choice(), track_selections=store)
        # Reads failing, nothing known.
        store.begin_read()
        store.fail_read()
        convert(*lane_choice(), track_selections=store)
        assert lane_logs(caplog) == []
        assert len(lane_logs(caplog, logging.DEBUG)) == 1

        # Read: no lane selected.
        clock.now += 30
        store.finish_read(store.begin_read(), {})
        convert(*lane_choice(), track_selections=store)
        convert(*lane_choice(), track_selections=store)

    assert len(lane_logs(caplog)) == 1


def test_lane_wait_is_not_logged_with_a_lane_selected(caplog):
    store = known({"track-1": "lane-2"})

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        assert drop_ids(convert(*lane_choice(), track_selections=store)) == [DIGIMON]

    assert lane_logs(caplog) == []
    assert lane_logs(caplog, logging.DEBUG) == []


# --- A repeat opened between refreshes keeps its lane ----------------------------


def laned_repeat(group_self):
    """A repeatable group on the only lane (lane-1) of track-1."""
    return watch_group(group_self) | {"track": "track-1", "lane": "lane-1"}


def weekly_chest():
    """A group on no lane, which the lanes never leave out."""
    return watch_group(progress(minutes=12, window=reward_tests.open_window())) | {
        "id": "group-two",
        "name": "Weekly Chest",
    }


@pytest.mark.parametrize(
    "later", [{}, {"track-1": "lane-2"}], ids=["un-picked", "switched"]
)
def test_repeat_opened_between_refreshes_follows_its_lane(later, monkeypatch):
    # The refresh built the campaign while the first repeat was watched for.
    # The next one opens before the next refresh and is added to the
    # campaign the sync holds; once its lane is un-picked or switched, it is
    # no longer watched for, like the drops the refresh built.
    monkeypatch.setattr(
        Twitch, "_Twitch__drop_variant_entries_from_drop", lambda self, drop: []
    )
    gql, _ = reward_tests.channel_listing()
    twitch = reward_tests.bare_twitch(gql)
    clock = Clock()
    store = known({"track-1": "lane-1"}, clock=clock)
    twitch.reward_track_selections = store

    def store_listing(first_repeat_self):
        twitch._Twitch__store_listed_watch_rewards(
            [
                campaign_from_reward_groups(
                    reward_campaign(
                        laned_repeat(first_repeat_self),
                        # The other lane of the track: a choice.
                        lane_group("Pick a Digimon", lane="lane-2"),
                        weekly_chest(),
                    ),
                    now=reward_tests.NOW,
                    track_selections=store,
                )
            ]
        )

    store_listing(progress(minutes=12, window=reward_tests.open_window()))
    reward_tests.list_on_a_channel(twitch)
    loop = reward_tests.CampaignSyncLoop(monkeypatch, twitch)

    def next_repeat_opens():
        # The first repeat earned and claimed: the next one counts from now.
        store_listing(progress(grants=1, window=reward_tests.open_window()))

    def lane_changes():
        clock.now += TRACK_SELECTION_REFRESH_SECONDS
        store.finish_read(store.begin_read(), later)

    loop.before_pass[1] = next_repeat_opens
    loop.before_pass[2] = lane_changes
    loop.run(4)

    assert [view_drop_ids(views) for views in loop.stream_campaigns] == [
        ["group-watch#0", "group-two#0"],
        ["group-watch#1", "group-two#0"],
        ["group-two#0"],
        ["group-two#0"],
    ]
    # Added to the campaign the refresh built, not by another refresh.
    assert [what for _, what in loop.asked if what == "dashboard"] == ["dashboard"]
    # The record keeps it, for the lane picked again.
    assert [
        drop["id"]
        for drop in twitch.watch_reward_campaigns["quest-1"]["timeBasedDrops"]
    ] == ["group-watch#1", "group-two#0"]


def test_drop_carries_its_lane_into_any_campaign_that_holds_it():
    store = known({"track-1": "lane-1"})
    record = campaign_from_reward_groups(
        reward_campaign(laned_repeat(progress()), weekly_chest()),
        now=reward_tests.NOW,
        track_selections=store,
    )
    built = Campaign(record)
    laned, chest = built.drops
    assert laned.reward_lane == {"track": "track-1", "lane": "lane-1", "choice": False}
    assert chest.reward_lane is None
    # A campaign built without that drop, given it later.
    other = Campaign({**record, "timeBasedDrops": record["timeBasedDrops"][1:]})
    other.drops = [laned, *other.drops]

    switched = known({"track-1": "lane-2"})
    assert [drop.id for drop in other.without_unselected_lanes(switched).drops] == [
        chest.id
    ]
    assert other.without_unselected_lanes(store) is other


# --- A lookup follows the lanes read after it ----------------------------------


def lookup_with_reads(store, *answers):
    """lookup_twitch for the lane choice, whose selection reads are answered
    with answers in order."""
    twitch = lookup_twitch(reward_campaign(*lane_choice()), store)
    reads = Reads(*answers)
    twitch.gql.get_reward_track_selections = reads
    return twitch, reads


def test_cold_start_lookup_follows_the_lane_its_own_read_finds():
    # Nothing read yet: the lookup's conversion notes the track, the read
    # that follows finds lane-1, and the answer is converted again with it.
    store = TrackSelections(clock=Clock())
    twitch, reads = lookup_with_reads(store, {"track-1": "lane-1"})

    record, said = twitch._Twitch__load_watch_reward_campaign(reward_tests.listing())

    assert reads.calls == [["track-1"]]
    assert said is None
    # Stored for its categories, without progress (the lookup has none),
    # converted with the lane read.
    assert record["_watch_reward"]["progress_known"] is False
    assert converted_with_lane_one(record)
    assert twitch.watch_reward_campaigns["quest-1"] is record
    # Not held back for an hour.
    assert "quest-1" not in twitch.watch_reward_lookup_failures


def test_cold_start_lookup_evaluates_to_a_deadline(monkeypatch):
    store = TrackSelections(clock=Clock())
    twitch, reads = lookup_with_reads(store, {"track-1": "lane-1"})
    listings = channel_progress(twitch, *lane_choice())

    deadlines, _ = reward_tests.evaluate(monkeypatch, twitch, [reward_tests.listing()])

    # The lookup brings the category, a channel there lane-1's progress.
    assert list(deadlines) == ["example-game"]
    assert listings == ["4242"]
    assert stored_drop_ids(twitch) == [POKEMON]
    assert reads.calls == [["track-1"]]
    # Converted with the lane its own read found: no reads are ordered.
    assert converted_with_lane_one(twitch.watch_reward_campaigns["quest-1"])
    assert lane_reads(twitch) == {}


def test_lookup_is_converted_again_only_when_its_read_changes_a_lane(monkeypatch):
    converted = []
    real = twitch_module.campaign_from_reward_groups

    def counting(*args, **kwargs):
        converted.append(kwargs["track_selections"].lanes())
        return real(*args, **kwargs)

    monkeypatch.setattr(twitch_module, "campaign_from_reward_groups", counting)
    # Known and not due: no read, one conversion.
    twitch, reads = lookup_with_reads(known(no_pick=["track-1"]))
    twitch._Twitch__request_watch_reward_groups("quest-1")
    assert (reads.calls, converted) == ([], [{"track-1": None}])

    # A read that finds what was known: still one.
    converted.clear()
    clock = Clock()
    twitch, reads = lookup_with_reads(known(no_pick=["track-1"], clock=clock), {})
    clock.now += TRACK_SELECTION_REFRESH_SECONDS
    twitch._Twitch__request_watch_reward_groups("quest-1")
    assert (reads.calls, converted) == ([["track-1"]], [{"track-1": None}])


def waiting_lookup(clock):
    """A Twitch whose lookup of the quest found it waiting for a lane: no
    lane is selected on track-1, and no record is stored."""
    store = known(no_pick=["track-1"], clock=clock)
    twitch, reads = lookup_with_reads(store)
    twitch.watch_reward_pending_starts = set()
    record, said = twitch._Twitch__load_watch_reward_campaign(reward_tests.listing())
    assert record is None
    assert waits_for_lane_selection(said["groups"])
    assert said["lane_tracks"] == {"track-1": [True, None]}
    assert "quest-1" in twitch.watch_reward_lookup_failures
    return twitch, reads


def test_lane_picked_after_a_waiting_lookup_ends_its_wait():
    clock = Clock()
    twitch, reads = waiting_lookup(clock)
    reads.answers = [{}, {"track-1": "lane-1"}]

    # Nothing picked at the next read: the wait stands.
    clock.now += TRACK_SELECTION_REFRESH_SECONDS
    twitch._Twitch__follow_quest_lanes()
    assert reads.calls == [["track-1"]]
    assert "quest-1" in twitch.watch_reward_lookup_failures
    assert twitch.take_opened_watch_reward_start() is False

    # Picked on Twitch: the sync's next read, within one refresh interval,
    # ends the wait and has the categories refreshed.
    clock.now += TRACK_SELECTION_REFRESH_SECONDS
    twitch._Twitch__follow_quest_lanes()
    assert reads.calls == [["track-1"]] * 2
    assert "quest-1" not in twitch.watch_reward_lookup_failures
    assert twitch.take_opened_watch_reward_start() is True
    # Once: the next pass finds nothing new.
    twitch._Twitch__follow_quest_lanes()
    assert twitch.take_opened_watch_reward_start() is False

    # The evaluation the refresh makes looks it up again, with the lane.
    record, said = twitch._Twitch__load_watch_reward_campaign(reward_tests.listing())
    assert said is None
    assert converted_with_lane_one(record)


def test_tracks_of_a_waiting_lookup_are_kept_read_by_the_sync():
    # No listing or lookup names the track for longer than tracks are
    # kept: the sync still reads it, for a lane picked later.
    clock = Clock()
    twitch, reads = waiting_lookup(clock)
    reads.answers = [{}] * 3
    clock.now += TRACK_SELECTION_FORGET_SECONDS - 60
    twitch._Twitch__follow_quest_lanes()
    clock.now += TRACK_SELECTION_REFRESH_SECONDS
    twitch._Twitch__follow_quest_lanes()

    assert reads.calls == [["track-1"]] * 2


@pytest.mark.parametrize("word", ["named closed", "ended"])
def test_waiting_lookup_of_a_quest_that_is_over_is_not_followed(word):
    clock = Clock()
    twitch, reads = waiting_lookup(clock)
    ends_at = None if word == "named closed" else (reward_tests.NOW - timedelta(1))
    twitch.watch_reward_listing_word = {
        "quest-1": (
            1,
            word == "named closed",
            "Launch Celebration",
            True,
            ends_at,
            None,
            None,
        )
    }
    reads.answers = [{"track-1": "lane-1"}]
    # Long enough for the lookup's own note of the track to be forgotten.
    clock.now += TRACK_SELECTION_FORGET_SECONDS

    twitch._Twitch__follow_quest_lanes()

    assert reads.calls == []
    assert "quest-1" in twitch.watch_reward_lookup_failures


# --- Cached eligibility follows the lanes -------------------------------------


def discovered_streamer(campaigns_ids):
    """A live channel category discovery picked for the quest's category,
    whose last check counted campaigns_ids."""
    return SimpleNamespace(
        username="quest-channel",
        channel_id="4242",
        is_online=True,
        is_watching=False,
        from_category=True,
        settings=SimpleNamespace(claim_drops=True),
        stream=SimpleNamespace(
            campaigns=[],
            campaigns_ids=list(campaigns_ids),
            game=dict(reward_tests.CATEGORY),
            game_name=lambda: reward_tests.CATEGORY["displayName"],
        ),
    )


def eligible_through(twitch, count):
    twitch.category_campaign_eligibility[("example-game", "quest-channel")] = (
        count,
        count,
    )


@pytest.mark.parametrize(
    "counted,evaluated,eligible_after",
    [
        # The channel's last check counted the quest alone.
        (["quest-1"], [], False),
        # ... or with a Drop campaign, which keeps the channel eligible.
        (["quest-1", "drop-1"], [], True),
        # Discovery counted the category's campaigns, with no check since.
        ([], [{"id": "quest-1"}], False),
        ([], [{"id": "quest-1"}, {"id": "drop-1"}], True),
    ],
    ids=["checked quest", "checked with a drop", "seeded quest", "seeded with a drop"],
)
def test_cached_eligibility_follows_the_lane_selected(
    counted, evaluated, eligible_after
):
    clock = Clock()
    reads = Reads({"track-1": "lane-1"}, {}, {"track-1": "lane-1"})
    twitch = stored_with_lane_one(reads, clock)
    twitch.active_drop_campaigns = {"example-game": evaluated}
    eligible_through(twitch, max(len(counted), len(evaluated)))
    streamer = discovered_streamer(counted)
    drops_condition = twitch._Twitch__drops_condition
    assert drops_condition(streamer) is True

    # Un-picked, read by the sync: no channel check, no discovery pass.
    clock.now += TRACK_SELECTION_REFRESH_SECONDS
    twitch._Twitch__follow_quest_lanes()
    assert len(reads.calls) == 2
    assert drops_condition(streamer) is eligible_after

    # Picked again: it counts again at once.
    clock.now += TRACK_SELECTION_REFRESH_SECONDS
    twitch._Twitch__follow_quest_lanes()
    assert drops_condition(streamer) is True


@pytest.mark.parametrize(
    "evaluated,eligible_after",
    [(["quest-1"], False), (["quest-1", "drop-1"], True)],
    ids=["quest alone", "with a drop"],
)
def test_last_evaluation_with_no_count_follows_the_lane_selected(
    evaluated, eligible_after
):
    # No count for the channel: the last evaluation's campaigns of its
    # category stand in, open to every channel.
    clock = Clock()
    reads = Reads({"track-1": "lane-1"}, {})
    twitch = stored_with_lane_one(reads, clock)
    twitch.active_drop_campaigns = {
        "example-game": [
            {"id": campaign_id, "all_channels": True} for campaign_id in evaluated
        ]
    }
    streamer = discovered_streamer([])
    assert twitch._Twitch__drops_condition(streamer) is True

    clock.now += TRACK_SELECTION_REFRESH_SECONDS
    twitch._Twitch__follow_quest_lanes()

    assert twitch._Twitch__drops_condition(streamer) is eligible_after


def test_cached_eligibility_through_a_quest_on_no_lane_is_untouched():
    clock = Clock()
    twitch = listing_twitch([watch_group(progress())], Reads(), clock)
    listed(twitch)
    assert "quest-1" in twitch.watch_reward_campaigns
    eligible_through(twitch, 1)

    assert twitch._Twitch__drops_condition(discovered_streamer(["quest-1"])) is True


def test_cached_eligibility_for_a_reward_to_claim_on_a_lane_left_is_no_reason():
    # Only its reward to claim is left, on the lane un-picked: nothing to
    # watch for.
    clock = Clock()
    reads = Reads({"track-1": "lane-1"}, {})
    groups = lane_choice()
    twitch = stored_with_lane_one(reads, clock, groups)
    twitch.gql.claim_drop_rewards = lambda instance_id: SimpleNamespace(
        status=None, errors=["service unavailable"]
    )
    groups[0]["self"] = progress(status="CLAIMABLE", minutes=60, grants=1)
    listed(twitch)
    eligible_through(twitch, 1)
    streamer = discovered_streamer(["quest-1"])
    assert twitch._Twitch__drops_condition(streamer) is True

    clock.now += TRACK_SELECTION_REFRESH_SECONDS
    twitch._Twitch__follow_quest_lanes()

    assert twitch._Twitch__drops_condition(streamer) is False


def test_cached_eligibility_stays_off_after_a_listing_drops_the_lane():
    # The quest's lane drop counts in the channel's category; a drop on no
    # lane counts only in another. Once the lane is un-picked, a listing
    # leaves the lane drop out and keeps the other one: that is no reason
    # to watch a channel of this category.
    clock = Clock()
    reads = Reads({"track-1": "lane-1"}, {}, {"track-1": "lane-1"})
    other = watch_group(progress(), categories=[reward_tests.OTHER_CATEGORY])
    twitch = listing_twitch([*lane_choice(), other], reads, clock)
    assert listed(twitch) == ["group-watch#0"]
    assert sorted(listed(twitch)) == sorted([POKEMON, "group-watch#0"])
    twitch.watch_reward_pending_starts = set()
    eligible_through(twitch, 1)
    streamer = discovered_streamer(["quest-1"])
    assert twitch._Twitch__drops_condition(streamer) is True

    clock.now += TRACK_SELECTION_REFRESH_SECONDS
    twitch._Twitch__follow_quest_lanes()
    assert twitch._Twitch__drops_condition(streamer) is False

    assert listed(twitch) == ["group-watch#0"]
    assert twitch._Twitch__drops_condition(streamer) is False

    # Picked again: the categories are refreshed, and a listing that has
    # the drop back counts the channel again.
    clock.now += TRACK_SELECTION_REFRESH_SECONDS
    twitch._Twitch__follow_quest_lanes()
    assert twitch.take_opened_watch_reward_start() is True
    assert sorted(listed(twitch)) == sorted([POKEMON, "group-watch#0"])
    assert twitch._Twitch__drops_condition(streamer) is True


def test_cached_eligibility_through_a_quest_waiting_for_a_lane_is_no_reason():
    # Never stored: its lookup found every group waiting for a lane.
    twitch, _ = waiting_lookup(Clock())
    eligible_through(twitch, 1)

    assert twitch._Twitch__drops_condition(discovered_streamer(["quest-1"])) is False
    # A Drop campaign counted with it keeps the channel eligible.
    assert (
        twitch._Twitch__drops_condition(discovered_streamer(["quest-1", "drop-1"]))
        is True
    )


# --- ... and the badge catalog filter (#549) ----------------------------------

QUEST_BADGE = "Quest Badge"


def lane_badge_catalog(watch_eligible=True):
    """The Drop badge catalog, as confirmed_badge_rewards() gives it, naming
    QUEST_BADGE a badge of the quest's category."""
    return [
        {
            "game_slug": "example-game",
            "game": "Example Game",
            "campaign": "",
            "reward_name": QUEST_BADGE,
            "badge_names": [QUEST_BADGE],
            "watch_eligible": watch_eligible,
        }
    ]


def badge_on_lane_one(groups):
    """groups (lane_choice's) with lane-1's reward the badge QUEST_BADGE."""
    groups[0]["rewards"] = [{"id": "reward-badge", "name": QUEST_BADGE}]
    return groups


def badge_lane_twitch(monkeypatch, groups, owned, catalog=None, before_catalog=None):
    """A Twitch that stored the quest of groups with lane-1 selected, whose
    channel's cached eligibility rests on it alone, and counts it before the
    badge catalog is set (catalog, lane_badge_catalog() by default) with
    the badge inventory read as owned. before_catalog runs before that check.
    A request for the inventory fails the test. Returns the Twitch, its
    clock and the channel."""
    clock = Clock()
    reads = Reads(*[{"track-1": "lane-1"}] * 3)
    twitch = listing_twitch(groups, reads, clock)
    # Converted before the first read, then with it (stored_with_lane_one,
    # for any lane-1 groups).
    assert listed(twitch) == []
    assert POKEMON in listed(twitch)
    if before_catalog is not None:
        before_catalog(twitch)
    eligible_through(twitch, 1)
    streamer = discovered_streamer(["quest-1"])
    assert twitch._Twitch__drops_condition(streamer) is True

    def no_request(self):
        raise AssertionError("the lane-wait check must not read badges")

    monkeypatch.setattr(Twitch, "get_earned_badge_names", no_request)
    twitch.drop_badge_rewards = lane_badge_catalog() if catalog is None else catalog
    twitch.available_badge_names = owned
    # The catalog names the channel's category, or the tests would pass
    # whatever the filter did.
    assert (
        twitch.get_game_name_slug(reward_tests.CATEGORY["displayName"])
        == "example-game"
        == lane_badge_catalog()[0]["game_slug"]
    )
    return twitch, clock, streamer, reads


def lane_one_drop(twitch):
    (drop,) = [
        drop
        for drop in twitch.watch_reward_campaigns["quest-1"]["timeBasedDrops"]
        if drop["id"] == POKEMON
    ]
    return drop


@pytest.mark.parametrize(
    "watch_eligible,owned",
    [(True, {QUEST_BADGE}), (False, set())],
    ids=["owned badge", "non-watch badge"],
)
def test_cached_eligibility_on_a_lane_whose_only_reward_left_is_a_skipped_badge(
    watch_eligible, owned, monkeypatch
):
    # Issue #549: the campaign sync takes the badge out, so nothing on the
    # lane selected is left to watch for in the channel's category.
    twitch, _, streamer, _ = badge_lane_twitch(
        monkeypatch,
        badge_on_lane_one(lane_choice()),
        owned,
        catalog=lane_badge_catalog(watch_eligible),
    )
    drop = lane_one_drop(twitch)
    assert drop["_reward_group"]["finished"] is not True
    assert lane_drop_selected(drop, twitch.reward_track_selections.snapshot())
    assert stored_drop_ids(twitch) == [POKEMON]

    assert twitch._Twitch__drops_condition(streamer) is False


@pytest.mark.parametrize(
    "badge,owned",
    [(True, {"Some Other Badge"}), (False, {QUEST_BADGE})],
    ids=["unowned badge", "no badge"],
)
def test_cached_eligibility_follows_the_lane_beside_a_badge_kept(
    badge, owned, monkeypatch
):
    groups = lane_choice()
    if badge:
        badge_on_lane_one(groups)
    twitch, clock, streamer, reads = badge_lane_twitch(monkeypatch, groups, owned)

    # On the lane selected: the channel is still counted, as without the
    # catalog.
    assert twitch._Twitch__drops_condition(streamer) is True

    # Un-picked: the quest waits for a lane, as without the catalog.
    reads.answers = [{}]
    clock.now += TRACK_SELECTION_REFRESH_SECONDS
    twitch._Twitch__follow_quest_lanes()
    assert twitch._Twitch__drops_condition(streamer) is False


def test_cached_eligibility_counts_an_owned_badge_without_the_badge_catalog(
    monkeypatch,
):
    twitch, _, streamer, _ = badge_lane_twitch(
        monkeypatch, badge_on_lane_one(lane_choice()), {QUEST_BADGE}, catalog=[]
    )

    assert twitch._Twitch__drops_condition(streamer) is True


def test_cached_eligibility_counts_an_owned_badge_before_badges_are_read(
    monkeypatch,
):
    # Only the cached inventory is read: before it is, an owned badge isn't
    # recognised, and no request is sent for it.
    twitch, _, streamer, _ = badge_lane_twitch(
        monkeypatch, badge_on_lane_one(lane_choice()), None
    )

    assert twitch._Twitch__drops_condition(streamer) is True


def test_cached_eligibility_on_a_lane_with_only_an_owned_badge_to_claim(
    monkeypatch,
):
    # Its claim isn't decided here, and a repeat after it is the same badge,
    # which the sync skips too: no reason to watch the channel.
    groups = badge_on_lane_one(lane_choice())

    def claimable(twitch):
        twitch.gql.claim_drop_rewards = lambda instance_id: SimpleNamespace(
            status=None, errors=["service unavailable"]
        )
        groups[0]["self"] = progress(status="CLAIMABLE", minutes=60, grants=1)
        listed(twitch)

    twitch, _, streamer, _ = badge_lane_twitch(
        monkeypatch, groups, {QUEST_BADGE}, before_catalog=claimable
    )
    assert lane_one_drop(twitch)["_reward_group"]["claimable"] is True

    assert twitch._Twitch__drops_condition(streamer) is False


def test_cached_eligibility_on_a_lane_with_an_owned_badge_and_another_reward(
    monkeypatch,
):
    chest = lane_group("Pick a Chest")
    twitch, _, streamer, _ = badge_lane_twitch(
        monkeypatch, [*badge_on_lane_one(lane_choice()), chest], {QUEST_BADGE}
    )
    assert sorted(stored_drop_ids(twitch)) == sorted([POKEMON, "group-Pick a Chest#0"])

    assert twitch._Twitch__drops_condition(streamer) is True


def test_cached_eligibility_counts_a_record_the_badge_filter_cannot_judge(
    monkeypatch,
):
    # A category without its ID can't be made a view of: the record is
    # judged as without the catalog, and the channel stays counted.
    twitch, _, streamer, _ = badge_lane_twitch(
        monkeypatch, badge_on_lane_one(lane_choice()), {QUEST_BADGE}
    )
    record = copy.deepcopy(twitch.watch_reward_campaigns["quest-1"])
    record["_watch_reward"]["categories"] = [{"displayName": "Example Game"}]
    twitch.watch_reward_campaigns["quest-1"] = record

    assert twitch._Twitch__drops_condition(streamer) is True


# --- A lane wake and a lookup on its way ---------------------------------------


def no_answer(operation_name, payload):
    raise RetryError(operation_name, [])


def test_lookup_overtaken_by_a_lane_wake_sets_no_new_wait():
    # A lookup is on its way when the sync reads the lane picked and ends
    # the quest's wait; Twitch then doesn't answer the lookup. Its failure
    # must not bring the wait back: nothing would end it again.
    clock = Clock()
    twitch, reads = waiting_lookup(clock)
    # The wait has run out.
    twitch.watch_reward_lookup_failures.pop("quest-1")
    reads.answers = [{"track-1": "lane-1"}]
    answer = lookup_answer(reward_campaign(*lane_choice()))

    def lane_picked_meanwhile(operation_name, payload):
        clock.now += TRACK_SELECTION_REFRESH_SECONDS
        twitch._Twitch__follow_quest_lanes()
        assert twitch.take_opened_watch_reward_start() is True
        return no_answer(operation_name, payload)

    twitch.gql.post_gql_request_raw = lane_picked_meanwhile
    record, _ = twitch._Twitch__load_watch_reward_campaign(reward_tests.listing())

    assert record is None
    assert reads.calls == [["track-1"]]
    assert "quest-1" not in twitch.watch_reward_lookup_failures
    # The next pass looks it up again, with the lane read.
    twitch.gql.post_gql_request_raw = lambda name, payload: copy.deepcopy(answer)
    record, said = twitch._Twitch__load_watch_reward_campaign(reward_tests.listing())
    assert said is None
    assert converted_with_lane_one(record)


def test_lookup_sent_after_a_lane_wake_still_sets_its_wait():
    clock = Clock()
    twitch, reads = waiting_lookup(clock)
    twitch.watch_reward_lookup_failures.pop("quest-1")
    reads.answers = [{"track-1": "lane-1"}]
    clock.now += TRACK_SELECTION_REFRESH_SECONDS
    twitch._Twitch__follow_quest_lanes()
    assert twitch.take_opened_watch_reward_start() is True

    twitch.gql.post_gql_request_raw = no_answer
    twitch._Twitch__load_watch_reward_campaign(reward_tests.listing())

    assert "quest-1" in twitch.watch_reward_lookup_failures


# --- Stored quests follow every track they name --------------------------------


def finished_and_choice():
    """A finished group on no lane and the two lanes of a choice."""
    finished = watch_group(progress(status="CLAIMED", minutes=60, grants=1), times=1)
    return [finished, *lane_choice()]


def test_record_names_the_tracks_of_groups_left_out():
    stored = convert(
        *finished_and_choice(), track_selections=known(no_pick=["track-1"])
    )

    assert drop_ids(stored) == ["group-watch"]
    assert stored["_watch_reward"]["lane_tracks"] == ["track-1"]


def test_lane_picked_on_a_stored_quest_with_no_lane_drop_is_followed():
    # Stored with only its finished group: no drop is on a lane, but the
    # quest has two lanes to pick from. No listing names it again.
    clock = Clock()
    reads = Reads({}, {}, {}, {"track-1": "lane-1"})
    twitch = listing_twitch(finished_and_choice(), reads, clock)
    twitch.watch_reward_pending_starts = set()
    assert listed(twitch) == ["group-watch"]
    assert stored_drop_ids(twitch) == ["group-watch"]
    # Its first read found the track: no lane picked.
    twitch.take_opened_watch_reward_start()

    # Longer than an unnamed track is kept: the sync still reads it.
    clock.now += TRACK_SELECTION_FORGET_SECONDS - 60
    twitch._Twitch__follow_quest_lanes()
    clock.now += TRACK_SELECTION_REFRESH_SECONDS
    twitch._Twitch__follow_quest_lanes()
    assert twitch.take_opened_watch_reward_start() is False
    # Picked on Twitch: the categories are refreshed for it.
    clock.now += TRACK_SELECTION_REFRESH_SECONDS
    twitch._Twitch__follow_quest_lanes()

    assert reads.calls == [["track-1"]] * 4
    assert twitch.take_opened_watch_reward_start() is True


def test_record_stored_before_lane_tracks_follows_its_drops():
    clock = Clock()
    reads = Reads({"track-1": "lane-1"}, {"track-1": "lane-2"})
    twitch = stored_with_lane_one(reads, clock)
    twitch.watch_reward_pending_starts = set()
    del twitch.watch_reward_campaigns["quest-1"]["_watch_reward"]["lane_tracks"]

    clock.now += TRACK_SELECTION_REFRESH_SECONDS
    twitch._Twitch__follow_quest_lanes()

    assert reads.calls == [["track-1"]] * 2
    assert twitch.take_opened_watch_reward_start() is True


def test_newer_record_keeps_following_the_tracks_of_the_one_it_replaces():
    clock = Clock()
    groups = finished_and_choice()
    twitch = listing_twitch(groups, Reads({}), clock)
    listed(twitch)
    # A later listing without the choice groups (they failed to load, say).
    del groups[1:]
    listed(twitch)

    record = twitch.watch_reward_campaigns["quest-1"]
    assert record["_watch_reward"]["request_order"] > 0
    assert record["_watch_reward"]["lane_tracks"] == ["track-1"]


# --- A lane picked has the quest's lookup and progress read -------------------


def other_and_choice():
    """The two lanes of a choice in the configured category, and a group on
    no lane in another one."""
    other = watch_group(progress(), categories=[reward_tests.OTHER_CATEGORY])
    return [*lane_choice(), other]


def requests_sent(twitch):
    """The lookups and channel listings sent so far."""
    return len(twitch.gql.lookups), len(twitch.gql.listings)


def lane_reads(twitch):
    """The lane reads still ordered (see __order_lane_reads)."""
    return getattr(twitch, "watch_reward_lane_reads", None) or {}


def age_lane_read(twitch, part, seconds):
    """Move the last try of a lane read's part (see __order_lane_reads)
    seconds back, as if that long had passed."""
    reads = twitch.watch_reward_lane_reads
    lane_read = reads["quest-1"]
    reads["quest-1"] = {
        **lane_read,
        f"{part}_tried_at": lane_read[f"{part}_tried_at"] - seconds,
    }


def retry_noted(twitch):
    """Whether the categories are to be refreshed again about
    WATCH_REWARD_PROGRESS_REFRESH_SECONDS from now."""
    due = twitch_module.utc_now() + timedelta(
        seconds=twitch_module.WATCH_REWARD_PROGRESS_REFRESH_SECONDS
    )
    return any(
        abs((moment - due).total_seconds()) < 5
        for moment in twitch.watch_reward_pending_starts
    )


def finished_quest_picked(monkeypatch, clock):
    """A stored quest with only its finished group, on no lane, while no
    lane is picked on its choice; then lane-1 is picked, and read by the
    sync."""
    reads = Reads({}, {"track-1": "lane-1"})
    twitch = listing_twitch(finished_and_choice(), reads, clock)
    twitch.watch_reward_pending_starts = set()
    assert listed(twitch) == ["group-watch"]
    # Nothing to watch for in it: no deadline, nothing read again.
    deadlines, _ = reward_tests.evaluate(monkeypatch, twitch, [reward_tests.listing()])
    assert deadlines == {}
    assert requests_sent(twitch) == (0, 1)

    clock.now += TRACK_SELECTION_REFRESH_SECONDS
    twitch._Twitch__follow_quest_lanes()
    assert twitch.take_opened_watch_reward_start() is True
    return twitch


def category_left_then_picked(monkeypatch, clock):
    """A stored quest whose lane-1 was un-picked, after which a listing
    stored it with only its other group's category, none configured; then
    lane-1 is picked again, and read by the sync."""
    reads = Reads({"track-1": "lane-1"}, {}, {"track-1": "lane-1"})
    twitch = listing_twitch(other_and_choice(), reads, clock)
    twitch.watch_reward_pending_starts = set()
    listed(twitch)
    assert sorted(listed(twitch)) == sorted([POKEMON, "group-watch#0"])
    clock.now += TRACK_SELECTION_REFRESH_SECONDS
    twitch._Twitch__follow_quest_lanes()
    assert listed(twitch) == ["group-watch#0"]
    record = twitch.watch_reward_campaigns["quest-1"]
    assert [category["id"] for category in record["_watch_reward"]["categories"]] == [
        reward_tests.OTHER_CATEGORY["id"]
    ]
    deadlines, _ = reward_tests.evaluate(monkeypatch, twitch, [reward_tests.listing()])
    assert deadlines == {}
    assert requests_sent(twitch) == (0, 3)

    clock.now += TRACK_SELECTION_REFRESH_SECONDS
    twitch._Twitch__follow_quest_lanes()
    assert twitch.take_opened_watch_reward_start() is True
    return twitch


@pytest.mark.parametrize(
    "picked,listed_before",
    [(finished_quest_picked, 1), (category_left_then_picked, 3)],
    ids=["finished group only", "configured category left"],
)
def test_lane_picked_has_the_quest_looked_up_and_read_at_once(
    picked, listed_before, monkeypatch
):
    twitch = picked(monkeypatch, Clock())

    # The evaluation the wake makes, not an hour later: the lookup brings
    # the lane's category, a channel there the lane's group and progress.
    deadlines, _ = reward_tests.evaluate(monkeypatch, twitch, [reward_tests.listing()])

    assert requests_sent(twitch) == (1, listed_before + 1)
    assert list(deadlines) == ["example-game"]
    assert POKEMON in stored_drop_ids(twitch)
    # Both reads answered: the evaluations after it send nothing more.
    assert lane_reads(twitch) == {}
    for _ in range(3):
        deadlines, _ = reward_tests.evaluate(
            monkeypatch, twitch, [reward_tests.listing()]
        )
        assert list(deadlines) == ["example-game"]
    assert requests_sent(twitch) == (1, listed_before + 1)


@pytest.mark.parametrize(
    "failing,picked,sent_after_failure,sent_after_retry",
    [
        # Without the lookup, no configured category to read it from.
        ("lookup", category_left_then_picked, (1, 3), (2, 4)),
        # The lookup answers, but the lane's group fails: no more known of
        # its category than without an answer.
        (PARTIAL, category_left_then_picked, (1, 3), (2, 4)),
        # Without the read, nothing of the lane's group is known.
        ("progress", finished_quest_picked, (1, 2), (1, 3)),
    ],
    ids=["lookup", "lookup with the lane's group failed", "progress"],
)
def test_lane_read_that_finds_no_answer_is_made_again_soon(
    failing, picked, sent_after_failure, sent_after_retry, monkeypatch
):
    twitch = picked(monkeypatch, Clock())
    if failing == "lookup":
        twitch.gql.lookup_answers = [RetryError("RewardCampaignDetails", [])]
    elif failing == PARTIAL:
        twitch.gql.lookup_answers = [PARTIAL]
        failing = "lookup"
    else:
        twitch.gql.silent_listings = 1

    deadlines, _ = reward_tests.evaluate(monkeypatch, twitch, [reward_tests.listing()])

    assert deadlines == {}
    assert requests_sent(twitch) == sent_after_failure
    # Still due, and the categories are refreshed again when it is.
    lane_read = lane_reads(twitch)["quest-1"]
    assert lane_read["lookup"] is (failing == "lookup")
    assert retry_noted(twitch)
    # Not before then.
    reward_tests.evaluate(monkeypatch, twitch, [reward_tests.listing()])
    assert requests_sent(twitch) == sent_after_failure

    age_lane_read(twitch, failing, twitch_module.WATCH_REWARD_PROGRESS_REFRESH_SECONDS)
    deadlines, _ = reward_tests.evaluate(monkeypatch, twitch, [reward_tests.listing()])

    assert list(deadlines) == ["example-game"]
    assert requests_sent(twitch) == sent_after_retry
    assert lane_reads(twitch) == {}


def test_lane_read_finding_no_answer_is_retried_a_few_times_then_left_due(
    monkeypatch,
):
    twitch = category_left_then_picked(monkeypatch, Clock())
    retries = twitch_module.WATCH_REWARD_UNREAD_RETRIES
    twitch.gql.lookup_answers = [RetryError("RewardCampaignDetails", [])] * (
        retries + 1
    )
    for attempt in range(retries + 1):
        if attempt:
            age_lane_read(
                twitch, "lookup", twitch_module.WATCH_REWARD_PROGRESS_REFRESH_SECONDS
            )
        twitch.watch_reward_pending_starts = set()
        reward_tests.evaluate(monkeypatch, twitch, [reward_tests.listing()])
        assert len(twitch.gql.lookups) == attempt + 1
        # A refresh is noted for each retry but the last.
        assert retry_noted(twitch) is (attempt < retries)

    # Still due for the evaluation that comes next.
    age_lane_read(twitch, "lookup", twitch_module.WATCH_REWARD_PROGRESS_REFRESH_SECONDS)
    deadlines, _ = reward_tests.evaluate(monkeypatch, twitch, [reward_tests.listing()])
    assert list(deadlines) == ["example-game"]


def test_lane_steady_on_a_stored_quest_orders_no_reads(monkeypatch):
    clock = Clock()
    reads = Reads(*[{"track-1": "lane-1"}] * 5)
    twitch = stored_with_lane_one(reads, clock)
    twitch.watch_reward_pending_starts = set()
    # The first read found the lane; the listing after it answered.
    assert lane_reads(twitch) == {}
    sent = requests_sent(twitch)

    for _ in range(4):
        clock.now += TRACK_SELECTION_REFRESH_SECONDS
        twitch._Twitch__follow_quest_lanes()
        deadlines, _ = reward_tests.evaluate(
            monkeypatch, twitch, [reward_tests.listing()]
        )
        assert list(deadlines) == ["example-game"]

    assert len(reads.calls) == 5
    assert requests_sent(twitch) == sent
    assert lane_reads(twitch) == {}


def test_lane_un_picked_orders_no_reads(monkeypatch):
    clock = Clock()
    reads = Reads({"track-1": "lane-1"}, {})
    twitch = stored_with_lane_one(reads, clock)
    twitch.watch_reward_pending_starts = set()
    sent = requests_sent(twitch)

    clock.now += TRACK_SELECTION_REFRESH_SECONDS
    twitch._Twitch__follow_quest_lanes()
    assert twitch.take_opened_watch_reward_start() is True
    deadlines, _ = reward_tests.evaluate(monkeypatch, twitch, [reward_tests.listing()])

    assert deadlines == {}
    assert requests_sent(twitch) == sent


def test_waiting_lookup_a_lane_wake_ordered_is_retried_soon(monkeypatch):
    # Never stored: its lookup found every group waiting for a lane. The
    # lookup the pick calls for finds no answer.
    clock = Clock()
    twitch, reads = waiting_lookup(clock)
    twitch.watch_reward_lookup_failures.pop("quest-1")
    reads.answers = [{"track-1": "lane-1"}]
    clock.now += TRACK_SELECTION_REFRESH_SECONDS
    twitch._Twitch__follow_quest_lanes()
    assert twitch.take_opened_watch_reward_start() is True
    answer = lookup_answer(reward_campaign(*lane_choice()))
    lookups = []

    def lookup(operation_name, payload):
        lookups.append(operation_name)
        if len(lookups) == 1:
            return no_answer(operation_name, payload)
        return copy.deepcopy(answer)

    twitch.gql.post_gql_request_raw = lookup
    listings = channel_progress(twitch, *lane_choice())

    deadlines, _ = reward_tests.evaluate(monkeypatch, twitch, [reward_tests.listing()])
    assert deadlines == {}
    assert len(lookups) == 1
    assert listings == []
    assert retry_noted(twitch)
    # Not before then.
    reward_tests.evaluate(monkeypatch, twitch, [reward_tests.listing()])
    assert len(lookups) == 1

    twitch.watch_reward_lookup_failures[
        "quest-1"
    ] -= twitch_module.WATCH_REWARD_PROGRESS_REFRESH_SECONDS
    assert "quest-1" in lane_reads(twitch)
    deadlines, _ = reward_tests.evaluate(monkeypatch, twitch, [reward_tests.listing()])

    # The lookup brings the category, a channel there lane-1's progress;
    # both answered, the reads the wake ordered are done.
    assert len(lookups) == 2
    assert list(deadlines) == ["example-game"]
    assert listings == ["4242"]
    assert stored_drop_ids(twitch) == [POKEMON]
    assert lane_reads(twitch) == {}


@pytest.mark.parametrize(
    "added", [False, True], ids=["still waiting", "stored with what loaded"]
)
def test_waiting_lookup_a_lane_wake_ordered_answering_in_part_is_retried_soon(
    added, monkeypatch
):
    # Never stored: its lookup found every group waiting for a lane. The
    # lookup the pick calls for answers, but lane-1's group fails. With a
    # group added since in a category that isn't configured, the quest is
    # stored with that group alone, and nothing is read from it.
    clock = Clock()
    twitch, reads = waiting_lookup(clock)
    twitch.watch_reward_lookup_failures.pop("quest-1")
    reads.answers = [{"track-1": "lane-1"}] * 2
    clock.now += TRACK_SELECTION_REFRESH_SECONDS
    twitch._Twitch__follow_quest_lanes()
    assert twitch.take_opened_watch_reward_start() is True
    groups = other_and_choice() if added else lane_choice()
    lookups = []

    def lookup(operation_name, payload):
        lookups.append(operation_name)
        structure = reward_campaign(*copy.deepcopy(groups))
        for group in structure["rewardGroups"]:
            group.pop("self", None)
        if len(lookups) == 1:
            return partial_answer(structure)
        return {"data": {"dropsCampaign": structure}}

    def progress_query(channel_id):
        return SimpleNamespace(
            campaigns=[
                campaign_from_channel_progress(
                    reward_campaign(*groups),
                    track_selections=twitch.reward_track_selections,
                )
            ],
            campaigns_available=True,
        )

    twitch.gql.post_gql_request_raw = lookup
    twitch.gql.get_channel_drop_campaigns_progress = progress_query

    deadlines, _ = reward_tests.evaluate(monkeypatch, twitch, [reward_tests.listing()])
    assert deadlines == {}
    assert len(lookups) == 1
    assert ("quest-1" in twitch.watch_reward_campaigns) is added
    # Not taken for an answer: still due, soon.
    assert lane_reads(twitch)["quest-1"]["lookup"] is True
    assert retry_noted(twitch)
    # Not before then.
    reward_tests.evaluate(monkeypatch, twitch, [reward_tests.listing()])
    assert len(lookups) == 1
    # The sync's next pass still follows it.
    clock.now += TRACK_SELECTION_REFRESH_SECONDS
    twitch._Twitch__follow_quest_lanes()
    assert "quest-1" in lane_reads(twitch)

    retry = twitch_module.WATCH_REWARD_PROGRESS_REFRESH_SECONDS
    if not added:
        twitch.watch_reward_lookup_failures["quest-1"] -= retry
    age_lane_read(twitch, "lookup", retry)
    deadlines, _ = reward_tests.evaluate(monkeypatch, twitch, [reward_tests.listing()])

    assert len(lookups) == 2
    assert list(deadlines) == ["example-game"]
    assert lane_reads(twitch) == {}


# --- A quest stored while the sync looks at the quests -------------------------


def test_lane_read_ordered_while_the_sync_takes_the_quests_is_kept(monkeypatch):
    # The sync takes the quests it follows: none yet. Before it forgets the
    # lane reads of quests it doesn't follow, a channel's first listing
    # stores the quest with only its finished group, and the read that
    # listing calls for finds lane-1 picked, which orders the quest's reads.
    clock = Clock()
    twitch = listing_twitch(finished_and_choice(), Reads({"track-1": "lane-1"}), clock)
    twitch.watch_reward_pending_starts = set()
    waiting_lane_lookups = Twitch._Twitch__waiting_lane_lookups
    landed = []

    def listing_lands(self):
        found = waiting_lane_lookups(self)
        if not landed:
            landed.append(True)
            assert listed(self) == ["group-watch"]
            assert "quest-1" in lane_reads(self)
        return found

    monkeypatch.setattr(Twitch, "_Twitch__waiting_lane_lookups", listing_lands)
    twitch._Twitch__follow_quest_lanes()
    monkeypatch.setattr(Twitch, "_Twitch__waiting_lane_lookups", waiting_lane_lookups)

    assert landed == [True]
    assert "quest-1" in lane_reads(twitch)
    assert twitch.take_opened_watch_reward_start() is True
    deadlines, _ = reward_tests.evaluate(monkeypatch, twitch, [reward_tests.listing()])

    # The lookup and the read it ordered, at the evaluation the wake makes.
    assert requests_sent(twitch) == (1, 2)
    assert list(deadlines) == ["example-game"]
    assert POKEMON in stored_drop_ids(twitch)


class LockWithHook:
    """A lock that calls before_acquire before each acquire."""

    def __init__(self, before_acquire):
        self.lock = threading.Lock()
        self.before_acquire = before_acquire

    def __enter__(self):
        self.before_acquire()
        self.lock.acquire()
        return self

    def __exit__(self, *exc_info):
        self.lock.release()


def test_quest_stored_while_a_lane_read_wakes_the_quests_is_woken(monkeypatch):
    # A channel listing converted while no lane was picked on track-1 is
    # stored once the sync's read of track-1 has found lane-1 picked, before
    # the wake that read calls for looks at the stored quests.
    clock = Clock()
    reads = Reads()
    twitch = listing_twitch(finished_and_choice(), reads, clock)
    twitch.watch_reward_pending_starts = set()
    store = twitch.reward_track_selections
    store.note_groups([{"track": "track-1", "lane": "any"}])
    assert store.begin_read() == ["track-1"]
    store.finish_read(["track-1"], {})
    requested = (time.time(), next(twitch_module._WATCH_REWARD_REQUEST_ORDER))
    response = twitch.gql.get_channel_drop_campaigns_progress("1")
    assert [
        drop["id"]
        for campaign in response.campaigns
        for drop in campaign["timeBasedDrops"]
    ] == ["group-watch"]
    landing = []

    def listing_lands():
        # Once, right after the read: at the wake's lock or its look at the
        # stored quests, whichever comes first.
        if landing == ["read"]:
            landing.append("stored")
            twitch._Twitch__store_listed_watch_rewards(response.campaigns, requested)

    open_stored_quests = Twitch._Twitch__open_stored_quests

    def open_stored_then_land(self):
        found = open_stored_quests(self)
        listing_lands()
        return found

    reads.answers = [{"track-1": "lane-1"}]
    reads.during = lambda: landing.append("read")
    twitch.watch_reward_lock = LockWithHook(listing_lands)
    monkeypatch.setattr(Twitch, "_Twitch__open_stored_quests", open_stored_then_land)
    clock.now += TRACK_SELECTION_REFRESH_SECONDS
    twitch._Twitch__follow_quest_lanes()
    monkeypatch.setattr(Twitch, "_Twitch__open_stored_quests", open_stored_quests)

    assert landing == ["read", "stored"]
    assert "quest-1" in lane_reads(twitch)
    assert twitch.take_opened_watch_reward_start() is True
    deadlines, _ = reward_tests.evaluate(monkeypatch, twitch, [reward_tests.listing()])

    assert requests_sent(twitch) == (1, 2)
    assert list(deadlines) == ["example-game"]


def listing_converted_before_the_read(twitch):
    """A channel listing of the quest converted while no lane of track-1 is
    known (never read), and the request order of its send; not stored."""
    requested = (time.time(), next(twitch_module._WATCH_REWARD_REQUEST_ORDER))
    response = twitch.gql.get_channel_drop_campaigns_progress("1")
    [campaign] = response.campaigns
    assert [drop["id"] for drop in campaign["timeBasedDrops"]] == ["group-watch"]
    assert campaign["_watch_reward"]["converted_lanes"] == {"track-1": [False, None]}
    return response.campaigns, requested


@pytest.mark.parametrize("lands", ["after the wake", "after the pass"])
def test_quest_stored_after_a_lane_read_woke_the_quests_is_still_read(
    lands, monkeypatch
):
    # A channel listing converted while no lane of track-1 was known is
    # stored only once the sync's read found lane-1 picked and the wake that
    # read calls for has looked at the stored quests (none) and released its
    # lock. Its record holds only the finished group: nothing to watch for,
    # nothing read again for an hour, unless its storage orders the reads.
    clock = Clock()
    reads = Reads({"track-1": "lane-1"})
    twitch = listing_twitch(finished_and_choice(), reads, clock)
    twitch.watch_reward_pending_starts = set()
    campaigns, requested = listing_converted_before_the_read(twitch)
    wake_for_lane_changes = Twitch._Twitch__wake_for_lane_changes
    woken = []

    def wake_then_land(self, tracks, picked=()):
        wake_for_lane_changes(self, tracks, picked)
        woken.append(set(picked))
        assert lane_reads(self) == {}
        if lands == "after the wake":
            self._Twitch__store_listed_watch_rewards(campaigns, requested)

    monkeypatch.setattr(Twitch, "_Twitch__wake_for_lane_changes", wake_then_land)
    twitch._Twitch__follow_quest_lanes()
    monkeypatch.setattr(Twitch, "_Twitch__wake_for_lane_changes", wake_for_lane_changes)
    assert woken == [{"track-1"}]
    if lands == "after the pass":
        assert "quest-1" not in twitch.watch_reward_campaigns
        twitch._Twitch__store_listed_watch_rewards(campaigns, requested)

    assert reads.calls == [["track-1"]]
    assert stored_drop_ids(twitch) == ["group-watch"]
    assert "quest-1" in lane_reads(twitch)
    assert twitch.take_opened_watch_reward_start() is True
    deadlines, _ = reward_tests.evaluate(monkeypatch, twitch, [reward_tests.listing()])

    # The lookup and the progress read, at the evaluation the order makes.
    assert requests_sent(twitch) == (1, 2)
    assert list(deadlines) == ["example-game"]
    assert POKEMON in stored_drop_ids(twitch)
    assert lane_reads(twitch) == {}
    # Converted with the lane read now: the next passes order nothing.
    record = twitch.watch_reward_campaigns["quest-1"]
    assert record["_watch_reward"]["converted_lanes"] == {"track-1": [True, "lane-1"]}
    for _ in range(2):
        twitch._Twitch__follow_quest_lanes()
        assert lane_reads(twitch) == {}
    reward_tests.evaluate(monkeypatch, twitch, [reward_tests.listing()])
    assert requests_sent(twitch) == (1, 2)


def test_sync_orders_the_reads_of_a_quest_converted_before_its_lane(monkeypatch):
    # The record converted before lane-1 was read has no lane read ordered
    # (forgotten, say): the sync's next pass orders it, with no read of the
    # lanes due and none changed.
    clock = Clock()
    reads = Reads()
    twitch = listing_twitch(finished_and_choice(), reads, clock)
    campaigns, requested = listing_converted_before_the_read(twitch)
    store = twitch.reward_track_selections
    store.finish_read(store.begin_read(), {"track-1": "lane-1"})
    twitch._Twitch__store_listed_watch_rewards(campaigns, requested)
    lane_reads(twitch).pop("quest-1", None)
    twitch.watch_reward_pending_starts = set()

    twitch._Twitch__follow_quest_lanes()

    assert reads.calls == []
    assert "quest-1" in lane_reads(twitch)
    assert twitch.take_opened_watch_reward_start() is True
    deadlines, _ = reward_tests.evaluate(monkeypatch, twitch, [reward_tests.listing()])
    assert requests_sent(twitch) == (1, 2)
    assert list(deadlines) == ["example-game"]
    assert lane_reads(twitch) == {}


@pytest.mark.parametrize(
    "first,later",
    [
        # Converted before any read; the read finds no lane picked.
        (None, {}),
        # Converted with lane-1, which stays picked.
        ({"track-1": "lane-1"}, {"track-1": "lane-1"}),
        # Converted with lane-1, un-picked since.
        ({"track-1": "lane-1"}, {}),
    ],
    ids=["unknown then none picked", "steady", "un-picked"],
)
def test_record_converted_with_no_lane_picked_since_orders_no_reads(
    first, later, monkeypatch
):
    clock = Clock()
    reads = Reads(*([first] if first is not None else []), later)
    twitch = listing_twitch(finished_and_choice(), reads, clock)
    twitch.watch_reward_pending_starts = set()
    if first is not None:
        store = twitch.reward_track_selections
        store.note_groups(lane_choice())
        twitch._Twitch__refresh_track_selections()
    listed(twitch)
    record = twitch.watch_reward_campaigns["quest-1"]
    assert record["_watch_reward"]["converted_lanes"] == {
        "track-1": [False, None] if first is None else [True, "lane-1"]
    }
    assert lane_reads(twitch) == {}
    sent = requests_sent(twitch)
    clock.now += TRACK_SELECTION_REFRESH_SECONDS

    for _ in range(2):
        twitch._Twitch__follow_quest_lanes()
        assert lane_reads(twitch) == {}
    reward_tests.evaluate(monkeypatch, twitch, [reward_tests.listing()])

    assert len(reads.calls) == 2
    assert twitch.reward_track_selections.snapshot().lane_of("track-1") == (
        True,
        later.get("track-1"),
    )
    assert requests_sent(twitch) == sent


@pytest.mark.parametrize("selected, exhausted", [("lane-1", False), ("lane-2", True)])
def test_drops_exhausted_leaves_out_a_lane_not_selected(selected, exhausted, caplog):
    # A quest whose only unfinished drop is on a lane: earnable only while
    # that lane is the one selected on Twitch, as the streams get it.
    record = campaign_from_reward_groups(
        reward_campaign(laned_repeat(progress())),
        now=reward_tests.NOW,
        track_selections=known({"track-1": "lane-1"}),
    )
    twitch = reward_tests.bare_twitch()
    twitch.reward_track_selections = known({"track-1": selected})

    with caplog.at_level(logging.INFO):
        twitch._Twitch__note_drops_exhausted([Campaign(record)])

    assert twitch.drops_exhausted is exhausted
    assert (
        any(
            getattr(record, "event", None) is twitch_module.Events.DROPS_EXHAUSTED
            for record in caplog.records
        )
        is exhausted
    )
