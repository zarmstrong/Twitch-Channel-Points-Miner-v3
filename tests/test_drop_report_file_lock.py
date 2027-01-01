"""A report file write that stalls does not hold up readers of the in-memory
Drops report (#392), and writers of the same file still run one at a time."""

import copy
import json
import threading
import time
from datetime import datetime
from types import SimpleNamespace

import pytest

from TwitchChannelPointsMiner.classes import Twitch as twitch_module
from TwitchChannelPointsMiner.classes.Twitch import Twitch


@pytest.fixture
def twitch(monkeypatch, tmp_path):
    twitch = object.__new__(Twitch)
    # Its own locks, not the fallbacks every Twitch built without __init__
    # shares: a thread a failed test leaves waiting would hold up later ones.
    twitch.analytics_mutex = threading.RLock()
    twitch.drops_report_file_lock = threading.RLock()
    twitch.now_watching_file_lock = threading.Lock()
    twitch.drop_report_state = {}
    twitch.track_drop_item_art = False
    monkeypatch.setattr(twitch_module.Settings, "enable_analytics", True)
    monkeypatch.setattr(
        twitch_module.Settings, "analytics_path", str(tmp_path), raising=False
    )
    return twitch


def drop(drop_id, minutes=10, name=None):
    return SimpleNamespace(
        id=drop_id,
        name=name or f"Reward {drop_id}",
        benefit=f"Benefit {drop_id}",
        current_minutes_watched=minutes,
        minutes_required=60,
        percentage_progress=minutes * 100 // 60,
        # Before the awards the tests list (2026-12-01), so the awarded
        # drops reconcile can take them as the drop's.
        start_at=datetime(2026, 11, 1),
        end_at=None,
        item_art_url=None,
    )


def save_progress(twitch, the_drop, streamer="streamer"):
    twitch._Twitch__save_drop_claim_analytics(
        the_drop,
        streamer_username=streamer,
        status="in_progress",
        campaign_name_override="Campaign",
        category_name_override="Example Game",
    )


class StalledReplace:
    """os.replace whose first call into `target_name` waits until released."""

    def __init__(self, monkeypatch, target_name):
        self.real_replace = twitch_module.os.replace
        self.target_name = target_name
        self.writing = threading.Event()
        self.release = threading.Event()
        self.calls = []
        monkeypatch.setattr(twitch_module.os, "replace", self)

    def __call__(self, source, target):
        self.calls.append(str(target))
        if str(target).endswith(self.target_name) and not self.writing.is_set():
            self.writing.set()
            self.release.wait(timeout=30)
        return self.real_replace(source, target)


def run(target, *args):
    thread = threading.Thread(target=target, args=args, daemon=True)
    thread.start()
    return thread


def read_rows(tmp_path):
    data = json.loads((tmp_path / "drops_by_category.json").read_text())
    return {row["drop_id"]: row for row in data["drops"]}


def test_stalled_drops_file_write_does_not_hold_up_the_report_readers(
    monkeypatch, tmp_path, twitch
):
    # The main loop reads the in-memory report every pass (the daily report
    # state), and a restart seeds it: neither waits for the disk.
    stalled = StalledReplace(monkeypatch, "drops_by_category.json")
    writer = run(save_progress, twitch, drop("first"))
    snapshots = []
    try:
        assert stalled.writing.wait(timeout=5)
        reader = run(
            lambda: (
                snapshots.append(twitch.drop_report_snapshot()),
                twitch.restore_drop_report_state({"id|r|unknown": {"drop_id": "r"}}),
            )
        )
        reader.join(timeout=5)
        read_meanwhile = not reader.is_alive()
        still_writing = writer.is_alive()
    finally:
        stalled.release.set()
    writer.join(timeout=5)

    assert read_meanwhile and still_writing
    assert [row["drop_id"] for row in snapshots[0].values()] == ["first"]
    assert "id|r|unknown" in twitch.drop_report_state
    assert set(read_rows(tmp_path)) == {"first"}


def test_writers_of_the_drops_file_still_run_one_at_a_time(
    monkeypatch, tmp_path, twitch
):
    # Both read the file, add their row and replace it: run together, the
    # second replace would drop the first's row.
    stalled = StalledReplace(monkeypatch, "drops_by_category.json")
    first = run(save_progress, twitch, drop("first"))
    try:
        assert stalled.writing.wait(timeout=5)
        second = run(save_progress, twitch, drop("second"))
        second.join(timeout=0.5)
        second_waited = second.is_alive()
        # The second's row is in the in-memory report already.
        in_memory = {row["drop_id"] for row in twitch.drop_report_snapshot().values()}
    finally:
        stalled.release.set()
    first.join(timeout=5)
    second.join(timeout=5)

    assert not first.is_alive() and not second.is_alive()
    assert second_waited
    assert in_memory == {"first", "second"}
    assert set(read_rows(tmp_path)) == {"first", "second"}


