"""DropReport (classes/DropReport.py), driven directly with a fake state and
fake hooks, and the Twitch delegates that build it (#280)."""

import inspect
import json
import threading
from datetime import datetime
from types import SimpleNamespace

import pytest

from TwitchChannelPointsMiner.classes import DropReport as drop_report_module
from TwitchChannelPointsMiner.classes import Twitch as twitch_module
from TwitchChannelPointsMiner.classes.DropReport import DropReport, DropReportHooks
from TwitchChannelPointsMiner.classes.entities.Drop import utc_now
from TwitchChannelPointsMiner.classes.Settings import DROPS_FILE_MUTEX, Settings
from TwitchChannelPointsMiner.classes.Twitch import Twitch
from TwitchChannelPointsMiner.data_migration import ANALYTICS_DATA_VERSION
from TwitchChannelPointsMiner.history import journal as journal_module


@pytest.fixture
def analytics(monkeypatch, tmp_path):
    monkeypatch.setattr(Settings, "enable_analytics", True)
    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)
    return tmp_path


class FakeJournal:
    def __init__(self, error=None):
        self.records = []
        self.error = error

    def record_drop(self, *args, **kwargs):
        if self.error is not None:
            raise self.error
        self.records.append((args, kwargs))


@pytest.fixture
def journal(monkeypatch):
    fake = FakeJournal()
    monkeypatch.setattr(journal_module, "JOURNAL", fake)
    return fake


def make_state(**overrides):
    # No drop_report_captured_keys: the report creates it when missing.
    state = SimpleNamespace(
        analytics_mutex=threading.RLock(),
        drops_report_file_lock=threading.RLock(),
        now_watching_file_lock=threading.Lock(),
        drop_report_state={},
        track_drop_item_art=False,
    )
    for name, value in overrides.items():
        setattr(state, name, value)
    return state


