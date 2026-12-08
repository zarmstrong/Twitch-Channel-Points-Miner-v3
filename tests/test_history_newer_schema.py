"""History and a database written by a newer version of the miner (#415):
left unchanged, History off for the run, the journal kept for the newer
version to import."""

import logging
import os
import shutil
import sqlite3
import threading
import time
from contextlib import closing
from types import SimpleNamespace

import pytest
from flask import Flask

import TwitchChannelPointsMiner.history as history
from TwitchChannelPointsMiner.history import HistoryUnavailableError
from TwitchChannelPointsMiner.history import store as store_module
from TwitchChannelPointsMiner.history import web as history_web
from TwitchChannelPointsMiner.history.journal import Journal, list_segments
from TwitchChannelPointsMiner.history import recorder as recorder_module
from TwitchChannelPointsMiner.history.recorder import HistoryRecorder
from TwitchChannelPointsMiner.history.store import (
    HISTORY_SCHEMA_VERSION,
    HistorySchemaTooNewError,
    HistorySchemaUnknownError,
    HistoryStore,
)

NEWER = HISTORY_SCHEMA_VERSION + 1
NOW = time.time()


def files(folder):
    """Every file in ``folder`` with its bytes."""

    found = {}
    for name in sorted(os.listdir(folder)):
        path = os.path.join(folder, name)
        if os.path.isfile(path):
            with open(path, "rb") as handle:
                found[name] = handle.read()
    return found


def newer_database(path, journal_mode="wal"):
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(f"PRAGMA journal_mode={journal_mode}")
        connection.execute("CREATE TABLE future (value TEXT)")
        connection.execute("INSERT INTO future VALUES ('kept')")
        connection.execute(f"PRAGMA user_version={NEWER}")


def crashed_newer_database(tmp_path, name="history.sqlite3"):
    """A newer build's database left by a crash: its -wal holds the version
    change the file's header doesn't show yet.  Returns its folder."""

    live = tmp_path / "live"
    live.mkdir()
    writer = sqlite3.connect(live / "history.sqlite3")
    try:
        writer.execute("PRAGMA journal_mode=wal")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE future (value TEXT)")
        writer.commit()
        writer.execute(f"PRAGMA user_version={NEWER}")
        writer.commit()
        crashed = tmp_path / "crashed"
        crashed.mkdir()
        for suffix in ("", "-wal"):
            shutil.copy(live / f"history.sqlite3{suffix}", crashed / f"{name}{suffix}")
    finally:
        writer.close()
    return crashed


@pytest.mark.parametrize("journal_mode", ["wal", "delete"])
def test_a_newer_database_is_left_unchanged(tmp_path, journal_mode):
    path = tmp_path / "history.sqlite3"
    newer_database(path, journal_mode)
    before = files(tmp_path)
    store = HistoryStore(str(path))
    with pytest.raises(HistorySchemaTooNewError) as error:
        store.initialize()
    assert error.value.version == NEWER
    assert store.ready is False
    # Byte for byte, with no backup and no -wal/-shm created beside it.
    assert files(tmp_path) == before


def test_a_newer_database_left_by_a_crash_is_left_unchanged(tmp_path):
    # The newer build crashed: its -wal holds the version change the file's
    # header doesn't show yet.
    crashed = crashed_newer_database(tmp_path)
    with open(crashed / "history.sqlite3", "rb") as handle:
        assert int.from_bytes(handle.read(100)[60:64], "big") != NEWER
    before = files(crashed)
    store = HistoryStore(str(crashed / "history.sqlite3"))
    with pytest.raises(HistorySchemaTooNewError):
        store.initialize()
    after = files(crashed)
    # Only SQLite's -shm index may appear; the database and its -wal are
    # unchanged, and nothing is moved aside.
    assert {name: after[name] for name in before} == before
    assert set(after) - set(before) <= {"history.sqlite3-shm"}


def test_a_symlinked_newer_database_left_by_a_crash_is_left_unchanged(
    tmp_path, monkeypatch
):
    # SQLite names the -wal after the file a symlink points to.
    crashed = crashed_newer_database(tmp_path, name="target.sqlite3")
    link = crashed / "history.sqlite3"
    try:
        os.symlink(crashed / "target.sqlite3", link)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available")
    with open(link, "rb") as handle:
        assert int.from_bytes(handle.read(100)[60:64], "big") != NEWER
    before = files(crashed)
    real_connect = sqlite3.connect
    writes = []

    def connect(database, *args, **kwargs):
        if not kwargs.get("uri"):
            writes.append(database)
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(store_module.sqlite3, "connect", connect)
    store = HistoryStore(str(link))
    with pytest.raises(HistorySchemaTooNewError):
        store.initialize()
    assert writes == []
    after = files(crashed)
    assert {name: after[name] for name in before} == before
    assert set(after) - set(before) <= {"target.sqlite3-shm"}


def test_a_database_upgraded_after_the_check_is_left_unchanged(tmp_path, monkeypatch):
    # Another process upgrades it between the header check and the write
    # connection.
    path = tmp_path / "history.sqlite3"
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("PRAGMA journal_mode=delete")
        connection.execute(f"PRAGMA user_version={HISTORY_SCHEMA_VERSION}")
    snapshot = {}

    def upgraded_meanwhile(self):
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute(f"PRAGMA user_version={NEWER}")
        snapshot.update(files(tmp_path))
        return HISTORY_SCHEMA_VERSION

    monkeypatch.setattr(HistoryStore, "_stored_version", upgraded_meanwhile)
    store = HistoryStore(str(path))
    with pytest.raises(HistorySchemaTooNewError):
        store.initialize()
    # Still in rollback-journal mode, byte for byte.
    assert files(tmp_path) == snapshot


