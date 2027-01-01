"""The startup scrape's reconcile of awarded inventory rewards (gameEventDrops)
takes an award as a drop's only when the award falls inside the drop's own
window, and never for a drop the inventory itself lists (#706): an award
names only its reward, so an earlier award of a reward of the same name (a
previous campaign's drop) must not mark an unrelated row captured."""

import json
from datetime import timedelta
from types import SimpleNamespace

import pytest

from TwitchChannelPointsMiner.classes.entities.Drop import parse_datetime, utc_now
from TwitchChannelPointsMiner.classes.Twitch import Twitch
from tests.test_confirmed_drop_rows import REQUIRED, Miner, award, twitch_time

# Taken before any test's harness replaces it.
REAL_GET_INVENTORY = Twitch.__dict__["_Twitch__get_inventory"]

DROP_STARTS = twitch_time(days=2)
DROP_ENDS = twitch_time(days=-5)
# A previous campaign's drop of a reward with the same name.
EARLIER_AWARD = twitch_time(days=30)
# Made while the drop ran: it could be the drop's own.
AWARD_IN_WINDOW = twitch_time(minutes=1)


@pytest.fixture
def miner(monkeypatch, tmp_path):
    return Miner(monkeypatch, tmp_path, start_at=DROP_STARTS, end_at=DROP_ENDS)


def scrape(miner, *listed, awards):
    """A restart's startup scrape of an Inventory answer."""
    miner.new_session()
    miner.inventory.append(
        {"dropCampaignsInProgress": list(listed), "gameEventDrops": list(awards)}
    )
    miner.twitch.scrape_drop_progress_from_inventory()


def scrape_real_read(miner, answer, errors=()):
    """A restart's startup scrape whose Inventory read goes through the real
    DropInventory.get_inventory, Twitch answering `answer` with GraphQL
    errors at `errors` (paths)."""
    miner.new_session()
    miner.monkeypatch.setattr(Twitch, "_Twitch__get_inventory", REAL_GET_INVENTORY)
    response = SimpleNamespace(
        inventory=answer,
        errors=[SimpleNamespace(path=path, message="failed") for path in errors],
    )
    miner.twitch.gql = SimpleNamespace(get_inventory=lambda: response)
    miner.twitch.scrape_drop_progress_from_inventory()


def file_row(miner):
    (row,) = miner.file_rows()
    return row["status"], row["current_minutes_watched"]