def test_stalled_reconcile_of_awarded_drops_does_not_hold_up_the_report_readers(
    monkeypatch, tmp_path, twitch
):
    save_progress(twitch, drop("first", name="Badge"))
    stalled = StalledReplace(monkeypatch, "drops_by_category.json")
    inventory = {
        "dropCampaignsInProgress": [],
        "gameEventDrops": [{"name": "Badge", "lastAwardedAt": "2026-12-01T00:00:00Z"}],
    }
    results = []
    reconciling = run(
        lambda: results.append(
            twitch._Twitch__reconcile_awarded_game_event_drops(inventory)
        )
    )
    try:
        assert stalled.writing.wait(timeout=5)
        reader = run(twitch.drop_report_snapshot)
        reader.join(timeout=5)
        read_meanwhile = not reader.is_alive()
        still_writing = reconciling.is_alive()
    finally:
        stalled.release.set()
    reconciling.join(timeout=5)

    assert read_meanwhile and still_writing
    assert results == [1]
    assert read_rows(tmp_path)["first"]["status"] == "captured"


def test_stalled_now_watching_write_does_not_hold_up_the_report_readers(
    monkeypatch, tmp_path, twitch
):
    monkeypatch.setattr(Twitch, "_watch_reason", lambda *args, **kwargs: "points")
    streamer = SimpleNamespace(
        username="streamer",
        stream=SimpleNamespace(game={"displayName": "Example Game"}),
        channel_points=100,
    )
    stalled = StalledReplace(monkeypatch, "now_watching.json")
    writer = run(
        twitch._Twitch__save_now_watching_analytics, [streamer], [0], lambda i: None
    )
    try:
        assert stalled.writing.wait(timeout=5)
        reader = run(twitch.drop_report_snapshot)
        reader.join(timeout=5)
        read_meanwhile = not reader.is_alive()
        still_writing = writer.is_alive()
    finally:
        stalled.release.set()
    writer.join(timeout=5)

    assert read_meanwhile and still_writing
    written = json.loads((tmp_path / "now_watching.json").read_text())
    assert [entry["username"] for entry in written] == ["streamer"]


class GatedFileLock:
    """The report file's lock, except that the thread named "late" waits at
    it until `go` is set: its write reaches the file after the others."""

    def __init__(self):
        self.lock = threading.RLock()
        self.waiting = threading.Event()
        self.go = threading.Event()

    def __enter__(self):
        if threading.current_thread().name == "late":
            self.waiting.set()
            assert self.go.wait(timeout=30)
        self.lock.acquire()
        return self

    def __exit__(self, *exc_info):
        self.lock.release()
        return False


def save_claim(twitch, the_drop, streamer="claim"):
    twitch._Twitch__save_drop_claim_analytics(
        the_drop,
        streamer_username=streamer,
        campaign_name_override="Campaign",
        category_name_override="Example Game",
    )


def write_late(twitch, the_drop, save=save_progress, **kwargs):
    """Store the drop's row in memory with `save`, and hold its file write
    back until the returned thread's `finish` is called."""
    gate = GatedFileLock()
    twitch.drops_report_file_lock = gate
    writer = threading.Thread(
        target=save, args=(twitch, the_drop), kwargs=kwargs, name="late"
    )
    writer.daemon = True
    writer.start()
    assert gate.waiting.wait(timeout=5)

    def finish():
        gate.go.set()
        writer.join(timeout=5)
        assert not writer.is_alive()

    return finish


def memory_row(twitch, drop_id):
    rows = twitch.drop_report_snapshot().values()
    return next(row for row in rows if row["drop_id"] == drop_id)


def test_file_keeps_the_row_stored_last_when_the_writes_cross(tmp_path, twitch):
    # The first write stores its row in memory, the second stores its own
    # over it and reaches the file first. The file ends up with the row
    # memory holds, not the first write's.
    finish = write_late(twitch, drop("d", minutes=30))
    save_progress(twitch, drop("d", minutes=40), streamer="second")
    finish()

    assert memory_row(twitch, "d")["streamer"] == "second"
    assert read_rows(tmp_path)["d"] == memory_row(twitch, "d")


