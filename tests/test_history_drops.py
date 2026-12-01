"""History's drops and per-game totals: journal, import, queries, the
one-time import of the Drops data, the API and the miner's call sites."""

import importlib
import json
import os
import sqlite3
import threading
from contextlib import closing
from types import SimpleNamespace

import pytest

from TwitchChannelPointsMiner.history import journal as journal_module
from TwitchChannelPointsMiner.history.backfill import AnalyticsBackfill
from TwitchChannelPointsMiner.history.importer import JournalImporter
from TwitchChannelPointsMiner.history.journal import (
    DROP_CHANNELS_KEPT,
    DROP_CLAIMS_KEPT,
    Journal,
    list_segments,
    read_deleted_drops,
    save_delete_cutoff,
    save_deleted_drops,
    segment_name,
)
from TwitchChannelPointsMiner.history.recorder import HistoryRecorder
from TwitchChannelPointsMiner.history.store import (
    _SCHEMA,
    HISTORY_SCHEMA_VERSION,
    SECONDS_PER_DAY,
    HistoryStore,
    utc_day,
)

T0 = 1_800_000_000.0


class Folder(object):
    """The account's analytics folder: the journal, written by hand so each
    case controls every field, and the Drops data."""

    def __init__(self, root):
        self.root = str(root)
        self.journal = os.path.join(self.root, "history")
        os.makedirs(self.journal, exist_ok=True)
        self.seq = {}

    def add(self, kind, at=T0, run=1, **fields):
        seq = self.seq.get(run, 0) + 1
        self.seq[run] = seq
        record = {"v": 1, "run": run, "seq": seq, "at": at, "kind": kind}
        record.update(fields)
        with open(os.path.join(self.journal, segment_name(run, 1)), "ab") as handle:
            handle.write((json.dumps(record) + "\n").encode())

    def drop(self, at=T0, run=1, drop_id="d1", claim_key=None, **fields):
        record = {
            "drop_id": drop_id,
            "claim_key": claim_key or f"i-{drop_id}|{drop_id}",
            "name": "Reward",
            "benefits": ["Badge"],
            "campaign": "Campaign",
            "game": "Game A",
        }
        record.update(fields)
        self.add("drop", at=at, run=run, **record)

    def drops_data(self, entries):
        with open(
            os.path.join(self.root, "drops_by_category.json"), "w", encoding="utf-8"
        ) as handle:
            json.dump({"drops": entries}, handle)


def captured(at, drop_id="d1", category="Game A", **fields):
    entry = {
        "x": round(at * 1000),
        "category": category,
        "campaign": "Campaign",
        "item_name": "Reward",
        "benefit": "Badge",
        "streamer": None,
        "drop_id": drop_id,
        "status": "captured",
        "minutes_required": 60,
    }
    entry.update(fields)
    return entry


@pytest.fixture
def folder(tmp_path):
    return Folder(tmp_path)


@pytest.fixture
def store(folder):
    instance = HistoryStore(os.path.join(folder.root, "history.sqlite3"))
    instance.initialize()
    return instance


@pytest.fixture
def importer(store, folder):
    return JournalImporter(store, folder.journal, monotonic=lambda: 0.0)


def backfill_for(store, folder, importer):
    return AnalyticsBackfill(
        store, folder.root, importer, lambda: [], monotonic=lambda: 0.0
    )


def rows(store, sql, *params):
    with closing(sqlite3.connect(store.path)) as connection:
        connection.row_factory = sqlite3.Row
        return [dict(row) for row in connection.execute(sql, params)]


def game_totals(store):
    return {
        (row["game"], row["streamer"]): (row["watch_seconds"], row["points_gained"])
        for row in rows(
            store,
            "SELECT game, streamer, SUM(watch_seconds) AS watch_seconds, "
            "SUM(points_gained) AS points_gained FROM daily_game_stats "
            "GROUP BY game, streamer",
        )
    }


# -- journal -------------------------------------------------------------------
@pytest.fixture
def journal(tmp_path, monkeypatch):
    writer = Journal(monotonic=lambda: 0.0, clock=lambda: T0)
    writer.start(str(tmp_path / "journal"))
    monkeypatch.setattr(journal_module, "JOURNAL", writer)
    yield writer
    writer.stop()


def written(journal, kind):
    found = []
    for name in list_segments(journal.folder):
        with open(os.path.join(journal.folder, name), "rb") as handle:
            found += [json.loads(raw) for raw in handle.read().split(b"\n") if raw]
    return [record for record in found if record["kind"] == kind]


def test_a_claim_is_credited_to_the_channel_twitch_last_reported(journal):
    journal.note_drop_channel(SimpleNamespace(username="Alice"), "d1")
    journal.note_drop_channel("bob", "d1")
    journal.note_drop_channel("carol", "d2")
    journal.record_drop(
        "d1",
        "i1|d1",
        name=" Reward ",
        benefits=["Badge", "Badge", "", None, "Emote"],
        campaign="Campaign",
        game="Game A",
        minutes_required=60,
    )
    journal.record_drop("d3", "i3|d3", game="Unknown", quest=True)

    first, second = written(journal, "drop")
    assert first["streamer"] == "bob"
    assert first["name"] == "Reward"
    assert first["benefits"] == ["Badge", "Emote"]
    assert first["game"] == "Game A"
    assert first["quest"] is False
    assert first["minutes_required"] == 60
    # No progress seen this run, and an "Unknown" category is no game.
    assert second["streamer"] is None
    assert second["game"] is None
    assert second["quest"] is True


def test_only_the_newest_drop_channels_are_kept(journal):
    for index in range(DROP_CHANNELS_KEPT + 1):
        journal.note_drop_channel("alice", f"d{index}")
    journal.note_drop_channel("bob", "d1")
    assert journal.drop_channel("d0") is None
    assert journal.drop_channel("d1") == "bob"
    assert journal.drop_channel(f"d{DROP_CHANNELS_KEPT}") == "alice"


def test_a_claim_is_written_once_per_process(journal, monkeypatch):
    journal.record_drop("d1", "i1|d1")
    journal.record_drop("d1", "i1|d1", already_claimed=True)
    journal.record_drop("d1#2", "i1|d1#2")
    assert [record["claim_key"] for record in written(journal, "drop")] == [
        "i1|d1",
        "i1|d1#2",
    ]
    # However many other claims came since.
    for index in range(DROP_CLAIMS_KEPT - 2):
        journal._drop_claims[f"other-{index}"] = True
    journal.record_drop("d1", "i1|d1", already_claimed=True)
    assert len(written(journal, "drop")) == 2
    # A claim whose record could not be written is written when reported
    # again.
    monkeypatch.setattr(journal, "append", lambda kind, **fields: False)
    journal.record_drop("d2", "i2|d2")
    monkeypatch.undo()
    journal.record_drop("d2", "i2|d2")
    assert [record["claim_key"] for record in written(journal, "drop")][-1] == "i2|d2"


def test_a_claim_written_without_its_game_is_written_again_with_it(
    journal, folder, store, monkeypatch
):
    journal.record_drop("d1", "i1|d1", game="Unknown")
    journal.record_drop("d1", "i1|d1", game="Game A", already_claimed=True)
    journal.record_drop("d1", "i1|d1", game="Game B", already_claimed=True)
    journal.record_drop("d1", "i1|d1", already_claimed=True)
    assert [record["game"] for record in written(journal, "drop")] == [None, "Game A"]
    # Imported, the claim counts once, under its game.
    importer = JournalImporter(store, journal.folder, monotonic=lambda: 0.0)
    importer.poll()
    assert [
        (row["drop_id"], row["game"]) for row in rows(store, "SELECT * FROM drops")
    ] == [("d1", "Game A")]


def test_a_claim_written_without_its_channel_is_written_again_with_it(journal, store):
    journal.record_drop("d1", "i1|d1", game="Game A")
    journal.note_drop_channel("alice", "d1")
    journal.record_drop("d1", "i1|d1", game="Game A", already_claimed=True)
    journal.note_drop_channel("bob", "d1")
    journal.record_drop("d1", "i1|d1", game="Game A", already_claimed=True)
    assert [record["streamer"] for record in written(journal, "drop")] == [
        None,
        "alice",
    ]
    # Imported, the claim counts once, credited to the channel.
    importer = JournalImporter(store, journal.folder, monotonic=lambda: 0.0)
    importer.poll()
    assert [
        (row["drop_id"], row["streamer"], row["game"])
        for row in rows(store, "SELECT * FROM drops")
    ] == [("d1", "alice", "Game A")]


def test_a_claim_written_again_keeps_what_was_written_before(journal):
    journal.record_drop("d1", "i1|d1", game="Game A")
    journal.note_drop_channel("alice", "d1")
    # Learns the channel, reported without the game this time.
    journal.record_drop("d1", "i1|d1", game="Unknown", already_claimed=True)
    journal.record_drop("d1", "i1|d1", game="Game A", already_claimed=True)
    assert [
        (record["game"], record["streamer"]) for record in written(journal, "drop")
    ] == [("Game A", None), ("Game A", "alice")]


