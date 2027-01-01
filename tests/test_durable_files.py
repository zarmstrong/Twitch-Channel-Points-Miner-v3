"""Analytics writers put a file's data on disk before renaming it over its
target, and make the rename durable (#608); unreadable files are set aside,
never deleted or overwritten.

``durable_files`` is imported inside the tests that call it directly, so the
writer tests fail on their behaviour, not on the import, where it is missing.
"""

import errno
import json
import os
import stat
import threading
from datetime import datetime
from types import SimpleNamespace

import pytest

from TwitchChannelPointsMiner.classes import Twitch as twitch_module
from TwitchChannelPointsMiner.classes.AnalyticsServer import AnalyticsServer
from TwitchChannelPointsMiner.classes.entities.Streamer import Streamer
from TwitchChannelPointsMiner.classes.Settings import Settings
from TwitchChannelPointsMiner.classes.Twitch import Twitch
from TwitchChannelPointsMiner.data_migration import migrate_analytics_directory
from TwitchChannelPointsMiner.history import journal as journal_module


class DiskOrder:
    """Records os.fsync and os.replace calls (and makes them).

    A file fsync records the descriptor's size and the size of every file in
    `directory` at that moment, so a later replace can be tied to an fsync of
    its source file with all its data (flushed first), on Windows too."""

    def __init__(self, monkeypatch, directory):
        self.directory = os.path.abspath(directory)
        self.events = []
        real_fsync = os.fsync
        real_replace = os.replace

        def fsync(descriptor):
            info = os.fstat(descriptor)
            if stat.S_ISDIR(info.st_mode):
                self.events.append({"kind": "dir-fsync", "stat": info})
            else:
                self.events.append(
                    {"kind": "fsync", "size": info.st_size, "files": self._sizes()}
                )
            return real_fsync(descriptor)

        def replace(source, target, *args, **kwargs):
            self.events.append(
                {
                    "kind": "replace",
                    "source": os.path.abspath(source),
                    "target": os.path.abspath(target),
                    "size": os.path.getsize(source),
                }
            )
            return real_replace(source, target, *args, **kwargs)

        monkeypatch.setattr(os, "fsync", fsync)
        monkeypatch.setattr(os, "replace", replace)

    def _sizes(self):
        sizes = {}
        for name in os.listdir(self.directory):
            path = os.path.join(self.directory, name)
            if os.path.isfile(path):
                sizes[path] = os.path.getsize(path)
        return sizes

    def assert_durable(self, target):
        target = os.path.abspath(target)
        replaces = [
            index
            for index, event in enumerate(self.events)
            if event["kind"] == "replace" and event["target"] == target
        ]
        assert replaces, f"nothing was replaced into {target}"
        index = replaces[-1]
        replaced = self.events[index]
        assert replaced["size"] > 0
        # The temporary file was fsynced, with all its data, before the
        # replace.
        assert any(
            event["kind"] == "fsync"
            and event["files"].get(replaced["source"]) == event["size"]
            and event["size"] == replaced["size"]
            for event in self.events[:index]
        ), f"{replaced['source']} was not fsynced before it replaced {target}"
        if os.name != "nt":
            # And the directory after it, so the rename is on disk too.
            parent = os.stat(os.path.dirname(target))
            assert any(
                event["kind"] == "dir-fsync" and os.path.samestat(event["stat"], parent)
                for event in self.events[index + 1 :]
            ), f"{os.path.dirname(target)} was not fsynced after the replace"


@pytest.fixture
def analytics(monkeypatch, tmp_path):
    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)
    monkeypatch.setattr(Settings, "enable_analytics", True, raising=False)
    return tmp_path


@pytest.fixture
def twitch(analytics):
    twitch = object.__new__(Twitch)
    twitch.analytics_mutex = threading.RLock()
    twitch.drops_report_file_lock = threading.RLock()
    twitch.now_watching_file_lock = threading.Lock()
    twitch.drop_report_state = {}
    twitch.track_drop_item_art = False
    return twitch


