"""History records the rewards Twitch awards without a claim (the inventory's
gameEventDrops) when the awarded drops reconcile marks their rows captured
(#414)."""

import json
import math
import os
import sqlite3
import threading
from contextlib import closing
from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from TwitchChannelPointsMiner.classes import Twitch as twitch_module
from TwitchChannelPointsMiner.classes import DropInventory as drop_inventory_module
from TwitchChannelPointsMiner.classes.Twitch import Twitch
from TwitchChannelPointsMiner.history import journal as journal_module
from TwitchChannelPointsMiner.history.importer import JournalImporter
from TwitchChannelPointsMiner.history.journal import Journal, list_segments
from TwitchChannelPointsMiner.history.store import HistoryStore

T0 = 1_800_000_000.0
AWARDED = "2026-07-03T18:25:20.366Z"
AWARDED_AT = datetime(2026, 7, 3, 18, 25, 20, 366000, tzinfo=timezone.utc).timestamp()
IMAGE = "https://static-cdn.jtvnw.net/twitch-quests-assets/REWARD/m16.jpeg"


@pytest.fixture
def twitch(monkeypatch, tmp_path):
    twitch = object.__new__(Twitch)
    twitch.analytics_mutex = threading.RLock()
    # A plain Lock, so a test can see whether it is held.
    twitch.drops_report_file_lock = threading.Lock()
    twitch.drop_report_state = {}
    twitch.track_drop_item_art = False
    monkeypatch.setattr(twitch_module.Settings, "enable_analytics", True)
    monkeypatch.setattr(
        twitch_module.Settings, "analytics_path", str(tmp_path), raising=False
    )
    return twitch


@pytest.fixture
def journal(tmp_path, monkeypatch):
    writer = Journal(monotonic=lambda: 0.0, clock=lambda: T0)
    writer.start(str(tmp_path / "journal"))
    monkeypatch.setattr(journal_module, "JOURNAL", writer)
    yield writer
    writer.stop()


@pytest.fixture
def store(tmp_path):
    instance = HistoryStore(str(tmp_path / "history.sqlite3"))
    instance.initialize()
    return instance


def written(journal, kind="drop"):
    found = []
    for name in list_segments(journal.folder):
        with open(os.path.join(journal.folder, name), "rb") as handle:
            found += [json.loads(raw) for raw in handle.read().split(b"\n") if raw]
    return [record for record in found if record["kind"] == kind]


def row(drop_id="d1", item_name="M16A1", status="in_progress", **fields):
    entry = {
        "x": 1,
        "datetime": "2026-07-03 18:00:00",
        "category": "Example Game",
        "campaign": "Campaign",
        "item_name": item_name,
        "benefit": f"{item_name} skin",
        "streamer": "watcher",
        "drop_id": drop_id,
        "status": status,
        "current_minutes_watched": 10,
        "minutes_required": 60,
        "percentage_progress": 16,
        "failed_to_achieve": False,
        "item_art_url": None,
        # Before every award the tests list, so the reconcile can take one
        # as the drop's.
        "drop_start_at": "2026-05-01T00:00:00Z",
    }
    entry.update(fields)
    return entry


def write_rows(tmp_path, *entries):
    (tmp_path / "drops_by_category.json").write_text(
        json.dumps({"drops": list(entries)})
    )


def read_rows(tmp_path):
    data = json.loads((tmp_path / "drops_by_category.json").read_text())
    return {item["drop_id"]: item for item in data["drops"]}


def award(name="M16A1", last_awarded_at=AWARDED, reward_id="r-1", image=IMAGE):
    reward = {"__typename": "UserDropReward", "name": name}
    if reward_id is not None:
        reward["id"] = reward_id
    if image is not None:
        reward["imageURL"] = image
    if last_awarded_at is not None:
        reward["lastAwardedAt"] = last_awarded_at
    return reward


def inventory(*rewards):
    # No campaigns in progress: the rows' campaigns left the inventory.
    return {"dropCampaignsInProgress": [], "gameEventDrops": list(rewards)}