def test_a_channel_noted_after_the_claim_is_written_to_it(journal, store):
    # Claimed right after a restart, before any progress named a channel;
    # a session still on the drop names it later.
    journal.record_drop("d1", "i1|d1", name="Reward", game="Game A")
    journal.record_drop("d2", "i2|d2", game="Game B")
    journal.note_drop_channel("alice", "d1")
    journal.note_drop_channel("bob", "d1")
    journal.note_drop_channel("carol", "d3")
    assert [
        (record["drop_id"], record["streamer"], record["game"], record["name"])
        for record in written(journal, "drop")
    ] == [
        ("d1", None, "Game A", "Reward"),
        ("d2", None, "Game B", None),
        ("d1", "alice", "Game A", "Reward"),
    ]
    importer = JournalImporter(store, journal.folder, monotonic=lambda: 0.0)
    importer.poll()
    assert sorted(
        (row["drop_id"], row["streamer"] or "")
        for row in rows(store, "SELECT * FROM drops")
    ) == [("d1", "alice"), ("d2", "")]


def test_a_channel_noted_while_a_claim_is_written_reaches_it(journal):
    # The PubSub thread notes the channel just as a claim worker looks it
    # up: either the claim sees it, or it is written to the claim after.
    real = journal.drop_channel
    noted = []

    def drop_channel(drop_id):
        found = real(drop_id)
        if not noted:
            thread = threading.Thread(
                target=journal.note_drop_channel, args=("alice", drop_id)
            )
            noted.append(thread)
            thread.start()
            thread.join(0.5)
        return found

    journal.drop_channel = drop_channel
    journal.record_drop("d1", "i1|d1", game="Game A")
    noted[0].join(5)
    assert not noted[0].is_alive()
    assert [record["streamer"] for record in written(journal, "drop")][-1] == ("alice")


def test_a_channel_note_waits_for_a_claim_being_written(journal, store):
    # alice is written to the claim; bob, noted meanwhile, waits until that
    # is done, so the claim keeps the channel noted before it was written.
    journal.record_drop("d1", "i1|d1", game="Game A")
    real_append = journal.append
    during = []

    def append(kind, **fields):
        if kind == "drop" and fields.get("streamer") == "alice" and not during:
            thread = threading.Thread(
                target=journal.note_drop_channel, args=("bob", "d1")
            )
            during.append(thread)
            thread.start()
            thread.join(0.2)
            during.append(journal._drop_channels.get("d1"))
        return real_append(kind, **fields)

    journal.append = append
    journal.note_drop_channel("alice", "d1")
    during[0].join(5)
    assert not during[0].is_alive()
    assert during[1] == "alice"
    assert journal.drop_channel("d1") == "bob"
    assert [record["streamer"] for record in written(journal, "drop")] == [
        None,
        "alice",
    ]


def test_claims_waiting_for_a_channel_are_bounded(journal):
    # One drop reported under many keys is one claim: one record is written
    # when its channel is noted.
    for index in range(50):
        journal.record_drop("d1", f"i{index}|d1", game="Game A")
    before = len(written(journal, "drop"))
    journal.note_drop_channel("alice", "d1")
    assert [
        (record["drop_id"], record["streamer"])
        for record in written(journal, "drop")[before:]
    ] == [("d1", "alice")]
    # And only the newest drops wait.
    for index in range(DROP_CHANNELS_KEPT + 1):
        journal.record_drop(f"x{index}", f"i|x{index}")
    assert len(journal._channelless_claims) == DROP_CHANNELS_KEPT
    assert "x0" not in journal._channelless_claims


def test_a_channel_noted_while_the_rewrite_fails_is_written_later(journal, monkeypatch):
    journal.record_drop("d1", "i1|d1", game="Game A")
    monkeypatch.setattr(journal, "append", lambda kind, **fields: False)
    journal.note_drop_channel("alice", "d1")
    monkeypatch.undo()
    journal.note_drop_channel("alice", "d1")
    assert [record["streamer"] for record in written(journal, "drop")] == [
        None,
        "alice",
    ]


def test_an_unwritten_claim_keeps_what_twitch_said_first(journal, monkeypatch):
    real_append = journal.append
    monkeypatch.setattr(journal, "append", lambda kind, **fields: False)
    journal.record_drop("d1", "i1|d1", already_claimed=True)
    monkeypatch.setattr(journal, "append", real_append)
    journal.record_drop("d1", "i1|d1")
    assert [record["already_claimed"] for record in written(journal, "drop")] == [True]


def test_an_unwritten_claim_is_written_by_historys_next_poll(
    journal, folder, store, monkeypatch
):
    # Twitch accepted it while the journal could not be written; the
    # inventory then shows it claimed, so it is never claimed again.
    real_append = journal.append
    monkeypatch.setattr(journal, "append", lambda kind, **fields: False)
    journal.record_drop("d1", "i1|d1", game="Game A", already_claimed=True)
    journal.note_drop_channel("alice", "d1")
    recorder = HistoryRecorder(
        store, journal.folder, monotonic=lambda: 0.0, clock=lambda: T0 + 60
    )
    recorder.poll_once()
    assert written(journal, "drop") == []
    monkeypatch.setattr(journal, "append", real_append)
    recorder.poll_once()
    (record,) = written(journal, "drop")
    assert (record["game"], record["streamer"], record["already_claimed"]) == (
        "Game A",
        "alice",
        True,
    )
    assert journal.has_unwritten_claim("i1|d1") is False
    recorder.poll_once()
    assert [
        (row["drop_id"], row["streamer"]) for row in rows(store, "SELECT * FROM drops")
    ] == [("d1", "alice")]
    assert len(written(journal, "drop")) == 1


def test_an_unwritten_claim_keeps_what_was_known_of_it(journal, monkeypatch):
    real_append = journal.append
    monkeypatch.setattr(journal, "append", lambda kind, **fields: False)
    journal.record_drop(
        "d1", "i1|d1", game="Game A", campaign_id="c1", already_claimed=True
    )
    monkeypatch.setattr(journal, "append", real_append)
    # Reported again with less.
    journal.record_drop("d1", "i1|d1")
    (record,) = written(journal, "drop")
    assert (record["game"], record["campaign_id"], record["already_claimed"]) == (
        "Game A",
        "c1",
        True,
    )


def test_a_channel_note_writes_what_an_unwritten_rewrite_learned(journal, monkeypatch):
    journal.record_drop("d1", "i1|d1")
    real_append = journal.append
    monkeypatch.setattr(journal, "append", lambda kind, **fields: False)
    journal.record_drop("d1", "i1|d1", game="Game A")
    monkeypatch.setattr(journal, "append", real_append)
    journal.note_drop_channel("alice", "d1")
    assert [
        (record["game"], record["streamer"]) for record in written(journal, "drop")
    ] == [(None, None), ("Game A", "alice")]
    assert journal.has_unwritten_claim("i1|d1") is False


def test_an_unwritten_claim_gets_the_channel_noted_last(journal, monkeypatch):
    journal.note_drop_channel("alice", "d1")
    real_append = journal.append
    monkeypatch.setattr(journal, "append", lambda kind, **fields: False)
    journal.record_drop("d1", "i1|d1", game="Game A")
    journal.note_drop_channel("bob", "d1")
    monkeypatch.setattr(journal, "append", real_append)
    journal.retry_unwritten_claims()
    assert [record["streamer"] for record in written(journal, "drop")] == ["bob"]


def test_an_unwritten_claim_keeps_the_time_twitch_accepted_it(
    journal, store, monkeypatch
):
    real_append = journal.append
    monkeypatch.setattr(journal, "append", lambda kind, **fields: False)
    journal.record_drop("d1", "i1|d1", game="Game A")
    monkeypatch.setattr(journal, "append", real_append)
    journal.clock = lambda: T0 + 86400
    journal.retry_unwritten_claims()
    importer = JournalImporter(store, journal.folder, monotonic=lambda: 0.0)
    importer.poll()
    assert [row["ts"] for row in rows(store, "SELECT * FROM drops")] == [T0]


def test_an_unwritten_claim_gets_the_rewards_learned_later(journal, monkeypatch):
    real_append = journal.append
    monkeypatch.setattr(journal, "append", lambda kind, **fields: False)
    journal.record_drop("d1", "i1|d1")
    monkeypatch.setattr(journal, "append", real_append)
    journal.record_drop("d1", "i1|d1", benefits=["Badge", "Emote"])
    (record,) = written(journal, "drop")
    assert record["benefits"] == ["Badge", "Emote"]


def test_an_unwritten_claim_keeps_its_channel_after_the_drop_is_forgotten(
    journal, monkeypatch
):
    journal.note_drop_channel("bob", "d1")
    real_append = journal.append
    monkeypatch.setattr(journal, "append", lambda kind, **fields: False)
    journal.record_drop("d1", "i1|d1")
    journal.note_drop_channel("alice", "d1")
    # Notes for other drops push d1 out of the drops' channels.
    for index in range(DROP_CHANNELS_KEPT):
        journal.note_drop_channel("carol", f"x{index}")
    assert journal.drop_channel("d1") is None
    monkeypatch.setattr(journal, "append", real_append)
    journal.retry_unwritten_claims()
    assert [record["streamer"] for record in written(journal, "drop")] == ["alice"]