def save_progress(twitch, drop_id="d"):
    twitch._Twitch__save_drop_claim_analytics(
        SimpleNamespace(
            id=drop_id,
            name=f"Reward {drop_id}",
            benefit=f"Benefit {drop_id}",
            current_minutes_watched=10,
            minutes_required=60,
            percentage_progress=16,
            # Before the awards the tests list (2026-12-01).
            start_at=datetime(2026, 11, 1),
            end_at=None,
            item_art_url=None,
        ),
        streamer_username="streamer",
        status="in_progress",
        campaign_name_override="Campaign",
        category_name_override="Example Game",
    )


# --- every analytics writer -------------------------------------------------


def test_streamer_analytics_write_is_durable(monkeypatch, analytics):
    streamer = Streamer("channel")
    streamer.channel_points = 100
    streamer.persistent_series()  # an existing file, as usually
    order = DiskOrder(monkeypatch, analytics)

    streamer.persistent_series()

    order.assert_durable(analytics / "channel.json")
    assert not (analytics / "channel.json.temp").exists()


def test_now_watching_write_is_not_fsynced(monkeypatch, analytics, twitch):
    # Only the dashboard reads now_watching.json and the next watch cycle
    # rewrites it, so the minute watcher doesn't wait for a disk flush before
    # its stream polls (review loop round 2). Still written through a
    # temporary file.
    monkeypatch.setattr(Twitch, "_watch_reason", lambda *args, **kwargs: "points")
    streamer = SimpleNamespace(
        username="streamer",
        stream=SimpleNamespace(game={"displayName": "Example Game"}),
        channel_points=100,
    )
    order = DiskOrder(monkeypatch, analytics)

    twitch._Twitch__save_now_watching_analytics([streamer], [0], lambda i: None)

    assert [event["kind"] for event in order.events] == ["replace"]
    assert order.events[0]["source"] == os.path.abspath(
        analytics / "now_watching.json.temp"
    )
    assert json.loads((analytics / "now_watching.json").read_text())[0]["username"] == (
        "streamer"
    )


def test_drops_report_row_write_is_durable(monkeypatch, analytics, twitch):
    save_progress(twitch, "first")
    order = DiskOrder(monkeypatch, analytics)

    save_progress(twitch, "second")

    order.assert_durable(analytics / "drops_by_category.json")


def test_awarded_drops_reconcile_write_is_durable(monkeypatch, analytics, twitch):
    save_progress(twitch, "d")
    order = DiskOrder(monkeypatch, analytics)

    assert (
        twitch._Twitch__reconcile_awarded_game_event_drops(
            {
                "dropCampaignsInProgress": [],
                "gameEventDrops": [
                    {"name": "Reward d", "lastAwardedAt": "2026-12-01T00:00:00Z"}
                ],
            }
        )
        == 1
    )

    order.assert_durable(analytics / "drops_by_category.json")


def test_finished_report_rows_write_is_durable(monkeypatch, analytics, twitch):
    save_progress(twitch, "d")
    order = DiskOrder(monkeypatch, analytics)

    def finish(row):
        row["status"] = "captured"
        return True

    Twitch._Twitch__finish_report_file_rows(finish)

    order.assert_durable(analytics / "drops_by_category.json")
    data = json.loads((analytics / "drops_by_category.json").read_text())
    assert [row["status"] for row in data["drops"]] == ["captured"]


def test_analytics_migration_write_is_durable(monkeypatch, tmp_path):
    (tmp_path / "channel.json").write_text(
        json.dumps({"series": [{"x": 1, "y": 10}]}), encoding="utf-8"
    )
    order = DiskOrder(monkeypatch, tmp_path)

    assert migrate_analytics_directory(tmp_path) == 1

    order.assert_durable(tmp_path / "channel.json")


