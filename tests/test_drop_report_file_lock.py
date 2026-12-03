"""A report file write that stalls does not hold up readers of the in-memory
Drops report (#392), and writers of the same file still run one at a time."""

import json
import threading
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
        end_at=None,
        item_art_url=None,
    )


def save_progress(twitch, the_drop):
    twitch._Twitch__save_drop_claim_analytics(
        the_drop,
        streamer_username="streamer",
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
                twitch.restore_drop_report_state({"restored": {"drop_id": "r"}}),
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
    assert "restored" in twitch.drop_report_state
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
        "gameEventDrops": [{"name": "Badge", "lastAwardedAt": "2026-12-01T00:00:00Z"}]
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