def test_row_written_after_its_quest_row_was_finished_keeps_it_finished(
    tmp_path, twitch
):
    # A row stored in memory before a listing marks it earned, and written
    # to the file after: the file gets the finished row memory holds.
    finish = write_late(twitch, drop("d", minutes=59), streamer="watcher")
    twitch.watch_reward_earned_rows = frozenset({("d", True)})
    twitch._Twitch__finish_earned_reward_rows({}, {})
    finish()

    row = memory_row(twitch, "d")
    assert (row["status"], row["streamer"]) == ("captured", "watcher")
    assert read_rows(tmp_path)["d"] == row


def test_row_read_after_another_write_of_its_drop_still_replaces_it(tmp_path, twitch):
    save_progress(twitch, drop("d", minutes=10))
    save_progress(twitch, drop("d", minutes=20))

    assert memory_row(twitch, "d")["current_minutes_watched"] == 20
    assert read_rows(tmp_path)["d"]["current_minutes_watched"] == 20


def test_claimed_row_is_not_put_back_in_progress_by_a_later_write(tmp_path, twitch):
    # The claim is captured; a write of the drop in progress after it comes
    # from an older copy of the drop.
    save_claim(twitch, drop("d", minutes=60))
    save_progress(twitch, drop("d", minutes=59), streamer="watcher")

    row = memory_row(twitch, "d")
    assert (row["status"], row["streamer"]) == ("captured", "claim")
    assert read_rows(tmp_path)["d"] == row


def test_claimed_row_is_not_put_back_failed_by_a_later_write(tmp_path, twitch):
    save_claim(twitch, drop("d", minutes=60))
    twitch._Twitch__save_drop_claim_analytics(
        drop("d", minutes=59),
        streamer_username="sync",
        status="in_progress",
        status_override="failed",
        campaign_name_override="Campaign",
        category_name_override="Example Game",
    )

    row = memory_row(twitch, "d")
    assert (row["status"], row["streamer"]) == ("captured", "claim")
    assert read_rows(tmp_path)["d"] == row


def save_snapshot(twitch, the_drop, status):
    # How the inventory sync and quest listings save a drop: by its minutes,
    # so one waiting to be claimed reads as captured before any claim.
    twitch._Twitch__save_drop_progress_analytics(
        the_drop,
        streamer_username="sync",
        campaign_name_override="Campaign",
        category_name_override="Example Game",
        status_override=status,
    )


def test_row_captured_by_its_minutes_alone_is_still_replaced_by_a_failed_one(
    tmp_path, twitch
):
    # Its claim never went through and the drop expired: nothing but its
    # minutes said captured.
    save_snapshot(twitch, drop("d", minutes=60), "captured")
    save_snapshot(twitch, drop("d", minutes=60), "failed")

    row = memory_row(twitch, "d")
    assert row["status"] == "failed"
    assert read_rows(tmp_path)["d"] == row


def test_row_captured_by_its_minutes_and_then_claimed_is_kept(tmp_path, twitch):
    save_snapshot(twitch, drop("d", minutes=60), "captured")
    save_claim(twitch, drop("d", minutes=60))
    save_snapshot(twitch, drop("d", minutes=59), "in_progress")

    row = memory_row(twitch, "d")
    assert (row["status"], row["streamer"]) == ("captured", "claim")
    assert read_rows(tmp_path)["d"] == row


def test_claimed_row_is_still_replaced_by_a_later_captured_write(tmp_path, twitch):
    save_claim(twitch, drop("d", minutes=60))
    save_claim(twitch, drop("d", minutes=60), streamer="second claim")

    assert memory_row(twitch, "d")["streamer"] == "second claim"
    assert read_rows(tmp_path)["d"]["streamer"] == "second claim"


def test_watcher_row_stored_after_the_claim_does_not_replace_it_when_written_first(
    tmp_path, twitch
):
    # A game drop is not a quest, so the minute watcher's copy of it, still
    # short of its minutes, is saved after the claim was stored. Its file
    # write runs first and the claim's runs last: the claim's write takes
    # the drop's row from memory, which must still be the captured one.
    twitch.drop_report_order_lock = threading.RLock()
    twitch.watch_reward_lock = threading.RLock()
    twitch.drop_progress_last_saved = {}
    finish = write_late(twitch, drop("d", minutes=60), save=save_claim)

    watched = drop("d", minutes=59)
    try:
        saved_before = twitch._Twitch__save_watched_drop_progress_if_new(
            watched,
            lambda: twitch._Twitch__save_drop_progress_analytics(
                watched,
                streamer_username="watcher",
                campaign_name_override="Campaign",
                category_name_override="Example Game",
            ),
        )
        watcher_wrote = read_rows(tmp_path)["d"]
    finally:
        finish()

    # The watcher's save went through: only the row it stored is kept back.
    assert saved_before == -1
    assert twitch.drop_progress_last_saved == {"d": 59}
    assert watcher_wrote["status"] == "captured"
    row = memory_row(twitch, "d")
    assert (row["status"], row["streamer"]) == ("captured", "claim")
    assert read_rows(tmp_path)["d"] == row