def test_dashboard_prefs_write_is_flushed_in_place(monkeypatch, analytics):
    # Written in place (a temporary file and a replace would fail for a file
    # bind-mounted on its own or under a read-only folder, review loop round
    # 4), and fsynced with all its data.
    prefs = analytics / "dashboard_prefs.json"
    prefs.write_text(json.dumps({"annotations": "x" * 50}), encoding="utf-8")
    order = DiskOrder(monkeypatch, analytics)
    client = AnalyticsServer(password=None).app.test_client()

    response = client.post(
        "/dashboard_prefs", json={"key": "annotations", "value": None}
    )

    assert response.status_code == 200
    assert json.loads(prefs.read_text(encoding="utf-8")) == {}
    assert not [event for event in order.events if event["kind"] == "replace"]
    assert any(
        event["kind"] == "fsync"
        and event["files"].get(os.path.abspath(prefs)) == event["size"] == 2
        for event in order.events
    )
    assert sorted(os.listdir(analytics)) == ["dashboard_prefs.json"]


def test_history_journal_atomic_write_is_durable(monkeypatch, tmp_path):
    order = DiskOrder(monkeypatch, tmp_path)

    journal_module.write_atomic(str(tmp_path / "imported"), "segment\n")

    order.assert_durable(tmp_path / "imported")
    assert (tmp_path / "imported").read_text(encoding="utf-8") == "segment\n"


# --- failures ---------------------------------------------------------------


@pytest.mark.skipif(os.name == "nt", reason="directories are not fsynced on Windows")
def test_a_refused_directory_fsync_does_not_fail_the_write(monkeypatch, analytics):
    real_fsync = os.fsync
    refused = []

    def fsync(descriptor):
        if stat.S_ISDIR(os.fstat(descriptor).st_mode):
            refused.append(descriptor)
            raise OSError("not supported on this mount")
        return real_fsync(descriptor)

    monkeypatch.setattr(os, "fsync", fsync)
    streamer = Streamer("channel")
    streamer.channel_points = 100

    streamer.persistent_series()

    assert refused
    payload = json.loads((analytics / "channel.json").read_text(encoding="utf-8"))
    assert [entry["y"] for entry in payload["series"]] == [100]


def test_a_failed_streamer_write_keeps_the_previous_file_and_warns_once(
    monkeypatch, analytics, caplog
):
    # A failed fsync (or write) of a streamer's file doesn't raise: its
    # caller, a points payout on the PubSub thread, would skip its accounting
    # (review loop round 3). The file isn't replaced either, as its data may
    # never reach the disk (round 4). Warned once, then at DEBUG.
    import logging

    from TwitchChannelPointsMiner import durable_files

    monkeypatch.setattr(durable_files, "_failed_write_logged", False, raising=False)
    streamer = Streamer("channel")
    streamer.channel_points = 100
    streamer.persistent_series()
    before = (analytics / "channel.json").read_bytes()
    real_fsync = os.fsync

    def fsync(descriptor):
        if stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise OSError(5, "disk gone")
        return real_fsync(descriptor)

    monkeypatch.setattr(os, "fsync", fsync)

    with caplog.at_level(logging.DEBUG, logger=durable_files.__name__):
        streamer.channel_points = 200
        streamer.persistent_series()
        streamer.channel_points = 300
        streamer.persistent_series()

    assert (analytics / "channel.json").read_bytes() == before
    assert not (analytics / "channel.json.temp").exists()
    failures = [
        record.levelname
        for record in caplog.records
        if record.name == durable_files.__name__ and "disk gone" in record.getMessage()
    ]
    assert failures == ["WARNING", "DEBUG"]


