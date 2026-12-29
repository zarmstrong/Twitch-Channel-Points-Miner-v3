"""DropInventory (classes/DropInventory.py), driven directly with a fake state
and fake hooks, and the Twitch delegates that build it (#280)."""

import copy
import inspect
import itertools
import logging
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from TwitchChannelPointsMiner.classes import DropInventory as drop_inventory_module
from TwitchChannelPointsMiner.classes import Twitch as twitch_module
from TwitchChannelPointsMiner.classes.DropInventory import (
    DropInventory,
    DropInventoryHooks,
)
from TwitchChannelPointsMiner.classes.entities.Campaign import CAMPAIGN_CLAIMED_KEY
from TwitchChannelPointsMiner.classes.gql.Errors import RetryError
from TwitchChannelPointsMiner.classes.Twitch import Twitch

NOW = datetime(2030, 1, 1)
GRACE = 3600
FUTURE = "2099-01-01T00:00:00Z"
FUTURE_EPOCH = datetime(2099, 1, 1, tzinfo=timezone.utc).timestamp()


def make_state(**overrides):
    # No claims, signatures or unsignable fields: they are read with getattr.
    state = SimpleNamespace(
        gql=None,
        awarded_game_event_drops={},
        log_drop_checks=False,
        completed_drop_campaigns=set(),
        completed_drop_campaigns_lock=threading.Lock(),
        inventory_completions_lock=threading.Lock(),
        completed_badge_campaign_signature_lock=threading.Lock(),
    )
    for name, value in overrides.items():
        setattr(state, name, value)
    return state


def parse_datetime(value):
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ") if value else None