def test_the_row_keeps_the_drops_start(miner):
    miner.sync(miner.in_progress(10))

    expected = parse_datetime(DROP_STARTS).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    assert [row.get("drop_start_at") for row in miner.file_rows()] == [expected]
    assert [row.get("drop_start_at") for row in miner.memory_rows()] == [expected]
    # The end too, to the microsecond; drop_end_at stays cut to the second.
    exact_end = parse_datetime(DROP_ENDS)
    assert [
        (row.get("drop_end_at_exact"), row["drop_end_at"]) for row in miner.file_rows()
    ] == [
        (
            exact_end.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            exact_end.strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
    ]


def test_an_award_made_a_moment_before_the_drop_started_leaves_it(
    monkeypatch, tmp_path
):
    """The start is kept to the microsecond (review round 1): cut to the
    second, an award made within the start's second but before it got in."""
    starts = utc_now().replace(microsecond=500_000) - timedelta(days=2)
    fmt = "%Y-%m-%dT%H:%M:%S.%fZ"
    just_before = (starts - timedelta(milliseconds=400)).strftime(fmt)
    assert just_before[:19] == starts.strftime(fmt)[:19]
    miner = Miner(
        monkeypatch, tmp_path, start_at=starts.strftime(fmt), end_at=DROP_ENDS
    )
    miner.sync(miner.in_progress(10))

    scrape(miner, awards=[award(awarded_at=just_before)])

    assert file_row(miner) == ("in_progress", 10)


def test_an_earlier_award_of_the_reward_leaves_the_row_in_progress(miner):
    """The issue's scenario: the drop is in progress, and the inventory lists
    an award of a reward of the same name made before the drop started."""
    scrape(miner, miner.in_progress(10), awards=[award(awarded_at=EARLIER_AWARD)])

    assert file_row(miner) == ("in_progress", 10)


def test_an_award_leaves_a_drop_the_inventory_lists(miner):
    """The inventory's own entry says the drop is 10 minutes in: an award of
    its reward, even one made while it ran, is another drop's."""
    scrape(miner, miner.in_progress(10), awards=[award(awarded_at=AWARD_IN_WINDOW)])

    assert file_row(miner) == ("in_progress", 10)


def test_an_award_made_before_the_drop_started_leaves_it_once_its_campaign_left(
    miner,
):
    miner.sync(miner.in_progress(10))

    scrape(miner, awards=[award(awarded_at=EARLIER_AWARD)])

    assert file_row(miner) == ("in_progress", 10)


def test_an_award_made_after_the_drop_ended_leaves_it(monkeypatch, tmp_path):
    ended = Miner(
        monkeypatch, tmp_path, start_at=twitch_time(days=9), end_at=twitch_time(days=2)
    )
    ended.sync(ended.in_progress(10))
    assert [row["status"] for row in ended.file_rows()] == ["failed"]

    scrape(ended, awards=[award(awarded_at=AWARD_IN_WINDOW)])

    assert [row["status"] for row in ended.file_rows()] == ["failed"]


def test_an_award_in_the_drops_last_second_captures_it(monkeypatch, tmp_path):
    """drop_end_at is saved to the second, so an award within the end's
    second may be inside the window (review loop round 1)."""
    fmt = "%Y-%m-%dT%H:%M:%S.%fZ"
    ends = utc_now().replace(microsecond=500_000) - timedelta(days=2)
    ended = Miner(
        monkeypatch, tmp_path, start_at=twitch_time(days=9), end_at=ends.strftime(fmt)
    )
    ended.sync(ended.in_progress(10))
    assert [row["status"] for row in ended.file_rows()] == ["failed"]
    assert [row["drop_end_at"] for row in ended.file_rows()] == [
        ends.strftime("%Y-%m-%dT%H:%M:%SZ")
    ]

    in_last_second = (ends - timedelta(milliseconds=250)).strftime(fmt)
    scrape(ended, awards=[award(awarded_at=in_last_second)])

    assert [row["status"] for row in ended.file_rows()] == ["captured"]


def test_a_partial_inventory_answer_marks_nothing(miner):
    """An error nulled the campaigns in progress: the drop may still be
    listed there, 10 minutes in (review loop round 1). Read through the real
    DropInventory.get_inventory, which keeps the answer's error paths."""
    miner.sync(miner.in_progress(10))

    scrape_real_read(
        miner,
        {
            "dropCampaignsInProgress": None,
            "gameEventDrops": [award(awarded_at=AWARD_IN_WINDOW)],
        },
        errors=[["currentUser", "inventory", "dropCampaignsInProgress"]],
    )

    assert file_row(miner) == ("in_progress", 10)


def test_a_null_campaign_list_without_an_error_is_none_in_progress(miner):
    """How Twitch answers an account with no campaigns in progress, as the
    sync reads it too (review loop round 2): the award finishes the row."""
    miner.sync(miner.in_progress(10))

    scrape_real_read(
        miner,
        {
            "dropCampaignsInProgress": None,
            "gameEventDrops": [award(awarded_at=AWARD_IN_WINDOW)],
        },
        # Errors elsewhere don't make the campaign list unreadable.
        errors=[["currentUser", "inventory", "gameEventDrops", 3, "game"]],
    )

    assert file_row(miner) == ("captured", REQUIRED)


def test_an_award_a_moment_after_the_drop_ended_leaves_it(monkeypatch, tmp_path):
    """The end is kept to the microsecond for the reconcile (review loop
    round 2): an award 0.366 s after an end at a whole second is after it,
    though drop_end_at, cut to the second, reads the same second."""
    fmt = "%Y-%m-%dT%H:%M:%S.%fZ"
    ends = utc_now().replace(microsecond=0) - timedelta(days=2)
    ended = Miner(
        monkeypatch, tmp_path, start_at=twitch_time(days=9), end_at=ends.strftime(fmt)
    )
    ended.sync(ended.in_progress(10))
    assert [row["status"] for row in ended.file_rows()] == ["failed"]

    just_after = (ends + timedelta(milliseconds=366)).strftime(fmt)
    scrape(ended, awards=[award(awarded_at=just_after)])

    assert [row["status"] for row in ended.file_rows()] == ["failed"]


def test_an_award_in_the_window_captures_the_row_once_its_campaign_left(miner):
    """What the reconcile is for: Twitch awarded the drop without a claim, and
    its campaign is no longer in the inventory."""
    miner.sync(miner.in_progress(10))

    scrape(miner, awards=[award(awarded_at=AWARD_IN_WINDOW)])

    assert file_row(miner) == ("captured", REQUIRED)


def test_a_row_saved_without_a_start_isnt_captured(miner):
    """A row an older version wrote has no drop_start_at, so an earlier award
    can't be told from the drop's own."""
    miner.sync(miner.in_progress(10))
    path = miner.tmp_path / "drops_by_category.json"
    data = json.loads(path.read_text())
    for row in data["drops"]:
        row.pop("drop_start_at", None)
    path.write_text(json.dumps(data))

    scrape(miner, awards=[award(awarded_at=AWARD_IN_WINDOW)])

    assert file_row(miner) == ("in_progress", 10)