def test_a_watcher_progress_save_that_fails_still_lets_the_drop_be_claimed(
    twitch, caplog
):
    # The minute watcher claims a drop its new minutes finished once the
    # progress is saved. A disk that refuses the Drops report (a failed write,
    # or a failed fsync: NotFlushed) is logged and the claim goes on, rather
    # than the error skipping it while the minutes are recorded as saved
    # (#608 review loop rounds 3-4).
    twitch.drop_report_order_lock = threading.RLock()
    twitch.watch_reward_lock = threading.RLock()
    twitch.drop_progress_last_saved = {}
    finished = drop("d", minutes=60)

    def save():
        raise OSError(5, "Input/output error")

    with caplog.at_level("WARNING"):
        saved_before = twitch._Twitch__save_watched_drop_progress_if_new(finished, save)

    assert saved_before == -1
    assert twitch.drop_progress_last_saved == {"d": 60}
    assert "Input/output error" in caplog.text


def restarted_from(snapshot):
    restarted = object.__new__(Twitch)
    restarted.analytics_mutex = threading.RLock()
    restarted.drops_report_file_lock = threading.RLock()
    restarted.drop_report_state = {}
    restarted.track_drop_item_art = False
    restarted.restore_drop_report_state(snapshot)
    return restarted


def test_captured_repeat_restored_from_an_earlier_session_is_replaced_by_progress(
    tmp_path, twitch
):
    # Repeat numbers start over after a restart: a repeat claimed as "#1"
    # last session can come under the same key as a new repeat's progress.
    save_claim(twitch, drop("group#1", minutes=60))

    restarted = restarted_from(twitch.drop_report_snapshot())
    save_progress(restarted, drop("group#1", minutes=5), streamer="new repeat")

    row = memory_row(restarted, "group#1")
    assert (row["status"], row["streamer"]) == ("in_progress", "new repeat")
    assert row["current_minutes_watched"] == 5
    assert read_rows(tmp_path)["group#1"] == row
    assert "group#1" not in (
        getattr(restarted, "restored_finished_drop_ids", None) or ()
    )


def test_captured_row_restored_from_an_earlier_session_is_kept_over_progress(
    tmp_path, twitch
):
    # #483: an ordinary drop's ID is not reused. A stale startup inventory
    # showing it short of its minutes must not withdraw the capture, or the
    # next restart would forget the drop is finished.
    save_claim(twitch, drop("d", minutes=60))

    restarted = restarted_from(twitch.drop_report_snapshot())
    save_progress(restarted, drop("d", minutes=5), streamer="stale inventory")
    save_snapshot(restarted, drop("d", minutes=5), "failed")

    row = memory_row(restarted, "d")
    assert (row["status"], row["streamer"]) == ("captured", "claim")
    assert read_rows(tmp_path)["d"] == row

    again = restarted_from(restarted.drop_report_snapshot())
    assert "d" in again.restored_finished_drop_ids


def test_restored_captured_row_still_awaiting_its_claim_is_replaced_by_progress(
    tmp_path, twitch
):
    # Finished for the session it is restored in only (see
    # restore_captured_drops): nothing showed its claim go through.
    save_claim(twitch, drop("group-once", minutes=60))
    snapshot = twitch.drop_report_snapshot()
    for row in snapshot.values():
        row["awaiting_claim"] = True

    restarted = restarted_from(snapshot)
    save_progress(restarted, drop("group-once", minutes=5), streamer="again")

    row = memory_row(restarted, "group-once")
    assert (row["status"], row["streamer"]) == ("in_progress", "again")
    assert read_rows(tmp_path)["group-once"] == row


