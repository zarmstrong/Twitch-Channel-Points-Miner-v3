"""The History tab's list of every streamer with History (issue #397).

``/history/streamers`` lists only streamers with daily totals in the chosen
window (365 days at most), so a streamer last seen more than a year ago, or
one with only events, could not be opened or deleted from the tab.
``/history/streamers/all`` lists them whatever their age.
"""

import time
from types import SimpleNamespace

import pytest
from flask import Flask

from TwitchChannelPointsMiner.history import web as history_web
from TwitchChannelPointsMiner.history.importer import JournalImporter
from TwitchChannelPointsMiner.history.journal import Journal
from TwitchChannelPointsMiner.history.journal import read_deleted_drops
from TwitchChannelPointsMiner.history.store import (
    _STREAMER_KEY_TABLES,
    _STREAMER_LAST_SEEN,
    _STREAMER_TABLES,
    HistoryStore,
    day_start,
    utc_day,
)

DAY = 86400


def _streamer(name, online=True):
    return SimpleNamespace(
        username=name,
        is_online=online,
        explicitly_configured=True,
        from_followers=False,
        from_category=False,
        from_badge_campaign=False,
        from_wildcard_category=False,
        stream=SimpleNamespace(broadcast_id=f"{name}-b1", game={"name": "Game"}),
    )


@pytest.fixture
def now():
    # Mid-day UTC: windows end at the next 00:00 UTC (_window_end) and the
    # routes take "today" from the wall clock, so carol's event, recorded
    # 20 s after `now`, fell on tomorrow just before midnight (#538).
    return day_start(utc_day(time.time())) + DAY / 2


@pytest.fixture
def store(tmp_path, now):
    """alice is active now; carol has only an event (the importer writes
    events and nothing else for it); bob's History is 400 days old."""

    folder = str(tmp_path / "history")
    clock = {"wall": now, "mono": 0.0}
    journal = Journal(clock=lambda: clock["wall"], monotonic=lambda: clock["mono"])
    journal.start(folder)
    alice = _streamer("alice")
    journal.record_live(alice)
    journal.watch_selection({"alice": (alice, "points")})
    clock["wall"] += 20
    clock["mono"] += 20
    journal.watch_attempt(alice, True)
    journal.record_event(_streamer("carol", online=False), "WIN", "A prediction", 50)
    instance = HistoryStore(tmp_path / "history.sqlite3")
    instance.initialize()
    instance.active_run = journal.run
    JournalImporter(instance, folder).poll()
    journal.stop()

    old = now - 400 * DAY
    old_day = utc_day(old)
    with instance.transaction() as connection:
        connection.execute(
            """
            INSERT INTO daily_stats (day, streamer, watch_seconds, watch_sessions,
                                     points_gained, first_seen, last_seen)
            VALUES (?, 'bob', 600, 1, 120, ?, ?)
            """,
            (old_day, old - 600, old),
        )
        connection.execute(
            """
            INSERT INTO points (streamer, ts, balance, delta, reason, dedupe_key)
            VALUES ('bob', ?, 500, 120, 'WATCH', 'test:bob:1')
            """,
            (old,),
        )
        connection.execute(
            """
            INSERT INTO watch_sessions (streamer, run, started_at, ended_at,
                                        last_seen_at, watch_seconds)
            VALUES ('bob', 1, ?, ?, ?, 600)
            """,
            (old - 600, old, old),
        )
        connection.execute(
            """
            INSERT INTO daily_game_stats (day, game, streamer, watch_seconds,
                                          points_gained)
            VALUES (?, 'Game', 'bob', 600, 120)
            """,
            (old_day,),
        )
    return instance


@pytest.fixture
def client(monkeypatch, store):
    monkeypatch.setattr(history_web, "get_store", lambda: store)
    app = Flask(__name__)
    history_web.register_history(app)
    return app.test_client()


def _names(response):
    assert response.status_code == 200
    return [item["streamer"] for item in response.get_json()["streamers"]]


def _row_count(store, streamer):
    with store._read_connection() as connection:
        return sum(
            connection.execute(
                f"SELECT COUNT(*) FROM {table} WHERE streamer = ?", (streamer,)
            ).fetchone()[0]
            for table in _STREAMER_TABLES
        )


