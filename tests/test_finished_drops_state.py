import json
import logging
import os
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from TwitchChannelPointsMiner import FinishedDropsState as finished_drops_state
from TwitchChannelPointsMiner.FinishedDropsState import (
    FINISHED_DROPS_REPEATS_GRACE_SECONDS,
    FINISHED_DROPS_STATE_VERSION,
    finished_drop_repeat_entry,
    load_finished_drops,
    read_finished_drops,
    save_finished_drops,
)
from TwitchChannelPointsMiner.TwitchChannelPointsMiner import TwitchChannelPointsMiner
from TwitchChannelPointsMiner.classes.Settings import Settings
from TwitchChannelPointsMiner.classes.Twitch import (
    FINISHED_DROP_EXPIRY_GRACE,
    FINISHED_DROP_EXPIRY_MIN_EXTENSION_SECONDS,
    FINISHED_DROP_UNKNOWN_END_SECONDS,
    Twitch,
)


def test_saved_claimed_drops_load_back_without_expired_ones(tmp_path):
    path = tmp_path / ".state" / "finished_drops.someone.json"
    now = time.time()

    assert save_finished_drops(path, {"kept": now + 3600, "gone": now - 1})

    assert load_finished_drops(path, now=now) == {"kept": now + 3600}


def test_missing_claimed_drops_state_loads_empty(tmp_path):
    assert load_finished_drops(tmp_path / "missing.json") == {}


def test_malformed_or_foreign_claimed_drops_state_loads_empty_and_moves_aside(
    tmp_path,
):
    path = tmp_path / "finished_drops.json"
    aside = tmp_path / "finished_drops.json.corrupt"
    for content in (
        "not json",
        "[]",
        json.dumps({"version": FINISHED_DROPS_STATE_VERSION + 1, "drops": {}}),
        json.dumps({"version": FINISHED_DROPS_STATE_VERSION, "drops": []}),
    ):
        path.write_text(content, encoding="utf-8")
        loaded = read_finished_drops(path, warn=False)
        assert loaded.drops == {}
        # The next save may start a fresh file; the old one is kept aside.
        assert loaded.writable is True
        assert not path.exists()
        assert aside.read_text(encoding="utf-8") == content


def test_unreadable_claimed_drops_state_blocks_saves(tmp_path):
    path = tmp_path / "finished_drops.json"
    path.write_text("{}", encoding="utf-8")
    with patch(
        "TwitchChannelPointsMiner.FinishedDropsState.open",
        side_effect=PermissionError("sharing violation"),
        create=True,
    ):
        loaded = read_finished_drops(path, warn=False)

    assert loaded.drops == {}
    assert loaded.writable is False
    assert "sharing violation" in loaded.warning
    # Left where it is.
    assert path.read_text(encoding="utf-8") == "{}"


def test_malformed_state_that_cannot_be_moved_aside_blocks_saves(tmp_path):
    path = tmp_path / "finished_drops.json"
    path.write_text("not json", encoding="utf-8")
    with patch(
        "TwitchChannelPointsMiner.FinishedDropsState.os.replace",
        side_effect=PermissionError("locked"),
    ):
        loaded = read_finished_drops(path, warn=False)

    assert loaded.writable is False
    assert path.read_text(encoding="utf-8") == "not json"


def test_malformed_claimed_drop_entries_are_skipped(tmp_path):
    path = tmp_path / "finished_drops.json"
    future = time.time() + 3600
    path.write_text(
        json.dumps(
            {
                "version": FINISHED_DROPS_STATE_VERSION,
                "drops": {
                    "ok": future,
                    "text": "soon",
                    "flag": True,
                    "none": None,
                    "": future,
                },
            }
        ),
        encoding="utf-8",
    )

    assert load_finished_drops(path) == {"ok": future}


def test_oversized_integer_expiry_is_skipped_not_raised(tmp_path):
    path = tmp_path / "finished_drops.json"
    future = time.time() + 3600
    path.write_text(
        '{"version": %d, "drops": {"ok": %r, "huge": 1%s}}'
        % (FINISHED_DROPS_STATE_VERSION, future, "0" * 400),
        encoding="utf-8",
    )

    loaded = read_finished_drops(path, warn=False)

    assert loaded.drops == {"ok": future}
    assert loaded.stale is True
    assert loaded.writable is True


def test_failed_claimed_drops_save_returns_false_and_leaves_no_temp_file(tmp_path):
    path = tmp_path / "finished_drops.json"
    with patch(
        "TwitchChannelPointsMiner.FinishedDropsState.os.replace",
        side_effect=OSError("disk full"),
    ):
        assert save_finished_drops(path, {"drop": time.time() + 60}) is False

    assert list(tmp_path.iterdir()) == []


def _twitch():
    return object.__new__(Twitch)


def test_claimed_drop_record_saves_only_new_versions():
    twitch = _twitch()
    expires = time.time() + 3600
    assert twitch.finished_drops_to_save() is None

    twitch._Twitch__record_finished_drops({"drop": expires})
    entries, version = twitch.finished_drops_to_save()
    assert entries == {"drop": expires}
    twitch.finished_drops_saved(version)

    assert twitch.finished_drops_to_save() is None
    # Seen again with the same end: nothing new to write.
    twitch._Twitch__record_finished_drops({"drop": expires})
    assert twitch.finished_drops_to_save() is None
    # A later end extends it, when it is more than a day later.
    twitch._Twitch__record_finished_drops({"drop": expires + 60})
    assert twitch.finished_drops_to_save() is None
    later = expires + FINISHED_DROP_EXPIRY_MIN_EXTENSION_SECONDS + 60
    twitch._Twitch__record_finished_drops({"drop": later})
    assert twitch.finished_drops_to_save()[0] == {"drop": later}


def test_record_changed_during_a_save_is_saved_again():
    twitch = _twitch()
    expires = time.time() + 3600
    twitch._Twitch__record_finished_drops({"first": expires})
    _entries, version = twitch.finished_drops_to_save()
    # Another thread records a claim while the file is being written.
    twitch._Twitch__record_finished_drops({"second": expires})
    twitch.finished_drops_saved(version)

    entries, _version = twitch.finished_drops_to_save()
    assert entries == {"first": expires, "second": expires}


def test_restored_claimed_drops_are_kept_in_the_next_save():
    twitch = _twitch()
    expires = time.time() + 3600
    twitch.restore_finished_drops({"old": expires})
    twitch._Twitch__record_finished_drops({"new": expires})

    entries, _version = twitch.finished_drops_to_save()

    assert entries == {"old": expires, "new": expires}
    assert twitch.restored_finished_drop_ids == frozenset({"old"})
    # Restored IDs are not accepted claims.
    assert not getattr(twitch, "accepted_drop_ids", None)