class Hooks:
    """Fake hooks that record their calls."""

    def __init__(self, state, **results):
        self.calls = []
        self.results = results
        self.hooks = DropReportHooks(
            state=state,
            watch_reason=self.hook("watch_reason"),
            reward_row_awaits_claim=self.hook("reward_row_awaits_claim", False),
            is_watch_reward_drop=self.hook("is_watch_reward_drop", False),
            restore_captured_drops=self.hook("restore_captured_drops"),
            log_drop_check=self.hook("log_drop_check"),
            parse_twitch_datetime=self.hook(
                "parse_twitch_datetime",
                lambda value: (
                    datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ") if value else None
                ),
            ),
            utc_now=self.hook("utc_now", utc_now),
        )

    def hook(self, name, default=None):
        def call(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            result = self.results.get(name, default)
            return result(*args, **kwargs) if callable(result) else result

        return call

    def called(self, name):
        return [(args, kwargs) for hook, args, kwargs in self.calls if hook == name]


def make_report(state=None, **results):
    state = make_state() if state is None else state
    fake = Hooks(state, **results)
    return DropReport(fake.hooks), state, fake


def drop(drop_id="d1", minutes=10, **overrides):
    values = dict(
        id=drop_id,
        drop_instance_id=f"instance-{drop_id}",
        name=f"Reward {drop_id}",
        benefit=f"Benefit {drop_id}",
        benefit_edges=[],
        current_minutes_watched=minutes,
        minutes_required=60,
        percentage_progress=minutes * 100 // 60,
        end_at=None,
        item_art_url="https://example.invalid/art.png",
        is_claimed=False,
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def campaign(name="Campaign", game="Example Game"):
    return SimpleNamespace(name=name, game={"displayName": game})


def read_file(tmp_path, name="drops_by_category.json"):
    return json.loads((tmp_path / name).read_text(encoding="utf-8"))


# ---- identity key ----------------------------------------------------------


def test_identity_key_uses_the_drop_id_when_there_is_one():
    assert (
        DropReport.drop_report_identity_key(
            {"drop_id": "d1", "category": "Game", "item_name": "ignored"}
        )
        == "id|d1|Game"
    )
    assert DropReport.drop_report_identity_key({"drop_id": "d1"}) == "id|d1|unknown"


def test_identity_key_falls_back_to_the_composite_key_without_a_drop_id():
    assert (
        DropReport.drop_report_identity_key(
            {
                "item_art_url": "art",
                "item_name": "Item",
                "campaign": "Camp",
                "category": "Game",
            }
        )
        == "|art|Item|Camp|Game"
    )
    assert DropReport.drop_report_identity_key({}) == "||unknown|unknown|unknown"


# ---- now_watching.json -----------------------------------------------------


def test_now_watching_is_written_with_the_hook_reasons(analytics):
    report, state, fake = make_report(
        watch_reason=lambda streamer, index, source, streak: f"reason-{index}"
    )
    streamers = [
        SimpleNamespace(
            username="first",
            channel_points=10,
            stream=SimpleNamespace(game={"displayName": "Game A", "name": "a"}),
        ),
        SimpleNamespace(
            username="second", channel_points=20, stream=SimpleNamespace(game=None)
        ),
        SimpleNamespace(
            username="third",
            channel_points=30,
            stream=SimpleNamespace(game={"name": "Game C"}),
        ),
    ]
    source = object()

    report.save_now_watching_analytics(streamers, [2, 0], source, {2})

    assert read_file(analytics, "now_watching.json") == [
        {
            "username": "third",
            "reason": "reason-2",
            "game": "Game C",
            "channel_points": 30,
        },
        {
            "username": "first",
            "reason": "reason-0",
            "game": "Game A",
            "channel_points": 10,
        },
    ]
    assert fake.called("watch_reason") == [
        ((streamers[2], 2, source, {2}), {}),
        ((streamers[0], 0, source, {2}), {}),
    ]
    assert not (analytics / "now_watching.json.temp").exists()


def test_now_watching_is_not_written_with_analytics_off(monkeypatch, analytics):
    monkeypatch.setattr(Settings, "enable_analytics", False)
    report, state, fake = make_report()

    report.save_now_watching_analytics([], [], lambda index: None)

    assert not (analytics / "now_watching.json").exists()
    assert fake.calls == []


@pytest.mark.parametrize("failing", ["replace", "write"])
def test_a_now_watching_save_that_fails_does_not_raise(
    monkeypatch, analytics, caplog, failing
):
    # Only the dashboard reads now_watching.json, and the minute watcher saves
    # it before it starts the stream polls and minute-watched events, so a
    # disk or mount that refuses the save must not abort that cycle (#608
    # review loop round 1).
    import os

    report, state, fake = make_report(
        watch_reason=lambda streamer, index, source, streak: "points"
    )
    streamers = [
        SimpleNamespace(
            username="first", channel_points=10, stream=SimpleNamespace(game=None)
        )
    ]
    report.save_now_watching_analytics(streamers, [0], object())
    before = (analytics / "now_watching.json").read_bytes()
    if failing == "replace":
        real_replace = os.replace

        def replace(source, target, *args, **kwargs):
            if str(target).endswith("now_watching.json"):
                raise OSError(5, "Input/output error")
            return real_replace(source, target, *args, **kwargs)

        monkeypatch.setattr(os, "replace", replace)
    else:
        monkeypatch.setattr(
            drop_report_module.json,
            "dump",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                OSError(28, "No space left on device")
            ),
        )
    streamers[0].channel_points = 20

    with caplog.at_level("WARNING"):
        report.save_now_watching_analytics(streamers, [0], object())

    assert (analytics / "now_watching.json").read_bytes() == before
    assert not (analytics / "now_watching.json.temp").exists()
    assert "Unable to save the dashboard's Now Watching file" in caplog.text


# ---- save_drop_claim_analytics ----------------------------------------------


def test_an_unknown_category_is_not_reported(analytics):
    report, state, fake = make_report()

    report.save_drop_claim_analytics(drop(), campaign=None)

    assert state.drop_report_state == {}
    assert not hasattr(state, "drop_report_captured_keys")
    assert not (analytics / "drops_by_category.json").exists()


def test_a_captured_row_is_kept_over_a_later_progress_write(analytics):
    report, state, fake = make_report()

    report.save_drop_claim_analytics(
        drop(minutes=60), campaign=campaign(), streamer_username="streamer"
    )
    report.save_drop_claim_analytics(
        drop(minutes=30), campaign=campaign(), status="in_progress"
    )

    key = "id|d1|Example Game"
    assert state.drop_report_captured_keys == {key}
    assert state.drop_report_state[key]["status"] == "captured"
    assert state.drop_report_state[key]["current_minutes_watched"] == 60
    [row] = read_file(analytics)["drops"]
    assert row["status"] == "captured"
    assert row["current_minutes_watched"] == 60
    assert row["streamer"] == "streamer"


def test_a_row_captured_by_its_minutes_alone_is_not_kept(analytics):
    report, state, fake = make_report()

    report.save_drop_claim_analytics(
        drop(minutes=60),
        campaign=campaign(),
        status="in_progress",
        status_override="captured",
    )
    report.save_drop_claim_analytics(
        drop(minutes=30), campaign=campaign(), status="in_progress"
    )

    assert state.drop_report_captured_keys == set()
    assert state.drop_report_state["id|d1|Example Game"]["status"] == "in_progress"


def test_the_awaiting_claim_marker_comes_from_the_hook(analytics):
    report, state, fake = make_report(reward_row_awaits_claim=True)
    the_drop = drop(minutes=60, is_claimed=False)

    report.save_drop_claim_analytics(the_drop, campaign=campaign())

    assert fake.called("reward_row_awaits_claim") == [
        (("d1", False, "instance-d1"), {})
    ]
    assert state.drop_report_state["id|d1|Example Game"]["awaiting_claim"] is True
    assert read_file(analytics)["drops"][0]["awaiting_claim"] is True


def test_the_awaiting_claim_hook_is_asked_only_for_captured_rows(analytics):
    report, state, fake = make_report(reward_row_awaits_claim=True)

    report.save_drop_claim_analytics(drop(), campaign=campaign(), status="in_progress")

    assert fake.called("reward_row_awaits_claim") == []
    assert "awaiting_claim" not in state.drop_report_state["id|d1|Example Game"]


def test_a_failed_drop_uses_the_clock_hook(analytics):
    report, state, fake = make_report(utc_now=lambda: datetime(2099, 1, 1, 0, 0, 0))

    report.save_drop_claim_analytics(
        drop(end_at=datetime(2098, 1, 1)), campaign=campaign(), status="in_progress"
    )

    row = state.drop_report_state["id|d1|Example Game"]
    assert row["failed_to_achieve"] is True
    assert row["drop_end_at"] == "2098-01-01T00:00:00Z"


def test_the_file_is_compacted_and_the_drops_row_replaced(analytics):
    (analytics / "drops_by_category.json").write_text(
        json.dumps(
            {
                "drops": [
                    {"drop_id": "d1", "category": "Example Game", "x": 2, "v": "new"},
                    {"drop_id": "d1", "category": "Example Game", "x": 1, "v": "old"},
                    {"drop_id": "d2", "category": "Example Game", "x": 1, "v": "2"},
                    {"drop_id": "d2", "category": "Example Game", "x": 3, "v": "2b"},
                    {"drop_id": "other", "category": "Other", "x": 5},
                ]
            }
        ),
        encoding="utf-8",
    )
    report, state, fake = make_report()

    report.save_drop_claim_analytics(
        drop(), campaign=campaign(), status="in_progress", streamer_username="s"
    )

    data = read_file(analytics)
    assert data["version"] == ANALYTICS_DATA_VERSION
    rows = {(row["drop_id"], row["category"]): row for row in data["drops"]}
    assert len(data["drops"]) == len(rows) == 3
    assert rows[("d1", "Example Game")] == state.drop_report_state["id|d1|Example Game"]
    assert rows[("d2", "Example Game")]["v"] == "2b"
    assert rows[("other", "Other")] == {"drop_id": "other", "category": "Other", "x": 5}


def test_a_broken_file_is_started_over(analytics):
    (analytics / "drops_by_category.json").write_text("{not json", encoding="utf-8")
    report, state, fake = make_report()

    report.save_drop_claim_analytics(drop(), campaign=campaign(), status="in_progress")

    data = read_file(analytics)
    assert [row["drop_id"] for row in data["drops"]] == ["d1"]


def test_with_analytics_off_only_memory_is_updated(monkeypatch, analytics):
    monkeypatch.setattr(Settings, "enable_analytics", False)
    report, state, fake = make_report()

    report.save_drop_claim_analytics(drop(), campaign=campaign(), status="in_progress")

    assert list(state.drop_report_state) == ["id|d1|Example Game"]
    assert not (analytics / "drops_by_category.json").exists()


class RecordingLock:
    """A real lock that logs, on each acquire, which recorded locks the
    thread already held."""

    def __init__(self, name, log, held, factory=threading.RLock):
        self.name = name
        self.lock = factory()
        self.log = log
        self.held = held

    def __enter__(self):
        self.log.append((self.name, tuple(self.held)))
        self.lock.acquire()
        self.held.append(self.name)
        return self

    def __exit__(self, *error):
        self.held.remove(self.name)
        self.lock.release()


def test_the_file_lock_is_taken_outside_the_analytics_mutex(monkeypatch, analytics):
    log, held, replaced = [], [], []
    state = make_state(
        analytics_mutex=RecordingLock("analytics_mutex", log, held),
        drops_report_file_lock=RecordingLock("drops_report_file_lock", log, held),
    )
    report, state, fake = make_report(state)
    real_replace = drop_report_module.os.replace

    def replace(source, target):
        replaced.append((tuple(held), DROPS_FILE_MUTEX.locked()))
        return real_replace(source, target)

    monkeypatch.setattr(drop_report_module.os, "replace", replace)

    report.save_drop_claim_analytics(drop(), campaign=campaign(), status="in_progress")

    assert log == [
        # The in-memory row, alone.
        ("analytics_mutex", ()),
        # The read-modify-write of the file, with the row read from memory
        # inside the file lock.
        ("drops_report_file_lock", ()),
        ("analytics_mutex", ("drops_report_file_lock",)),
    ]
    assert replaced == [(("drops_report_file_lock",), True)]
    assert held == []


# ---- journal_drop_claim -------------------------------------------------------


def test_a_claim_is_journalled_with_the_hooks_quest_answer(journal):
    report, state, fake = make_report(
        state=make_state(track_drop_item_art=True), is_watch_reward_drop=True
    )
    the_drop = drop(
        benefit_edges=[
            {"benefit": {"name": "First"}},
            {"benefit": {"name": "Second"}},
            "not a dict",
        ]
    )

    report.journal_drop_claim(
        the_drop,
        [{"item_art_url": None}, {"item_art_url": "variant-art"}],
        campaign=campaign(),
        campaign_id=7,
        already_claimed=True,
    )

    assert journal.records == [
        (
            ("d1", "instance-d1|d1"),
            dict(
                name="Reward d1",
                benefits=["First", "Second"],
                campaign="Campaign",
                campaign_id="7",
                game="Example Game",
                quest=True,
                minutes_required=60,
                image="variant-art",
                already_claimed=True,
            ),
        )
    ]
    assert fake.called("is_watch_reward_drop") == [(("d1",), {})]


def test_a_claim_without_benefit_edges_uses_the_variants_benefits(journal):
    report, state, fake = make_report()

    report.journal_drop_claim(
        drop(),
        [{"benefit": "Variant"}],
        campaign_name_override="Camp",
        category_name_override="Game",
    )

    [(args, kwargs)] = journal.records
    assert kwargs["benefits"] == ["Variant"]
    assert kwargs["campaign"] == "Camp"
    assert kwargs["game"] == "Game"
    assert kwargs["campaign_id"] is None
    assert kwargs["image"] is None
    assert kwargs["quest"] is False


def test_journalling_a_claim_never_raises(monkeypatch):
    monkeypatch.setattr(journal_module, "JOURNAL", FakeJournal(OSError("disk")))
    report, state, fake = make_report()
    report.journal_drop_claim(drop(), [], campaign=campaign())

    def broken(drop_id):
        raise RuntimeError("hook")

    report, state, fake = make_report(is_watch_reward_drop=broken)
    report.journal_drop_claim(drop(), [], campaign=campaign())


# ---- snapshot, rekey, restore ------------------------------------------------


def test_the_snapshot_is_a_copy_of_each_row():
    report, state, fake = make_report()
    state.drop_report_state["key"] = {"status": "in_progress"}

    snapshot = report.drop_report_snapshot()
    snapshot["key"]["status"] = "changed"

    assert state.drop_report_state == {"key": {"status": "in_progress"}}


def test_rekey_puts_rows_under_this_sessions_keys():
    report, state, fake = make_report()
    snapshot = {
        "old|captured": {
            "drop_id": "d1",
            "category": "Game",
            "status": "captured",
            "x": 1,
        },
        "old|newer": {
            "drop_id": "d1",
            "category": "Game",
            "status": "in_progress",
            "x": 2,
        },
        "|art|Item|Camp|Game": {"drop_id": "", "status": "in_progress"},
        "junk": "not a row",
    }

    rekeyed = report.rekey_drop_report_snapshot(snapshot)

    assert list(rekeyed) == ["id|d1|Game", "|art|Item|Camp|Game"]
    assert rekeyed["id|d1|Game"]["status"] == "captured"
    assert rekeyed["id|d1|Game"] is not snapshot["old|captured"]
    assert report.rekey_drop_report_snapshot(None) == {}


def test_restore_seeds_state_then_calls_the_hook_with_the_saved_snapshot():
    state = make_state()
    state.drop_report_state["id|newer|Game"] = {"status": "in_progress"}
    seen = []
    report, state, fake = make_report(
        state,
        restore_captured_drops=lambda snapshot: seen.append(
            dict(state.drop_report_state)
        ),
    )
    snapshot = {
        "old|1": {"drop_id": "d1", "category": "Game", "status": "captured"},
        "old|2": {"drop_id": "newer", "category": "Game", "status": "captured"},
        "old|3": {
            "drop_id": "d3",
            "category": "Game",
            "status": "captured",
            "awaiting_claim": True,
        },
    }

    report.restore_drop_report_state(snapshot)

    [((given,), _)] = fake.called("restore_captured_drops")
    assert given is snapshot
    # The state was seeded before the hook ran.
    assert set(seen[0]) == {"id|newer|Game", "id|d1|Game", "id|d3|Game"}
    # A newer row is not overridden.
    assert state.drop_report_state["id|newer|Game"] == {"status": "in_progress"}
    # Kept like a row captured in this session, unless it awaits its claim.
    assert state.drop_report_captured_keys == {"id|d1|Game"}


def test_restore_ignores_anything_but_a_dict():
    report, state, fake = make_report()

    report.restore_drop_report_state(["not", "a", "dict"])

    assert state.drop_report_state == {}
    assert fake.calls == []


# ---- reconcile_awarded_game_event_drops ----------------------------------------


def test_reconcile_marks_awarded_rows_captured_and_journals_them(analytics, journal):
    rows = [
        {
            "drop_id": "d1",
            "item_name": "Badge",
            "item_art_url": "https://example.invalid/badge.png",
            "category": "Game",
            "campaign": "Camp",
            "benefit": "Badge reward",
            "status": "in_progress",
            "current_minutes_watched": 20,
            "minutes_required": 60,
            "percentage_progress": 33,
            "drop_start_at": "2026-01-01T00:00:00Z",
            "x": 1,
        },
        {"drop_id": "d2", "item_name": "Other", "status": "in_progress", "x": 1},
    ]
    (analytics / "drops_by_category.json").write_text(
        json.dumps({"drops": rows}), encoding="utf-8"
    )
    report, state, fake = make_report(is_watch_reward_drop=True)
    inventory = {
        "dropCampaignsInProgress": [],
        "gameEventDrops": [
            {
                "id": "reward-1",
                "name": "Badge",
                "imageURL": "https://example.invalid/badge.png",
                "lastAwardedAt": "2026-01-02T03:04:05Z",
            },
            {"id": "reward-2", "name": "Other", "lastAwardedAt": None},
        ],
    }

    assert report.reconcile_awarded_game_event_drops(inventory) == 1

    data = read_file(analytics)
    assert data["version"] == ANALYTICS_DATA_VERSION
    first, second = data["drops"]
    assert first["status"] == "captured"
    assert first["failed_to_achieve"] is False
    assert first["current_minutes_watched"] == 60
    assert first["percentage_progress"] == 100
    assert second["status"] == "in_progress"
    # Only the file is changed.
    assert state.drop_report_state == {}
    assert fake.called("log_drop_check") == [
        (("reconciled 1 analytics entries from awarded gameEventDrops",), {})
    ]
    awarded_at = datetime(2026, 1, 2, 3, 4, 5)
    assert journal.records == [
        (
            ("d1", "game-event|reward-1|2026-01-02T03:04:05.000000Z"),
            dict(
                name="Badge",
                benefits=["Badge reward"],
                campaign="Camp",
                campaign_id=None,
                game="Game",
                quest=True,
                minutes_required=60,
                image=None,
                already_claimed=False,
                claimed_at=awarded_at.replace(
                    tzinfo=drop_report_module.timezone.utc
                ).timestamp(),
            ),
        )
    ]
    assert ("parse_twitch_datetime", ("2026-01-02T03:04:05Z",), {}) in fake.calls


def test_reconcile_does_nothing_without_the_file_or_analytics(
    monkeypatch, analytics, journal
):
    report, state, fake = make_report()
    inventory = {"gameEventDrops": [{"name": "Badge", "lastAwardedAt": "x"}]}

    assert report.reconcile_awarded_game_event_drops(inventory) == 0
    assert report.reconcile_awarded_game_event_drops(None) == 0
    monkeypatch.setattr(Settings, "enable_analytics", False)
    assert report.reconcile_awarded_game_event_drops(inventory) == 0
    assert journal.records == []
    assert fake.calls == []


@pytest.mark.parametrize(
    "reward_image, row_image, journalled_image",
    [
        # An award's image that isn't a string counts as none: the row's
        # image is then the one History gets.
        (["https://example.invalid/a.png"], "https://example.invalid/badge.png", "row"),
        ({"url": "https://example.invalid/a.png"}, None, None),
        # A row's image that isn't a string counts as none: any award of
        # that name can be the row's.
        ("https://example.invalid/badge.png", ["x"], "award"),
        ("https://example.invalid/badge.png", {"url": "x"}, "award"),
        # Neither is a string.
        (["a"], {"b": 1}, None),
    ],
)
def test_reconcile_treats_a_non_string_image_as_missing(
    analytics, journal, reward_image, row_image, journalled_image
):
    # #721: a malformed inventory or Drops data file with an unhashable
    # image (a list or dict) used to raise TypeError out of the reconcile.
    row = {
        "drop_id": "d1",
        "item_name": "Badge",
        "category": "Game",
        "status": "in_progress",
        "current_minutes_watched": 20,
        "minutes_required": 60,
        "drop_start_at": "2026-01-01T00:00:00Z",
        "x": 1,
    }
    if row_image is not None:
        row["item_art_url"] = row_image
    (analytics / "drops_by_category.json").write_text(
        json.dumps({"drops": [row]}), encoding="utf-8"
    )
    report, _, _ = make_report(state=make_state(track_drop_item_art=True))
    inventory = {
        "dropCampaignsInProgress": [],
        "gameEventDrops": [
            {
                "id": "reward-1",
                "name": "Badge",
                "imageURL": reward_image,
                "lastAwardedAt": "2026-01-02T03:04:05Z",
            }
        ],
    }

    assert report.reconcile_awarded_game_event_drops(inventory) == 1

    [saved] = read_file(analytics)["drops"]
    assert saved["status"] == "captured"
    assert saved.get("item_art_url") == row_image
    [(args, kwargs)] = journal.records
    assert args == ("d1", "game-event|reward-1|2026-01-02T03:04:05.000000Z")
    expected = {"row": row_image, "award": reward_image, None: None}[journalled_image]
    assert kwargs["image"] == expected


def test_reconcile_keeps_rejecting_an_award_with_another_string_image(
    analytics, journal
):
    # A non-string award image next to one of another string image: the
    # string one still rules the row out, as before #721.
    row = {
        "drop_id": "d1",
        "item_name": "Badge",
        "item_art_url": "https://example.invalid/badge.png",
        "category": "Game",
        "status": "in_progress",
        "drop_start_at": "2026-01-01T00:00:00Z",
        "x": 1,
    }
    (analytics / "drops_by_category.json").write_text(
        json.dumps({"drops": [row]}), encoding="utf-8"
    )
    report, _, _ = make_report()
    inventory = {
        "dropCampaignsInProgress": [],
        "gameEventDrops": [
            {
                "id": "reward-1",
                "name": "Badge",
                "imageURL": ["https://example.invalid/badge.png"],
                "lastAwardedAt": "2026-01-02T03:04:05Z",
            },
            {
                "id": "reward-2",
                "name": "Badge",
                "imageURL": "https://example.invalid/other.png",
                "lastAwardedAt": "2026-01-02T03:04:05Z",
            },
        ],
    }

    assert report.reconcile_awarded_game_event_drops(inventory) == 0

    [saved] = read_file(analytics)["drops"]
    assert saved["status"] == "in_progress"
    assert journal.records == []


# ---- Twitch wiring ----------------------------------------------------------------


def bare_twitch():
    twitch = object.__new__(Twitch)
    twitch.analytics_mutex = threading.RLock()
    twitch.drop_report_state = {}
    return twitch


HOOK_METHODS = {
    "watch_reason": "_watch_reason",
    "reward_row_awaits_claim": "_Twitch__reward_row_awaits_claim",
    "is_watch_reward_drop": "_Twitch__is_watch_reward_drop",
    "restore_captured_drops": "restore_captured_drops",
    "log_drop_check": "_Twitch__log_drop_check",
    "parse_twitch_datetime": "_Twitch__parse_twitch_datetime",
}


def record(monkeypatch, method):
    calls = []
    result = object()

    def recorder(self, *args, **kwargs):
        calls.append((self, args, kwargs))
        return result

    monkeypatch.setattr(DropReport, method, recorder)
    return calls, result


@pytest.mark.parametrize(
    "delegate, method, args, kwargs",
    [
        (
            "_Twitch__save_now_watching_analytics",
            "save_now_watching_analytics",
            ("snapshot", "watching", "source"),
            {"streak_selected_indexes": "streak"},
        ),
        (
            "_Twitch__journal_drop_claim",
            "journal_drop_claim",
            ("drop", "variants"),
            dict(
                campaign="campaign",
                campaign_name_override="campaign name",
                category_name_override="category name",
                campaign_id="id",
                already_claimed=True,
            ),
        ),
        (
            "_Twitch__save_drop_claim_analytics",
            "save_drop_claim_analytics",
            ("drop",),
            dict(
                campaign="campaign",
                streamer_username="streamer",
                status="status",
                campaign_name_override="campaign name",
                category_name_override="category name",
                status_override="override",
                item_name_override="item",
                benefit_override="benefit",
                item_art_url_override="art",
            ),
        ),
        ("drop_report_snapshot", "drop_report_snapshot", (), {}),
        ("rekey_drop_report_snapshot", "rekey_drop_report_snapshot", ("s",), {}),
        ("restore_drop_report_state", "restore_drop_report_state", ("s",), {}),
        (
            "_Twitch__reconcile_awarded_game_event_drops",
            "reconcile_awarded_game_event_drops",
            ("inventory",),
            {},
        ),
    ],
)
def test_each_delegate_builds_a_report_over_its_twitch(
    monkeypatch, delegate, method, args, kwargs
):
    calls, result = record(monkeypatch, method)
    twitch = bare_twitch()

    assert getattr(twitch, delegate)(*args, **kwargs) is result

    [(report, passed_args, passed_kwargs)] = calls
    assert isinstance(report, DropReport)
    hooks = report._hooks
    assert hooks.state is twitch
    assert report._state is twitch
    for hook, twitch_method in HOOK_METHODS.items():
        bound = getattr(hooks, hook)
        assert bound.__self__ is twitch, hook
        assert bound.__func__ is getattr(Twitch, twitch_method), hook
    assert hooks.utc_now is twitch_module.utc_now
    # Each argument as given, defaults included.
    named = dict(zip(inspect_parameters(getattr(Twitch, delegate)), passed_args))
    named.update(passed_kwargs)
    expected = dict(zip(inspect_parameters(getattr(Twitch, delegate)), args))
    expected.update(kwargs)
    assert named == expected


def inspect_parameters(function):
    return [name for name in inspect.signature(function).parameters][1:]


def test_a_patched_twitch_clock_reaches_the_failed_check(monkeypatch, analytics):
    # Tests fix the clock through twitch_module.utc_now; the report's
    # failed_to_achieve check must read that clock, not its own module's.
    monkeypatch.setattr(twitch_module, "utc_now", lambda: datetime(2099, 1, 1))
    twitch = bare_twitch()
    twitch.track_drop_item_art = False

    twitch._Twitch__save_drop_claim_analytics(
        drop(end_at=datetime(2098, 1, 1)), campaign=campaign(), status="in_progress"
    )

    [row] = twitch.drop_report_state.values()
    assert row["failed_to_achieve"] is True


@pytest.mark.parametrize(
    "delegate, method, defaults",
    [
        (
            "_Twitch__save_now_watching_analytics",
            "save_now_watching_analytics",
            {"streak_selected_indexes": None},
        ),
        (
            "_Twitch__journal_drop_claim",
            "journal_drop_claim",
            dict(
                campaign=None,
                campaign_name_override=None,
                category_name_override=None,
                campaign_id=None,
                already_claimed=False,
            ),
        ),
        (
            "_Twitch__save_drop_claim_analytics",
            "save_drop_claim_analytics",
            dict(
                campaign=None,
                streamer_username=None,
                status="captured",
                campaign_name_override=None,
                category_name_override=None,
                status_override=None,
                item_name_override=None,
                benefit_override=None,
                item_art_url_override=None,
            ),
        ),
    ],
)
def test_delegate_defaults_match_the_reports(monkeypatch, delegate, method, defaults):
    for function in (getattr(Twitch, delegate), getattr(DropReport, method)):
        parameters = inspect.signature(function).parameters
        assert {
            name: parameters[name].default for name in defaults
        } == defaults, function


def test_the_identity_key_delegate_returns_the_reports_key(monkeypatch):
    monkeypatch.setattr(
        DropReport,
        "drop_report_identity_key",
        staticmethod(lambda entry: ("key", entry)),
    )
    assert Twitch._Twitch__drop_report_identity_key("entry") == ("key", "entry")


def test_a_twitch_method_patched_before_the_call_is_used(monkeypatch, journal):
    monkeypatch.setattr(
        Twitch, "_Twitch__is_watch_reward_drop", lambda self, drop_id: True
    )
    twitch = bare_twitch()
    twitch.track_drop_item_art = False

    twitch._Twitch__journal_drop_claim(drop(), [], campaign=campaign())

    [(args, kwargs)] = journal.records
    assert kwargs["quest"] is True


def test_the_report_state_is_twitchs_own(analytics):
    twitch = bare_twitch()
    twitch.track_drop_item_art = False
    twitch.drops_report_file_lock = threading.RLock()

    twitch._Twitch__save_drop_progress_analytics(drop(), campaign=campaign())

    assert list(twitch.drop_report_state) == ["id|d1|Example Game"]
    assert twitch.drop_report_captured_keys == set()
    assert twitch.drop_report_snapshot() == twitch.drop_report_state


def test_what_stays_on_twitch(monkeypatch):
    assert twitch_module._drops_report_file_lock is (
        drop_report_module._drops_report_file_lock
    )
    assert "_watch_reason" in vars(Twitch)
    assert "_Twitch__save_drop_progress_analytics" in vars(Twitch)
    assert not hasattr(DropReport, "_watch_reason")
    assert not hasattr(DropReport, "_DropReport__save_drop_progress_analytics")
    assert "_drop_report" not in Twitch.__slots__
    assert "_Twitch__drop_report" not in Twitch.__slots__

    # The progress write still goes through Twitch's own claim write.
    calls = []
    monkeypatch.setattr(
        Twitch,
        "_Twitch__save_drop_claim_analytics",
        lambda self, *args, **kwargs: calls.append((args, kwargs)),
    )
    bare_twitch()._Twitch__save_drop_progress_analytics("drop", campaign="c")
    [(args, kwargs)] = calls
    assert args == ("drop",)
    assert kwargs["status"] == "in_progress"
    assert kwargs["campaign"] == "c"


def test_the_moved_logs_keep_twitchs_logger_name():
    assert drop_report_module.logger.name == twitch_module.__name__