# Schema tables with a ``streamer`` column that hold no streamer's History.
_NOT_STREAMER_HISTORY = {
    # Where a delete records its cutoff: it outlives the delete on purpose,
    # so the journal's older records of the streamer stay deleted, and a
    # streamer listed by it alone has nothing left to delete.
    "deleted_streamers",
}


def test_listed_tables_are_the_tables_a_delete_clears_but_the_keys(store):
    # The list reads the tables a delete clears except the dedupe key
    # tables, whose streamers are always in daily_stats too (see
    # _STREAMER_KEY_TABLES and test_streamers_with_key_rows_are_listed...).
    listed = [table for table, _, _ in _STREAMER_LAST_SEEN]
    assert _STREAMER_KEY_TABLES == ("points_keys", "spend_keys")
    assert len(set(_STREAMER_TABLES)) == len(_STREAMER_TABLES)
    assert set(listed) == set(_STREAMER_TABLES) - set(_STREAMER_KEY_TABLES)
    assert set(_STREAMER_KEY_TABLES) <= set(_STREAMER_TABLES)
    assert "daily_stats" in listed

    with store._read_connection() as connection:
        tables = [
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name NOT LIKE 'sqlite_%'"
            )
        ]
        with_streamer = set()
        for table in tables:
            columns = connection.execute(f"PRAGMA table_info({table})")
            if "streamer" in [column[1] for column in columns]:
                with_streamer.add(table)

    # Every table a delete clears is real and has a streamer column, and a
    # new per-streamer table can't be left out of the delete unnoticed.
    assert set(_STREAMER_TABLES) <= with_streamer
    assert with_streamer - _NOT_STREAMER_HISTORY == set(_STREAMER_TABLES)
    assert _NOT_STREAMER_HISTORY <= set(tables)


def test_windowed_list_misses_old_and_event_only_streamers(client):
    # The gap the all-time list closes: the longest window lists only alice.
    assert _names(client.get("/history/streamers?days=365")) == ["alice"]


def test_all_streamers_lists_every_streamer_with_history(client, store, now):
    response = client.get("/history/streamers/all")
    items = response.get_json()["streamers"]

    assert sorted(item["streamer"] for item in items) == ["alice", "bob", "carol"]
    by_name = {item["streamer"]: item for item in items}
    assert now <= by_name["alice"]["last_seen"] <= now + 20
    assert by_name["carol"]["last_seen"] == pytest.approx(now + 20)
    assert by_name["bob"]["last_seen"] == pytest.approx(now - 400 * DAY)
    # Newest first.
    times = [item["last_seen"] for item in items]
    assert times == sorted(times, reverse=True)
    assert items[-1]["streamer"] == "bob"


def test_all_streamers_uses_day_only_tables_and_lists_timeless_rows(store, now):
    old_day = utc_day(now - 500 * DAY)
    with store.transaction() as connection:
        # A streamer only a day-keyed table still names.
        connection.execute(
            "INSERT INTO counted_broadcasts (streamer, broadcast_id, day) "
            "VALUES ('dave', 'd1', ?)",
            (old_day,),
        )
        # One whose only row has no time that can be read.
        connection.execute(
            "INSERT INTO counted_broadcasts (streamer, broadcast_id, day) "
            "VALUES ('erin', 'e1', 'not a day')"
        )
        # A drop with no channel is nobody's History.
        connection.execute(
            "INSERT INTO drops (ts, streamer, drop_id, dedupe_key) "
            "VALUES (?, NULL, 'x', 'drop:x')",
            (now,),
        )

    items = store.all_streamers()

    names = [item["streamer"] for item in items]
    # Then the older ones; a streamer with no time comes last.
    assert set(names[:2]) == {"alice", "carol"}
    assert names[2:] == ["bob", "dave", "erin"]
    assert items[3]["last_seen"] == day_start(old_day)
    assert items[4]["last_seen"] is None