class Hooks:
    """Fake hooks that record their calls."""

    def __init__(self, state, request_order=None, **results):
        self.calls = []
        self.results = results
        self.hooks = DropInventoryHooks(
            state=state,
            log_drop_check=self.hook("log_drop_check"),
            cache_drop_inventory_progress=self.hook("cache_drop_inventory_progress"),
            reward_group_finished_ids=self.hook("reward_group_finished_ids", ()),
            parse_twitch_datetime=self.hook("parse_twitch_datetime", parse_datetime),
            reward_group_prune_grace_seconds=self.hook(
                "reward_group_prune_grace_seconds", GRACE
            ),
            slugify=self.hook(
                "slugify", lambda value: value.strip().lower().replace(" ", "-")
            ),
            utc_now=self.hook("utc_now", lambda: NOW),
            request_order=request_order or itertools.count(1),
        )

    def hook(self, name, default=None):
        def call(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            result = self.results.get(name, default)
            return result(*args, **kwargs) if callable(result) else result

        return call

    def called(self, name):
        return [(args, kwargs) for hook, args, kwargs in self.calls if hook == name]


def make_inventory(state=None, **results):
    state = make_state() if state is None else state
    fake = Hooks(state, **results)
    return DropInventory(fake.hooks), state, fake


def reader(inventory=None, errors=None, raises=None, **state):
    """A DropInventory whose Inventory request answers as given."""

    def get_inventory():
        if raises is not None:
            raise raises
        return SimpleNamespace(inventory=inventory, errors=errors)

    return make_inventory(
        make_state(gql=SimpleNamespace(get_inventory=get_inventory), **state)
    )


def error(*path):
    return SimpleNamespace(path=list(path) or None, message="failed")


def drop(drop_id="d1", claimed=False, minutes=0, required=10):
    return {
        "id": drop_id,
        "requiredMinutesWatched": required,
        "self": {"isClaimed": claimed, "currentMinutesWatched": minutes},
    }


def in_progress(campaign_id="c1", *drops, **fields):
    return {"id": campaign_id, "timeBasedDrops": list(drops), **fields}


def completed(campaign_id="c1", name="Cape", game="Example Game", ends_at=FUTURE):
    return {
        "campaign": {
            "id": campaign_id,
            "name": name,
            "endAt": ends_at,
            "game": {"displayName": game} if game else None,
        }
    }


def signature(name="cape", game="example-game", ends_at=FUTURE_EPOCH):
    return (game, name, ends_at)


@pytest.fixture(autouse=True)
def fresh_thread_state():
    thread_state = drop_inventory_module._drop_inventory_state
    thread_state.__dict__.clear()
    yield thread_state
    thread_state.__dict__.clear()


# ---- the inventory read ------------------------------------------------------


def test_a_read_returns_the_inventory_and_records_what_it_shows(
    monkeypatch, fresh_thread_state
):
    monkeypatch.setattr(drop_inventory_module.time, "monotonic", lambda: 123.0)
    awarded = {"id": "reward-1", "name": "Badge"}
    nameless = {"name": "Hat", "imageURL": "art"}
    data = {
        "completedRewardCampaigns": [completed()],
        "dropCampaignsInProgress": [],
        "gameEventDrops": [awarded, nameless, "not a dict", {}],
    }
    inventory, state, fake = reader(data, errors=[], log_drop_checks=True)

    assert inventory.get_inventory() is data

    assert state.awarded_game_event_drops["reward-1"] is awarded
    assert state.awarded_game_event_drops["Hat|art"] is nameless
    assert state.completed_drop_campaigns == {"c1"}
    assert state.completed_badge_campaign_signature_cache == {signature()}
    assert fake.called("cache_drop_inventory_progress") == [((data,), {})]
    assert fresh_thread_state.inventory is data
    assert fresh_thread_state.started == 123.0
    assert fresh_thread_state.error_paths == frozenset()
    [((summary,), kwargs)] = fake.called("log_drop_check")
    assert summary == (
        "inventory summary campaigns_in_progress=0 game_event_rewards=4"
        " cached_game_event_rewards=3 completed_campaigns=1"
    )
    assert kwargs == {"level": logging.DEBUG}


def test_a_partial_read_warns_and_keeps_the_error_paths(caplog, fresh_thread_state):
    path = ("currentUser", "inventory", "dropCampaignsInProgress")
    data = {"completedRewardCampaigns": [], "dropCampaignsInProgress": None}
    inventory, state, fake = reader(data, errors=[error(*path)])

    with caplog.at_level(logging.DEBUG):
        assert inventory.get_inventory() is data

    [record] = caplog.records
    assert record.levelno == logging.WARNING
    assert "Twitch returned partial drops inventory data" in record.getMessage()
    assert fake.called("log_drop_check") == []
    assert fresh_thread_state.error_paths == frozenset({path})


def test_an_error_on_the_awarded_rewards_alone_is_only_a_debug_line(caplog):
    data = {"completedRewardCampaigns": [], "gameEventDrops": None}
    inventory, state, fake = reader(
        data, errors=[error("currentUser", "inventory", "gameEventDrops")]
    )

    with caplog.at_level(logging.DEBUG):
        assert inventory.get_inventory() is data

    assert caplog.records == []
    [((message,), kwargs)] = fake.called("log_drop_check")
    assert "partial drops inventory data" in message
    assert kwargs == {"level": logging.DEBUG}


def test_no_inventory_is_a_failed_load(caplog, fresh_thread_state):
    fresh_thread_state.inventory = {"from": "an earlier read"}
    fresh_thread_state.error_paths = frozenset({("old",)})
    inventory, state, fake = reader(None, errors=["service error"])

    assert inventory.get_inventory() == {}

    [record] = caplog.records
    assert record.levelno == logging.ERROR
    assert "Twitch returned no inventory" in record.getMessage()
    assert "service error" in record.getMessage()
    assert fresh_thread_state.inventory is None
    assert fresh_thread_state.error_paths == frozenset()
    assert fake.calls == []


def test_a_request_that_gave_up_is_a_failed_load(caplog, fresh_thread_state):
    inventory, state, fake = reader(raises=RetryError("Inventory", []))

    assert inventory.get_inventory() == {}

    [record] = caplog.records
    assert record.levelno == logging.ERROR
    assert "Unable to load drops inventory" in record.getMessage()
    assert fresh_thread_state.inventory is None


@pytest.mark.parametrize("kind", [ValueError, KeyError, TypeError])
def test_a_response_that_cannot_be_parsed_is_a_failed_load(kind, fresh_thread_state):
    inventory, state, fake = reader(raises=kind("bad"))

    assert inventory.get_inventory() == {}

    assert fake.called("log_drop_check") == [
        (("failed to parse inventory response",), {})
    ]
    assert fresh_thread_state.inventory is None


class RecordingLock:
    """A real lock that logs, on each acquire, which recorded locks the
    thread already held."""

    def __init__(self, name, log, held):
        self.name, self.log, self.held = name, log, held
        self.lock = threading.Lock()

    def __enter__(self):
        self.log.append((self.name, tuple(self.held)))
        assert self.lock.acquire(timeout=2)
        self.held.append(self.name)
        return self

    def __exit__(self, *error):
        self.held.remove(self.name)
        self.lock.release()


def test_a_read_updates_both_completion_records_under_the_completions_lock():
    log, held = [], []
    locks = {
        name: RecordingLock(name, log, held)
        for name in (
            "inventory_completions_lock",
            "completed_drop_campaigns_lock",
            "completed_badge_campaign_signature_lock",
        )
    }
    inventory, state, fake = reader({"completedRewardCampaigns": [completed()]})
    for name, lock in locks.items():
        setattr(state, name, lock)
    fake.results["cache_drop_inventory_progress"] = lambda data: log.append(
        ("progress cached", tuple(held))
    )

    inventory.get_inventory()

    outer = ("inventory_completions_lock",)
    assert log == [
        ("progress cached", ()),
        ("inventory_completions_lock", ()),
        # The completed campaign IDs.
        ("completed_drop_campaigns_lock", outer),
        # The signatures: the known ones are read, then the new ones merged.
        ("completed_badge_campaign_signature_lock", outer),
        ("completed_badge_campaign_signature_lock", outer),
    ]
    assert held == []


@pytest.mark.parametrize(
    "name", ["completed_drop_campaigns_lock", "inventory_completions_lock"]
)
def test_a_missing_lock_is_created_once_on_the_state(name):
    state = make_state()
    delattr(state, name)
    inventory, state, fake = make_inventory(state)

    lock = getattr(inventory, name)()

    assert getattr(state, name) is lock
    assert getattr(inventory, name)() is lock


# ---- completedRewardCampaigns --------------------------------------------------

LIST = ("currentUser", "inventory", "completedRewardCampaigns")
ABSENT = object()


@pytest.mark.parametrize(
    "delivered, errors, expected, state",
    [
        ([], [], [], "loaded"),
        ([], [error(*LIST)], [], "loaded"),
        ([None, {"id": "c1"}], [error(*LIST, 0)], [None, {"id": "c1"}], "loaded"),
        ([None], [], [None], "loaded"),
        ([None], [error(*LIST, 0)], None, "errored"),
        (None, [error(*LIST)], None, "errored"),
        (ABSENT, [error("currentUser")], None, "errored"),
        (ABSENT, [error()], None, "errored"),
        (None, [error("currentUser", "inventory", "other")], ABSENT, "missing"),
        (None, [], ABSENT, "missing"),
        (ABSENT, [], ABSENT, "missing"),
    ],
)
def test_the_completions_say_whether_they_can_be_trusted(
    delivered, errors, expected, state
):
    data = {"dropCampaignsInProgress": []}
    if delivered is not ABSENT:
        data["completedRewardCampaigns"] = delivered
    inventory, _, _ = reader(data, errors=errors)

    loaded = inventory.get_inventory()

    assert loaded.get("completedRewardCampaigns", ABSENT) == expected
    assert DropInventory.drops_inventory_completions_state(loaded) == state
    assert DropInventory.drops_inventory_completions_loaded(loaded) is (
        state == "loaded"
    )


@pytest.mark.parametrize("inventory", [None, {}, []])
def test_an_inventory_that_did_not_load_is_unavailable(inventory):
    assert DropInventory.drops_inventory_loaded(inventory) is False
    assert DropInventory.drops_inventory_completions_state(inventory) == "unavailable"


# ---- completed and reopened IDs ---------------------------------------------------


def test_completed_drops_come_from_the_inventory_the_state_and_the_hook():
    state = make_state(
        accepted_drop_ids={"accepted"}, restored_finished_drop_ids={"restored"}
    )
    inventory, state, fake = make_inventory(
        state, reward_group_finished_ids={"listed": 1}
    )
    data = {
        "dropCampaignsInProgress": [
            None,
            in_progress("c1", drop("d1", claimed=True), drop("d2", minutes=10), None),
        ]
    }

    assert inventory.completed_drop_ids_from_inventory(data) == {
        "d1",
        "accepted",
        "restored",
        "listed",
    }


def test_completed_campaigns_are_the_listed_ones_and_those_with_every_drop_done():
    state = make_state(watch_reward_campaigns={"quest": {}})
    inventory, state, fake = make_inventory(state)
    data = {
        "completedRewardCampaigns": [
            completed("listed"),
            {"id": 7},
            {"campaign": {"campaign": {"id": "nested"}}},
            # A quest the miner watches is judged by its own drops.
            completed("quest"),
            None,
        ],
        "dropCampaignsInProgress": [
            in_progress("done", drop("d1", claimed=True), drop("d2", minutes=10)),
            in_progress("open", drop("d3", claimed=True), drop("d4", minutes=9)),
            in_progress("no-minutes", drop("d5", required=0)),
            in_progress("no-drops"),
        ],
    }

    assert inventory.completed_campaign_ids_from_inventory(data) == {
        "listed",
        "7",
        "nested",
        "done",
    }


def test_a_reopened_campaign_leaves_the_completions_and_its_signatures():
    reopened = in_progress(
        "c1",
        drop("d1", claimed=True),
        drop("d2"),
        name="Cape",
        endAt=FUTURE,
        game={"displayName": "Example Game"},
    )
    old_ids = {"c1", "c2"}
    state = make_state(
        completed_drop_campaigns=old_ids,
        completed_badge_campaign_signatures_by_id={
            "c1": signature("old name"),
            "c2": signature("hat"),
        },
        # The one without an ID in the map matches the campaign's own fields.
        completed_badge_campaign_signature_cache={
            signature("old name"),
            signature("cape"),
            signature("hat"),
        },
    )
    inventory, state, fake = make_inventory(state)

    result = inventory.merge_completed_drop_campaigns(
        {"completedRewardCampaigns": [], "dropCampaignsInProgress": [reopened]}
    )

    assert result == set()
    assert state.completed_drop_campaigns == {"c2"}
    assert old_ids == {"c1", "c2"}
    assert state.completed_badge_campaign_signatures_by_id == {"c2": signature("hat")}
    assert state.completed_badge_campaign_signature_cache == {signature("hat")}
    assert fake.called("log_drop_check") == [
        (
            (
                "Campaigns reopened after completion, mining them again: c1",
                logging.DEBUG,
            ),
            {},
        )
    ]


def test_a_signature_another_completed_campaign_has_is_not_forgotten():
    state = make_state(
        completed_drop_campaigns={"c1", "c2"},
        completed_badge_campaign_signatures_by_id={
            "c1": signature(),
            "c2": signature(),
        },
        completed_badge_campaign_signature_cache={signature()},
    )
    inventory, state, fake = make_inventory(state)

    inventory.merge_completed_drop_campaigns(
        {
            "completedRewardCampaigns": [],
            "dropCampaignsInProgress": [in_progress("c1", drop())],
        }
    )

    assert state.completed_badge_campaign_signatures_by_id == {"c2": signature()}
    assert state.completed_badge_campaign_signature_cache == {signature()}


@pytest.mark.parametrize("completions", [{}, {"completedRewardCampaigns": None}])
def test_nothing_is_reopened_without_the_completions_list(completions):
    inventory, state, fake = make_inventory(make_state(completed_drop_campaigns={"c1"}))

    inventory.merge_completed_drop_campaigns(
        {**completions, "dropCampaignsInProgress": [in_progress("c1", drop())]}
    )

    assert state.completed_drop_campaigns == {"c1"}


def test_a_completion_the_inventory_backs_is_no_longer_the_listings():
    claims = {"c1": (4, True, True, None), "c2": (5, True, True, None)}
    state = make_state(listing_campaign_claims=claims)
    inventory, state, fake = make_inventory(state)

    inventory.merge_completed_drop_campaigns(
        {"completedRewardCampaigns": [completed()]}
    )

    assert state.listing_campaign_claims == {
        "c1": (4, True, False, None),
        "c2": (5, True, True, None),
    }
    assert claims["c1"] == (4, True, True, None)


# ---- what the channel listings report -----------------------------------------------


def listed(campaign_id="c1", claimed=True, ends_at=None):
    return {"id": campaign_id, CAMPAIGN_CLAIMED_KEY: claimed, "endAt": ends_at}


def stamp(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def test_the_newest_listing_of_a_campaign_decides():
    inventory, state, fake = make_inventory()

    inventory.remember_claimed_listed_campaigns([listed()], requested=(0, 5))
    assert state.completed_drop_campaigns == {"c1"}
    assert state.listing_campaign_claims == {"c1": (5, True, True, None)}

    # Sent before it, landed after it.
    inventory.remember_claimed_listed_campaigns(
        [listed(claimed=False)], requested=(9, 4)
    )
    assert state.completed_drop_campaigns == {"c1"}

    inventory.remember_claimed_listed_campaigns(
        [listed(claimed=False)], requested=(0, 6)
    )
    assert state.completed_drop_campaigns == set()
    assert state.listing_campaign_claims == {"c1": (6, False, False, None)}


def test_a_listing_does_not_take_back_the_inventorys_completion():
    inventory, state, fake = make_inventory(make_state(completed_drop_campaigns={"c1"}))

    inventory.remember_claimed_listed_campaigns([listed()], requested=(0, 1))
    assert state.listing_campaign_claims == {"c1": (1, True, False, None)}
    inventory.remember_claimed_listed_campaigns(
        [listed(claimed=False)], requested=(0, 2)
    )

    assert state.completed_drop_campaigns == {"c1"}


def test_a_listing_without_an_order_takes_the_next_of_the_shared_counter():
    order = itertools.count(41)
    state = make_state()
    inventory = DropInventory(Hooks(state, request_order=order).hooks)

    inventory.remember_claimed_listed_campaigns([listed()])

    assert state.listing_campaign_claims["c1"][0] == 41
    assert next(order) == 42


def test_records_of_ended_campaigns_are_pruned_with_the_completion_they_own():
    ended = NOW - timedelta(seconds=GRACE + 1)
    within_grace = NOW - timedelta(seconds=GRACE)
    state = make_state(
        completed_drop_campaigns={"owned", "backed", "grace"},
        listing_campaign_claims={
            "owned": (8, True, True, ended),
            "backed": (3, True, False, ended),
            "grace": (4, True, True, within_grace),
        },
        listing_claims_pruned_order=6,
    )
    inventory, state, fake = make_inventory(state)

    inventory.remember_claimed_listed_campaigns(
        # An ended campaign is not recorded.
        [listed("new", claimed=False), listed("late", ends_at=stamp(ended))],
        requested=(0, 9),
    )

    assert set(state.listing_campaign_claims) == {"grace", "new"}
    assert state.completed_drop_campaigns == {"backed", "grace"}
    assert state.listing_claims_pruned_order == 8


def test_a_listing_in_flight_across_a_prune_is_not_recorded():
    inventory, state, fake = make_inventory(make_state(listing_claims_pruned_order=8))

    inventory.remember_claimed_listed_campaigns([listed()], requested=(0, 8))
    assert state.completed_drop_campaigns == set()
    assert state.listing_campaign_claims == {}

    inventory.remember_claimed_listed_campaigns([listed()], requested=(0, 9))
    assert state.completed_drop_campaigns == {"c1"}


def test_a_listing_that_names_no_campaign_changes_nothing():
    inventory, state, fake = make_inventory()

    for campaigns in (None, [], ["junk", {"id": ""}]):
        inventory.remember_claimed_listed_campaigns(campaigns)

    assert not hasattr(state, "listing_campaign_claims")
    assert fake.calls == []


# ---- signatures of completed campaigns -------------------------------------------------


def test_the_signature_cache_grows_and_only_with_full_signatures():
    inventory, state, fake = make_inventory()

    inventory.record_completed_badge_campaigns(
        {"completedRewardCampaigns": [completed(), completed("c2", "Hat", game=None)]}
    )
    inventory.record_completed_badge_campaigns(
        {"completedRewardCampaigns": [completed("c3", "Scarf")]}
    )
    inventory.record_completed_badge_campaigns({"completedRewardCampaigns": None})

    assert state.completed_badge_campaign_signature_cache == {
        signature(),
        signature("scarf"),
    }
    assert state.completed_badge_campaign_signatures_by_id == {
        "c1": signature(),
        "c3": signature("scarf"),
    }


def test_an_errored_entry_is_matched_by_what_is_known_of_it():
    state = make_state(completed_badge_campaign_signatures_by_id={"known": signature()})
    inventory, state, fake = make_inventory(state)

    signatures = inventory.completed_badge_campaign_signatures(
        {
            "completedRewardCampaigns": [
                completed("known", name=None, game=None, ends_at=None),
                completed("c2", "Hat", game=None),
                completed("over", "Over", game=None, ends_at="2020-01-01T00:00:00Z"),
                completed("no-name", name=None),
                None,
            ]
        }
    )

    assert signatures == {signature(), signature("hat", game=None)}
    assert inventory.completed_badge_campaign_signatures(None) == set()


def test_the_cached_signatures_depend_on_how_the_inventory_loaded():
    inventory, state, fake = make_inventory()
    get = inventory.completed_badge_campaign_signatures_or_cached
    missing = {"dropCampaignsInProgress": []}
    errored = {"completedRewardCampaigns": None}

    assert get({}) is None
    assert get(errored) is None
    assert get(missing) == set()

    cache = {signature()}
    state.completed_badge_campaign_signature_cache = cache
    partial = completed("c2", "Hat", game=None)
    assert get({"completedRewardCampaigns": [partial]}) == {
        signature(),
        signature("hat", game=None),
    }
    for unusable in ({}, errored, missing):
        assert get(unusable) == cache
        assert get(unusable) is not cache
    assert cache == {signature()}


def test_unrecognizable_completions_warn_hourly_and_once_per_count(monkeypatch, caplog):
    clock = [1000.0]
    monkeypatch.setattr(drop_inventory_module.time, "monotonic", lambda: clock[0])
    inventory, state, fake = make_inventory()

    def warns(advance, count):
        clock[0] += advance
        caplog.clear()
        fake.calls.clear()
        inventory.record_completed_badge_campaigns(
            {"completedRewardCampaigns": [None] * count}
        )
        warned = [record.levelno for record in caplog.records]
        # Without a warning the count is still a debug line.
        assert len(fake.called("log_drop_check")) == (count > 0 and not warned)
        return warned == [logging.WARNING]

    hour = drop_inventory_module.COMPLETED_BADGE_UNSIGNABLE_WARNING_SECONDS
    assert warns(0, 1)
    assert not warns(hour - 1, 2)
    assert warns(1, 2)
    assert state.completed_badge_campaign_unsignable_count == 2
    assert state.completed_badge_campaign_unsignable_warned_at == clock[0]
    assert not warns(hour, 2)
    assert not warns(0, 0)
    assert warns(0, 1)


@pytest.mark.parametrize(
    "game, name, ends_at, expected",
    [
        ("Example Game", " CAPE ", datetime(2099, 1, 1), True),
        ("Other", "Cape", datetime(2099, 1, 1), False),
        ("Example Game", "Hat", datetime(2099, 1, 1), False),
        ("Example Game", "Cape", datetime(2098, 1, 1), False),
        # An errored game is a wildcard.
        ("Other", "Any Game", datetime(2099, 1, 1), True),
        ("Example Game", "Cape", None, False),
        ("", "Any Game", datetime(2099, 1, 1), False),
        ("Example Game", None, datetime(2099, 1, 1), False),
    ],
)
def test_a_campaign_is_matched_by_game_name_and_end(game, name, ends_at, expected):
    inventory, state, fake = make_inventory()
    signatures = {signature(), signature("any game", game=None)}

    match = inventory.campaign_matches_completed_signature
    assert match(game, name, ends_at, signatures) is expected
    assert match(game, name, ends_at, set()) is False


# ---- merge_campaign_inventory_progress ----------------------------------------------


def test_inventory_progress_is_merged_into_a_copy_of_the_campaign():
    inventory, state, fake = make_inventory()
    campaign = in_progress("c1", {"id": "d1"}, {"id": "d2"}, allow={"channels": []})
    progress = in_progress(
        "c1", drop("d1", minutes=4), drop("d3"), allow={"channels": ["x"]}
    )
    before = copy.deepcopy((campaign, progress))

    merged = inventory.merge_campaign_inventory_progress(campaign, progress)

    assert [d["id"] for d in merged["timeBasedDrops"]] == ["d1", "d2", "d3"]
    assert merged["timeBasedDrops"][0]["self"]["currentMinutesWatched"] == 4
    assert "self" not in merged["timeBasedDrops"][1]
    assert merged["allow"] == {"channels": ["x"]}
    assert (campaign, progress) == before


def test_a_campaign_without_drops_takes_the_inventorys_record_and_keeps_its_allow():
    inventory, state, fake = make_inventory()

    merged = inventory.merge_campaign_inventory_progress(
        {"id": "c1", "allow": {"channels": ["x"]}}, in_progress("c1", drop())
    )

    assert merged == in_progress("c1", drop(), allow={"channels": ["x"]})


# ---- Twitch wiring ----------------------------------------------------------------


HOOK_METHODS = {
    "log_drop_check": "_Twitch__log_drop_check",
    "cache_drop_inventory_progress": "_Twitch__cache_drop_inventory_progress",
    "reward_group_finished_ids": "_Twitch__reward_group_finished_ids",
    "parse_twitch_datetime": "_Twitch__parse_twitch_datetime",
    "reward_group_prune_grace_seconds": "_Twitch__reward_group_prune_grace_seconds",
    "slugify": "_Twitch__slugify",
}

INSTANCE_DELEGATES = {
    "_Twitch__completed_drop_ids_from_inventory": "completed_drop_ids_from_inventory",
    "_Twitch__completed_campaign_ids_from_inventory": (
        "completed_campaign_ids_from_inventory"
    ),
    "_Twitch__completed_drop_campaigns_lock": "completed_drop_campaigns_lock",
    "_Twitch__inventory_completions_lock": "inventory_completions_lock",
    "_Twitch__merge_completed_drop_campaigns": "merge_completed_drop_campaigns",
    "_Twitch__remember_claimed_listed_campaigns": "remember_claimed_listed_campaigns",
    "_Twitch__merge_campaign_inventory_progress": "merge_campaign_inventory_progress",
    "completed_badge_campaign_signatures": "completed_badge_campaign_signatures",
    "_Twitch__record_completed_badge_campaigns": "record_completed_badge_campaigns",
    "completed_badge_campaign_signatures_or_cached": (
        "completed_badge_campaign_signatures_or_cached"
    ),
    "_Twitch__campaign_matches_completed_signature": (
        "campaign_matches_completed_signature"
    ),
    "_Twitch__get_inventory": "get_inventory",
}

STATIC_DELEGATES = {
    "drops_inventory_loaded": "drops_inventory_loaded",
    "drops_inventory_completions_state": "drops_inventory_completions_state",
    "drops_inventory_completions_loaded": "drops_inventory_completions_loaded",
    "_Twitch__completed_record_campaign": "completed_record_campaign",
}


@pytest.mark.parametrize("delegate, method", INSTANCE_DELEGATES.items())
def test_each_delegate_builds_an_inventory_over_its_twitch(
    monkeypatch, delegate, method
):
    signature_of_method = inspect.signature(getattr(DropInventory, method))
    assert inspect.signature(getattr(Twitch, delegate)) == signature_of_method
    calls = []
    result = object()

    def recorder(self, *args, **kwargs):
        calls.append((self, signature_of_method.bind(self, *args, **kwargs)))
        return result

    monkeypatch.setattr(DropInventory, method, recorder)
    twitch = object.__new__(Twitch)
    names = list(signature_of_method.parameters)[1:]
    given = {name: f"the {name}" for name in names}

    assert getattr(twitch, delegate)(*given.values()) is result

    [(inventory, bound_arguments)] = calls
    # Each argument as given.
    assert bound_arguments.arguments == {"self": inventory, **given}
    assert type(inventory) is DropInventory
    hooks = inventory._hooks
    assert hooks.state is twitch
    assert inventory._state is twitch
    for hook, twitch_method in HOOK_METHODS.items():
        bound = getattr(hooks, hook)
        assert bound.__self__ is twitch, hook
        assert bound.__func__ is getattr(Twitch, twitch_method), hook
    assert hooks.utc_now is twitch_module.utc_now
    assert hooks.request_order is twitch_module._WATCH_REWARD_REQUEST_ORDER


def test_an_omitted_request_order_reaches_the_inventory_as_none(monkeypatch):
    calls = []
    monkeypatch.setattr(
        DropInventory,
        "remember_claimed_listed_campaigns",
        lambda self, campaigns, requested="not given": calls.append(requested),
    )

    object.__new__(Twitch)._Twitch__remember_claimed_listed_campaigns([])

    assert calls == [None]


@pytest.mark.parametrize("delegate, method", STATIC_DELEGATES.items())
def test_each_static_delegate_returns_the_inventorys_answer(
    monkeypatch, delegate, method
):
    assert isinstance(vars(Twitch)[delegate], staticmethod)
    assert inspect.signature(getattr(Twitch, delegate)) == inspect.signature(
        getattr(DropInventory, method)
    )
    monkeypatch.setattr(
        DropInventory, method, staticmethod(lambda value: (method, value))
    )

    assert getattr(Twitch, delegate)("value") == (method, "value")


@pytest.mark.parametrize(
    "now, expected", [(datetime(2030, 1, 1), {"c1"}), (datetime(2099, 1, 1), set())]
)
def test_a_patched_twitch_clock_reaches_the_listing_prune(monkeypatch, now, expected):
    # Tests fix the clock through twitch_module.utc_now; the inventory must
    # read that clock, not its own module's.
    monkeypatch.setattr(twitch_module, "utc_now", lambda: now)
    twitch = object.__new__(Twitch)

    twitch._Twitch__remember_claimed_listed_campaigns(
        [listed(ends_at="2031-01-01T00:00:00Z")]
    )

    assert getattr(twitch, "completed_drop_campaigns", set()) == expected


def test_the_locks_are_twitchs_own():
    twitch = object.__new__(Twitch)

    completed_lock = twitch._Twitch__completed_drop_campaigns_lock()
    completions_lock = twitch._Twitch__inventory_completions_lock()

    assert twitch.completed_drop_campaigns_lock is completed_lock
    assert twitch.inventory_completions_lock is completions_lock
    assert twitch._Twitch__completed_drop_campaigns_lock() is completed_lock


def test_the_signature_lock_falls_back_to_one_module_lock():
    lock_of = drop_inventory_module._completed_badge_signature_lock
    fallback = drop_inventory_module._COMPLETED_BADGE_SIGNATURE_FALLBACK_LOCK
    own = threading.Lock()

    assert lock_of(object.__new__(Twitch)) is fallback
    assert lock_of(object.__new__(Twitch)) is fallback
    assert lock_of(SimpleNamespace(completed_badge_campaign_signature_lock=own)) is own


def test_what_twitch_and_the_inventory_share():
    assert twitch_module._drop_inventory_state is (
        drop_inventory_module._drop_inventory_state
    )
    assert drop_inventory_module.logger.name == twitch_module.__name__
    assert "_drop_inventory" not in Twitch.__slots__
    assert "_Twitch__drop_inventory" not in Twitch.__slots__
