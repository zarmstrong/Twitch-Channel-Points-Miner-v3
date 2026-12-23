import json
import os
import stat

import pytest

from TwitchChannelPointsMiner.TwitchChannelPointsMiner import _migrate_analytics_data
from TwitchChannelPointsMiner.classes.Settings import Settings
from TwitchChannelPointsMiner.classes.entities.Streamer import Streamer
from TwitchChannelPointsMiner.data_migration import (
    ANALYTICS_DATA_VERSION,
    DataMigrationError,
    migrate_analytics_directory,
)


def test_migrate_analytics_directory_versions_existing_files(tmp_path):
    streamer_file = tmp_path / "channel.json"
    drops_file = tmp_path / "drops_by_category.json"
    streamer_payload = {"series": [{"x": 1, "y": 10}]}
    drops_payload = {"drops": [{"drop_id": "one"}]}
    streamer_file.write_text(json.dumps(streamer_payload), encoding="utf-8")
    drops_file.write_text(json.dumps(drops_payload), encoding="utf-8")
    streamer_file.chmod(0o640)

    assert migrate_analytics_directory(tmp_path) == 2

    assert json.loads(streamer_file.read_text(encoding="utf-8")) == {
        **streamer_payload,
        "version": ANALYTICS_DATA_VERSION,
    }
    assert json.loads(drops_file.read_text(encoding="utf-8")) == {
        **drops_payload,
        "version": ANALYTICS_DATA_VERSION,
    }
    assert (
        json.loads((tmp_path / "channel.json.v0.bak").read_text(encoding="utf-8"))
        == streamer_payload
    )
    # Windows has no POSIX permission bits; chmod only toggles read-only.
    if os.name == "posix":
        assert stat.S_IMODE(streamer_file.stat().st_mode) == 0o640
    assert migrate_analytics_directory(tmp_path) == 0


def test_migrate_analytics_directory_skips_now_watching_file(tmp_path):
    now_watching_file = tmp_path / "now_watching.json"
    now_watching_file.write_text(
        json.dumps([{"username": "alice", "reason": "points"}]), encoding="utf-8"
    )

    assert migrate_analytics_directory(tmp_path) == 0

    assert json.loads(now_watching_file.read_text(encoding="utf-8")) == [
        {"username": "alice", "reason": "points"}
    ]


def test_migrate_analytics_directory_skips_dashboard_prefs_file(tmp_path):
    # Reproduces a real crash: dashboard_prefs.json is rewritten wholesale
    # (never carrying a "version" field) every time a dashboard preference
    # changes - see AnalyticsServer.dashboard_prefs(). If this file were
    # ever versioned, the very first migration would leave a
    # dashboard_prefs.json.v0.bak backup behind; the next preference change
    # then resets the live file back to "no version field" (a wholesale
    # rewrite, not a migration), so the *next* launch would see it as
    # unmigrated again, collide with that already-existing backup, and
    # raise - stopping the app on every subsequent launch. Must be skipped
    # entirely, the same as now_watching.json, regardless of how many times
    # it's been rewritten or what backups already exist beside it.
    prefs_file = tmp_path / "dashboard_prefs.json"
    prefs_file.write_text(json.dumps({"dark-mode": "false"}), encoding="utf-8")
    (tmp_path / "dashboard_prefs.json.v0.bak").write_text(
        json.dumps({"dark-mode": "true"}), encoding="utf-8"
    )

    assert migrate_analytics_directory(tmp_path) == 0

    assert json.loads(prefs_file.read_text(encoding="utf-8")) == {"dark-mode": "false"}


def test_migrate_analytics_directory_rejects_future_versions(tmp_path):
    path = tmp_path / "channel.json"
    path.write_text(
        json.dumps({"version": ANALYTICS_DATA_VERSION + 1}), encoding="utf-8"
    )

    with pytest.raises(DataMigrationError, match="unsupported version"):
        migrate_analytics_directory(tmp_path)