def test_accepted_claim_is_recorded_with_its_end():
    from datetime import datetime, timezone

    twitch = _twitch()
    ends = datetime(2099, 1, 2, 3, 4, 5)
    twitch._Twitch__mark_drop_accepted(
        SimpleNamespace(id="drop-1", end_at=ends, name="Reward")
    )

    entries, _version = twitch.finished_drops_to_save()

    assert entries == {
        "drop-1": (
            datetime(2099, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
            + FINISHED_DROP_EXPIRY_GRACE
        ).timestamp()
    }


def test_repeat_of_a_reward_group_is_not_recorded():
    # "group#1" is this session's number for a repeat; after a restart the
    # same number can name the repeat still being watched.
    twitch = _twitch()
    twitch._Twitch__mark_drop_accepted(
        SimpleNamespace(id="group#1", end_at=None, name="Repeat")
    )
    twitch.restore_finished_drops({"group#0": time.time() + 3600})
    twitch.restore_captured_drops({"row": {"drop_id": "group#2", "status": "captured"}})

    assert twitch.finished_drops_to_save() is None
    assert not getattr(twitch, "restored_finished_drop_ids", None)


def test_captured_report_rows_are_kept_as_finished_and_saved():
    from datetime import datetime, timedelta, timezone

    twitch = _twitch()
    now = time.time()
    day = 24 * 60 * 60
    # A row has its drop's end but not its campaign's, which a channel listing
    # uses for the drop: kept a year from the capture, or past the drop's end.
    ended_lately = datetime.now(timezone.utc) - timedelta(days=5)
    ends_late = datetime.now(timezone.utc) + timedelta(days=200)
    twitch.restore_captured_drops(
        {
            "captured": {
                "x": round((now - 2 * day) * 1000),
                "drop_id": "won",
                "status": "captured",
                "drop_end_at": ended_lately.strftime("%Y-%m-%dT%H:%M:%SZ"),
            },
            "long": {
                "x": round(now * 1000),
                "drop_id": "long",
                "status": "captured",
                "drop_end_at": ends_late.strftime("%Y-%m-%dT%H:%M:%SZ"),
            },
            "ended": {
                "x": round((now - 400 * day) * 1000),
                "drop_id": "old",
                "status": "captured",
                "drop_end_at": "2020-01-01T00:00:00Z",
            },
            "watching": {"drop_id": "half", "status": "in_progress"},
        },
        now=now,
    )

    entries, _version = twitch.finished_drops_to_save(now=now)
    assert set(entries) == {"won", "long"}
    assert abs(entries["won"] - (now - 2 * day + FINISHED_DROP_UNKNOWN_END_SECONDS)) < 1
    assert (
        abs(entries["long"] - (ends_late + FINISHED_DROP_EXPIRY_GRACE).timestamp()) < 1
    )
    assert twitch.restored_finished_drop_ids == frozenset({"won", "long"})


def test_captured_report_row_awaiting_its_claim_is_finished_but_not_saved():
    # A reward campaign's row marked awaiting its claim can be waiting for a
    # game account link: finished for this session, as every captured row was
    # before the record, but never saved for a year. A row an older version
    # wrote has no marker and is saved as before.
    twitch = _twitch()
    now = time.time()
    captured = {"x": round(now * 1000), "status": "captured"}
    twitch.restore_captured_drops(
        {
            "awaiting": {**captured, "drop_id": "quest", "awaiting_claim": True},
            "old-version": {**captured, "drop_id": "drop"},
            # The same drop under another category, from before it was marked.
            "other-category": {**captured, "drop_id": "quest-2"},
            "other-category-marked": {
                **captured,
                "drop_id": "quest-2",
                "awaiting_claim": True,
            },
        },
        now=now,
    )

    entries, _version = twitch.finished_drops_to_save(now=now)
    assert set(entries) == {"drop"}
    assert twitch.restored_finished_drop_ids == frozenset({"quest", "quest-2", "drop"})

    restarted = _twitch()
    restarted.restore_finished_drops(entries)
    assert restarted._Twitch__finished_drop_ids() == frozenset({"drop"})


def test_finished_drop_is_kept_until_its_campaign_ends_not_its_own_end(
    monkeypatch,
):
    # A channel listing gives the drop its campaign's dates, so an earlier
    # drop end would let the channel look watchable again after a restart.
    from datetime import datetime, timedelta, timezone

    twitch = _twitch()
    drop_end = datetime.now(timezone.utc) + timedelta(days=1)
    campaign_end = datetime.now(timezone.utc) + timedelta(days=30)
    twitch._Twitch__cache_drop_inventory_progress(
        {
            "dropCampaignsInProgress": [
                {
                    "id": "campaign",
                    "name": "Campaign",
                    "game": {"displayName": "Example Game"},
                    "endAt": campaign_end.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "timeBasedDrops": [
                        {
                            "id": "early",
                            "requiredMinutesWatched": 60,
                            "endAt": drop_end.strftime("%Y-%m-%dT%H:%M:%SZ"),
                            "self": {"isClaimed": True},
                        }
                    ],
                }
            ]
        }
    )

    entries, _version = twitch.finished_drops_to_save()
    assert (
        abs(entries["early"] - (campaign_end + FINISHED_DROP_EXPIRY_GRACE).timestamp())
        < 1
    )


def test_record_lock_is_reentrant_for_a_signal_handler_save():
    # end() runs as a signal handler on the main thread, which may be in the
    # middle of updating the record.
    twitch = _twitch()
    twitch._Twitch__record_finished_drops({"drop": time.time() + 3600})
    result = []

    def interrupted_update():
        with twitch._Twitch__finished_drop_record_lock():
            result.append(twitch.finished_drops_to_save())

    worker = threading.Thread(target=interrupted_update, daemon=True)
    worker.start()
    worker.join(timeout=5)

    assert not worker.is_alive()
    assert result and result[0] is not None


def test_claim_thread_records_its_drop_while_an_interrupted_thread_holds_the_lock(
    monkeypatch,
):
    # end() interrupts the main thread while it holds the record lock and then
    # waits for the claim threads: a claim thread must not wait for that lock.
    import TwitchChannelPointsMiner.classes.Twitch as twitch_module

    monkeypatch.setattr(twitch_module, "FINISHED_DROP_RECORD_LOCK_WAIT_SECONDS", 0.05)
    twitch = _twitch()
    lock = twitch._Twitch__finished_drop_record_lock()
    lock.acquire()
    try:
        claim = threading.Thread(
            target=twitch._Twitch__mark_drop_accepted,
            args=(SimpleNamespace(id="claimed", end_at=None, name="Drop"),),
            daemon=True,
        )
        claim.start()
        claim.join(timeout=5)
        assert not claim.is_alive()
        entries, _version = twitch.finished_drops_to_save()
    finally:
        lock.release()

    assert set(entries) == {"claimed"}


def test_changes_made_without_the_record_lock_are_all_kept_and_saved(
    monkeypatch,
):
    # With the lock held by an interrupted thread, two changes go ahead
    # without it: neither may overwrite the other or look already saved.
    import TwitchChannelPointsMiner.classes.Twitch as twitch_module

    monkeypatch.setattr(twitch_module, "FINISHED_DROP_RECORD_LOCK_WAIT_SECONDS", 0.01)
    twitch = _twitch()
    expires = time.time() + 3600
    twitch._Twitch__record_finished_drops({"saved": expires})
    _entries, version = twitch.finished_drops_to_save()
    twitch.finished_drops_saved(version)

    holding = threading.Event()
    release = threading.Event()

    def interrupted():
        with twitch._Twitch__finished_drop_record_lock():
            holding.set()
            release.wait(timeout=5)

    holder = threading.Thread(target=interrupted, daemon=True)
    holder.start()
    try:
        assert holding.wait(timeout=5)
        # The other writer runs right after the first reads the record, as
        # a thread switch there would let it.
        read_state = Twitch._Twitch__finished_drop_state
        switched = []

        def read_then_switch(self):
            state = read_state(self)
            if not switched:
                switched.append(True)
                self._Twitch__record_finished_drops({"second": expires})
            return state

        with patch.object(Twitch, "_Twitch__finished_drop_state", read_then_switch):
            twitch._Twitch__record_finished_drops({"first": expires})
        assert switched
        pending = twitch.finished_drops_to_save()
    finally:
        release.set()
        holder.join(timeout=5)

    assert pending is not None
    entries, version = pending
    assert set(entries) == {"saved", "first", "second"}
    twitch.finished_drops_saved(version)
    assert twitch.finished_drops_to_save() is None
    # A later change under the lock keeps them.
    twitch._Twitch__record_finished_drops({"third": expires})
    entries, _version = twitch.finished_drops_to_save()
    assert set(entries) == {"saved", "first", "second", "third"}


def test_finished_drop_outlives_its_campaign_end_for_an_extension(tmp_path):
    # Twitch can extend a campaign while the miner is stopped; a restart a few
    # days after the end the drop was recorded with must still know it.
    from datetime import datetime, timedelta, timezone

    twitch = _twitch()
    campaign_end = datetime.now(timezone.utc) + timedelta(days=2)
    twitch._Twitch__cache_drop_inventory_progress(
        {
            "dropCampaignsInProgress": [
                {
                    "id": "campaign",
                    "name": "Campaign",
                    "game": {"displayName": "Example Game"},
                    "endAt": campaign_end.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "timeBasedDrops": [
                        {
                            "id": "won",
                            "requiredMinutesWatched": 60,
                            "endAt": campaign_end.strftime("%Y-%m-%dT%H:%M:%SZ"),
                            "self": {"isClaimed": True},
                        }
                    ],
                }
            ]
        }
    )
    path = tmp_path / "finished_drops.someone.json"
    entries, _version = twitch.finished_drops_to_save()
    assert save_finished_drops(path, entries)

    a_week_after_the_end = (campaign_end + timedelta(days=7)).timestamp()
    assert set(load_finished_drops(path, now=a_week_after_the_end)) == {"won"}


def _miner(tmp_path, twitch):
    miner = TwitchChannelPointsMiner.__new__(TwitchChannelPointsMiner)
    miner.twitch = twitch
    miner.finished_drops_state_path = tmp_path / "finished_drops.someone.json"
    miner.finished_drops_save_failing = False
    return miner


def test_miner_saves_claimed_drops_with_the_daily_report_off(tmp_path):
    Settings.logger = SimpleNamespace(daily_report=False)
    twitch = _twitch()
    expires = time.time() + 3600
    twitch._Twitch__record_finished_drops({"drop": expires})
    miner = _miner(tmp_path, twitch)

    miner.save_finished_drops()

    assert load_finished_drops(miner.finished_drops_state_path) == {"drop": expires}
    assert twitch.finished_drops_to_save() is None


def test_failed_miner_save_warns_once_and_retries(tmp_path, caplog):
    twitch = _twitch()
    twitch._Twitch__record_finished_drops({"drop": time.time() + 3600})
    miner = _miner(tmp_path, twitch)
    target = miner.finished_drops_state_path
    # A file where the state's folder should be: the write fails for real.
    blocker = tmp_path / "blocked"
    blocker.write_text("")
    miner.finished_drops_state_path = str(blocker / "finished_drops.json")

    with caplog.at_level("WARNING"):
        miner.save_finished_drops()
        miner.save_finished_drops()

    warnings = [
        record
        for record in caplog.records
        if "Unable to save the finished Drops state" in record.getMessage()
    ]
    assert len(warnings) == 1
    # Still pending: the next pass writes it.
    assert twitch.finished_drops_to_save() is not None
    miner.finished_drops_state_path = target
    miner.save_finished_drops()
    assert miner.finished_drops_save_failing is False
    assert twitch.finished_drops_to_save() is None


def test_failed_save_logs_only_after_releasing_the_save_lock(tmp_path):
    # A logging handler's lock may be held by the thread end() interrupted,
    # and end() then waits for the save lock: never log while holding it.
    twitch = _twitch()
    twitch._Twitch__record_finished_drops({"drop": time.time() + 3600})
    miner = _miner(tmp_path, twitch)
    miner.finished_drops_save_lock = threading.RLock()
    blocker = tmp_path / "blocked"
    blocker.write_text("")
    miner.finished_drops_state_path = str(blocker / "finished_drops.json")
    held_while_logging = []

    class Probe(logging.Handler):
        def emit(self, record):
            # Another thread can take the RLock only if this one doesn't own it.
            taken = []

            def try_lock():
                lock = miner.finished_drops_save_lock
                if lock.acquire(blocking=False):
                    lock.release()
                    taken.append(True)
                else:
                    taken.append(False)

            other = threading.Thread(target=try_lock)
            other.start()
            other.join(timeout=5)
            held_while_logging.append(taken != [True])

    probe = Probe(level=logging.WARNING)
    root = logging.getLogger()
    root.addHandler(probe)
    try:
        miner.save_finished_drops()
    finally:
        root.removeHandler(probe)

    assert held_while_logging == [False]


def test_report_state_is_held_until_migrated_rows_are_saved(tmp_path):
    # The daily-report write leaves out captured rows past 7 days, which may
    # be the only copy until the finished Drops state is first saved.
    twitch = _twitch()
    twitch._Twitch__record_finished_drops({"migrated": time.time() + 3600})
    miner = _miner(tmp_path, twitch)
    target = miner.finished_drops_state_path
    blocker = tmp_path / "blocked"
    blocker.write_text("")
    miner.finished_drops_state_path = str(blocker / "finished_drops.json")
    miner.finished_drops_migration_unsaved = True
    miner.daily_report_lock = threading.RLock()
    miner.daily_report_state_path = str(tmp_path / "daily_report.json")
    miner.daily_report_save_failing = False
    miner.daily_report_state_dirty = False
    miner.daily_report_date = None
    miner.daily_report_streamers = {}
    miner.daily_report_drop_progress = {}
    miner.daily_report_drop_progress_latest = {}
    miner.daily_report_retired_streamers = {}
    save_state = miner._TwitchChannelPointsMiner__save_daily_report_state

    with patch(
        "TwitchChannelPointsMiner.TwitchChannelPointsMiner._save_daily_report_state",
        return_value=True,
    ) as report_write:
        save_state()
        assert not report_write.called
        assert miner.daily_report_state_dirty is True

        miner.finished_drops_state_path = target
        save_state()

    assert report_write.called
    assert load_finished_drops(target).keys() == {"migrated"}
    assert miner.finished_drops_migration_unsaved is False


def test_save_interrupted_by_a_newer_save_is_written_again(tmp_path):
    # A signal handler's save runs inside the main loop's: the interrupted
    # save finishes last with its older snapshot, which must not stay.
    twitch = _twitch()
    expires = time.time() + 3600
    twitch._Twitch__record_finished_drops({"first": expires})
    miner = _miner(tmp_path, twitch)
    miner.finished_drops_save_lock = threading.RLock()
    real_save = save_finished_drops
    calls = []

    def save(path, entries, warn=True, errors=None, evidence=None, repeats=None):
        calls.append(set(entries))
        if len(calls) == 1:
            twitch._Twitch__record_finished_drops({"second": expires})
            miner.save_finished_drops()
        return real_save(
            path, entries, warn=warn, errors=errors, evidence=evidence, repeats=repeats
        )

    with patch(
        "TwitchChannelPointsMiner.TwitchChannelPointsMiner.save_finished_drops", save
    ):
        miner.save_finished_drops()

    assert load_finished_drops(miner.finished_drops_state_path) == {
        "first": expires,
        "second": expires,
    }
    assert twitch.finished_drops_to_save() is None


def test_concurrent_saves_never_leave_an_older_snapshot(tmp_path):
    twitch = _twitch()
    expires = time.time() + 3600
    miner = _miner(tmp_path, twitch)
    miner.finished_drops_save_lock = threading.RLock()
    real_save = save_finished_drops
    first_writing = threading.Event()
    release_first = threading.Event()

    def save(path, entries, warn=True, errors=None, evidence=None, repeats=None):
        if set(entries) == {"first"} and not first_writing.is_set():
            first_writing.set()
            release_first.wait(timeout=5)
        return real_save(
            path, entries, warn=warn, errors=errors, evidence=evidence, repeats=repeats
        )

    twitch._Twitch__record_finished_drops({"first": expires})
    with patch(
        "TwitchChannelPointsMiner.TwitchChannelPointsMiner.save_finished_drops", save
    ):
        stalled = threading.Thread(target=miner.save_finished_drops, daemon=True)
        stalled.start()
        assert first_writing.wait(timeout=5)
        twitch._Twitch__record_finished_drops({"second": expires})
        other = threading.Thread(target=miner.save_finished_drops, daemon=True)
        other.start()
        release_first.set()
        stalled.join(timeout=5)
        other.join(timeout=5)

    assert load_finished_drops(miner.finished_drops_state_path) == {
        "first": expires,
        "second": expires,
    }


def test_restart_saves_claims_finished_while_it_waited_for_them(tmp_path):
    from TwitchChannelPointsMiner import runner

    twitch = _twitch()
    expires = time.time() + 3600
    miner = _miner(tmp_path, twitch)
    miner.save_finished_drops()

    def join_drop_claim_workers(timeout):
        # Twitch accepts a claim while the restart waits for it.
        twitch._Twitch__record_finished_drops({"late": expires})
        return []

    twitch_stub = SimpleNamespace(join_drop_claim_workers=join_drop_claim_workers)
    miner.twitch = twitch_stub
    runner._stop_drop_claims_before_restart(miner)
    miner.twitch = twitch
    runner._save_finished_drops_before_restart(miner)

    assert load_finished_drops(miner.finished_drops_state_path) == {"late": expires}


def _saving_miner(tmp_path, twitch):
    miner = _miner(tmp_path, twitch)
    miner.finished_drops_save_lock = threading.RLock()
    miner.finished_drops_saver = None
    miner.finished_drops_saver_lock = threading.RLock()
    miner.finished_drops_wake = threading.Event()
    miner.finished_drops_saver_stopped = False
    twitch.finished_drops_listener = miner._finished_drops_changed
    return miner


def test_finished_drop_is_saved_without_waiting_for_the_main_loop(tmp_path):
    # A crash or a restart before the main loop's next pass must not lose it.
    twitch = _twitch()
    miner = _saving_miner(tmp_path, twitch)
    expires = time.time() + 3600
    saved = threading.Event()
    real_saved = Twitch.finished_drops_saved

    def mark_saved(self, version):
        real_saved(self, version)
        saved.set()

    with patch.object(Twitch, "finished_drops_saved", mark_saved):
        twitch._Twitch__mark_drop_accepted(
            SimpleNamespace(id="drop-1", end_at=None, name="Reward")
        )
        assert saved.wait(timeout=5)

    assert set(load_finished_drops(miner.finished_drops_state_path)) == {"drop-1"}
    miner._TwitchChannelPointsMiner__stop_finished_drops_saver()


def test_record_change_never_waits_for_a_save_in_progress(tmp_path):
    # The listener runs with the inventory or claim lock possibly held.
    twitch = _twitch()
    miner = _saving_miner(tmp_path, twitch)
    with miner.finished_drops_save_lock:
        recorder = threading.Thread(
            target=twitch._Twitch__record_finished_drops,
            args=({"drop": time.time() + 3600},),
            daemon=True,
        )
        recorder.start()
        recorder.join(timeout=5)
        assert not recorder.is_alive()
    miner._TwitchChannelPointsMiner__stop_finished_drops_saver()


def test_no_saver_starts_after_shutdown(tmp_path):
    twitch = _twitch()
    miner = _saving_miner(tmp_path, twitch)
    miner._TwitchChannelPointsMiner__stop_finished_drops_saver()

    twitch._Twitch__record_finished_drops({"drop": time.time() + 3600})

    assert miner.finished_drops_saver is None


def test_stopping_the_saver_never_takes_the_wake_events_lock(tmp_path):
    # Shutdown can run as a signal handler on a thread interrupted inside
    # the wake Event's set(), whose internal lock isn't reentrant.
    twitch = _twitch()
    miner = _saving_miner(tmp_path, twitch)
    wake = miner.finished_drops_wake
    finished = threading.Event()

    def interrupted_set():
        with wake._cond:
            # The handler's stop runs here, inside the Event's lock.
            miner._TwitchChannelPointsMiner__stop_finished_drops_saver()
        finished.set()

    worker = threading.Thread(target=interrupted_set, daemon=True)
    worker.start()

    assert finished.wait(timeout=5)
    assert miner.finished_drops_saver_stopped is True


def test_signal_save_during_a_record_update_does_not_deadlock_with_the_saver(
    tmp_path,
):
    # The main thread holds the record lock mid-update when end() runs as a
    # signal handler and saves, while the saver holds the save lock and
    # waits for that record lock.
    twitch = _twitch()
    twitch._Twitch__record_finished_drops({"drop": time.time() + 3600})
    miner = _saving_miner(tmp_path, twitch)
    record_lock = twitch._Twitch__finished_drop_record_lock()
    holding_record = threading.Event()
    saver_waiting = threading.Event()
    real_to_save = Twitch.finished_drops_to_save

    def to_save(self, now=None, **kwargs):
        if threading.current_thread() is saver:
            saver_waiting.set()
        return real_to_save(self, now, **kwargs)

    def interrupted_main():
        with record_lock:
            holding_record.set()
            assert saver_waiting.wait(timeout=5)
            # The signal handler's save.
            miner.save_finished_drops()

    with patch.object(Twitch, "finished_drops_to_save", to_save):
        main = threading.Thread(target=interrupted_main, daemon=True)
        main.start()
        assert holding_record.wait(timeout=5)
        saver = threading.Thread(target=miner.save_finished_drops, daemon=True)
        saver.start()
        main.join(timeout=5)
        assert not main.is_alive()
        saver.join(timeout=5)
        assert not saver.is_alive()

    assert set(load_finished_drops(miner.finished_drops_state_path)) == {"drop"}
    miner._TwitchChannelPointsMiner__stop_finished_drops_saver()


def test_record_is_safe_to_update_from_several_threads():
    twitch = _twitch()
    expires = time.time() + 3600
    threads = [
        threading.Thread(
            target=twitch._Twitch__record_finished_drops, args=({f"d{n}": expires},)
        )
        for n in range(20)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    entries, _version = twitch.finished_drops_to_save()
    assert set(entries) == {f"d{n}" for n in range(20)}


def _construct_miner(tmp_path, monkeypatch, logger_settings=None):
    import importlib
    import logging
    import signal
    import socket

    from TwitchChannelPointsMiner.logger import LoggerSettings

    monkeypatch.chdir(tmp_path)
    # The constructor waits until twitch.tv resolves; stay off the network.
    monkeypatch.setattr(socket, "gethostbyname", lambda host: "127.0.0.1")
    miner_module = importlib.import_module(
        "TwitchChannelPointsMiner.TwitchChannelPointsMiner"
    )
    root_logger = logging.getLogger()
    existing_handlers = set(root_logger.handlers)
    existing_level = root_logger.level
    signals = (signal.SIGINT, signal.SIGSEGV, signal.SIGTERM)
    existing_signal_handlers = {sign: signal.getsignal(sign) for sign in signals}
    original_logger_settings = Settings.logger
    try:
        # By default, the default logger settings: no daily report.
        miner = miner_module.TwitchChannelPointsMiner(
            "Someone",
            update_check=False,
            logger_settings=logger_settings or LoggerSettings(save=False),
        )
        miner.queue_listener.stop()
        for handler in miner.queue_listener.handlers:
            handler.close()
    finally:
        # The miner configures the root logger and installs signal handlers;
        # undo both so later tests see the defaults.
        for handler in set(root_logger.handlers) - existing_handlers:
            root_logger.removeHandler(handler)
            handler.close()
        root_logger.setLevel(existing_level)
        for sign, handler in existing_signal_handlers.items():
            signal.signal(sign, handler)
        Settings.logger = original_logger_settings
    return miner


def test_miner_restores_claimed_drops_without_the_daily_report(tmp_path, monkeypatch):
    from TwitchChannelPointsMiner.TwitchChannelPointsMiner import (
        _save_daily_report_state,
    )

    state = tmp_path / "logs" / ".state"
    expires = time.time() + 3600
    assert save_finished_drops(state / "finished_drops.someone.json", {"won": expires})
    # A report state left from when the daily report was on: its rows stay
    # out of a session that doesn't report.
    captured_row = {
        "x": round(time.time() * 1000),
        "drop_id": "reported",
        "status": "captured",
    }
    # Captured 10 days ago in a campaign still running: past the report's
    # 7 days, but the drop has not ended.
    old_row = {
        "x": round((time.time() - 10 * 24 * 60 * 60) * 1000),
        "drop_id": "long-ago",
        "status": "captured",
        "drop_end_at": time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 5 * 24 * 60 * 60)
        ),
    }
    assert _save_daily_report_state(
        state / "daily_report.someone.json",
        None,
        {},
        {},
        {"reported|row": captured_row, "long-ago|row": old_row},
    )

    miner = _construct_miner(tmp_path, monkeypatch)

    # The report's captured row still counts, and is moved to the new file.
    assert miner.twitch.restored_finished_drop_ids == frozenset(
        {"won", "reported", "long-ago"}
    )
    assert miner.twitch.drop_report_snapshot() == {}
    # Saved during startup, before run() rewrites the daily-report state
    # without the rows past its 7 days.
    assert set(load_finished_drops(miner.finished_drops_state_path)) == {
        "won",
        "reported",
        "long-ago",
    }
    assert not miner.twitch.accepted_drop_ids


