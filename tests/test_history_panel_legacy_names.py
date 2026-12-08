"""The History panels' Streamer filter reads every spelling of a name (#492).

The list of every streamer and the drill-down read rows an earlier build
stored under another spelling ("Alice", " alice ", "ALICE") under the
cleaned name "alice" (PR #481).  The daily chart, sessions, events,
activity, games and drops panels filter by the cleaned name too, so they
must include those rows, reported under "alice", and nobody else's.
"""

import time

import pytest

from TwitchChannelPointsMiner.history.store import (
    _STREAMER_INDEXED_TABLES,
    _STREAMER_KEY_TABLES,
    HistoryStore,
    day_start,
    utc_day,
)
from tests.test_history_detail_legacy_names import (  # noqa: F401 (fixtures)
    DAY,
    OTHERS,
    _daily,
    _event,
    _insert,
    _stream,
    client,
    store,
)


@pytest.fixture
def now():
    # Noon UTC, so the rows _insert dates a few minutes back stay on today.
    return day_start(utc_day(time.time())) + DAY / 2


def test_daily_merges_every_spelling(store, now):
    _insert(store, now)

    rows = store.daily(days=2, streamer="alice", now=now)

    assert [row["day"] for row in rows] == [utc_day(now - DAY), utc_day(now)]
    yesterday, today = rows
    # Only " alice " has a row yesterday.
    assert yesterday["streamer"] == "alice"
    assert yesterday["points_gained"] == 3
    assert yesterday["watch_seconds"] == 30
    # "alice", "Alice" and "ALICE" today, one row, none of the others'.
    assert today == {
        "day": utc_day(now),
        "streamer": "alice",
        "watch_seconds": 151,
        "watch_sessions": 3,
        "stream_sessions": 1,
        "points_gained": 16,
        "points_spent": 3,
        "streak_count": 1,
        "first_seen": pytest.approx(now - 2000),
        "last_seen": pytest.approx(now - 100),
    }


def test_daily_without_filter_sums_everyone(store, now):
    _insert(store, now)

    today = store.daily(days=1, now=now)[0]

    assert "streamer" not in today
    assert today["points_gained"] == 16 + 3 * 5000


def test_watch_sessions_merge_every_spelling(store, now):
    ids = _insert(store, now)

    result = store.sessions("watch", days=90, streamer="alice", now=now)

    assert result["total"] == 2
    assert [item["id"] for item in result["sessions"]] == [
        ids["active_watch"],
        ids["ended_watch"],
    ]
    assert {item["streamer"] for item in result["sessions"]} == {"alice"}
    active = [item["id"] for item in result["sessions"] if item["active"]]
    assert active == [ids["active_watch"]]


def test_stream_sessions_merge_every_spelling(store, now):
    ids = _insert(store, now)

    result = store.sessions("stream", days=90, streamer="alice", now=now)

    assert result["total"] == 2
    assert [item["id"] for item in result["sessions"]] == [
        ids["live_stream"],
        ids["ended_stream"],
    ]
    assert {item["streamer"] for item in result["sessions"]} == {"alice"}
    live = [item["id"] for item in result["sessions"] if item["active"]]
    assert live == [ids["live_stream"]]


def test_sessions_paginate_over_every_spelling(store, now):
    ids = _insert(store, now)

    page = store.sessions(
        "watch", days=90, streamer="alice", limit=1, offset=1, now=now
    )

    assert page["total"] == 2
    assert [item["id"] for item in page["sessions"]] == [ids["ended_watch"]]


def test_run_sessions_ignore_the_streamer(store, now):
    _insert(store, now)
    with store.transaction() as connection:
        connection.execute(
            "INSERT INTO runs (id, started_at, ended_at, last_seen_at) "
            "VALUES (1, ?, NULL, ?)",
            (now - 4000, now - 5),
        )

    filtered = store.sessions("run", days=90, streamer="alice", now=now)

    assert filtered == store.sessions("run", days=90, now=now)
    assert filtered["total"] == 1


def test_events_merge_every_spelling(store, now):
    _insert(store, now)

    result = store.events(days=90, streamer="alice", now=now)

    assert result["total"] == 3
    assert [item["dedupe_key"] for item in result["events"]] == [
        "e:win",
        "e:streak",
        "e:old-streak",
    ]
    assert {item["streamer"] for item in result["events"]} == {"alice"}

    streaks = store.events("watch_streak", days=90, streamer="alice", now=now)
    assert streaks["total"] == 2
    assert [item["dedupe_key"] for item in streaks["events"]] == [
        "e:streak",
        "e:old-streak",
    ]

    page = store.events(days=90, streamer="alice", limit=1, offset=1, now=now)
    assert page["total"] == 3
    assert [item["dedupe_key"] for item in page["events"]] == ["e:streak"]