def test_analytics_startup_reports_migration_errors_with_context(tmp_path):
    path = tmp_path / "channel.json"
    path.write_text(
        json.dumps({"version": ANALYTICS_DATA_VERSION + 1}), encoding="utf-8"
    )

    with pytest.raises(
        RuntimeError,
        match=r"Unable to migrate analytics data in .*unsupported version",
    ) as raised:
        _migrate_analytics_data(tmp_path)

    assert isinstance(raised.value.__cause__, DataMigrationError)


def test_migrate_analytics_directory_skips_symlinks(tmp_path):
    external = tmp_path / "external-data"
    external.mkdir()
    target = external / "private.json"
    original = {"series": [{"x": 1, "y": 10}]}
    target.write_text(json.dumps(original), encoding="utf-8")
    link = tmp_path / "linked.json"
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("Creating symlinks is not supported in this environment")

    assert migrate_analytics_directory(tmp_path) == 0

    assert json.loads(target.read_text(encoding="utf-8")) == original
    assert not (tmp_path / "linked.json.v0.bak").exists()


def test_migrate_analytics_directory_rejects_symlinked_root(tmp_path):
    target = tmp_path / "external-analytics"
    target.mkdir()
    link = tmp_path / "analytics"
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("Creating symlinks is not supported in this environment")

    with pytest.raises(DataMigrationError, match="symlinked analytics directory"):
        migrate_analytics_directory(link)


def test_analytics_migration_does_not_follow_predictable_temporary_symlink(tmp_path):
    path = tmp_path / "channel.json"
    path.write_text(json.dumps({"series": []}), encoding="utf-8")
    external = tmp_path / "external.txt"
    external.write_text("do not overwrite", encoding="utf-8")
    predictable = tmp_path / "channel.json.migrating"
    try:
        predictable.symlink_to(external)
    except OSError:
        pytest.skip("Creating symlinks is not supported in this environment")

    assert migrate_analytics_directory(tmp_path) == 1
    assert external.read_text(encoding="utf-8") == "do not overwrite"
    assert predictable.is_symlink()


def test_new_streamer_analytics_include_version(tmp_path):
    Settings.analytics_path = str(tmp_path)
    streamer = Streamer("channel")
    streamer.channel_points = 100

    streamer.persistent_series()

    payload = json.loads((tmp_path / "channel.json").read_text(encoding="utf-8"))
    assert payload["version"] == ANALYTICS_DATA_VERSION
    assert payload["series"][0]["y"] == 100


def test_streamer_analytics_do_not_share_default_series_data(tmp_path):
    Settings.analytics_path = str(tmp_path)
    streamer = Streamer("channel")
    streamer.channel_points = 100

    streamer.persistent_series(event_type="Watch")
    streamer.channel_points = 200
    streamer.persistent_series(event_type=None)

    series = json.loads((tmp_path / "channel.json").read_text(encoding="utf-8"))[
        "series"
    ]
    assert series[0]["z"] == "Watch"
    assert series[1]["y"] == 200
    assert "z" not in series[1]


# What an unclean shutdown leaves of a file being written (#608): empty, NUL
# filled, cut short, or bytes that aren't UTF-8.
UNREADABLE_CONTENTS = {
    "empty": b"",
    "nul-filled": b"\x00" * 64,
    "truncated": b'{"series": [',
    "invalid-utf8": b"\xff\xfe{",
}


def set_aside_files(directory, name):
    return sorted(directory.glob(f"{name}.invalid-*.bak"))


def warning_messages(caplog):
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelname == "WARNING"
    ]


@pytest.mark.parametrize(
    "content", UNREADABLE_CONTENTS.values(), ids=UNREADABLE_CONTENTS.keys()
)
def test_unreadable_analytics_file_is_set_aside_and_the_others_still_migrate(
    tmp_path, caplog, content
):
    broken = tmp_path / "broken.json"
    broken.write_bytes(content)
    other = tmp_path / "other.json"
    other.write_text(json.dumps({"series": [{"x": 1, "y": 10}]}), encoding="utf-8")

    with caplog.at_level("WARNING"):
        assert migrate_analytics_directory(tmp_path) == 1

    assert not broken.exists()
    (aside,) = set_aside_files(tmp_path, "broken.json")
    assert aside.read_bytes() == content
    assert json.loads(other.read_text(encoding="utf-8"))["version"] == (
        ANALYTICS_DATA_VERSION
    )
    (warning,) = warning_messages(caplog)
    assert str(broken) in warning and str(aside) in warning
    assert "recreated" in warning