def _deny_reading(monkeypatch, path):
    # A sharing violation or an antivirus lock on the state file only.
    import builtins

    import TwitchChannelPointsMiner.FinishedDropsState as state_module

    real_open = builtins.open
    target = os.path.realpath(path)

    def deny(file, mode="r", *args, **kwargs):
        if os.path.realpath(file) == target and "r" in mode:
            raise PermissionError(13, "Permission denied", target)
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(state_module, "open", deny, raising=False)
    return lambda: monkeypatch.delattr(state_module, "open")


def _drops_on_disk(path):
    # Read past _deny_reading, which patches only the state module's open.
    with open(path, "r", encoding="utf-8") as state_file:
        payload = json.load(state_file)
    assert payload["version"] == FINISHED_DROPS_STATE_VERSION
    return payload["drops"]


def test_unreadable_state_is_not_overwritten_until_it_reads(tmp_path, monkeypatch):
    path = tmp_path / "logs" / ".state" / "finished_drops.someone.json"
    expires = time.time() + 3600
    assert save_finished_drops(path, {"old": expires})
    allow_reading = _deny_reading(monkeypatch, path)

    miner = _construct_miner(tmp_path, monkeypatch)
    # Saved by this test, not by the saver thread.
    miner.twitch.finished_drops_listener = None
    assert miner.finished_drops_save_blocked is True
    miner.twitch._Twitch__record_finished_drops({"new": expires})
    miner.save_finished_drops()

    # Not replaced with only the new drop: the old one would be lost.
    assert _drops_on_disk(path) == {"old": expires}
    assert miner.twitch.finished_drops_to_save() is not None

    allow_reading()
    miner.save_finished_drops()

    assert miner.finished_drops_save_blocked is False
    assert load_finished_drops(path) == {"old": expires, "new": expires}
    assert miner.twitch.finished_drops_to_save() is None
    assert "old" in miner.twitch.restored_finished_drop_ids


def test_state_read_late_starts_the_claim_worker_once(tmp_path, monkeypatch):
    # Unreadable at startup, so startup restored no drops and did not start
    # the inventory claim worker; no channel is added and no category refresh
    # runs afterwards, so only the main loop's save can start it.
    import inspect
    import sys

    path = tmp_path / "logs" / ".state" / "finished_drops.someone.json"
    expires = time.time() + 3600
    assert save_finished_drops(path, {"old": expires})
    allow_reading = _deny_reading(monkeypatch, path)

    miner = _construct_miner(tmp_path, monkeypatch)
    miner.twitch.finished_drops_listener = None
    monkeypatch.setattr(Settings.streamer_settings, "claim_drops", True)
    # The main loop makes this check only while the miner runs.
    miner.running = True
    assert miner.sync_campaigns_thread is None
    started = []

    class RecordingThread:
        def __init__(self, target=None, args=(), **kwargs):
            self.target = target

        def start(self):
            started.append(self.target)

    miner_module = sys.modules["TwitchChannelPointsMiner.TwitchChannelPointsMiner"]
    monkeypatch.setattr(miner_module.threading, "Thread", RecordingThread)
    after_save = (
        miner._TwitchChannelPointsMiner__start_claim_worker_for_late_restored_drops
    )

    miner.save_finished_drops()
    after_save(True, ["finished-game"])
    assert started == []

    allow_reading()
    miner.save_finished_drops()
    after_save(True, ["finished-game"])
    assert started == [miner.twitch.sync_campaigns]

    miner.save_finished_drops()
    after_save(True, ["finished-game"])
    assert started == [miner.twitch.sync_campaigns]

    # The main loop makes that check right after its save.
    loop = inspect.getsource(TwitchChannelPointsMiner.run).split(
        "if self.__wait_for_next_pass():", 1
    )[1]
    saved = loop.index("self.save_finished_drops()")
    assert loop.index(
        "self.__start_claim_worker_for_late_restored_drops("
    ) == loop.index("self.", saved + 1)


def _late_restore_miner(tmp_path, monkeypatch):
    """A running miner whose finished-drops file couldn't be read at
    startup, and a function that lets it read and runs the main loop's save
    and claim worker check. Returns the miner, that function and the list
    of thread targets started."""
    import sys

    path = tmp_path / "logs" / ".state" / "finished_drops.someone.json"
    assert save_finished_drops(path, {"old": time.time() + 3600})
    allow_reading = _deny_reading(monkeypatch, path)
    miner = _construct_miner(tmp_path, monkeypatch)
    miner.twitch.finished_drops_listener = None
    monkeypatch.setattr(Settings.streamer_settings, "claim_drops", True)
    miner.running = True
    started = []

    class RecordingThread:
        def __init__(self, target=None, args=(), **kwargs):
            self.target = target

        def start(self):
            started.append(self.target)

    miner_module = sys.modules["TwitchChannelPointsMiner.TwitchChannelPointsMiner"]
    monkeypatch.setattr(miner_module.threading, "Thread", RecordingThread)

    def restore_late():
        allow_reading()
        miner.save_finished_drops()
        assert "old" in miner.twitch.restored_finished_drop_ids
        miner._TwitchChannelPointsMiner__start_claim_worker_for_late_restored_drops(
            True, ["finished-game"]
        )

    return miner, restore_late, started