def test_events_without_filter_keep_stored_names(store, now):
    _insert(store, now)

    events = store.events(days=90, now=now)["events"]

    assert {"alice", "Alice", " alice "} <= {item["streamer"] for item in events}


def test_activity_merges_every_spelling(store, now):
    _insert(store, now)

    result = store.activity(days=2, streamer="alice", now=now)

    assert [item["streamer"] for item in result["streamers"]] == ["alice"]
    days = result["streamers"][0]["days"]
    today = days[utc_day(now)]
    assert today["watch_seconds"] == 151
    assert today["points_gained"] == 16
    assert today["streak_count"] == 1
    # "alice"'s ended stream (1000 s) and " alice "'s live one (600 s).
    assert today["live_seconds"] == pytest.approx(1600)
    assert days[utc_day(now - DAY)]["watch_seconds"] == 30
    assert days[utc_day(now - DAY)]["live_seconds"] == 0


def test_activity_sums_live_time_of_every_spelling(store, now):
    with store.transaction() as connection:
        _stream(connection, "alice", "b1", now - 3000, now - 2000, now - 2000)
        _stream(connection, "Alice", "b2", now - 1000, now - 500, now - 500)

    result = store.activity(days=1, streamer="alice", now=now)

    [item] = result["streamers"]
    assert item["streamer"] == "alice"
    assert item["days"][utc_day(now)]["live_seconds"] == pytest.approx(1500)


def test_activity_without_filter_keys_by_stored_name(store, now):
    # Out of scope here (#488): without a filter, one row per stored name.
    _insert(store, now)

    result = store.activity(days=2, now=now)

    rows = {item["streamer"]: item["days"] for item in result["streamers"]}
    assert {"alice", "Alice", " alice ", "ALICE", *OTHERS} <= set(rows)
    assert rows["alice"][utc_day(now)]["watch_seconds"] == 100
    assert rows["Alice"][utc_day(now)]["watch_seconds"] == 50
    assert rows[" alice "][utc_day(now)]["live_seconds"] == pytest.approx(600)


def test_games_merge_every_spelling(store, now):
    _insert(store, now)

    games = {
        item["game"]: item
        for item in store.games(days=90, streamer="alice", now=now)["games"]
    }

    assert set(games) == {"Game", "Other"}
    assert games["Game"]["watch_seconds"] == 150
    assert games["Game"]["points_gained"] == 15
    assert games["Game"]["drops"] == 2
    # "alice" and "Alice" are one channel.
    assert games["Game"]["streamers"] == 1
    assert games["Other"]["watch_seconds"] == 30
    assert games["Other"]["streamers"] == 1


def test_drops_merge_every_spelling(store, now):
    _insert(store, now)

    result = store.drops(days=90, streamer="alice", now=now)

    assert result["total"] == 2
    assert [item["drop_id"] for item in result["drops"]] == ["d2", "d1"]
    assert {item["streamer"] for item in result["drops"]} == {"alice"}

    by_game = store.drops(days=90, streamer="alice", game="Game", now=now)
    assert by_game["total"] == 2
    assert [item["drop_id"] for item in by_game["drops"]] == ["d2", "d1"]
    other = store.drops(days=90, streamer="alice", game="Other", now=now)
    assert other["total"] == 0
    assert other["drops"] == []

    page = store.drops(days=90, streamer="alice", limit=1, offset=1, now=now)
    assert page["total"] == 2
    assert [item["drop_id"] for item in page["drops"]] == ["d1"]
    assert page["drops"][0]["streamer"] == "alice"


@pytest.mark.parametrize("other", OTHERS)
def test_panels_leave_other_streamers_alone(store, now, other):
    _insert(store, now)
    index = OTHERS.index(other)

    daily = store.daily(days=1, streamer=other, now=now)
    assert [(row["streamer"], row["points_gained"]) for row in daily] == [(other, 5000)]
    for kind in ("watch", "stream"):
        result = store.sessions(kind, days=90, streamer=other, now=now)
        assert result["total"] == 1, kind
        assert {item["streamer"] for item in result["sessions"]} == {other}
    events = store.events(days=90, streamer=other, now=now)
    assert sorted(item["dedupe_key"] for item in events["events"]) == [
        f"o:streak:{index}",
        f"o:win:{index}",
    ]
    activity = store.activity(days=1, streamer=other, now=now)
    assert [item["streamer"] for item in activity["streamers"]] == [other]
    assert activity["streamers"][0]["days"][utc_day(now)]["watch_seconds"] == 5000
    games = store.games(days=90, streamer=other, now=now)["games"]
    assert [(game["game"], game["watch_seconds"]) for game in games] == [("Game", 999)]
    drops = store.drops(days=90, streamer=other, now=now)
    assert [item["drop_id"] for item in drops["drops"]] == [f"o-d{index}"]