def test_set_aside_analytics_files_are_kept_and_not_migrated_again(
    monkeypatch, tmp_path
):
    from TwitchChannelPointsMiner import durable_files

    monkeypatch.setattr(durable_files, "_utc_stamp", lambda: "20261221T000000Z")
    broken = tmp_path / "broken.json"
    broken.write_bytes(b"")
    assert migrate_analytics_directory(tmp_path) == 0
    # Emptied again within the same second: the first copy is kept.
    broken.write_bytes(b"\x00\x00")
    assert migrate_analytics_directory(tmp_path) == 0

    first = tmp_path / "broken.json.invalid-20261221T000000Z.bak"
    second = tmp_path / "broken.json.invalid-20261221T000000Z-1.bak"
    assert (first.read_bytes(), second.read_bytes()) == (b"", b"\x00\x00")
    before = sorted(path.name for path in tmp_path.iterdir())

    assert migrate_analytics_directory(tmp_path) == 0

    assert sorted(path.name for path in tmp_path.iterdir()) == before
    assert (first.read_bytes(), second.read_bytes()) == (b"", b"\x00\x00")


def test_analytics_startup_does_not_fail_on_an_empty_file(tmp_path):
    (tmp_path / "channel.json").write_bytes(b"")
    (tmp_path / "now_watching.json").write_bytes(b"")

    assert _migrate_analytics_data(tmp_path) == 0

    assert len(set_aside_files(tmp_path, "channel.json")) == 1
    # Not migrated, so not read: rewritten wholesale by its next write.
    assert (tmp_path / "now_watching.json").read_bytes() == b""


def test_unreadable_analytics_file_that_cannot_be_moved_still_stops_startup(
    monkeypatch, tmp_path
):
    (tmp_path / "channel.json").write_bytes(b"")

    def refuse(source, target, *args, **kwargs):
        raise OSError("read-only file system")

    monkeypatch.setattr(os, "replace", refuse)

    with pytest.raises(DataMigrationError, match="unable to move it aside"):
        migrate_analytics_directory(tmp_path)
    assert (tmp_path / "channel.json").read_bytes() == b""


@pytest.mark.parametrize("name", ["channel.json", "drops_by_category.json"])
@pytest.mark.parametrize("content", ["[]", "null", "5", '"text"'])
def test_non_object_analytics_file_is_set_aside_at_startup(
    tmp_path, caplog, content, name
):
    # Valid JSON of another shape is treated like undecodable content (#620):
    # it used to stop the miner.
    broken = tmp_path / name
    broken.write_text(content, encoding="utf-8")
    other = tmp_path / "other.json"
    other.write_text(json.dumps({"series": [{"x": 1, "y": 10}]}), encoding="utf-8")

    with caplog.at_level("WARNING"):
        assert _migrate_analytics_data(tmp_path) == 1

    assert not broken.exists()
    (aside,) = set_aside_files(tmp_path, name)
    assert aside.read_text(encoding="utf-8") == content
    assert json.loads(other.read_text(encoding="utf-8"))["version"] == (
        ANALYTICS_DATA_VERSION
    )
    (warning,) = warning_messages(caplog)
    assert str(broken) in warning and str(aside) in warning
    assert "not a JSON object" in warning


def test_startup_leaves_a_list_of_the_wrong_type_to_the_next_write(
    monkeypatch, tmp_path
):
    # Such a file never stopped the miner. Moving it at startup would, where
    # it can't be moved (bind-mounted on its own), so only the write does.
    content = {"version": ANALYTICS_DATA_VERSION, "series": {}}
    path = tmp_path / "channel.json"
    path.write_text(json.dumps(content), encoding="utf-8")

    def refuse(source, target, *args, **kwargs):
        raise OSError("device or resource busy")

    monkeypatch.setattr(os, "replace", refuse)

    assert _migrate_analytics_data(tmp_path) == 0
    assert json.loads(path.read_text(encoding="utf-8")) == content