def _tracked_channel(kind):
    # Not claiming drops itself, so nothing else would start the worker.
    return SimpleNamespace(
        username=f"{kind}-channel",
        from_category=True,
        from_wildcard_category=kind == "wildcard",
        from_badge_campaign=kind == "badge",
        from_followers=False,
        explicitly_configured=False,
        settings=SimpleNamespace(claim_drops=False),
    )


@pytest.mark.parametrize("kind", ["category", "wildcard"])
def test_state_read_late_leaves_the_claim_worker_to_discovered_channels(
    tmp_path, monkeypatch, kind
):
    # Discovery tracks a channel, so the restored drops didn't keep every
    # category out of it: they don't start the worker.
    miner, restore_late, started = _late_restore_miner(tmp_path, monkeypatch)
    miner.streamers[:] = [_tracked_channel(kind)]

    restore_late()
    assert started == []
    assert miner.sync_campaigns_thread is None

    # Once discovery tracks none, the next pass starts it.
    miner.streamers[:] = []
    miner._TwitchChannelPointsMiner__start_claim_worker_for_late_restored_drops(
        True, ["finished-game"]
    )
    assert started == [miner.twitch.sync_campaigns]


def test_state_read_late_starts_the_claim_worker_with_only_a_badge_channel(
    tmp_path, monkeypatch
):
    # A badge Drop channel carries from_category too, but isn't one category
    # discovery found.
    miner, restore_late, started = _late_restore_miner(tmp_path, monkeypatch)
    miner.streamers[:] = [_tracked_channel("badge")]

    restore_late()
    assert started == [miner.twitch.sync_campaigns]


@pytest.mark.parametrize("stopped", ["workers_stopping", "not_running"])
def test_state_read_late_starts_no_claim_worker_once_stopping(
    tmp_path, monkeypatch, stopped
):
    miner, restore_late, started = _late_restore_miner(tmp_path, monkeypatch)
    if stopped == "workers_stopping":
        miner.workers_stopping.set()
    else:
        miner.running = False

    restore_late()
    assert started == []
    assert miner.sync_campaigns_thread is None


def test_state_read_late_checks_channels_again_under_the_reload_lock(
    tmp_path, monkeypatch
):
    # The config watcher's category refresh adds channels under the reload
    # lock: one it added while the main loop waited for that lock counts.
    miner, restore_late, started = _late_restore_miner(tmp_path, monkeypatch)
    real_lock = miner.config_reload_lock

    class AddsWhileWaited:
        def __enter__(self):
            real_lock.acquire()
            miner.streamers[:] = [_tracked_channel("category")]

        def __exit__(self, *exc):
            real_lock.release()

    miner.config_reload_lock = AddsWhileWaited()
    restore_late()
    assert started == []
    assert miner.sync_campaigns_thread is None


def test_state_read_late_starts_no_claim_worker_with_categories_off(
    tmp_path, monkeypatch
):
    # The main loop passes the configured categories; the Categories switch
    # decides whether they count.
    miner, restore_late, started = _late_restore_miner(tmp_path, monkeypatch)
    miner.categories_enabled = False

    restore_late()
    assert started == []
    assert miner.sync_campaigns_thread is None


def test_state_read_late_reads_the_categories_switch_under_the_reload_lock(
    tmp_path, monkeypatch
):
    # A reload that turned Categories off while the main loop waited for the
    # lock: the check under the lock sees the switch it left.
    miner, restore_late, started = _late_restore_miner(tmp_path, monkeypatch)
    real_lock = miner.config_reload_lock

    class TurnsCategoriesOffWhileWaited:
        def __enter__(self):
            real_lock.acquire()
            miner.categories_enabled = False

        def __exit__(self, *exc):
            real_lock.release()

    miner.config_reload_lock = TurnsCategoriesOffWhileWaited()
    restore_late()
    assert started == []
    assert miner.sync_campaigns_thread is None


def test_main_loop_passes_the_configured_categories_to_the_late_start():
    # Not the categories read before the pass: the late start reads the
    # Categories switch itself, under the reload lock.
    import inspect
    import re

    source = inspect.getsource(TwitchChannelPointsMiner.run)
    assert re.search(
        r"self\.__start_claim_worker_for_late_restored_drops\(\s*"
        r"category_drops_enabled,\s*configured_categories\s*\)",
        source,
    )


def test_shutdown_sets_stopping_only_after_a_late_start_under_the_lock(
    tmp_path, monkeypatch
):
    # Shutdown begins while the late start has passed its check under the
    # reload lock and is starting the worker. Shutdown sets workers_stopping
    # under that lock, so it waits for the start and then sees the worker,
    # rather than setting the flag in between and missing it.
    import sys

    # _late_restore_miner replaces threading.Thread with a recorder.
    real_thread = threading.Thread
    miner, restore_late, started = _late_restore_miner(tmp_path, monkeypatch)
    monkeypatch.setattr(
        TwitchChannelPointsMiner,
        "_TwitchChannelPointsMiner__stop_workers_now",
        lambda self: None,
    )
    real_lock = miner.config_reload_lock
    shutdown_progressed = threading.Event()
    seen_when_stopping = []

    class RecordingEvent(threading.Event):
        def set(self):
            seen_when_stopping.append(list(started))
            super().set()
            shutdown_progressed.set()

    class SignalsShutdownWaiting:
        def __enter__(self):
            if threading.current_thread() is shutdown:
                shutdown_progressed.set()
            real_lock.acquire()

        def __exit__(self, *exc):
            real_lock.release()

    miner.workers_stopping = RecordingEvent()
    miner.config_reload_lock = SignalsShutdownWaiting()
    shutdown = real_thread(
        target=miner._TwitchChannelPointsMiner__stop_workers, daemon=True
    )
    miner_module = sys.modules["TwitchChannelPointsMiner.TwitchChannelPointsMiner"]
    recording_thread = miner_module.threading.Thread

    class StartsShutdownMidStart(recording_thread):
        def start(self):
            # Between the check and Thread.start(): shutdown either waits
            # for the lock or sets the flag now.
            shutdown.start()
            assert shutdown_progressed.wait(timeout=5)
            super().start()

    monkeypatch.setattr(miner_module.threading, "Thread", StartsShutdownMidStart)
    restore_late()
    shutdown.join(timeout=5)

    assert not shutdown.is_alive()
    assert started == [miner.twitch.sync_campaigns]
    assert seen_when_stopping == [[miner.twitch.sync_campaigns]]


def test_discovery_channels_tracked_reads_a_snapshot_of_the_streamers(
    tmp_path, monkeypatch
):
    # The streamer list (a CopyOnWriteList, as in production) changes while
    # it is read: a reload retires the channels after the first was looked
    # at. The check reads the version it started with, so the category
    # channel still counts.
    import sys

    from TwitchChannelPointsMiner.classes.CopyOnWriteList import CopyOnWriteList

    miner = _construct_miner(tmp_path, monkeypatch)
    category_channel = _tracked_channel("category")
    miner.streamers = CopyOnWriteList([_tracked_channel("badge"), category_channel])
    miner_module = sys.modules["TwitchChannelPointsMiner.TwitchChannelPointsMiner"]
    real_discovery_sources = miner_module.discovery_sources

    def retires_while_read(streamer):
        miner.streamers[:] = []
        return real_discovery_sources(streamer)

    monkeypatch.setattr(miner_module, "discovery_sources", retires_while_read)
    assert miner._TwitchChannelPointsMiner__discovery_channels_tracked() is True


def test_blocked_save_warns_once_and_keeps_migrated_rows_unsaved(
    tmp_path, monkeypatch, caplog
):
    twitch = _twitch()
    expires = time.time() + 3600
    miner = _miner(tmp_path, twitch)
    path = miner.finished_drops_state_path
    assert save_finished_drops(path, {"old": expires})
    twitch._Twitch__record_finished_drops({"migrated": expires})
    miner.finished_drops_save_blocked = True
    miner.finished_drops_migration_unsaved = True
    allow_reading = _deny_reading(monkeypatch, path)

    with caplog.at_level("WARNING"):
        miner.save_finished_drops()
        miner.save_finished_drops()

    warnings = [
        record
        for record in caplog.records
        if "Unable to read the finished Drops state" in record.getMessage()
    ]
    assert len(warnings) == 1
    assert miner.finished_drops_migration_unsaved is True
    assert _drops_on_disk(path) == {"old": expires}

    allow_reading()
    miner.save_finished_drops()

    assert miner.finished_drops_migration_unsaved is False
    assert miner.finished_drops_save_failing is False
    assert load_finished_drops(path) == {"old": expires, "migrated": expires}


def test_corrupt_state_is_moved_aside_and_a_fresh_file_saved(tmp_path, monkeypatch):
    path = tmp_path / "logs" / ".state" / "finished_drops.someone.json"
    path.parent.mkdir(parents=True)
    path.write_text("{not json", encoding="utf-8")

    miner = _construct_miner(tmp_path, monkeypatch)
    miner.twitch.finished_drops_listener = None
    assert miner.finished_drops_save_blocked is False
    expires = time.time() + 3600
    miner.twitch._Twitch__record_finished_drops({"new": expires})
    miner.save_finished_drops()

    assert load_finished_drops(path) == {"new": expires}
    aside = path.with_name(path.name + ".corrupt")
    assert aside.read_text(encoding="utf-8") == "{not json"


def test_expired_entries_on_load_are_rewritten_without_them(tmp_path):
    now = time.time()
    path = tmp_path / "finished_drops.someone.json"
    assert save_finished_drops(path, {"kept": now + 3600, "gone": now - 1})
    loaded = read_finished_drops(path, now=now)
    assert loaded.stale is True
    twitch = _twitch()
    twitch.restore_finished_drops(loaded.drops, changed=loaded.stale)
    miner = _miner(tmp_path, twitch)
    miner.finished_drops_state_path = path

    miner.save_finished_drops()

    payload = json.loads(path.read_text(encoding="utf-8"))
    assert set(payload["drops"]) == {"kept"}


def test_unchanged_unknown_end_drop_is_not_saved_again(monkeypatch):
    # A light pass stamps a cache-only drop a year from now every 20-60 s.
    import TwitchChannelPointsMiner.classes.Twitch as twitch_module

    clock = [time.time()]
    monkeypatch.setattr(twitch_module.time, "time", lambda: clock[0])
    twitch = _twitch()
    woken = []
    twitch.finished_drops_listener = lambda: woken.append(True)

    def record():
        twitch._Twitch__record_finished_drops(
            {"cache-only": Twitch._Twitch__finished_drop_expiry(None)}
        )

    record()
    _entries, version = twitch.finished_drops_to_save()
    twitch.finished_drops_saved(version)
    assert len(woken) == 1

    clock[0] += 30
    record()
    assert twitch.finished_drops_to_save() is None
    assert len(woken) == 1

    clock[0] += FINISHED_DROP_EXPIRY_MIN_EXTENSION_SECONDS + 60
    record()
    entries, _version = twitch.finished_drops_to_save()
    assert entries["cache-only"] == clock[0] + FINISHED_DROP_UNKNOWN_END_SECONDS
    assert len(woken) == 2


def test_unlocked_updates_are_folded_by_the_next_locked_change(tmp_path, monkeypatch):
    import TwitchChannelPointsMiner.classes.Twitch as twitch_module

    monkeypatch.setattr(twitch_module, "FINISHED_DROP_RECORD_LOCK_WAIT_SECONDS", 0.01)
    clock = [time.time()]
    monkeypatch.setattr(twitch_module.time, "time", lambda: clock[0])
    twitch = _twitch()
    twitch._Twitch__record_finished_drops({"soon": clock[0] + 60})
    holding = threading.Event()
    release = threading.Event()

    def interrupted():
        with twitch._Twitch__finished_drop_record_lock():
            holding.set()
            release.wait(timeout=5)

    holder = threading.Thread(target=interrupted, daemon=True)
    holder.start()
    try:
        assert holding.wait(timeout=5)
        twitch._Twitch__record_finished_drops({"unlocked": clock[0] + 3600})
    finally:
        release.set()
        holder.join(timeout=5)
    assert not holder.is_alive()
    assert len(twitch.finished_drop_unlocked_updates) == 1
    _entries, version = twitch.finished_drops_to_save()
    twitch.finished_drops_saved(version)

    clock[0] += 120
    twitch._Twitch__record_finished_drops({"locked": clock[0] + 3600})

    assert twitch.finished_drop_unlocked_updates == []
    record, _version = twitch.finished_drop_state
    # Folded in, and the expired one pruned.
    assert set(record) == {"unlocked", "locked"}
    miner = _miner(tmp_path, twitch)
    miner.save_finished_drops()
    assert set(load_finished_drops(miner.finished_drops_state_path)) == {
        "unlocked",
        "locked",
    }
    assert twitch.finished_drops_to_save() is None