def reconcile(twitch, the_inventory):
    return twitch._Twitch__reconcile_awarded_game_event_drops(the_inventory)


def test_a_captured_award_is_recorded_once_with_its_award_time(
    tmp_path, twitch, journal
):
    write_rows(tmp_path, row())

    assert reconcile(twitch, inventory(award())) == 1

    assert read_rows(tmp_path)["d1"]["status"] == "captured"
    (record,) = written(journal)
    assert record["drop_id"] == "d1"
    assert record["claim_key"] == "game-event|r-1|2026-07-03T18:25:20.366000Z"
    assert record["name"] == "M16A1"
    assert record["benefits"] == ["M16A1 skin"]
    assert record["game"] == "Example Game"
    assert record["campaign"] == "Campaign"
    assert record["campaign_id"] is None
    assert record["minutes_required"] == 60
    assert record["quest"] is False
    assert record["already_claimed"] is False
    assert record["image"] is None
    assert record["claimed_at"] == AWARDED_AT


def test_the_award_name_stands_in_for_a_missing_benefit(tmp_path, twitch, journal):
    twitch.track_drop_item_art = True
    write_rows(tmp_path, row(benefit=""))

    assert reconcile(twitch, inventory(award())) == 1

    (record,) = written(journal)
    assert record["benefits"] == ["M16A1"]
    assert record["image"] == IMAGE


def test_an_award_reported_again_counts_once(tmp_path, twitch, journal, store):
    write_rows(tmp_path, row())
    assert reconcile(twitch, inventory(award())) == 1
    # Same inventory again: the row is captured already.
    assert reconcile(twitch, inventory(award())) == 0
    # Memory's row overwrote the file, and the award is reported again,
    # written in another form, after a restart (a fresh journal).
    write_rows(tmp_path, row())
    journal.stop()
    restarted = Journal(monotonic=lambda: 0.0, clock=lambda: T0 + 600)
    restarted.start(journal.folder)
    try:
        with patch.object(journal_module, "JOURNAL", restarted):
            assert (
                reconcile(
                    twitch,
                    inventory(award(last_awarded_at="2026-07-03T18:25:20.366000Z")),
                )
                == 1
            )
        records = written(restarted)
        assert len(records) == 2
        assert len({record["claim_key"] for record in records}) == 1
        JournalImporter(store, journal.folder, monotonic=lambda: 0.0).poll()
    finally:
        restarted.stop()

    with closing(sqlite3.connect(store.path)) as connection:
        stored = connection.execute("SELECT drop_id, ts FROM drops").fetchall()
    assert stored == [("d1", AWARDED_AT)]


def test_a_later_award_of_the_same_reward_is_a_new_claim(tmp_path, twitch, journal):
    ended = "2026-07-05T00:00:00Z"
    write_rows(tmp_path, row(drop_end_at=ended))
    assert reconcile(twitch, inventory(award())) == 1
    # d1's captured row ended before the later award, so it can't be d1's.
    write_rows(tmp_path, row(status="captured", drop_end_at=ended), row(drop_id="d2"))

    later = award(last_awarded_at="2026-07-10T09:00:00Z")
    assert reconcile(twitch, inventory(later)) == 1

    first, second = written(journal)
    assert second["drop_id"] == "d2"
    assert second["claim_key"] == "game-event|r-1|2026-07-10T09:00:00.000000Z"
    assert second["claim_key"] != first["claim_key"]


def imported(store, journal):
    JournalImporter(store, journal.folder, monotonic=lambda: 0.0).poll()
    with closing(sqlite3.connect(store.path)) as connection:
        return connection.execute(
            "SELECT drop_id, dedupe_key FROM drops ORDER BY drop_id"
        ).fetchall()