@pytest.mark.parametrize("name", ["bob", "carol"])
def test_old_and_event_only_streamers_open_and_delete(client, store, name):
    assert name in _names(client.get("/history/streamers/all"))

    # The existing drill-down opens for them, with the window empty.
    response = client.get(f"/history/streamer/{name}?days=365")
    assert response.status_code == 200
    detail = response.get_json()
    assert detail["streamer"] == name
    assert detail["summary"]["streamer"] == name
    assert detail["summary"]["points_gained"] == 0
    if name == "bob":
        # Its all-time totals still describe it.
        assert detail["summary"]["lifetime"]["points_gained"] == 120
        assert detail["daily"] == []
    else:
        assert [event["type"] for event in detail["events"]] == ["win"]

    # The existing delete removes all of it.
    response = client.delete(f"/history/streamer/{name}")
    assert response.status_code == 200
    assert response.get_json()["deleted"]
    assert _row_count(store, name) == 0

    # Listed nowhere afterwards.
    assert name not in _names(client.get("/history/streamers/all"))
    assert name not in _names(client.get("/history/streamers?days=3650"))
    events = client.get("/history/events?days=3650").get_json()["events"]
    assert name not in {event["streamer"] for event in events}
    # The other streamers keep their History.
    assert "alice" in _names(client.get("/history/streamers/all"))


def test_streamers_with_key_rows_are_listed_through_daily_stats(tmp_path, now):
    # The list does not read points_keys or spend_keys (they carry no time
    # and are not indexed by streamer).  The importer writes a key row only
    # with a daily_stats row for the same streamer, which retention keeps,
    # so a streamer with key rows is listed even once its points are pruned.
    folder = str(tmp_path / "history")
    clock = {"wall": now, "mono": 0.0}
    journal = Journal(clock=lambda: clock["wall"], monotonic=lambda: clock["mono"])
    journal.start(folder)
    frank = _streamer("frank", online=False)
    # A balance-only message (no delta), with an upstream time far from the
    # journal's, and an earn.
    journal.record_points_message(
        frank, "points-spent", {"timestamp": now - 30 * DAY, "balance": {"balance": 9}}
    )
    journal.record_points_message(
        frank,
        "points-earned",
        {
            "timestamp": now,
            "balance": {"balance": 19},
            "point_gain": {"reason_code": "WATCH", "total_points": 10},
        },
    )
    journal.record_spend(frank, "redemption", 0, "redemption:r1")
    instance = HistoryStore(tmp_path / "history.sqlite3")
    instance.initialize()
    JournalImporter(instance, folder).poll()
    journal.stop()

    def count(table):
        with instance._read_connection() as connection:
            return connection.execute(
                f"SELECT COUNT(*) FROM {table} WHERE streamer = 'frank'"
            ).fetchone()[0]

    assert count("points_keys") == 2
    assert count("spend_keys") == 1
    assert [item["streamer"] for item in instance.all_streamers()] == ["frank"]

    # Retention prunes the raw rows, not the keys or the daily totals.
    instance.apply_retention(now=now + 1000 * DAY, retention_days=30)
    assert count("points") == 0
    assert count("points_keys") == 2
    assert count("daily_stats") >= 1
    items = instance.all_streamers()
    assert [item["streamer"] for item in items] == ["frank"]
    assert items[0]["last_seen"] == pytest.approx(now)

    # Delete still clears the keys.
    counts = instance.delete_streamer("frank", "", 0)
    assert counts["points_keys"] == 2
    assert counts["spend_keys"] == 1
    assert instance.all_streamers() == []


def test_key_rows_alone_are_not_read_by_the_list(store):
    # A state the importer never leaves (see the test above): the list does
    # not scan the key tables, so it does not list such a streamer.
    with store.transaction() as connection:
        connection.execute(
            "INSERT INTO spend_keys (spend_key, streamer, run) "
            "VALUES ('s1', 'erin', 1)"
        )
        connection.execute(
            "INSERT INTO points_keys (msg_key, streamer, run) "
            "VALUES ('m1', 'erin', 1)"
        )

    assert "erin" not in [item["streamer"] for item in store.all_streamers()]
    # A delete still clears them.
    assert store.delete_streamer("erin", "", 0) == {"points_keys": 1, "spend_keys": 1}