def test_a_failed_check_opens_nothing_for_writing(tmp_path, monkeypatch):
    # The version may be in the -wal file, and the read-only connection that
    # would read it fails: nothing opens the file for writing.
    crashed = crashed_newer_database(tmp_path)
    before = files(crashed)
    real_connect = sqlite3.connect
    writes = []

    def connect(database, *args, **kwargs):
        if kwargs.get("uri"):
            raise sqlite3.OperationalError("database is locked")
        writes.append(database)
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(store_module.sqlite3, "connect", connect)
    store = HistoryStore(str(crashed / "history.sqlite3"))
    with pytest.raises(HistorySchemaUnknownError):
        store.initialize()
    assert writes == []
    assert store.ready is False
    assert files(crashed) == before


@pytest.mark.parametrize("failing", ["header", "wal"])
def test_a_file_the_check_cannot_read_opens_nothing_for_writing(
    tmp_path, monkeypatch, failing
):
    # Reading the header or looking at the -wal fails for a reason other
    # than the file being absent: the version is unknown, so nothing opens
    # the database for writing (the recorder retries later).
    crashed = crashed_newer_database(tmp_path)
    path = str(crashed / "history.sqlite3")
    before = files(crashed)
    real_open = open
    real_getsize = os.path.getsize
    real_connect = sqlite3.connect
    writes = []

    def fake_open(file, *args, **kwargs):
        if failing == "header" and str(file) == path:
            raise PermissionError(13, "Permission denied", str(file))
        return real_open(file, *args, **kwargs)

    def getsize(name):
        if failing == "wal" and str(name).endswith("-wal"):
            raise PermissionError(13, "Permission denied", str(name))
        return real_getsize(name)

    def connect(database, *args, **kwargs):
        if not kwargs.get("uri"):
            writes.append(database)
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(store_module, "open", fake_open, raising=False)
    monkeypatch.setattr(store_module.os.path, "getsize", getsize)
    monkeypatch.setattr(store_module.sqlite3, "connect", connect)
    store = HistoryStore(path)
    with pytest.raises(HistorySchemaUnknownError):
        store.initialize()
    assert writes == []
    assert store.ready is False
    monkeypatch.undo()
    assert files(crashed) == before


def test_a_database_whose_version_reads_as_corrupt_is_left_unchanged(
    tmp_path, monkeypatch
):
    # SQLite reports the file as malformed while the version is read, so it
    # may still be a newer build's database: it is not moved aside, and
    # History retries until the version can be read.
    path = tmp_path / "history.sqlite3"
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(f"PRAGMA user_version={HISTORY_SCHEMA_VERSION}")
    with open(str(path) + "-wal", "wb") as handle:
        handle.write(b"not a wal file")
    before = files(tmp_path)
    real_connect = sqlite3.connect

    def connect(database, *args, **kwargs):
        if kwargs.get("uri"):
            raise sqlite3.DatabaseError("database disk image is malformed")
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(store_module.sqlite3, "connect", connect)
    store = HistoryStore(str(path))
    with pytest.raises(HistorySchemaUnknownError) as error:
        store.initialize()
    assert "move it" in str(error.value)
    assert store.ready is False
    assert files(tmp_path) == before
    # The same while running: an import's corruption error moves nothing.
    with pytest.raises(HistorySchemaUnknownError):
        store.recover_if_corrupt(
            sqlite3.DatabaseError("database disk image is malformed")
        )
    assert files(tmp_path) == before


def test_a_corrupt_database_of_this_version_is_still_kept_as_a_backup(tmp_path):
    # The version reads as this build's, and SQLite then reports the file as
    # malformed: it is moved aside with every byte and History starts anew.
    path = tmp_path / "history.sqlite3"
    store = HistoryStore(str(path))
    store.initialize()
    before = files(tmp_path)
    assert store.recover_if_corrupt(
        sqlite3.DatabaseError("database disk image is malformed")
    )
    assert store.ready
    backups = [
        data
        for name, data in files(tmp_path).items()
        if name.startswith("history.sqlite3.bak-")
    ]
    assert before["history.sqlite3"] in backups


def test_an_older_database_is_still_rebuilt(tmp_path):
    path = tmp_path / "history.sqlite3"
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("PRAGMA user_version=3")
    store = HistoryStore(str(path))
    store.initialize()
    assert store.ready
    assert any(name.startswith("history.sqlite3.bak-") for name in os.listdir(tmp_path))


def _alice():
    return SimpleNamespace(
        username="alice",
        is_online=True,
        explicitly_configured=True,
        from_followers=False,
        from_category=False,
        from_badge_campaign=False,
        from_wildcard_category=False,
        stream=SimpleNamespace(broadcast_id="b1", game={"name": "Game"}, title="T"),
    )


def earn(journal, clock, points):
    alice = _alice()
    clock["wall"] += 60
    clock["mono"] += 60
    journal.record_points_message(
        alice,
        "points-earned",
        {
            "timestamp": f"2026-11-28T07:{int(clock['mono']) // 60 % 60:02d}:00Z",
            "point_gain": {"total_points": points, "reason_code": "WATCH"},
            "balance": {"balance": 1000 + points},
        },
    )