def test_restored_captured_row_does_not_replace_or_protect_this_sessions_row(
    tmp_path, twitch
):
    earlier = restarted_from({})
    save_claim(earlier, drop("d", minutes=60))
    snapshot = earlier.drop_report_snapshot()

    # This session already holds the drop's row when the snapshot is
    # restored: its row stays, and is replaced as any row of this session.
    save_progress(twitch, drop("d", minutes=30), streamer="this session")
    twitch.restore_drop_report_state(snapshot)

    row = memory_row(twitch, "d")
    assert (row["status"], row["streamer"]) == ("in_progress", "this session")
    assert twitch.drop_report_captured_keys == set()

    save_progress(twitch, drop("d", minutes=40), streamer="later")
    assert memory_row(twitch, "d")["streamer"] == "later"


# #500: older versions keyed a drop's row by its name and campaign. This
# session writes the drop under its ID (id|<drop_id>|<category>).
CANONICAL_KEY = "id|{}|Example Game"
WRITTEN_AT = round(time.time() * 1000)


def legacy_key(drop_id):
    return f"{drop_id}||Reward {drop_id}|Campaign|Example Game"


def saved_row(drop_id, status, minutes, written=0, streamer="saved", **extra):
    row = {
        "x": WRITTEN_AT + written,
        "drop_id": drop_id,
        "status": status,
        "streamer": streamer,
        "category": "Example Game",
        "campaign": "Campaign",
        "item_name": f"Reward {drop_id}",
        "current_minutes_watched": minutes,
        "minutes_required": 60,
    }
    row.update(extra)
    return row


def test_captured_row_restored_under_an_older_key_is_kept_over_progress(
    tmp_path, twitch
):
    captured = saved_row("d", "captured", 60, streamer="claim")
    restarted = restarted_from({legacy_key("d"): captured})
    save_progress(restarted, drop("d", minutes=5), streamer="stale inventory")
    save_snapshot(restarted, drop("d", minutes=5), "failed")

    snapshot = restarted.drop_report_snapshot()
    assert snapshot == {CANONICAL_KEY.format("d"): captured}
    assert read_rows(tmp_path)["d"] == captured

    again = restarted_from(snapshot)
    assert "d" in again.restored_finished_drop_ids


def test_drop_saved_under_two_keys_keeps_its_captured_row_over_a_newer_one(
    tmp_path, twitch
):
    # How #500 left it: the captured row under the old key, and a stale
    # write of the drop in progress under the new one.
    captured = saved_row("d", "captured", 60, written=-10, streamer="claim")
    restarted = restarted_from(
        {
            legacy_key("d"): captured,
            CANONICAL_KEY.format("d"): saved_row("d", "in_progress", 5),
        }
    )

    assert restarted.drop_report_snapshot() == {CANONICAL_KEY.format("d"): captured}
    save_progress(restarted, drop("d", minutes=6), streamer="stale inventory")
    assert memory_row(restarted, "d") == captured


def test_quest_repeat_saved_under_two_keys_keeps_its_newer_row(tmp_path, twitch):
    # Repeat numbers start over after a restart: the newer row is a new
    # repeat's.
    newer = saved_row("group#1", "in_progress", 5, streamer="new repeat")
    restarted = restarted_from(
        {
            legacy_key("group#1"): saved_row("group#1", "captured", 60, written=-10),
            CANONICAL_KEY.format("group#1"): newer,
        }
    )

    assert restarted.drop_report_snapshot() == {CANONICAL_KEY.format("group#1"): newer}
    assert restarted.drop_report_captured_keys == set()


def test_row_awaiting_its_claim_is_replaced_by_a_newer_row_under_another_key(
    tmp_path, twitch
):
    newer = saved_row("d", "in_progress", 5)
    restarted = restarted_from(
        {
            legacy_key("d"): saved_row(
                "d", "captured", 60, written=-10, awaiting_claim=True
            ),
            CANONICAL_KEY.format("d"): newer,
        }
    )

    assert restarted.drop_report_snapshot() == {CANONICAL_KEY.format("d"): newer}


def test_newer_row_awaiting_its_claim_is_kept_but_not_over_a_later_write(
    tmp_path, twitch
):
    awaiting = saved_row("d", "captured", 60, awaiting_claim=True)
    restarted = restarted_from(
        {
            legacy_key("d"): awaiting,
            CANONICAL_KEY.format("d"): saved_row("d", "in_progress", 5, written=-10),
        }
    )

    assert restarted.drop_report_snapshot() == {CANONICAL_KEY.format("d"): awaiting}
    assert restarted.drop_report_captured_keys == set()
    save_progress(restarted, drop("d", minutes=6), streamer="again")
    row = memory_row(restarted, "d")
    assert (row["status"], row["streamer"]) == ("in_progress", "again")


