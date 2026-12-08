"""Every History list names a streamer one way (#488).

The list of every streamer, the drill-down (PR #481) and the panels'
Streamer filter (#492) read rows an earlier build stored under another
spelling ("Alice", " alice ", "ALICE") under the cleaned name "alice".  The
windowed Streamers list, the unfiltered activity heatmap, the overview's
streamer counts, the games' channel counts and the unfiltered sessions,
events and drops lists must do the same: one streamer, one name, and
nobody else's rows merged in.
"""

import time

import pytest

from TwitchChannelPointsMiner.history.store import day_start, utc_day
from tests.test_history_detail_legacy_names import (  # noqa: F401 (fixtures)
    DAY,
    OTHERS,
    _daily,
    _drop,
    _event,
    _game,
    _insert,
    _stream,
    _watch,
    client,
    store,
)

# The keys of a streamers() item, which the drill-down's summary shares.
LIST_KEYS = (
    "streamer",
    "points_gained",
    "points_spent",
    "watch_seconds",
    "watch_sessions",
    "stream_sessions",
    "streak_count",
    "first_seen",
    "last_seen",
    "lifetime",
    "active_watch",
    "live_stream",
    "last_streak_at",
    "live_streak_at",
)
BLANK = "   "


@pytest.fixture
def now():
    # Noon UTC, so the rows _insert dates a few minutes back stay on today.
    return day_start(utc_day(time.time())) + DAY / 2


def _by_name(items):
    return {item["streamer"]: item for item in items}


def _by_name_game(games):
    return {item["game"]: item for item in games}


def _insert_blank(store, now):
    """Rows stored under a name of spaces only, which cleans to ""."""

    with store.transaction() as connection:
        _daily(connection, utc_day(now), BLANK, (7, 1, 1, 7, 0, 1), now - 60, now - 2)
        _watch(connection, BLANK, now - 60, None, now - 2, 58)
        _stream(connection, BLANK, "blank", now - 60, None, now - 2)
        _event(connection, BLANK, now - 2, "watch_streak", "blank:streak")
        _drop(connection, BLANK, now - 2, "blank-drop", "Game")
        _game(connection, utc_day(now), "Game", BLANK, 7, 7)


def test_streamers_merge_every_spelling(store, now):
    ids = _insert(store, now)

    items = store.streamers(days=90, now=now)

    assert sorted(item["streamer"] for item in items) == sorted(["alice", *OTHERS])
    alice = _by_name(items)["alice"]
    assert alice["points_gained"] == 19
    assert alice["points_spent"] == 3
    assert alice["watch_seconds"] == 181
    assert alice["watch_sessions"] == 3
    assert alice["stream_sessions"] == 1
    assert alice["streak_count"] == 1
    # " alice "'s row yesterday.
    assert alice["first_seen"] == pytest.approx(now - DAY - 100)
    # The live stream's newest record, stored under " alice ".
    assert alice["last_seen"] == pytest.approx(now - 10)
    assert alice["lifetime"] == {
        "streamer": "alice",
        "points_gained": 1019,
        "points_spent": 3,
        "watch_seconds": 181.0,
        "streak_count": 1,
    }
    # Open under "Alice" and " alice ", reported as "alice".
    assert alice["active_watch"]["id"] == ids["active_watch"]
    assert alice["active_watch"]["streamer"] == "alice"
    assert alice["live_stream"]["id"] == ids["live_stream"]
    assert alice["live_stream"]["streamer"] == "alice"
    # Stored as "Alice".
    assert alice["last_streak_at"] == pytest.approx(now - 2500)
    # Claimed in b1, stored as "alice", which joins " alice "'s live b2 as
    # one logical stream; the claim itself is stored as "Alice".
    assert alice["live_streak_at"] == pytest.approx(now - 2500)


def test_streamers_window_leaves_old_spellings_to_lifetime(store, now):
    # A 1-day window: only today's spellings, but the lifetime of all.
    _insert(store, now)

    alice = _by_name(store.streamers(days=1, now=now))["alice"]

    assert alice["points_gained"] == 16
    assert alice["watch_seconds"] == 151
    assert alice["first_seen"] == pytest.approx(now - 2000)
    assert alice["lifetime"]["points_gained"] == 1019


@pytest.mark.parametrize("days", [1, 90])
@pytest.mark.parametrize("live", [True, False])
def test_streamers_items_match_the_drill_down(store, now, days, live):
    # A row opens the drill-down, which must show the same totals.
    _insert(store, now)
    if not live:
        store.active_run = None

    items = store.streamers(days=days, now=now)

    assert len(items) == 1 + len(OTHERS)
    for item in items:
        summary = store.streamer_detail(item["streamer"], days=days, now=now)
        summary = summary["summary"]
        assert {key: item[key] for key in LIST_KEYS} == {
            key: summary[key] for key in LIST_KEYS
        }, item["streamer"]
    if not live:
        assert _by_name(items)["alice"]["live_stream"] is None