# Valid JSON a chart entry or an annotation can't be added to (#620).
WRONG_SHAPES = {
    "list": "[]",
    "null": "null",
    "number": "5",
    "text": '"series"',
    "series-object": '{"version": 1, "series": {}}',
    "series-null": '{"version": 1, "series": null, "annotations": []}',
    "annotations-object": '{"version": 1, "series": [], "annotations": {}}',
}


@pytest.mark.parametrize("key", ["series", "annotations"])
@pytest.mark.parametrize("content", WRONG_SHAPES.values(), ids=WRONG_SHAPES.keys())
def test_streamer_write_sets_aside_a_file_of_the_wrong_shape(
    monkeypatch, tmp_path, caplog, content, key
):
    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)
    path = tmp_path / "channel.json"
    path.write_text(content, encoding="utf-8")
    streamer = Streamer("channel")

    def write():
        if key == "series":
            streamer.persistent_series()
        else:
            streamer.persistent_annotations("WIN", "Won 100")

    with caplog.at_level("WARNING"):
        write()
        write()

    payload = json.loads(path.read_text(encoding="utf-8"))
    assert sorted(payload) == sorted([key, "version"])
    assert len(payload[key]) == 2
    (aside,) = set_aside_files(tmp_path, "channel.json")
    assert aside.read_text(encoding="utf-8") == content
    assert not (tmp_path / "channel.json.temp").exists()
    (warning,) = warning_messages(caplog)
    assert str(path) in warning and str(aside) in warning


@pytest.mark.parametrize(
    "content",
    [
        {"version": 1},
        {"version": 1, "series": [{"x": 1, "y": 10}]},
        {"version": 1, "annotations": [], "extra": {"kept": True}},
    ],
    ids=["no-lists", "series-only", "unknown-key"],
)
def test_streamer_write_keeps_a_file_that_misses_a_list(monkeypatch, tmp_path, content):
    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)
    path = tmp_path / "channel.json"
    path.write_text(json.dumps(content), encoding="utf-8")

    Streamer("channel").persistent_annotations("WIN", "Won 100")

    payload = json.loads(path.read_text(encoding="utf-8"))
    (added,) = payload.pop("annotations")
    assert added["label"]["text"] == "Won 100"
    content.pop("annotations", None)
    assert payload == content
    assert set_aside_files(tmp_path, "channel.json") == []


@pytest.mark.parametrize(
    "content",
    [UNREADABLE_CONTENTS["empty"], UNREADABLE_CONTENTS["invalid-utf8"]],
    ids=["empty", "invalid-utf8"],
)
def test_streamer_write_sets_aside_an_unreadable_file_and_recreates_it(
    monkeypatch, tmp_path, caplog, content
):
    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)
    path = tmp_path / "channel.json"
    path.write_bytes(content)
    streamer = Streamer("channel")
    streamer.channel_points = 100

    with caplog.at_level("WARNING"):
        streamer.persistent_series()

    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["version"] == ANALYTICS_DATA_VERSION
    assert sorted(payload) == ["series", "version"]
    assert [entry["y"] for entry in payload["series"]] == [100]
    (aside,) = set_aside_files(tmp_path, "channel.json")
    assert aside.read_bytes() == content
    assert not (tmp_path / "channel.json.temp").exists()
    (warning,) = warning_messages(caplog)
    assert str(path) in warning and str(aside) in warning


def test_streamer_annotation_write_sets_aside_an_unreadable_file(monkeypatch, tmp_path):
    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)
    path = tmp_path / "channel.json"
    path.write_bytes(b'{"series": [{"x": 1')
    streamer = Streamer("channel")

    streamer.persistent_annotations("WIN", "Won 100")

    payload = json.loads(path.read_text(encoding="utf-8"))
    assert sorted(payload) == ["annotations", "version"]
    assert [entry["label"]["text"] for entry in payload["annotations"]] == ["Won 100"]
    (aside,) = set_aside_files(tmp_path, "channel.json")
    assert aside.read_bytes() == b'{"series": [{"x": 1'
    assert not (tmp_path / "channel.json.temp").exists()