def test_drop_captured_under_two_keys_keeps_the_newer_captured_row(tmp_path, twitch):
    awaiting = saved_row("d", "captured", 60, awaiting_claim=True)
    restarted = restarted_from(
        {
            CANONICAL_KEY.format("d"): awaiting,
            legacy_key("d"): saved_row("d", "captured", 60, written=-10),
        }
    )

    assert restarted.drop_report_snapshot() == {CANONICAL_KEY.format("d"): awaiting}
    assert restarted.drop_report_captured_keys == set()


@pytest.mark.parametrize("written", [None, "later", True, float("nan")])
def test_row_without_a_numeric_write_time_counts_as_the_oldest(
    tmp_path, twitch, written
):
    newest = saved_row("d", "in_progress", 10)
    undated = saved_row("d", "in_progress", 20, streamer="undated")
    if written is None:
        del undated["x"]
    else:
        undated["x"] = written

    rekeyed = twitch.rekey_drop_report_snapshot(
        {CANONICAL_KEY.format("d"): newest, legacy_key("d"): undated}
    )

    assert rekeyed == {CANONICAL_KEY.format("d"): newest}


def test_rekeyed_snapshot_is_a_copy_and_keeps_rows_without_a_drop_id(tmp_path, twitch):
    unnamed = saved_row("", "in_progress", 10)
    snapshot = {
        "||Reward|Campaign|Example Game": unnamed,
        legacy_key("d"): saved_row("d", "captured", 60),
        "not a row": 10,
    }
    saved = copy.deepcopy(snapshot)

    rekeyed = twitch.rekey_drop_report_snapshot(snapshot)

    assert rekeyed == {
        "||Reward|Campaign|Example Game": unnamed,
        CANONICAL_KEY.format("d"): snapshot[legacy_key("d")],
    }
    assert snapshot == saved
    assert all(
        row is not original
        for row in rekeyed.values()
        for original in snapshot.values()
    )


def test_row_restored_under_an_older_key_does_not_replace_this_sessions_row(
    tmp_path, twitch
):
    save_progress(twitch, drop("d", minutes=30), streamer="this session")
    twitch.restore_drop_report_state(
        {legacy_key("d"): saved_row("d", "captured", 60, streamer="claim")}
    )

    snapshot = twitch.drop_report_snapshot()
    assert list(snapshot) == [CANONICAL_KEY.format("d")]
    assert snapshot[CANONICAL_KEY.format("d")]["streamer"] == "this session"
    assert twitch.drop_report_captured_keys == set()

    save_progress(twitch, drop("d", minutes=40), streamer="later")
    assert memory_row(twitch, "d")["streamer"] == "later"


def test_row_finished_as_earned_is_not_put_back_in_progress_by_a_later_write(
    tmp_path, twitch
):
    # A quest row a record showed earned is captured in this session, like a
    # claim: a later write of an older copy of it doesn't put it back.
    save_progress(twitch, drop("d", minutes=59), streamer="watcher")
    twitch.watch_reward_earned_rows = frozenset({("d", True)})
    twitch._Twitch__finish_earned_reward_rows({}, {})
    save_progress(twitch, drop("d", minutes=58), streamer="older")

    row = memory_row(twitch, "d")
    assert (row["status"], row["streamer"]) == ("captured", "watcher")
    assert read_rows(tmp_path)["d"] == row


def awarded(*names):
    return {
        "dropCampaignsInProgress": [],
        "gameEventDrops": [
            {"name": name, "lastAwardedAt": "2026-12-01T00:00:00Z"} for name in names
        ],
    }


def test_reconcile_of_awarded_rewards_changes_the_file_only(tmp_path, twitch):
    # The reward is matched by its name (within the drop's window): an award
    # of it for another drop must not show in the session and daily reports,
    # which read memory, as minutes the drop was never watched. The drop's
    # next write puts memory's row back in the file, as before #392.
    save_progress(twitch, drop("d", minutes=10), streamer="watcher")

    assert twitch._Twitch__reconcile_awarded_game_event_drops(awarded("Reward d")) == 1

    row = memory_row(twitch, "d")
    assert (row["status"], row["current_minutes_watched"]) == ("in_progress", 10)
    assert read_rows(tmp_path)["d"]["status"] == "captured"

    save_progress(twitch, drop("d", minutes=20), streamer="watcher")

    row = memory_row(twitch, "d")
    assert (row["status"], row["current_minutes_watched"]) == ("in_progress", 20)
    assert read_rows(tmp_path)["d"] == row


