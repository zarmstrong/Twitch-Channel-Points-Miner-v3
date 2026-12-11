"""A streamer's drill-down reads every spelling of their name (PR #481).

The list of every streamer lists rows an earlier build stored under another
spelling ("Alice", " alice ") under the cleaned name ("alice"), so opening
that entry must show those rows too, merged as one streamer, and nobody
else's.
"""

import json
import time

import pytest
from flask import Flask

from TwitchChannelPointsMiner.history import web as history_web
from TwitchChannelPointsMiner.history.store import (
    _DETAIL_NAME_TABLES,
    _STREAMER_INDEXED_TABLES,
    _STREAMER_TABLES,
    HistoryStore,
    day_start,
    utc_day,
)

DAY = 86400
# Names that clean to something else, or belong to someone else.
OTHERS = ("alicex", "bob", "al ice")


@pytest.fixture
def now():
    return time.time()


@pytest.fixture
def store(tmp_path):
    instance = HistoryStore(tmp_path / "history.sqlite3")
    instance.initialize()
    # Open streams of run 1 are live.
    instance.active_run = 1
    return instance


def _daily(connection, day, streamer, values, first_seen, last_seen):
    watch, watch_sessions, stream_sessions, gained, spent, streaks = values
    connection.execute(
        """
        INSERT INTO daily_stats (day, streamer, watch_seconds, watch_sessions,
                                 stream_sessions, points_gained, points_spent,
                                 streak_count, first_seen, last_seen)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (day, streamer, *values, first_seen, last_seen),
    )


def _watch(connection, streamer, started_at, ended_at, last_seen_at, seconds):
    return connection.execute(
        """
        INSERT INTO watch_sessions (streamer, run, started_at, ended_at,
                                    last_seen_at, watch_seconds)
        VALUES (?, 1, ?, ?, ?, ?)
        """,
        (streamer, started_at, ended_at, last_seen_at, seconds),
    ).lastrowid


def _stream(connection, streamer, broadcast_id, started_at, ended_at, last_seen):
    return connection.execute(
        """
        INSERT INTO streams (streamer, broadcast_id, run, started_at, ended_at,
                             end_reason, last_seen_at)
        VALUES (?, ?, 1, ?, ?, ?, ?)
        """,
        (
            streamer,
            broadcast_id,
            started_at,
            ended_at,
            "offline" if ended_at is not None else None,
            last_seen,
        ),
    ).lastrowid


def _event(connection, streamer, ts, kind, key, metadata=None):
    connection.execute(
        """
        INSERT INTO events (streamer, ts, type, metadata, dedupe_key)
        VALUES (?, ?, ?, ?, ?)
        """,
        (streamer, ts, kind, json.dumps(metadata) if metadata else None, key),
    )


def _point(connection, streamer, ts, key):
    connection.execute(
        """
        INSERT INTO points (streamer, ts, balance, delta, reason, dedupe_key)
        VALUES (?, ?, 1, 1, 'WATCH', ?)
        """,
        (streamer, ts, key),
    )


def _drop(connection, streamer, ts, drop_id, game):
    connection.execute(
        """
        INSERT INTO drops (ts, streamer, drop_id, game, dedupe_key)
        VALUES (?, ?, ?, ?, ?)
        """,
        (ts, streamer, drop_id, game, f"drop:{drop_id}"),
    )


def _game(connection, day, game, streamer, watch, points):
    connection.execute(
        """
        INSERT INTO daily_game_stats (day, game, streamer, watch_seconds,
                                      points_gained)
        VALUES (?, ?, ?, ?, ?)
        """,
        (day, game, streamer, watch, points),
    )


def _insert(store, now):
    """alice's rows under "alice", "Alice", " alice " and "ALICE" (daily
    totals only), and other streamers' rows that must stay out."""

    today = utc_day(now)
    yesterday = utc_day(now - DAY)
    old = utc_day(now - 200 * DAY)
    ids = {}
    with store.transaction() as connection:
        # Two spellings (three) for today, one for yesterday, one outside
        # the window: lifetime only.
        _daily(connection, today, "alice", (100, 1, 1, 10, 1, 1), now - 1000, now - 500)
        _daily(connection, today, "Alice", (50, 2, 0, 5, 2, 0), now - 2000, now - 100)
        _daily(connection, today, "ALICE", (1, 0, 0, 1, 0, 0), now - 1500, now - 1400)
        _daily(
            connection,
            yesterday,
            " alice ",
            (30, 0, 0, 3, 0, 0),
            now - DAY - 100,
            now - DAY,
        )
        _daily(connection, old, "Alice", (0, 0, 0, 1000, 0, 0), None, None)

        # An ended session under the cleaned name; the open one under a
        # legacy spelling.
        ids["ended_watch"] = _watch(
            connection, "alice", now - 3000, now - 2000, now - 2000, 1000
        )
        ids["active_watch"] = _watch(
            connection, "Alice", now - 900, None, now - 30, 870
        )
        # The broadcast before the live one ended 1400 s before it started:
        # one logical stream for the watch streak, though stored under
        # another spelling.
        ids["ended_stream"] = _stream(
            connection, "alice", "b1", now - 3000, now - 2000, now - 2000
        )
        ids["live_stream"] = _stream(
            connection, " alice ", "b2", now - 600, None, now - 10
        )

        # The streak was claimed in b1 (stored as "Alice"); an older streak
        # under " alice " is outside the logical stream.
        _event(
            connection,
            "Alice",
            now - 2500,
            "watch_streak",
            "e:streak",
            {"broadcast_id": "b1"},
        )
        _event(connection, " alice ", now - 50 * DAY, "watch_streak", "e:old-streak")
        _event(connection, "alice", now - 50, "win", "e:win")

        _point(connection, "alice", now - 400, "p:1")
        _point(connection, "Alice", now - 300, "p:2")
        _point(connection, " alice ", now - 200, "p:3")

        _drop(connection, "Alice", now - 1000, "d1", "Game")
        _drop(connection, "alice", now - 900, "d2", "Game")

        _game(connection, today, "Game", "alice", 100, 10)
        _game(connection, today, "Game", "Alice", 50, 5)
        _game(connection, yesterday, "Other", " alice ", 30, 0)

        # Other streamers, each with a row in every table read, newer than
        # alice's, so a leak would show.
        for index, other in enumerate(OTHERS):
            _daily(connection, today, other, (5000, 9, 9, 5000, 9, 9), now - 5, now - 1)
            _watch(connection, other, now - 100, None, now - 1, 99)
            _stream(connection, other, f"o{index}", now - 100, None, now - 1)
            _event(
                connection,
                other,
                now - 1,
                "watch_streak",
                f"o:streak:{index}",
                {"broadcast_id": f"o{index}"},
            )
            _event(connection, other, now - 1, "win", f"o:win:{index}")
            _point(connection, other, now - 1, f"o:p:{index}")
            _drop(connection, other, now - 1, f"o-d{index}", "Game")
            _game(connection, today, "Game", other, 999, 99)
    return ids