def test_a_later_award_goes_to_its_drop_not_an_ended_drop_put_back_in_progress(
    tmp_path, twitch, journal, store
):
    write_rows(tmp_path, row(drop_end_at="2026-07-05T00:00:00Z"))
    assert reconcile(twitch, inventory(award())) == 1
    # Memory puts d1's row back in progress, and d2 is a later drop of the
    # same reward.
    write_rows(
        tmp_path,
        row(drop_end_at="2026-07-05T00:00:00Z"),
        row(drop_id="d2", drop_end_at="2026-07-20T00:00:00Z"),
    )

    later = award(last_awarded_at="2026-07-10T09:00:00Z")
    # Made after d1 ended, the award can only be d2's: d1 stays in progress.
    assert reconcile(twitch, inventory(later)) == 1
    assert read_rows(tmp_path)["d1"]["status"] == "in_progress"

    assert [record["drop_id"] for record in written(journal)] == ["d1", "d2"]
    assert imported(store, journal) == [
        ("d1", "c:game-event|r-1|2026-07-03T18:25:20.366000Z"),
        ("d2", "c:game-event|r-1|2026-07-10T09:00:00.000000Z"),
    ]


def test_an_award_matching_rows_of_several_drops_is_not_recorded(
    tmp_path, twitch, journal, store
):
    write_rows(tmp_path, row())
    assert reconcile(twitch, inventory(award())) == 1
    # Neither row says when its drop ended: the later award can't be told
    # apart, so d1's row doesn't take its claim key from d2.
    write_rows(tmp_path, row(), row(drop_id="d2"))

    later = award(last_awarded_at="2026-07-10T09:00:00Z")
    assert reconcile(twitch, inventory(later)) == 2

    rows = read_rows(tmp_path)
    assert rows["d1"]["status"] == rows["d2"]["status"] == "captured"
    assert [record["drop_id"] for record in written(journal)] == ["d1"]
    assert imported(store, journal) == [
        ("d1", "c:game-event|r-1|2026-07-03T18:25:20.366000Z")
    ]


def test_a_captured_row_of_another_drop_keeps_an_award_ambiguous(
    tmp_path, twitch, journal, store
):
    write_rows(tmp_path, row())
    assert reconcile(twitch, inventory(award())) == 1
    later = inventory(award(last_awarded_at="2026-07-10T09:00:00Z"))
    write_rows(tmp_path, row(), row(drop_id="d2"))
    assert reconcile(twitch, later) == 2
    # Memory puts only d1's row back in progress: d2's captured row still
    # matches the later award, so d1's row doesn't take its claim key.
    write_rows(tmp_path, row(), row(drop_id="d2", status="captured"))
    assert reconcile(twitch, later) == 1

    assert [record["drop_id"] for record in written(journal)] == ["d1"]
    assert imported(store, journal) == [
        ("d1", "c:game-event|r-1|2026-07-03T18:25:20.366000Z")
    ]


def test_a_captured_row_of_a_drop_that_ended_before_the_award_doesnt_block_it(
    tmp_path, twitch, journal
):
    write_rows(
        tmp_path,
        row(drop_id="d0", status="captured", drop_end_at="2026-06-01T00:00:00Z"),
        row(),
    )

    assert reconcile(twitch, inventory(award())) == 1

    assert [record["drop_id"] for record in written(journal)] == ["d1"]


def test_an_award_a_row_without_art_could_be_is_not_recorded_for_another_drop(
    tmp_path, twitch, journal, store
):
    other = "https://static-cdn.jtvnw.net/twitch-quests-assets/REWARD/other.jpeg"
    # d2's captured row has no image, so it could be either award, and
    # d1's row can't be told apart from it for the award with d1's image.
    write_rows(
        tmp_path,
        row(item_art_url=IMAGE),
        row(drop_id="d2", status="captured"),
    )

    assert (
        reconcile(
            twitch,
            inventory(
                award(),
                award(
                    reward_id="r-2",
                    image=other,
                    last_awarded_at="2026-07-02T00:00:00Z",
                ),
            ),
        )
        == 1
    )

    assert read_rows(tmp_path)["d1"]["status"] == "captured"
    assert written(journal) == []
    assert imported(store, journal) == []