def test_streamers_leave_other_streamers_alone(store, now):
    _insert(store, now)

    items = _by_name(store.streamers(days=90, now=now))

    for index, other in enumerate(OTHERS):
        item = items[other]
        assert item["points_gained"] == 5000
        assert item["watch_seconds"] == 5000
        assert item["lifetime"]["points_gained"] == 5000
        assert item["lifetime"]["streamer"] == other
        assert item["active_watch"]["streamer"] == other
        assert item["live_stream"]["broadcast_id"] == "o%d" % index
        assert item["last_streak_at"] == pytest.approx(now - 1)
        assert item["live_streak_at"] == pytest.approx(now - 1)


def test_streamers_prefer_the_cleaned_names_open_session(store, now):
    with store.transaction() as connection:
        _watch(connection, "Alice", now - 900, None, now - 20, 880)
        cleaned = _watch(connection, "alice", now - 800, None, now - 30, 770)
        _stream(connection, "Alice", "b1", now - 900, None, now - 5)
        cleaned_stream = _stream(connection, "alice", "b2", now - 800, None, now - 6)

    [item] = store.streamers(days=1, now=now)

    assert item["streamer"] == "alice"
    assert item["active_watch"]["id"] == cleaned
    assert item["live_stream"]["id"] == cleaned_stream
    # The newest record under any spelling.
    assert item["last_seen"] == pytest.approx(now - 6)


def test_streamers_order_by_merged_last_seen(store, now):
    today = utc_day(now)
    values = (1, 1, 0, 1, 0, 0)
    with store.transaction() as connection:
        _daily(connection, today, "alice", values, now - 500, now - 100)
        # alice's newest record is under another spelling.
        _daily(connection, today, "ALICE", values, now - 500, now - 10)
        _daily(connection, today, "carol", values, now - 500, now - 30)
        _daily(connection, today, "bob", values, now - 500, now - 30)
        _daily(connection, today, "Erin", values, None, None)
        # Live with nothing in the window, under a legacy spelling.
        _stream(connection, " Dave ", "d1", now - 5 * DAY, None, now - 1)
        _watch(connection, "Frank", now - 5 * DAY, None, now - 1, 10)

    items = store.streamers(days=1, now=now)

    # Newest first, a tie by name, no last_seen after them, then those live
    # or watched now without a day in the window, by name.
    assert [item["streamer"] for item in items] == [
        "alice",
        "bob",
        "carol",
        "erin",
        "dave",
        "frank",
    ]
    assert items[0]["points_gained"] == 2
    assert items[0]["last_seen"] == pytest.approx(now - 10)
    dave = items[4]
    assert dave["points_gained"] == 0
    assert dave["lifetime"] == {}
    assert dave["live_stream"]["streamer"] == "dave"
    assert dave["last_seen"] == pytest.approx(now - 1)


def test_streamers_skip_names_that_clean_to_nothing(store, now):
    # As in all_streamers(): a name of spaces only is nobody's.
    _insert(store, now)
    _insert_blank(store, now)

    names = [item["streamer"] for item in store.streamers(days=90, now=now)]

    assert sorted(names) == sorted(["alice", *OTHERS])
    assert {item["streamer"] for item in store.all_streamers()} == set(names)


def test_streamers_read_the_callers_snapshot(store, now):
    _insert(store, now)
    expected = store.streamers(days=90, now=now)

    with store._read_connection() as connection:
        # Start the snapshot, then write after it.
        connection.execute("SELECT COUNT(*) FROM daily_stats").fetchone()
        with store.transaction() as writer:
            _daily(
                writer, utc_day(now), "ALICE ", (1, 0, 0, 500, 0, 0), now - 9, now - 9
            )
            _daily(writer, utc_day(now), "zoe", (1, 0, 0, 1, 0, 0), now - 9, now - 9)
        snapshot = store.streamers(days=90, now=now, connection=connection)

    assert snapshot == expected
    after = _by_name(store.streamers(days=90, now=now))
    assert after["alice"]["points_gained"] == 519
    assert "zoe" in after


def test_streamers_route_merges_every_spelling(client, store):
    now = time.time()
    ids = _insert(store, now)

    response = client.get("/history/streamers?days=90")

    assert response.status_code == 200
    items = response.get_json()["streamers"]
    assert sorted(item["streamer"] for item in items) == sorted(["alice", *OTHERS])
    alice = _by_name(items)["alice"]
    assert alice["points_gained"] == 19
    assert alice["lifetime"]["points_gained"] == 1019
    assert alice["active_watch"]["id"] == ids["active_watch"]
    assert alice["live_stream"]["id"] == ids["live_stream"]
    assert alice["live_streak_at"] == pytest.approx(now - 2500)