def points_gained(path):
    with closing(sqlite3.connect(path)) as connection:
        return connection.execute(
            "SELECT COALESCE(SUM(points_gained), 0) FROM daily_stats"
        ).fetchone()[0]


@pytest.fixture
def recorded(tmp_path):
    """A database this build made and imported 40 points into, then marked
    as written by a newer build; the miner journals 25 more points while it
    runs this (older) build."""

    folder = str(tmp_path / "history")
    clock = {"wall": NOW, "mono": 0.0}
    journal = Journal(clock=lambda: clock["wall"], monotonic=lambda: clock["mono"])
    journal.start(folder)
    alice = _alice()
    journal.record_live(alice)
    earn(journal, clock, 40)
    path = str(tmp_path / "history.sqlite3")
    recorder = HistoryRecorder(
        HistoryStore(path), folder, journal=journal, monotonic=lambda: clock["mono"]
    )
    assert recorder.poll_once()
    assert points_gained(path) == 40
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(f"PRAGMA user_version={NEWER}")
    earn(journal, clock, 25)
    yield SimpleNamespace(
        path=path, folder=folder, journal=journal, clock=clock, tmp_path=tmp_path
    )
    journal.stop()


def test_history_stays_off_for_the_run_with_one_warning(recorded, caplog):
    database = {
        name: data
        for name, data in files(recorded.tmp_path).items()
        if name.startswith("history.sqlite3")
    }
    segments = files(recorded.folder)
    recorder = HistoryRecorder(
        HistoryStore(recorded.path),
        recorded.folder,
        journal=recorded.journal,
        monotonic=lambda: recorded.clock["mono"],
    )
    waits = []

    def wait(timeout=None):
        # A retry loop would wait here: stop it so the test fails, not hangs.
        waits.append(timeout)
        recorder._stop_event.set()

    recorder._stop_event.wait = wait
    with caplog.at_level(logging.WARNING):
        # The thread's loop: it ends at once instead of retrying.
        recorder.run()
        assert waits == []
        assert recorder.poll_once() is False
        assert recorder.drain() is False
        with pytest.raises(HistoryUnavailableError) as error:
            recorder.delete_streamer("alice")
    assert "newer version" in str(error.value)
    warnings = [
        record for record in caplog.records if record.levelno >= logging.WARNING
    ]
    assert len(warnings) == 1
    assert "newer version" in warnings[0].getMessage()
    assert recorder.refused is not None
    # Nothing imported, pruned or acknowledged: the database and the journal
    # are as they were.
    assert {
        name: data
        for name, data in files(recorded.tmp_path).items()
        if name.startswith("history.sqlite3")
    } == database
    assert files(recorded.folder) == segments


def test_a_refusal_is_decided_once_under_the_recorders_lock(recorded):
    recorder = HistoryRecorder(
        HistoryStore(recorded.path), recorded.folder, journal=recorded.journal
    )
    done = []
    # The thread's first open waits for a delete or import holding the lock.
    with recorder._lock:
        thread = threading.Thread(
            target=lambda: done.append(recorder._initialize()), daemon=True
        )
        thread.start()
        thread.join(0.2)
        assert done == []
    thread.join(10)
    assert done == [False]
    assert recorder.refused is not None
    # Off for the run, also if the store is ready by then (the file replaced
    # by a compatible one meanwhile): nothing is imported or deleted.
    recorder.store.ready = True
    assert recorder.poll_once() is False
    with pytest.raises(HistoryUnavailableError):
        recorder.delete_streamer("alice")


def _stub_backfill(recorder):
    """Records the import requests that reach the analytics import."""

    requests = []
    recorder.backfill = SimpleNamespace(
        request=lambda: requests.append(True), status=lambda: {}
    )
    return requests


def test_an_import_request_says_why_history_is_off(recorded):
    recorder = HistoryRecorder(
        HistoryStore(recorded.path), recorded.folder, journal=recorded.journal
    )
    requests = _stub_backfill(recorder)
    database = database_files(recorded.tmp_path)

    # The request is the first open: it decides the refusal.
    with pytest.raises(history.HistoryRefusedError) as error:
        recorder.request_import()
    assert "newer version" in str(error.value)
    assert recorder.refused is not None
    # Refused already, also if the store is ready by then: nothing is saved
    # in the newer database.
    recorder.store.ready = True
    with pytest.raises(history.HistoryRefusedError):
        recorder.request_import()
    assert requests == []
    assert database_files(recorded.tmp_path) == database


def test_an_import_request_after_the_refusing_thread_stopped_says_why(recorded):
    recorder = HistoryRecorder(
        HistoryStore(recorded.path), recorded.folder, journal=recorded.journal
    )
    requests = _stub_backfill(recorder)
    database = database_files(recorded.tmp_path)
    recorder.start()
    recorder.join(timeout=10)
    assert not recorder.is_alive()
    assert recorder.refused is not None

    with pytest.raises(history.HistoryRefusedError) as error:
        recorder.request_import()
    assert "newer version" in str(error.value)
    assert requests == []
    assert database_files(recorded.tmp_path) == database


def test_the_import_button_says_why_history_is_off(monkeypatch):
    monkeypatch.setattr(
        history,
        "_recorder",
        SimpleNamespace(refused="newer", store=SimpleNamespace(ready=False)),
    )
    with pytest.raises(history.HistoryRefusedError):
        history.request_import()

    app = Flask(__name__)
    history_web.register_history(app)
    response = app.test_client().post("/history/import")
    assert response.status_code == 503
    assert "newer version" in response.get_json()["error"]