def test_a_captured_row_the_reconcile_wouldnt_match_doesnt_block_an_award(
    tmp_path, twitch, journal
):
    other = "https://static-cdn.jtvnw.net/twitch-quests-assets/REWARD/other.jpeg"
    # d2's row has another image than any award of the reward: the
    # reconcile doesn't match it, so it can't be this award's drop.
    write_rows(
        tmp_path,
        row(item_art_url=IMAGE, drop_end_at="2026-07-20T00:00:00Z"),
        row(
            drop_id="d2",
            status="captured",
            item_art_url=other,
            drop_end_at="2026-07-20T00:00:00Z",
        ),
    )

    assert reconcile(twitch, inventory(award())) == 1

    assert [record["drop_id"] for record in written(journal)] == ["d1"]


def test_a_row_without_a_drop_id_still_competes_for_an_award(tmp_path, twitch, journal):
    write_rows(tmp_path, row(), row(drop_id="", status="captured"))

    assert reconcile(twitch, inventory(award())) == 1

    assert written(journal) == []


def test_an_award_made_after_the_drop_ended_doesnt_capture_or_record_it(
    tmp_path, twitch, journal
):
    write_rows(tmp_path, row(drop_end_at="2026-07-01T00:00:00Z"))

    assert reconcile(twitch, inventory(award())) == 0

    assert read_rows(tmp_path)["d1"]["status"] == "in_progress"
    assert written(journal) == []


def test_an_award_made_before_the_drop_ended_is_recorded(tmp_path, twitch, journal):
    write_rows(tmp_path, row(drop_end_at="2026-07-03T18:25:20Z"))
    # Awarded within the drop's last second still counts; only a later one
    # is excluded.
    assert (
        reconcile(twitch, inventory(award(last_awarded_at="2026-07-03T18:25:20Z"))) == 1
    )
    assert [record["drop_id"] for record in written(journal)] == ["d1"]


def test_an_award_made_before_the_drop_started_doesnt_capture_or_record_it(
    tmp_path, twitch, journal
):
    # lastAwardedAt is the reward's latest award: dated before the drop
    # started, it was made for an earlier drop of a reward of that name.
    write_rows(tmp_path, row(drop_start_at="2026-07-05T00:00:00Z"))

    assert reconcile(twitch, inventory(award())) == 0

    assert read_rows(tmp_path)["d1"]["status"] == "in_progress"
    assert written(journal) == []


def test_an_award_made_as_the_drop_started_is_recorded(tmp_path, twitch, journal):
    write_rows(tmp_path, row(drop_start_at="2026-07-03T18:25:20Z"))

    assert (
        reconcile(twitch, inventory(award(last_awarded_at="2026-07-03T18:25:20Z"))) == 1
    )
    assert [record["drop_id"] for record in written(journal)] == ["d1"]


def test_a_row_of_a_drop_that_started_after_the_award_doesnt_block_it(
    tmp_path, twitch, journal
):
    # d2 started after the award was made, so the award can only be d1's.
    write_rows(tmp_path, row(), row(drop_id="d2", drop_start_at="2026-07-05T00:00:00Z"))

    assert reconcile(twitch, inventory(award())) == 1

    rows = read_rows(tmp_path)
    assert (rows["d1"]["status"], rows["d2"]["status"]) == ("captured", "in_progress")
    assert [record["drop_id"] for record in written(journal)] == ["d1"]


@pytest.mark.parametrize(
    "start",
    [None, "", "soon", 1_783_000_000, "missing"],
    ids=["null", "empty", "unreadable", "number", "missing"],
)
def test_a_row_without_a_drop_start_it_can_read_isnt_captured(
    tmp_path, twitch, journal, start
):
    # Written before rows kept the drop's start: an earlier award of a reward
    # of that name can't be told from the drop's own.
    entry = row()
    if start == "missing":
        del entry["drop_start_at"]
    else:
        entry["drop_start_at"] = start
    write_rows(tmp_path, entry)

    assert reconcile(twitch, inventory(award())) == 0

    assert read_rows(tmp_path)["d1"]["status"] == "in_progress"
    assert written(journal) == []