def test_blank_filter_matches_nobody(store, now):
    # A name of spaces only cleans to "", which no channel is stored as.
    _insert(store, now)
    blank = "   "

    daily = store.daily(days=2, streamer=blank, now=now)
    assert [row["points_gained"] for row in daily] == [0, 0]
    for kind in ("watch", "stream"):
        assert store.sessions(kind, days=90, streamer=blank, now=now)["total"] == 0
    assert store.events(days=90, streamer=blank, now=now)["events"] == []
    assert store.activity(days=2, streamer=blank, now=now)["streamers"] == []
    assert store.games(days=90, streamer=blank, now=now)["games"] == []
    assert store.drops(days=90, streamer=blank, now=now)["drops"] == []


def test_no_filter_lists_everyone(store, now):
    _insert(store, now)

    assert store.sessions("watch", days=90, now=now)["total"] == 2 + len(OTHERS)
    assert store.sessions("stream", days=90, now=now)["total"] == 2 + len(OTHERS)
    assert store.events(days=90, now=now)["total"] == 3 + 2 * len(OTHERS)
    assert store.drops(days=90, now=now)["total"] == 2 + len(OTHERS)


def test_panel_names_come_from_indexed_tables(store, now, monkeypatch):
    # The panels refresh every minute: names come from the indexed tables
    # each one reads (one seek per name), never the key tables or a full
    # read of daily_stats.
    _insert(store, now)
    stored_names = HistoryStore._stored_names
    table_names = HistoryStore._table_names
    calls = []
    read = []

    def record_stored(connection, streamer, tables=()):
        calls.append(tuple(tables))
        return stored_names(connection, streamer, tables)

    def record_table(connection, table):
        read.append(table)
        return table_names(connection, table)

    monkeypatch.setattr(HistoryStore, "_stored_names", staticmethod(record_stored))
    monkeypatch.setattr(HistoryStore, "_table_names", staticmethod(record_table))

    panels = {
        "daily": lambda: store.daily(days=2, streamer="alice", now=now),
        "watch": lambda: store.sessions("watch", streamer="alice", now=now),
        "stream": lambda: store.sessions("stream", streamer="alice", now=now),
        "events": lambda: store.events(streamer="alice", now=now),
        "activity": lambda: store.activity(days=2, streamer="alice", now=now),
        "games": lambda: store.games(streamer="alice", now=now),
        "drops": lambda: store.drops(streamer="alice", now=now),
    }
    expected = {
        "daily": set(),
        "watch": {"watch_sessions"},
        "stream": {"streams"},
        "events": {"events"},
        "activity": {"streams"},
        "games": {"daily_game_stats", "drops"},
        "drops": {"drops"},
    }
    for panel, call in panels.items():
        calls.clear()
        read.clear()
        call()
        assert [set(tables) for tables in calls] == [expected[panel]], panel
        assert set(read) == expected[panel], panel
        assert set(read) <= _STREAMER_INDEXED_TABLES, panel
        assert not set(read) & set(_STREAMER_KEY_TABLES), panel


def test_daily_stats_names_come_from_the_window(store, now):
    # A spelling with daily totals only before the window adds nothing,
    # and its rows don't show.
    _insert(store, now)
    with store.transaction() as connection:
        _daily(
            connection, utc_day(now - 5 * DAY), "aLiCe", (9, 0, 0, 9, 0, 0), None, None
        )

    rows = store.daily(days=2, streamer="alice", now=now)

    assert sum(row["points_gained"] for row in rows) == 19
    with store._read_connection() as connection:
        names = HistoryStore._filter_names(connection, "alice", (), utc_day(now - DAY))
    assert names == [" alice ", "ALICE", "Alice", "alice"]


def test_events_route_merges_every_spelling(client, store):
    _insert(store, time.time())
    with store.transaction() as connection:
        _event(connection, "ALICE", time.time() - 10, "win", "e:caps")

    response = client.get("/history/events?streamer=%20ALICE%20&days=90")

    assert response.status_code == 200
    body = response.get_json()
    assert body["total"] == 4
    assert [item["dedupe_key"] for item in body["events"]] == [
        "e:caps",
        "e:win",
        "e:streak",
        "e:old-streak",
    ]
    assert {item["streamer"] for item in body["events"]} == {"alice"}