def test_fold_alone_makes_a_new_version_to_save(monkeypatch):
    # A fold with nothing new of its own still clears the unlocked updates,
    # and a later unlocked update never looks already saved.
    import TwitchChannelPointsMiner.classes.Twitch as twitch_module

    monkeypatch.setattr(twitch_module, "FINISHED_DROP_RECORD_LOCK_WAIT_SECONDS", 0.01)
    twitch = _twitch()
    expires = time.time() + 3600
    lock = twitch._Twitch__finished_drop_record_lock()
    blocked = threading.Event()
    done = threading.Event()

    def holder():
        with lock:
            blocked.set()
            done.wait(timeout=5)

    def unlocked(entries):
        thread = threading.Thread(target=holder, daemon=True)
        thread.start()
        try:
            assert blocked.wait(timeout=5)
            twitch._Twitch__record_finished_drops(entries)
        finally:
            done.set()
            thread.join(timeout=5)
            blocked.clear()
            done.clear()

    unlocked({"a": expires})
    _entries, saved_version = twitch.finished_drops_to_save()
    twitch.finished_drops_saved(saved_version)
    # Folded with nothing new of its own.
    twitch.restore_finished_drops({})
    assert twitch.finished_drop_unlocked_updates == []
    # One new unlocked update, as many as were pending when it was saved.
    unlocked({"b": expires})
    entries, _version = twitch.finished_drops_to_save()
    assert set(entries) == {"a", "b"}


def test_expired_unlocked_updates_are_left_out_until_folded(tmp_path, monkeypatch):
    # Only the next change made with the lock folds the unlocked updates in
    # and prunes them; until then an expired one must not count as recorded.
    # A channel listing would otherwise extend it back for another year.
    import TwitchChannelPointsMiner.classes.Twitch as twitch_module

    clock = [time.time()]
    monkeypatch.setattr(twitch_module.time, "time", lambda: clock[0])
    twitch = _twitch()
    kept_until = clock[0] + 3600
    twitch.finished_drop_unlocked_updates = [
        {"expired": clock[0] + 60, "kept": kept_until}
    ]
    clock[0] += 120

    record, _version = twitch._Twitch__finished_drop_entries()
    assert record == {"kept": kept_until}
    entries, version = twitch.finished_drops_to_save()
    assert entries == {"kept": kept_until}
    # Two reads with the same version still agree.
    assert twitch.finished_drops_to_save() == (entries, version)

    twitch._Twitch__extend_finished_drops(
        [
            {
                "endAt": "2099-01-01T00:00:00Z",
                "timeBasedDrops": [{"id": "expired"}],
            }
        ]
    )
    assert twitch.finished_drops_to_save() == (entries, version)
    miner = _miner(tmp_path, twitch)
    miner.save_finished_drops()
    assert set(load_finished_drops(miner.finished_drops_state_path)) == {"kept"}


def test_expired_unlocked_updates_are_pruned_without_the_record_lock(
    tmp_path, monkeypatch
):
    # The record lock is held throughout, as by a thread end() interrupted:
    # every change is an unlocked update, and none is folded. The fully
    # expired ones go, from the same list; the live entries still reach a
    # save made without the lock.
    import TwitchChannelPointsMiner.classes.Twitch as twitch_module

    monkeypatch.setattr(twitch_module, "FINISHED_DROP_RECORD_LOCK_WAIT_SECONDS", 0.01)
    clock = [time.time()]
    monkeypatch.setattr(twitch_module.time, "time", lambda: clock[0])
    twitch = _twitch()
    expired = {"expired": clock[0] + 60}
    partly = {"partly-expired": clock[0] + 60, "partly-kept": clock[0] + 3600}
    live = {"live": clock[0] + 3600}
    updates = [expired, partly, live]
    twitch.finished_drop_unlocked_updates = updates
    clock[0] += 120
    new = {"new": clock[0] + 3600}
    miner = _miner(tmp_path, twitch)
    holding = threading.Event()
    release = threading.Event()

    def interrupted():
        with twitch._Twitch__finished_drop_record_lock():
            holding.set()
            release.wait(timeout=5)

    holder = threading.Thread(target=interrupted, daemon=True)
    holder.start()
    try:
        assert holding.wait(timeout=5)
        twitch._Twitch__record_finished_drops(new)
        # The same list, without the expired update only: a partly expired
        # one stays whole.
        assert twitch.finished_drop_unlocked_updates is updates
        assert updates == [partly, live, new]
        miner.save_finished_drops()
        assert load_finished_drops(miner.finished_drops_state_path) == {
            "partly-kept": partly["partly-kept"],
            "live": live["live"],
            "new": new["new"],
        }
        assert twitch.finished_drops_to_save() is None

        # Once they have all expired, the next unlocked change removes them,
        # one that adds nothing new too.
        clock[0] += 3600
        twitch._Twitch__record_finished_drops({"new": clock[0] - 1})
        assert updates == []
        later = {"later": clock[0] + 3600}
        twitch._Twitch__record_finished_drops(later)
        assert updates == [later]
        miner.save_finished_drops()
        assert load_finished_drops(miner.finished_drops_state_path) == later
    finally:
        release.set()
        holder.join(timeout=5)
    assert not holder.is_alive()


# Gist-match evidence (#479): a Drop campaign only the shared gist advertises
# has no Twitch drop IDs; its completion is matched by name and end.


def _iso(epoch):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def _evidence(end, item="Reward", campaign="Campaign", category="Example Game"):
    return (category, campaign, item, _iso(end))


def _evidence_row(entry):
    return dict(zip(("category", "campaign", "item_name", "drop_end_at"), entry))


def test_old_format_state_loads_unchanged_without_evidence(tmp_path, caplog):
    path = tmp_path / "finished_drops.someone.json"
    expires = time.time() + 3600
    content = json.dumps(
        {"version": FINISHED_DROPS_STATE_VERSION, "drops": {"drop": expires}}
    )
    path.write_text(content, encoding="utf-8")

    with caplog.at_level("WARNING"):
        loaded = read_finished_drops(path)

    assert loaded.drops == {"drop": expires}
    assert loaded.evidence == ()
    assert loaded.stale is False
    assert loaded.writable is True
    assert loaded.warning is None
    assert not caplog.records
    assert path.read_text(encoding="utf-8") == content
    assert not (tmp_path / "finished_drops.someone.json.corrupt").exists()


def test_state_without_evidence_is_written_in_the_old_format(tmp_path):
    path = tmp_path / "finished_drops.someone.json"
    expires = time.time() + 3600

    assert save_finished_drops(path, {"drop": expires}, evidence=())

    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload == {
        "version": FINISHED_DROPS_STATE_VERSION,
        "drops": {"drop": expires},
    }


def test_evidence_round_trips_and_an_older_reader_keeps_its_drops(tmp_path):
    path = tmp_path / "finished_drops.someone.json"
    now = time.time()
    expires = now + 3600
    entries = (_evidence(now + 86400), _evidence(now + 2 * 86400, item="Other"))

    assert save_finished_drops(path, {"drop": expires}, evidence=entries)

    loaded = read_finished_drops(path)
    assert loaded.drops == {"drop": expires}
    assert loaded.evidence == tuple(sorted(entries))
    assert loaded.stale is False
    payload = json.loads(path.read_text(encoding="utf-8"))
    # Still version 1, with drops as before: an older miner reads only those.
    assert payload["version"] == FINISHED_DROPS_STATE_VERSION == 1
    assert payload["drops"] == {"drop": expires}
    assert payload["evidence"] == [_evidence_row(entry) for entry in sorted(entries)]


def test_malformed_evidence_is_dropped_without_losing_drops(tmp_path, caplog):
    path = tmp_path / "finished_drops.someone.json"
    now = time.time()
    expires = now + 3600
    good = _evidence(now + 86400)
    for evidence, kept in (
        ("not a list", ()),
        ({"category": "x"}, ()),
        (
            [
                _evidence_row(good),
                "not a dict",
                {"category": "Example Game", "campaign": "Campaign"},
                dict(_evidence_row(good), item_name=""),
                dict(_evidence_row(good), item_name=7),
                dict(_evidence_row(good), drop_end_at="tomorrow"),
                dict(_evidence_row(good), drop_end_at=None),
            ],
            (good,),
        ),
    ):
        content = json.dumps(
            {
                "version": FINISHED_DROPS_STATE_VERSION,
                "drops": {"drop": expires},
                "evidence": evidence,
            }
        )
        path.write_text(content, encoding="utf-8")
        with caplog.at_level("WARNING"):
            loaded = read_finished_drops(path)

        assert loaded.drops == {"drop": expires}
        assert loaded.evidence == kept
        # Rewritten without them by the next save.
        assert loaded.stale is True
        assert loaded.warning is None
        assert path.read_text(encoding="utf-8") == content
        assert not (tmp_path / "finished_drops.someone.json.corrupt").exists()
    assert not caplog.records


def test_extra_fields_on_an_evidence_entry_are_ignored(tmp_path):
    path = tmp_path / "finished_drops.someone.json"
    good = _evidence(time.time() + 86400)
    path.write_text(
        json.dumps(
            {
                "version": FINISHED_DROPS_STATE_VERSION,
                "drops": {},
                "evidence": [dict(_evidence_row(good), later="field")],
            }
        ),
        encoding="utf-8",
    )

    loaded = read_finished_drops(path)

    assert loaded.evidence == (good,)
    assert loaded.stale is False


def test_expired_and_repeated_evidence_is_pruned_on_load_and_save(tmp_path):
    from TwitchChannelPointsMiner.FinishedDropsState import (
        FINISHED_DROPS_EVIDENCE_GRACE_SECONDS,
    )

    path = tmp_path / "finished_drops.someone.json"
    now = time.time()
    live = _evidence(now + 3600)
    # Ended, but within the grace: a gist campaign could still match it.
    graced = _evidence(now - FINISHED_DROPS_EVIDENCE_GRACE_SECONDS / 2, item="Late")
    expired = _evidence(now - FINISHED_DROPS_EVIDENCE_GRACE_SECONDS - 60, item="Gone")

    # On save: the expired one is not written, a repeat only once.
    assert save_finished_drops(path, {}, evidence=[live, graced, expired, live])
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["evidence"] == [_evidence_row(e) for e in sorted([live, graced])]

    # On load: written by a miner whose clock was earlier, or repeated.
    path.write_text(
        json.dumps(
            {
                "version": FINISHED_DROPS_STATE_VERSION,
                "drops": {},
                "evidence": [_evidence_row(e) for e in (live, expired, live)],
            }
        ),
        encoding="utf-8",
    )
    loaded = read_finished_drops(path, now=now)
    assert loaded.evidence == (live,)
    assert loaded.stale is True
    # With only the expired entry left, the key goes too.
    assert save_finished_drops(path, {}, evidence=[expired])
    assert "evidence" not in json.loads(path.read_text(encoding="utf-8"))


def test_evidence_is_capped_to_the_latest_ending(tmp_path, monkeypatch):
    import TwitchChannelPointsMiner.FinishedDropsState as state_module

    monkeypatch.setattr(state_module, "FINISHED_DROPS_EVIDENCE_LIMIT", 2)
    path = tmp_path / "finished_drops.someone.json"
    now = time.time()
    entries = [_evidence(now + n * 3600, item=f"Reward {n}") for n in (1, 2, 3)]

    assert save_finished_drops(path, {}, evidence=entries)

    assert read_finished_drops(path).evidence == tuple(sorted(entries[1:]))


def _report_twitch():
    twitch = _twitch()
    twitch.analytics_mutex = threading.RLock()
    twitch.drop_report_state = {}
    twitch.track_drop_item_art = False
    return twitch


def _capture(twitch, drop_id, end, item="Reward", campaign="Campaign"):
    # Stored the way an accepted claim stores its report row.
    from datetime import datetime, timezone

    drop = SimpleNamespace(
        id=drop_id,
        name=item,
        benefit=item,
        current_minutes_watched=60,
        minutes_required=60,
        percentage_progress=100,
        end_at=datetime.fromtimestamp(int(end), timezone.utc),
        item_art_url=None,
        is_claimed=True,
        drop_instance_id=None,
    )
    twitch._Twitch__save_drop_claim_analytics(
        drop,
        SimpleNamespace(name=campaign, game={"displayName": "Example Game"}),
        streamer_username="someone",
    )