def test_detail_merges_every_spelling(store, now):
    ids = _insert(store, now)

    detail = store.streamer_detail("alice", days=90, now=now)

    assert detail["streamer"] == "alice"
    # One row per day, summed over the spellings, under the cleaned name.
    daily = {row["day"]: row for row in detail["daily"]}
    assert len(daily) == len(detail["daily"]) == 2
    today = daily[utc_day(now)]
    assert today["streamer"] == "alice"
    assert today["watch_seconds"] == 151
    assert today["watch_sessions"] == 3
    assert today["stream_sessions"] == 1
    assert today["points_gained"] == 16
    assert today["points_spent"] == 3
    assert today["streak_count"] == 1
    assert today["first_seen"] == pytest.approx(now - 2000)
    assert today["last_seen"] == pytest.approx(now - 100)
    assert daily[utc_day(now - DAY)]["points_gained"] == 3

    assert {item["id"] for item in detail["watch_sessions"]} == {
        ids["ended_watch"],
        ids["active_watch"],
    }
    active = [item["id"] for item in detail["watch_sessions"] if item["active"]]
    assert active == [ids["active_watch"]]
    assert {item["id"] for item in detail["streams"]} == {
        ids["ended_stream"],
        ids["live_stream"],
    }
    live = [item["id"] for item in detail["streams"] if item["active"]]
    assert live == [ids["live_stream"]]
    assert sorted(item["dedupe_key"] for item in detail["events"]) == [
        "e:old-streak",
        "e:streak",
        "e:win",
    ]
    assert [item["dedupe_key"] for item in detail["points"]] == ["p:3", "p:2", "p:1"]
    assert [item["drop_id"] for item in detail["drops"]] == ["d2", "d1"]

    games = {item["game"]: item for item in detail["games"]}
    assert set(games) == {"Game", "Other"}
    assert games["Game"]["watch_seconds"] == 150
    assert games["Game"]["points_gained"] == 15
    assert games["Game"]["drops"] == 2
    # "alice" and "Alice" are one channel.
    assert games["Game"]["streamers"] == 1
    assert games["Other"]["streamers"] == 1

    for key in ("watch_sessions", "streams", "events", "points", "drops"):
        assert {item["streamer"] for item in detail[key]} == {"alice"}, key