def test_a_claim_without_an_id_or_a_running_journal_is_not_written(journal):
    journal.record_drop("", "key")
    journal.record_drop("d1", "")
    assert written(journal, "drop") == []
    stopped = Journal()
    stopped.record_drop("d1", "key")
    assert stopped.running is False


# -- import ----------------------------------------------------------------------
def test_a_claim_counts_once_however_often_it_is_reported(folder, importer, store):
    folder.drop(at=T0)
    folder.drop(at=T0 + 600, run=2, already_claimed=True)
    folder.drop(
        at=T0 + 700, run=2, drop_id="d1#2", claim_key="i-d1|d1#2", quest=True, game=None
    )
    importer.poll()
    drops = rows(store, "SELECT * FROM drops ORDER BY ts")
    assert [(row["ts"], row["quest"], row["game"]) for row in drops] == [
        (T0, 0, "Game A"),
        (T0 + 700, 1, None),
    ]
    assert json.loads(drops[0]["benefits"]) == ["Badge"]
    assert drops[0]["source"] == "journal"


def test_watch_time_and_points_go_to_the_game_the_stream_showed(
    folder, importer, store
):
    folder.add("live", at=T0, streamer="alice", broadcast_id="b1", game="Game A")
    folder.add("watch", at=T0 + 20, streamer="alice", broadcast_id="b1", seconds=20)
    folder.add("points", at=T0 + 25, streamer="alice", broadcast_id="b1", delta=10)
    # The streamer switches games mid-stream.
    folder.add("live", at=T0 + 30, streamer="alice", broadcast_id="b1", game="Game B")
    folder.add("watch", at=T0 + 40, streamer="alice", broadcast_id="b1", seconds=20)
    folder.add("points", at=T0 + 45, streamer="alice", broadcast_id="b1", delta=50)
    # Not on a known stream, and a balance without an amount: no game.
    folder.add("watch", at=T0 + 60, streamer="alice", broadcast_id=None, seconds=20)
    folder.add("points", at=T0 + 65, streamer="alice", broadcast_id="b1", delta=None)
    importer.poll()
    assert game_totals(store) == {
        ("Game A", "alice"): (20.0, 10),
        ("Game B", "alice"): (20.0, 50),
    }


def test_points_earned_after_the_stream_went_offline_have_no_game(
    folder, importer, store
):
    folder.add("live", at=T0, streamer="alice", broadcast_id="b1", game="Game A")
    folder.add("points", at=T0 + 25, streamer="alice", broadcast_id="b1", delta=10)
    folder.add("offline", at=T0 + 600, streamer="alice", broadcast_id="b1")
    # Earned offline, but credited to the broadcast it was sent after.
    folder.add(
        "points",
        at=T0 + 1200,
        streamer="alice",
        broadcast_id="b1",
        delta=5,
        upstream_at=T0 + 1200,
    )
    # A late message for points earned while it was live.
    folder.add(
        "points",
        at=T0 + 1300,
        streamer="alice",
        broadcast_id="b1",
        delta=7,
        upstream_at=T0 + 590,
    )
    importer.poll()
    assert game_totals(store) == {("Game A", "alice"): (0, 17)}


def test_points_earned_while_a_stream_was_offline_between_lives_have_no_game(
    folder, importer, store
):
    folder.add("live", at=T0, streamer="alice", broadcast_id="b1", game="Game A")
    folder.add("offline", at=T0 + 600, streamer="alice", broadcast_id="b1")
    folder.add("live", at=T0 + 1800, streamer="alice", broadcast_id="b1", game="Game A")
    # Late messages, sent once it was live again.
    for earned, delta in ((T0 + 300, 1), (T0 + 1200, 10), (T0 + 2400, 100)):
        folder.add(
            "points",
            at=T0 + 3000,
            streamer="alice",
            broadcast_id="b1",
            delta=delta,
            upstream_at=earned,
        )
    importer.poll()
    assert game_totals(store) == {("Game A", "alice"): (0, 101)}


def test_points_earned_before_the_offline_was_noticed_keep_their_game(
    folder, importer, store
):
    """The stream ends when it was last seen live, but may have been live
    until the miner noticed: points earned until then keep the game (#455)."""

    folder.add("live", at=T0, streamer="alice", broadcast_id="b1", game="Game A")
    folder.add(
        "offline", at=T0 + 600, streamer="alice", broadcast_id="b1", ended_at=T0 + 10
    )
    for earned, delta in ((T0 + 590, 7), (T0 + 1200, 5)):
        folder.add(
            "points",
            at=T0 + 1300,
            streamer="alice",
            broadcast_id="b1",
            delta=delta,
            upstream_at=earned,
        )
    importer.poll()
    assert game_totals(store) == {("Game A", "alice"): (0, 7)}


def test_an_unverified_offline_still_ends_the_streams_game(folder, importer, store):
    folder.add("live", at=T0, streamer="alice", broadcast_id="b1", game="Game A")
    folder.add(
        "offline", at=T0 + 600, streamer="alice", broadcast_id="b1", ended_at=None
    )
    folder.add("live", at=T0 + 1800, streamer="alice", broadcast_id="b1", game="Game A")
    for earned, delta in ((T0 + 590, 1), (T0 + 1200, 10)):
        folder.add(
            "points",
            at=T0 + 3000,
            streamer="alice",
            broadcast_id="b1",
            delta=delta,
            upstream_at=earned,
        )
    importer.poll()
    assert game_totals(store) == {("Game A", "alice"): (0, 1)}


@pytest.mark.parametrize("live_again", [False, True])
def test_the_offline_starts_when_noticed_after_the_clock_went_back(
    folder, importer, store, live_again
):
    """A title change recorded while the clock was fast leaves the stream's
    newest record in the future; the offline noticed after the clock was
    corrected still starts then."""

    folder.add("live", at=T0, streamer="alice", broadcast_id="b1", game="Game A")
    folder.add(
        "live",
        at=T0 + 4200,
        streamer="alice",
        broadcast_id="b1",
        game="Game A",
        title="T",
    )
    folder.add(
        "offline", at=T0 + 900, streamer="alice", broadcast_id="b1", ended_at=T0 + 600
    )
    if live_again:
        folder.add(
            "live", at=T0 + 2100, streamer="alice", broadcast_id="b1", game="Game A"
        )
    folder.add(
        "points",
        at=T0 + 2200,
        streamer="alice",
        broadcast_id="b1",
        delta=10,
        upstream_at=T0 + 1500,
    )
    importer.poll()
    assert game_totals(store) == {}


def test_retention_keeps_a_stream_until_it_was_noticed_offline(folder, importer, store):
    """Last seen live a day before the miner noticed: points earned just
    before then, arriving after retention ran, still get the game."""

    folder.add("live", at=T0, streamer="alice", broadcast_id="b1", game="Game A")
    folder.add(
        "offline",
        at=T0 + 26 * 3600,
        streamer="alice",
        broadcast_id="b1",
        ended_at=T0 + 60,
    )
    importer.poll()
    store.apply_retention(now=T0 + 26 * 3600 + 10, retention_days=1)
    assert len(rows(store, "SELECT * FROM streams")) == 1
    folder.add(
        "points",
        at=T0 + 26 * 3600 + 20,
        streamer="alice",
        broadcast_id="b1",
        delta=7,
        upstream_at=T0 + 26 * 3600 - 60,
    )
    importer.poll()
    assert game_totals(store) == {("Game A", "alice"): (0, 7)}
    store.apply_retention(now=T0 + 52 * 3600, retention_days=1)
    assert rows(store, "SELECT * FROM streams") == []


def test_a_stream_back_live_is_offline_from_when_the_offline_was_noticed(
    folder, importer, store
):
    folder.add("live", at=T0, streamer="alice", broadcast_id="b1", game="Game A")
    folder.add(
        "offline", at=T0 + 600, streamer="alice", broadcast_id="b1", ended_at=T0 + 10
    )
    folder.add("live", at=T0 + 1800, streamer="alice", broadcast_id="b1", game="Game A")
    for earned, delta in ((T0 + 590, 1), (T0 + 1200, 10), (T0 + 2400, 100)):
        folder.add(
            "points",
            at=T0 + 3000,
            streamer="alice",
            broadcast_id="b1",
            delta=delta,
            upstream_at=earned,
        )
    importer.poll()
    assert game_totals(store) == {("Game A", "alice"): (0, 101)}