@pytest.mark.parametrize(
    "content",
    [b"", b"[]", b'{"series": {}}'],
    ids=["empty", "not-an-object", "series-not-a-list"],
)
def test_a_streamer_file_that_cannot_be_set_aside_is_kept_and_skipped(
    monkeypatch, analytics, caplog, content
):
    # An unreadable streamer file that can't be moved aside (EBUSY for a
    # file bind-mounted on its own, EACCES under a read-only folder) keeps
    # its bytes and only this entry is skipped: the payout's accounting goes
    # on (klept0's review of #610).
    import logging

    from TwitchChannelPointsMiner import durable_files

    monkeypatch.setattr(durable_files, "_failed_write_logged", False, raising=False)
    streamer = Streamer("alpha")
    streamer.channel_points = 10
    (analytics / "alpha.json").write_bytes(content)

    def busy(*_args, **_kwargs):
        raise OSError(errno.EBUSY, "Device or resource busy")

    monkeypatch.setattr(durable_files.os, "replace", busy)

    with caplog.at_level(logging.DEBUG, logger=durable_files.__name__):
        streamer.persistent_series(event_type="WATCH")

    assert (analytics / "alpha.json").read_bytes() == content
    assert sorted(os.listdir(analytics)) == ["alpha.json"]
    assert [
        record.levelname
        for record in caplog.records
        if record.name == durable_files.__name__
        and "Device or resource busy" in record.getMessage()
    ] == ["WARNING"]


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(OSError(errno.EACCES, "Permission denied"), id="open-eacces"),
        pytest.param(OSError(errno.EIO, "Input/output error"), id="read-eio"),
    ],
)
def test_a_streamer_file_that_cannot_be_read_is_kept_and_skipped(
    monkeypatch, analytics, caplog, error
):
    # A disk that refuses to open or read the streamer's current file (a
    # permission change on the mounted folder, a failing disk) doesn't raise
    # into the payout handler, which would skip its accounting (#613). The
    # file keeps its bytes and only this entry is skipped, warned once.
    import builtins
    import logging

    from TwitchChannelPointsMiner import durable_files
    from TwitchChannelPointsMiner.classes.entities import Streamer as streamer_module

    monkeypatch.setattr(durable_files, "_failed_write_logged", False, raising=False)
    streamer = Streamer("gamma")
    streamer.channel_points = 10
    streamer.persistent_series(event_type="WATCH")
    target = analytics / "gamma.json"
    before = target.read_bytes()
    real_open = builtins.open
    refused = []

    class RefusingFile:
        def __init__(self, handle):
            self._handle = handle

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._handle.close()
            return False

        def read(self, *_args):
            refused.append("read")
            raise error

    def fake_open(file, mode="r", *args, **kwargs):
        if os.fspath(file) == str(target) and "r" in mode:
            if error.errno == errno.EACCES:
                refused.append("open")
                raise error
            return RefusingFile(real_open(file, mode, *args, **kwargs))
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(streamer_module, "open", fake_open, raising=False)

    with caplog.at_level(logging.DEBUG, logger=durable_files.__name__):
        streamer.channel_points = 20
        streamer.persistent_series(event_type="WATCH")
        streamer.channel_points = 30
        streamer.persistent_series(event_type="WATCH")

    assert refused == (["open"] * 2 if error.errno == errno.EACCES else ["read"] * 2)
    assert target.read_bytes() == before
    assert sorted(os.listdir(analytics)) == ["gamma.json"]
    assert [
        record.levelname
        for record in caplog.records
        if record.name == durable_files.__name__
        and error.strerror in record.getMessage()
    ] == ["WARNING", "DEBUG"]


def test_a_failed_fsync_fails_the_other_writers_like_a_failed_write(
    monkeypatch, analytics, twitch
):
    # The Drops report's writers keep their callers' retry on a failed write
    # (an earned reward's row is written again with the next listing), so a
    # failed fsync reaches them as one, and the file isn't replaced.
    from TwitchChannelPointsMiner.durable_files import NotFlushed

    save_progress(twitch, "first")
    before = (analytics / "drops_by_category.json").read_bytes()
    real_fsync = os.fsync

    def fsync(descriptor):
        if stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise OSError(5, "Input/output error")
        return real_fsync(descriptor)

    monkeypatch.setattr(os, "fsync", fsync)

    with pytest.raises(NotFlushed, match="Input/output error"):
        save_progress(twitch, "second")

    assert (analytics / "drops_by_category.json").read_bytes() == before


def _reconcile_awarded(twitch):
    twitch._Twitch__reconcile_awarded_game_event_drops(
        {
            "dropCampaignsInProgress": [],
            "gameEventDrops": [
                {"name": "Reward first", "lastAwardedAt": "2026-12-01T00:00:00Z"}
            ],
        }
    )


