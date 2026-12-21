"""The analytics writes #608 left non-durable, and the dashboard reads that
raced the miner's replaces on Windows (#609).

- Every History journal record is fsynced right after it is appended, on
  the journal's own sync thread, and new segments' and folders' names are
  synced into their folders too.
- The migration backup is on disk before the migrated file replaces the
  original, and a failed migration removes it even when it took a read-only
  file's mode on Windows (#614).
- The dashboard reads ``<streamer>.json`` and ``now_watching.json`` under the
  lock the miner replaces them under (on Windows a replace fails while
  another handle has the file open), and parses outside it.
"""

import errno
import json
import logging
import os
import stat
import threading
import time

import pytest

from TwitchChannelPointsMiner import data_migration
from TwitchChannelPointsMiner.classes import AnalyticsServer as analytics_module
from TwitchChannelPointsMiner.classes.AnalyticsServer import AnalyticsServer
from TwitchChannelPointsMiner.classes.Settings import ANALYTICS_FILE_MUTEX, Settings
from TwitchChannelPointsMiner.classes.Twitch import Twitch
from TwitchChannelPointsMiner.data_migration import migrate_analytics_directory
from TwitchChannelPointsMiner.history import journal as journal_module
from TwitchChannelPointsMiner.history.journal import Journal, list_segments
from tests.test_durable_files import DiskOrder


@pytest.fixture
def analytics(monkeypatch, tmp_path):
    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)
    monkeypatch.setattr(Settings, "enable_analytics", True, raising=False)
    return tmp_path


@pytest.fixture
def folder(tmp_path):
    return str(tmp_path / "history")


@pytest.fixture
def journal(folder):
    writer = Journal()
    assert writer.start(folder)
    yield writer
    writer.stop()


class FsyncLog:
    """Records each os.fsync of a regular file as (inode, size at the
    fsync), and of a directory as ("dir", the names in it then)."""

    def __init__(self, monkeypatch):
        self.events = []
        real_fsync = os.fsync

        def fsync(descriptor):
            info = os.fstat(descriptor)
            if stat.S_ISDIR(info.st_mode):
                self.events.append(("dir", self._names(descriptor)))
            else:
                self.events.append((info.st_ino, info.st_size))
            return real_fsync(descriptor)

        monkeypatch.setattr(os, "fsync", fsync)

    @staticmethod
    def _names(descriptor):
        try:
            return frozenset(os.listdir(descriptor))
        except (TypeError, OSError):
            return frozenset()


def wait_for_sync(timeout):
    # Reached defensively, so the tests fail on their behaviour, not on a
    # missing name, against a journal that syncs inline.
    return getattr(journal_module, "wait_for_sync", lambda _timeout: True)(timeout)


def segment_path(journal):
    with journal._lock:
        return journal._path_locked()


@pytest.fixture(autouse=True)
def drained_syncer():
    # The journal's syncer is shared by the process: no sync another test
    # asked for runs under this test's fsync patches, nor the other way round.
    assert wait_for_sync(10)
    yield
    assert wait_for_sync(10)


class StalledFsync:
    """os.fsync of a regular file blocks until ``release()``."""

    def __init__(self, monkeypatch):
        self.entered = threading.Event()
        self._release = threading.Event()
        # (inode, size) each regular-file fsync synced, once released.
        self.events = []
        real_fsync = os.fsync

        def fsync(descriptor):
            if stat.S_ISREG(os.fstat(descriptor).st_mode):
                self.entered.set()
                self._release.wait(10)
                info = os.fstat(descriptor)
                self.events.append((info.st_ino, info.st_size))
            return real_fsync(descriptor)

        monkeypatch.setattr(os, "fsync", fsync)

    def release(self):
        self._release.set()


# --- the History journal ----------------------------------------------------


def test_every_journal_record_is_fsynced_with_all_its_bytes(monkeypatch, journal):
    log = FsyncLog(monkeypatch)
    path = segment_path(journal)

    for index in range(3):
        before = len(log.events)
        assert journal.append("event", streamer="alice", label=str(index))
        assert wait_for_sync(5)
        info = os.stat(path)
        # This append got the segment synced with every byte now in it.
        assert (info.st_ino, info.st_size) in log.events[before:], index