def test_a_claim_recorded_without_its_game_learns_it(folder, importer, store):
    folder.drop(at=T0, game=None)
    importer.poll()
    folder.drops_data([captured(T0 + 60)])
    backfill_for(store, folder, importer).poll()
    folder.drop(at=T0 + 600, run=2, already_claimed=True)
    importer.poll()
    assert [
        (row["source"], row["game"]) for row in rows(store, "SELECT * FROM drops")
    ] == [("journal", "Game A")]


def test_a_claim_recorded_without_its_channel_learns_it(folder, importer, store):
    folder.drop(at=T0, game=None)
    importer.poll()
    folder.drop(at=T0 + 600, run=2, streamer="alice", already_claimed=True)
    # A channel once known is kept.
    folder.drop(at=T0 + 700, run=3, streamer="bob", already_claimed=True)
    importer.poll()
    assert [
        (row["streamer"], row["game"]) for row in rows(store, "SELECT * FROM drops")
    ] == [("alice", "Game A")]
    # So the channel's drill-down lists it.
    assert store.drops(days=7, streamer="alice", now=T0 + 60)["total"] == 1


@pytest.mark.parametrize("journal_first", [False, True])
def test_a_journalled_claim_keeps_what_the_drops_data_knew(
    folder, importer, store, journal_first
):
    # The journalled claim knew neither its game nor its channel.
    if journal_first:
        folder.drop(at=T0, game=None)
        importer.poll()
    # Two entries of the drop (under two categories), each knowing part.
    folder.drops_data(
        [captured(T0 + 1), captured(T0 + 2, category="Game B", streamer="alice")]
    )
    backfill_for(store, folder, importer).poll()
    if not journal_first:
        folder.drop(at=T0, game=None)
        importer.poll()
    assert [
        (row["source"], row["game"], row["streamer"])
        for row in rows(store, "SELECT * FROM drops")
    ] == [("journal", "Game A", "alice")]


def test_a_journalled_claim_replaces_the_same_claim_from_the_drops_data(
    folder, importer, store
):
    folder.drops_data(
        [
            # Written right after the claim below: the same claim.
            captured(T0 + 1),
            # Another drop, and the same drop in another category: still
            # the same claim.
            captured(T0 + 1, drop_id="d2"),
            captured(T0 + 1, category="Game B"),
        ]
    )
    backfill_for(store, folder, importer).poll()
    assert sorted(
        (row["drop_id"], row["game"]) for row in rows(store, "SELECT * FROM drops")
    ) == [("d1", "Game A"), ("d2", "Game A")]
    folder.drop(at=T0)
    importer.poll()
    assert sorted(
        (row["drop_id"], row["game"], row["source"])
        for row in rows(store, "SELECT * FROM drops")
    ) == [
        ("d1", "Game A", "journal"),
        ("d2", "Game A", "analytics"),
    ]


@pytest.mark.parametrize("journal_first", [True, False])
def test_the_drops_data_import_and_the_journal_agree_in_either_order(
    folder, importer, store, journal_first
):
    # A claim from before History (an earlier repeat of the same drop), then
    # the journalled claim, which also rewrote the entry: the entry is the
    # journalled claim, so only it counts.
    folder.drops_data([captured(T0 + 30)])
    folder.drop(at=T0)
    backfill = backfill_for(store, folder, importer)
    if journal_first:
        importer.poll()
        backfill.poll()
    else:
        backfill.poll()
        importer.poll()
    assert [
        (row["source"], row["ts"]) for row in rows(store, "SELECT * FROM drops")
    ] == [("journal", T0)]


@pytest.mark.parametrize("journal_first", [True, False])
@pytest.mark.parametrize("entry_at", [T0 - 3 * 86400, T0 + 3 * 86400])
def test_a_drop_is_one_claim_whenever_its_entry_was_written(
    folder, importer, store, journal_first, entry_at
):
    # A drop is claimed once.  Its entry can be older than the claim (the
    # minutes completed days before the claim went through) or newer (the
    # drop was seen again since), and it is still the same claim.
    folder.drops_data([captured(entry_at)])
    folder.drop(at=T0)
    backfill = backfill_for(store, folder, importer)
    if journal_first:
        importer.poll()
        backfill.poll()
    else:
        backfill.poll()
        importer.poll()
    assert [
        (row["source"], row["ts"]) for row in rows(store, "SELECT * FROM drops")
    ] == [("journal", T0)]


def test_the_startup_scrape_and_a_later_claim_count_once(folder, importer, store):
    # The miner's startup scrape writes a "captured" entry for a drop whose
    # minutes are complete; the claim goes through minutes later.
    folder.drops_data([captured(T0)])
    backfill_for(store, folder, importer).poll()
    folder.drop(at=T0 + 600)
    importer.poll()
    assert [
        (row["source"], row["ts"]) for row in rows(store, "SELECT * FROM drops")
    ] == [("journal", T0 + 600)]


def test_each_repeat_of_a_quest_is_a_claim_of_its_own(folder, importer, store):
    # A repeating reward group's repeats are drops of their own.
    folder.drops_data([captured(T0 - 86400, drop_id="g1", category="Quests")])
    folder.drop(at=T0, drop_id="g1#2", claim_key="i-g1|g1#2", game="Quests", quest=True)
    importer.poll()
    backfill_for(store, folder, importer).poll()
    assert sorted(
        (row["drop_id"], row["source"]) for row in rows(store, "SELECT * FROM drops")
    ) == [("g1", "analytics"), ("g1#2", "journal")]


def test_the_drops_data_is_imported_once(folder, importer, store):
    folder.drops_data(
        [
            captured(T0 - 100, streamer="Alice", item_art_url="https://x.test/a.png"),
            captured(T0 - 100, drop_id="d2", status="in_progress"),
            captured(T0 - 100, drop_id="d3", category="Unknown"),
            captured(T0 - 100, drop_id="d4", streamer="gone"),
            captured(T0 - 100, drop_id=None),
            "not a drop",
        ]
    )
    save_delete_cutoff(folder.journal, "gone", segment_name(1, 1), 0, T0)
    backfill = backfill_for(store, folder, importer)
    backfill.poll()
    drops = rows(store, "SELECT * FROM drops")
    assert [(row["drop_id"], row["streamer"]) for row in drops] == [("d1", "alice")]
    assert drops[0]["image"] == "https://x.test/a.png"
    assert drops[0]["minutes_required"] == 60
    assert backfill.status()["drops"] == {"done": True, "skipped": None, "added": 1}

    # Done: entries added later (claims the journal records) are not read.
    folder.drops_data([captured(T0 - 50, drop_id="d9")])
    backfill.poll()
    assert len(rows(store, "SELECT * FROM drops")) == 1


@pytest.mark.parametrize(
    "content, reason", [(None, "no file"), ("{", "invalid"), ("[]", "invalid")]
)
def test_a_missing_or_invalid_drops_file_is_skipped(
    folder, importer, store, content, reason
):
    if content is not None:
        with open(os.path.join(folder.root, "drops_by_category.json"), "w") as handle:
            handle.write(content)
    backfill = backfill_for(store, folder, importer)
    backfill.poll()
    assert backfill.status()["drops"]["skipped"] == reason


def test_the_drops_data_is_read_under_the_lock_the_miner_replaces_it_under(
    folder, importer, store, monkeypatch
):
    # On Windows the miner's replace of the file fails while it is open.
    from TwitchChannelPointsMiner.classes.Settings import DROPS_FILE_MUTEX
    from TwitchChannelPointsMiner.history import backfill as backfill_module

    folder.drops_data([captured(T0)])
    held = []
    real_open = open

    def tracking_open(path, *args, **kwargs):
        if str(path).endswith("drops_by_category.json"):
            held.append(DROPS_FILE_MUTEX.locked())
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(backfill_module, "open", tracking_open, raising=False)
    backfill_for(store, folder, importer).poll()
    assert held == [True]
    assert not DROPS_FILE_MUTEX.locked()
    assert len(rows(store, "SELECT * FROM drops")) == 1


def manual_backfill(store, folder, importer):
    return AnalyticsBackfill(
        store,
        folder.root,
        importer,
        lambda: [],
        monotonic=lambda: 0.0,
        automatic=False,
    )


def test_with_the_automatic_import_off_the_drops_data_waits_for_a_request(
    folder, importer, store
):
    folder.drops_data([captured(T0)])
    backfill = manual_backfill(store, folder, importer)
    backfill.poll()
    assert rows(store, "SELECT * FROM drops") == []
    # No streamer is left, but the Drops data is: the button stays.
    assert backfill.status()["complete"] is False

    backfill.request()
    backfill.poll()
    assert len(rows(store, "SELECT * FROM drops")) == 1
    status = backfill.status()
    assert status["complete"] is True
    assert status["requested"] is False