def _finish_rows(twitch):
    def finish(row):
        row["status"] = "captured"
        return True

    Twitch._Twitch__finish_report_file_rows(finish)


@pytest.mark.parametrize(
    "write, target",
    [
        (lambda twitch, _: save_progress(twitch, "second"), "drops_by_category.json"),
        (lambda twitch, _: _reconcile_awarded(twitch), "drops_by_category.json"),
        (lambda twitch, _: _finish_rows(twitch), "drops_by_category.json"),
        (
            lambda _, folder: journal_module.write_atomic(
                str(folder / "imported"), "segment\n"
            ),
            "imported",
        ),
    ],
    ids=["report-row", "awarded-reconcile", "finished-rows", "journal"],
)
def test_a_failed_fsync_leaves_no_temporary_file(
    monkeypatch, analytics, twitch, write, target
):
    # The writers that raise on a failed write remove their temporary file
    # too, as the streamer and now-watching writers do (JMeta0's review of
    # #610), and the target keeps its previous version.
    from TwitchChannelPointsMiner.durable_files import NotFlushed

    save_progress(twitch, "first")
    (analytics / "imported").write_text("earlier\n", encoding="utf-8")
    before = sorted(os.listdir(analytics))
    previous = (analytics / target).read_bytes()
    real_fsync = os.fsync

    def fsync(descriptor):
        if stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise OSError(5, "Input/output error")
        return real_fsync(descriptor)

    monkeypatch.setattr(os, "fsync", fsync)

    with pytest.raises(NotFlushed, match="Input/output error"):
        write(twitch, analytics)

    assert sorted(os.listdir(analytics)) == before
    assert (analytics / target).read_bytes() == previous


def test_a_failed_flush_still_fails_the_write(tmp_path):
    from TwitchChannelPointsMiner import durable_files

    class Handle:
        name = "x"

        def flush(self):
            raise OSError(28, "No space left on device")

        def fileno(self):
            raise AssertionError("fsynced after a failed flush")

    with pytest.raises(OSError, match="No space left"):
        durable_files.flush_to_disk(Handle())


def test_a_failed_dashboard_prefs_write_returns_500(monkeypatch, analytics):
    from TwitchChannelPointsMiner.classes import AnalyticsServer as analytics_module

    prefs = analytics / "dashboard_prefs.json"
    prefs.write_text(json.dumps({"dark-mode": "true"}), encoding="utf-8")
    real_open = open

    def read_only_open(path, mode="r", *args, **kwargs):
        if "w" in mode:
            raise PermissionError(13, "read-only", str(path))
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(analytics_module, "open", read_only_open, raising=False)
    client = AnalyticsServer(password=None).app.test_client()

    response = client.post(
        "/dashboard_prefs", json={"key": "dark-mode", "value": "false"}
    )

    assert response.status_code == 500
    assert response.get_json() == {"error": "Unable to save preference."}
    assert json.loads(prefs.read_text(encoding="utf-8")) == {"dark-mode": "true"}


