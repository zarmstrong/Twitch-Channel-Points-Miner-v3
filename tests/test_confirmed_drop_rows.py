"""Report rows of ordinary Drops Twitch confirms earned after their campaign
left the inventory (#705): a channel's tray says CLAIMED, or gameEventDrops
lists the award."""

import contextlib
import copy
import importlib
import json
import os
import threading
from datetime import timedelta, timezone
from types import SimpleNamespace

import pytest

from TwitchChannelPointsMiner.classes.entities.Campaign import (
    Campaign,
    campaign_from_channel_progress,
)
from TwitchChannelPointsMiner.classes.entities.Drop import utc_now
from TwitchChannelPointsMiner.classes.Settings import Settings
from TwitchChannelPointsMiner.classes.Twitch import Twitch
from TwitchChannelPointsMiner.history import journal as journal_module
from tests.test_twitch_drop_claim import (
    _daily_drop_inventory,
    _reporting_daily_campaign_twitch,
    category_streamer,
)

twitch_module = importlib.import_module("TwitchChannelPointsMiner.classes.Twitch")
drop_report_module = importlib.import_module(
    "TwitchChannelPointsMiner.classes.DropReport"
)

DROP_ID = "2be9d4a0-f256-11f1-990b-0a58a9feac02"
BENEFIT_ID = "518eea5d-f256-11f1-a80b-0a58a9feac02"
REQUIRED = 30