def test_a_request_is_kept_until_the_drops_data_can_be_read(
    folder, importer, store, monkeypatch
):
    from TwitchChannelPointsMiner.history import backfill as backfill_module

    folder.drops_data([captured(T0)])
    real_open = open
    failing = {"on": True}

    def flaky_open(path, *args, **kwargs):
        if failing["on"] and str(path).endswith("drops_by_category.json"):
            raise PermissionError("busy")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(backfill_module, "open", flaky_open, raising=False)
    backfill = manual_backfill(store, folder, importer)
    backfill.request()
    backfill.poll()
    assert backfill.read_failed is True
    status = backfill.status()
    assert status["requested"] is True
    assert status["complete"] is False

    failing["on"] = False
    backfill.poll()
    assert backfill.read_failed is False
    assert len(rows(store, "SELECT * FROM drops")) == 1
    assert backfill.status()["requested"] is False


def test_with_no_drops_data_the_import_is_complete_without_a_request(
    folder, importer, store
):
    backfill = manual_backfill(store, folder, importer)
    backfill.poll()
    assert backfill.status()["complete"] is True


def test_a_delete_removes_the_streamers_drops_and_game_totals(folder, importer, store):
    folder.add("live", at=T0, streamer="alice", broadcast_id="b1", game="Game A")
    folder.add("watch", at=T0 + 20, streamer="alice", broadcast_id="b1", seconds=20)
    folder.drop(at=T0 + 30, streamer="alice")
    folder.drop(at=T0 + 30, drop_id="d2", streamer=None)
    importer.poll()
    store.delete_streamer("alice", segment_name(1, 1), 10**6)
    assert game_totals(store) == {}
    assert [row["drop_id"] for row in rows(store, "SELECT * FROM drops")] == ["d2"]


def test_a_deleted_claim_reported_again_stays_deleted(folder, importer, store):
    folder.drop(at=T0, streamer="alice")
    importer.poll()
    store.delete_streamer("alice", segment_name(1, 1), 10**6)
    # A stale inventory: Twitch says the claim was already made, possibly in
    # a later run that no longer knows the channel.
    folder.drop(at=T0 + 600, streamer="alice", already_claimed=True)
    folder.drop(at=T0 + 700, run=2, already_claimed=True)
    # A new claim on the channel is recorded.
    folder.drop(
        at=T0 + 800, run=2, drop_id="d1#2", claim_key="i-d1|d1#2", streamer="alice"
    )
    importer.poll()
    assert [row["dedupe_key"] for row in rows(store, "SELECT * FROM drops")] == [
        "c:i-d1|d1#2"
    ]


def test_a_channel_with_only_drops_counts_as_a_games_streamer(folder, importer, store):
    folder.add("live", at=T0, streamer="alice", broadcast_id="b1", game="Game A")
    folder.add("watch", at=T0 + 20, streamer="alice", broadcast_id="b1", seconds=60)
    folder.drop(at=T0 + 30, streamer="alice")
    folder.drop(at=T0 + 30, drop_id="d2", streamer="dropsonly")
    folder.drop(at=T0 + 30, drop_id="d3", streamer="other", game="Game B")
    importer.poll()
    games = {
        item["game"]: item["streamers"]
        for item in store.games(days=1, now=T0 + 60)["games"]
    }
    assert games == {"Game A": 2, "Game B": 1}
    (only,) = store.games(days=1, streamer="dropsonly", now=T0 + 60)["games"]
    assert (only["game"], only["drops"], only["streamers"]) == ("Game A", 1, 1)


def test_the_drops_data_does_not_bring_back_a_deleted_claim(folder, importer, store):
    # Imported later (the import was off at the delete): the entry names no
    # channel, but it is the deleted claim, however much later it was
    # written.  Another drop's entry is imported.
    folder.drop(at=T0, streamer="alice")
    importer.poll()
    store.delete_streamer("alice", segment_name(1, 1), 10**6)
    folder.drops_data([captured(T0 + 3 * 86400), captured(T0, drop_id="d2")])
    backfill_for(store, folder, importer).poll()
    importer.poll()
    assert [
        (row["drop_id"], row["source"]) for row in rows(store, "SELECT * FROM drops")
    ] == [("d2", "analytics")]


def test_a_claim_deleted_before_it_was_imported_stays_deleted(folder, importer, store):
    # Journalled between the delete's last import and its cutoff.
    folder.drop(at=T0, streamer="alice")
    store.record_delete("alice", segment_name(1, 1), 10**6)
    importer.poll()
    assert rows(store, "SELECT * FROM drops") == []
    folder.drop(at=T0 + 600, run=2, already_claimed=True)
    importer.poll()
    assert rows(store, "SELECT * FROM drops") == []


def test_a_claim_deleted_before_it_was_imported_removes_its_drops_data_twin(
    folder, importer, store
):
    # The Drops data import added the claim without a channel; the claim
    # was journalled on alice's channel just before her delete, which ran
    # before the importer saw it.
    folder.drops_data([captured(T0), captured(T0, drop_id="d2")])
    backfill_for(store, folder, importer).poll()
    folder.drop(at=T0 + 5, streamer="alice")
    store.record_delete("alice", segment_name(1, 1), 10**6)
    importer.poll()
    assert [row["drop_id"] for row in rows(store, "SELECT * FROM drops")] == ["d2"]
    assert sorted(drop[0] for drop in read_deleted_drops(folder.journal)) == [
        "a:d1|Game A",
        "c:i-d1|d1",
    ]


def test_a_claim_deleted_before_it_was_imported_removes_its_channelless_twin(
    folder, importer, store
):
    # Journalled before its channel was known; reported again, on alice's
    # channel, just before her delete, which ran before the importer saw
    # it.
    folder.drop(at=T0, claim_key="k1")
    importer.poll()
    folder.drop(at=T0 + 5, run=2, claim_key="k2", streamer="alice")
    store.record_delete("alice", segment_name(2, 1), 10**6)
    importer.poll()
    assert rows(store, "SELECT * FROM drops") == []
    assert sorted(drop[0] for drop in read_deleted_drops(folder.journal)) == [
        "c:k1",
        "c:k2",
    ]


def test_a_delete_leaves_a_claim_credited_to_another_channel(folder, importer, store):
    folder.drop(at=T0, streamer="alice")
    importer.poll()
    # A later run reports the claim again on bob's channel, just before
    # his delete: the claim stays alice's.
    folder.drop(at=T0 + 600, run=2, streamer="bob", already_claimed=True)
    store.record_delete("bob", segment_name(2, 1), 10**6)
    importer.poll()
    importer.poll()
    assert [row["streamer"] for row in rows(store, "SELECT * FROM drops")] == ["alice"]
    assert read_deleted_drops(folder.journal) == []


@pytest.mark.parametrize("written_before", [True, False])
def test_a_claim_learned_to_be_a_deleted_channels_stays_deleted(
    folder, importer, store, written_before
):
    folder.drop(at=T0, drop_id="d2", streamer="bob")
    if written_before:
        # Journalled before its channel was known.
        folder.drop(at=T0)
    importer.poll()
    store.delete_streamer("alice", segment_name(1, 1), 10**6, deleted_at=T0 + 60)
    # Written again once a drop session named alice: claimed before her
    # delete.  Or written only now (the journal could not write it then).
    folder.drop(at=T0 + 120, run=2, streamer="alice", claimed_at=T0)
    # A claim made after the delete is hers.
    folder.drop(at=T0 + 180, run=2, drop_id="d3", claim_key="i-d3|d3", streamer="alice")
    importer.poll()
    assert sorted(
        (row["drop_id"], row["streamer"]) for row in rows(store, "SELECT * FROM drops")
    ) == [("d2", "bob"), ("d3", "alice")]
    # Saved, so a rebuild keeps it deleted.
    assert "c:i-d1|d1" in [drop[0] for drop in read_deleted_drops(folder.journal)]


def test_a_drop_data_claim_learned_to_be_a_deleted_channels_stays_deleted(
    folder, importer, store
):
    # Imported from the Drops data without a channel, before the delete.
    folder.drops_data([captured(T0)])
    backfill_for(store, folder, importer).poll()
    store.delete_streamer("alice", "", 0, deleted_at=T0 + 60)
    # Twitch then reports the claim as already made, on alice's channel.
    folder.drop(at=T0 + 120, streamer="alice", already_claimed=True)
    importer.poll()
    assert rows(store, "SELECT * FROM drops") == []


def recorder_for(folder, store):
    recorder = HistoryRecorder(
        store, folder.journal, monotonic=lambda: 0.0, clock=lambda: T0 + 60
    )
    recorder.backfill = AnalyticsBackfill(
        store, folder.root, recorder.importer, lambda: [], monotonic=lambda: 0.0
    )
    assert recorder._initialize()
    return recorder


def rebuild(store, folder):
    # The imported journal is gone by then.
    for name in list_segments(folder.journal):
        os.remove(os.path.join(folder.journal, name))
    assert store.recover_if_corrupt(
        sqlite3.DatabaseError("database disk image is malformed")
    )