def test_detail_summary_merges_every_spelling(store, now):
    ids = _insert(store, now)

    summary = store.streamer_detail("alice", days=90, now=now)["summary"]

    assert summary["streamer"] == "alice"
    assert summary["points_gained"] == 19
    assert summary["points_spent"] == 3
    assert summary["watch_seconds"] == 181
    assert summary["watch_sessions"] == 3
    assert summary["stream_sessions"] == 1
    assert summary["streak_count"] == 1
    assert summary["first_seen"] == pytest.approx(now - DAY - 100)
    # The live stream's newest record, stored under " alice ".
    assert summary["last_seen"] == pytest.approx(now - 10)
    assert summary["lifetime"] == {
        "streamer": "alice",
        "points_gained": 1019,
        "points_spent": 3,
        "watch_seconds": 181.0,
        "streak_count": 1,
    }
    # Found under "Alice" and " alice ", reported as "alice".
    assert summary["active_watch"]["id"] == ids["active_watch"]
    assert summary["active_watch"]["streamer"] == "alice"
    assert summary["live_stream"]["id"] == ids["live_stream"]
    assert summary["live_stream"]["streamer"] == "alice"
    assert summary["last_streak_at"] == pytest.approx(now - 2500)
    # Claimed in b1, which "alice" stored and which joins " alice "'s live
    # b2 as one logical stream.
    assert summary["live_streak_at"] == pytest.approx(now - 2500)


def test_idle_detail_sums_lifetime_over_every_spelling(store, now):
    _insert(store, now)
    store.active_run = None
    later = now + 120 * DAY

    detail = store.streamer_detail("alice", days=1, now=later)

    assert detail["streamer"] == "alice"
    assert detail["daily"] == []
    summary = detail["summary"]
    assert summary["streamer"] == "alice"
    assert summary["points_gained"] == 0
    assert summary["watch_seconds"] == 0
    assert summary["first_seen"] is None
    assert summary["last_seen"] is None
    assert summary["active_watch"] is None
    assert summary["live_stream"] is None
    assert summary["live_streak_at"] is None
    assert summary["last_streak_at"] == pytest.approx(now - 2500)
    assert summary["lifetime"]["points_gained"] == 1019
    assert summary["lifetime"]["watch_seconds"] == 181.0
    assert summary["lifetime"]["streamer"] == "alice"


def test_detail_leaves_other_streamers_alone(store, now):
    _insert(store, now)

    for other in OTHERS:
        detail = store.streamer_detail(other, days=90, now=now)
        assert detail["streamer"] == other
        assert [row["points_gained"] for row in detail["daily"]] == [5000]
        assert len(detail["watch_sessions"]) == 1
        assert len(detail["streams"]) == 1
        assert len(detail["points"]) == 1
        assert len(detail["drops"]) == 1
        assert detail["summary"]["lifetime"]["points_gained"] == 5000
        assert [game["streamers"] for game in detail["games"]] == [1]