def test_starting_history_again_keeps_it_off(recorded, monkeypatch, caplog):
    built = []

    def build_recorder(analytics_path, **kwargs):
        recorder = HistoryRecorder(
            HistoryStore(recorded.path), recorded.folder, journal=recorded.journal
        )
        built.append(recorder)
        return recorder

    import TwitchChannelPointsMiner.history.recorder as recorder_module

    monkeypatch.setattr(recorder_module, "build_recorder", build_recorder)
    monkeypatch.setattr(history, "_analytics_path", lambda: str(recorded.tmp_path))
    monkeypatch.setattr(history, "_recorder", None)
    monkeypatch.setattr(history, "_atexit_registered", True)
    with caplog.at_level(logging.WARNING):
        first = history.start_history()
        first.join(timeout=10)
        assert not first.is_alive()
        assert history.start_history() is first
    assert len(built) == 1
    assert history.unavailable_reason() == first.refused
    assert (
        len(
            [
                record
                for record in caplog.records
                if "newer version" in record.getMessage()
            ]
        )
        == 1
    )


def test_the_newer_version_imports_what_the_older_one_journalled(recorded, monkeypatch):
    older = HistoryRecorder(
        HistoryStore(recorded.path), recorded.folder, journal=recorded.journal
    )
    assert older.poll_once() is False
    assert list_segments(recorded.folder)
    # Back on the newer build (same tables, a higher version).
    monkeypatch.setattr(store_module, "HISTORY_SCHEMA_VERSION", NEWER)
    newer = HistoryRecorder(
        HistoryStore(recorded.path), recorded.folder, journal=recorded.journal
    )
    assert newer.poll_once()
    assert points_gained(recorded.path) == 65


def test_the_history_tab_says_why_history_is_off(monkeypatch):
    monkeypatch.setattr(
        history,
        "_recorder",
        SimpleNamespace(refused="newer", store=SimpleNamespace(ready=False)),
    )
    app = Flask(__name__)
    history_web.register_history(app)
    response = app.test_client().get("/history/overview")
    assert response.status_code == 503
    message = response.get_json()["error"]
    assert "newer version" in message
    # Not the "still starting" answer the tab retries every few seconds.
    assert "not available" not in message.lower()


