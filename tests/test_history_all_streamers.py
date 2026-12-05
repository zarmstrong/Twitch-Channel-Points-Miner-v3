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
from TwitchChannelPointsMiner.history.store import (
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
    return time.time()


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


def test_listed_tables_are_the_tables_a_delete_clears(store):
    # The list reads exactly the tables a delete clears, so it lists a
    # streamer while a delete has rows to remove for it, and no longer after.
    assert [table for table, _, _ in _STREAMER_LAST_SEEN] == list(_STREAMER_TABLES)
    assert {table for table, _, _ in _STREAMER_LAST_SEEN} == set(_STREAMER_TABLES)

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

    # Every listed table is real and has a streamer column, and a new
    # per-streamer table can't be left out of both lists unnoticed.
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
        # A streamer only a day-keyed table and a key table still name.
        connection.execute(
            "INSERT INTO counted_broadcasts (streamer, broadcast_id, day) "
            "VALUES ('dave', 'd1', ?)",
            (old_day,),
        )
        connection.execute(
            "INSERT INTO spend_keys (spend_key, streamer, run) "
            "VALUES ('s1', 'erin', 1)"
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