def _gist_campaign_is_captured(twitch, end, item="Reward", campaign="Campaign"):
    history = twitch._Twitch__captured_drop_history()
    return twitch._Twitch__fallback_reward_was_captured(
        item, {"name": campaign, "ends_at": _iso(end)}, "Example Game", history
    )


def test_gist_campaign_stays_captured_after_a_restart_without_analytics(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(Settings, "enable_analytics", False)
    end = time.time() + 5 * 86400
    first = _report_twitch()
    _capture(first, "drop-1", end)
    # This session matches it from memory.
    assert _gist_campaign_is_captured(first, end)
    first.sync_finished_drop_evidence()
    miner = _miner(tmp_path, first)
    miner.save_finished_drops()

    # A restart: Twitch no longer lists the campaign, and only the file knows.
    second = _report_twitch()
    assert not _gist_campaign_is_captured(second, end)
    loaded = read_finished_drops(miner.finished_drops_state_path)
    second.restore_finished_drops(
        loaded.drops, changed=loaded.stale, evidence=loaded.evidence
    )

    assert _gist_campaign_is_captured(second, end)
    # The same match the analytics file gives: not another end, reward or
    # campaign name.
    assert not _gist_campaign_is_captured(second, end + 3600)
    assert not _gist_campaign_is_captured(second, end, item="Other")
    assert not _gist_campaign_is_captured(second, end, campaign="Other")
    # Restored from the file: nothing new to save.
    assert second.finished_drops_to_save() is None


def test_evidence_holds_what_the_analytics_rows_hold():
    end = time.time() + 5 * 86400
    twitch = _report_twitch()
    _capture(twitch, "drop-1", end)
    twitch.sync_finished_drop_evidence()

    (row,) = twitch.drop_report_state.values()
    _entries, _version, evidence = twitch.finished_drops_to_save(with_evidence=True)
    assert evidence == (
        (row["category"], row["campaign"], row["item_name"], row["drop_end_at"]),
    )


def test_analytics_on_history_still_reads_only_the_analytics_file(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(Settings, "enable_analytics", True)
    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)
    end = time.time() + 5 * 86400
    twitch = _report_twitch()
    twitch.restore_finished_drops({}, evidence=[_evidence(end)])

    assert twitch._Twitch__captured_drop_history() == []


def test_awaiting_claim_repeat_and_endless_rows_are_not_saved_as_evidence():
    end = _iso(time.time() + 5 * 86400)
    twitch = _report_twitch()

    def row(drop_id, item, **extra):
        payload = {
            "status": "captured",
            "category": "Example Game",
            "campaign": "C",
            "drop_id": drop_id,
            "item_name": item,
            "drop_end_at": end,
        }
        payload.update(extra)
        return payload

    twitch.drop_report_state = {
        "awaiting": row("quest", "Awaiting", awaiting_claim=True),
        # The same drop under another category: it awaits its claim too.
        "awaiting-elsewhere": row("quest", "Awaiting", category="Other Game"),
        "repeat": row("group#2", "Repeat"),
        "endless": row("d", "Endless", drop_end_at=None),
        "progress": row("p", "Progress", status="in_progress"),
        "kept": row("k", "Kept"),
    }

    assert twitch.sync_finished_drop_evidence() is True

    _entries, _version, evidence = twitch.finished_drops_to_save(with_evidence=True)
    assert evidence == (("Example Game", "C", "Kept", end),)


def test_steady_state_evidence_sync_makes_no_new_version(tmp_path):
    end = time.time() + 5 * 86400
    twitch = _report_twitch()
    miner = _miner(tmp_path, twitch)
    _capture(twitch, "drop-1", end)

    assert twitch.sync_finished_drop_evidence() is True
    miner.save_finished_drops()
    assert twitch.finished_drops_to_save() is None
    saved_version = twitch.finished_drop_record_saved_version

    for _pass in range(3):
        assert twitch.sync_finished_drop_evidence() is False
    assert twitch.finished_drops_to_save() is None
    assert twitch.finished_drop_record_saved_version == saved_version

    # A newly captured drop does make one.
    _capture(twitch, "drop-2", end, item="Second")
    assert twitch.sync_finished_drop_evidence() is True
    _entries, _version, evidence = twitch.finished_drops_to_save(with_evidence=True)
    assert len(evidence) == 2


def _holding_the_record_lock(twitch):
    """Start a thread holding the record lock, as a thread end() interrupted
    would; returns the function that releases it."""
    lock = twitch._Twitch__finished_drop_record_lock()
    holding = threading.Event()
    release = threading.Event()

    def hold():
        with lock:
            holding.set()
            release.wait(timeout=10)

    holder = threading.Thread(target=hold, daemon=True)
    holder.start()
    assert holding.wait(timeout=5)

    def stop():
        release.set()
        holder.join(timeout=5)
        assert not holder.is_alive()

    return stop


def _short_record_lock_wait():
    return patch(
        "TwitchChannelPointsMiner.classes.Twitch."
        "FINISHED_DROP_RECORD_LOCK_WAIT_SECONDS",
        0.01,
    )


def test_evidence_added_without_the_record_lock_is_saved_and_folded_later(tmp_path):
    end = time.time() + 5 * 86400
    twitch = _report_twitch()
    miner = _miner(tmp_path, twitch)
    _capture(twitch, "drop-1", end)
    miner.save_finished_drops()
    path = miner.finished_drops_state_path
    assert read_finished_drops(path).evidence == ()
    release = _holding_the_record_lock(twitch)
    try:
        with _short_record_lock_wait():
            assert twitch.sync_finished_drop_evidence() is True
            # Already kept: nothing new, nothing appended again.
            assert twitch.sync_finished_drop_evidence() is False
        assert twitch.finished_drop_unlocked_evidence == [(_evidence(end),)]
        # The gist match reads it already, and a save made meanwhile (end()'s
        # own) writes it without the lock.
        assert _gist_campaign_is_captured(twitch, end)
        miner.save_finished_drops()
        assert read_finished_drops(path).evidence == (_evidence(end),)
        assert twitch.finished_drops_to_save() is None
    finally:
        release()

    # The next merge made with the lock folds it in, and the save after it
    # writes both.
    _capture(twitch, "drop-2", end, item="Second")
    assert twitch.sync_finished_drop_evidence() is True
    assert twitch.finished_drop_unlocked_evidence == []
    miner.save_finished_drops()
    assert set(read_finished_drops(path).evidence) == {
        _evidence(end),
        _evidence(end, item="Second"),
    }
    assert twitch.finished_drops_to_save() is None
    assert twitch.sync_finished_drop_evidence() is False
    assert twitch.finished_drops_to_save() is None


def test_a_fold_alone_is_saved_again_but_changes_no_evidence(tmp_path):
    end = time.time() + 5 * 86400
    twitch = _twitch()
    miner = _miner(tmp_path, twitch)
    release = _holding_the_record_lock(twitch)
    try:
        with _short_record_lock_wait():
            assert twitch._Twitch__add_finished_drop_evidence([_evidence(end)])
    finally:
        release()
    miner.save_finished_drops()
    assert twitch.finished_drops_to_save() is None

    # A restore folds it in: the token changes, the evidence doesn't.
    assert twitch.restore_finished_drops({})
    assert twitch.finished_drop_unlocked_evidence == []
    _entries, _token, evidence = twitch.finished_drops_to_save(with_evidence=True)
    assert evidence == (_evidence(end),)
    miner.save_finished_drops()
    assert twitch.finished_drops_to_save() is None
    assert read_finished_drops(miner.finished_drops_state_path).evidence == (
        _evidence(end),
    )


def test_fully_ended_unlocked_evidence_is_pruned_without_the_lock():
    from TwitchChannelPointsMiner.FinishedDropsState import (
        FINISHED_DROPS_EVIDENCE_GRACE_SECONDS,
    )

    clock = [time.time()]
    twitch = _twitch()
    end = clock[0] + 3600
    release = _holding_the_record_lock(twitch)
    try:
        with (
            _short_record_lock_wait(),
            patch(
                "TwitchChannelPointsMiner.classes.Twitch.time.time", lambda: clock[0]
            ),
            patch(
                "TwitchChannelPointsMiner.FinishedDropsState.time.time",
                lambda: clock[0],
            ),
        ):
            assert twitch._Twitch__add_finished_drop_evidence([_evidence(end)])
            clock[0] = end + FINISHED_DROPS_EVIDENCE_GRACE_SECONDS + 60
            later = _evidence(clock[0] + 3600, item="Later")
            assert twitch._Twitch__add_finished_drop_evidence([later])
            assert twitch.finished_drop_unlocked_evidence == [(later,)]
    finally:
        release()


def test_a_save_holding_an_older_token_leaves_newer_evidence_to_save():
    end = time.time() + 5 * 86400
    old = _evidence(end, item="Old")
    new = _evidence(end, item="New")
    unlocked = _evidence(end, item="Unlocked")
    twitch = _twitch()
    assert twitch._Twitch__add_finished_drop_evidence([old], wait=True)
    _entries, token, evidence = twitch.finished_drops_to_save(with_evidence=True)
    assert evidence == (old,)

    # Evidence added while a save writes what it read.
    assert twitch._Twitch__add_finished_drop_evidence([new], wait=True)
    twitch.finished_drops_saved(token)
    _entries, newer, evidence = twitch.finished_drops_to_save(with_evidence=True)
    assert newer != token
    assert evidence == tuple(sorted([old, new]))

    # The same with evidence added without the record lock.
    release = _holding_the_record_lock(twitch)
    try:
        with _short_record_lock_wait():
            assert twitch._Twitch__add_finished_drop_evidence([unlocked])
    finally:
        release()
    twitch.finished_drops_saved(newer)
    _entries, newest, evidence = twitch.finished_drops_to_save(with_evidence=True)
    assert newest != newer
    assert evidence == tuple(sorted([old, new, unlocked]))
    twitch.finished_drops_saved(newest)
    assert twitch.finished_drops_to_save() is None


def test_a_signal_save_anywhere_in_an_evidence_merge_keeps_what_it_published(
    tmp_path,
):
    # end() saves as a signal handler on the thread it interrupts, and the
    # process exits after it: whatever evidence the gist match reads when
    # that save runs must be in the file it writes, at every step of a merge.
    import sys

    end = time.time() + 5 * 86400
    old = _evidence(end, item="Old")
    new = _evidence(end, item="New")
    merge = Twitch._Twitch__merge_finished_drop_evidence.__code__

    class Exited(Exception):
        pass

    previous = sys.gettrace()
    point = 0
    while True:
        twitch = _twitch()
        assert twitch._Twitch__add_finished_drop_evidence([old], wait=True)
        miner = _miner(tmp_path / str(point), twitch)
        miner.save_finished_drops()
        assert twitch.finished_drops_to_save() is None
        lines = [0]
        checks = []

        def local(frame, event, arg):
            if event == "line":
                if lines[0] == point:
                    published = twitch._Twitch__finished_drop_evidence()
                    miner.save_finished_drops()
                    saved = read_finished_drops(miner.finished_drops_state_path)
                    checks.append((published, set(saved.evidence)))
                    raise Exited
                lines[0] += 1
            return local

        def tracer(frame, event, arg):
            return local if frame.f_code is merge else None

        sys.settrace(tracer)
        try:
            twitch._Twitch__add_finished_drop_evidence([new], wait=True)
        except Exited:
            pass
        finally:
            sys.settrace(previous)
        if not checks:
            break
        ((published, saved),) = checks
        assert published <= saved, f"line {point} of the merge"
        point += 1
    # Every line of the merge was interrupted once.
    assert point > 5
    # Uninterrupted, the merge's evidence is saved.
    miner.save_finished_drops()
    assert set(read_finished_drops(miner.finished_drops_state_path).evidence) == {
        old,
        new,
    }


def test_miner_restart_restores_evidence_and_migrates_report_rows(
    tmp_path, monkeypatch
):
    from TwitchChannelPointsMiner.TwitchChannelPointsMiner import (
        _save_daily_report_state,
    )

    state = tmp_path / "logs" / ".state"
    end = time.time() + 5 * 86400
    saved = _evidence(end, item="Saved")
    assert save_finished_drops(
        state / "finished_drops.someone.json", {}, evidence=[saved]
    )
    # A daily-report state from an earlier version: its captured row's
    # evidence moves to the finished Drops state with its ID.
    reported = {
        "x": round(time.time() * 1000),
        "drop_id": "reported",
        "status": "captured",
        "category": "Example Game",
        "campaign": "Campaign",
        "item_name": "Reported",
        "drop_end_at": _iso(end),
    }
    assert _save_daily_report_state(
        state / "daily_report.someone.json", None, {}, {}, {"reported|row": reported}
    )

    miner = _construct_miner(tmp_path, monkeypatch)
    monkeypatch.setattr(Settings, "enable_analytics", False)

    assert _gist_campaign_is_captured(miner.twitch, end, item="Saved")
    assert _gist_campaign_is_captured(miner.twitch, end, item="Reported")
    loaded = read_finished_drops(miner.finished_drops_state_path)
    assert set(loaded.evidence) == {saved, _evidence(end, item="Reported")}
    assert set(loaded.drops) == {"reported"}


def test_blocked_save_restores_the_files_evidence_once_it_reads(tmp_path, monkeypatch):
    path = tmp_path / "logs" / ".state" / "finished_drops.someone.json"
    end = time.time() + 5 * 86400
    old = _evidence(end, item="Old")
    assert save_finished_drops(path, {"old": end}, evidence=[old])
    allow_reading = _deny_reading(monkeypatch, path)

    miner = _construct_miner(tmp_path, monkeypatch)
    miner.twitch.finished_drops_listener = None
    assert miner.finished_drops_save_blocked is True
    _capture(miner.twitch, "new", end, item="New")
    miner.twitch.sync_finished_drop_evidence()
    miner.save_finished_drops()

    allow_reading()
    miner.save_finished_drops()

    loaded = read_finished_drops(path)
    assert set(loaded.evidence) == {old, _evidence(end, item="New")}
    # Its drop is kept too (the report row alone records no drop ID).
    assert set(loaded.drops) == {"old"}


# Saves never parse with strptime: end() saves as a signal handler, and the
# thread it interrupts may be inside strptime, holding its non-reentrant
# format cache lock.


@pytest.mark.parametrize(
    "value",
    [
        "2026-12-31T23:59:59Z",
        "2026-12-31T23:59:59.5Z",
        "2026-12-31T23:59:59.123456Z",
        "2026-12-31T23:59:59+00:00",
        "2026-12-31T23:59:59.25+00:00",
        "2026-1-2T3:4:5Z",
        "2026-12-31t23:59:59z",
        # Not Twitch's formats, or out of range: rejected by both.
        "2026-02-30T00:00:00Z",
        "2026-12-31T24:00:00Z",
        "2026-12-31T23:59:60Z",
        "2026-12-31T23:59:59.1234567Z",
        "2026-12-31T23:59:59+01:00",
        "2026-12-31T23:59:59",
        "2026-12-31 23:59:59Z",
        "26-12-31T23:59:59Z",
        " 2026-12-31T23:59:59Z",
        "2026-12-31T23:59:59Z ",
        "",
    ],
)
def test_evidence_end_reads_what_strptime_reads(value):
    from datetime import datetime, timezone

    from TwitchChannelPointsMiner.FinishedDropsState import _evidence_end

    expected = None
    for fmt in (
        "%Y-%m-%dT%H:%M:%S.%fZ",
        "%Y-%m-%dT%H:%M:%SZ",
        "%Y-%m-%dT%H:%M:%S.%f+00:00",
        "%Y-%m-%dT%H:%M:%S+00:00",
    ):
        try:
            parsed = datetime.strptime(value, fmt)
        except ValueError:
            continue
        expected = parsed.replace(tzinfo=timezone.utc).timestamp()
        break

    assert _evidence_end(value) == expected


def test_saves_with_evidence_never_call_strptime(tmp_path, monkeypatch):
    import _strptime

    end = time.time() + 5 * 86400
    old = _evidence(end, item="Old")
    new = _evidence(end, item="New")
    path = tmp_path / "logs" / ".state" / "finished_drops.someone.json"
    assert save_finished_drops(path, {"old": end}, evidence=[old])
    twitch = _twitch()
    twitch._Twitch__record_finished_drops({"new": end})
    twitch._Twitch__add_finished_drop_evidence([new])
    miner = _miner(tmp_path, twitch)
    miner.finished_drops_state_path = path
    # The file is read again first and its evidence merged (the restore).
    miner.finished_drops_save_blocked = True

    def forbidden(*args, **kwargs):
        raise AssertionError("strptime called on the save path")

    for name in ("_strptime", "_strptime_datetime", "_strptime_time"):
        monkeypatch.setattr(_strptime, name, forbidden, raising=False)

    _entries, _version, evidence = twitch.finished_drops_to_save(with_evidence=True)
    assert evidence == (new,)
    miner.save_finished_drops()
    loaded = read_finished_drops(path)

    assert set(loaded.drops) == {"old", "new"}
    assert set(loaded.evidence) == {old, new}


def test_a_save_doesnt_wait_for_the_strptime_lock(tmp_path):
    # What end() meets when it interrupts a strptime holding its cache lock:
    # the save must not need that lock. Held here, the save runs on another
    # thread, so a regression fails the test instead of hanging it.
    import _strptime

    end = time.time() + 5 * 86400
    twitch = _twitch()
    twitch._Twitch__record_finished_drops({"drop": end})
    twitch._Twitch__add_finished_drop_evidence([_evidence(end)])
    miner = _miner(tmp_path, twitch)
    path = miner.finished_drops_state_path
    assert save_finished_drops(path, {}, evidence=[_evidence(end, item="Old")])
    miner.finished_drops_save_blocked = True

    saver = threading.Thread(target=miner.save_finished_drops, daemon=True)
    with _strptime._cache_lock:
        saver.start()
        saver.join(timeout=10)
        saved = not saver.is_alive()
    saver.join(timeout=10)

    assert saved
    assert set(read_finished_drops(path).evidence) == {
        _evidence(end),
        _evidence(end, item="Old"),
    }


# A claim captured after the main loop's last sync: the worker that ran it
# takes its evidence before it ends, so the save made once shutdown or a
# restart waited for it holds that evidence.


def _twitch_module():
    import importlib

    return importlib.import_module("TwitchChannelPointsMiner.classes.Twitch")


def _restarted_gist_match(path, end, item="Reward"):
    second = _report_twitch()
    loaded = read_finished_drops(path)
    second.restore_finished_drops(
        loaded.drops, changed=loaded.stale, evidence=loaded.evidence
    )
    return _gist_campaign_is_captured(second, end, item=item)


def _shutdown_miner(tmp_path, twitch):
    miner = _miner(tmp_path, twitch)
    miner.streamers = []
    miner.running = True
    miner.ws_pool = None
    miner.minute_watcher_thread = None
    miner.sync_campaigns_thread = None
    miner.drop_badge_catalog_thread = None
    miner.drop_badge_catalog_stop_event = threading.Event()
    return miner


def test_a_claim_finished_during_shutdown_keeps_its_evidence(tmp_path, monkeypatch):
    monkeypatch.setattr(Settings, "enable_analytics", False)
    end = time.time() + 5 * 86400
    twitch = _report_twitch()
    twitch.running = True
    twitch.drop_claim_stop_event = threading.Event()
    miner = _shutdown_miner(tmp_path, twitch)
    # The main loop's last pass: nothing captured yet.
    miner.sync_finished_drop_evidence()
    miner.save_finished_drops()
    answering = threading.Event()

    def claim():
        answering.set()
        # Twitch accepts the claim once shutdown is waiting for it.
        assert twitch.drop_claim_stop_event.wait(5)
        _capture(twitch, "drop-1", end)

    real_sync = Twitch.sync_finished_drop_evidence
    syncs = []

    def sync(self, timeout=None):
        syncs.append((threading.current_thread() is claimer[0], timeout))
        return real_sync(self, timeout=timeout)

    claimer = []
    with (
        patch.object(
            TwitchChannelPointsMiner, "_TwitchChannelPointsMiner__stop_history_journal"
        ),
        patch.object(
            TwitchChannelPointsMiner,
            "_TwitchChannelPointsMiner__save_daily_report_state_safely",
        ),
        patch.object(Twitch, "sync_finished_drop_evidence", sync),
    ):
        assert twitch._Twitch__start_drop_claim_thread(claim, "Drop claim (PubSub)")
        claimer.extend(twitch.drop_claim_threads)
        assert answering.wait(5)
        # As end() runs it: no sync on the shutting-down thread.
        miner._TwitchChannelPointsMiner__stop_workers_now()

    assert twitch.drop_claim_threads == set()
    # Only the claim thread synced, with a bounded wait.
    assert syncs == [(True, _twitch_module().FINISHED_DROP_EVIDENCE_SYNC_WAIT_SECONDS)]
    assert _restarted_gist_match(miner.finished_drops_state_path, end)


def test_a_claim_finished_during_shutdown_keeps_its_evidence_without_the_record_lock(
    tmp_path, monkeypatch
):
    # end() interrupted the main thread holding the record lock, and holds it
    # until the process exits: the claim thread it waits for can't take it.
    monkeypatch.setattr(Settings, "enable_analytics", False)
    end = time.time() + 5 * 86400
    twitch = _report_twitch()
    twitch.running = True
    twitch.drop_claim_stop_event = threading.Event()
    miner = _shutdown_miner(tmp_path, twitch)
    miner.sync_finished_drop_evidence()
    miner.save_finished_drops()
    answering = threading.Event()

    def claim():
        answering.set()
        assert twitch.drop_claim_stop_event.wait(5)
        _capture(twitch, "drop-1", end)

    release = _holding_the_record_lock(twitch)
    try:
        with (
            _short_record_lock_wait(),
            patch.object(
                TwitchChannelPointsMiner,
                "_TwitchChannelPointsMiner__stop_history_journal",
            ),
            patch.object(
                TwitchChannelPointsMiner,
                "_TwitchChannelPointsMiner__save_daily_report_state_safely",
            ),
        ):
            assert twitch._Twitch__start_drop_claim_thread(claim, "Drop claim (PubSub)")
            assert answering.wait(5)
            miner._TwitchChannelPointsMiner__stop_workers_now()
        assert twitch.drop_claim_threads == set()
        # Read with the lock still held, as the restarted miner reads it.
        loaded = read_finished_drops(miner.finished_drops_state_path)
        assert loaded.evidence == (_evidence(end),)
        assert _restarted_gist_match(miner.finished_drops_state_path, end)
    finally:
        release()


def test_the_campaign_sync_thread_takes_its_last_passs_evidence(tmp_path, monkeypatch):
    monkeypatch.setattr(Settings, "enable_analytics", False)
    end = time.time() + 5 * 86400
    twitch = _report_twitch()
    miner = _miner(tmp_path, twitch)
    miner.save_finished_drops()

    def last_pass(self, streamers, chunk_size):
        # The inventory pass claims, then the loop sees the stop.
        _capture(self, "drop-1", end)

    monkeypatch.setattr(Twitch, "_Twitch__sync_campaigns_loop", last_pass)
    twitch.sync_campaigns([])
    # Shutdown's final save, after it joined the thread.
    miner.save_finished_drops()

    assert _restarted_gist_match(miner.finished_drops_state_path, end)


def test_the_campaign_sync_thread_takes_the_evidence_when_it_fails(monkeypatch):
    monkeypatch.setattr(Settings, "enable_analytics", False)
    end = time.time() + 5 * 86400
    twitch = _report_twitch()

    def failing_pass(self, streamers, chunk_size):
        _capture(self, "drop-1", end)
        raise RuntimeError("boom")

    monkeypatch.setattr(Twitch, "_Twitch__sync_campaigns_loop", failing_pass)
    with pytest.raises(RuntimeError):
        twitch.sync_campaigns([])

    assert twitch.finished_drops_to_save(with_evidence=True)[2] == (_evidence(end),)


def test_the_quest_claim_thread_takes_its_claims_evidence_before_it_ends(
    monkeypatch,
):
    monkeypatch.setattr(Settings, "enable_analytics", False)
    end = time.time() + 5 * 86400
    twitch = _report_twitch()
    # Shutting down: the pass asked for is its last.
    twitch.running = False
    twitch.watch_reward_claim_requested = True
    twitch.watch_reward_claim_thread = threading.current_thread()
    synced_while_listed = []

    def claim_pass(self):
        _capture(self, "drop-1", end)

    real_sync = Twitch.sync_finished_drop_evidence

    def sync(self, timeout=None):
        # Shutdown joins the thread it finds listed: still listed here.
        synced_while_listed.append(self.watch_reward_claim_thread is not None)
        return real_sync(self, timeout=timeout)

    monkeypatch.setattr(
        Twitch, "_Twitch__claim_waiting_watch_rewards_by_deadline", claim_pass
    )
    monkeypatch.setattr(Twitch, "sync_finished_drop_evidence", sync)
    twitch._Twitch__claim_stored_watch_reward_drops()

    assert twitch.watch_reward_claim_thread is None
    assert synced_while_listed == [True]
    assert twitch.finished_drops_to_save(with_evidence=True)[2] == (_evidence(end),)


def test_the_quest_claim_thread_takes_its_claims_evidence_when_its_pass_fails(
    tmp_path, monkeypatch
):
    # A pass that captures a drop and then raises: the thread ends on the
    # error, its put back clears it, and shutdown's final save comes with no
    # other sync (analytics and the daily report off).
    monkeypatch.setattr(Settings, "enable_analytics", False)
    end = time.time() + 5 * 86400
    twitch = _report_twitch()
    miner = _miner(tmp_path, twitch)
    # The main loop's last sync and save: nothing captured yet.
    miner.sync_finished_drop_evidence()
    miner.save_finished_drops()
    assert not _restarted_gist_match(miner.finished_drops_state_path, end)
    twitch.running = False
    twitch.watch_reward_claim_requested = True
    twitch.watch_reward_claim_thread = threading.current_thread()
    synced_while_listed = []

    def failing_pass(self):
        _capture(self, "drop-1", end)
        # The real capture path stored the row, and nothing has taken its
        # evidence yet: as it stands, the final save has nothing new.
        assert [
            row.get("drop_id")
            for row in self.drop_report_state.values()
            if row.get("status") == "captured"
        ] == ["drop-1"]
        assert self.finished_drops_to_save(with_evidence=True) is None
        raise RuntimeError("boom")

    real_sync = Twitch.sync_finished_drop_evidence

    def sync(self, timeout=None):
        # Before the put back clears the thread shutdown joins.
        synced_while_listed.append(self.watch_reward_claim_thread is not None)
        return real_sync(self, timeout=timeout)

    monkeypatch.setattr(
        Twitch, "_Twitch__claim_waiting_watch_rewards_by_deadline", failing_pass
    )
    monkeypatch.setattr(Twitch, "sync_finished_drop_evidence", sync)
    with pytest.raises(RuntimeError, match="boom"):
        twitch._Twitch__claim_stored_watch_reward_drops()

    assert twitch.watch_reward_claim_thread is None
    # Shutdown's final save, after it joined the thread.
    miner.save_finished_drops()
    loaded = read_finished_drops(miner.finished_drops_state_path)
    assert loaded.evidence == (_evidence(end),)
    assert _restarted_gist_match(miner.finished_drops_state_path, end)
    # Taken once, while the thread shutdown joins was still listed.
    assert synced_while_listed == [True]


def test_restart_saves_the_evidence_captured_after_the_last_pass(tmp_path, monkeypatch):
    from TwitchChannelPointsMiner import runner

    monkeypatch.setattr(Settings, "enable_analytics", False)
    end = time.time() + 5 * 86400
    twitch = _report_twitch()
    miner = _miner(tmp_path, twitch)
    miner.sync_finished_drop_evidence()
    miner.save_finished_drops()
    # Captured by a thread a restart leaves running, after the last pass.
    _capture(twitch, "drop-1", end)

    runner._save_finished_drops_before_restart(miner)

    assert _restarted_gist_match(miner.finished_drops_state_path, end)


def test_worker_sync_gives_up_on_a_held_report_lock(monkeypatch):
    # A thread end() interrupted holding the report lock: a worker shutdown
    # waits for doesn't wait for that lock in vain.
    end = time.time() + 5 * 86400
    twitch = _report_twitch()
    _capture(twitch, "drop-1", end)
    monkeypatch.setattr(
        _twitch_module(), "FINISHED_DROP_EVIDENCE_SYNC_WAIT_SECONDS", 0.01
    )
    holding = threading.Event()
    release = threading.Event()

    def hold():
        with twitch.analytics_mutex:
            holding.set()
            release.wait(timeout=5)

    holder = threading.Thread(target=hold, daemon=True)
    holder.start()
    try:
        assert holding.wait(timeout=5)
        worker = threading.Thread(
            target=twitch._Twitch__sync_finished_drop_evidence_after_work,
            daemon=True,
        )
        worker.start()
        worker.join(timeout=5)
        assert not worker.is_alive()
        assert twitch.finished_drops_to_save() is None
    finally:
        release.set()
        holder.join(timeout=5)
    # Taken by the next sync.
    twitch._Twitch__sync_finished_drop_evidence_after_work()
    assert twitch.finished_drops_to_save(with_evidence=True)[2] == (_evidence(end),)


def test_the_saver_takes_the_evidence_before_it_saves(tmp_path, monkeypatch):
    monkeypatch.setattr(Settings, "enable_analytics", False)
    end = time.time() + 5 * 86400
    twitch = _report_twitch()
    miner = _saving_miner(tmp_path, twitch)
    _capture(twitch, "drop-1", end)
    try:
        # A drop recorded finished wakes the saver.
        twitch._Twitch__record_finished_drops({"drop-1": end})
        deadline = time.monotonic() + 5
        loaded = read_finished_drops(miner.finished_drops_state_path)
        while not loaded.evidence and time.monotonic() < deadline:
            threading.Event().wait(0.01)
            loaded = read_finished_drops(miner.finished_drops_state_path)
    finally:
        miner.finished_drops_saver_stopped = True
        miner.finished_drops_wake.set()
        if miner.finished_drops_saver is not None:
            miner.finished_drops_saver.join(timeout=5)

    assert loaded.evidence == (_evidence(end),)


def _repeat_row(campaign_end, group="group-1", repeat=1, **overrides):
    return {
        "campaign": "quest-1",
        "group": group,
        "repeat": repeat,
        "grants": 1,
        "claimable": True,
        "finished": False,
        "times": 3,
        "campaign_end": campaign_end,
        **overrides,
    }


def _repeats(*rows):
    return dict(finished_drop_repeat_entry(row) for row in rows)


def test_repeats_round_trip_and_an_older_reader_keeps_its_drops(tmp_path):
    # #353: the reward groups' repeat numbers, kept across a restart.
    path = tmp_path / "finished_drops.someone.json"
    now = time.time()
    expires = now + 3600
    evidence = (_evidence(now + 86400),)
    repeats = _repeats(
        _repeat_row(_iso(now + 86400)),
        _repeat_row(_iso(now + 2 * 86400), group="group-2", repeat=0, claimable=False),
    )

    assert save_finished_drops(
        path, {"drop": expires}, evidence=evidence, repeats=repeats
    )

    loaded = read_finished_drops(path)
    assert loaded.drops == {"drop": expires}
    assert loaded.evidence == evidence
    assert dict(loaded.repeats) == repeats
    assert loaded.stale is False
    payload = json.loads(path.read_text(encoding="utf-8"))
    # Still version 1, with drops as before: an older miner reads only those.
    assert payload["version"] == FINISHED_DROPS_STATE_VERSION == 1
    assert payload["drops"] == {"drop": expires}
    assert payload["repeats"][0] == _repeat_row(_iso(now + 86400))


def test_repeat_number_at_or_past_the_number_of_repeats_round_trips(tmp_path):
    # Each repeat whose claim never counted takes a number of its own, so a
    # group of 3 repeats can be on #3 or later: not malformed.
    path = tmp_path / "finished_drops.someone.json"
    end = _iso(time.time() + 86400)
    repeats = _repeats(
        _repeat_row(end, repeat=3, grants=0, claimable=False),
        _repeat_row(end, group="group-2", repeat=7, grants=2),
    )

    assert save_finished_drops(path, {}, repeats=repeats)

    loaded = read_finished_drops(path)
    assert dict(loaded.repeats) == repeats
    assert loaded.stale is False
    assert [row["repeat"] for row in json.loads(path.read_text())["repeats"]] == [
        3,
        7,
    ]


def test_state_without_repeats_loads_and_saves_without_the_key(tmp_path):
    path = tmp_path / "finished_drops.someone.json"
    expires = time.time() + 3600
    content = json.dumps(
        {"version": FINISHED_DROPS_STATE_VERSION, "drops": {"drop": expires}}
    )
    path.write_text(content, encoding="utf-8")

    loaded = read_finished_drops(path)

    assert dict(loaded.repeats) == {}
    assert loaded.stale is False
    assert path.read_text(encoding="utf-8") == content
    assert save_finished_drops(path, loaded.drops, repeats=loaded.repeats)
    assert "repeats" not in json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    "bad",
    [
        "not an entry",
        {"campaign": "quest-1"},
        "empty campaign",
        "bool repeat",
        "negative grants",
        "earned once",
        "claimable not bool",
        "unreadable end",
        "same group again",
    ],
)
def test_malformed_repeats_entry_is_left_out_without_touching_the_rest(
    tmp_path, caplog, bad
):
    path = tmp_path / "finished_drops.someone.json"
    now = time.time()
    end = _iso(now + 86400)
    expires = now + 3600
    good = _repeat_row(end)
    malformed = {
        "empty campaign": _repeat_row(end, group="g", campaign=""),
        "bool repeat": _repeat_row(end, group="g", repeat=True),
        "negative grants": _repeat_row(end, group="g", grants=-1),
        "earned once": _repeat_row(end, group="g", times=1),
        "claimable not bool": _repeat_row(end, group="g", claimable=1),
        "unreadable end": _repeat_row("tomorrow", group="g"),
        "same group again": _repeat_row(end, repeat=2),
    }
    bad = malformed.get(bad, bad) if isinstance(bad, str) else bad
    path.write_text(
        json.dumps(
            {
                "version": FINISHED_DROPS_STATE_VERSION,
                "drops": {"drop": expires},
                "evidence": [_evidence_row(_evidence(now + 86400))],
                "repeats": [good, bad],
            }
        ),
        encoding="utf-8",
    )

    with caplog.at_level("WARNING"):
        loaded = read_finished_drops(path)

    assert loaded.drops == {"drop": expires}
    assert loaded.evidence == (_evidence(now + 86400),)
    assert dict(loaded.repeats) == _repeats(good)
    # Rewritten without it on the next save; never moved aside.
    assert loaded.stale is True
    assert loaded.writable is True
    assert not caplog.records
    assert not (tmp_path / "finished_drops.someone.json.corrupt").exists()