def test_detail_streaks_merge_every_spelling(store, now):
    _insert(store, now)
    with store.transaction() as connection:
        # Internal confirmations and other types stay out of the list.
        _event(connection, "Alice", now - 60, "watch_streak_confirmed", "e:confirmed")
        _event(connection, "ALICE", now - 70, "watch_streak", "e:caps")
        # After the window's end.
        _event(connection, "alice", now + 2 * DAY, "watch_streak", "e:future")

    detail = store.streamer_detail("alice", days=90, now=now)

    # Newest first, under "ALICE", "Alice" and " alice ", and none of the
    # other streamers' newer awards.
    assert [item["dedupe_key"] for item in detail["streaks"]] == [
        "e:caps",
        "e:streak",
        "e:old-streak",
    ]
    assert {item["streamer"] for item in detail["streaks"]} == {"alice"}
    assert {item["type"] for item in detail["streaks"]} == {"watch_streak"}
    # GET /history/events matches every spelling too (#492), and the items
    # have the same shape as its items.
    single = store.events("watch_streak", days=90, streamer="alice", now=now)
    assert single["events"] == detail["streaks"]
    expected = store.events("watch_streak", days=90, now=now)["events"]
    assert set(detail["streaks"][0]) == set(expected[0])

    # The old award is outside a 30-day window.
    detail = store.streamer_detail("alice", days=30, now=now)
    assert [item["dedupe_key"] for item in detail["streaks"]] == [
        "e:caps",
        "e:streak",
    ]


def test_detail_streaks_list_the_newest_twenty(store):
    # days=1 is today only, from 00:00 UTC, so seed at mid-day: just after
    # midnight, wall-clock events seeded 1000 s back fall on yesterday
    # (#538).  Only this test: the route test below needs the fixture's
    # `now` near the wall clock, as the web route reads time.time().
    now = day_start(utc_day(time.time())) + DAY / 2
    spellings = ("alice", "Alice", " alice ")
    with store.transaction() as connection:
        for index in range(25):
            _event(
                connection,
                spellings[index % 3],
                now - 1000 + index,
                "watch_streak",
                "s:%d" % index,
            )
        # Newer events of other types don't take the awards' places.
        for index in range(100):
            _event(connection, "Alice", now - 10, "win", "w:%d" % index)

    detail = store.streamer_detail("alice", days=1, now=now)

    assert [item["dedupe_key"] for item in detail["streaks"]] == [
        "s:%d" % index for index in range(24, 4, -1)
    ]
    assert len(detail["events"]) == 100
    assert not any(item["type"] == "watch_streak" for item in detail["events"])


def test_detail_streaks_leave_other_streamers_alone(store, now):
    _insert(store, now)

    for index, other in enumerate(OTHERS):
        detail = store.streamer_detail(other, days=90, now=now)
        assert [item["dedupe_key"] for item in detail["streaks"]] == [
            "o:streak:%d" % index
        ]
        assert detail["streaks"][0]["streamer"] == other


@pytest.mark.parametrize("name", ["", "   "])
def test_blank_detail_shows_nobodys_rows(store, now, name):
    _insert(store, now)

    detail = store.streamer_detail(name, days=90, now=now)

    assert detail["streamer"] == ""
    for key in (
        "daily",
        "watch_sessions",
        "streams",
        "events",
        "streaks",
        "points",
        "drops",
        "games",
    ):
        assert detail[key] == [], key
    assert detail["summary"]["lifetime"]["points_gained"] == 0
    assert detail["summary"]["active_watch"] is None
    assert detail["summary"]["live_stream"] is None


def test_blank_games_filter_matches_nobody(store, now):
    # A name of spaces only cleans to "", which no channel is stored as: an
    # empty list, not every channel's games (as before PR #481).
    _insert(store, now)

    assert store.games(days=30, streamer="   ", now=now)["games"] == []
    # No filter at all lists everyone.
    assert store.games(days=30, streamer="", now=now)["games"] != []
    assert store.games(days=30, streamer=None, now=now)["games"] != []