def test_a_page_render_reading_the_prefs_waits_for_a_save(monkeypatch, analytics):
    # The save rewrites dashboard_prefs.json in place, so a page render
    # (index) reading it meanwhile could read it half-written; the read and
    # the save are serialised by DASHBOARD_PREFS_LOCK (review rounds 1-2).
    from TwitchChannelPointsMiner.classes import AnalyticsServer as analytics_module

    prefs = analytics / "dashboard_prefs.json"
    prefs.write_text(json.dumps({"dark-mode": "true"}), encoding="utf-8")
    target = os.path.abspath(prefs)
    real_open = open
    reader_holds_file = threading.Event()
    release_reader = threading.Event()
    results = {}

    class Handle:
        def __init__(self, handle):
            self._handle = handle

        def read(self, *args):
            if threading.current_thread() is reader:
                reader_holds_file.set()
                # Only the test releases it (in a finally): a timeout here
                # would let the reader close the file before the save starts.
                release_reader.wait()
            return self._handle.read(*args)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return self._handle.__exit__(*exc)

    def fake_open(path, mode="r", *args, **kwargs):
        handle = real_open(path, mode, *args, **kwargs)
        if "r" in mode and os.path.abspath(path) == target:
            return Handle(handle)
        return handle

    monkeypatch.setattr(analytics_module, "open", fake_open, raising=False)
    client = AnalyticsServer(password=None).app.test_client()
    saver_blocked = threading.Event()
    # Set when the saver blocks on the lock, or ends without having to: the
    # test waits on it instead of polling with a real sleep.
    saver_settled = threading.Event()

    class ObservedLock:
        """The prefs lock, noting when the saver has to wait for it."""

        def __init__(self):
            self._lock = threading.Lock()

        def acquire(self, blocking=True, timeout=-1):
            if self._lock.acquire(False):
                return True
            if threading.current_thread() is saver:
                saver_blocked.set()
                saver_settled.set()
            return self._lock.acquire(blocking, timeout)

        def release(self):
            self._lock.release()

        def __enter__(self):
            self.acquire()
            return self

        def __exit__(self, *exc):
            self.release()

    monkeypatch.setattr(
        analytics_module, "DASHBOARD_PREFS_LOCK", ObservedLock(), raising=False
    )

    def read():
        results["read"] = analytics_module.read_dashboard_prefs()

    def save():
        try:
            results["save"] = client.post(
                "/dashboard_prefs", json={"key": "dark-mode", "value": "false"}
            )
        finally:
            saver_settled.set()

    reader = threading.Thread(target=read, daemon=True)
    saver = threading.Thread(target=save, daemon=True)
    try:
        reader.start()
        assert reader_holds_file.wait(5)
        saver.start()
        # The save must wait for the prefs lock while the reader still has
        # the file open, rather than rewrite it under the reader.
        assert saver_settled.wait(5), "the save neither waited nor ended"
        waited = saver_blocked.is_set()
    finally:
        release_reader.set()
    reader.join(5)
    saver.join(5)

    assert waited, "the save rewrote the file while a page render read it"
    assert not reader.is_alive() and not saver.is_alive()
    assert results["read"] == {"dark-mode": "true"}
    assert results["save"].status_code == 200
    assert json.loads(prefs.read_text(encoding="utf-8")) == {"dark-mode": "false"}


@pytest.mark.parametrize("code", ["EINVAL", "EOPNOTSUPP"])
def test_a_file_system_that_cannot_fsync_still_takes_the_writes(
    monkeypatch, analytics, tmp_path, caplog, code
):
    # A mount that writes and renames files but refuses fsync (review loop
    # round 2): the writes still succeed, at startup and at runtime, and
    # nothing is logged for it.
    import errno
    import logging

    from TwitchChannelPointsMiner import durable_files

    monkeypatch.setattr(durable_files, "_failed_write_logged", False, raising=False)
    real_fsync = os.fsync

    def fsync(descriptor):
        if stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise OSError(getattr(errno, code), "not supported")
        return real_fsync(descriptor)

    monkeypatch.setattr(os, "fsync", fsync)
    streamer = Streamer("channel")
    streamer.channel_points = 100

    with caplog.at_level(logging.DEBUG, logger=durable_files.__name__):
        streamer.persistent_series()

    payload = json.loads((analytics / "channel.json").read_text(encoding="utf-8"))
    assert [entry["y"] for entry in payload["series"]] == [100]
    assert not (analytics / "channel.json.temp").exists()
    assert not [r for r in caplog.records if r.name == durable_files.__name__]

    legacy = tmp_path / "legacy"
    legacy.mkdir()
    (legacy / "old.json").write_text(json.dumps({"series": []}), encoding="utf-8")
    assert migrate_analytics_directory(legacy) == 1