def test_run_end_is_fsynced_before_stop_returns(monkeypatch, journal):
    log = FsyncLog(monkeypatch)
    path = segment_path(journal)

    journal.stop()

    info = os.stat(path)
    assert (info.st_ino, info.st_size) in log.events
    with open(path, "rb") as handle:
        assert json.loads(handle.read().splitlines()[-1])["kind"] == "run_end"


@pytest.mark.skipif(os.name == "nt", reason="directories are not fsynced on Windows")
def test_a_new_segment_is_synced_into_its_folder(monkeypatch, folder):
    log = FsyncLog(monkeypatch)
    monkeypatch.setattr(journal_module, "JOURNAL_SEGMENT_BYTES", 200)
    writer = Journal()
    assert writer.start(folder)
    try:
        for index in range(6):
            assert writer.append("event", streamer="alice", label="x" * 40)
    finally:
        writer.stop()

    segments = list_segments(folder)
    assert len(segments) >= 2  # the first one and at least one rotation
    synced = [names for kind, names in log.events if kind == "dir"]
    for name in segments:
        # A sync of the folder once the segment was in it.
        assert any(name in names for names in synced), name
    for name in segments[:-1]:
        # And each closed segment's data, all of it.
        info = os.stat(os.path.join(folder, name))
        assert (info.st_ino, info.st_size) in log.events, name


@pytest.mark.skipif(os.name == "nt", reason="directories are not fsynced on Windows")
def test_a_new_journal_folder_is_synced_into_its_parent(monkeypatch, tmp_path):
    # The first run creates the folder (and any missing parent): each new
    # name is synced into the folder that holds it.
    log = FsyncLog(monkeypatch)
    folder = tmp_path / "account" / "history"
    writer = Journal()
    assert writer.start(str(folder))
    writer.stop()

    synced = [names for kind, names in log.events if kind == "dir"]
    assert any("account" in names for names in synced)
    assert any("history" in names for names in synced)


def test_an_append_never_waits_for_a_stalled_sync(monkeypatch, journal):
    # The minute watcher and PubSub append records: a disk that takes long
    # to sync holds up neither them nor the journal's lock. A record
    # written while a sync is under way is synced by a later one.
    stalled = StalledFsync(monkeypatch)
    path = segment_path(journal)
    try:
        assert journal.append("event", streamer="alice", label="first")
        assert stalled.entered.wait(5)
        started = time.monotonic()
        assert journal.append("event", streamer="alice", label="second")
        other = threading.Thread(
            target=journal.append, args=("event",), kwargs={"label": "third"}
        )
        other.start()
        other.join(2)
        assert not other.is_alive()
        assert journal._lock.acquire(timeout=1)
        journal._lock.release()
        assert time.monotonic() - started < 2
        assert not wait_for_sync(0.2)  # still stalled
    finally:
        stalled.release()
    assert wait_for_sync(5)

    info = os.stat(path)
    assert (info.st_ino, info.st_size) in stalled.events
    with open(path, "rb") as reader:
        labels = [json.loads(line).get("label") for line in reader.read().splitlines()]
    assert labels[-3:] == ["first", "second", "third"]


def test_stop_does_not_wait_long_for_a_stalled_sync(monkeypatch, journal):
    stalled = StalledFsync(monkeypatch)
    monkeypatch.setattr(journal_module, "STOP_LOCK_SECONDS", 0.3)
    path = segment_path(journal)
    try:
        assert journal.append("event", streamer="alice")
        assert stalled.entered.wait(5)
        started = time.monotonic()
        journal.stop()
        assert time.monotonic() - started < 2
        assert not journal.running
    finally:
        stalled.release()
    with open(path, "rb") as handle:
        assert json.loads(handle.read().splitlines()[-1])["kind"] == "run_end"