def test_an_award_whose_time_cant_be_read_captures_nothing(tmp_path, twitch, journal):
    write_rows(tmp_path, row())

    assert reconcile(twitch, inventory(award(last_awarded_at="yesterday"))) == 0

    assert read_rows(tmp_path)["d1"]["status"] == "in_progress"
    assert written(journal) == []


def in_progress(*drop_ids):
    """An inventory's dropCampaignsInProgress listing these drops."""
    return [{"id": "campaign", "timeBasedDrops": [{"id": i} for i in drop_ids]}]


def test_an_award_doesnt_capture_a_drop_the_inventory_lists(tmp_path, twitch, journal):
    # The inventory's own entry for d1 is what the scrape wrote its row
    # from; d2's campaign has left the inventory.
    write_rows(tmp_path, row(), row(drop_id="d2"))
    the_inventory = inventory(award())
    the_inventory["dropCampaignsInProgress"] = in_progress(" d1 ", "other")

    assert reconcile(twitch, the_inventory) == 1

    rows = read_rows(tmp_path)
    assert (rows["d1"]["status"], rows["d2"]["status"]) == ("in_progress", "captured")
    # d1's row still names the award, so History can't tell whose it is.
    assert written(journal) == []


@pytest.mark.parametrize(
    "listed",
    [
        [],
        [{"id": "campaign", "timeBasedDrops": []}],
        [{"id": "campaign", "timeBasedDrops": [{"id": "other"}, {"id": 7}]}],
    ],
)
def test_an_inventory_that_doesnt_list_the_drop_leaves_it_to_the_award(
    tmp_path, twitch, journal, listed
):
    write_rows(tmp_path, row())
    the_inventory = inventory(award())
    the_inventory["dropCampaignsInProgress"] = listed

    assert reconcile(twitch, the_inventory) == 1

    assert read_rows(tmp_path)["d1"]["status"] == "captured"


@pytest.mark.parametrize(
    "listed",
    [
        "missing",
        {},
        "d1",
        [None],
        [{"timeBasedDrops": None}],
        [{"id": "campaign"}],
        [{"timeBasedDrops": "d1"}],
        [{"timeBasedDrops": [None]}],
        [{"timeBasedDrops": [{"id": "other"}, {"id": None}]}],
        [{"timeBasedDrops": [{}]}],
        [{"timeBasedDrops": [{"id": True}]}],
        [{"timeBasedDrops": [{"id": " "}]}],
        [{"timeBasedDrops": [{"id": ["d1"]}]}],
    ],
)
def test_an_inventory_whose_campaigns_cant_be_read_in_full_marks_nothing(
    tmp_path, twitch, journal, listed
):
    # A partial answer nulls what an error hit (the list, a campaign, its
    # drops, a drop's ID): the drop left out could be the row's own.
    write_rows(tmp_path, row())
    the_inventory = inventory(award())
    if listed == "missing":
        del the_inventory["dropCampaignsInProgress"]
    else:
        the_inventory["dropCampaignsInProgress"] = listed

    assert reconcile(twitch, the_inventory) == 0

    assert read_rows(tmp_path)["d1"]["status"] == "in_progress"
    assert written(journal) == []


def test_a_null_campaign_list_is_none_in_progress_unless_an_error_nulled_it(
    tmp_path, twitch, journal, monkeypatch
):
    # A null list without an error is Twitch's answer for no campaigns in
    # progress (review loop round 2), as __sync_campaigns reads it.
    write_rows(tmp_path, row(), row(drop_id="d2"))
    the_inventory = inventory(award())
    the_inventory["dropCampaignsInProgress"] = None
    # This thread's last inventory read returned this answer, with an error
    # on the campaign list.
    state = drop_inventory_module._drop_inventory_state
    monkeypatch.setattr(state, "inventory", the_inventory, raising=False)
    monkeypatch.setattr(
        state,
        "error_paths",
        frozenset({("currentUser", "inventory", "dropCampaignsInProgress")}),
        raising=False,
    )

    assert reconcile(twitch, the_inventory) == 0
    assert read_rows(tmp_path)["d1"]["status"] == "in_progress"

    monkeypatch.setattr(
        state,
        "error_paths",
        frozenset({("currentUser", "inventory", "gameEventDrops")}),
    )

    assert reconcile(twitch, the_inventory) == 2
    assert read_rows(tmp_path)["d1"]["status"] == "captured"