def test_a_rebuilt_database_keeps_deleted_claims_deleted(folder, store):
    folder.drop(at=T0, streamer="alice")
    folder.drop(at=T0, drop_id="d2", streamer="bob")
    recorder = recorder_for(folder, store)
    recorder.poll_once()
    recorder.delete_streamer("alice")
    assert [row["drop_id"] for row in rows(store, "SELECT * FROM drops")] == ["d2"]
    # The Drops data names no channel.
    folder.drops_data([captured(T0 + 60), captured(T0 + 60, drop_id="d2")])
    rebuild(store, folder)
    # Twitch reports the deleted claim again, too.
    folder.drop(at=T0 + 600, run=2, already_claimed=True)
    for _ in range(3):
        recorder.poll_once()
    assert [
        (row["drop_id"], row["source"]) for row in rows(store, "SELECT * FROM drops")
    ] == [("d2", "analytics")]


@pytest.mark.parametrize("restarted", [False, True])
def test_a_rebuilt_database_keeps_a_claim_made_after_a_delete(
    folder, store, monkeypatch, restarted
):
    folder.drop(at=T0, streamer="alice")
    recorder = recorder_for(folder, store)
    recorder.poll_once()
    recorder.delete_streamer("alice")  # at T0 + 60
    folder.drop(at=T0 + 120, run=2, drop_id="d3", claim_key="i-d3|d3", streamer="alice")
    recorder.poll_once()
    # Rebuilt later, with the journal still on disk.
    store_module = importlib.import_module("TwitchChannelPointsMiner.history.store")
    monkeypatch.setattr(store_module.time, "time", lambda: T0 + 1000)
    assert store.recover_if_corrupt(
        sqlite3.DatabaseError("database disk image is malformed")
    )
    if restarted:
        recorder.importer = type(recorder.importer)(store, folder.journal)
        recorder.backfill.importer = recorder.importer
    for _ in range(2):
        recorder.poll_once()
    assert [
        (row["drop_id"], row["streamer"]) for row in rows(store, "SELECT * FROM drops")
    ] == [("d3", "alice")]


def test_a_rebuilt_database_keeps_a_delete_made_before_any_journal_record(
    folder, store
):
    folder.drops_data([captured(T0)])
    recorder = recorder_for(folder, store)
    recorder.delete_streamer("alice")  # at T0 + 60, nothing journalled yet
    rebuild(store, folder)
    recorder.poll_once()
    assert len(rows(store, "SELECT * FROM drops")) == 1
    # Twitch then reports the claim, made before the delete, on her channel.
    folder.drop(at=T0 + 120, streamer="alice", already_claimed=True)
    recorder.poll_once()
    assert rows(store, "SELECT * FROM drops") == []


def test_a_saved_delete_at_the_same_position_keeps_its_time(folder, importer, store):
    importer.save_delete("alice", "", 0, T0 + 60)
    store.delete_streamer("alice", "", 0, deleted_at=T0 + 60)
    # A second delete, saved but never committed.
    importer.save_delete("alice", "", 0, T0 + 500)
    type(importer)(store, folder.journal).apply_saved_deletes()
    assert rows(store, "SELECT deleted_at FROM deleted_streamers") == [
        {"deleted_at": T0 + 500}
    ]