def test_a_failed_sync_thread_start_does_not_stop_later_syncs(monkeypatch, journal):
    # A thread limit refuses the sync thread once: the record still counts
    # as written, and the next append starts the thread and gets every
    # record so far synced.
    if hasattr(journal_module, "_Syncer"):
        monkeypatch.setattr(journal_module, "_SYNCER", journal_module._Syncer())
    log = FsyncLog(monkeypatch)
    real_start = threading.Thread.start
    refused = []

    def start(thread):
        if thread.name == "History journal sync" and not refused:
            refused.append(thread)
            raise RuntimeError("can't start new thread")
        return real_start(thread)

    monkeypatch.setattr(threading.Thread, "start", start)
    path = segment_path(journal)

    assert journal.append("event", streamer="alice", label="first") is True
    assert journal.append("event", streamer="alice", label="second") is True
    assert wait_for_sync(5)

    info = os.stat(path)
    assert (info.st_ino, info.st_size) in log.events


@pytest.mark.skipif(
    not os.path.isdir("/proc/self/fd"), reason="needs /proc/self/fd to count"
)
def test_waiting_syncs_hold_no_journal_descriptors(monkeypatch, folder):
    # While a sync is stalled, rotated (and later pruned) segments must not
    # stay open: a descriptor per waiting segment would keep pruned
    # segments on disk and run out of descriptors.
    monkeypatch.setattr(journal_module, "JOURNAL_SEGMENT_BYTES", 200)
    writer = Journal()
    assert writer.start(folder)
    stalled = StalledFsync(monkeypatch)

    def open_journal_files():
        found = []
        for name in os.listdir("/proc/self/fd"):
            try:
                target = os.readlink(os.path.join("/proc/self/fd", name))
            except OSError:
                continue
            if target.startswith(folder + os.sep) and target.endswith(".jsonl"):
                found.append(target)
        return found

    try:
        assert writer.append("event", streamer="alice", label="x" * 40)
        assert stalled.entered.wait(5)
        for index in range(12):
            assert writer.append("event", streamer="alice", label="x" * 40)
        assert len(list_segments(folder)) >= 4
        # The journal's own handle, and the one the stalled sync opened.
        assert len(open_journal_files()) <= 2
    finally:
        stalled.release()
        writer.stop()


def test_a_failed_journal_fsync_keeps_the_record_and_the_handle(
    monkeypatch, journal, caplog
):
    # The line is in the file: the record counts as written (a caller that
    # retried it, a drop claim, would write it twice) and later records go
    # on in the same segment.
    real_fsync = os.fsync

    def fsync(descriptor):
        if stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise OSError(errno.EIO, "I/O error")
        return real_fsync(descriptor)

    monkeypatch.setattr(os, "fsync", fsync)
    if hasattr(journal_module, "_SYNCER"):
        # Its warnings are rate-limited process-wide.
        monkeypatch.setattr(journal_module._SYNCER, "_last_warning", None)
    path = segment_path(journal)

    with caplog.at_level(logging.WARNING):
        assert journal.append("event", streamer="alice", label="first") is True
        handle = journal._handle
        assert journal.append("event", streamer="alice", label="second") is True
        assert wait_for_sync(5)

    assert journal._handle is handle is not None
    with open(path, "rb") as reader:
        labels = [json.loads(line).get("label") for line in reader.read().splitlines()]
    assert labels[-2:] == ["first", "second"]
    assert "Unable to flush the History journal to disk" in caplog.text


def test_a_failed_journal_write_still_drops_the_record(monkeypatch, journal):
    # Unchanged: a write (or flush) that fails is a lost record, and the
    # segment is reopened by the next one.
    class Broken(object):
        name = "broken"

        def write(self, _data):
            return len(_data)

        def flush(self):
            raise OSError(errno.ENOSPC, "No space left on device")

        def close(self):
            pass

    journal._handle = Broken()
    assert journal.append("event", streamer="alice") is False
    assert journal._handle is None
    assert journal.append("event", streamer="alice") is True


# --- the migration backup ---------------------------------------------------