def test_a_page_render_does_not_wait_for_a_streamer_analytics_write(analytics):
    # Reading the prefs takes their own lock, not ANALYTICS_FILE_MUTEX, which
    # a streamer's analytics write holds across its read, write and fsyncs
    # (review round 2).
    from TwitchChannelPointsMiner.classes import AnalyticsServer as analytics_module
    from TwitchChannelPointsMiner.classes.Settings import ANALYTICS_FILE_MUTEX

    (analytics / "dashboard_prefs.json").write_text(
        json.dumps({"dark-mode": "true"}), encoding="utf-8"
    )
    results = {}

    def read():
        results["read"] = analytics_module.read_dashboard_prefs()

    reader = threading.Thread(target=read, daemon=True)
    with ANALYTICS_FILE_MUTEX:  # a streamer write in progress
        reader.start()
        reader.join(2)
        finished_while_held = not reader.is_alive()
    reader.join(5)

    assert finished_while_held
    assert results["read"] == {"dark-mode": "true"}


# --- the helpers --------------------------------------------------------------


def test_flush_to_disk_flushes_before_the_fsync(monkeypatch, tmp_path):
    from TwitchChannelPointsMiner import durable_files

    sizes = []
    real_fsync = os.fsync
    monkeypatch.setattr(
        os,
        "fsync",
        lambda descriptor: (
            sizes.append(os.fstat(descriptor).st_size),
            real_fsync(descriptor),
        )[1],
    )
    with open(tmp_path / "file", "w", encoding="utf-8") as handle:
        handle.write("data")
        durable_files.flush_to_disk(handle)

    assert sizes == [4]


def test_fsync_directory_ignores_errors(monkeypatch, tmp_path):
    from TwitchChannelPointsMiner import durable_files

    durable_files.fsync_directory(tmp_path)
    durable_files.fsync_directory(tmp_path / "missing")

    def refuse(*args, **kwargs):
        raise OSError("refused")

    monkeypatch.setattr(durable_files, "_directories_can_be_opened", lambda: True)
    monkeypatch.setattr(os, "open", refuse)
    durable_files.fsync_directory(tmp_path)


def test_fsync_directory_is_skipped_on_windows(monkeypatch):
    from TwitchChannelPointsMiner import durable_files

    opened = []

    def record(*args, **kwargs):
        opened.append(args)
        raise OSError("not expected")

    monkeypatch.setattr(os, "open", record)
    monkeypatch.setattr(os, "fsync", record)
    # Only os.name: the check reads it on each call. Restored at once, before
    # anything else (pathlib, tmp_path) can see it.
    with monkeypatch.context() as patched:
        patched.setattr(durable_files.os, "name", "nt")
        durable_files.fsync_directory("analytics")

    assert opened == []


def test_set_aside_never_overwrites_an_earlier_set_aside_file(monkeypatch, tmp_path):
    from TwitchChannelPointsMiner import durable_files

    monkeypatch.setattr(durable_files, "_utc_stamp", lambda: "20261221T000000Z")
    path = tmp_path / "channel.json"
    moved = []
    for content in (b"", b"\x00\x00", b'{"series": ['):
        path.write_bytes(content)
        moved.append(durable_files.set_aside_unreadable(path))

    assert [aside.name for aside in moved] == [
        "channel.json.invalid-20261221T000000Z.bak",
        "channel.json.invalid-20261221T000000Z-1.bak",
        "channel.json.invalid-20261221T000000Z-2.bak",
    ]
    assert [aside.read_bytes() for aside in moved] == [
        b"",
        b"\x00\x00",
        b'{"series": [',
    ]
    assert not path.exists()
    assert not any(aside.name.endswith(".json") for aside in moved)


def test_set_aside_name_has_a_utc_stamp(tmp_path):
    from TwitchChannelPointsMiner import durable_files

    path = tmp_path / "now_watching.json"
    path.write_bytes(b"")

    aside = durable_files.set_aside_unreadable(str(path))

    assert aside.parent == tmp_path
    prefix, stamp = aside.name[: -len(".bak")].split(".invalid-")
    assert prefix == "now_watching.json"
    assert len(stamp) == len("20261221T000000Z") and stamp.endswith("Z")
    assert stamp[8] == "T" and stamp.replace("T", "").replace("Z", "").isdigit()