def _insert_legacy_rows(store, now):
    """Rows an earlier build might have stored without cleaning the name."""

    with store.transaction() as connection:
        connection.execute(
            "INSERT INTO points (streamer, ts, balance, delta, reason, dedupe_key) "
            "VALUES (' Alice ', ?, 1, 1, 'WATCH', 'legacy:1')",
            (now + 500,),
        )
        connection.execute(
            "INSERT INTO daily_stats (day, streamer, first_seen, last_seen) "
            "VALUES (?, 'ALICE', ?, ?)",
            (utc_day(now - 3 * DAY), now - 3 * DAY, now - 3 * DAY),
        )
        connection.execute(
            "INSERT INTO drops (ts, streamer, drop_id, game, dedupe_key) "
            "VALUES (?, 'Alice', 'legacy-drop', 'Game', 'drop:legacy')",
            (now - DAY,),
        )
        # Non-ASCII spaces and case, which SQLite's TRIM and LOWER keep.
        connection.execute(
            "INSERT INTO events (streamer, ts, type, dedupe_key) "
            "VALUES (?, ?, 'win', 'legacy:2')",
            ("　ZOË ", now - 2 * DAY),
        )
        connection.execute(
            "INSERT INTO spend_keys (spend_key, streamer, run) "
            "VALUES ('legacy:s', ' Alice ', 1)"
        )
        # Spaces only: nobody's.
        connection.execute(
            "INSERT INTO events (streamer, ts, type, dedupe_key) "
            "VALUES ('  ', ?, 'win', 'legacy:3')",
            (now,),
        )


def test_legacy_names_are_listed_cleaned_and_merged(store, now):
    _insert_legacy_rows(store, now)

    items = store.all_streamers()

    names = [item["streamer"] for item in items]
    assert sorted(names) == ["alice", "bob", "carol", "zoë"]
    by_name = {item["streamer"]: item for item in items}
    # alice's newest time is the legacy points row's.
    assert by_name["alice"]["last_seen"] == pytest.approx(now + 500)
    assert by_name["zoë"]["last_seen"] == pytest.approx(now - 2 * DAY)
    assert names[0] == "alice"


def test_listed_legacy_names_open_and_delete(client, store, now, tmp_path):
    _insert_legacy_rows(store, now)

    for name in ("alice", "zoë"):
        assert name in _names(client.get("/history/streamers/all"))
        # The drill-down opens and shows the rows of every spelling (see
        # test_history_detail_legacy_names.py).
        response = client.get(f"/history/streamer/{name}?days=365")
        assert response.status_code == 200
        assert response.get_json()["streamer"] == name
        assert response.get_json()["events" if name == "zoë" else "drops"]

        response = client.delete(f"/history/streamer/{name}")
        assert response.status_code == 200
        assert response.get_json()["deleted"]
        assert name not in _names(client.get("/history/streamers/all"))

    with store._read_connection() as connection:
        left = {
            row[0]
            for table in _STREAMER_TABLES
            for row in connection.execute(f"SELECT DISTINCT streamer FROM {table}")
        }
        deleted = {
            row[0]: row[1]
            for row in connection.execute(
                "SELECT streamer, segment FROM deleted_streamers"
            )
        }
        deleted_drops = [
            row[0]
            for row in connection.execute("SELECT drop_id FROM deleted_drop_keys")
        ]
    # Every spelling is gone, and the rest is kept.
    assert left == {"bob", "carol", "  "}
    # The deletes are recorded under the cleaned names, which the journal
    # import compares records with.
    assert set(deleted) == {"alice", "zoë"}
    # The legacy claim is recorded as deleted, in the database and beside
    # the journal, so it is not counted again.
    assert deleted_drops == ["legacy-drop"]
    assert [drop[1] for drop in read_deleted_drops(str(tmp_path / "history"))] == [
        "legacy-drop"
    ]


def test_delete_counts_include_legacy_rows(store, now):
    _insert_legacy_rows(store, now)
    with store.transaction() as connection:
        claims = store.drop_claims_of(" ALICE", connection)
        counts = store.delete_streamer("alice", "", 0, connection=connection)

    assert [claim[1] for claim in claims] == ["legacy-drop"]
    assert counts["drops"] == 1
    assert counts["spend_keys"] == 1
    assert counts["daily_stats"] >= 2  # the journal's row and 'ALICE'
    assert counts["points"] >= 1


def test_all_streamers_returns_503_until_history_is_ready(monkeypatch):
    monkeypatch.setattr(history_web, "get_store", lambda: None)
    app = Flask(__name__)
    history_web.register_history(app)
    response = app.test_client().get("/history/streamers/all")
    assert response.status_code == 503


def test_all_streamers_requires_dashboard_authentication(monkeypatch, store, tmp_path):
    from TwitchChannelPointsMiner.classes.AnalyticsServer import AnalyticsServer
    from TwitchChannelPointsMiner.classes.Settings import Settings

    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)
    monkeypatch.setattr(history_web, "get_store", lambda: store)
    server = AnalyticsServer(password="secret")
    client = server.app.test_client()

    assert client.get("/history/streamers/all").status_code == 401