def test_reconcile_without_an_in_memory_report_still_repairs_the_file(tmp_path, twitch):
    save_progress(twitch, drop("d", minutes=10))
    bare = object.__new__(Twitch)

    assert bare._Twitch__reconcile_awarded_game_event_drops(awarded("Reward d")) == 1
    assert read_rows(tmp_path)["d"]["status"] == "captured"


def newer_write_during(monkeypatch, tmp_path, twitch, repair):
    """Run `repair` with its file write stalled, and meanwhile write a newer
    row of drop "d" from another source. Returns the row in memory and in
    the file once both are done."""
    stalled = StalledReplace(monkeypatch, "drops_by_category.json")
    repairing = run(repair)
    try:
        assert stalled.writing.wait(timeout=5)
        newer = run(
            lambda: twitch._Twitch__save_drop_claim_analytics(
                drop("d", minutes=60),
                streamer_username="newer",
                campaign_name_override="Campaign",
                category_name_override="Example Game",
            )
        )
        # Stored in memory, it waits for the file.
        newer.join(timeout=0.5)
        assert newer.is_alive()
    finally:
        stalled.release.set()
    repairing.join(timeout=5)
    newer.join(timeout=5)
    assert not repairing.is_alive() and not newer.is_alive()
    return memory_row(twitch, "d"), read_rows(tmp_path)["d"]


def test_row_read_while_an_earned_quest_row_is_written_is_still_written(
    monkeypatch, tmp_path, twitch
):
    save_progress(twitch, drop("d", minutes=59))
    twitch.watch_reward_earned_rows = frozenset({("d", True)})

    in_memory, in_file = newer_write_during(
        monkeypatch,
        tmp_path,
        twitch,
        lambda: twitch._Twitch__finish_earned_reward_rows({}, {}),
    )

    assert in_memory["streamer"] == in_file["streamer"] == "newer"
    assert in_memory["status"] == in_file["status"] == "captured"


def test_row_read_while_the_awarded_drops_reconcile_writes_is_still_written(
    monkeypatch, tmp_path, twitch
):
    save_progress(twitch, drop("d", minutes=10))
    save_progress(twitch, drop("e", minutes=10))
    inventory = {
        "dropCampaignsInProgress": [],
        "gameEventDrops": [
            {"name": "Reward d", "lastAwardedAt": "2026-12-01T00:00:00Z"},
            {"name": "Reward e", "lastAwardedAt": "2026-12-01T00:00:00Z"},
        ],
    }
    results = []

    in_memory, in_file = newer_write_during(
        monkeypatch,
        tmp_path,
        twitch,
        lambda: results.append(
            twitch._Twitch__reconcile_awarded_game_event_drops(inventory)
        ),
    )

    assert results == [2]
    assert in_memory["streamer"] == in_file["streamer"] == "newer"
    assert in_memory["status"] == in_file["status"] == "captured"
    # The newer write read the file after the reconcile replaced it: the
    # other drop it marked captured is still so.
    assert read_rows(tmp_path)["e"]["status"] == "captured"


# What an unclean shutdown can leave of the file (#608), and valid JSON that
# isn't shaped like the report (#645).
UNREADABLE_REPORTS = pytest.mark.parametrize(
    "content",
    [
        b"",
        b"\xff\xfe{",
        b"[]",
        b"null",
        b"5",
        b'"drops"',
        b'{"drops": null}',
        b'{"version": 1, "drops": {"a": {"drop_id": "a"}}}',
    ],
    ids=[
        "empty",
        "invalid-utf8",
        "list",
        "null",
        "number",
        "text",
        "drops-null",
        "drops-object",
    ],
)


def set_aside_reports(tmp_path):
    return sorted(tmp_path.glob("drops_by_category.json.invalid-*.bak"))


def assert_set_aside_with_warning(tmp_path, caplog, content):
    (aside,) = set_aside_reports(tmp_path)
    assert aside.read_bytes() == content
    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.levelname == "WARNING"
    ]
    assert len(warnings) == 1
    assert str(tmp_path / "drops_by_category.json") in warnings[0]
    assert str(aside) in warnings[0]


@UNREADABLE_REPORTS
def test_row_write_sets_aside_an_unreadable_report_and_recreates_it(
    tmp_path, twitch, caplog, content
):
    (tmp_path / "drops_by_category.json").write_bytes(content)

    with caplog.at_level("WARNING"):
        save_progress(twitch, drop("d"))

    assert list(read_rows(tmp_path)) == ["d"]
    assert not (tmp_path / "drops_by_category.json.temp").exists()
    assert_set_aside_with_warning(tmp_path, caplog, content)