def test_deleting_a_streamers_analytics_says_why_without_a_traceback(
    recorded, monkeypatch, caplog
):
    from TwitchChannelPointsMiner.classes import AnalyticsServer as server_module
    from TwitchChannelPointsMiner.classes.Settings import Settings

    recorder = HistoryRecorder(
        HistoryStore(recorded.path), recorded.folder, journal=recorded.journal
    )
    monkeypatch.setattr(history, "_recorder", recorder)
    monkeypatch.setattr(
        Settings, "analytics_path", str(recorded.tmp_path), raising=False
    )
    (recorded.tmp_path / "alice.json").write_text("{}", encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            response = server_module.delete_streamer_analytics("alice")
            assert response.status_code == 503
            assert "newer version" in response.get_json()["error"]
    # History can't record the delete, so the file stays for a retry.
    assert (recorded.tmp_path / "alice.json").exists()
    warnings = [
        record for record in caplog.records if record.levelno >= logging.WARNING
    ]
    # The recorder's one warning; no traceback per attempt.
    assert len(warnings) == 1
    assert all(record.exc_info is None for record in warnings)


def upgrade(path):
    """What a newer build sharing the folder does to the database."""

    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("CREATE TABLE IF NOT EXISTS future (value TEXT)")
        connection.execute(f"PRAGMA user_version={NEWER}")


def database_files(folder):
    return {
        name: data
        for name, data in files(folder).items()
        if name.startswith("history.sqlite3")
    }


@pytest.fixture
def running(tmp_path):
    """A recorder that opened this build's database and imported into it."""

    folder = str(tmp_path / "history")
    clock = {"wall": NOW, "mono": 0.0}
    journal = Journal(clock=lambda: clock["wall"], monotonic=lambda: clock["mono"])
    journal.start(folder)
    journal.record_live(_alice())
    earn(journal, clock, 40)
    path = str(tmp_path / "history.sqlite3")
    recorder = HistoryRecorder(
        HistoryStore(path), folder, journal=journal, monotonic=lambda: clock["mono"]
    )
    assert recorder.poll_once()
    yield SimpleNamespace(
        recorder=recorder,
        path=path,
        folder=folder,
        journal=journal,
        clock=clock,
        tmp_path=tmp_path,
    )
    journal.stop()


def test_a_database_upgraded_while_running_turns_history_off(running, caplog):
    upgrade(running.path)
    earn(running.journal, running.clock, 25)
    database = database_files(running.tmp_path)
    segments = files(running.folder)
    recorder = running.recorder
    waits = []

    def wait(timeout=None):
        waits.append(timeout)
        recorder._stop_event.set()

    recorder._stop_event.wait = wait
    with caplog.at_level(logging.WARNING):
        # The thread's loop ends instead of polling again.
        recorder.run()
        assert waits == []
        assert recorder.poll_once() is False
        with pytest.raises(history.HistoryRefusedError):
            recorder.delete_streamer("alice")
    assert recorder.refused is not None
    assert recorder.store.ready is False
    assert [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.WARNING
    ] == [recorder.refused]
    assert database_files(running.tmp_path) == database
    assert files(running.folder) == segments


def test_an_import_request_on_a_database_upgraded_while_running_saves_nothing(
    running,
):
    recorder = running.recorder
    requests = _stub_backfill(recorder)
    upgrade(running.path)
    database = database_files(running.tmp_path)

    with pytest.raises(history.HistoryRefusedError):
        recorder.request_import()
    assert recorder.refused is not None
    assert requests == []
    assert database_files(running.tmp_path) == database


@pytest.mark.parametrize("step", ["journal", "analytics"])
@pytest.mark.parametrize(
    "failure",
    [
        sqlite3.DatabaseError("database disk image is malformed"),
        sqlite3.OperationalError("no such column: points_gained"),
    ],
    ids=["corrupt", "other"],
)
def test_an_import_failing_on_an_upgraded_database_changes_nothing(
    running, monkeypatch, step, failure
):
    # Upgraded between the recorder's check and the import, which then
    # fails: the newer build's file is not moved aside, and History turns
    # off.
    earn(running.journal, running.clock, 25)
    recorder = running.recorder
    seen = {}

    def fail():
        upgrade(running.path)
        seen.update(database_files(running.tmp_path))
        raise failure

    if step == "journal":
        monkeypatch.setattr(recorder.importer, "poll", fail)
    else:
        recorder.backfill = SimpleNamespace(poll=fail)
    # Nothing else (retention) runs on it either.
    monkeypatch.setattr(
        recorder.store, "apply_retention", lambda **kwargs: pytest.fail("pruned")
    )
    recorder._last_retention = None
    assert recorder.poll_once() is False
    assert recorder.refused is not None
    assert recorder.store.ready is False
    assert database_files(running.tmp_path) == seen
    assert not any(".bak-" in name for name in os.listdir(running.tmp_path))


def test_an_unreadable_version_while_running_skips_the_import(running, monkeypatch):
    earn(running.journal, running.clock, 25)
    recorder = running.recorder

    def unreadable(self):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(HistoryStore, "_stored_version", unreadable)
    assert recorder.poll_once() is False
    with pytest.raises(HistoryUnavailableError) as error:
        recorder.delete_streamer("alice")
    assert not isinstance(error.value, history.HistoryRefusedError)
    assert recorder.refused is None
    assert points_gained(running.path) == 40
    monkeypatch.undo()
    # Readable again: the import carries on.
    assert recorder.poll_once()
    assert points_gained(running.path) == 65


def test_deletes_without_a_running_recorder_warn_once(recorded, monkeypatch, caplog):
    monkeypatch.setattr(history, "_recorder", None)
    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            with pytest.raises(history.HistoryRefusedError):
                history.delete_streamer_history("alice", database_path=recorded.path)
    warnings = [
        record for record in caplog.records if record.levelno >= logging.WARNING
    ]
    assert len(warnings) == 1
    assert "newer version" in warnings[0].getMessage()


def test_an_import_failing_while_the_version_is_unreadable_stops_the_poll(
    running, monkeypatch
):
    recorder = running.recorder

    def fail():
        monkeypatch.setattr(
            HistoryStore,
            "_stored_version",
            lambda self: (_ for _ in ()).throw(
                sqlite3.OperationalError("database is locked")
            ),
        )
        raise sqlite3.OperationalError("no such column: points_gained")

    recorder.backfill = SimpleNamespace(poll=fail)
    monkeypatch.setattr(
        recorder.store, "apply_retention", lambda **kwargs: pytest.fail("pruned")
    )
    recorder._last_retention = None
    assert recorder.poll_once() is False
    assert recorder.refused is None


def test_the_history_tab_delete_on_an_upgraded_database_says_why(running, caplog):
    upgrade(running.path)
    database = database_files(running.tmp_path)
    app = Flask(__name__)
    history_web.register_history(app)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(history, "_recorder", running.recorder)
        with caplog.at_level(logging.WARNING):
            response = app.test_client().delete("/history/streamer/alice")
            assert response.status_code == 503
            assert "newer version" in response.get_json()["error"]
            # Refused from then on: the tab says why on every request.
            response = app.test_client().get("/history/overview")
            assert response.status_code == 503
            assert "newer version" in response.get_json()["error"]
    warnings = [
        record for record in caplog.records if record.levelno >= logging.WARNING
    ]
    assert [record.getMessage() for record in warnings] == [running.recorder.refused]
    assert database_files(running.tmp_path) == database


def test_a_database_moved_aside_while_running_is_started_anew(running, monkeypatch):
    # The version can't be read, and the user then moves the files aside as
    # the warning says: History starts a new database and imports what the
    # journal still holds.
    earn(running.journal, running.clock, 25)
    recorder = running.recorder
    monkeypatch.setattr(
        HistoryStore,
        "_stored_version",
        lambda self: (_ for _ in ()).throw(
            sqlite3.OperationalError("database is locked")
        ),
    )
    assert recorder.poll_once() is False
    monkeypatch.undo()
    aside = running.tmp_path / "aside"
    aside.mkdir()
    for name in os.listdir(running.tmp_path):
        if name.startswith("history.sqlite3"):
            os.replace(running.tmp_path / name, aside / name)
    assert recorder.poll_once()
    assert recorder.store.ready
    # Rebuilt from the journal files still on disk.
    assert points_gained(running.path) == 65


def test_a_database_deleted_while_running_is_started_anew(running):
    earn(running.journal, running.clock, 25)
    for name in os.listdir(running.tmp_path):
        if name.startswith("history.sqlite3"):
            os.remove(running.tmp_path / name)
    assert running.recorder.poll_once()
    assert points_gained(running.path) == 65


@pytest.mark.parametrize(
    "failure",
    [
        store_module.HistorySchemaError("schema version 3"),
        sqlite3.DatabaseError("database disk image is malformed"),
    ],
    ids=["older", "corrupt"],
)
def test_a_database_upgraded_before_its_backup_is_left_unchanged(
    tmp_path, monkeypatch, failure
):
    # Found unusable at startup, then upgraded by a newer build before it is
    # moved aside: it stays where it is.
    path = tmp_path / "history.sqlite3"
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("PRAGMA user_version=3")
    real = HistoryStore._initialize_schema
    seen = {}

    def initialize_schema(self):
        if not seen:
            upgrade(str(path))
            seen.update(files(tmp_path))
            raise failure
        return real(self)

    monkeypatch.setattr(HistoryStore, "_initialize_schema", initialize_schema)
    store = HistoryStore(str(path))
    with pytest.raises(HistorySchemaTooNewError):
        store.initialize()
    assert store.ready is False
    assert files(tmp_path) == seen


# -- how often the version is read (VERSION_CHECK_SECONDS) ---------------------
def assert_left_unchanged(before, after):
    """The database and its -wal are byte-identical.  A read-only connection
    (the import's cursor read, or the dashboard's) may have added SQLite's
    -shm index and an empty -wal, which change no data."""

    assert {name: after.get(name) for name in before} == before
    added = set(after) - set(before)
    assert added <= {"history.sqlite3-shm", "history.sqlite3-wal"}
    assert after.get("history.sqlite3-wal", b"") == before.get(
        "history.sqlite3-wal", b""
    )


def _checked_now(recorder):
    """As if the recorder had just read the version: the next poll is inside
    the interval."""

    recorder._last_version_check = recorder.monotonic()


def test_an_idle_poll_reads_the_version_at_most_once_an_interval(running, monkeypatch):
    recorder = running.recorder
    checks = []
    check_version = HistoryStore.check_version

    def counted(self):
        checks.append(running.clock["mono"])
        return check_version(self)

    monkeypatch.setattr(HistoryStore, "check_version", counted)
    _checked_now(recorder)
    start = running.clock["mono"]
    # Nothing new to import: no poll writes.
    for _ in range(5):
        running.clock["mono"] += recorder_module.POLL_SECONDS
        assert recorder.poll_once()
    assert checks == []
    running.clock["mono"] = start + recorder_module.VERSION_CHECK_SECONDS
    assert recorder.poll_once()
    assert checks == [start + recorder_module.VERSION_CHECK_SECONDS]


def test_an_upgrade_inside_the_interval_is_refused_by_the_next_write(running, caplog):
    recorder = running.recorder
    earn(running.journal, running.clock, 25)
    _checked_now(recorder)
    upgrade(running.path)
    database = database_files(running.tmp_path)
    segments = files(running.folder)

    with caplog.at_level(logging.WARNING):
        assert recorder.poll_once() is False
    assert recorder.refused is not None
    assert recorder.store.ready is False
    assert [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.WARNING
    ] == [recorder.refused]
    assert_left_unchanged(database, database_files(running.tmp_path))
    assert files(running.folder) == segments
    assert not any(".bak-" in name for name in os.listdir(running.tmp_path))


def _write_connections(monkeypatch, path):
    opened = []
    connect = store_module.sqlite3.connect

    def counted(target, *args, **kwargs):
        # Anything but a read-only connection could write.
        if not (kwargs.get("uri") and str(target).endswith("?mode=ro")):
            opened.append(target)
        return connect(target, *args, **kwargs)

    monkeypatch.setattr(store_module.sqlite3, "connect", counted)
    return opened


def test_a_write_to_an_upgraded_database_opens_no_write_connection(
    running, monkeypatch
):
    store = running.recorder.store
    upgrade(running.path)
    database = database_files(running.tmp_path)
    opened = _write_connections(monkeypatch, running.path)

    with pytest.raises(HistorySchemaTooNewError):
        with store.transaction():
            pytest.fail("wrote to a newer database")
    assert opened == []
    assert database_files(running.tmp_path) == database


def test_a_write_to_a_deleted_database_creates_no_file(running, monkeypatch):
    store = running.recorder.store
    for name in os.listdir(running.tmp_path):
        if name.startswith("history.sqlite3"):
            os.remove(running.tmp_path / name)
    opened = _write_connections(monkeypatch, running.path)

    with pytest.raises(FileNotFoundError):
        with store.transaction():
            pytest.fail("wrote to a new, empty database")
    assert opened == []
    assert database_files(running.tmp_path) == {}


def test_a_write_through_a_symlink_to_a_moved_database_creates_no_file(
    tmp_path, monkeypatch
):
    target = tmp_path / "data" / "history.sqlite3"
    target.parent.mkdir()
    link = tmp_path / "history.sqlite3"
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available")
    store = HistoryStore(str(link))
    store.initialize()
    for name in os.listdir(target.parent):
        os.remove(target.parent / name)
    opened = _write_connections(monkeypatch, str(link))

    with pytest.raises(FileNotFoundError):
        with store.transaction():
            pytest.fail("wrote to a new, empty database")
    assert opened == []
    assert os.listdir(target.parent) == []


def test_a_database_removed_just_before_a_write_opens_creates_no_file(
    running, monkeypatch
):
    # Gone after the version was read, before the write connection opens.
    store = running.recorder.store
    check_version = HistoryStore.check_version

    def removed_after_the_check(self):
        version = check_version(self)
        for name in os.listdir(running.tmp_path):
            if name.startswith("history.sqlite3"):
                os.remove(running.tmp_path / name)
        return version

    monkeypatch.setattr(HistoryStore, "check_version", removed_after_the_check)
    with pytest.raises(FileNotFoundError):
        with store.transaction():
            pytest.fail("wrote to a new, empty database")
    assert database_files(running.tmp_path) == {}


def upgrade_into_wal(path):
    """``upgrade``, left in the -wal: the newer build's connection closes
    without copying it into the database, as a crash would leave it."""

    connection = sqlite3.connect(path)
    try:
        connection.execute("PRAGMA wal_autocheckpoint=0")
        connection.execute("CREATE TABLE IF NOT EXISTS future (value TEXT)")
        connection.execute(f"PRAGMA user_version={NEWER}")
        connection.commit()
        connection.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
    finally:
        connection.close()
    with open(path, "rb") as handle:
        assert int.from_bytes(handle.read(100)[60:64], "big") != NEWER
    assert os.path.getsize(path + "-wal") > 0


def _upgraded_after_the_check(monkeypatch, path, upgrade_with=upgrade):
    """The first version check passes, then a newer build upgrades the
    database before the write takes its lock.  Later checks are left alone.
    Returns the database files as the upgrade left them."""

    check_version = HistoryStore.check_version
    upgraded = {}

    def check_then_upgrade(self):
        version = check_version(self)
        if not upgraded:
            upgrade_with(path)
            upgraded.update(database_files(os.path.dirname(path)))
        return version

    monkeypatch.setattr(HistoryStore, "check_version", check_then_upgrade)
    return upgraded


def _spy_no_checkpoint(monkeypatch):
    """The connections ``transaction`` opened to write (read-write, never
    creating the file) and the connections closed without a checkpoint."""

    opened = []
    spared = []
    connect = store_module.sqlite3.connect
    no_checkpoint_on_close = store_module._no_checkpoint_on_close

    def counted(target, *args, **kwargs):
        connection = connect(target, *args, **kwargs)
        if kwargs.get("uri") and str(target).endswith("?mode=rw"):
            opened.append(connection)
        return connection

    def spy(connection):
        spared.append(connection)
        no_checkpoint_on_close(connection)

    monkeypatch.setattr(store_module.sqlite3, "connect", counted)
    monkeypatch.setattr(store_module, "_no_checkpoint_on_close", spy)
    return opened, spared


@pytest.mark.parametrize("left_in_wal", [False, True])
def test_a_database_upgraded_before_a_write_takes_its_lock_is_left_unchanged(
    running, monkeypatch, left_in_wal
):
    if left_in_wal and not hasattr(sqlite3.Connection, "setconfig"):
        pytest.skip("needs Python 3.12+ to keep the upgrade in the -wal")
    store = running.recorder.store
    upgraded = _upgraded_after_the_check(
        monkeypatch,
        running.path,
        upgrade_into_wal if left_in_wal else upgrade,
    )
    opened, spared = _spy_no_checkpoint(monkeypatch)

    with pytest.raises(HistorySchemaTooNewError) as error:
        with store.transaction():
            pytest.fail("wrote to a newer database")
    assert error.value.version == NEWER
    # The write connection found the upgrade under its lock and closed
    # without a checkpoint.
    assert len(opened) == 1
    assert spared == opened
    after = database_files(running.tmp_path)
    if left_in_wal:
        # The newer build's -wal is neither copied into the database nor
        # removed (SQLite may rewrite its -shm index).
        kept = ("history.sqlite3", "history.sqlite3-wal")
        assert {name: after.get(name) for name in kept} == {
            name: upgraded[name] for name in kept
        }
    else:
        assert_left_unchanged(upgraded, after)


def upgrade_to_rollback_journal(path):
    """``upgrade`` by a newer build that also switched the file from WAL
    back to rollback-journal mode."""

    with closing(sqlite3.connect(path)) as connection:
        mode = connection.execute("PRAGMA journal_mode=delete").fetchone()[0]
        assert mode == "delete"
    upgrade(path)
    with open(path, "rb") as handle:
        # Header bytes 18-19: 1 = rollback journal, 2 = WAL.
        assert handle.read(100)[18:20] == b"\x01\x01"


def test_a_rollback_journal_database_upgraded_before_a_write_is_left_unchanged(
    running, monkeypatch
):
    store = running.recorder.store
    upgraded = _upgraded_after_the_check(
        monkeypatch, running.path, upgrade_to_rollback_journal
    )

    with pytest.raises(HistorySchemaTooNewError) as error:
        with store.transaction():
            pytest.fail("wrote to a newer database")
    assert error.value.version == NEWER
    # Still in rollback-journal mode, byte for byte: the write connection
    # did not switch the file to WAL before it read the version again.
    assert_left_unchanged(upgraded, database_files(running.tmp_path))


def test_an_upgrade_before_an_import_takes_its_lock_turns_history_off(
    running, monkeypatch, caplog
):
    recorder = running.recorder
    earn(running.journal, running.clock, 25)
    # The poll relies on the import's own check.
    _checked_now(recorder)
    upgraded = _upgraded_after_the_check(monkeypatch, running.path)
    segments = files(running.folder)

    with caplog.at_level(logging.WARNING):
        assert recorder.poll_once() is False
    assert upgraded, "the import did not read the version"
    assert recorder.refused is not None
    assert recorder.store.ready is False
    assert [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.WARNING
    ] == [recorder.refused]
    assert_left_unchanged(upgraded, database_files(running.tmp_path))
    assert files(running.folder) == segments
    assert not any(".bak-" in name for name in os.listdir(running.tmp_path))


def test_a_database_deleted_inside_the_interval_is_started_anew(running):
    recorder = running.recorder
    earn(running.journal, running.clock, 25)
    _checked_now(recorder)
    for name in os.listdir(running.tmp_path):
        if name.startswith("history.sqlite3"):
            os.remove(running.tmp_path / name)
    # Started anew by the next poll at the latest: the import finds the file
    # gone, so no write recreates it empty.
    assert recorder.poll_once() or recorder.poll_once()
    assert recorder.store.ready
    assert points_gained(running.path) == 65


def test_retention_on_an_upgraded_database_turns_history_off(running, caplog):
    recorder = running.recorder
    recorder._last_retention = None
    _checked_now(recorder)
    upgrade(running.path)
    database = database_files(running.tmp_path)

    with caplog.at_level(logging.WARNING):
        assert recorder.poll_once() is False
    assert recorder.refused is not None
    assert [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.WARNING
    ] == [recorder.refused]
    assert_left_unchanged(database, database_files(running.tmp_path))


def test_clearing_a_request_on_an_upgraded_database_turns_history_off(
    running, monkeypatch, caplog
):
    recorder = running.recorder
    _checked_now(recorder)
    upgrade(running.path)
    database = database_files(running.tmp_path)

    def drop_obsolete_request():
        with recorder.store.transaction():
            pytest.fail("wrote to a newer database")

    recorder.backfill = SimpleNamespace(drop_obsolete_request=drop_obsolete_request)
    monkeypatch.setattr(
        recorder.importer, "poll", lambda: pytest.fail("imported after a refusal")
    )
    with caplog.at_level(logging.WARNING):
        assert recorder.poll_once() is False
    assert recorder.refused is not None
    assert [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.WARNING
    ] == [recorder.refused]
    assert database_files(running.tmp_path) == database


def test_a_delete_whose_write_finds_an_upgrade_says_why(running, monkeypatch):
    # Upgraded after the delete's own check, while it imports first.
    recorder = running.recorder
    seen = {}

    def upgraded_meanwhile():
        upgrade(running.path)
        seen.update(database_files(running.tmp_path))

    monkeypatch.setattr(recorder.importer, "poll", upgraded_meanwhile)
    with pytest.raises(history.HistoryRefusedError):
        recorder.delete_streamer("alice")
    assert recorder.refused is not None
    assert database_files(running.tmp_path) == seen
    # Nothing was decided: the journal still records the streamer.
    assert recorder.importer._load_finishable_deletes() == {}


@pytest.mark.parametrize("change", ["upgraded", "unreadable"])
def test_an_import_request_whose_write_finds_a_change_says_why(
    running, monkeypatch, change
):
    recorder = running.recorder
    seen = {}

    def request():
        if change == "upgraded":
            upgrade(running.path)
        else:
            monkeypatch.setattr(
                HistoryStore,
                "_stored_version",
                lambda self: (_ for _ in ()).throw(
                    sqlite3.OperationalError("database is locked")
                ),
            )
        seen.update(database_files(running.tmp_path))
        with recorder.store.transaction():
            pytest.fail("saved the request")

    recorder.backfill = SimpleNamespace(request=request, status=lambda: {})
    with pytest.raises(HistoryUnavailableError) as error:
        recorder.request_import()
    if change == "upgraded":
        assert isinstance(error.value, history.HistoryRefusedError)
        assert recorder.refused is not None
    else:
        assert not isinstance(error.value, history.HistoryRefusedError)
        assert recorder.refused is None
    assert recorder.store.ready is False
    assert database_files(running.tmp_path) == seen


def _unreadable_from_now_on(monkeypatch):
    monkeypatch.setattr(
        HistoryStore,
        "_stored_version",
        lambda self: (_ for _ in ()).throw(
            sqlite3.OperationalError("database is locked")
        ),
    )


@pytest.mark.parametrize("step", ["journal", "analytics"])
def test_a_write_that_found_an_upgrade_turns_history_off_without_reading_again(
    running, monkeypatch, step
):
    # The write saw the newer version; reading it again then fails.
    recorder = running.recorder
    _checked_now(recorder)

    def write_found_an_upgrade():
        _unreadable_from_now_on(monkeypatch)
        raise HistorySchemaTooNewError(running.path, NEWER)

    if step == "journal":
        monkeypatch.setattr(recorder.importer, "poll", write_found_an_upgrade)
    else:
        monkeypatch.setattr(recorder.importer, "poll", lambda: 0)
        recorder.backfill = SimpleNamespace(
            drop_obsolete_request=lambda: None, poll=write_found_an_upgrade
        )
    assert recorder.poll_once() is False
    assert recorder.refused is not None
    assert recorder.store.ready is False


def test_a_delete_whose_import_found_an_upgrade_says_why(running, monkeypatch):
    recorder = running.recorder

    def write_found_an_upgrade():
        _unreadable_from_now_on(monkeypatch)
        raise HistorySchemaTooNewError(running.path, NEWER)

    monkeypatch.setattr(recorder.importer, "poll", write_found_an_upgrade)
    with pytest.raises(history.HistoryRefusedError):
        recorder.delete_streamer("alice")
    assert recorder.refused is not None
    assert recorder.importer._load_finishable_deletes() == {}