def test_an_award_made_in_the_drops_last_second_is_recorded(tmp_path, twitch, journal):
    # drop_end_at is cut to the second; drop_end_at_exact keeps the end as
    # Twitch gave it, so an award before a fractional end is inside the
    # window (review loop round 1).
    write_rows(
        tmp_path,
        row(
            drop_end_at="2026-07-03T18:25:20Z",
            drop_end_at_exact="2026-07-03T18:25:20.999000Z",
        ),
    )

    assert reconcile(twitch, inventory(award())) == 1

    assert read_rows(tmp_path)["d1"]["status"] == "captured"
    assert [record["drop_id"] for record in written(journal)] == ["d1"]


def test_an_award_made_a_moment_after_the_exact_end_isnt_taken(
    tmp_path, twitch, journal
):
    # An end at a whole second: the award 0.366 s later is after it (review
    # loop round 2). A row without drop_end_at_exact (written before it
    # existed) is read the same way, against its drop_end_at.
    write_rows(
        tmp_path,
        row(
            drop_end_at="2026-07-03T18:25:20Z",
            drop_end_at_exact="2026-07-03T18:25:20.000000Z",
        ),
        row(drop_id="d2", drop_end_at="2026-07-03T18:25:20Z"),
    )

    assert reconcile(twitch, inventory(award())) == 0

    rows = read_rows(tmp_path)
    assert (rows["d1"]["status"], rows["d2"]["status"]) == ("in_progress",) * 2
    assert written(journal) == []


def test_a_numeric_drop_id_the_inventory_lists_is_matched(tmp_path, twitch, journal):
    write_rows(tmp_path, row(drop_id=7))
    the_inventory = inventory(award())
    the_inventory["dropCampaignsInProgress"] = in_progress("7")

    assert reconcile(twitch, the_inventory) == 0


def test_rows_of_one_drop_in_several_categories_record_the_award_once(
    tmp_path, twitch, journal, store
):
    write_rows(tmp_path, row(), row(category="Other Game"))

    assert reconcile(twitch, inventory(award())) == 2

    assert len({record["claim_key"] for record in written(journal)}) == 1
    assert imported(store, journal) == [
        ("d1", "c:game-event|r-1|2026-07-03T18:25:20.366000Z")
    ]


def test_nothing_is_recorded_while_the_journal_is_stopped(tmp_path, twitch, journal):
    journal.stop()
    write_rows(tmp_path, row())

    assert reconcile(twitch, inventory(award())) == 1

    assert read_rows(tmp_path)["d1"]["status"] == "captured"
    assert written(journal) == []


def test_a_row_captured_before_isnt_recorded_by_a_later_pass(tmp_path, twitch, journal):
    # Marked captured while the journal wasn't running (or by an older
    # version): the reconcile skips it, so only the Drops data import can
    # count it (docs/history.md).
    write_rows(tmp_path, row(status="captured"))

    assert reconcile(twitch, inventory(award())) == 0

    assert written(journal) == []


@pytest.mark.parametrize(
    "entry, rewards",
    [
        # The row has no drop ID.
        (row(drop_id=""), [award()]),
        (row(drop_id=None), [award()]),
        # Two awards of the reward, and the row doesn't say which.
        (row(), [award(), award(last_awarded_at="2026-07-10T09:00:00Z")]),
        (row(), [award(), award(reward_id="r-2", image="https://other")]),
    ],
)
def test_an_award_that_cant_be_told_is_captured_but_not_recorded(
    tmp_path, twitch, journal, entry, rewards
):
    write_rows(tmp_path, entry)

    assert reconcile(twitch, inventory(*rewards)) == 1

    data = json.loads((tmp_path / "drops_by_category.json").read_text())
    assert data["drops"][0]["status"] == "captured"
    assert written(journal) == []