def test_the_migration_backup_is_on_disk_before_the_replace(monkeypatch, tmp_path):
    original = json.dumps({"series": [{"x": 1, "y": 10}]}).encode("utf-8")
    (tmp_path / "channel.json").write_bytes(original)
    order = DiskOrder(monkeypatch, tmp_path)

    assert migrate_analytics_directory(tmp_path) == 1

    backup = os.path.abspath(tmp_path / "channel.json.v0.bak")
    replaced = [
        index
        for index, event in enumerate(order.events)
        if event["kind"] == "replace"
        and event["target"] == os.path.abspath(tmp_path / "channel.json")
    ]
    assert replaced
    synced = [
        index
        for index, event in enumerate(order.events[: replaced[0]])
        if event["kind"] == "fsync"
        and event["files"].get(backup) == event["size"] == len(original)
    ]
    assert synced, "the backup was not fsynced with all its bytes before the replace"
    if os.name != "nt":
        # Its name too: the folder is synced after the backup and before
        # the replace.
        folder = os.stat(tmp_path)
        assert any(
            event["kind"] == "dir-fsync" and os.path.samestat(event["stat"], folder)
            for event in order.events[synced[0] + 1 : replaced[0]]
        ), "the backup's directory entry was not synced before the replace"
    assert (tmp_path / "channel.json.v0.bak").read_bytes() == original


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
def test_the_migration_backup_keeps_the_file_mode_and_times(tmp_path):
    source = tmp_path / "channel.json"
    source.write_text(json.dumps({"series": []}), encoding="utf-8")
    os.chmod(source, 0o640)
    os.utime(source, (1_700_000_000, 1_700_000_000))

    assert migrate_analytics_directory(tmp_path) == 1

    backup = os.stat(tmp_path / "channel.json.v0.bak")
    assert stat.S_IMODE(backup.st_mode) == 0o640
    assert int(backup.st_mtime) == 1_700_000_000


def test_a_backup_that_cannot_be_flushed_stops_the_migration(monkeypatch, tmp_path):
    # The original is left as it was and the half-made backup removed, so
    # the next start migrates again instead of refusing an existing backup.
    original = json.dumps({"series": []}).encode("utf-8")
    (tmp_path / "channel.json").write_bytes(original)
    real_fsync = os.fsync

    def fsync(descriptor):
        if stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise OSError(errno.EIO, "I/O error")
        return real_fsync(descriptor)

    monkeypatch.setattr(os, "fsync", fsync)

    with pytest.raises(OSError):
        migrate_analytics_directory(tmp_path)

    assert (tmp_path / "channel.json").read_bytes() == original
    assert sorted(os.listdir(tmp_path)) == ["channel.json"]


def test_a_backup_made_by_someone_else_meanwhile_is_never_removed(
    monkeypatch, tmp_path
):
    # The backup appears between the existence check and the write: the
    # migration fails and leaves that file alone.
    original = json.dumps({"series": []}).encode("utf-8")
    (tmp_path / "channel.json").write_bytes(original)
    backup = tmp_path / "channel.json.v0.bak"
    real_open = open

    def racing_open(path, mode="r", *args, **kwargs):
        if os.path.abspath(path) == os.path.abspath(backup) and "x" in mode:
            backup.write_bytes(b"someone else's")
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(data_migration, "open", racing_open, raising=False)

    with pytest.raises(FileExistsError):
        migrate_analytics_directory(tmp_path)

    assert backup.read_bytes() == b"someone else's"
    assert (tmp_path / "channel.json").read_bytes() == original