def test_repeats_that_are_not_a_list_are_left_out(tmp_path):
    path = tmp_path / "finished_drops.someone.json"
    expires = time.time() + 3600
    path.write_text(
        json.dumps(
            {
                "version": FINISHED_DROPS_STATE_VERSION,
                "drops": {"drop": expires},
                "repeats": {"quest-1": 1},
            }
        ),
        encoding="utf-8",
    )

    loaded = read_finished_drops(path)

    assert loaded.drops == {"drop": expires}
    assert dict(loaded.repeats) == {}
    assert loaded.stale is True


def test_repeats_of_ended_campaigns_are_pruned_on_load_and_save(tmp_path):
    path = tmp_path / "finished_drops.someone.json"
    now = time.time()
    live = _repeat_row(_iso(now + 86400), group="live")
    graced = _repeat_row(
        _iso(now - FINISHED_DROPS_REPEATS_GRACE_SECONDS + 3600), group="graced"
    )
    ended = _repeat_row(
        _iso(now - FINISHED_DROPS_REPEATS_GRACE_SECONDS - 3600), group="ended"
    )

    assert save_finished_drops(path, {}, repeats=_repeats(live, graced, ended))
    saved = json.loads(path.read_text(encoding="utf-8"))["repeats"]
    assert [row["group"] for row in saved] == ["graced", "live"]
    # Ended since it was saved: left out on load, and the file rewritten.
    loaded = read_finished_drops(path, now=now + 2 * 3600)
    assert dict(loaded.repeats) == _repeats(live)
    assert loaded.stale is True


def test_repeats_are_capped_keeping_the_latest_ending(tmp_path, monkeypatch):
    monkeypatch.setattr(finished_drops_state, "FINISHED_DROPS_REPEATS_LIMIT", 2)
    path = tmp_path / "finished_drops.someone.json"
    now = time.time()
    rows = [
        _repeat_row(_iso(now + days * 86400), group=f"group-{days}")
        for days in (3, 1, 2)
    ]

    assert save_finished_drops(path, {}, repeats=_repeats(*rows))

    assert set(read_finished_drops(path).repeats) == {
        ("quest-1", "group-2"),
        ("quest-1", "group-3"),
    }