def test_the_rows_image_picks_the_award(tmp_path, twitch, journal):
    write_rows(tmp_path, row(item_art_url="https://other"))
    rewards = [award(), award(reward_id="r-2", image="https://other")]

    assert reconcile(twitch, inventory(*rewards)) == 1

    (record,) = written(journal)
    assert record["claim_key"].startswith("game-event|r-2|")


def test_the_same_award_listed_twice_is_one_award(tmp_path, twitch, journal):
    write_rows(tmp_path, row())
    rewards = [award(), award(last_awarded_at="2026-07-03T18:25:20.366+00:00")]

    assert reconcile(twitch, inventory(*rewards)) == 1

    assert len(written(journal)) == 1


def test_an_award_without_an_id_is_known_by_its_name_and_image(
    tmp_path, twitch, journal
):
    write_rows(tmp_path, row())

    assert reconcile(twitch, inventory(award(reward_id=None))) == 1

    (record,) = written(journal)
    assert record["claim_key"] == (
        f"game-event|M16A1|{IMAGE}|2026-07-03T18:25:20.366000Z"
    )


def test_a_failing_journal_doesnt_stop_the_reconcile(
    tmp_path, twitch, journal, monkeypatch
):
    real_record_drop = journal.record_drop
    calls = []

    def fail_first(*args, **kwargs):
        calls.append(args[0])
        if len(calls) == 1:
            raise RuntimeError("boom")
        return real_record_drop(*args, **kwargs)

    monkeypatch.setattr(journal, "record_drop", fail_first)
    write_rows(tmp_path, row(), row(drop_id="d2", item_name="AK"))

    assert reconcile(twitch, inventory(award(), award(name="AK", reward_id="r-2"))) == 2

    assert {item["status"] for item in read_rows(tmp_path).values()} == {"captured"}
    # The failing write didn't stop the next row's.
    assert calls == ["d1", "d2"]
    assert [record["drop_id"] for record in written(journal)] == ["d2"]


def test_the_journal_is_written_after_the_file_and_outside_its_lock(
    tmp_path, twitch, journal, monkeypatch
):
    seen = []
    real_record_drop = journal.record_drop

    def record_drop(*args, **kwargs):
        seen.append(
            (
                twitch.drops_report_file_lock.locked(),
                twitch_module.DROPS_FILE_MUTEX.locked(),
                read_rows(tmp_path)["d1"]["status"],
            )
        )
        return real_record_drop(*args, **kwargs)

    monkeypatch.setattr(journal, "record_drop", record_drop)
    write_rows(tmp_path, row())

    assert reconcile(twitch, inventory(award())) == 1

    assert seen == [(False, False, "captured")]
    assert len(written(journal)) == 1


def test_nothing_is_recorded_when_the_file_cant_be_saved(
    tmp_path, twitch, journal, monkeypatch
):
    def fail(source, target):
        raise OSError("disk full")

    monkeypatch.setattr(twitch_module.os, "replace", fail)
    write_rows(tmp_path, row())

    with pytest.raises(OSError):
        reconcile(twitch, inventory(award()))

    assert written(journal) == []


def test_nothing_is_recorded_while_analytics_is_off(
    tmp_path, twitch, journal, monkeypatch
):
    monkeypatch.setattr(twitch_module.Settings, "enable_analytics", False)
    write_rows(tmp_path, row())

    assert reconcile(twitch, inventory(award())) == 0

    assert written(journal) == []


# -- Journal.record_drop's claimed_at ---------------------------------------------
@pytest.mark.parametrize(
    "claimed_at, expected",
    [
        (T0 - 3600, T0 - 3600),
        (int(T0 - 60), T0 - 60),
        # Never later than now.
        (T0 + 3600, T0),
        # Not a time: now.
        (None, T0),
        (0, T0),
        (-5, T0),
        (math.nan, T0),
        (math.inf, T0),
        (True, T0),
        ("1700000000", T0),
    ],
)
def test_record_drop_dates_the_claim_when_given(journal, claimed_at, expected):
    journal.record_drop("d1", "k1", claimed_at=claimed_at)

    (record,) = written(journal)
    assert record["claimed_at"] == expected