def test_activity_without_filter_merges_every_spelling(store, now):
    _insert(store, now)
    _insert_blank(store, now)

    result = store.activity(days=2, now=now)

    rows = _by_name(result["streamers"])
    assert sorted(rows) == sorted(["alice", *OTHERS])
    days = rows["alice"]["days"]
    today = days[utc_day(now)]
    assert today["watch_seconds"] == 151
    assert today["points_gained"] == 16
    assert today["streak_count"] == 1
    # "alice"'s ended stream (1000 s) and " alice "'s live one (600 s).
    assert today["live_seconds"] == pytest.approx(1600)
    assert days[utc_day(now - DAY)]["watch_seconds"] == 30
    assert rows["bob"]["days"][utc_day(now)]["watch_seconds"] == 5000


def test_overview_counts_each_streamer_once(store, now):
    _insert(store, now)
    _insert_blank(store, now)

    overview = store.overview(days=2, now=now)

    assert overview["window"]["streamers"] == 1 + len(OTHERS)
    assert overview["today"]["streamers"] == 1 + len(OTHERS)
    assert overview["lifetime"]["streamers"] == 1 + len(OTHERS)
    # The other totals still count every row.
    blank_points = 7
    assert overview["today"]["points_gained"] == 16 + 5000 * len(OTHERS) + (
        blank_points
    )
    assert overview["lifetime"]["points_gained"] == 1019 + 5000 * len(OTHERS) + (
        blank_points
    )


def test_overview_counts_the_window_and_today_apart(store, now):
    with store.transaction() as connection:
        # Yesterday only, and today under another spelling.
        _daily(connection, utc_day(now - DAY), "Alice", (1,) * 6, None, None)
        _daily(connection, utc_day(now), "alice", (1,) * 6, None, None)
        # Yesterday only.
        _daily(connection, utc_day(now - DAY), "bob", (1,) * 6, None, None)
        # Outside the window, and after today (the clock went back).
        _daily(connection, utc_day(now - 10 * DAY), "Carol", (1,) * 6, None, None)
        _daily(connection, utc_day(now + DAY), "dave", (1,) * 6, None, None)

    overview = store.overview(days=2, now=now)

    assert overview["today"]["streamers"] == 1
    assert overview["window"]["streamers"] == 2
    assert overview["lifetime"]["streamers"] == 4


def test_games_count_each_channel_once(store, now):
    _insert(store, now)
    _insert_blank(store, now)
    with store.transaction() as connection:
        # A drop without a channel is no channel.
        _drop(connection, None, now - 3, "no-channel", "Game")

    games = _by_name_game(store.games(days=90, now=now)["games"])

    # "alice" and "Alice" are one channel; the blank name none.
    assert games["Game"]["streamers"] == 1 + len(OTHERS)
    assert games["Other"]["streamers"] == 1


def test_unfiltered_lists_report_cleaned_names(store, now):
    _insert(store, now)
    with store.transaction() as connection:
        _drop(connection, None, now - 3, "no-channel", "Game")
        _event(connection, "ALICE", now - 4, "win", "e:caps")
    expected = {"alice", *OTHERS}

    for kind in ("watch", "stream"):
        sessions = store.sessions(kind, days=90, now=now)["sessions"]
        assert {item["streamer"] for item in sessions} == expected, kind
    events = store.events(days=90, now=now)["events"]
    assert {item["streamer"] for item in events} == expected
    drops = store.drops(days=90, now=now)["drops"]
    assert {item["streamer"] for item in drops} == expected | {None}


def test_unfiltered_items_match_the_filtered_ones(store, now):
    # Each item is the same with or without the Streamer filter.
    _insert(store, now)

    for kind in ("watch", "stream"):
        everyone = store.sessions(kind, days=90, now=now)["sessions"]
        alice = store.sessions(kind, days=90, streamer="alice", now=now)["sessions"]
        assert [item for item in everyone if item["streamer"] == "alice"] == alice
    everyone = store.events(days=90, now=now)["events"]
    alice = store.events(days=90, streamer="alice", now=now)["events"]
    assert [item for item in everyone if item["streamer"] == "alice"] == alice
    everyone = store.drops(days=90, now=now)["drops"]
    alice = store.drops(days=90, streamer="alice", now=now)["drops"]
    assert [item for item in everyone if item["streamer"] == "alice"] == alice


def test_run_sessions_are_unchanged(store, now):
    _insert(store, now)
    with store.transaction() as connection:
        connection.execute(
            "INSERT INTO runs (id, started_at, ended_at, last_seen_at) "
            "VALUES (1, ?, NULL, ?)",
            (now - 4000, now - 5),
        )

    [run] = store.sessions("run", days=90, now=now)["sessions"]

    assert run["id"] == 1
    assert "streamer" not in run