def windows_read_only_rules(monkeypatch, folder):
    """Applies Windows' rules for read-only files inside ``folder`` (#614):
    one can't be deleted, nor be the target of a replace, whatever the
    folder's permissions (on POSIX only the folder's count, and root ignores
    even those). The replace's refusal carries a marker so a test can tell
    it apart from a cleanup's."""

    real_unlink, real_replace = os.unlink, os.replace
    folder = os.path.abspath(folder)

    def read_only(path):
        path = os.path.abspath(path)
        return (
            os.path.dirname(path) == folder
            and os.path.isfile(path)
            and not os.stat(path).st_mode & stat.S_IWRITE
        )

    def unlink(path, *args, **kwargs):
        if read_only(path):
            raise PermissionError(errno.EACCES, "Access is denied", str(path))
        return real_unlink(path, *args, **kwargs)

    def replace(source, target, *args, **kwargs):
        if read_only(target):
            raise PermissionError(errno.EACCES, "replace refused", str(target))
        return real_replace(source, target, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", unlink)
    monkeypatch.setattr(os, "remove", unlink)
    monkeypatch.setattr(os, "replace", replace)


def test_a_read_only_file_on_windows_leaves_no_backup_behind(monkeypatch, tmp_path):
    # The migrated temporary file and the backup both take the source's
    # read-only mode, so the replace fails, and so would deleting either
    # of them. The replace's own error reaches the caller, nothing is left
    # beside the file, and the next start fails for the same reason rather
    # than refusing an existing backup; once the file is writable again it
    # migrates.
    source = tmp_path / "channel.json"
    original = json.dumps({"series": []}).encode("utf-8")
    source.write_bytes(original)
    os.chmod(source, stat.S_IREAD)
    windows_read_only_rules(monkeypatch, tmp_path)
    try:
        for _start in range(2):
            with pytest.raises(PermissionError, match="replace refused"):
                migrate_analytics_directory(tmp_path)
            assert sorted(os.listdir(tmp_path)) == ["channel.json"]
            assert source.read_bytes() == original
            assert not os.stat(source).st_mode & stat.S_IWRITE
    finally:
        os.chmod(source, stat.S_IREAD | stat.S_IWRITE)

    assert migrate_analytics_directory(tmp_path) == 1
    assert json.loads(source.read_text(encoding="utf-8"))["version"] == 1


@pytest.mark.parametrize(
    "refusal",
    [
        PermissionError(errno.EACCES, "Access is denied"),
        OSError(errno.EIO, "I/O error"),
    ],
    ids=["permission", "other"],
)
def test_a_backup_that_cannot_be_removed_is_named_and_the_real_error_raised(
    monkeypatch, tmp_path, caplog, refusal
):
    # The cleanup never replaces the migration's own error, and a backup it
    # can't remove is named with what to do about it.
    source = tmp_path / "channel.json"
    source.write_text(json.dumps({"series": []}), encoding="utf-8")
    backup = tmp_path / "channel.json.v0.bak"
    real_unlink = os.unlink

    def unlink(path, *args, **kwargs):
        if os.path.abspath(path) == os.path.abspath(backup):
            raise refusal
        return real_unlink(path, *args, **kwargs)

    def replace(_source, _target, *args, **kwargs):
        raise OSError(errno.ENOSPC, "replace refused")

    monkeypatch.setattr(os, "unlink", unlink)
    monkeypatch.setattr(os, "remove", unlink)
    monkeypatch.setattr(os, "replace", replace)

    with caplog.at_level(logging.WARNING, logger=data_migration.__name__):
        with pytest.raises(OSError, match="replace refused"):
            migrate_analytics_directory(tmp_path)

    assert sorted(os.listdir(tmp_path)) == ["channel.json", "channel.json.v0.bak"]
    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.name == data_migration.__name__
    ]
    assert len(warnings) == 1
    assert str(backup) in warnings[0]
    assert "remove it by hand" in warnings[0]


def test_a_failed_close_of_the_temporary_descriptor_still_cleans_up(
    monkeypatch, tmp_path
):
    # Opening the temporary file's descriptor fails and closing it fails
    # too: the temporary file and the backup are still removed, and the
    # open's error is the one raised.
    source = tmp_path / "channel.json"
    original = json.dumps({"series": []}).encode("utf-8")
    source.write_bytes(original)
    real_close = os.close
    refused = []

    def fdopen(descriptor, *args, **kwargs):
        refused.append(descriptor)
        raise OSError(errno.EMFILE, "fdopen refused")

    def close(descriptor):
        real_close(descriptor)
        if descriptor in refused:
            raise OSError(errno.EBADF, "close refused")

    monkeypatch.setattr(os, "fdopen", fdopen)
    monkeypatch.setattr(os, "close", close)

    with pytest.raises(OSError, match="fdopen refused"):
        migrate_analytics_directory(tmp_path)

    assert refused
    assert sorted(os.listdir(tmp_path)) == ["channel.json"]
    assert source.read_bytes() == original


# --- dashboard readers --------------------------------------------------------


def watch_reads(monkeypatch, target, lock):
    """Records, for each open of ``target`` and each JSON parse in the
    dashboard module, whether ``lock`` was held."""

    seen = {"open": [], "parse": []}
    real_open = open
    real_loads = json.loads

    def recording_open(path, mode="r", *args, **kwargs):
        if os.path.abspath(path) == os.path.abspath(target):
            seen["open"].append(lock.locked())
        return real_open(path, mode, *args, **kwargs)

    def recording_loads(*args, **kwargs):
        seen["parse"].append(lock.locked())
        return real_loads(*args, **kwargs)

    monkeypatch.setattr(analytics_module, "open", recording_open, raising=False)
    monkeypatch.setattr(analytics_module.json, "loads", recording_loads)
    return seen