def test_deleted_claims_that_cannot_be_saved_are_imported_again(
    folder, importer, store, monkeypatch
):
    from TwitchChannelPointsMiner.history import importer as importer_module

    folder.drops_data([captured(T0)])
    backfill_for(store, folder, importer).poll()
    folder.drop(at=T0 + 5, streamer="alice")
    store.record_delete("alice", segment_name(1, 1), 10**6)

    def disk_full(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(importer_module, "save_deleted_drops", disk_full)
    with pytest.raises(Exception):
        importer.poll()
    # Not passed over as a damaged line: nothing changed.
    assert rows(store, "SELECT * FROM journal_health WHERE key = 'damaged_lines'") == []
    assert len(rows(store, "SELECT * FROM drops")) == 1
    monkeypatch.undo()
    importer.poll()
    assert rows(store, "SELECT * FROM drops") == []
    assert len(read_deleted_drops(folder.journal)) == 2


def test_a_saved_delete_the_database_never_committed_is_finished(
    folder, importer, store
):
    # Saved beside the journal, then the process stopped before the
    # import that removed the Drops data's copy committed.
    folder.drops_data([captured(T0), captured(T0, drop_id="d2")])
    backfill_for(store, folder, importer).poll()
    save_deleted_drops(
        folder.journal,
        [
            ("c:i-d1|d1", "d1", "Game A", T0 + 5, "journal"),
            ("a:d1|Game A", "d1", "Game A", T0, "analytics"),
        ],
        T0 + 5,
    )
    JournalImporter(store, folder.journal, monotonic=lambda: 0.0).poll()
    assert [row["drop_id"] for row in rows(store, "SELECT * FROM drops")] == ["d2"]


def test_a_claim_matched_to_a_deleted_one_stays_deleted_after_a_rebuild(folder, store):
    recorder = recorder_for(folder, store)
    folder.drops_data([captured(T0, streamer="alice")])
    recorder.poll_once()
    recorder.delete_streamer("alice")
    # Matched by its game, then reported without it after a rebuild.
    folder.drop(at=T0 + 30, already_claimed=True)
    recorder.poll_once()
    rebuild(store, folder)
    folder.drop(at=T0 + 600, run=2, already_claimed=True, game=None)
    for _ in range(3):
        recorder.poll_once()
    assert rows(store, "SELECT * FROM drops") == []


def test_a_deleted_claim_reported_with_its_game_later_stays_deleted(folder, store):
    recorder = recorder_for(folder, store)
    folder.drop(at=T0, streamer="alice", game=None)
    recorder.poll_once()
    recorder.delete_streamer("alice")
    # The game is known when Twitch reports the claim again; the Drops data
    # lists it under that game, also after a rebuild.
    folder.drop(at=T0 + 600, run=2, already_claimed=True)
    recorder.poll_once()
    folder.drops_data([captured(T0 + 600)])
    recorder.poll_once()
    assert rows(store, "SELECT * FROM drops") == []
    rebuild(store, folder)
    for _ in range(3):
        recorder.poll_once()
    assert rows(store, "SELECT * FROM drops") == []


def test_a_drops_data_copy_imported_after_a_delete_goes_with_the_claim(folder, store):
    recorder = recorder_for(folder, store)
    backfill, recorder.backfill = recorder.backfill, None
    folder.drop(at=T0, streamer="alice", game=None)
    recorder.poll_once()
    recorder.delete_streamer("alice")
    # The import, turned on later, lists the drop under its game; then the
    # claim is reported again with it.
    folder.drops_data([captured(T0 + 600)])
    recorder.backfill = backfill
    recorder.poll_once()
    assert backfill.status()["drops"]["done"]
    folder.drop(at=T0 + 900, run=2, already_claimed=True)
    recorder.poll_once()
    assert rows(store, "SELECT * FROM drops") == []


def test_a_claim_under_a_second_key_is_the_same_claim(folder, importer, store):
    folder.drop(at=T0)
    folder.drop(at=T0 + 600, run=2, claim_key="other-instance|d1")
    importer.poll()
    assert len(rows(store, "SELECT * FROM drops")) == 1


def test_a_deleted_imported_claim_reported_again_stays_deleted(folder, importer, store):
    folder.drops_data([captured(T0, streamer="alice")])
    backfill_for(store, folder, importer).poll()
    store.delete_streamer("alice", "", 0)
    # The same claim (the drop and category match), and the next repeat.
    folder.drop(at=T0 + 30, already_claimed=True)
    folder.drop(at=T0 + 3 * 86400, drop_id="d1#2", claim_key="i-d1|d1#2")
    importer.poll()
    assert [row["drop_id"] for row in rows(store, "SELECT * FROM drops")] == ["d1#2"]
    # Its own key is kept as deleted: the same claim reported again much
    # later, by a fresh importer, stays deleted.
    folder.drop(at=T0 + 9 * 86400, run=2, already_claimed=True)
    JournalImporter(store, folder.journal, monotonic=lambda: 0.0).poll()
    assert [row["drop_id"] for row in rows(store, "SELECT * FROM drops")] == ["d1#2"]


def test_retention_keeps_drops_and_game_totals(folder, importer, store):
    folder.add("live", at=T0, streamer="alice", broadcast_id="b1", game="Game A")
    folder.add("watch", at=T0 + 20, streamer="alice", broadcast_id="b1", seconds=20)
    folder.drop(at=T0 + 30)
    importer.poll()
    store.apply_retention(now=T0 + 10 * SECONDS_PER_DAY, retention_days=1)
    assert len(rows(store, "SELECT * FROM drops")) == 1
    assert game_totals(store) == {("Game A", "alice"): (20.0, 0)}


# -- schema 4 -----------------------------------------------------------------------
def test_a_schema_4_database_keeps_its_history(tmp_path, monkeypatch):
    path = str(tmp_path / "history.sqlite3")
    with closing(sqlite3.connect(path)) as connection, connection:
        for statement in _SCHEMA:
            connection.execute(statement)
        connection.execute(
            "INSERT INTO daily_stats (day, streamer, points_gained) "
            "VALUES ('2027-01-15', 'alice', 42)"
        )
        connection.execute("PRAGMA user_version=4")
    store_module = importlib.import_module("TwitchChannelPointsMiner.history.store")
    monkeypatch.setattr(store_module.time, "time", lambda: T0)

    store = HistoryStore(path)
    store.initialize()

    assert not any(".bak-" in name for name in os.listdir(tmp_path))
    with closing(sqlite3.connect(path)) as connection:
        assert (
            connection.execute("PRAGMA user_version").fetchone()[0]
            == HISTORY_SCHEMA_VERSION
        )
    assert rows(store, "SELECT points_gained FROM daily_stats") == [
        {"points_gained": 42}
    ]
    assert store.overview(now=T0)["games_since"] == T0
    assert store.games(now=T0)["games_since"] == T0
    # A new database had games from the start.
    fresh = HistoryStore(str(tmp_path / "fresh.sqlite3"))
    fresh.initialize()
    assert fresh.overview(now=T0)["games_since"] is None


# -- queries -----------------------------------------------------------------------
def test_games_and_drops_cover_the_window(folder, importer, store):
    day = SECONDS_PER_DAY
    folder.add("live", at=T0, streamer="alice", broadcast_id="b1", game="Game A")
    folder.add("watch", at=T0 + 20, streamer="alice", broadcast_id="b1", seconds=600)
    folder.add("live", at=T0, streamer="bob", broadcast_id="b2", game="Game B")
    folder.add("watch", at=T0 + 20, streamer="bob", broadcast_id="b2", seconds=60)
    folder.add("points", at=T0 + 30, streamer="bob", broadcast_id="b2", delta=10)
    folder.drop(at=T0 + 40, streamer="bob", game="Game B")
    folder.drop(at=T0 + 50, drop_id="q1", game=None, quest=True)
    # Older than a one-day window.
    folder.drop(at=T0 - 3 * day, drop_id="old", game="Game C")
    importer.poll()

    games = store.games(days=1, now=T0 + 60)["games"]
    assert [
        (item["game"], item["watch_seconds"], item["drops"], item["quests"])
        for item in games
    ] == [
        ("Game A", 600.0, 0, 0),
        ("Game B", 60.0, 1, 0),
        (None, 0.0, 1, 1),
    ]
    assert games[1]["points_gained"] == 10
    assert games[1]["streamers"] == 1
    # The quest's channel is unknown: no streamer.
    assert games[2]["streamers"] == 0
    assert [
        item["game"]
        for item in store.games(days=1, streamer="bob", now=T0 + 60)["games"]
    ] == ["Game B"]
    assert {item["game"] for item in store.games(days=7, now=T0 + 60)["games"]} == {
        "Game A",
        "Game B",
        "Game C",
        None,
    }

    listed = store.drops(days=1, now=T0 + 60)
    assert listed["total"] == 2
    assert [drop["drop_id"] for drop in listed["drops"]] == ["q1", "d1"]
    assert listed["drops"][0]["quest"] is True
    assert listed["drops"][1]["benefits"] == ["Badge"]
    assert "dedupe_key" not in listed["drops"][0]
    assert store.drops(days=7, game="Game C", now=T0 + 60)["total"] == 1
    assert store.drops(days=7, streamer="bob", now=T0 + 60)["total"] == 1

    overview = store.overview(days=1, now=T0 + 60)
    assert overview["window"]["drops"] == 2
    assert overview["today"]["drops"] == (2 if utc_day(T0) == utc_day(T0 + 60) else 0)
    assert overview["lifetime"]["drops"] == 3

    detail = store.streamer_detail("bob", days=1, now=T0 + 60)
    assert [drop["drop_id"] for drop in detail["drops"]] == ["d1"]
    assert [item["game"] for item in detail["games"]] == ["Game B"]


# -- API ---------------------------------------------------------------------------
def test_the_games_and_drops_endpoints(folder, importer, store, monkeypatch):
    from flask import Flask

    from TwitchChannelPointsMiner.history import web as history_web

    folder.drop(at=T0)
    importer.poll()
    store_module = importlib.import_module("TwitchChannelPointsMiner.history.store")
    monkeypatch.setattr(store_module.time, "time", lambda: T0 + 60)
    monkeypatch.setattr(history_web, "get_store", lambda: store)
    app = Flask(__name__)
    history_web.register_history(app)
    client = app.test_client()

    games = client.get("/history/games?days=7").get_json()
    assert [item["game"] for item in games["games"]] == ["Game A"]
    drops = client.get("/history/drops?days=7&game=Game%20A").get_json()
    assert drops["total"] == 1
    assert client.get("/history/drops?days=7&game=Other").get_json()["total"] == 0
    assert client.get("/history/drops?game=" + "x" * 201).status_code == 400
    assert client.get("/history/drops?limit=0").status_code == 400


# -- call sites ---------------------------------------------------------------------
def claiming_twitch(monkeypatch, status="ELIGIBLE_FOR_ALL", order=None):
    from TwitchChannelPointsMiner.classes.Twitch import Twitch

    twitch = object.__new__(Twitch)
    twitch.log_drop_checks = False
    twitch.track_drop_item_art = True
    twitch.watch_reward_campaigns = {}
    twitch.gql = SimpleNamespace(
        claim_drop_rewards=lambda instance: SimpleNamespace(status=status, errors=[])
    )

    def save(self, drop, **kwargs):
        if order is not None:
            order.append(("analytics", len(written(journal_module.JOURNAL, "drop"))))

    monkeypatch.setattr(Twitch, "_Twitch__save_drop_claim_analytics", save)
    return twitch


def claimed_drop(drop_id="drop-1"):
    from TwitchChannelPointsMiner.classes.entities.Drop import Drop

    drop = Drop(
        {
            "id": drop_id,
            "name": "Reward",
            "benefitEdges": [
                {"benefit": {"name": "Badge", "imageAssetURL": "https://x.test/b.png"}}
            ],
            "requiredMinutesWatched": 60,
            "startAt": "2020-01-01T00:00:00Z",
            "endAt": "2099-01-01T00:00:00Z",
        }
    )
    drop.drop_instance_id = "instance-1"
    return drop


def test_an_accepted_claim_is_journalled_before_the_drops_data(journal, monkeypatch):
    from TwitchChannelPointsMiner.classes.entities.Campaign import Campaign

    order = []
    twitch = claiming_twitch(monkeypatch, order=order)
    campaign = SimpleNamespace(
        id="campaign-1", name="Campaign", game={"displayName": "Game A"}, drops=[]
    )
    journal.note_drop_channel("alice", "drop-1")
    assert twitch.claim_drop(claimed_drop(), campaign=campaign) is True

    (record,) = written(journal, "drop")
    assert record["claim_key"] == "instance-1|drop-1"
    assert record["streamer"] == "alice"
    assert record["game"] == "Game A"
    assert record["campaign"] == "Campaign"
    assert record["campaign_id"] == "campaign-1"
    assert record["benefits"] == ["Badge"]
    assert record["image"] == "https://x.test/b.png"
    assert record["minutes_required"] == 60
    assert record["already_claimed"] is False
    assert order == [("analytics", 1)]
    assert Campaign  # the entity module imports


def test_a_claim_without_a_campaign_keeps_the_campaign_id(journal, monkeypatch):
    twitch = claiming_twitch(monkeypatch)
    # The inventory pass: only the inventory's campaign link knows the id.
    assert (
        twitch.claim_drop(
            claimed_drop(),
            category_name_override="Game A",
            campaign_link={"campaign_id": "campaign-9", "connected": True},
        )
        is True
    )
    drop = claimed_drop("drop-2")
    drop.drop_instance_id = "instance-2"
    # A quest: its campaign's id is passed on its own.
    assert twitch.claim_drop(drop, campaign_id_override="quest-1") is True
    assert [record["campaign_id"] for record in written(journal, "drop")] == [
        "campaign-9",
        "quest-1",
    ]


def test_a_quest_records_every_reward_it_gives(journal, monkeypatch):
    from TwitchChannelPointsMiner.classes.Twitch import Twitch

    twitch = claiming_twitch(monkeypatch)
    # The Drops tab shows a quest as one row, named for its first reward.
    monkeypatch.setattr(
        Twitch,
        "_Twitch__drop_variant_entries_from_drop",
        lambda self, drop: [{"name": "Quest", "benefit": "Badge"}],
    )
    drop = claimed_drop()
    drop.benefit_edges = [
        {"benefit": {"name": "Badge"}},
        {"benefit": {"name": "Emote"}},
    ]
    assert twitch.claim_drop(drop) is True
    (record,) = written(journal, "drop")
    assert record["benefits"] == ["Badge", "Emote"]


def test_a_claim_twitch_says_was_already_made_is_journalled(journal, monkeypatch):
    twitch = claiming_twitch(monkeypatch, status="DROP_INSTANCE_ALREADY_CLAIMED")
    assert twitch.claim_drop(claimed_drop(), category_name_override="Game A") is True
    (record,) = written(journal, "drop")
    assert record["already_claimed"] is True
    assert record["game"] == "Game A"


@pytest.mark.parametrize("outcome", ["network", "errors", "refused"])
@pytest.mark.parametrize("forgotten", [False, True])
def test_an_unwritten_claim_is_journalled_even_if_its_retry_fails(
    journal, monkeypatch, outcome, forgotten
):
    from TwitchChannelPointsMiner.classes import Twitch as twitch_module

    twitch = claiming_twitch(monkeypatch)
    real_append = journal.append
    monkeypatch.setattr(journal, "append", lambda kind, **fields: False)
    assert twitch.claim_drop(claimed_drop(), category_name_override="Game A")
    monkeypatch.setattr(journal, "append", real_append)
    if forgotten:
        # Another claim later pruned this one from the accepted claims.
        twitch.accepted_drop_claims.clear()
    else:
        twitch.accepted_drop_claims["instance-1"] -= (
            twitch_module.ACCEPTED_CLAIM_RETRY_SECONDS + 1
        )

    def claim(instance):
        if outcome == "network":
            raise twitch_module.RetryError("ClaimDrop", ["down"])
        if outcome == "errors":
            return SimpleNamespace(status=None, errors=["boom"])
        return SimpleNamespace(status="DROP_INSTANCE_ALREADY_FULFILLED", errors=[])

    twitch.gql = SimpleNamespace(claim_drop_rewards=claim)
    twitch.claim_drop(claimed_drop(), category_name_override="Game A")
    assert [record["claim_key"] for record in written(journal, "drop")] == [
        "instance-1|drop-1"
    ]


@pytest.mark.parametrize("retry", [False, True])
def test_a_claim_whose_record_was_not_written_is_journalled_when_seen_again(
    journal, monkeypatch, retry
):
    from TwitchChannelPointsMiner.classes import Twitch as twitch_module

    twitch = claiming_twitch(monkeypatch)
    real_append = journal.append
    monkeypatch.setattr(journal, "append", lambda kind, **fields: False)
    assert twitch.claim_drop(claimed_drop(), category_name_override="Game A")
    assert written(journal, "drop") == []
    monkeypatch.setattr(journal, "append", real_append)
    if retry:
        # Past the wait: the claim is sent again, and accepted again.
        twitch.accepted_drop_claims["instance-1"] -= (
            twitch_module.ACCEPTED_CLAIM_RETRY_SECONDS + 1
        )
    assert twitch.claim_drop(claimed_drop(), category_name_override="Game A")
    assert twitch.claim_drop(claimed_drop(), category_name_override="Game A")
    assert [record["claim_key"] for record in written(journal, "drop")] == [
        "instance-1|drop-1"
    ]


@pytest.mark.parametrize("forgotten", [False, True])
@pytest.mark.parametrize("broken", ["rewards", "journal", "lookup"])
def test_a_journal_failure_does_not_stop_a_claim_retry(
    journal, monkeypatch, forgotten, broken
):
    from TwitchChannelPointsMiner.classes import Twitch as twitch_module
    from TwitchChannelPointsMiner.classes.Twitch import Twitch

    twitch = claiming_twitch(monkeypatch)
    real_append = journal.append
    monkeypatch.setattr(journal, "append", lambda kind, **fields: False)
    assert twitch.claim_drop(claimed_drop(), category_name_override="Game A")
    monkeypatch.setattr(journal, "append", real_append)
    if forgotten:
        twitch.accepted_drop_claims.clear()
    else:
        twitch.accepted_drop_claims["instance-1"] -= (
            twitch_module.ACCEPTED_CLAIM_RETRY_SECONDS + 1
        )

    def boom(*args, **kwargs):
        raise ValueError("boom")

    if broken == "rewards":
        monkeypatch.setattr(Twitch, "_Twitch__drop_variant_entries_from_drop", boom)
    elif broken == "journal":
        monkeypatch.setattr(Twitch, "_Twitch__journal_drop_claim", boom)
    else:
        monkeypatch.setattr(journal, "has_unwritten_claim", boom)
    sent = []
    twitch.gql = SimpleNamespace(
        claim_drop_rewards=lambda instance: sent.append(instance)
        or SimpleNamespace(status="DROP_INSTANCE_ALREADY_FULFILLED", errors=[])
    )
    twitch.claim_drop(claimed_drop(), category_name_override="Game A")
    # The claim request is still sent.
    assert sent == ["instance-1"]


@pytest.mark.parametrize("broken", ["rewards", "drops_data"])
def test_an_accepted_claim_is_reported_claimed_whatever_its_records_raise(
    journal, monkeypatch, broken
):
    from TwitchChannelPointsMiner.classes.Twitch import Twitch

    twitch = claiming_twitch(monkeypatch)
    calls = []

    def boom(*args, **kwargs):
        calls.append(broken)
        raise ValueError("boom")

    if broken == "rewards":
        monkeypatch.setattr(Twitch, "_Twitch__drop_variant_entries_from_drop", boom)
    else:
        monkeypatch.setattr(Twitch, "_Twitch__save_drop_claim_analytics", boom)
    assert twitch.claim_drop(claimed_drop(), category_name_override="Game A") is True
    assert calls
    # Accepted: not retried as a failed claim.
    assert "instance-1" in twitch.accepted_drop_claims


def test_an_accepted_quest_claim_is_recorded_when_its_rows_raise(journal, monkeypatch):
    from TwitchChannelPointsMiner.classes.Twitch import Twitch

    twitch = claiming_twitch(monkeypatch)
    stored = {
        "id": "drop-1",
        "_reward_group": {"id": "drop-1"},
        "self": {"dropInstanceID": "instance-1"},
    }
    twitch.watch_reward_campaigns = {"c1": {"id": "c1", "timeBasedDrops": [stored]}}
    monkeypatch.setattr(
        Twitch, "_Twitch__note_accepted_reward_claim", lambda self, c, d: None
    )

    def boom(self, campaign, earned):
        raise TypeError("boom")

    monkeypatch.setattr(Twitch, "_Twitch__finish_earned_reward_rows", boom)
    assert twitch.claim_drop(claimed_drop(), category_name_override="Game A") is True
    assert stored["self"]["dropInstanceID"] is None
    (record,) = written(journal, "drop")
    assert record["drop_id"] == "drop-1"
    assert record["quest"] is True


def test_an_accepted_claims_rewards_are_read_once(journal, monkeypatch):
    from TwitchChannelPointsMiner.classes.Twitch import Twitch

    twitch = claiming_twitch(monkeypatch)
    real = Twitch._Twitch__drop_variant_entries_from_drop
    reads = []

    def counting(self, drop):
        reads.append(drop.id)
        return real(self, drop)

    monkeypatch.setattr(Twitch, "_Twitch__drop_variant_entries_from_drop", counting)
    saved = []
    monkeypatch.setattr(
        Twitch,
        "_Twitch__save_drop_claim_analytics",
        lambda self, drop, **kwargs: saved.append(kwargs["benefit_override"]),
    )
    assert twitch.claim_drop(claimed_drop(), category_name_override="Game A") is True
    assert reads == ["drop-1"]
    assert saved == ["Badge"]
    assert written(journal, "drop")[0]["benefits"] == ["Badge"]


def test_one_reward_failing_to_save_does_not_skip_the_others(journal, monkeypatch):
    from TwitchChannelPointsMiner.classes.Twitch import Twitch

    twitch = claiming_twitch(monkeypatch)
    monkeypatch.setattr(
        Twitch,
        "_Twitch__drop_variant_entries_from_drop",
        lambda self, drop: [
            {"name": "Badge", "benefit": "Badge"},
            {"name": "Emote", "benefit": "Emote"},
            {"name": "Skin", "benefit": "Skin"},
        ],
    )
    attempted = []

    def save(self, drop, **kwargs):
        attempted.append(kwargs["benefit_override"])
        if kwargs["benefit_override"] == "Badge":
            raise OSError("disk full")

    monkeypatch.setattr(Twitch, "_Twitch__save_drop_claim_analytics", save)
    assert twitch.claim_drop(claimed_drop(), category_name_override="Game A") is True
    assert attempted == ["Badge", "Emote", "Skin"]
    assert "instance-1" in twitch.accepted_drop_claims


def test_a_refused_or_unlinked_claim_is_not_journalled(journal, monkeypatch):
    from TwitchChannelPointsMiner.classes.Twitch import Twitch

    twitch = claiming_twitch(monkeypatch, status="DROP_INSTANCE_NOT_ELIGIBLE")
    assert twitch.claim_drop(claimed_drop()) is False
    twitch = claiming_twitch(monkeypatch)
    twitch.gql = SimpleNamespace(
        claim_drop_rewards=lambda instance: SimpleNamespace(
            status="ELIGIBLE_FOR_ALL", errors=[], is_user_account_connected=False
        )
    )
    monkeypatch.setattr(
        Twitch,
        "_Twitch__record_unlinked_claim",
        lambda self, drop, now, **kwargs: False,
    )
    assert twitch.claim_drop(claimed_drop()) is False
    assert written(journal, "drop") == []