def test_detail_prefers_the_cleaned_names_open_session(store, now):
    with store.transaction() as connection:
        legacy = _watch(connection, "Alice", now - 900, None, now - 20, 880)
        cleaned = _watch(connection, "alice", now - 800, None, now - 30, 770)
        legacy_stream = _stream(connection, "Alice", "b1", now - 900, None, now - 5)
        cleaned_stream = _stream(connection, "alice", "b2", now - 800, None, now - 6)

    detail = store.streamer_detail("alice", days=1, now=now)

    assert detail["summary"]["active_watch"]["id"] == cleaned
    assert detail["summary"]["live_stream"]["id"] == cleaned_stream
    flags = {item["id"]: item["active"] for item in detail["watch_sessions"]}
    assert flags == {legacy: False, cleaned: True}
    flags = {item["id"]: item["active"] for item in detail["streams"]}
    assert flags == {legacy_stream: False, cleaned_stream: True}
    # The newest record under any spelling.
    assert detail["summary"]["last_seen"] == pytest.approx(now - 6)


def test_windowed_list_groups_by_cleaned_name(store, now):
    # The per-minute list has one item per cleaned name too (#488; see
    # tests/test_history_window_legacy_names.py).
    _insert(store, now)

    names = [item["streamer"] for item in store.streamers(days=90, now=now)]

    assert sorted(names) == sorted(["alice", *OTHERS])


def test_detail_names_come_from_indexed_tables(store):
    # The drill-down refreshes every minute while open: it resolves names
    # only from the tables it reads (daily_stats through its lifetime pass),
    # never from the key tables, each with one index seek per name.
    assert "daily_stats" not in _DETAIL_NAME_TABLES
    assert not set(_DETAIL_NAME_TABLES) & {"points_keys", "spend_keys"}
    assert set(_DETAIL_NAME_TABLES) <= _STREAMER_INDEXED_TABLES
    assert _STREAMER_INDEXED_TABLES <= set(_STREAMER_TABLES)
    with store._read_connection() as connection:
        for table in _STREAMER_INDEXED_TABLES:
            leading = set()
            for index in connection.execute(f"PRAGMA index_list({table})"):
                if index["partial"]:
                    continue
                columns = connection.execute(
                    f"PRAGMA index_info({index['name']})"
                ).fetchall()
                leading.add(columns[0]["name"])
            assert "streamer" in leading, table
            plan = " ".join(
                row["detail"]
                for row in connection.execute(
                    "EXPLAIN QUERY PLAN SELECT MIN(streamer) FROM "
                    f"{table} WHERE streamer > ?",
                    ("a",),
                )
            )
            assert "INDEX" in plan and "streamer>?" in plan, (table, plan)


def test_table_names_reads_every_name(store, now):
    _insert(store, now)
    with store.transaction() as connection:
        _drop(connection, None, now, "no-channel", "Game")
    with store._read_connection() as connection:
        for table in _STREAMER_TABLES:
            expected = {
                row[0]
                for row in connection.execute(
                    f"SELECT DISTINCT streamer FROM {table} "
                    "WHERE streamer IS NOT NULL"
                )
            }
            names = store._table_names(connection, table)
            assert sorted(names) == sorted(expected), table


@pytest.fixture
def client(monkeypatch, store):
    monkeypatch.setattr(history_web, "get_store", lambda: store)
    app = Flask(__name__)
    history_web.register_history(app)
    return app.test_client()


def test_detail_route_merges_every_spelling(client, store, now):
    ids = _insert(store, now)

    response = client.get("/history/streamer/%20ALICE%20?days=90")

    assert response.status_code == 200
    detail = response.get_json()
    assert detail["streamer"] == "alice"
    assert detail["summary"]["streamer"] == "alice"
    assert detail["summary"]["lifetime"]["points_gained"] == 1019
    assert detail["summary"]["active_watch"]["id"] == ids["active_watch"]
    assert detail["summary"]["live_stream"]["id"] == ids["live_stream"]
    days = [row["day"] for row in detail["daily"]]
    assert days == sorted(set(days))
    assert len(detail["points"]) == 3
    assert [game["streamers"] for game in detail["games"]] == [1, 1]
    assert [item["dedupe_key"] for item in detail["streaks"]] == [
        "e:streak",
        "e:old-streak",
    ]
    assert {item["streamer"] for item in detail["streaks"]} == {"alice"}
