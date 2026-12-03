import json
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
from TwitchChannelPointsMiner.classes.Twitch import Twitch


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

    twitch._Twitch__record_claimed_drops({"drop": expires})
    entries, version = twitch.finished_drops_to_save()
    assert entries == {"drop": expires}
    twitch.finished_drops_saved(version)

    assert twitch.finished_drops_to_save() is None
    # Seen again with the same end: nothing new to write.
    twitch._Twitch__record_claimed_drops({"drop": expires})
    assert twitch.finished_drops_to_save() is None
    # A later end extends it.
    twitch._Twitch__record_claimed_drops({"drop": expires + 60})
    assert twitch.finished_drops_to_save()[0] == {"drop": expires + 60}


def test_record_changed_during_a_save_is_saved_again():
    twitch = _twitch()
    expires = time.time() + 3600
    twitch._Twitch__record_claimed_drops({"first": expires})
    _entries, version = twitch.finished_drops_to_save()
    # Another thread records a claim while the file is being written.
    twitch._Twitch__record_claimed_drops({"second": expires})
    twitch.finished_drops_saved(version)

    entries, _version = twitch.finished_drops_to_save()
    assert entries == {"first": expires, "second": expires}


def test_restored_claimed_drops_are_kept_in_the_next_save():
    twitch = _twitch()
    expires = time.time() + 3600
    twitch.restore_finished_drops({"old": expires})
    twitch._Twitch__record_claimed_drops({"new": expires})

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
        "drop-1": datetime(2099, 1, 3, 3, 4, 5, tzinfo=timezone.utc).timestamp()
    }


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
    twitch._Twitch__record_claimed_drops({"drop": expires})
    miner = _miner(tmp_path, twitch)

    miner._TwitchChannelPointsMiner__save_finished_drops_safely()

    assert load_finished_drops(miner.finished_drops_state_path) == {"drop": expires}
    assert twitch.finished_drops_to_save() is None


def test_failed_miner_save_warns_once_and_retries(tmp_path):
    twitch = _twitch()
    twitch._Twitch__record_claimed_drops({"drop": time.time() + 3600})
    miner = _miner(tmp_path, twitch)
    save = MagicMock(return_value=False)

    with patch(
        "TwitchChannelPointsMiner.TwitchChannelPointsMiner.save_finished_drops",
        save,
    ):
        miner._TwitchChannelPointsMiner__save_finished_drops_safely()
        miner._TwitchChannelPointsMiner__save_finished_drops_safely()

    assert [call.kwargs["warn"] for call in save.call_args_list] == [True, False]
    # Still pending: the next pass writes it.
    assert twitch.finished_drops_to_save() is not None
    miner._TwitchChannelPointsMiner__save_finished_drops_safely()
    assert miner.finished_drops_save_failing is False
    assert twitch.finished_drops_to_save() is None


def test_record_is_safe_to_update_from_several_threads():
    twitch = _twitch()
    expires = time.time() + 3600
    threads = [
        threading.Thread(
            target=twitch._Twitch__record_claimed_drops, args=({f"d{n}": expires},)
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
    assert _save_daily_report_state(
        state / "daily_report.someone.json",
        None,
        {},
        {},
        {"reported|row": captured_row},
    )

    miner = _construct_miner(tmp_path, monkeypatch)

    assert miner.twitch.restored_finished_drop_ids == frozenset({"won"})
    assert miner.twitch.drop_report_snapshot() == {}
    assert not miner.twitch.accepted_drop_ids