def write_streamer_file(analytics, name="alice"):
    path = analytics / f"{name}.json"
    path.write_text(
        json.dumps({"version": 1, "series": [{"x": 1000, "y": 50}]}),
        encoding="utf-8",
    )
    return path


def test_a_streamer_chart_read_holds_the_analytics_lock(monkeypatch, analytics):
    path = write_streamer_file(analytics)
    seen = watch_reads(monkeypatch, path, ANALYTICS_FILE_MUTEX)
    client = AnalyticsServer(password=None).app.test_client()

    response = client.get("/json/alice")

    assert response.status_code == 200
    assert response.get_json()["series"][0]["y"] == 50
    assert seen["open"] == [True]
    assert seen["parse"] and not any(seen["parse"])


def test_a_streamer_summary_read_holds_the_analytics_lock(monkeypatch, analytics):
    path = write_streamer_file(analytics)
    seen = watch_reads(monkeypatch, path, ANALYTICS_FILE_MUTEX)

    summary = analytics_module.get_streamer_summary("alice.json")

    assert summary == {"points": 50, "last_activity": 1000}
    assert seen["open"] == [True]
    assert seen["parse"] and not any(seen["parse"])


def test_now_watching_is_read_under_the_lock_its_replace_holds(monkeypatch, analytics):
    from TwitchChannelPointsMiner.classes.Settings import NOW_WATCHING_FILE_MUTEX

    path = analytics / "now_watching.json"
    path.write_text(json.dumps([{"username": "alice"}]), encoding="utf-8")
    analytics_module.response_cache.clear()
    seen = watch_reads(monkeypatch, path, NOW_WATCHING_FILE_MUTEX)
    client = AnalyticsServer(password=None).app.test_client()

    response = client.get("/now_watching")

    assert response.get_json() == [{"username": "alice"}]
    assert seen["open"] == [True]
    assert seen["parse"] and not any(seen["parse"])


def test_the_now_watching_replace_holds_the_dashboard_lock(monkeypatch, analytics):
    from types import SimpleNamespace

    from TwitchChannelPointsMiner.classes.Settings import NOW_WATCHING_FILE_MUTEX

    twitch = object.__new__(Twitch)
    twitch.analytics_mutex = threading.RLock()
    twitch.drops_report_file_lock = threading.RLock()
    twitch.now_watching_file_lock = threading.Lock()
    twitch.drop_report_state = {}
    twitch.track_drop_item_art = False
    monkeypatch.setattr(Twitch, "_watch_reason", lambda *args, **kwargs: "points")
    target = os.path.abspath(analytics / "now_watching.json")
    held = []
    real_replace = os.replace

    def replace(source, destination, *args, **kwargs):
        if os.path.abspath(destination) == target:
            held.append(NOW_WATCHING_FILE_MUTEX.locked())
        return real_replace(source, destination, *args, **kwargs)

    monkeypatch.setattr(os, "replace", replace)
    streamer = SimpleNamespace(
        username="alice",
        stream=SimpleNamespace(game={"displayName": "Example Game"}),
        channel_points=100,
    )

    twitch._Twitch__save_now_watching_analytics([streamer], [0], lambda i: None)

    assert held == [True]
    assert not NOW_WATCHING_FILE_MUTEX.locked()
    assert json.loads((analytics / "now_watching.json").read_text())[0]["username"] == (
        "alice"
    )


def test_a_streamer_file_that_is_not_utf8_reads_as_unreadable(analytics):
    (analytics / "alice.json").write_bytes(b'{"series": [\xff]}')
    analytics_module.response_cache.clear()
    client = AnalyticsServer(password=None).app.test_client()

    chart = client.get("/json/alice")
    summary = analytics_module.get_streamer_summary("alice.json")

    assert chart.status_code == 500
    assert chart.get_json() == {
        "error": "Analytics data in 'alice.json' could not be read."
    }
    assert summary == {"points": 0, "last_activity": 0}