def twitch_time(**ago):
    return (utc_now() - timedelta(**ago)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def tray_group(campaign, status="CLAIMED", link=None):
    """The channel tray's campaign, its one group with the drop's IDs."""
    drop = campaign["timeBasedDrops"][0]
    return {
        "id": campaign["id"],
        "name": campaign["name"],
        "startAt": campaign["startAt"],
        "endAt": campaign["endAt"],
        "game": {"id": "game-1", "name": "Example Game"},
        "rewardGroups": [
            {
                "id": drop["id"],
                "name": drop["name"],
                "track": None,
                "lane": None,
                "progressCriteria": {
                    "requirementType": "WATCH",
                    "requirements": {"minutesWatched": REQUIRED, "subs": None},
                    "isRepeatable": False,
                    "repeatableConfig": None,
                    "channels": None,
                    "categories": [{"id": "game-1", "displayName": "Example Game"}],
                },
                "rewards": [
                    {
                        "id": drop["benefitEdges"][0]["benefit"]["id"],
                        "name": drop["name"],
                        "distributionType": "CODE" if link else "BADGE",
                        "accountLinkURL": link,
                        "isAccountConnected": link is None,
                    }
                ],
                "self": {
                    "status": status,
                    "currentMinutesWatched": REQUIRED,
                    "currentSubs": 0,
                    "grantCount": 0,
                    "nextEligibleAt": None,
                    "currentWindow": None,
                },
                "__typename": "DropsRewardGroup",
            }
        ],
    }


def award(benefit_id=BENEFIT_ID, awarded_at=None, name="ARC Logo"):
    return {
        "game": None,
        "id": benefit_id,
        "imageURL": "https://example.test/REWARD/ab51ccff.png",
        "isConnected": True,
        "lastAwardedAt": awarded_at or twitch_time(minutes=1),
        "name": name,
        "requiredAccountLink": "https://www.twitch.tv",
        "totalCount": 1,
        "__typename": "UserDropReward",
    }


class Miner:
    """A Twitch object whose inventory and channel tray the test answers."""

    def __init__(self, monkeypatch, tmp_path, start_at=None, end_at=None):
        self.monkeypatch, self.tmp_path = monkeypatch, tmp_path
        self.start_at, self.end_at = start_at, end_at
        self.inventory = []
        # The miner's clock runs this far behind the awards' (Twitch's), so
        # an Inventory read of a drop minutes short comes before an award
        # dated a few minutes ago, as it does in a run. An award must not be
        # made before the drop could have its minutes in (see
        # Twitch.__awarded_drop_ids); tests of that set it to zero.
        self.read_clock_behind = timedelta(minutes=30)
        monkeypatch.setattr(
            twitch_module, "utc_now", lambda: utc_now() - self.read_clock_behind
        )
        self.new_session()

    def new_session(self):
        self.twitch, self.campaign = _reporting_daily_campaign_twitch(
            self.monkeypatch, self.tmp_path, self.inventory
        )
        self.campaign["name"] = "ARC Raiders - Winter 2026"
        drop = self.campaign["timeBasedDrops"][0]
        drop["id"], drop["name"] = DROP_ID, "ARC Logo"
        drop["requiredMinutesWatched"] = REQUIRED
        drop["benefitEdges"][0]["benefit"].update(
            {"id": BENEFIT_ID, "name": "ARC Logo", "distributionType": "BADGE"}
        )
        if self.start_at:
            drop["startAt"] = self.start_at
        if self.end_at:
            drop["endAt"] = self.end_at

    def sync(self, *entries, awards=(), campaigns=()):
        self.inventory.append(
            {"dropCampaignsInProgress": list(entries), "gameEventDrops": list(awards)}
        )
        self.twitch._Twitch__sync_campaigns(list(campaigns))
        assert self.inventory == []

    def in_progress(self, minutes):
        """The inventory's entry of the campaign; nothing to claim."""
        inventory = _daily_drop_inventory(self.campaign, minutes, instance=None)
        return inventory["dropCampaignsInProgress"][0]

    def check_channel(self, status="CLAIMED", link=None):
        listed = campaign_from_channel_progress(tray_group(self.campaign, status, link))
        self.twitch.gql = SimpleNamespace(
            get_channel_drop_campaigns_progress=lambda channel_id: SimpleNamespace(
                campaigns=[copy.deepcopy(listed)], campaigns_available=True
            ),
            get_available_drops=lambda channel_id: pytest.fail("listing not expected"),
        )
        self.twitch._Twitch__get_campaign_ids_from_streamer(category_streamer())

    def file_rows(self, drop_id=DROP_ID):
        data = json.loads((self.tmp_path / "drops_by_category.json").read_text())
        return [row for row in data["drops"] if row["drop_id"] == drop_id]

    def memory_rows(self, drop_id=DROP_ID):
        rows = self.twitch.drop_report_snapshot().values()
        return [row for row in rows if row["drop_id"] == drop_id]

    def assert_rows(self, status, minutes, drop_id=DROP_ID):
        """The drop has one such row in memory, and the same in the file."""
        rows = self.memory_rows(drop_id)
        assert [
            (
                row["status"],
                row["current_minutes_watched"],
                row["percentage_progress"] == 100,
                row["failed_to_achieve"],
            )
            for row in rows
        ] == [(status, minutes, status == "captured", False)]
        assert self.file_rows(drop_id) == rows

    def restored_at_25(self):
        """The issue's start: 18 minutes in one session, 25 in the next."""
        self.sync(self.in_progress(18))
        self.assert_rows("in_progress", 18)
        snapshot = self.twitch.drop_report_snapshot()
        self.new_session()
        self.twitch.restore_drop_report_state(snapshot)
        self.sync(self.in_progress(25))
        self.assert_rows("in_progress", 25)


@pytest.fixture
def miner(monkeypatch, tmp_path):
    return Miner(monkeypatch, tmp_path)


def other_drop(campaign_entry, drop_id="other-drop", benefit_id="other-benefit"):
    other = copy.deepcopy(campaign_entry)
    other.update(
        id="other-campaign", name="Other", game={"displayName": "Another Game"}
    )
    drop = other["timeBasedDrops"][0]
    drop["id"] = drop_id
    drop["benefitEdges"][0]["benefit"]["id"] = benefit_id
    return other


def test_a_claimed_tray_group_finishes_a_restored_row(miner):
    miner.restored_at_25()

    miner.check_channel("CLAIMED")
    miner.assert_rows("captured", 30)

    # The campaign left the inventory; another drop's write keeps the row.
    miner.sync(other_drop(miner.in_progress(7)))
    miner.assert_rows("in_progress", 7, "other-drop")
    miner.assert_rows("captured", 30)

    # So does an older copy of the drop itself.
    miner.sync(miner.in_progress(28))
    miner.assert_rows("captured", 30)


def count_report_file_use(miner):
    """The report file's reads and writes from here on, in either module."""
    used = []
    for module in (twitch_module, drop_report_module):
        for name in ("_read_drops_report_file", "flush_to_disk"):

            def counted(*args, original=getattr(module, name), name=name):
                used.append(name)
                return original(*args)

            miner.monkeypatch.setattr(module, name, counted)
    return used


def test_an_award_finishes_the_row_once_the_campaign_left(miner):
    miner.restored_at_25()
    awarded = award()
    used = count_report_file_use(miner)

    miner.sync(awards=[awarded])
    miner.assert_rows("captured", 30)
    assert used == ["_read_drops_report_file", "flush_to_disk"]

    before = miner.file_rows()[0]["x"]
    miner.monkeypatch.setattr(twitch_module.time, "time", lambda: before / 1000 + 60)
    used.clear()
    miner.sync(awards=[awarded])
    assert used == []
    assert [row["x"] for row in miner.file_rows()] == [before]
    miner.assert_rows("captured", 30)


def listed_campaign(miner, **changes):
    """A synced campaign built from a channel listing: its drop has the
    campaign's dates."""
    listed = campaign_from_channel_progress(
        tray_group({**miner.campaign, **changes}, "IN_PROGRESS")
    )
    return Campaign(listed)


@pytest.mark.parametrize("awarded_ago", [{"days": 10}, {"minutes": 1}])
def test_an_award_does_not_finish_a_drop_known_from_a_synced_campaign_only(
    monkeypatch, tmp_path, awarded_ago
):
    miner = Miner(monkeypatch, tmp_path, start_at=twitch_time(days=2))
    miner.sync(miner.in_progress(18))
    snapshot = miner.twitch.drop_report_snapshot()
    miner.new_session()
    miner.twitch.restore_drop_report_state(snapshot)
    campaign = listed_campaign(miner, startAt=twitch_time(days=20))

    miner.sync(
        awards=[award(awarded_at=twitch_time(**awarded_ago))], campaigns=[campaign]
    )

    miner.assert_rows("in_progress", 18)
    known = miner.twitch.known_drop_benefits[DROP_ID]
    assert known["benefit_ids"] == {BENEFIT_ID}
    assert known["start_at"] < utc_now() - timedelta(days=19)


def test_a_synced_campaign_keeps_the_inventorys_dates_of_a_drop(monkeypatch, tmp_path):
    """The synced campaign's drop has the campaign's wider dates: a recent
    award inside those but before the drop's own start doesn't finish it."""
    miner = Miner(monkeypatch, tmp_path, start_at=twitch_time(hours=1))
    miner.restored_at_25()
    campaign = listed_campaign(miner, startAt=twitch_time(days=20))

    miner.sync(
        awards=[award(awarded_at=twitch_time(hours=2))],
        campaigns=[copy.deepcopy(campaign)],
    )
    miner.assert_rows("in_progress", 25)
    known = miner.twitch.known_drop_benefits[DROP_ID]
    assert known["from_inventory"] is True
    assert (
        utc_now() - timedelta(hours=1, minutes=5)
        < known["start_at"]
        < utc_now() - timedelta(minutes=55)
    )

    miner.sync(awards=[award()], campaigns=[campaign])
    miner.assert_rows("captured", 30)


@pytest.mark.parametrize(
    "dates, awarded_ago",
    [
        ({"start_at": twitch_time(hours=1)}, {"hours": 2}),
        ({"end_at": twitch_time(hours=1)}, {"minutes": 30}),
    ],
    ids=["before the drop's start", "after the drop's end"],
)
def test_a_recent_award_outside_the_drops_dates_leaves_its_row(
    monkeypatch, tmp_path, dates, awarded_ago
):
    """Within the last day, so only the drop's own dates rule it out."""
    miner = Miner(monkeypatch, tmp_path, **dates)
    miner.sync(miner.in_progress(25))
    before = (miner.memory_rows(), miner.file_rows())
    assert len(before[0]) == 1 and before[1] == before[0]
    assert miner.twitch.known_drop_benefits[DROP_ID]["from_inventory"] is True

    miner.sync(awards=[award(awarded_at=twitch_time(**awarded_ago))])

    assert (miner.memory_rows(), miner.file_rows()) == before
    assert before[0][0]["status"] != "captured"


def other_inventory_read(miner, *entries):
    """Category discovery, the claim sweep or the startup scrape read the
    Inventory: DropInventory hands every answer to this hook."""
    miner.twitch._Twitch__cache_drop_inventory_progress(
        {"dropCampaignsInProgress": list(entries), "gameEventDrops": []}
    )


def test_a_drop_only_another_inventory_read_listed_makes_an_award_ambiguous(miner):
    miner.restored_at_25()
    twin = other_drop(miner.in_progress(12), "twin-drop", BENEFIT_ID)
    other_inventory_read(miner, miner.in_progress(25), twin)

    miner.sync(miner.in_progress(25), awards=[award()])

    miner.assert_rows("in_progress", 25)
    assert set(miner.twitch.known_drop_benefits) == {DROP_ID, "twin-drop"}


class _PublishedAwards(dict):
    """The award cache, noting which drops were known as each award came."""

    def __init__(self, twitch):
        super().__init__()
        self.twitch, self.known_at_publish = twitch, []

    def __setitem__(self, key, value):
        self.known_at_publish.append(
            set(getattr(self.twitch, "known_drop_benefits", None) or {})
        )
        super().__setitem__(key, value)


def test_an_inventory_read_knows_its_drops_before_it_publishes_its_awards(miner):
    """Another thread's sync matches the cached awards: once one shows, the
    drops the same answer lists must be known (review loop round 5)."""
    twin = other_drop(miner.in_progress(12), "twin-drop", BENEFIT_ID)
    answer = {
        "dropCampaignsInProgress": [miner.in_progress(25), twin],
        "gameEventDrops": [AWARD],
    }
    miner.twitch.gql = SimpleNamespace(
        get_inventory=lambda: SimpleNamespace(
            inventory=copy.deepcopy(answer), errors=[]
        )
    )
    cache = miner.twitch.awarded_game_event_drops = _PublishedAwards(miner.twitch)

    # The read every Inventory reader goes through (DropInventory).
    assert miner.twitch._Twitch__drop_inventory().get_inventory()

    assert list(cache) == [BENEFIT_ID]
    assert cache.known_at_publish == [{DROP_ID, "twin-drop"}]


def test_an_answer_without_a_benefits_id_keeps_the_award_ambiguous(miner):
    """A drop's rewards don't change: one answer leaving a benefit's ID out
    must not make that benefit's award look like the other drop's alone
    (review loop round 5)."""
    miner.restored_at_25()
    twin = other_drop(miner.in_progress(12), "twin-drop", BENEFIT_ID)
    twin["timeBasedDrops"][0]["benefitEdges"].append(
        {"benefit": {"id": "twin-only", "name": "Twin Only"}}
    )
    other_inventory_read(miner, miner.in_progress(25), twin)
    partial = copy.deepcopy(twin)
    partial["timeBasedDrops"][0]["benefitEdges"][0]["benefit"]["id"] = None
    other_inventory_read(miner, miner.in_progress(25), partial)
    assert miner.twitch.known_drop_benefits["twin-drop"]["benefit_ids"] == {
        BENEFIT_ID,
        "twin-only",
    }

    miner.sync(miner.in_progress(25), awards=[award()])

    miner.assert_rows("in_progress", 25)


def test_a_sync_reads_its_awards_before_the_drops_they_could_be(miner):
    """Another thread's inventory read can record a rival drop and cache the
    award between the sync's two reads (review loop round 6)."""
    miner.restored_at_25()
    twin = other_drop(miner.in_progress(12), "twin-drop", BENEFIT_ID)

    class RacingAwards(dict):
        raced = False

        def values(self):
            if not self.raced:
                self.raced = True
                # The other read, as DropInventory.get_inventory orders it.
                other_inventory_read(miner, twin)
                self[BENEFIT_ID] = award()
            return super().values()

    # Not empty, as a falsy cache would not be read at all.
    miner.twitch.awarded_game_event_drops = RacingAwards(
        unrelated=award(benefit_id="unrelated")
    )
    miner.inventory.append({"dropCampaignsInProgress": [], "gameEventDrops": None})

    miner.twitch._Twitch__sync_campaigns([])

    assert set(miner.twitch.known_drop_benefits) == {DROP_ID, "twin-drop"}
    miner.assert_rows("in_progress", 25)


def test_a_drop_with_a_null_benefit_keeps_awards_ambiguous(miner):
    """An edge whose benefit is null could be any benefit (review loop
    round 13)."""
    miner.restored_at_25()
    twin = other_drop(miner.in_progress(29), "twin-drop", "twin-only")
    twin["timeBasedDrops"][0]["benefitEdges"].append({"benefit": None})
    other_inventory_read(miner, miner.in_progress(25), twin)
    assert miner.twitch.known_drop_benefits["twin-drop"]["incomplete"] is True

    miner.sync(miner.in_progress(25), awards=[award()])

    miner.assert_rows("in_progress", 25)


def test_an_award_made_ambiguous_while_waiting_for_the_file_confirms_nothing(
    miner,
):
    """The sync matched the award, then waited for the report file's lock
    while another Inventory read listed a rival (review loop round 13)."""
    miner.restored_at_25()
    twin = other_drop(miner.in_progress(29), "twin-drop", BENEFIT_ID)
    file_lock = twitch_module._drops_report_file_lock
    raced = []

    def racing_file_lock(twitch):
        if not raced:
            raced.append(True)
            other_inventory_read(miner, miner.in_progress(25), twin)
        return file_lock(twitch)

    miner.monkeypatch.setattr(
        twitch_module, "_drops_report_file_lock", racing_file_lock
    )
    miner.sync(miner.in_progress(25), awards=[award()])

    assert raced == [True]
    assert "twin-drop" in miner.twitch.known_drop_benefits
    miner.assert_rows("in_progress", 25)


def test_a_drop_first_seen_without_a_benefits_id_keeps_awards_ambiguous(miner):
    """A rival whose benefit ID no read has listed could be any award's
    (review loop round 9): confirm nothing in its window."""
    miner.restored_at_25()
    twin = other_drop(miner.in_progress(29), "twin-drop", BENEFIT_ID)
    twin["timeBasedDrops"][0]["benefitEdges"][0]["benefit"]["id"] = None
    other_inventory_read(miner, miner.in_progress(25), twin)
    assert miner.twitch.known_drop_benefits["twin-drop"]["incomplete"] is True

    miner.sync(miner.in_progress(25), awards=[award()])

    miner.assert_rows("in_progress", 25)


def test_a_drop_only_another_inventory_read_listed_is_confirmed(miner):
    miner.sync(miner.in_progress(18))
    snapshot = miner.twitch.drop_report_snapshot()
    miner.new_session()
    miner.twitch.restore_drop_report_state(snapshot)
    other_inventory_read(miner, miner.in_progress(25))

    # Gone from the sync's Inventory: only the other read saw the drop.
    miner.sync(awards=[award()])

    miner.assert_rows("captured", REQUIRED)


def test_a_drop_known_from_a_synced_campaign_only_makes_an_award_ambiguous(miner):
    miner.restored_at_25()
    rival = other_drop(miner.campaign, "rival-drop", BENEFIT_ID)

    miner.sync(awards=[award()], campaigns=[Campaign(rival)])

    miner.assert_rows("in_progress", 25)


@pytest.mark.parametrize(
    "awarded",
    [
        award(benefit_id="another-benefit"),
        award(awarded_at="not a time"),
        {**award(), "lastAwardedAt": None},
    ],
    ids=["same name, other id", "unreadable time", "no time"],
)
def test_an_award_that_is_not_the_drops_leaves_its_row(monkeypatch, tmp_path, awarded):
    miner = Miner(monkeypatch, tmp_path, start_at=twitch_time(days=2))
    miner.restored_at_25()

    miner.sync(awards=[awarded])

    miner.assert_rows("in_progress", 25)


def test_an_award_two_drops_could_be_finishes_neither(miner):
    miner.restored_at_25()
    twin = other_drop(miner.in_progress(12), "twin-drop", BENEFIT_ID)
    miner.sync(miner.in_progress(25), twin)

    miner.sync(awards=[award()])

    miner.assert_rows("in_progress", 25)
    miner.assert_rows("in_progress", 12, "twin-drop")


def test_an_award_made_over_a_day_ago_confirms_nothing(miner):
    """A drop that shared the benefit and ended days ago is forgotten
    before the drop that shares it is first seen: the old award, which
    both windows hold, must not finish the newer one (Codex round 4)."""
    ended = other_drop(miner.in_progress(12), "ended-drop", BENEFIT_ID)
    ended["timeBasedDrops"][0]["endAt"] = twitch_time(days=3)
    miner.sync(ended)
    assert "ended-drop" not in miner.twitch.known_drop_benefits

    miner.sync(miner.in_progress(12), awards=[award(awarded_at=twitch_time(days=4))])

    miner.assert_rows("in_progress", 12)
    assert set(miner.twitch.known_drop_benefits) == {DROP_ID}


@pytest.mark.parametrize(
    "awarded_ago, expected",
    [({"hours": 23}, "captured"), ({"hours": 25}, "in_progress")],
)
def test_an_award_confirms_a_drop_within_a_day(miner, awarded_ago, expected):
    miner.read_clock_behind = timedelta(0)
    # Seen 25 minutes in a day ago, so an award since can be the drop's
    # (see test_an_award_made_before_the_drop_was_seen_short_confirms_nothing).
    with miner.monkeypatch.context() as patch:
        day_ago = utc_now() - timedelta(days=1)
        patch.setattr(twitch_module, "utc_now", lambda: day_ago)
        miner.restored_at_25()

    miner.sync(awards=[award(awarded_at=twitch_time(**awarded_ago))])

    miner.assert_rows(expected, 30 if expected == "captured" else 25)


@pytest.mark.parametrize("link", [None, "https://example.test/link"])
def test_a_claimable_tray_group_leaves_the_row(miner, link):
    miner.restored_at_25()

    miner.check_channel("CLAIMABLE", link)

    miner.assert_rows("in_progress", 25)


def test_a_stored_quests_drop_is_left_to_its_own_path(miner):
    miner.restored_at_25()
    miner.twitch.watch_reward_campaigns = {
        "quest": {"id": "quest", "timeBasedDrops": [{"id": DROP_ID}]}
    }

    miner.twitch._Twitch__finish_confirmed_drop_rows({DROP_ID}, "a test")

    miner.assert_rows("in_progress", 25)


def test_a_claimed_drop_without_a_row_gets_none(miner):
    miner.sync(other_drop(miner.in_progress(7)))

    miner.check_channel("CLAIMED")

    assert miner.memory_rows() == miner.file_rows() == []

    # A row an older copy brings later is finished by the next listing.
    miner.sync(miner.in_progress(28))
    miner.assert_rows("in_progress", 28)
    miner.check_channel("CLAIMED")
    miner.assert_rows("captured", 30)


def test_a_row_only_the_file_has_is_finished_and_kept(miner):
    from TwitchChannelPointsMiner.TwitchChannelPointsMiner import (
        _drop_progress_report_entries,
    )

    miner.sync(miner.in_progress(18))
    miner.new_session()
    assert miner.memory_rows() == []
    baseline = miner.twitch.drop_report_snapshot()

    miner.check_channel("CLAIMED")
    assert [
        (row["status"], row["current_minutes_watched"], row["percentage_progress"])
        for row in miner.file_rows()
    ] == [("captured", REQUIRED, 100)]
    # Its minutes came in an earlier run: not this session's progress
    # (review loop round 4).
    assert miner.memory_rows() == []
    assert (
        _drop_progress_report_entries(baseline, miner.twitch.drop_report_snapshot())
        == []
    )
    finished = miner.file_rows()

    miner.sync(miner.in_progress(28))
    assert miner.file_rows() == finished
    assert miner.memory_rows() == []


def test_a_lagging_claimed_snapshot_keeps_the_confirmed_minutes(miner):
    """A claimed snapshot with fewer minutes than the drop needs (an
    Inventory read lagging behind) overwrote the finished row (review loop
    rounds 4 and 8): nothing may come to finish it again."""
    miner.restored_at_25()
    miner.check_channel("CLAIMED")
    miner.assert_rows("captured", REQUIRED)
    lagging = miner.in_progress(25)
    lagging["timeBasedDrops"][0]["self"]["isClaimed"] = True

    miner.sync(lagging)
    miner.assert_rows("captured", REQUIRED)
    assert [row["captured_on_confirmation"] for row in miner.file_rows()] == [True]

    # Also over a row confirmed in an earlier run, which memory doesn't hold.
    miner.new_session()
    miner.sync(lagging)
    assert [
        (row["status"], row["current_minutes_watched"], row["percentage_progress"])
        for row in miner.file_rows()
    ] == [("captured", REQUIRED, 100)]


@pytest.mark.parametrize(
    "minutes, awarded_ago, expected",
    [
        (5, 60, ("in_progress", 5)),
        (5, 1, ("in_progress", 5)),
        (29, 1, ("in_progress", 29)),
        (29, -2, None),
    ],
)
def test_an_award_made_before_the_drop_was_seen_short_confirms_nothing(
    miner, minutes, awarded_ago, expected
):
    """An earlier drop's award of the same benefit, made before this run,
    while that drop has left the inventory (review loop rounds 8 and 12): a
    drop seen 5 or 29 minutes in can't have been done a minute ago. One
    awarded after it could have its minutes in can be its."""
    miner.read_clock_behind = timedelta(0)
    miner.sync(miner.in_progress(minutes))

    miner.sync(
        miner.in_progress(minutes),
        awards=[award(awarded_at=twitch_time(minutes=awarded_ago))],
    )

    miner.assert_rows(*(expected or ("captured", REQUIRED)))


def test_a_captured_row_only_the_file_has_is_kept(miner, recorded):
    from TwitchChannelPointsMiner.TwitchChannelPointsMiner import (
        _drop_progress_report_entries,
    )

    miner.sync(miner.in_progress(REQUIRED))
    captured = miner.file_rows()
    assert [row["status"] for row in captured] == ["captured"]
    miner.new_session()
    assert miner.memory_rows() == []
    # The startup scrape's baseline, before the confirmation.
    baseline = miner.twitch.drop_report_snapshot()

    miner.check_channel("CLAIMED")
    assert miner.file_rows() == captured
    # Captured before this run: not this session's progress (review loop
    # round 2), and its award is not this run's to record.
    assert miner.memory_rows() == []
    assert (
        _drop_progress_report_entries(baseline, miner.twitch.drop_report_snapshot())
        == []
    )
    assert miner.twitch.confirmed_drop_awards_pending == {}

    miner.sync(miner.in_progress(25), awards=[AWARD])
    assert miner.memory_rows() == []
    assert miner.file_rows() == captured
    assert recorded == []

    # Nor does a later snapshot at its full minutes bring it in (review
    # loop round 3).
    miner.sync(miner.in_progress(REQUIRED))
    assert miner.memory_rows() == []
    assert miner.file_rows() == captured
    assert (
        _drop_progress_report_entries(baseline, miner.twitch.drop_report_snapshot())
        == []
    )


def test_an_award_another_inventory_read_cached_finishes_the_row(miner):
    """The sync's own answer can lack the awards (a partial answer, with
    gameEventDrops null) when category discovery or the claim sweep has
    already read and cached them (review loop round 3)."""
    miner.restored_at_25()
    cache_awards(miner, AWARD)
    miner.inventory.append({"dropCampaignsInProgress": [], "gameEventDrops": None})

    miner.twitch._Twitch__sync_campaigns([])

    miner.assert_rows("captured", REQUIRED)


@pytest.mark.parametrize("minutes", [18, REQUIRED])
def test_an_older_copy_stored_during_the_file_read_does_not_win(miner, minutes):
    miner.sync(miner.in_progress(18))
    older_copy = miner.twitch.drop_report_snapshot()
    miner.sync(miner.in_progress(minutes))
    miner.new_session()
    read = twitch_module._read_drops_report_file

    def read_while_another_thread_stores(analytics_file):
        miner.twitch.drop_report_state.update(copy.deepcopy(older_copy))
        return read(analytics_file)

    miner.monkeypatch.setattr(
        twitch_module, "_read_drops_report_file", read_while_another_thread_stores
    )
    miner.check_channel("CLAIMED")

    miner.assert_rows("captured", 30)


def test_a_first_row_stored_during_the_file_read_is_finished(miner, recorded):
    """A sync stores the drop's first row while the writer reads the file,
    and writes it to the file after the writer is done."""
    miner.sync(other_drop(miner.in_progress(7)))
    cache_awards(miner, AWARD)
    stored, write = threading.Event(), threading.Event()
    report_file_lock = drop_report_module._drops_report_file_lock
    read = twitch_module._read_drops_report_file

    def lock_after_the_writer(state):
        # The sync takes the file's lock once its row is in memory.
        stored.set()
        assert write.wait(10)
        return report_file_lock(state)

    sync = threading.Thread(
        target=miner.sync, args=(miner.in_progress(28),), daemon=True
    )

    def read_while_the_sync_stores(analytics_file):
        if not stored.is_set():
            assert miner.memory_rows() == []
            sync.start()
            assert stored.wait(10)
            assert [row["status"] for row in miner.memory_rows()] == ["in_progress"]
        return read(analytics_file)

    miner.monkeypatch.setattr(
        drop_report_module, "_drops_report_file_lock", lock_after_the_writer
    )
    miner.monkeypatch.setattr(
        twitch_module, "_read_drops_report_file", read_while_the_sync_stores
    )
    try:
        miner.check_channel("CLAIMED")
        miner.assert_rows("captured", 30)
        assert claim_keys(recorded) == [CLAIM_KEY]
    finally:
        write.set()
        sync.join(10)
    assert not sync.is_alive()
    miner.assert_rows("captured", 30)

    # Kept over a later older copy too.
    miner.sync(miner.in_progress(25))
    miner.assert_rows("captured", 30)
    assert claim_keys(recorded) == [CLAIM_KEY]


def test_a_first_row_stored_during_the_file_write_is_finished(miner, recorded):
    """A channel lists two drops claimed. While the writer saves the file
    for the one with a row, a sync stores the other's first row and writes
    it to the file after the writer is done: it is saved captured, and that
    drop is done only once a later confirmation finds it saved."""
    other = other_drop(miner.in_progress(7))
    miner.sync(other)
    cache_awards(miner, AWARD)
    listed = [
        campaign_from_channel_progress(tray_group(campaign))
        for campaign in (miner.campaign, other)
    ]
    miner.twitch.gql = SimpleNamespace(
        get_channel_drop_campaigns_progress=lambda channel_id: SimpleNamespace(
            campaigns=copy.deepcopy(listed), campaigns_available=True
        ),
        get_available_drops=lambda channel_id: pytest.fail("listing not expected"),
    )
    stored, write = threading.Event(), threading.Event()
    report_file_lock = drop_report_module._drops_report_file_lock
    flush = twitch_module.flush_to_disk

    def lock_after_the_writer(state):
        # The sync takes the file's lock once its row is in memory.
        stored.set()
        assert write.wait(10)
        return report_file_lock(state)

    sync = threading.Thread(
        target=miner.sync, args=(miner.in_progress(28),), daemon=True
    )

    def flush_while_the_sync_stores(handle):
        if not stored.is_set():
            assert miner.memory_rows() == []
            sync.start()
            assert stored.wait(10)
            assert [row["status"] for row in miner.memory_rows()] == ["in_progress"]
        return flush(handle)

    miner.monkeypatch.setattr(
        drop_report_module, "_drops_report_file_lock", lock_after_the_writer
    )
    miner.monkeypatch.setattr(
        twitch_module, "flush_to_disk", flush_while_the_sync_stores
    )
    try:
        miner.twitch._Twitch__get_campaign_ids_from_streamer(category_streamer())
        miner.assert_rows("captured", 30, drop_id="other-drop")
        assert [
            (row["status"], row["current_minutes_watched"])
            for row in miner.memory_rows()
        ] == [("captured", 30)]
        assert miner.file_rows() == []
        # Not done: the file has no row of it yet.
        assert DROP_ID not in miner.twitch.confirmed_drop_rows_finished
        assert "other-drop" in miner.twitch.confirmed_drop_rows_finished
        assert claim_keys(recorded) == []
    finally:
        write.set()
        sync.join(10)
    assert not sync.is_alive()
    # The sync's own write saved the captured row.
    miner.assert_rows("captured", 30)

    # The next confirmation finds it saved: done, and its award recorded.
    miner.twitch._Twitch__get_campaign_ids_from_streamer(category_streamer())
    assert DROP_ID in miner.twitch.confirmed_drop_rows_finished
    assert claim_keys(recorded) == [CLAIM_KEY]
    miner.sync(miner.in_progress(25))
    miner.assert_rows("captured", 30)


def failing_replace(source, target):
    raise OSError("disk full")


@pytest.mark.parametrize("file_exists", [True, False])
def test_a_row_only_memory_has_is_saved_before_its_drop_is_done(
    miner, recorded, file_exists
):
    if file_exists:
        miner.sync(other_drop(miner.in_progress(7)))
    with miner.monkeypatch.context() as patch:
        patch.setattr(os, "replace", failing_replace)
        with contextlib.suppress(OSError):
            miner.sync(miner.in_progress(28))
        miner.inventory.clear()
        assert [row["status"] for row in miner.memory_rows()] == ["in_progress"]
        cache_awards(miner, AWARD)

        miner.check_channel("CLAIMED")
        assert [row["status"] for row in miner.memory_rows()] == ["captured"]
        assert miner.twitch.confirmed_drop_rows_finished == {}
        assert recorded == []
    if file_exists:
        assert miner.file_rows() == []

    miner.check_channel("CLAIMED")

    miner.assert_rows("captured", 30)
    assert set(miner.twitch.confirmed_drop_rows_finished) == {DROP_ID}
    assert claim_keys(recorded) == [CLAIM_KEY]
    data = json.loads((miner.tmp_path / "drops_by_category.json").read_text())
    expected = ["other-drop", DROP_ID] if file_exists else [DROP_ID]
    assert [row["drop_id"] for row in data["drops"]] == expected
    assert data["version"] == drop_report_module.ANALYTICS_DATA_VERSION


def advance_clock(miner, **by):
    now = twitch_module.time.time() + timedelta(**by).total_seconds()
    miner.monkeypatch.setattr(twitch_module.time, "time", lambda: now)


def test_a_drop_handled_over_two_days_ago_is_handled_again_once(miner):
    miner.restored_at_25()
    miner.check_channel("CLAIMED")
    used = count_report_file_use(miner)

    advance_clock(miner, days=1, hours=23)
    miner.check_channel("CLAIMED")
    assert used == []

    advance_clock(miner, hours=2)
    miner.check_channel("CLAIMED")
    miner.check_channel("CLAIMED")
    assert used == ["_read_drops_report_file"]
    miner.assert_rows("captured", 30)


@pytest.mark.parametrize("evidence", ["tray", "award"])
def test_a_failed_write_is_tried_again(miner, evidence):
    miner.restored_at_25()

    def confirm():
        if evidence == "tray":
            miner.check_channel("CLAIMED")
        else:
            miner.sync(awards=[award()])

    with miner.monkeypatch.context() as patch:
        patch.setattr(os, "replace", failing_replace)
        confirm()

    assert [row["status"] for row in miner.file_rows()] == ["in_progress"]
    assert DROP_ID not in (
        getattr(miner.twitch, "confirmed_drop_rows_finished", None) or ()
    )

    confirm()
    miner.assert_rows("captured", 30)
    assert DROP_ID in miner.twitch.confirmed_drop_rows_finished


def test_a_failed_write_of_a_drop_done_before_is_tried_again(miner):
    """A drop done while it had no row is not done for the row it gets later
    until that row is saved."""
    miner.sync(other_drop(miner.in_progress(7)))
    miner.check_channel("CLAIMED")
    miner.sync(miner.in_progress(18))
    miner.assert_rows("in_progress", 18)

    with miner.monkeypatch.context() as patch:
        patch.setattr(os, "replace", failing_replace)
        miner.check_channel("CLAIMED")
    assert [row["status"] for row in miner.memory_rows()] == ["captured"]
    assert [row["status"] for row in miner.file_rows()] == ["in_progress"]

    miner.check_channel("CLAIMED")
    miner.assert_rows("captured", 30)


def test_a_finished_drop_listed_again_leaves_the_file_alone(miner):
    miner.restored_at_25()
    touched = []
    finish_file_rows = Twitch._Twitch__finish_report_file_rows

    def counted(*args):
        touched.append(True)
        return finish_file_rows(*args)

    miner.monkeypatch.setattr(
        Twitch, "_Twitch__finish_report_file_rows", staticmethod(counted)
    )
    miner.check_channel("CLAIMED")
    assert touched == [True]

    miner.check_channel("CLAIMED")

    assert touched == [True]
    miner.assert_rows("captured", 30)


# -- History -----------------------------------------------------------------------
AWARDED_AT = (utc_now() - timedelta(minutes=5)).replace(microsecond=366000)
AWARD = award(awarded_at=AWARDED_AT.strftime("%Y-%m-%dT%H:%M:%S.366Z"))
CLAIM_KEY = (
    f"game-event|{BENEFIT_ID}|" + AWARDED_AT.strftime("%Y-%m-%dT%H:%M:%S") + ".366000Z"
)


@pytest.fixture
def recorded(monkeypatch, tmp_path):
    """The record_drop calls made to a fresh, running journal, as
    (drop ID, claim key, fields)."""
    journal = journal_module.Journal()
    journal.start(str(tmp_path / "journal"))
    calls = []
    record_drop = journal.record_drop

    def recording(drop_id, claim_key, **fields):
        calls.append((drop_id, claim_key, fields))
        return record_drop(drop_id, claim_key, **fields)

    monkeypatch.setattr(journal, "record_drop", recording)
    monkeypatch.setattr(journal_module, "JOURNAL", journal)
    yield calls
    journal.stop()


def cache_awards(miner, *awards):
    """What DropInventory keeps of the awards an inventory read shows."""
    miner.twitch.awarded_game_event_drops.update({item["id"]: item for item in awards})


def claim_keys(recorded):
    return [claim_key for _, claim_key, _ in recorded]


def test_a_claimed_drop_whose_award_was_seen_is_recorded_at_once(miner, recorded):
    miner.restored_at_25()
    cache_awards(miner, AWARD)
    assert recorded == []

    miner.check_channel("CLAIMED")

    row = miner.file_rows()[0]
    assert recorded == [
        (
            DROP_ID,
            CLAIM_KEY,
            {
                "name": row["item_name"],
                "benefits": [row["benefit"]],
                "campaign": "ARC Raiders - Winter 2026",
                "campaign_id": None,
                "game": "Example Game",
                "quest": False,
                "minutes_required": REQUIRED,
                "image": None,
                "already_claimed": False,
                "claimed_at": AWARDED_AT.replace(tzinfo=timezone.utc).timestamp(),
            },
        )
    ]

    miner.sync(awards=[AWARD])
    miner.check_channel("CLAIMED")
    assert claim_keys(recorded) == [CLAIM_KEY]


def test_a_claimed_drop_is_recorded_once_its_award_shows(miner, recorded):
    miner.restored_at_25()

    miner.check_channel("CLAIMED")
    miner.sync()
    assert recorded == []
    assert set(miner.twitch.confirmed_drop_awards_pending) == {DROP_ID}

    miner.sync(awards=[AWARD])
    miner.sync(awards=[AWARD])
    assert claim_keys(recorded) == [CLAIM_KEY]
    assert miner.twitch.confirmed_drop_awards_pending == {}


def test_a_restart_before_the_award_shows_keeps_the_row_and_records_nothing(
    miner, recorded
):
    """The pending award lives only in memory (review loop rounds 6 and 11):
    after a restart the startup scrape skips the captured row, so the award
    goes unrecorded, as a missed record is preferred over a wrong one. The
    row stays captured with its minutes."""
    miner.restored_at_25()
    miner.check_channel("CLAIMED")
    assert recorded == []
    assert [row["captured_on_confirmation"] for row in miner.file_rows()] == [True]

    miner.new_session()
    miner.inventory.append({"dropCampaignsInProgress": [], "gameEventDrops": [AWARD]})
    miner.twitch.scrape_drop_progress_from_inventory()
    assert recorded == []
    assert [
        (row["status"], row["current_minutes_watched"]) for row in miner.file_rows()
    ] == [("captured", REQUIRED)]


def test_a_captured_snapshot_keeps_a_confirmed_row_after_a_restart(miner, recorded):
    """A later captured write replaced the whole row, marker and all, in this
    run and in the startup scrape (review loop round 7)."""
    miner.restored_at_25()
    miner.check_channel("CLAIMED")
    miner.sync(miner.in_progress(REQUIRED))
    assert [row.get("captured_on_confirmation") for row in miner.memory_rows()] == [
        True
    ]
    assert [row.get("captured_on_confirmation") for row in miner.file_rows()] == [True]

    miner.new_session()
    miner.inventory.append(
        {
            "dropCampaignsInProgress": [miner.in_progress(REQUIRED)],
            "gameEventDrops": [AWARD],
        }
    )
    miner.twitch.scrape_drop_progress_from_inventory()

    assert [row.get("captured_on_confirmation") for row in miner.file_rows()] == [True]


def test_the_startup_scrape_keeps_declining_an_award_made_before_the_drop_was_short(
    miner, recorded
):
    """An award the run declined, as made before the inventory showed the
    drop minutes short, is not recorded for it after a restart either
    (review loop round 10)."""
    miner.read_clock_behind = timedelta(0)
    miner.sync(miner.in_progress(5))
    earlier = award(awarded_at=twitch_time(minutes=1))
    miner.sync(miner.in_progress(5), awards=[earlier])
    miner.assert_rows("in_progress", 5)
    miner.check_channel("CLAIMED")
    miner.assert_rows("captured", REQUIRED)

    miner.new_session()
    miner.inventory.append({"dropCampaignsInProgress": [], "gameEventDrops": [earlier]})
    miner.twitch.scrape_drop_progress_from_inventory()

    assert recorded == []


def test_an_unclaimed_snapshot_after_a_restart_keeps_the_confirmed_row(miner):
    """An Inventory answer from before the claim no longer puts a confirmed
    row back in progress (review loop round 9)."""
    miner.restored_at_25()
    miner.check_channel("CLAIMED")
    confirmed = miner.file_rows()

    miner.new_session()
    miner.sync(miner.in_progress(25))

    assert miner.file_rows() == confirmed


def test_a_failed_confirmation_of_a_file_only_row_lets_later_writes_in(miner):
    """The row was kept over later writes before the file held it captured
    (review loop round 7)."""
    miner.sync(miner.in_progress(18))
    miner.new_session()
    with miner.monkeypatch.context() as patch:
        patch.setattr(os, "replace", failing_replace)
        with contextlib.suppress(OSError):
            miner.check_channel("CLAIMED")
    assert [
        (row["status"], row["current_minutes_watched"]) for row in miner.file_rows()
    ] == [("in_progress", 18)]

    miner.sync(miner.in_progress(REQUIRED))

    assert [
        (row["status"], row["current_minutes_watched"]) for row in miner.file_rows()
    ] == [("captured", REQUIRED)]


@pytest.mark.parametrize("hours, expected", [(23, [CLAIM_KEY]), (25, [])])
def test_an_award_is_waited_for_a_day(miner, recorded, hours, expected):
    miner.restored_at_25()
    miner.check_channel("CLAIMED")

    advance_clock(miner, hours=hours)
    miner.sync(awards=[AWARD])

    assert claim_keys(recorded) == expected
    assert miner.twitch.confirmed_drop_awards_pending == {}


def test_a_drop_finished_by_its_award_is_recorded_once(miner, recorded):
    miner.restored_at_25()
    before = miner.file_rows()

    miner.sync(awards=[AWARD])
    assert claim_keys(recorded) == [CLAIM_KEY]

    reconcile = miner.twitch._Twitch__reconcile_awarded_game_event_drops
    assert reconcile({"gameEventDrops": [AWARD]}) == 0
    assert claim_keys(recorded) == [CLAIM_KEY]

    # The reconcile records the same claim when it is the one to finish it.
    (miner.tmp_path / "drops_by_category.json").write_text(
        json.dumps({"drops": before})
    )
    assert reconcile({"gameEventDrops": [AWARD]}) == 1
    assert recorded[1] == recorded[0]


def test_a_drop_captured_by_its_minutes_is_not_recorded(miner, recorded):
    miner.sync(miner.in_progress(REQUIRED))
    miner.assert_rows("captured", REQUIRED)
    cache_awards(miner, AWARD)

    miner.check_channel("CLAIMED")
    miner.sync(awards=[AWARD])

    miner.assert_rows("captured", REQUIRED)
    assert recorded == []


@pytest.mark.parametrize(
    "other",
    [award(benefit_id="another-benefit"), award(awarded_at=twitch_time(hours=2))],
    ids=["another drop's benefit", "before the drop"],
)
def test_an_award_that_is_not_the_drops_is_not_recorded(
    monkeypatch, tmp_path, recorded, other
):
    # The drop started an hour ago: a recent award before that isn't its.
    miner = Miner(monkeypatch, tmp_path, start_at=twitch_time(hours=1))
    miner.restored_at_25()
    cache_awards(miner, other)

    miner.check_channel("CLAIMED")
    miner.sync(awards=[other])

    miner.assert_rows("captured", REQUIRED)
    assert recorded == []


def test_an_award_is_recorded_only_once_the_rows_are_saved(miner, recorded):
    miner.restored_at_25()
    with miner.monkeypatch.context() as patch:
        patch.setattr(os, "replace", failing_replace)
        miner.sync(awards=[AWARD])
    assert recorded == []

    miner.sync(awards=[AWARD])
    miner.assert_rows("captured", REQUIRED)
    assert claim_keys(recorded) == [CLAIM_KEY]


def test_with_analytics_off_only_memory_is_finished(miner):
    miner.restored_at_25()
    miner.monkeypatch.setattr(Settings, "enable_analytics", False)

    miner.check_channel("CLAIMED")

    assert [row["status"] for row in miner.memory_rows()] == ["captured"]
    assert [row["status"] for row in miner.file_rows()] == ["in_progress"]
