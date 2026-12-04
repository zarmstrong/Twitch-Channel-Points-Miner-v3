import json
import logging
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from TwitchChannelPointsMiner.FinishedDropsState import (
    FINISHED_DROPS_STATE_VERSION,
    load_finished_drops,
    save_finished_drops,
)
from TwitchChannelPointsMiner.TwitchChannelPointsMiner import TwitchChannelPointsMiner
from TwitchChannelPointsMiner.classes.Settings import Settings
from TwitchChannelPointsMiner.classes.Twitch import (
    FINISHED_DROP_EXPIRY_GRACE,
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


def test_unreadable_or_foreign_claimed_drops_state_loads_empty(tmp_path):
    path = tmp_path / "finished_drops.json"
    for content in (
        "not json",
        "[]",
        json.dumps({"version": FINISHED_DROPS_STATE_VERSION + 1, "drops": {}}),
        json.dumps({"version": FINISHED_DROPS_STATE_VERSION, "drops": []}),
    ):
        path.write_text(content, encoding="utf-8")
        assert load_finished_drops(path) == {}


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
    # A later end extends it.
    twitch._Twitch__record_finished_drops({"drop": expires + 60})
    assert twitch.finished_drops_to_save()[0] == {"drop": expires + 60}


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

    def save(path, entries, warn=True, errors=None):
        calls.append(set(entries))
        if len(calls) == 1:
            twitch._Twitch__record_finished_drops({"second": expires})
            miner.save_finished_drops()
        return real_save(path, entries, warn=warn, errors=errors)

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

    def save(path, entries, warn=True, errors=None):
        if set(entries) == {"first"} and not first_writing.is_set():
            first_writing.set()
            release_first.wait(timeout=5)
        return real_save(path, entries, warn=warn, errors=errors)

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

    def to_save(self, now=None):
        if threading.current_thread() is saver:
            saver_waiting.set()
        return real_to_save(self, now)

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


def _construct_miner(tmp_path, monkeypatch):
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
        # The default logger settings: no daily report.
        miner = miner_module.TwitchChannelPointsMiner(
            "Someone",
            update_check=False,
            logger_settings=LoggerSettings(save=False),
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