@UNREADABLE_REPORTS
def test_reconcile_sets_aside_an_unreadable_report(tmp_path, twitch, caplog, content):
    (tmp_path / "drops_by_category.json").write_bytes(content)

    with caplog.at_level("WARNING"):
        assert (
            twitch._Twitch__reconcile_awarded_game_event_drops(awarded("Reward d")) == 0
        )

    data = json.loads((tmp_path / "drops_by_category.json").read_text())
    assert data["drops"] == []
    assert_set_aside_with_warning(tmp_path, caplog, content)


@UNREADABLE_REPORTS
def test_finishing_rows_sets_aside_an_unreadable_report_and_writes_nothing(
    tmp_path, twitch, caplog, content
):
    (tmp_path / "drops_by_category.json").write_bytes(content)
    finished = []

    with caplog.at_level("WARNING"):
        Twitch._Twitch__finish_report_file_rows(lambda row: finished.append(row))

    assert finished == []
    assert not (tmp_path / "drops_by_category.json").exists()
    assert not (tmp_path / "drops_by_category.json.temp").exists()
    assert_set_aside_with_warning(tmp_path, caplog, content)


def test_earned_rows_are_finished_in_memory_although_the_report_was_unreadable(
    tmp_path, twitch
):
    save_progress(twitch, drop("d", minutes=59))
    (tmp_path / "drops_by_category.json").write_bytes(b"")
    twitch.watch_reward_earned_rows = frozenset({("d", True)})

    twitch._Twitch__finish_earned_reward_rows({}, {})

    assert memory_row(twitch, "d")["status"] == "captured"
    assert len(set_aside_reports(tmp_path)) == 1
    # The drop's next write recreates the file with memory's row.
    save_progress(twitch, drop("d", minutes=60))
    assert read_rows(tmp_path)["d"]["status"] == "captured"


# Items of the report's "drops" that aren't rows (#645).
NOT_ROWS = [1, None, "text", [{"drop_id": "nested"}]]


def write_report_with_items_that_are_not_rows(tmp_path, twitch):
    """The rows of "d" and "e" with NOT_ROWS around them, "d" saved twice."""
    save_progress(twitch, drop("d", minutes=10))
    save_progress(twitch, drop("e", minutes=10))
    path = tmp_path / "drops_by_category.json"
    data = json.loads(path.read_text())
    d, e = data["drops"]
    older = {**d, "x": d["x"] - 1, "streamer": "older"}
    data["drops"] = [NOT_ROWS[0], older, NOT_ROWS[1], NOT_ROWS[2], d, e, NOT_ROWS[3]]
    path.write_text(json.dumps(data))
    return d, e


def read_items(tmp_path):
    data = json.loads((tmp_path / "drops_by_category.json").read_text())
    return data["drops"]


def test_row_write_keeps_the_items_that_are_not_rows(tmp_path, twitch, caplog):
    _, e = write_report_with_items_that_are_not_rows(tmp_path, twitch)

    with caplog.at_level("WARNING"):
        save_progress(twitch, drop("d", minutes=20))
        save_progress(twitch, drop("f", minutes=5))

    items = read_items(tmp_path)
    # "d" is one row again, where its first one was; the new drop comes last.
    assert items == [
        NOT_ROWS[0],
        memory_row(twitch, "d"),
        *NOT_ROWS[1:3],
        e,
        NOT_ROWS[3],
        memory_row(twitch, "f"),
    ]
    assert items[1]["current_minutes_watched"] == 20
    assert set_aside_reports(tmp_path) == []
    assert caplog.records == []


def test_reconcile_and_finish_keep_the_items_that_are_not_rows(tmp_path, twitch):
    write_report_with_items_that_are_not_rows(tmp_path, twitch)

    # Both saved rows of "d".
    assert twitch._Twitch__reconcile_awarded_game_event_drops(awarded("Reward d")) == 2
    twitch.watch_reward_earned_rows = frozenset({("e", True)})
    twitch._Twitch__finish_earned_reward_rows({}, {})

    items = read_items(tmp_path)
    assert [item for item in items if not isinstance(item, dict)] == NOT_ROWS
    assert [
        (item["drop_id"], item["status"]) for item in items if isinstance(item, dict)
    ] == [("d", "captured"), ("d", "captured"), ("e", "captured")]
    assert set_aside_reports(tmp_path) == []
